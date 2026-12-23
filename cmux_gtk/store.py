"""Frontend-local JSON files: settings, and per-session view state the server does not keep (descriptions, colors, browser URLs)."""
import contextlib
import copy
import fcntl
import json
import os
import re
import shutil
import sys
import time

from gi.repository import GLib

SETTINGS_DEFAULTS = {
    "theme": "",  # empty: the Ghostty config's theme
    "font": "",  # empty: the Ghostty config's font-family and font-size
    "scrollback": 10000,
    "desktop_notifications": True,
    "notification_sound": True,
    "agent_stuck_minutes": 30,  # warn once when an agent has been working this long; 0 never warns
    "agent_hint": True,  # a SessionStart hook tells Claude Code, started in a cmux terminal, about the Tasks board
    "shared_dock": False,
    # Closing a workspace ends its terminals, as on macOS, so nothing keeps running unseen and using memory. On: they stay
    # (Terminals Without a Tab) and Reopen Closed Workspace puts them back with their process and screen.
    "keep_terminals_on_workspace_close": False,
    "sidebar_notification_text": True,
    "sidebar_git": True,
    "sidebar_pr": True,
    "sidebar_ports": True,
    "search_engine": "https://www.google.com/search?q=%s",
    "shortcuts": {},  # action name -> list of GTK accelerators, overriding actions.ACTIONS
    "sidebar_width": 260,
    "right_width": 420,
    # The window comes back as it was left. A different size on reopen would resize every terminal, and full-screen
    # programs redraw over their own history.
    "window_width": 1320,
    "window_height": 840,
    "window_maximized": False,
    "sidebar_visible": True,
    "tasks_pinned": False,  # the Tasks panel keeps its width: its divider cannot be dragged
    "tasks_view": "columns",  # or "list"
    "trusted_docks": {},  # project dock.json path -> sha256 of the content the person trusted
    "windows": [],  # sessions open at quit, reopened at launch
}


class JsonFile(dict):
    def __init__(self, path, defaults):
        super().__init__(json.loads(json.dumps(defaults)))
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, dict):
            self.update(saved)
        elif os.path.exists(path):
            print(f"cmux: ignoring unreadable {path}; a copy is kept beside it before it is rewritten on the next change",
                  file=sys.stderr)

    def keep_unreadable(self):
        """A file this program cannot parse may still hold work a hand fix can recover: copy it aside, never replace it
        unseen. Returns the copy's path, or None when the file is absent or fine."""
        try:
            with open(self.path, encoding="utf-8") as f:
                if isinstance(json.load(f), dict):
                    return None
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            pass
        stamp, n = time.strftime("%Y%m%d-%H%M%S"), 0
        backup = f"{self.path}.corrupt-{stamp}"
        while os.path.exists(backup):
            n += 1
            backup = f"{self.path}.corrupt-{stamp}-{n}"
        shutil.copy2(self.path, backup)  # if this fails the save fails too: better than overwriting what we could not keep
        print(f"cmux: {self.path} was unreadable; kept a copy at {backup}", file=sys.stderr)
        return backup

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.keep_unreadable()
        tmp = f"{self.path}.{os.getpid()}.tmp"  # one per process: several cmux-gtk processes can save at once
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self, f, indent=1)
        os.replace(tmp, self.path)


@contextlib.contextmanager
def locked(path):
    """The lock beside a state file: `cmux-gtk tasks` and the window both read-modify-write under it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def merge_cards(mine, base, disk):
    """Three-way merge of one board by card id, so an agent adding a card and this window moving another both survive.
    A card changed or removed on disk and untouched here follows the disk; a card added on disk is added; a card this
    window changed, added or removed keeps this window's version. None when a list is not cards with unique ids."""
    if not all(isinstance(cards, list) for cards in (mine, base, disk)):
        return None

    def by_id(cards):
        found = {}
        for card in cards:
            if not isinstance(card, dict) or not isinstance(card.get("id"), str) or card["id"] in found:
                return None
            found[card["id"]] = card
        return found
    m, b, d = by_id(mine), by_id(base), by_id(disk)
    if m is None or b is None or d is None:
        return None
    merged = []
    for ident, card in m.items():
        if ident in b and ident not in d and card == b[ident]:
            continue  # removed elsewhere, untouched here
        if ident in b and ident in d and card == b[ident]:
            card = d[ident]  # untouched here: whatever is on disk (the same, or an edit made elsewhere)
        merged.append(copy.deepcopy(card))
    merged += [copy.deepcopy(card) for ident, card in d.items() if ident not in m and ident not in b]  # added elsewhere
    return merged


def merge_disk(mine, base, disk):
    """Fold into `mine` (this window's workspace records) what someone else wrote to `disk` (`cmux-gtk tasks`, an agent),
    field by field: a field this window has not changed since `base` takes the disk's value (a board is merged card by
    card); one it did change keeps its own. `base` follows the disk. Returns True when `mine` changed. A malformed disk
    is ignored: nothing here may raise, it runs inside every save."""
    if not isinstance(disk, dict):
        return False
    changed = False
    for key, theirs in disk.items():
        if not isinstance(theirs, dict):
            continue
        if key not in mine and key not in base:  # a workspace record only the disk has
            mine[key], base[key], changed = copy.deepcopy(theirs), copy.deepcopy(theirs), True
            continue
        ours, was = mine.get(key), base.setdefault(key, {})
        if not isinstance(ours, dict) or not isinstance(was, dict):
            continue
        for field in set(theirs) | set(ours):
            now, then, there = ours.get(field, _MISSING), was.get(field, _MISSING), theirs.get(field, _MISSING)
            if there == then:
                continue  # nothing new on disk for this field
            if field in ("kanban", "log") and now != then:  # both sides touched the board or the log: merge entry by entry
                merged = merge_cards(now, then, there)
                if merged is not None:
                    if merged != now:
                        ours[field], changed = merged, True
                    was[field] = copy.deepcopy(there)
                    continue
            if now == then:  # unchanged here, changed there
                if there is _MISSING:
                    ours.pop(field, None)
                else:
                    ours[field] = copy.deepcopy(there)  # a copy: the window and the disk copy never share a list
                changed = True
            if there is _MISSING:
                was.pop(field, None)
            else:
                was[field] = copy.deepcopy(there)  # this window's own change, if any, still wins and is saved next
    return changed


_MISSING = object()


def settings_file():
    return JsonFile(os.path.join(GLib.get_user_config_dir(), "cmux-gtk", "settings.json"), SETTINGS_DEFAULTS)


def state_file(session):
    name = re.sub(r"[^\w.-]", "_", session)
    return JsonFile(os.path.join(GLib.get_user_state_dir(), "cmux-gtk", f"{name}.json"), {"workspaces": {}, "groups": {}, "browser_urls": {}})
