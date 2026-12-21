"""The notification log behind the bell popover and each card's latest notification text.

The server keeps only unread markers on tabs; titles and bodies arrive once as `notification` events, so this window
keeps them, newest first.
"""
import shutil
import time

from gi.repository import Adw, Gio, GLib, Gtk, Pango

LIMIT = 200


def play_sound():
    """The desktop's "new message" sound from its sound theme, when libcanberra's player is installed."""
    if shutil.which("canberra-gtk-play"):
        Gio.Subprocess.new(["canberra-gtk-play", "-i", "message-new-instant", "-d", "cmux"], Gio.SubprocessFlags.NONE)


def ago(seconds):
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


class NotificationCenter:
    def __init__(self, win):
        self.win, self.items = win, []

    def add(self, ev, workspace_key):
        self.items.insert(0, {"id": ev["notification"], "title": ev.get("title") or "", "body": ev.get("body") or "",
                              "level": ev.get("level") or "info", "surface": ev.get("surface"),
                              "workspace": workspace_key, "time": time.time(), "read": False})
        del self.items[LIMIT:]
        self.win.on_notifications_changed()

    def latest_text(self, workspace_key):
        item = next((i for i in self.items if i["workspace"] == workspace_key), None)
        return item and (item["body"] or item["title"])

    def unread(self):
        return [i for i in self.items if not i["read"]]

    def find(self, nid):
        return next((i for i in self.items if i["id"] == nid), None)

    def set_read(self, items, read=True):
        changed = [i for i in items if i["read"] != read]
        for item in changed:
            item["read"] = read
            if read:  # a desktop notification for something already seen is noise
                self.win.app.withdraw_notification(f"cmux-{self.win.session}-{item['id']}")
        if changed:
            self.win.on_notifications_changed()

    def mark_surface_read(self, surface):
        self.set_read([i for i in self.items if i["surface"] == surface])

    def clear(self):
        self.set_read(self.items)  # withdraws the desktop notifications of unread items
        self.items.clear()
        self.win.on_notifications_changed()


class NotificationsPopover(Gtk.Popover):
    def __init__(self, win):
        super().__init__(css_classes=["notifications-popover"])
        self.win = win
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list-separate"])
        self.list.connect("row-activated", lambda _l, row: self.open(row.nid))
        self.empty = Adw.StatusPage(icon_name="cmux-preferences-system-notifications-symbolic", title="No notifications",
                                    css_classes=["compact"])
        actions = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        for label, fn in (("Mark All Read", win.act_mark_all_read), ("Clear All", win.act_clear_notifications)):
            button = Gtk.Button(label=label, css_classes=["flat"])
            button.connect("clicked", lambda _b, fn=fn: fn())
            actions.append(button)
        self.stack = Gtk.Stack(vhomogeneous=False)
        self.stack.add_named(Gtk.ScrolledWindow(child=self.list, propagate_natural_height=True, max_content_height=520,
                                                hscrollbar_policy=Gtk.PolicyType.NEVER), "list")
        self.stack.add_named(self.empty, "empty")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=380)
        header = Gtk.Box()
        header.append(Gtk.Label(label="Notifications", xalign=0, hexpand=True, css_classes=["heading"]))
        header.append(actions)
        box.append(header)
        box.append(self.stack)
        self.set_child(box)
        self.connect("show", lambda _p: self.rebuild())

    def rebuild(self):
        self.list.remove_all()
        center, now = self.win.notifications, time.time()
        for item in center.items:
            row = Gtk.ListBoxRow(activatable=True)
            row.nid = item["id"]
            grid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6, margin_start=8, margin_end=8)
            top = Gtk.Box(spacing=6)
            dot = Gtk.Label(label="●", css_classes=["unread-dot"], visible=not item["read"])
            top.append(dot)
            top.append(Gtk.Label(label=item["title"], xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                                 css_classes=["heading"] + (["error"] if item["level"] == "error" else
                                                            ["warning"] if item["level"] == "warning" else [])))
            top.append(Gtk.Label(label=ago(now - item["time"]), css_classes=["dim-label", "caption"]))
            grid.append(top)
            if item["body"]:
                grid.append(Gtk.Label(label=item["body"], xalign=0, wrap=True, lines=3, ellipsize=Pango.EllipsizeMode.END,
                                      wrap_mode=Pango.WrapMode.WORD_CHAR))
            where = self.win.workspace_name(item["workspace"])
            if where:
                grid.append(Gtk.Label(label=where, xalign=0, css_classes=["dim-label", "caption"]))
            row.set_child(grid)
            self.list.append(row)
        self.stack.set_visible_child_name("list" if center.items else "empty")

    def open(self, nid):
        self.popdown()
        GLib.idle_add(lambda: self.win.open_notification(nid) and False)
