"""Tasks: a To do / In progress / Done board per workspace, in the right sidebar, as columns or as a list.

Tasks live in the session's state file under the workspace's durable key (`workspace_info(ws_key(ws))["kanban"]`),
beside the workspace's status and checklist, which this board leaves alone. Each task has a `number` and a `created_at`
time; a column lists its tasks oldest first, so the order is the order of creation. A Waiting task answered OK also gets
a `resolved_at` time; one answered Failed goes back to In progress and gets none.
"""
import copy
import uuid
from datetime import datetime

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .conn import ws_key
from .g2 import G2Bin, rgba
from .sidebar import COLORS, stripe_class

COLUMNS = [("todo", "To do"), ("doing", "In progress"), ("done", "Done")]
COLUMN_IDS = [c for c, _ in COLUMNS]
# Severity and urgency, most urgent first, in the workspace color presets so a card reads like a workspace stripe.
PRIORITIES = [("urgent", "Urgent", "Red"), ("high", "High", "Orange"), ("medium", "Medium", "Yellow"), ("low", "Low", "Blue")]
PRIORITY_IDS = [p for p, _, _ in PRIORITIES]
# Kind of work, any number per task, in workspace presets the priorities do not use.
# Waiting (on someone else's answer) is drawn apart from the colored tags: an outlined chip and a dashed card.
TAGS = [("feature", "Feature", "Teal"), ("bug", "Bug", "Pink"), ("idea", "Idea", "Purple"), ("doubt", "Doubt", "Gray"),
        ("waiting", "Waiting", "Amber")]
TAG_IDS = [t for t, _, _ in TAGS]
# How a Waiting card ended: OK moves it to Done, Failed back to In progress.
RESULTS = [("ok", "OK"), ("failed", "Failed")]
RESULT_IDS = [r for r, _ in RESULTS]
ACCENT_RING, WAITING_RING = rgba("rgba(74, 163, 255, 0.6)"), rgba("#ffb224")  # style.css accent and Waiting amber


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def when(task, key="created_at"):
    """The task's `created_at` (or `resolved_at`) time as a local aware datetime; None for a card made before times
    were recorded, or not resolved."""
    try:
        value = datetime.fromisoformat(task[key])
    except (KeyError, TypeError, ValueError):
        return None
    return value.astimezone()


def valid_number(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def tasks(info):
    """The workspace's valid tasks, and numbering the ones made before numbers existed in the order they are stored.
    What this build cannot show is kept, never deleted: a card it does not understand (a newer build, a hand edit) goes
    to the record's `kanban_rejected`, and a field value it replaces is kept in the card's `rejected`."""
    raw = info.get("kanban")
    if not isinstance(raw, list):
        return []
    clean = [t for t in raw if isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("title"), str)
             and t.get("column") in COLUMN_IDS]
    if len(clean) != len(raw):
        kept = info.setdefault("kanban_rejected", [])
        kept.extend(t for t in raw if t not in clean and t not in kept)  # aside in the file, not on the board
        info["kanban"] = clean

    def keep(task, field):
        task.setdefault("rejected", {}).setdefault(field, copy.deepcopy(task[field]))
    for t in clean:
        if "priority" in t and t["priority"] not in PRIORITY_IDS:
            keep(t, "priority")
            del t["priority"]  # an unknown level from a hand edit: the task stays, without a priority
        if "tags" in t:
            known = [tag for tag in TAG_IDS if isinstance(t["tags"], list) and tag in t["tags"]]
            if known != t["tags"]:  # unknown, duplicate or misordered tags from a hand edit
                if not isinstance(t["tags"], list) or any(tag not in TAG_IDS for tag in t["tags"]):
                    keep(t, "tags")
                t["tags"] = known
            if not known:
                del t["tags"]
        if "description" in t and not (isinstance(t["description"], str) and t["description"].strip()):
            if not isinstance(t["description"], str):
                keep(t, "description")
            del t["description"]  # empty or not text from a hand edit
        if "created_at" in t and when(t) is None:
            keep(t, "created_at")
            del t["created_at"]  # not a time
        if "result" in t and t["result"] not in RESULT_IDS:
            keep(t, "result")
            del t["result"]
        if "claim" in t and not (isinstance(t["claim"], dict) and isinstance(t["claim"].get("terminal"), str)):
            keep(t, "claim")
            del t["claim"]  # who is working on it: a hand edit left something this build cannot follow
        if "resolved_at" in t and (t.get("result") != "ok" or when(t, "resolved_at") is None):
            keep(t, "resolved_at")
            del t["resolved_at"]  # only an OK answer is a resolution, and it needs a real time
    following = max((t["number"] for t in clean if valid_number(t.get("number"))), default=0) + 1
    for t in clean:
        if not valid_number(t.get("number")):
            t["number"], following = following, following + 1
    return clean


def order_key(task):
    """Oldest first; a card without a time is older than any that has one, and numbers break ties."""
    created = when(task)
    return (created is not None, created.timestamp() if created else 0, task["number"])


def column(info, col):
    return sorted((t for t in tasks(info) if t["column"] == col), key=order_key)


def add(info, title, col="todo"):
    title = " ".join(title.split())  # one line: a newline would break the card and `cmux-gtk tasks list`
    if not title or col not in COLUMN_IDS:
        return None
    existing = tasks(info)
    # shortcut: the next number is the highest plus one, so deleting the newest card frees its number; keep a counter if that matters.
    number = max((t["number"] for t in existing), default=0) + 1
    task = {"id": uuid.uuid4().hex[:12], "title": title, "column": col, "number": number, "created_at": now()}
    info["kanban"] = existing + [task]
    return task


def orphans(workspaces, live_keys):
    """Boards of workspaces that no longer exist: [(key, valid task count)], biggest first. Nothing is read destructively."""
    found = []
    for key, info in workspaces.items():
        if key in live_keys or not isinstance(info, dict):
            continue
        count = len(tasks(copy.deepcopy(info)))
        if count:
            found.append((key, count))
    return sorted(found, key=lambda item: -item[1])


def adopt(info, source):
    """Add a copy of `source`'s cards to `info`'s board, numbered after the existing ones; `source` is never changed.
    A card already there (same id and title) is skipped, so adopting twice adds nothing; the same id with other content
    gets a new id. Returns how many were added."""
    existing = tasks(info)
    have = {(t["id"], t["title"]) for t in existing}
    ids = {t["id"] for t in existing}
    number = max((t["number"] for t in existing), default=0)
    added = []
    for card in sorted(tasks(copy.deepcopy(source)), key=order_key):
        if (card["id"], card["title"]) in have:
            continue
        if card["id"] in ids:
            card["id"] = uuid.uuid4().hex[:12]
        number += 1
        card["number"] = number
        ids.add(card["id"])
        added.append(card)
    if added:
        info["kanban"] = existing + added
    return len(added)


def find(info, task_id):
    return next((t for t in tasks(info) if t["id"] == task_id), None)


def edit(info, task_id, title):
    task, title = find(info, task_id), " ".join(title.split())
    if task is None or not title:
        return False
    task["title"] = title
    return True


def set_description(info, task_id, text):
    """Set the task's plain-text description; blank text clears it."""
    task = find(info, task_id)
    if task is None or not isinstance(text, str):
        return False
    if text.strip():
        task["description"] = text.strip()
    else:
        task.pop("description", None)
    return True


def set_priority(info, task_id, priority):
    """Set the task's priority, or clear it with None."""
    task = find(info, task_id)
    if task is None or (priority is not None and priority not in PRIORITY_IDS):
        return False
    if priority is None:
        task.pop("priority", None)
    else:
        task["priority"] = priority
    return True


def toggle_tag(info, task_id, tag):
    """Add the tag to the task, or remove it if the task has it. Tags keep the TAGS order."""
    task = find(info, task_id)
    if task is None or tag not in TAG_IDS:
        return False
    have = set(task.get("tags", [])) ^ {tag}
    task["tags"] = [t for t in TAG_IDS if t in have]
    if not task["tags"]:
        del task["tags"]
    if tag == "waiting" and "waiting" in have:
        forget_answer(task)  # waiting again: the last answer no longer applies
    return True


def forget_answer(task):
    """Drop a Waiting card's last answer: the result and, for an OK, the time it was resolved."""
    task.pop("result", None)
    task.pop("resolved_at", None)


def resolve(info, task_id, result):
    """A Waiting card got its answer. OK moves it to Done and records the time it was resolved; Failed sends it back to
    In progress and records no time. Either way it stops waiting and keeps the result. False for a card that is not
    waiting."""
    task = find(info, task_id)
    if task is None or result not in RESULT_IDS or "waiting" not in task.get("tags", []):
        return False
    tags = [t for t in task["tags"] if t != "waiting"]
    if tags:
        task["tags"] = tags
    else:
        del task["tags"]
    task["result"] = result
    task["column"] = "done" if result == "ok" else "doing"
    if result == "ok":
        task["resolved_at"] = now()
        task.pop("claim", None)
    return True


def clear_result(info, task_id):
    task = find(info, task_id)
    had = task is not None and "result" in task
    if had:
        forget_answer(task)
    return had


def delete(info, task_id):
    before = tasks(info)
    info["kanban"] = [t for t in before if t["id"] != task_id]
    return len(info["kanban"]) != len(before)


def move(info, task_id, col):
    """Give the task `col`'s status. Its place in the column is fixed by its creation time. A task that is Done is
    nobody's work any more, so it loses its claim."""
    task = find(info, task_id)
    if task is None or col not in COLUMN_IDS:
        return False
    task["column"] = col
    if col == "done":
        task.pop("claim", None)
    return True


def claim(info, task_id, terminal, agent):
    """Record that the agent in `terminal` works on the task, and put it In progress."""
    task = find(info, task_id)
    if task is None or not terminal:
        return False
    task["claim"] = {"terminal": terminal, "agent": " ".join(str(agent or "agent").split())[:40], "at": now()}
    task["column"] = "doing"
    return True


def release(info, task_id):
    task = find(info, task_id)
    had = task is not None and "claim" in task
    if had:
        del task["claim"]
    return had


def claimed_by(info, terminals):
    """The tasks in progress claimed by a terminal, given all the ids it goes by, oldest first."""
    return [t for t in column(info, "doing") if t.get("claim", {}).get("terminal") in terminals]


def date_text(task, key="created_at"):
    moment = when(task, key)
    return moment and moment.strftime("%d/%m/%Y")


def time_text(task, key="created_at"):
    moment = when(task, key)
    return moment and moment.strftime("%H:%M")


def stamps(task, wide):
    """The caption lines of a card: when it was created (a list row shows that beside its title) and, once an OK
    answered it, when it was resolved."""
    keys = [("Resolved", "resolved_at")] if wide else [("Created", "created_at"), ("Resolved", "resolved_at")]
    return [f"{name} {date_text(task, key)} {time_text(task, key)}" for name, key in keys if when(task, key)]


class KanbanPanel(Gtk.Box):
    """The board: three columns side by side, or a list of status sections. A card dragged to another column or
    section takes its status."""

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_start=6, margin_end=6)
        self.win, self.key, self.shown = win, None, None
        self.collapsed, self.query, self.tag_filter, self.prio_filter = {"done"}, "", "", ""  # list view state
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"])
        self.append(self.title)
        self.search = Gtk.SearchEntry(placeholder_text="Filter tasks", hexpand=True)
        self.search.update_property([Gtk.AccessibleProperty.LABEL], ["Filter tasks by text or number"])
        self.search.connect("search-changed", self.on_filter)
        self.tag_drop = Gtk.DropDown.new_from_strings(["All tags"] + [label for _t, label, _c in TAGS])
        self.prio_drop = Gtk.DropDown.new_from_strings(["Any priority"] + [label for _p, label, _c in PRIORITIES])
        self.tag_drop.update_property([Gtk.AccessibleProperty.LABEL], ["Filter by tag"])
        self.prio_drop.update_property([Gtk.AccessibleProperty.LABEL], ["Filter by priority"])
        for drop in (self.tag_drop, self.prio_drop):
            drop.connect("notify::selected", self.on_filter)
        self.filters = Gtk.Box(spacing=6, visible=False)
        for widget in (self.search, self.tag_drop, self.prio_drop):
            self.filters.append(widget)
        self.append(self.filters)
        self.columns = Gtk.Box(spacing=6, homogeneous=True, margin_bottom=6)  # holds either layout
        self.append(Gtk.ScrolledWindow(child=self.columns, vexpand=True, vscrollbar_policy=Gtk.PolicyType.AUTOMATIC))

    def info(self):
        return self.win.workspace_info(self.key)

    def view(self):
        return "list" if self.win.settings.get("tasks_view") == "list" else "columns"

    def changed(self):
        self.win.save_state()
        self.refresh(force=True)
        self.win.tasks_changed()

    def on_filter(self, *_):
        self.query = self.search.get_text().strip().lower()
        tag, prio = self.tag_drop.get_selected(), self.prio_drop.get_selected()
        self.tag_filter = TAGS[tag - 1][0] if tag else ""
        self.prio_filter = PRIORITIES[prio - 1][0] if prio else ""
        self.refresh(force=True)

    def matches(self, task):
        if self.tag_filter and self.tag_filter not in task.get("tags", []):
            return False
        if self.prio_filter and task.get("priority") != self.prio_filter:
            return False
        query = self.query
        return (not query or query in task["title"].lower() or query in task.get("description", "").lower()
                or query.lstrip("#") == str(task["number"]))

    def refresh(self, force=False):
        ws = self.win.active_ws()
        mode = self.view()
        self.filters.set_visible(mode == "list")
        self.columns.set_orientation(Gtk.Orientation.HORIZONTAL if mode == "columns" else Gtk.Orientation.VERTICAL)
        self.columns.set_homogeneous(mode == "columns")
        if ws is None:  # no workspace: an empty board, never the last workspace's tasks
            self.key = self.shown = None
            self.title.set_label("No workspace")
            while child := self.columns.get_first_child():
                self.columns.remove(child)
            return
        key = ws_key(ws)
        data = (key, self.win.workspace_title(ws), repr(self.win.state["workspaces"].get(key, {}).get("kanban")), mode,
                tuple(sorted(self.collapsed)), self.query, self.tag_filter, self.prio_filter)
        if data == self.shown and not force:
            return  # nothing changed: keep the widgets, so a drag or an open popover is not interrupted
        self.key, self.shown = key, data
        self.title.set_label(data[1])
        while child := self.columns.get_first_child():
            self.columns.remove(child)
        info = self.info()
        for col, label in COLUMNS:
            items = column(info, col)
            total = len(items)
            if mode == "list":
                items = [t for t in items if self.matches(t)]
            self.columns.append(self.section(col, label, items, total, mode == "list"))

    def section(self, col, label, items, total, wide):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=120,
                      css_classes=["kanban-column", f"kanban-{col}"])
        head = Gtk.Box(spacing=4)
        counter = Gtk.Label(label=str(total) if len(items) == total else f"{len(items)}/{total}", css_classes=["dim-label", "caption"])
        collapsed = wide and col in self.collapsed
        if wide:  # a list section folds away; its header is the button
            title = Gtk.Box(spacing=4, hexpand=True)
            title.append(Gtk.Image(icon_name="cmux-pan-end-symbolic" if collapsed else "cmux-pan-down-symbolic"))
            title.append(Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, css_classes=["heading"]))
            fold = Gtk.Button(child=title, hexpand=True, css_classes=["flat", "kanban-fold"],
                              tooltip_text=f"{'Expand' if collapsed else 'Collapse'} {label}")
            fold.update_property([Gtk.AccessibleProperty.LABEL], [f"{label}, {'collapsed' if collapsed else 'expanded'}"])
            fold.connect("clicked", lambda _b, col=col: (self.collapsed.symmetric_difference_update({col}), self.refresh(force=True)))
            head.append(fold)
        else:
            head.append(Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, css_classes=["heading"]))
        head.append(counter)
        add_button = Gtk.Button(icon_name="cmux-list-add-symbolic", tooltip_text=f"New Task in {label}", css_classes=["flat", "circular"])
        add_button.update_property([Gtk.AccessibleProperty.LABEL], [f"New task in {label}"])
        add_button.connect("clicked", lambda b, col=col: self.win.prompt(
            b, "", "New task", lambda text, col=col: add(self.info(), text, col) and self.changed()))
        head.append(add_button)
        box.append(head)
        cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, vexpand=not wide, visible=not collapsed)
        for task in items:
            cards.append(self.card(task, wide))
        if not items:
            cards.append(Gtk.Label(label="No matching tasks" if total else "Drop tasks here", css_classes=["dim-label", "caption"], margin_top=12))
        box.append(cards)
        # the whole section, empty space included, takes drops; GTK marks it :drop(active) while a card hovers
        drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        drop.connect("drop", self.on_drop, col)
        box.add_controller(drop)
        # G2 corners; the drop highlight is a border on the same outline
        return G2Bin(box, 10, lambda box=box: (ACCENT_RING, 2, None) if box.get_state_flags() & Gtk.StateFlags.DROP_ACTIVE else None)

    def chips(self, task):
        level = next((p for p in PRIORITIES if p[0] == task.get("priority")), None)
        result = next((r for r in RESULTS if r[0] == task.get("result")), None)
        chips = [(f"Card {task['number']}", f"#{task['number']}", "task-number")]
        chips += [(f"Priority {level[1]}", level[1], f"priority-{level[0]}")] if level else []
        chips += [(f"Tag {label}", label, f"tag-{tag}") for tag, label, _ in TAGS if tag in task.get("tags", [])]
        chips += [(f"Result {result[1]}", result[1], f"result-{result[0]}")] if result else []
        row = Adw.WrapBox(child_spacing=4, line_spacing=4)  # a narrow column wraps its chips
        for name, label, css in chips:
            chip = Gtk.Label(label=label, css_classes=["status-chip", css])
            chip.update_property([Gtk.AccessibleProperty.LABEL], [name])
            row.append(chip)
        return row

    def card(self, task, wide=False):
        ident, info = task["id"], self.info
        waiting = "waiting" in task.get("tags", [])
        card = Gtk.Box(spacing=2, css_classes=["card", "kanban-card"] + (["waiting"] if waiting else []), focusable=True)
        level = next((p for p in PRIORITIES if p[0] == task.get("priority")), None)
        if level:  # the workspace-style color stripe on the card's left edge
            card.append(Gtk.Box(width_request=4, css_classes=["kanban-stripe", stripe_class(COLORS[level[2]])]))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, margin_start=8, margin_top=6, margin_bottom=6)
        title = Gtk.Label(label=task["title"], xalign=0, hexpand=True, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        description = task.get("description")
        if wide:  # list row: title and date, then chips and a one-line preview
            top = Gtk.Box(spacing=8)
            top.append(title)
            if date_text(task):
                top.append(Gtk.Label(label=f"{date_text(task)} {time_text(task)}", valign=Gtk.Align.START, css_classes=["dim-label", "caption"]))
            text.append(top)
            text.append(self.chips(task))
            if description:
                text.append(Gtk.Label(label=" ".join(description.split()), xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                      css_classes=["dim-label", "caption"]))
        else:
            text.append(self.chips(task))
            text.append(title)
            if description:
                # Pango counts `lines` per paragraph, so the breaks go: the eye shows the text as written
                text.append(Gtk.Label(label=" ".join(description.split()), xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                      lines=3, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"]))
        for line in stamps(task, wide):
            text.append(Gtk.Label(label=line, xalign=0, wrap=True, css_classes=["dim-label", "caption"]))
        claim = task.get("claim")
        if claim:  # who works on it: a click goes to that terminal
            alive = self.win.terminal_surface(claim["terminal"]) is not None
            who = Gtk.Button(label=f"● {claim.get('agent') or 'agent'}" + ("" if alive else " (gone)"), halign=Gtk.Align.START,
                             sensitive=alive, css_classes=["flat", "caption"],
                             tooltip_text="Go to the terminal working on this task" if alive else "That terminal is closed")
            who.update_property([Gtk.AccessibleProperty.LABEL], [f"Go to the agent working on {task['title']}"])
            who.connect("clicked", lambda _b, t=claim["terminal"]: self.win.focus_terminal(t))
            text.append(who)
        if waiting:  # the card's answer comes back from here: OK finishes it, Failed sends it back to work
            answer = Gtk.Box(spacing=4)
            for result, label, css in (("ok", "✓ OK", "resolve-ok"), ("failed", "✗ Failed", "resolve-failed")):
                button = Gtk.Button(label=label, css_classes=["flat", "caption", css],
                                    tooltip_text="It worked: move to Done" if result == "ok" else "It did not work: back to In progress")
                button.update_property([Gtk.AccessibleProperty.LABEL], [f"Mark {task['title']} as {result}"])
                button.connect("clicked", lambda _b, result=result: GLib.idle_add(  # after the click: the board rebuilds
                    lambda: resolve(info(), ident, result) and self.changed() and False))
                answer.append(button)
            text.append(answer)
        card.append(text)
        eye = Gtk.MenuButton(icon_name="cmux-view-reveal-symbolic", tooltip_text="Show Task", valign=Gtk.Align.START, css_classes=["flat"])
        eye.update_property([Gtk.AccessibleProperty.LABEL], [f"Show details of {task['title']}"])
        eye.set_create_popup_func(lambda button: button.set_popover(self.details(task)))
        menu = Gtk.MenuButton(icon_name="cmux-view-more-symbolic", tooltip_text="Task Actions", valign=Gtk.Align.START, css_classes=["flat"])
        menu.update_property([Gtk.AccessibleProperty.LABEL], [f"Actions for {task['title']}"])
        entries = [("Edit…", lambda: self.win.prompt(card, task["title"], "Task", lambda text: edit(info(), ident, text) and self.changed())),
                   ("Description…", lambda: self.describe(task))]
        entries += [(f"Move to {label}", lambda c=c: move(info(), ident, c) and self.changed()) for c, label in COLUMNS if c != task["column"]]
        if waiting:
            entries += [(f"Resolve: {label}", lambda r=r: resolve(info(), ident, r) and self.changed()) for r, label in RESULTS]
        if "claim" in task:
            entries.append(("Release Claim", lambda: release(info(), ident) and self.changed()))
        if "result" in task:
            entries.append(("Clear Result", lambda: clear_result(info(), ident) and self.changed()))
        entries += [(f"Priority: {label}", lambda p=p: set_priority(info(), ident, p) and self.changed())
                    for p, label, _ in PRIORITIES if p != task.get("priority")]
        entries += [(f"{'Remove Tag' if tag in task.get('tags', []) else 'Tag'}: {label}",
                     lambda tag=tag: toggle_tag(info(), ident, tag) and self.changed()) for tag, label, _ in TAGS]
        if "priority" in task:
            entries.append(("No Priority", lambda: set_priority(info(), ident, None) and self.changed()))
        entries.append(("Delete", lambda: delete(info(), ident) and self.changed()))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        popover = Gtk.Popover(child=box)
        for label, fn in entries:
            button = Gtk.Button(label=label, css_classes=["flat"] + (["error"] if label == "Delete" else []))
            # after the popover closes: rebuilding the board destroys this button
            button.connect("clicked", lambda _b, fn=fn: (popover.popdown(), GLib.idle_add(lambda: fn() and False)))
            box.append(button)
        menu.set_popover(popover)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL, valign=Gtk.Align.START)
        actions.append(eye)
        actions.append(menu)
        card.append(actions)
        card.set_tooltip_text("Drag to another column to change its status, or use the ⋮ menu. Enter shows the task.")
        card.set_cursor_from_name("grab")
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, keyval, *_: (eye.popup(), True)[1] if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) else False)
        card.add_controller(keys)
        source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        source.connect("prepare", lambda *_: Gdk.ContentProvider.new_for_value(ident))
        source.connect("drag-begin", lambda src, _drag: (src.set_icon(Gtk.WidgetPaintable.new(card), 0, 0),
                                                          card.add_css_class("dragging")))
        source.connect("drag-end", lambda *_: card.remove_css_class("dragging"))
        card.add_controller(source)

        def border():
            if waiting:
                return WAITING_RING, 1, [4, 3]
            line = card.get_color()  # a hairline in the text color, as Adwaita's card shadow edge
            line.alpha = 0.14
            return line, 1, None
        frame = G2Bin(card, 12, border)
        frame.task_id, frame.task_title = ident, task["title"]
        return frame

    def details(self, task):
        """The open card: number, name, date, time, status and the whole description. A click outside or the close
        button dismisses it."""
        popover = Gtk.Popover(autohide=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, width_request=300,
                      margin_top=10, margin_bottom=10, margin_start=12, margin_end=12)
        head = Gtk.Box(spacing=6)
        head.append(Gtk.Label(label=f"#{task['number']}  {task['title']}", xalign=0, hexpand=True, wrap=True,
                              wrap_mode=Pango.WrapMode.WORD_CHAR, css_classes=["title-4"]))  # not .heading: a Done column colors that
        close = Gtk.Button(icon_name="cmux-window-close-symbolic", tooltip_text="Close", valign=Gtk.Align.START, css_classes=["flat", "circular"])
        close.connect("clicked", lambda _b: popover.popdown())
        head.append(close)
        box.append(head)
        facts = Gtk.Grid(column_spacing=12, row_spacing=2)
        status = dict(COLUMNS)[task["column"]]
        resolved = [("Resolved", f"{date_text(task, 'resolved_at')} {time_text(task, 'resolved_at')}")] if when(task, "resolved_at") else []
        for row, (name, value) in enumerate((("Date", date_text(task) or "before dates were recorded"),
                                             ("Time", time_text(task) or "—"), *resolved, ("Status", status))):
            facts.attach(Gtk.Label(label=name, xalign=0, css_classes=["dim-label"]), 0, row, 1, 1)
            facts.attach(Gtk.Label(label=value, xalign=0), 1, row, 1, 1)
        box.append(facts)
        box.append(self.chips(task))
        box.append(Gtk.Separator())
        body = Gtk.Label(label=task.get("description") or "No description", xalign=0, yalign=0, wrap=True, selectable=True,
                         wrap_mode=Pango.WrapMode.WORD_CHAR, css_classes=[] if task.get("description") else ["dim-label"])
        box.append(Gtk.ScrolledWindow(child=body, propagate_natural_height=True, max_content_height=320,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER))
        popover.set_child(box)
        # a selectable label would take the first focus and show its whole text selected
        popover.connect("map", lambda _p: close.grab_focus())
        return popover

    def describe(self, task):
        """Plain-text description in a multi-line dialog, like the workspace description."""
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                            top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        view.get_buffer().set_text(task.get("description") or "")
        dialog = Adw.AlertDialog(heading="Task Description", body=task["title"],
                                 extra_child=Gtk.ScrolledWindow(child=view, min_content_height=100, css_classes=["card"]))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def done(_dialog, response):
            buf = view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            if response == "save" and set_description(self.info(), task["id"], text):
                self.changed()
        dialog.connect("response", done)
        dialog.present(self.win)

    def on_drop(self, _target, value, _x, _y, col):
        """Dropped on a column or section: the task takes that status; its place follows its creation time."""
        if find(self.info(), value) is None:
            return False
        moved = move(self.info(), value, col)
        GLib.idle_add(lambda: self.changed() and False)  # not inside the drop handler: rebuilding destroys the target
        return moved
