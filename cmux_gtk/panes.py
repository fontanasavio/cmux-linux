"""A split leaf as the Mac app draws it: a tab bar with new-terminal, new-browser and split buttons over the visible surface."""
from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .conn import current_tab, unread


def detach(widget):
    parent = widget.get_parent()
    if parent is None:
        return
    if isinstance(parent, Gtk.Paned):
        (parent.set_start_child if parent.get_start_child() is widget else parent.set_end_child)(None)
    elif isinstance(parent, Adw.Bin):
        parent.set_child(None)
    else:
        parent.remove(widget)


def open_on(popover, anchor):
    """Parent a popover to `anchor` for one showing. A refresh can drop the anchor (a tab, a task card) while the popover
    is open; GTK then finalizes a widget that still has a child, so it is unparented when the anchor goes."""
    popover.set_parent(anchor)
    gone = anchor.connect("unrealize", lambda *_: popover.unparent())

    def unparent():
        if anchor.handler_is_connected(gone):
            anchor.disconnect(gone)
        popover.unparent()
        return GLib.SOURCE_REMOVE
    popover.connect("closed", lambda _p: GLib.idle_add(unparent))


def payload(kind, session, ident):
    return f"{kind}:{session}:{ident}"


def parse_payload(value, session):
    """(kind, id) for a drag from this session; None for another window's session or any foreign text."""
    kind, _, rest = value.partition(":")
    source, _, ident = rest.rpartition(":")
    return (kind, int(ident)) if source == session and ident.isdigit() else None


def drag_source(widget, payload):
    source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
    source.connect("prepare", lambda *_: Gdk.ContentProvider.new_for_value(payload))
    widget.add_controller(source)


def drop_target(widget, on_drop):
    target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
    target.connect("drop", lambda _t, value, x, y: on_drop(value, x, y) or True)
    target.connect("enter", lambda *_: widget.add_css_class("drop-target") or Gdk.DragAction.MOVE)
    target.connect("leave", lambda *_: widget.remove_css_class("drop-target"))
    widget.add_controller(target)


class TabButton(Gtk.Box):
    """One tab, kept across refreshes and updated in place so a rename popover or a drag survives title updates."""

    def __init__(self, win, surface):
        super().__init__(spacing=6, css_classes=["cmux-tab"], accessible_role=Gtk.AccessibleRole.TAB)
        self.win, self.surface, self.pane_id, self.index = win, surface, None, 0
        self.icon = Gtk.Stack()
        self.icon.add_named(Gtk.Image(icon_name="utilities-terminal-symbolic"), "pty")
        self.icon.add_named(Gtk.Image(icon_name="web-browser-symbolic"), "browser")
        self.icon.add_named(Adw.Spinner(width_request=14, height_request=14), "working")
        self.icon.add_named(Gtk.Image(icon_name="dialog-warning-symbolic", css_classes=["agent-blocked"]), "blocked")
        self.label = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, max_width_chars=24, single_line_mode=True)
        self.dot = Gtk.Label(label="●", css_classes=["unread-dot"], tooltip_text="Unread notification", visible=False)
        self.close = Gtk.Button(icon_name="window-close-symbolic", css_classes=["flat", "circular", "tab-close"], tooltip_text="Close Tab")
        self.close.connect("clicked", lambda _b: win.close_surface(surface))
        self.pin = Gtk.Image(icon_name="view-pin-symbolic", tooltip_text="Pinned: not closed by Close Tab", visible=False,
                             css_classes=["dim-label"])
        for widget in (self.icon, self.label, self.dot, self.pin, self.close):
            self.append(widget)
        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self.on_pressed)
        self.add_controller(click)
        drag_source(self, payload("tab", win.session, surface))
        drop_target(self, lambda value, x, _y: win.drop_tab(value, self.pane_id, self.index + (x > self.get_width() / 2)))

    def update(self, tab, pane_id, index, current):
        self.pane_id, self.index = pane_id, index
        self.retitle(self.win.tab_title(tab))
        self.update_state([Gtk.AccessibleState.SELECTED], [int(current)])  # GTK stores this state as an int
        state = "blocked" if self.win.needs_input(tab) else self.win.agent_status(tab)
        self.icon.set_visible_child_name(state if state in ("working", "blocked") else "browser" if tab["kind"] == "browser" else "pty")
        (self.add_css_class if state == "blocked" else self.remove_css_class)("needs-input")
        self.dot.set_visible(unread(tab))
        pinned = self.win.tab_pinned(tab)
        self.pin.set_visible(pinned)
        self.close.set_visible(not pinned)
        (self.add_css_class if current else self.remove_css_class)("active")

    def retitle(self, title):
        self.label.set_label(title)
        self.set_tooltip_text(title)
        self.update_property([Gtk.AccessibleProperty.LABEL], [title])

    def on_pressed(self, gesture, n_press, x, y):
        button = gesture.get_current_button()
        if button == 1 and n_press == 2:
            self.win.rename_tab(self.surface, self)
        elif button == 1:
            self.win.select_tab(self.pane_id, self.index)
        elif button == 2:
            self.win.close_surface(self.surface)
        elif button == 3:
            self.win.tab_menu(self, self.surface, x, y)


class PaneView(Gtk.Box):
    def __init__(self, win, pane_id):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True, css_classes=["cmux-pane"])
        self.win, self.id, self.tab_count, self.buttons, self.order = win, pane_id, 0, {}, []
        self.tabs = Gtk.Box(spacing=2, css_classes=["cmux-tabs"], accessible_role=Gtk.AccessibleRole.TAB_LIST)
        bar = Gtk.Box(css_classes=["cmux-tabbar"])
        bar.append(Gtk.ScrolledWindow(child=self.tabs, hexpand=True, vscrollbar_policy=Gtk.PolicyType.NEVER,
                                      hscrollbar_policy=Gtk.PolicyType.EXTERNAL))
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy commands, links and code from the answer",
                          css_classes=["flat", "tabbar-button"], focus_on_click=False)
        copy.connect("clicked", lambda button: win.copy_menu(pane_id, button))
        bar.append(copy)
        for icon, tip, fn in (("cmux-terminal-new-symbolic", "New Terminal Tab", lambda: win.new_tab(pane_id)),
                              ("cmux-browser-new-symbolic", "New Browser Tab", lambda: win.new_browser_tab(pane_id)),
                              ("cmux-split-right-symbolic", "Split Right", lambda: win.split(pane_id, "right")),
                              ("cmux-split-down-symbolic", "Split Down", lambda: win.split(pane_id, "down"))):
            button = Gtk.Button(icon_name=icon, tooltip_text=tip, css_classes=["flat", "tabbar-button"])
            button.connect("clicked", lambda _b, fn=fn: fn())
            bar.append(button)
        drop_target(bar, lambda value, _x, _y: win.drop_tab(value, pane_id, self.tab_count))
        self.stack = Gtk.Stack(hexpand=True, vexpand=True, css_classes=["pane-content"])
        self.stack.add_named(Adw.StatusPage(icon_name="utilities-terminal-symbolic", title="Empty pane"), "empty")
        self.append(bar)
        self.append(self.stack)

    def update(self, pane, is_active):
        win = self.win
        tabs = [] if not pane or pane.get("dead") else pane.get("tabs", [])
        current = current_tab(pane)
        self.tab_count = len(tabs)
        order = [t["surface"] for t in tabs]
        for surface in [s for s in self.buttons if s not in order]:
            self.tabs.remove(self.buttons.pop(surface))
        if order != self.order:
            self.order = order
            for surface in order:
                button = self.buttons.setdefault(surface, TabButton(win, surface))
                detach(button)
                self.tabs.append(button)
        for index, tab in enumerate(tabs):
            self.buttons[tab["surface"]].update(tab, self.id, index, tab is current)
        wanted = {str(t["surface"]) for t in tabs}
        child = self.stack.get_first_child()
        while child is not None:  # surfaces that left this pane
            following = child.get_next_sibling()
            name = self.stack.get_page(child).get_name()
            if name != "empty" and name not in wanted:
                self.stack.remove(child)
            child = following
        for tab in tabs:
            widget = win.surface_widget(tab)
            if widget.get_parent() is not self.stack:
                detach(widget)
                self.stack.add_named(widget, str(tab["surface"]))
            widget.pane = self.id
        self.stack.set_visible_child_name(str(current["surface"]) if current else "empty")
        attention = any(unread(t) for t in tabs) and not (is_active and current and current["surface"] == win.focused)
        needs_input = any(win.needs_input(t) for t in tabs)
        for css, on in (("active", is_active), ("inactive", not is_active), ("attention", attention), ("needs-input", needs_input)):
            (self.add_css_class if on else self.remove_css_class)(css)
        return current and win.surfaces.get(current["surface"])
