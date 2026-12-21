"""Log: what each session did, decided and left open, per workspace, beside the Tasks board, so the next session picks up where this one stopped.

Entries live in the same state file as the board, under the workspace's durable key (`workspace_info(ws_key(ws))["log"]`),
newest first. Agents write and read them with `cmux-gtk log add|list|delete`.
"""
import uuid
from datetime import datetime

from gi.repository import Adw, Gtk, Pango

from .conn import ws_key


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def entries(info):
    """The valid entries, newest first; what this build cannot read is left in the file untouched."""
    raw = info.get("log")
    if not isinstance(raw, list):
        return []
    good = [e for e in raw if isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("text"), str)]
    return [e for _i, e in sorted(enumerate(good), key=lambda p: (str(p[1].get("at", "")), p[0]), reverse=True)]


def add(info, text):
    text = text.strip()
    if not text:
        return None
    entry = {"id": uuid.uuid4().hex[:12], "at": now(), "text": text}
    info["log"] = [*(info.get("log") if isinstance(info.get("log"), list) else []), entry]
    return entry


def delete(info, entry_id):
    before = info.get("log") if isinstance(info.get("log"), list) else []
    info["log"] = [e for e in before if not (isinstance(e, dict) and e.get("id") == entry_id)]
    return len(info["log"]) != len(before)


def restore(info, entry):
    """Put a deleted entry back (undo)."""
    info["log"] = [*(info.get("log") if isinstance(info.get("log"), list) else []), entry]


def stamp(entry):
    try:
        return datetime.fromisoformat(entry["at"]).astimezone().strftime("%d/%m/%Y %H:%M")
    except (KeyError, TypeError, ValueError):
        return "no date"


class LogPanel(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_start=6, margin_end=6)
        self.win, self.key, self.shown = win, None, None
        head = Gtk.Box(spacing=6)
        self.title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"])
        head.append(self.title)
        new = Gtk.Button(icon_name="cmux-list-add-symbolic", tooltip_text="New Log Entry", css_classes=["flat", "circular"])
        new.update_property([Gtk.AccessibleProperty.LABEL], ["New log entry"])
        new.connect("clicked", lambda _b: self.write())
        head.append(new)
        self.append(head)
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_bottom=6)
        self.empty = Gtk.Label(label="No log entries yet. Ask the agent to save a session summary, or add one with +.",
                               wrap=True, css_classes=["dim-label", "caption"], margin_top=12)
        self.append(Gtk.ScrolledWindow(child=self.list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))

    def info(self):
        return self.win.workspace_info(self.key)

    def changed(self):
        self.win.save_state()
        self.refresh(force=True)

    def refresh(self, force=False):
        ws = self.win.active_ws()
        if ws is None:
            self.key = self.shown = None
            self.title.set_label("No workspace")
            while child := self.list.get_first_child():
                self.list.remove(child)
            return
        key = ws_key(ws)
        data = (key, self.win.workspace_title(ws), repr(self.win.state["workspaces"].get(key, {}).get("log")))
        if data == self.shown and not force:
            return
        self.key, self.shown = key, data
        self.title.set_label(data[1])
        while child := self.list.get_first_child():
            self.list.remove(child)
        found = entries(self.info())
        for entry in found:
            self.list.append(self.card(entry))
        if not found:
            self.list.append(self.empty)

    def card(self, entry):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, css_classes=["card"],
                      margin_start=1, margin_end=1)
        top = Gtk.Box(spacing=2, margin_start=10, margin_top=4)
        top.append(Gtk.Label(label=stamp(entry), xalign=0, hexpand=True, css_classes=["dim-label", "caption"]))
        copy = Gtk.Button(icon_name="cmux-edit-copy-symbolic", tooltip_text="Copy Entry", css_classes=["flat", "circular"])
        copy.update_property([Gtk.AccessibleProperty.LABEL], ["Copy log entry"])
        copy.connect("clicked", lambda _b: (self.win.get_clipboard().set(entry["text"]), self.win.toast("Copied")))
        trash = Gtk.Button(icon_name="cmux-user-trash-symbolic", tooltip_text="Delete Entry", css_classes=["flat", "circular"])
        trash.update_property([Gtk.AccessibleProperty.LABEL], ["Delete log entry"])
        trash.connect("clicked", lambda _b: self.remove(entry))
        top.append(copy)
        top.append(trash)
        box.append(top)
        box.append(Gtk.Label(label=entry["text"], xalign=0, wrap=True, selectable=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                             margin_start=10, margin_end=10, margin_bottom=8))
        return box

    def remove(self, entry):
        key = self.key
        if delete(self.info(), entry["id"]):
            self.changed()
            self.win.toast("Log entry deleted", ("Undo", lambda: (restore(self.win.workspace_info(key), entry), self.changed())))

    def write(self):
        """A multi-line dialog, like the task description."""
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                            top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        dialog = Adw.AlertDialog(heading="New Log Entry", body="What was done, decided, and what is left.",
                                 extra_child=Gtk.ScrolledWindow(child=view, min_content_height=140, css_classes=["card"]))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def done(_dialog, response):
            buf = view.get_buffer()
            if response == "save" and add(self.info(), buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)):
                self.changed()
        dialog.connect("response", done)
        dialog.present(self.win)
