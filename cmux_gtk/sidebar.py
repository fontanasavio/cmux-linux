"""Workspace cards for the left sidebar, with the Mac card's lines: title and unread badge, agent state, latest notification,
description, linked PR, listening ports, and branch • directory. A group's anchor card is drawn as the group header."""
import os

from gi.repository import Adw, Gdk, Gtk, Pango
from gi.repository.GLib import markup_escape_text as esc

from . import theme
from .conn import tabs_of, unread, ws_key
from .g2 import G2Bin, rgba
from .notifications import ago
from .panes import drag_source, drop_target, parse_payload, payload

COLORS = {"Red": "#e5484d", "Orange": "#f76b15", "Yellow": "#ffc53d", "Green": "#30a46c", "Teal": "#12a594",
          "Blue": "#0090ff", "Purple": "#8e4ec6", "Pink": "#d6409f", "Gray": "#8b8d98"}
PR_STATES = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}


def color_hex(value):
    """A preset name (any case) or a CSS color, as `#rrggbb`; None when it is neither."""
    if not isinstance(value, str):
        return None
    preset = {k.lower(): v for k, v in COLORS.items()}.get(value.strip().lower())
    return preset or theme.hex_color(value.strip())


def stripe_class(color):
    return "stripe-" + color.lstrip("#")


def stripe_css(colors):
    # Painted with CSS rather than cairo, so python3-gi-cairo is not needed.
    return "".join(f".{stripe_class(c)} {{ background: {c}; border-radius: 2px; }}" for c in colors)


STRIPE_CSS = stripe_css(COLORS.values())
_custom_colors, _custom_provider = set(), None


def ensure_color(color):
    """CSS for a color outside the presets (cmux.json may set any hex), added once per color."""
    global _custom_provider
    if color in COLORS.values() or color in _custom_colors:
        return
    _custom_colors.add(color)
    if _custom_provider is None:
        _custom_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), _custom_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _custom_provider.load_from_string(stripe_css(_custom_colors))


def short_path(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


ACCENT, SELECTED_RING = rgba("#4aa3ff"), rgba("rgba(74, 163, 255, 0.4)")  # style.css --accent-color

def show(label, text, markup=False):
    (label.set_markup if markup else label.set_label)(text or "")
    label.set_visible(bool(text))


class WorkspaceRow(Gtk.ListBoxRow):
    def __init__(self, win, ws_id):
        super().__init__(css_classes=["workspace"])
        self.win, self.id, self.index, self.color, self.group = win, ws_id, 0, None, None
        self.stripe = Gtk.Box(width_request=3, visible=False, css_classes=["ws-stripe"])
        self.chevron = Gtk.Button(css_classes=["flat", "circular", "group-chevron"], visible=False, valign=Gtk.Align.CENTER)
        self.chevron.connect("clicked", lambda _b: self.group and win.toggle_group(self.group))
        self.folder = Gtk.Image(icon_name="cmux-folder-symbolic", visible=False)
        self.badge = Gtk.Label(css_classes=["unread-badge"], valign=Gtk.Align.CENTER, visible=False)
        self.title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, css_classes=["workspace-title"])
        self.count = Gtk.Label(css_classes=["dim-label", "caption"], visible=False)
        self.pin = Gtk.Image(icon_name="cmux-view-pin-symbolic", visible=False, tooltip_text="Pinned", css_classes=["dim-label"])
        self.spinner = Adw.Spinner(width_request=14, height_request=14, visible=False, tooltip_text="Agent working")
        self.state = Gtk.Label(css_classes=["meta", "agent-state"], visible=False)
        self.status = Gtk.Label(css_classes=["status-chip"], visible=False, valign=Gtk.Align.CENTER)
        self.checklist = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        self.checks = None
        self.add_button = Gtk.Button(icon_name="cmux-list-add-symbolic", tooltip_text="New Workspace in Group", visible=False,
                                     css_classes=["flat", "circular", "group-add"], valign=Gtk.Align.CENTER)
        self.add_button.connect("clicked", lambda _b: self.group and win.new_workspace_in_group(self.group, after=None))
        top = Gtk.Box(spacing=6)
        for widget in (self.chevron, self.folder, self.badge, self.title, self.count, self.pin, self.status, self.spinner, self.state, self.add_button):
            top.append(widget)

        def line(lines=1, link=False):
            label = Gtk.Label(xalign=0, css_classes=["meta"] + ([] if link else ["dim-label"]), visible=False,
                              ellipsize=Pango.EllipsizeMode.END, wrap=lines > 1, lines=lines, wrap_mode=Pango.WrapMode.WORD_CHAR)
            if link:
                label.connect("activate-link", lambda _l, uri: win.open_url(uri) or True)
            return label

        self.notice, self.description, self.pr, self.ports, self.location = line(2), line(3), line(link=True), line(link=True), line()
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        for widget in (top, self.notice, self.description, self.checklist, self.pr, self.ports, self.location):
            body.append(widget)
        outer = Gtk.Box(spacing=8, css_classes=["ws-card"])
        outer.append(self.stripe)
        outer.append(body)
        # The card is drawn inside the row with G2 corners (g2.py): the row's own CSS background can only be circular.
        self.frame = G2Bin(outer, 8, self.ring)
        self.set_child(self.frame)
        self.connect("state-flags-changed", lambda *_: self.frame.queue_draw())
        menu = Gtk.GestureClick(button=3)
        menu.connect("pressed", lambda _g, _n, x, y: win.workspace_menu(self, x, y))
        self.add_controller(menu)
        drag_source(self, payload("ws", win.session, ws_id))
        drop_target(self, self.on_drop)

    def ring(self):
        if self.has_css_class("drop-target"):
            return ACCENT, 2, None
        return (SELECTED_RING, 1, None) if self.is_selected() else None

    def on_drop(self, value, _x, y):
        kind, ident = parse_payload(value, self.win.session) or (None, None)
        if kind == "ws":  # drop on the lower half inserts after this card
            self.win.move_workspace(ident, self.index + (y > self.get_height() / 2))
        elif kind == "tab":
            self.win.move_tab_to_workspace(ident, self.id)

    def update(self, ws, index, group=None, header=False, pinned=False, member_count=0):
        """`group` is the workspace's group (a dict with id/name/collapsed/color) or None; `header` marks its anchor."""
        win, settings = self.win, self.win.settings
        self.index, self.group = index, group and group["id"]
        info = win.state["workspaces"].get(ws_key(ws), {})
        tabs = [t for _p, t in tabs_of(ws)]
        count = sum(map(unread, tabs))
        show(self.badge, str(count) if count else "")
        self.title.set_label(group["name"] if header else win.workspace_title(ws))
        for widget in (self.chevron, self.folder, self.add_button):
            widget.set_visible(header)
        if header:
            self.chevron.set_icon_name("cmux-pan-end-symbolic" if group.get("collapsed") else "cmux-pan-down-symbolic")
            self.chevron.set_tooltip_text("Expand Group" if group.get("collapsed") else "Collapse Group")
        show(self.count, str(member_count) if header and member_count > 1 else "")
        self.pin.set_visible(pinned)
        (self.add_css_class if group and not header else self.remove_css_class)("grouped")
        (self.add_css_class if header else self.remove_css_class)("group-header")
        self.set_visible(header or not (group and group.get("collapsed")))
        statuses = {id(t): win.agent_status(t) for t in tabs}
        states = set(statuses.values())
        self.spinner.set_visible("working" in states)
        shown = "blocked" if "blocked" in states else "done" if "done" in states else "working" if "working" in states else None
        ages = [win.agent_age(t) for t in tabs if shown and statuses[id(t)] == shown]
        age = max((a for a in ages if a is not None), default=None)  # the longest wait is the one to see
        label = {"blocked": "Needs input", "done": "Done", "working": "Working"}.get(shown, "")
        show(self.state, label and (f"{label} · {ago(age)}" if age is not None else label))
        for css in ("blocked", "done"):
            (self.state.add_css_class if css in states else self.state.remove_css_class)(css)
        show(self.notice, settings["sidebar_notification_text"] and win.notifications.latest_text(ws_key(ws)))
        show(self.description, info.get("description"))
        status = info.get("status")
        show(self.status, {"todo": "Todo", "working": "Working", "review": "In Review", "done": "Done"}.get(status))
        for name in ("todo", "working", "review", "done"):
            (self.status.add_css_class if status == name else self.status.remove_css_class)(f"status-{name}")
        (self.add_css_class if status == "done" else self.remove_css_class)("ws-done")
        checks = [(str(i.get("text", "")), bool(i.get("done"))) for i in info.get("checklist") or []]
        if checks != self.checks:  # rebuilt only when the list changed, so a click is not undone by a refresh
            self.checks = checks
            while (child := self.checklist.get_first_child()) is not None:
                self.checklist.remove(child)
            for index, (text, done) in enumerate(checks):
                check = Gtk.CheckButton(label=text, active=done, css_classes=["meta", "checklist-item"])
                check.connect("toggled", lambda b, i=index, key=ws_key(ws): self.win.toggle_check(key, i, b.get_active()))
                self.checklist.append(check)
            self.checklist.set_visible(bool(checks))
        cwd, branch, pr, ports = win.meta.summary(ws)
        pr_text = pr and settings["sidebar_pr"] and (
            f'<a href="{esc(pr["url"], -1)}">PR #{pr["number"]}</a> '
            f'{"draft" if pr.get("isDraft") else PR_STATES.get(pr["state"], pr["state"].lower())} · {esc(pr["title"], -1)}')
        show(self.pr, pr_text, markup=True)
        show(self.ports, settings["sidebar_ports"] and " ".join(f'<a href="http://localhost:{p}">:{p}</a>' for p in ports), markup=True)
        if info.get("ssh"):  # a remote workspace shows its host, not the local ssh client's directory
            show(self.location, f"ssh {info['ssh']}")
        else:
            show(self.location, settings["sidebar_git"] and " • ".join(filter(None, [branch, cwd and short_path(cwd)])))
        color = color_hex(group.get("color") if header and group.get("color") else info.get("color"))
        if color != self.color:
            if self.color:
                self.stripe.remove_css_class(stripe_class(self.color))
            if color:
                ensure_color(color)
                self.stripe.add_css_class(stripe_class(color))
            self.color = color
        self.stripe.set_visible(bool(color))
