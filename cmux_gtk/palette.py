"""Command palette: every action, every workspace and tab, and cmux.json custom commands, with fuzzy search."""
import fnmatch
import json
import os

from gi.repository import Adw, Gdk, GLib, Gtk, Pango


def score(query, text):
    """Higher is better; None when `query` is not a subsequence of `text`."""
    query, text = query.lower(), text.lower()
    if not query:
        return 0
    if query in text:
        return 1000 - text.index(query) * 10 - len(text)
    pos = -1
    for ch in query:
        pos = text.find(ch, pos + 1)
        if pos < 0:
            return None
    return 100 - pos - len(text)


def user_config():
    return os.path.join(GLib.get_user_config_dir(), "cmux", "cmux.json")


def config_files(cwd):
    """The nearest project cmux.json (or .cmux/cmux.json) above `cwd`, then ~/.config/cmux/cmux.json."""
    paths, current = [], cwd
    while current:
        found = next((p for p in (os.path.join(current, ".cmux", "cmux.json"), os.path.join(current, "cmux.json")) if os.path.isfile(p)), None)
        if found:
            paths.append(found)
            break
        parent = os.path.dirname(current)
        current = None if parent == current else parent
    return [*paths, user_config()]


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# Built-in actions an `actions` entry (or a group menu item) may name, with or without `cmux.`: window action, title.
BUILTINS = {"newTerminal": ("new-tab", "New Terminal"), "newBrowser": ("new-browser-tab", "New Browser"),
            "splitRight": ("split-right", "Split Right"), "splitDown": ("split-down", "Split Down"),
            "newWorkspace": ("new-workspace", "New Workspace"), "copyWorkingDirectory": (None, "Copy Working Directory"),
            "copyProjectRoot": (None, "Copy Project Root")}
PLACEMENTS = ("afterCurrent", "top", "end")


def builtin_id(value):
    return value[5:] if isinstance(value, str) and value.startswith("cmux.") else value


def text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def custom_actions(cwd):
    """cmux.json `actions` by id (a project's entries override the personal file's), as {id, kind, run, title, subtitle,
    target, palette, confirm, personal}. Types: builtin, command, agent, workspaceCommand; others are skipped."""
    files, out = config_files(cwd), {}
    for path in reversed(files):
        actions = load(path).get("actions")
        for ident, a in actions.items() if isinstance(actions, dict) else ():
            if not isinstance(a, dict):
                continue
            kind = a.get("type") or next((k for k in ("builtin", "agent", "command") if a.get(k)), None)
            if kind == "builtin":
                run = builtin_id(a.get("builtin"))
                run = run if run in BUILTINS else None
            elif kind == "command":
                run = text(a.get("command"))
            elif kind == "agent":
                run = text(a.get("agent")) and " ".join(filter(None, [text(a.get("agent")), text(a.get("args"))]))
            elif kind == "workspaceCommand":
                run = text(a.get("commandName")) or text(a.get("name")) or text(a.get("command"))
            else:
                run = None
            if run is None:
                continue
            out[ident] = {"id": ident, "kind": kind, "run": run, "title": text(a.get("title")) or ident,
                          "subtitle": text(a.get("subtitle")) or text(a.get("description")),
                          "target": "currentTerminal" if a.get("target") == "currentTerminal" else "newTabInCurrentPane",
                          "palette": a.get("palette") is not False, "confirm": a.get("confirm") is True, "personal": path == files[-1]}
    return out


def resolve_action(ident, actions):
    """An action by id: a cmux.json action, else a built-in such as `newWorkspace` or `cmux.splitRight`."""
    if ident in actions:
        return actions[ident]
    name = builtin_id(ident)
    if name in BUILTINS:
        return {"id": ident, "kind": "builtin", "run": name, "title": BUILTINS[name][1], "subtitle": None,
                "target": "newTabInCurrentPane", "palette": False, "confirm": False, "personal": True}
    return None


def cwd_matches(key, cwd):
    if "*" in key or "?" in key:
        return fnmatch.fnmatchcase(cwd, key)
    return cwd == key or cwd.startswith(key.rstrip("/") + "/")


def group_config(anchor_cwd):
    """The `workspaceGroups` settings for a group whose anchor works in `anchor_cwd` (Mac: `byCwd` keys are path
    prefixes, or globs with * or ?; the longest match wins; a project file overrides the personal one), as
    {color, placement, menu: [action dict or None for a separator]}."""
    files, entries, placement = config_files(anchor_cwd), {}, "afterCurrent"
    for path in reversed(files):
        groups = load(path).get("workspaceGroups")
        if not isinstance(groups, dict):
            continue
        placement = groups.get("newWorkspacePlacement") if groups.get("newWorkspacePlacement") in PLACEMENTS else placement
        by_cwd = groups.get("byCwd")
        for raw, entry in by_cwd.items() if isinstance(by_cwd, dict) else ():
            if isinstance(entry, dict) and raw.strip():
                key = os.path.expanduser(raw.strip())
                entries[key if "*" in key or "?" in key else os.path.normpath(key)] = entry
    best = max((k for k in entries if anchor_cwd and cwd_matches(k, anchor_cwd)), key=len, default=None)
    entry = entries.get(best, {})
    actions, menu = custom_actions(anchor_cwd), []
    for item in entry.get("contextMenu") or [] if isinstance(entry.get("contextMenu"), list) else []:
        if item in ("-", "separator") or (isinstance(item, dict) and item.get("type") == "separator"):
            if menu and menu[-1] is not None:
                menu.append(None)
            continue
        ident = item if isinstance(item, str) else item.get("action") if isinstance(item, dict) else None
        action = isinstance(ident, str) and resolve_action(ident.strip(), actions)
        if action:
            menu.append({**action, "title": text(item.get("title")) or action["title"]} if isinstance(item, dict) else action)
    while menu and menu[-1] is None:
        menu.pop()
    return {"color": text(entry.get("color")), "menu": menu,
            "placement": entry.get("newWorkspacePlacement") if entry.get("newWorkspacePlacement") in PLACEMENTS else placement}


def custom_commands(cwd):
    """`commands` from the nearest project cmux.json (or .cmux/cmux.json) above `cwd`, then ~/.config/cmux/cmux.json."""
    paths, user_file = config_files(cwd), user_config()
    out = []
    for path in paths:
        commands = load(path).get("commands")
        if commands is None:
            continue
        # shortcut: `workspace` layout commands are not supported yet; only `command` (sent to the focused terminal).
        for c in commands if isinstance(commands, list) else []:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not c["name"].strip():
                continue
            command, workspace = c.get("command"), c.get("workspace")
            if not (isinstance(command, str) and command.strip()) and not isinstance(workspace, dict):
                continue  # a command runs a `command` string or builds a `workspace`; anything else is skipped
            description = c.get("description")
            out.append({"name": c["name"], "command": command if isinstance(command, str) else None,
                        "workspace": workspace if isinstance(workspace, dict) and not isinstance(command, str) else None,
                        "restart": c.get("restart") if c.get("restart") in ("new", "recreate", "ignore", "confirm") else "confirm",
                        "confirm": c.get("confirm") is True, "base": os.path.dirname(os.path.dirname(path))
                        if os.path.basename(os.path.dirname(path)) == ".cmux" else os.path.dirname(path),
                        "description": description if isinstance(description, str) else None,
                        "global": path == user_file})  # a project's file is untrusted: its commands always confirm
    return out


class CommandPalette(Adw.Dialog):
    def __init__(self, items):
        """items: (title, subtitle, shortcut label, callback)."""
        super().__init__(content_width=600, content_height=440, title="Command Palette")
        self.items = items
        self.entry = Gtk.SearchEntry(placeholder_text="Search commands, workspaces and tabs", hexpand=True)
        self.entry.connect("search-changed", lambda _e: self.refilter())
        self.entry.connect("activate", lambda _e: self.run(self.list.get_selected_row() or self.list.get_row_at_index(0)))
        self.entry.connect("stop-search", lambda _e: self.close())
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        self.entry.add_controller(keys)
        self.list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.list.connect("row-activated", lambda _l, row: self.run(row))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        box.append(self.entry)
        box.append(Gtk.ScrolledWindow(child=self.list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.set_child(box)
        self.set_focus(self.entry)
        self.refilter()

    def refilter(self):
        query = self.entry.get_text().strip()
        scored = ((score(query, f"{t} {s}"), i) for i, (t, s, _k, _c) in enumerate(self.items))
        ranked = sorted(((v, i) for v, i in scored if v is not None), key=lambda p: -p[0])
        self.list.remove_all()
        for _value, index in ranked[:200]:
            title, subtitle, shortcut, _callback = self.items[index]
            row = Gtk.ListBoxRow()
            row.index = index
            line = Gtk.Box(spacing=12, margin_top=4, margin_bottom=4)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            text.append(Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END))
            if subtitle:
                text.append(Gtk.Label(label=subtitle, xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"]))
            line.append(text)
            if shortcut:
                line.append(Gtk.Label(label=shortcut, css_classes=["dim-label", "caption", "numeric"]))
            row.set_child(line)
            self.list.append(row)
        first = self.list.get_row_at_index(0)
        if first:
            self.list.select_row(first)

    def on_key(self, _controller, keyval, _code, _state):
        if keyval not in (Gdk.KEY_Down, Gdk.KEY_Up):
            return False
        current = self.list.get_selected_row()
        index = (current.get_index() if current else -1) + (1 if keyval == Gdk.KEY_Down else -1)
        row = self.list.get_row_at_index(max(index, 0))
        if row:
            self.list.select_row(row)
            row.grab_focus()
            self.entry.grab_focus_without_selecting()
        return True

    def run(self, row):
        if row is None:
            return
        callback = self.items[row.index][3]
        self.close()
        GLib.idle_add(lambda: callback() and False)
