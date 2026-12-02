"""Tasks: a To do / In progress / Done board per workspace, in the right sidebar.

Tasks live in the session's state file under the workspace's durable key (`workspace_info(ws_key(ws))["kanban"]`),
beside the workspace's status and checklist, which this board leaves alone. List order is the order on the board.
"""
import uuid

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
ACCENT_RING, WAITING_RING = rgba("rgba(74, 163, 255, 0.6)"), rgba("#ffb224")  # style.css accent and Waiting amber


def tasks(info):
    """The workspace's valid tasks, dropping malformed entries a hand edit may have left."""
    raw = info.get("kanban")
    if not isinstance(raw, list):
        return []
    clean = [t for t in raw if isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("title"), str)
             and t.get("column") in COLUMN_IDS]
    if len(clean) != len(raw):
        info["kanban"] = clean
    for t in clean:
        if "priority" in t and t["priority"] not in PRIORITY_IDS:
            del t["priority"]  # an unknown level from a hand edit: the task stays, without a priority
        if "tags" in t:
            known = [tag for tag in TAG_IDS if isinstance(t["tags"], list) and tag in t["tags"]]
            if known != t["tags"]:  # unknown, duplicate or misordered tags from a hand edit
                t["tags"] = known
            if not known:
                del t["tags"]
        if "description" in t and not (isinstance(t["description"], str) and t["description"].strip()):
            del t["description"]  # empty or not text from a hand edit
    return clean


def column(info, col):
    return [t for t in tasks(info) if t["column"] == col]


def add(info, title, col="todo"):
    title = title.strip()
    if not title or col not in COLUMN_IDS:
        return None
    task = {"id": uuid.uuid4().hex[:12], "title": title, "column": col}
    info["kanban"] = tasks(info) + [task]
    return task


def find(info, task_id):
    return next((t for t in tasks(info) if t["id"] == task_id), None)


def edit(info, task_id, title):
    task, title = find(info, task_id), title.strip()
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
    return True


def delete(info, task_id):
    before = tasks(info)
    info["kanban"] = [t for t in before if t["id"] != task_id]
    return len(info["kanban"]) != len(before)


def move(info, task_id, col, index=None):
    """Put the task in `col` at `index` among that column's tasks (None: at the end). Other columns keep their order."""
    task = find(info, task_id)
    if task is None or col not in COLUMN_IDS:
        return False
    rest = [t for t in tasks(info) if t is not task]
    target = [t for t in rest if t["column"] == col]
    index = len(target) if index is None else max(0, min(index, len(target)))
    task["column"] = col
    target.insert(index, task)
    info["kanban"] = [t for c in COLUMN_IDS for t in (target if c == col else [t for t in rest if t["column"] == c])]
    return True


def step(info, task_id, delta):
    """Move a task one place up (-1) or down (+1) in its column."""
    task = find(info, task_id)
    if task is None:
        return False
    position = [t["id"] for t in column(info, task["column"])].index(task_id) + delta
    return position >= 0 and move(info, task_id, task["column"], position)


class KanbanPanel(Gtk.Box):
    """Three columns side by side; a card dragged to another column takes that column's status."""

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_start=6, margin_end=6)
        self.win, self.key, self.shown = win, None, None
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"])
        self.append(self.title)
        self.columns = Gtk.Box(spacing=6, homogeneous=True, margin_bottom=6)
        self.append(Gtk.ScrolledWindow(child=self.columns, vexpand=True, vscrollbar_policy=Gtk.PolicyType.AUTOMATIC))

    def info(self):
        return self.win.workspace_info(self.key)

    def changed(self):
        self.win.save_state()
        self.refresh(force=True)
        self.win.tasks_changed()

    def refresh(self, force=False):
        ws = self.win.active_ws()
        if ws is None:  # no workspace: an empty board, never the last workspace's tasks
            self.key = self.shown = None
            self.title.set_label("No workspace")
            while child := self.columns.get_first_child():
                self.columns.remove(child)
            return
        key = ws_key(ws)
        data = (key, self.win.workspace_title(ws), repr(self.win.state["workspaces"].get(key, {}).get("kanban")))
        if data == self.shown and not force:
            return  # nothing changed: keep the widgets, so a drag or an open popover is not interrupted
        self.key, self.shown = key, data
        self.title.set_label(data[1])
        while child := self.columns.get_first_child():
            self.columns.remove(child)
        info = self.info()
        for col, label in COLUMNS:
            items = column(info, col)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=120,
                          css_classes=["kanban-column", f"kanban-{col}"])
            head = Gtk.Box(spacing=4)
            head.append(Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, css_classes=["heading"]))
            head.append(Gtk.Label(label=str(len(items)), css_classes=["dim-label", "caption"]))
            add_button = Gtk.Button(icon_name="list-add-symbolic", tooltip_text=f"New Task in {label}", css_classes=["flat", "circular"])
            add_button.update_property([Gtk.AccessibleProperty.LABEL], [f"New task in {label}"])
            add_button.connect("clicked", lambda b, col=col: self.win.prompt(
                b, "", "New task", lambda text, col=col: add(self.info(), text, col) and self.changed()))
            head.append(add_button)
            box.append(head)
            cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, vexpand=True)
            for index, task in enumerate(items):
                cards.append(self.card(task, index, len(items)))
            if not items:
                cards.append(Gtk.Label(label="Drop tasks here", css_classes=["dim-label", "caption"], margin_top=12))
            box.append(cards)
            # the whole column, empty space included, takes drops; GTK marks it :drop(active) while a card hovers
            drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
            drop.connect("drop", self.on_drop, cards, col)
            box.add_controller(drop)
            # G2 corners; the drop highlight is a border on the same outline
            self.columns.append(G2Bin(box, 10, lambda box=box: (ACCENT_RING, 2, None)
                                      if box.get_state_flags() & Gtk.StateFlags.DROP_ACTIVE else None))

    def card(self, task, index, count):
        card = Gtk.Box(spacing=2, css_classes=["card", "kanban-card"] + (["waiting"] if "waiting" in task.get("tags", []) else []))
        level = next((p for p in PRIORITIES if p[0] == task.get("priority")), None)
        if level:  # the workspace-style color stripe on the card's left edge
            card.append(Gtk.Box(width_request=4, css_classes=["kanban-stripe", stripe_class(COLORS[level[2]])]))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, margin_start=8, margin_top=6, margin_bottom=6)
        chips = [(f"Priority {level[1]}", level[1], f"priority-{level[0]}")] if level else []
        chips += [(f"Tag {label}", label, f"tag-{tag}") for tag, label, _ in TAGS if tag in task.get("tags", [])]
        if chips:
            row = Gtk.Box(spacing=4)
            for name, label, css in chips:
                chip = Gtk.Label(label=label, css_classes=["status-chip", css])
                chip.update_property([Gtk.AccessibleProperty.LABEL], [name])
                row.append(chip)
            text.append(row)
        text.append(Gtk.Label(label=task["title"], xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR))
        if task.get("description"):
            text.append(Gtk.Label(label=task["description"], xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                  lines=4, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"]))
        card.append(text)
        menu = Gtk.MenuButton(icon_name="view-more-symbolic", tooltip_text="Task Actions", valign=Gtk.Align.START, css_classes=["flat"])
        menu.update_property([Gtk.AccessibleProperty.LABEL], [f"Actions for {task['title']}"])
        info, ident = self.info, task["id"]
        entries = [("Edit…", lambda: self.win.prompt(card, task["title"], "Task", lambda text: edit(info(), ident, text) and self.changed())),
                   ("Description…", lambda: self.describe(task))]
        entries += [(f"Move to {label}", lambda c=c: move(info(), ident, c) and self.changed()) for c, label in COLUMNS if c != task["column"]]
        entries += [(f"Priority: {label}", lambda p=p: set_priority(info(), ident, p) and self.changed())
                    for p, label, _ in PRIORITIES if p != task.get("priority")]
        entries += [(f"{'Remove Tag' if tag in task.get('tags', []) else 'Tag'}: {label}",
                     lambda tag=tag: toggle_tag(info(), ident, tag) and self.changed()) for tag, label, _ in TAGS]
        if "priority" in task:
            entries.append(("No Priority", lambda: set_priority(info(), ident, None) and self.changed()))
        if index > 0:
            entries.append(("Move Up", lambda: step(info(), ident, -1) and self.changed()))
        if index < count - 1:
            entries.append(("Move Down", lambda: step(info(), ident, 1) and self.changed()))
        entries.append(("Delete", lambda: delete(info(), ident) and self.changed()))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        popover = Gtk.Popover(child=box)
        for label, fn in entries:
            button = Gtk.Button(label=label, css_classes=["flat"] + (["error"] if label == "Delete" else []))
            # after the popover closes: rebuilding the board destroys this button
            button.connect("clicked", lambda _b, fn=fn: (popover.popdown(), GLib.idle_add(lambda: fn() and False)))
            box.append(button)
        menu.set_popover(popover)
        card.append(menu)
        card.set_tooltip_text("Drag to another column to change its status, or use the ⋮ menu")
        card.set_cursor_from_name("grab")
        source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        source.connect("prepare", lambda *_: Gdk.ContentProvider.new_for_value(ident))
        source.connect("drag-begin", lambda src, _drag: (src.set_icon(Gtk.WidgetPaintable.new(card), 0, 0),
                                                          card.add_css_class("dragging")))
        source.connect("drag-end", lambda *_: card.remove_css_class("dragging"))
        card.add_controller(source)
        waiting = "waiting" in task.get("tags", [])

        def border():
            if waiting:
                return WAITING_RING, 1, [4, 3]
            line = card.get_color()  # a hairline in the text color, as Adwaita's card shadow edge
            line.alpha = 0.14
            return line, 1, None
        frame = G2Bin(card, 12, border)
        frame.task_id, frame.task_title = task["id"], task["title"]
        return frame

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

    def on_drop(self, _target, value, _x, y, cards, col):
        """Dropped on a column: the task takes that column's status and goes before the card under the pointer."""
        if find(self.info(), value) is None:
            return False
        index, child = 0, cards.get_first_child()
        while child is not None:  # cards above the pointer, not counting the dragged card itself
            ok, rect = child.compute_bounds(cards.get_parent())
            if getattr(child, "task_id", value) != value and ok and y > rect.get_y() + rect.get_height() / 2:
                index += 1
            child = child.get_next_sibling()
        moved = move(self.info(), value, col, index)
        GLib.idle_add(lambda: self.changed() and False)  # not inside the drop handler: rebuilding destroys the target
        return moved
