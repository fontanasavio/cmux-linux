"""The main window: workspace sidebar, split panes with tab bars, find bar, notifications, and every action."""
import copy
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
import uuid

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from . import __version__, history, layouts, organize, procs, restore, theme
from .actions import ACTIONS, accels
from .browser import Browser, import_browser
from . import codeblocks
from .conn import PROTOCOL, Conn, active, current_tab, focused_tab, main_screen, tabs_of, unread, ws_key
from .dock import DockPanel
from .feed import FeedPanel
from .files import FilesPanel
from .kanban import KanbanPanel, claimed_by, move as move_task
from .log import LogPanel
from .metadata import Metadata, git_info
from .notifications import NotificationCenter, NotificationsPopover, ago, play_sound
from .palette import BUILTINS, CommandPalette, custom_actions, custom_commands, group_config, user_config
from .screens import ScreenView, ancestors, layout_shape, leaves, splits  # noqa: F401  (tests import these here)
from .search import SearchPanel
from .panes import detach, open_on, parse_payload
from .settings import SettingsDialog, accel_label
from .sidebar import COLORS, WorkspaceRow, short_path
from .store import locked, merge_disk, state_file
from .terminal import Term

DEFAULT_NAME = re.compile(r"^(workspace-)?\d+$")
TREE_EVENTS = ("tree-changed", "layout-changed", "surface-exited", "empty")
TREE_PREFIXES = ("workspace-", "screen-", "pane-", "tab-")
DIRECTIONS = ("left", "right", "up", "down")
LOCAL_ACTIONS = {"settings", "new-window", "quit", "about", "toggle-sidebar", "reload-config", "show-notifications"}
# Context-menu actions that take the workspace or surface id they act on.
TARGET_ACTIONS = ["ws-rename", "ws-clear-name", "ws-describe", "ws-clear-description", "ws-read", "ws-move-up",
                  "ws-move-down", "ws-close", "ws-kill", "tab-rename", "tab-close", "tab-close-others", "tab-new-workspace",
                  "ws-pin", "ws-group-new", "ws-ungroup", "ws-custom-color", "ws-done", "ws-add-check", "ws-clear-checks",
                  "tab-pin", "ws-set-root"]
STATUSES = [("", "No Status"), ("todo", "Todo"), ("working", "Working"), ("review", "In Review"), ("done", "Done")]
# Group header actions take the group id.
GROUP_ACTIONS = ["group-rename", "group-pin", "group-ungroup", "group-delete", "group-new-workspace", "group-edit-config"]
SSH_DESTINATION = re.compile(r"^[\w.@%+:\[\]/-]+$")


def icon_button(icon, tooltip, action):
    # A header button that kept the focus after a click took the next Space or Enter meant for the terminal: the
    # Tasks button closed the board again as soon as the person typed. Keyboard users still reach it with Tab.
    return Gtk.Button(icon_name=icon, tooltip_text=tooltip, action_name=action, focus_on_click=False)


def menu_item(label, action, target):
    item = Gio.MenuItem.new(label, None)
    if not isinstance(target, GLib.Variant):
        target = GLib.Variant("s" if isinstance(target, str) else "x", target)
    item.set_action_and_target_value(f"win.{action}", target)
    return item


def close_key(tab):
    """One idempotency key per terminal: closing it again replays the first close instead of failing."""
    return f"cmux-gtk-close-{tab.get('terminal_id') or tab['terminal_resource_id']}"


def locate(tree, surface):
    for ws in (tree or {}).get("workspaces", []) + (tree or {}).get("hidden", []):
        for screen in ws["screens"]:
            for pane in screen["panes"]:
                for index, tab in enumerate(pane.get("tabs", [])):
                    if tab["surface"] == surface:
                        return ws, pane, tab, index
    return None


class Window(Adw.ApplicationWindow):
    def __init__(self, app, session, path):
        super().__init__(application=app, title="cmux", default_width=max(app.settings["window_width"], 600),
                         default_height=max(app.settings["window_height"], 400))
        self.app, self.session, self.path, self.settings = app, session, path, app.settings
        self.geometry_timer = 0
        self.state = state_file(session)
        self.state_base = copy.deepcopy(self.state["workspaces"])  # what the disk held when this window last looked
        self.state_reload = self.state_save_pending = 0
        # `cmux-gtk tasks` (and an agent) edits the state file from outside; follow it so the board updates live.
        self.state_monitor = Gio.File.new_for_path(self.state.path).monitor_file(Gio.FileMonitorFlags.NONE, None)
        self.state_monitor.connect("changed", self.on_state_file)
        self.surfaces, self.rows, self.row_order = {}, {}, []
        self.dock_focused = None  # the Dock pane holding keyboard focus, if any
        self.agents, self.titles = {}, {}
        self.agent_since, self.stuck_warned = {}, set()  # surface -> when its agent state last changed; surfaces already warned about
        self.tree = self.ctl = self.active_pane = self.focused = self.focus_target = self.window_dock = None
        self.dock_fixes = 0
        self.closed = self.refresh_pending = self.refresh_dirty = self.render_queued = self.sidebar_queued = self.titles_queued = False
        self.history, self.history_pos, self.navigating = [], -1, None
        self.reordering, self.after_connect, self.ephemeral, self.proxies = False, [], set(), {}
        self.notifications = NotificationCenter(self)
        self.meta = Metadata(self)
        GLib.timeout_add_seconds(30, self.agent_tick)
        self.restore_checked, self.captured = False, {}  # restore.py: decided for this connection; terminal -> saved revision
        GLib.timeout_add_seconds(restore.AUTOSAVE_SECONDS, restore.autosave, self)
        self.terminal_menu = self.make_terminal_menu()
        self.install_actions()
        self.build()
        self.side.set_visible(self.settings["sidebar_visible"])
        if self.settings["window_maximized"]:
            self.maximize()
        for prop in ("default-width", "default-height", "maximized"):
            self.connect(f"notify::{prop}", self.on_geometry_changed)
        self.connect("close-request", self.on_close_request)
        self.connect("notify::is-active", lambda *_: self.is_active() and self.focused is not None and self.mark_seen(self.focused))
        self.open_connection()

    # Construction --------------------------------------------------------

    def build(self):
        self.sidebar = Gtk.ListBox(css_classes=["navigation-sidebar", "cmux-sidebar"], selection_mode=Gtk.SelectionMode.MULTIPLE)
        self.sidebar.connect("row-activated", self.on_workspace_clicked)
        side = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=self.sidebar, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
        side_header = Adw.HeaderBar(show_title=False, show_end_title_buttons=False)
        side_header.pack_start(icon_button("sidebar-show-symbolic", "Toggle Sidebar", "win.toggle-sidebar"))
        self.bell = Gtk.MenuButton(icon_name="preferences-system-notifications-symbolic", tooltip_text="Notifications",
                                   popover=NotificationsPopover(self), focus_on_click=False)
        self.bell_badge = Gtk.Label(css_classes=["bell-badge"], halign=Gtk.Align.END, valign=Gtk.Align.START,
                                    visible=False, can_target=False)
        bell = Gtk.Overlay(child=self.bell)
        bell.add_overlay(self.bell_badge)
        side_header.pack_start(bell)
        side_header.pack_start(icon_button("cmux-tasks-symbolic", "Tasks", "win.show-tasks"))
        side_header.pack_start(icon_button("list-add-symbolic", "New Workspace", "win.new-workspace"))
        side_header.pack_start(icon_button("go-previous-symbolic", "Back", "win.back"))
        side_header.pack_start(icon_button("go-next-symbolic", "Forward", "win.forward"))
        side.add_top_bar(side_header)

        self.title_widget = Adw.WindowTitle(title="cmux")
        header = Adw.HeaderBar(title_widget=self.title_widget)
        self.sidebar_button = icon_button("sidebar-show-symbolic", "Show Sidebar", "win.toggle-sidebar")
        header.pack_start(self.sidebar_button)
        menu = Gio.Menu()
        for label, action in (("New Window", "win.new-window"), ("Command Palette", "win.command-palette"),
                              ("Reopen Last Closed", "win.reopen-closed"), ("Terminals Without a Tab…", "win.unplaced-terminals"),
                              ("Settings", "win.settings"), ("Reload Configuration", "win.reload-config"), ("About cmux", "win.about"),
                              ("Quit and End Everything…", "win.quit-all")):
            menu.append(label, action)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True, tooltip_text="Main Menu"))
        header.pack_end(icon_button("system-search-symbolic", "Command Palette", "win.command-palette"))

        self.find_entry = Gtk.SearchEntry(placeholder_text="Find", width_chars=30)
        self.find_entry.connect("search-changed", lambda e: self.find(e.get_text()))
        self.find_entry.connect("activate", lambda e: self.find(e.get_text()))
        self.find_entry.connect("next-match", lambda e: self.find(e.get_text()))
        self.find_entry.connect("previous-match", lambda e: self.find(e.get_text(), True))
        self.find_entry.connect("stop-search", lambda _e: self.find_bar.set_search_mode(False))
        shift_enter = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        shift_enter.connect("key-pressed", lambda _c, key, _code, state: key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
                            and state & Gdk.ModifierType.SHIFT_MASK and (self.find(self.find_entry.get_text(), True) or True))
        self.find_entry.add_controller(shift_enter)
        find_box = Gtk.Box(spacing=6)
        find_box.append(self.find_entry)
        for icon, tip, backwards in (("go-up-symbolic", "Find Previous", True), ("go-down-symbolic", "Find Next", False)):
            button = Gtk.Button(icon_name=icon, tooltip_text=tip, css_classes=["flat"])
            button.connect("clicked", lambda _b, backwards=backwards: self.find(self.find_entry.get_text(), backwards))
            find_box.append(button)
        self.find_bar = Gtk.SearchBar(child=find_box, show_close_button=True)
        self.find_bar.connect_entry(self.find_entry)
        self.find_bar.connect("notify::search-mode-enabled", lambda bar, _p: bar.get_search_mode() or self.on_find_closed())

        self.content = Adw.Bin(vexpand=True, hexpand=True)
        self.main = ScreenView(self, self.content)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.append(self.find_bar)
        body.append(self.content)
        self.toasts = Adw.ToastOverlay(child=body)
        # Right sidebar, as on macOS: the Dock and Find in Directory, in a resizable column.
        self.search = SearchPanel(self)
        self.dock_panel = DockPanel(self)
        self.dock = ScreenView(self, self.dock_panel.content)
        self.right_stack = Gtk.Stack(vexpand=True)
        self.right_stack.add_titled(self.dock_panel, "dock", "Dock")
        self.feed_panel = FeedPanel(self)
        self.right_stack.add_titled(self.feed_panel, "feed", "Feed")
        self.files_panel = FilesPanel(self)
        self.right_stack.add_titled(self.files_panel, "files", "Files")
        self.kanban_panel = KanbanPanel(self)
        self.right_stack.add_titled(self.search, "find", "Find")
        self.right_stack.connect("notify::visible-child-name", lambda *_: self.on_right_mode())
        right_header = Gtk.Box(spacing=6, css_classes=["right-header"])
        right_header.append(Gtk.StackSwitcher(stack=self.right_stack, hexpand=True))
        hide = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Hide Right Sidebar", css_classes=["flat", "circular"])
        hide.connect("clicked", lambda _b: self.show_right(None))
        right_header.append(hide)
        self.right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False, css_classes=["right-sidebar"])
        self.right.append(right_header)
        self.right.append(self.right_stack)
        # Tasks is its own panel, opened by the button beside the bell, without the Dock/Feed/Files/Find tabs.
        tasks_header = Gtk.Box(spacing=6, css_classes=["right-header"])
        self.log_panel = LogPanel(self)
        self.tasks_stack = Gtk.Stack(vexpand=True)
        self.tasks_stack.add_titled(self.kanban_panel, "tasks", "Tasks")
        self.tasks_stack.add_titled(self.log_panel, "log", "Log")
        tasks_header.append(Gtk.StackSwitcher(stack=self.tasks_stack))
        # Keyboard focus stays in the terminal after a click on these, as on the header buttons beside the bell.
        self.tasks_pin = Gtk.ToggleButton(icon_name="view-pin-symbolic", active=bool(self.settings.get("tasks_pinned")),
                                          focus_on_click=False, css_classes=["flat", "circular", "tasks-pin"])
        self.tasks_pin.connect("toggled", self.on_tasks_pin)
        tasks_header.append(self.tasks_pin)
        tasks_header.append(Gtk.Box(hexpand=True))
        as_columns = Gtk.ToggleButton(icon_name="cmux-board-symbolic", tooltip_text="Columns", focus_on_click=False,
                                      active=self.settings.get("tasks_view") != "list")
        as_list = Gtk.ToggleButton(icon_name="view-list-symbolic", tooltip_text="List", focus_on_click=False, group=as_columns,
                                   active=self.settings.get("tasks_view") == "list")
        as_list.connect("toggled", lambda b: self.set_tasks_view("list" if b.get_active() else "columns"))
        views = Gtk.Box(css_classes=["linked"])
        views.append(as_columns)
        views.append(as_list)
        tasks_header.append(views)
        self.tasks_stack.connect("notify::visible-child-name", lambda *_: (views.set_visible(self.tasks_stack.get_visible_child_name() == "tasks"),
                                                                          self.on_right_mode()))
        self.tasks_pin.set_tooltip_text("Unlock the Tasks panel width" if self.tasks_pin.get_active() else "Lock the Tasks panel width")
        hide_tasks = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Hide Tasks", css_classes=["flat", "circular"])
        hide_tasks.connect("clicked", lambda _b: self.show_right(None))
        tasks_header.append(hide_tasks)
        self.tasks_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True, visible=False)
        self.tasks_box.append(tasks_header)
        self.tasks_box.append(self.tasks_stack)
        self.right.append(self.tasks_box)
        self.right_tabs = (right_header, self.right_stack)
        self.right.set_size_request(280, -1)
        self.right_split = Gtk.Paned(start_child=self.toasts, end_child=self.right, resize_end_child=False,
                                     shrink_end_child=False, shrink_start_child=False)
        self.right_split.connect("notify::position", self.on_right_resized)
        main = Adw.ToolbarView(content=self.right_split)
        main.add_top_bar(header)
        # A Paned, not Adw.OverlaySplitView, so the sidebar can be dragged wider like on macOS.
        self.side = side
        side.set_size_request(200, -1)
        self.split_view = Gtk.Paned(start_child=side, end_child=main, resize_start_child=False, shrink_start_child=False,
                                    shrink_end_child=False, position=self.settings["sidebar_width"])
        self.split_view.connect("notify::position", self.on_sidebar_resized)
        side.bind_property("visible", self.sidebar_button, "visible",
                           GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.INVERT_BOOLEAN)
        self.set_content(self.split_view)
        self.status("Connecting…")

    def make_terminal_menu(self):
        menu = Gio.Menu()
        for section in ((("Copy", "win.copy"), ("Copy from Answer…", "win.copy-code"), ("Paste", "win.paste")),
                        (("Split Right", "win.split-right"), ("Split Down", "win.split-down"), ("Open Browser in Split", "win.new-browser")),
                        (("Find…", "win.find"), ("Clear Scrollback", "win.clear-scrollback"), ("Rename Tab…", "win.rename-tab"))):
            part = Gio.Menu()
            for label, action in section:
                part.append(label, action)
            menu.append_section(None, part)
        return menu

    def install_actions(self):
        for name, _label, _accels in ACTIONS + [("about", "", [])]:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, name=name: self.run_action(name))
            self.add_action(action)
        for name in TARGET_ACTIONS:
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("x"))
            action.connect("activate", lambda _a, param, name=name: self.connected() and getattr(self, "on_" + name.replace("-", "_"))(param.get_int64()))
            self.add_action(action)
        for name in GROUP_ACTIONS:
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect("activate", lambda _a, param, name=name: self.connected() and getattr(self, "on_" + name.replace("-", "_"))(param.get_string()))
            self.add_action(action)
        for name, handler in (("ws-color", self.set_workspace_color), ("ws-move-to-group", self.on_ws_move_to_group),
                              ("ws-status", self.set_workspace_status)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("(xs)"))
            action.connect("activate", lambda _a, param, handler=handler: handler(*param.unpack()))
            self.add_action(action)
        group_run = Gio.SimpleAction.new("group-run", GLib.VariantType.new("(si)"))  # a cmux.json group menu item
        group_run.connect("activate", lambda _a, param: self.connected() and self.on_group_run(*param.unpack()))
        self.add_action(group_run)

    # Connection and server events ----------------------------------------

    def connected(self):
        return self.ctl is not None and not self.ctl.closed

    def open_connection(self):
        try:
            self.ctl = Conn(self.path, self.on_event, self.on_lost, self.toast)
        except (GLib.Error, OSError) as e:
            self.ctl = None
            return self.status("Can't reach the cmux-tui session", f"{self.path}\n{getattr(e, 'message', e)}", ("Retry", self.reconnect))
        self.announced = self.restore_checked = False  # a reconnect may reach a new server boot
        self.ctl.call("identify", self.on_identify)

    def reconnect(self):
        self.status("Connecting…")
        self.app.ensure_server(self.session, self.path, self.open_connection)

    def on_identify(self, msg):
        data = msg.get("data") or {}
        if not msg.get("ok") or data.get("protocol") != PROTOCOL:
            return self.status("Incompatible cmux-tui session", f"Server protocol {data.get('protocol')}, this window needs {PROTOCOL}.")
        self.ctl.call("subscribe")
        self.send_default_colors()
        self.ctl.call("list-agents", self.on_agents)
        self.refresh()

    def send_default_colors(self):
        """Programs that ask the terminal for its colors (OSC 10/11) get the theme this window draws."""
        cfg = self.app.theme
        self.ctl.call("set-default-colors", fg=theme.hex_color(cfg["foreground"]), bg=theme.hex_color(cfg["background"]))

    def on_agents(self, msg):
        for agent in (msg.get("data") or {}).get("agents", []):
            self.set_agent(agent["surface"], agent["state"])
        self.queue_render()

    def on_lost(self):
        for widget in self.surfaces.values():
            widget.close()
        self.surfaces.clear()
        self.main.reset()
        self.dock.reset()
        self.focus_target = self.dock_focused = None
        self.reordering = False  # its move-workspace callback was dropped with the connection
        # A list-workspaces in flight never answers now; without this reset a reconnect would never fetch the tree.
        self.refresh_pending = self.refresh_dirty = False
        self.titles.clear()
        self.agents.clear()
        self.agent_since.clear()
        self.stuck_warned.clear()
        if not self.closed:
            self.status("Session disconnected", "The cmux-tui server closed the connection.", ("Reconnect", self.reconnect))

    def on_event(self, ev):
        kind = ev["event"]
        if kind == "title-changed":
            self.titles[ev["surface"]] = ev["title"]
            self.queue_titles()
        elif kind == "agent-changed":
            self.set_agent(ev["surface"], ev["state"])
            self.queue_render()
        elif kind == "notification":
            self.on_notification(ev)
        elif kind == "overflow" and not ev.get("scope"):  # the server ended our event stream; the spec says resubscribe
            self.ctl.call("subscribe")
            self.refresh()
        elif kind == "status" and ev.get("message"):
            self.toast(ev["message"])
        elif kind in TREE_EVENTS or kind.startswith(TREE_PREFIXES):
            self.refresh()

    def on_notification(self, ev):
        surface = ev.get("surface")
        loc = locate(self.tree, surface)
        self.notifications.add(ev, loc and ws_key(loc[0]))
        if surface is not None and surface == self.focused and self.is_active():
            self.notifications.mark_surface_read(surface)
        else:  # sound and pop-up are separate choices; sound only is the desktop switch off
            if self.settings["notification_sound"]:
                play_sound()
            if self.settings["desktop_notifications"] and not self.is_active():
                note = Gio.Notification.new(ev.get("title") or "cmux")
                if ev.get("body"):
                    note.set_body(ev["body"])
                note.set_default_action_and_target("app.open-notification", GLib.Variant("(sx)", (self.session, ev["notification"])))
                self.app.send_notification(f"cmux-{self.session}-{ev['notification']}", note)
        self.refresh()

    def on_notifications_changed(self):
        count = len(self.notifications.unread())
        self.bell_badge.set_label(str(count) if count < 100 else "99+")
        self.bell_badge.set_visible(count > 0)
        if self.bell.get_popover().get_visible():
            self.bell.get_popover().rebuild()
        self.queue_sidebar()

    # Rendering -----------------------------------------------------------

    def refresh(self):
        if not self.connected():
            return
        if self.refresh_pending:
            self.refresh_dirty = True
            return
        self.refresh_pending, self.refresh_dirty = True, False
        self.ctl.call("list-workspaces", self.on_tree)

    def on_tree(self, msg):
        self.refresh_pending = False
        if not msg.get("ok"):
            return self.status("cmux-tui error", msg.get("error"))
        data, key = msg["data"], self.state.get("window_dock")
        # The shared Dock lives in a workspace of its own, kept last and out of the sidebar, so visible
        # positions stay the server's indices.
        everything = data["workspaces"]
        self.window_dock = next((w for w in everything if key and ws_key(w) == key), None)
        if self.window_dock is not None:
            data["workspaces"] = [w for w in everything if w is not self.window_dock]
            data["hidden"] = [self.window_dock]
            misplaced = everything[-1] is not self.window_dock or (self.window_dock.get("active") and data["workspaces"])
            self.dock_fixes = self.dock_fixes + 1 if misplaced else 0
            if misplaced and self.dock_fixes <= 3:  # bounded, so a server that will not move it cannot loop us
                self.ctl.call("move-workspace", workspace=self.window_dock["id"], index=len(everything))  # insertion index: the end
                if self.window_dock.get("active") and data["workspaces"]:
                    self.ctl.call("select-workspace", index=0)
                return self.refresh()
        self.tree = data
        self.titles.clear()  # the tree carries every current title
        for ws in self.tree["workspaces"]:  # a `-e` command workspace goes when its command ends
            if ws_key(ws) in self.ephemeral and not tabs_of(ws):
                self.ephemeral.discard(ws_key(ws))
                self.ctl.call("close-workspace", workspace=ws["id"])
        if not self.restore_checked:
            restore.check(self)
        self.render()
        pending, self.after_connect = self.after_connect, []
        for fn in pending:
            fn()
        if not self.announced:
            self.announced = True
            history.announce(self)
        if self.refresh_dirty:
            self.refresh()

    def queue_render(self):
        if not self.render_queued:
            self.render_queued = True
            GLib.idle_add(self._render_idle)

    def _render_idle(self):
        self.render_queued = False
        self.render()
        return GLib.SOURCE_REMOVE

    def queue_sidebar(self):
        if not self.sidebar_queued:
            self.sidebar_queued = True
            GLib.idle_add(self._sidebar_idle)

    def _sidebar_idle(self):
        self.sidebar_queued = False
        if self.tree is not None and not self.closed:
            self.render_sidebar()
        return GLib.SOURCE_REMOVE

    def queue_titles(self):
        """A terminal or page renamed itself, which a working agent's spinner does many times a second: redraw what
        shows a title, never the panes or the Feed, whose rebuild drops what is being typed in a request."""
        if not self.titles_queued:
            self.titles_queued = True
            GLib.idle_add(self._titles_idle)

    def _titles_idle(self):
        self.titles_queued = False
        if self.tree is None or self.closed or not self.connected():
            return GLib.SOURCE_REMOVE
        self.render_sidebar()  # the cards, the header and the window title
        workspaces = self.tree["workspaces"] + self.tree.get("hidden", [])
        tabs = {tab["surface"]: tab for ws in workspaces for _pane, tab in tabs_of(ws)}
        for view in (*self.main.views.values(), *self.dock.views.values()):
            for surface, button in view.buttons.items():
                if surface in tabs:
                    button.retitle(self.tab_title(tabs[surface]))
        if self.right_mode() in ("files", "kanban"):  # files follows `cd`; the board is headed by the workspace title
            self.on_right_mode()
        return GLib.SOURCE_REMOVE

    def render(self):
        if self.tree is None or self.closed or not self.connected():
            return
        self.render_sidebar()
        self.render_content()
        if self.right_mode() in ("feed", "files", "kanban"):
            self.on_right_mode()

    def render_sidebar(self):
        workspaces = self.tree["workspaces"]
        if organize.normalize(self.state, workspaces):
            self.save_state()
        self.keep_order(workspaces)
        order = [ws["id"] for ws in workspaces]
        if order != self.row_order:
            self.row_order = order
            self.sidebar.remove_all()
            self.rows = {i: self.rows.get(i) or WorkspaceRow(self, i) for i in order}
            for i in order:
                self.sidebar.append(self.rows[i])
        for index, ws in enumerate(workspaces):
            row = self.rows[ws["id"]]
            gid = organize.group_of(self.state, ws)
            group = gid and {"id": gid, **self.state["groups"][gid]}
            header = organize.is_anchor(self.state, ws)
            if header and group and not group.get("color"):  # a color picked in the menu wins over cmux.json's
                group["color"] = self.group_settings(gid)["color"]
            pinned = bool(group.get("pinned") if header else not group and organize.info(self.state, ws).get("pinned"))
            row.update(ws, index, group, header, pinned, len(organize.members(self.state, workspaces, gid)) if header else 0)
            if ws.get("active") and not row.is_selected():
                self.sidebar.unselect_all()  # a plain switch leaves one selected card; Ctrl+click adds more
                self.sidebar.select_row(row)
        ws = active(workspaces)
        self.update_title(ws)

    def keep_order(self, workspaces):
        """Move one misplaced workspace per tree update until the server order matches pins and groups."""
        move = organize.next_move([ws["id"] for ws in workspaces], organize.desired_order(self.state, workspaces))
        if move and not self.reordering:
            self.reordering = True
            self.ctl.call("move-workspace", self.on_reordered, workspace=move[0], index=move[1])

    def on_reordered(self, msg):
        if msg.get("ok"):
            self.reordering = False
        else:  # stay stopped: retrying a refused move on every update would loop
            self.toast(f"Could not keep pinned and grouped workspaces in place: {msg.get('error')}")

    def update_title(self, ws):
        if ws is None:
            self.title_widget.set_title("cmux")
            self.title_widget.set_subtitle("")
            return self.set_title("cmux")
        title = self.workspace_title(ws)
        cwd, branch, _pr, _ports = self.meta.summary(ws)
        self.title_widget.set_title(title)
        self.title_widget.set_subtitle(" • ".join(filter(None, [branch, cwd and short_path(cwd)])))
        self.set_title(f"{title} — cmux")

    def render_content(self):
        workspaces = self.tree["workspaces"]
        owned = workspaces + self.tree.get("hidden", [])  # the shared Dock's workspace is out of the sidebar, not gone
        live = {t["surface"] for ws in owned for _p, t in tabs_of(ws)}
        for surface in [s for s in self.surfaces if s not in live]:
            widget = self.surfaces.pop(surface)
            detach(widget)
            widget.close()
        terminals = {t.get("terminal_id") for w in owned for _p, t in tabs_of(w)}
        if any(t not in terminals for t in self.state.get("pinned_tabs", [])):  # pins of closed terminals
            self.state["pinned_tabs"] = [t for t in self.state["pinned_tabs"] if t in terminals]
            self.save_state()
        keys = {t.get("tab_resource_id") for w in owned for _p, t in tabs_of(w)}
        stale = [k for k in self.state["browser_urls"] if k not in keys]
        for key in stale:
            del self.state["browser_urls"][key]
        if any(k not in keys for k in self.state.get("chromeless", [])):
            self.state["chromeless"] = [k for k in self.state["chromeless"] if k in keys]
            stale = True
        if stale:
            self.save_state()
        ws = active(workspaces)
        self.render_dock(ws)
        screen = ws and main_screen(ws)
        if screen is None:
            self.main.reset()
            self.focus_target, self.focused = None, None
            return self.empty_state(ws)
        self.active_pane = screen["active_pane"]
        target = self.main.render(screen)
        if target is not self.focus_target:
            # Keyboard actions follow the server's active tab even when GTK focus cannot land (a disabled widget).
            self.focus_target = target
            if self.dock_focused is None:
                self.focused = target and target.surface
                if target is not None:
                    GLib.idle_add(self.focus_once, target)
        if target is not None and target.surface == self.focused:
            self.mark_seen(target.surface)

    def render_dock(self, ws):
        if self.right_mode() != "dock":
            return
        screen = self.dock_panel.render(ws)
        if screen is None:
            self.dock.reset()
            self.dock_focused = None
        else:
            self.dock.render(screen)

    @property
    def pane_views(self):
        return self.main.views

    @staticmethod
    def apply_ratio(paned):
        if paned.props.max_position > 0:
            paned.set_position(round(paned.props.max_position * paned.ratio))

    def on_divider_moved(self, paned):
        """A drag anywhere in the paned ends here; only a moved divider reports a new ratio to the server."""
        if paned.props.max_position <= 0 or not self.connected():
            return
        if abs(paned.get_position() - round(paned.props.max_position * paned.ratio)) <= 1:
            return
        ratio = min(max(paned.get_position() / paned.props.max_position, 0.05), 0.95)
        if ratio != paned.ratio:
            paned.ratio = ratio
            self.ctl.call("set-split-ratio", split=paned.split_id, ratio=round(ratio, 4))

    def focus_once(self, widget):
        # An idle source repeats while it returns True, which grab_focus() does; two left running fought over focus.
        focus = self.get_focus()
        typing_elsewhere = focus is not None and (focus.is_ancestor(self.find_bar) or isinstance(focus, Gtk.Text))
        if widget.pane == self.active_pane and not typing_elsewhere:
            widget.focus_surface()
        return GLib.SOURCE_REMOVE

    def status(self, title, description=None, action=None):
        page = Adw.StatusPage(title=title, icon_name="utilities-terminal-symbolic",
                              description=description and GLib.markup_escape_text(description, -1))  # markup; may hold server text
        if action:
            button = Gtk.Button(label=action[0], halign=Gtk.Align.CENTER, css_classes=["pill", "suggested-action"])
            button.connect("clicked", lambda _b: action[1]())
            page.set_child(button)
        self.content.set_child(page)

    def empty_state(self, ws):
        if ws is None:
            self.status("No workspaces", "Create one with the + button or Ctrl+Shift+N.", ("New Workspace", self.act_new_workspace))
        else:
            self.status("Empty workspace", "This workspace has no terminals.", ("New Terminal", lambda: self.ctl.call(
                "apply-layout", workspace=ws["id"], layout={"type": "leaf", "cwd": self.terminal_dir(ws)})))

    def toast(self, text, action=None):
        """A short message; `action` is an optional (button label, callback)."""
        toast = Adw.Toast(title=GLib.markup_escape_text(text, -1), timeout=3 if action is None else 8)
        if action is not None:
            toast.set_button_label(action[0])
            toast.connect("button-clicked", lambda _t: action[1]())
        self.toasts.add_toast(toast)

    # Lookups -------------------------------------------------------------

    def surface_widget(self, tab):
        widget = self.surfaces.get(tab["surface"])
        if widget is None:
            if tab["kind"] == "browser":
                key = tab.get("tab_resource_id")
                loc = locate(self.tree, tab["surface"])
                widget = Browser(self, tab["surface"], self.state["browser_urls"].get(key) or tab.get("url") or "about:blank", key,
                                 proxy=loc and self.ssh_proxy(loc[0]))
            else:
                widget = Term(self, tab["surface"])
            self.surfaces[tab["surface"]] = widget
        return widget

    def hide_browser_chrome(self, surface):
        """A Dock browser with `chrome: false`: no address bar or toolbar, remembered for its tab."""
        def listed(listing):
            loc = locate(listing.get("data"), surface)
            if loc and loc[2].get("tab_resource_id"):
                self.state.setdefault("chromeless", []).append(loc[2]["tab_resource_id"])
                self.save_state()
                widget = self.surfaces.get(surface)
                if isinstance(widget, Browser):
                    widget.bar.set_visible(False)
        self.ctl.call("list-workspaces", listed)

    def target_pane(self):
        """The pane that creation and split commands act on: a focused Dock pane, else the main area's active pane."""
        if self.dock_focused in self.dock.views and self.right.get_visible():
            return self.dock_focused
        return self.active_pane

    def focus_main(self):
        target = self.focus_target
        self.focused, self.dock_focused = target and target.surface, None
        if target is not None:
            target.focus_surface()

    def show_right(self, mode):
        """Show the right sidebar on `mode` (dock or find), or hide it with None."""
        if mode is None:
            self.right.set_visible(False)
            self.search.stop()
            self.focus_main()  # focus left in the hidden Dock would aim Copy, Paste and Close tab at an invisible tab
            return
        self.right.set_visible(True)
        self.right_split.set_position(max(self.right_split.get_width() - self.settings.get("right_width", 420), 200))
        self.tasks_box.set_visible(mode == "kanban")
        for widget in self.right_tabs:
            widget.set_visible(mode != "kanban")
        if mode != "kanban":
            self.right_stack.set_visible_child_name(mode)
        else:  # the board is read beside the terminal, so typing goes on there
            self.focus_main()
        self.on_right_mode()

    def right_mode(self):
        """What the right sidebar shows: None when hidden, "kanban" for the Tasks panel, else the tab's name."""
        if not self.right.get_visible():
            return None
        return "kanban" if self.tasks_box.get_visible() else self.right_stack.get_visible_child_name()

    def on_tasks_pin(self, button):
        pinned = button.get_active()
        button.set_tooltip_text("Unlock the Tasks panel width" if pinned else "Lock the Tasks panel width")
        if pinned != bool(self.settings.get("tasks_pinned")):
            self.settings["tasks_pinned"] = pinned
            self.settings.save()
        self.apply_right_lock()

    def set_tasks_view(self, view):
        if self.settings.get("tasks_view") != view:
            self.settings["tasks_view"] = view
            self.settings.save()
            self.kanban_panel.refresh(force=True)

    def right_locked(self):
        return bool(self.settings.get("tasks_pinned")) and self.right_mode() == "kanban"

    def apply_right_lock(self):
        """A pinned Tasks panel keeps its width: the divider stops taking the pointer and the keyboard."""
        handle = self.right_split.get_start_child().get_next_sibling()  # the Paned's own handle sits between its children
        locked = self.right_locked()
        handle.set_can_target(not locked)
        handle.set_focusable(not locked)

    def on_right_mode(self):
        self.apply_right_lock()
        if self.right.get_visible() and self.tree:
            mode = self.right_mode()
            if mode == "dock":
                self.render_dock(self.active_ws())
            elif mode == "feed":
                self.feed_panel.refresh()
            elif mode == "files":
                self.files_panel.start(self.project_root())
            elif mode == "kanban":
                self.kanban_panel.refresh()
                self.log_panel.refresh()

    def on_state_file(self, *_):
        if not self.state_reload:  # one reload per burst of events: a save is a write, a rename and a hint
            self.state_reload = GLib.timeout_add(120, self.reload_tasks)

    def sync_from_disk(self):
        """Take what `cmux-gtk tasks` or an agent wrote to the state file since this window last looked (store.merge_disk
        decides field by field and board by card). True when something changed."""
        try:
            with open(self.state.path, encoding="utf-8") as f:
                disk = json.load(f)["workspaces"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        return merge_disk(self.state["workspaces"], self.state_base, disk)

    def reload_tasks(self):
        self.state_reload = 0
        if self.closed:
            return GLib.SOURCE_REMOVE
        if self.sync_from_disk():
            self.tasks_changed()
        return GLib.SOURCE_REMOVE

    def tasks_changed(self):
        """Tasks changed (here, in another window or through `cmux-gtk tasks`): redraw the board if it shows."""
        if self.closed:
            return
        if self.right_mode() == "kanban":
            self.kanban_panel.refresh()
            self.log_panel.refresh()

    def on_feed_changed(self):
        feed = self.app.feed
        pending = len(feed.requests) if feed else 0
        page = self.right_stack.get_page(self.feed_panel)
        page.set_title(f"Feed {pending}" if pending else "Feed")
        page.set_needs_attention(bool(pending))
        self.queue_render()  # panes and tabs waiting for an answer light up (or clear)
        if self.right_mode() == "feed":
            self.feed_panel.refresh()

    def project_root(self):
        """The focused terminal's repository, else its directory, else any terminal's in this workspace, else home."""
        ws = self.active_ws()
        cwd = self.meta.cwd.get(self.focused) or (ws and self.meta.summary(ws)[0]) or os.path.expanduser("~")
        git = git_info(cwd)
        return git[0] if git else cwd

    def act_show_files(self):
        self.show_right("files")

    def act_show_tasks(self):
        """The Tasks button beside the bell toggles the board, like the bell toggles its popover."""
        showing = self.right_mode() == "kanban"
        self.show_right(None if showing else "kanban")

    def act_show_feed(self):
        self.show_right("feed")

    def on_right_resized(self, paned, _pspec):
        width = paned.get_width() - paned.get_position()
        if self.right.get_visible() and not self.right_locked() and 200 <= width != self.settings.get("right_width"):
            self.settings["right_width"] = width
            if getattr(self, "right_timer", None):
                GLib.source_remove(self.right_timer)
            self.right_timer = GLib.timeout_add(500, lambda: setattr(self, "right_timer", None) or self.settings.save())

    def act_toggle_right_sidebar(self):
        self.show_right(None if self.right.get_visible() else self.right_stack.get_visible_child_name() or "dock")

    def act_show_dock(self):
        self.show_right("dock")

    def act_reload_dock_config(self):
        self.show_right("dock")
        self.dock_panel.reload()

    def pane_place(self, pane_id):
        """(workspace, screen, pane) holding `pane_id`, for resource API destinations."""
        tree = self.tree or {}
        for ws in tree.get("workspaces", []) + tree.get("hidden", []):  # a shared Dock's panes live in the hidden one
            for screen in ws["screens"]:
                for pane in screen["panes"]:
                    if pane["id"] == pane_id:
                        return ws, screen, pane
        return None

    def act_reopen_closed(self):
        history.reopen(self)

    def act_reopen_closed_workspace(self):
        history.choose_workspace(self)

    def act_unplaced_terminals(self):
        history.show_unplaced(self)

    def act_recover_tasks(self):
        history.show_orphan_boards(self)

    def focused_widget(self):
        return self.surfaces.get(self.focused)

    def active_ws(self):
        return self.tree and active(self.tree["workspaces"])

    def active_screen(self):
        ws = self.active_ws()
        return ws and main_screen(ws)

    def ws_by_id(self, ident):
        return next((ws for ws in (self.tree or {}).get("workspaces", []) if ws["id"] == ident), None)

    def ws_index(self, ident):
        return next((i for i, ws in enumerate((self.tree or {}).get("workspaces", [])) if ws["id"] == ident), None)

    def pane_data(self, pane_id):
        place = self.pane_place(pane_id)
        return place and place[2]

    def agent_status(self, tab):
        """working, blocked, or done (an idle agent whose finished turn nobody has seen yet); None otherwise.
        A roster `done` is an ended session, not a finished turn, so it shows nothing."""
        state = self.agents.get(tab["surface"])
        if state == "idle" and unread(tab):
            return "done"
        return state if state in ("working", "blocked") else None

    def needs_input(self, tab):
        """True when the agent in this tab waits for the person: it is blocked, or the Feed holds its permission request."""
        if self.agents.get(tab["surface"]) == "blocked":
            return True
        feed, terminal = self.app.feed, tab.get("terminal_id")
        return bool(feed and terminal and any(i["request"].get("terminal_id") == terminal for i in feed.requests.values()))

    def set_agent(self, surface, state):
        """Record an agent's state and when it changed (shown as "Done · 12m"). A turn that just ended offers to finish
        the task its terminal claimed."""
        old = self.agents.get(surface)
        self.agents[surface] = state
        if old != state:
            self.agent_since[surface] = time.time()
            self.stuck_warned.discard(surface)
            if old == "working" and state == "idle":
                self.offer_done(surface)

    def agent_age(self, tab):
        """Seconds since this tab's agent last changed state, or None when it has none. Counted from when this window
        first saw it, so after a restart it starts again."""
        since = self.agent_since.get(tab["surface"])
        return since and time.time() - since

    def terminal_ids(self, tab):
        return {i for i in (tab.get("terminal_resource_id"), tab.get("content_resource_id")) if i}

    def terminal_surface(self, terminal_id):
        for ws in (self.tree or {}).get("workspaces", []):
            for _pane, tab in tabs_of(ws):
                if terminal_id in self.terminal_ids(tab):
                    return tab["surface"]
        return None

    def focus_terminal(self, terminal_id):
        surface = self.terminal_surface(terminal_id)
        if surface is None:
            return self.toast("That terminal is closed")
        self.jump_to_surface(surface)

    def offer_done(self, surface):
        loc = locate(self.tree, surface)
        if loc is None:
            return
        ws, _pane, tab, _index = loc
        info = self.state["workspaces"].get(ws_key(ws), {})
        found = claimed_by(info, self.terminal_ids(tab))
        if not found:
            return
        task = found[0]

        def finish():
            if move_task(self.workspace_info(ws_key(ws)), task["id"], "done"):
                self.save_state()
                self.tasks_changed()
        self.toast(f"{task['claim'].get('agent') or 'The agent'} stopped. Is #{task['number']} done?", ("Move to Done", finish))

    def agent_tick(self):
        """Every 30 s: redraw the ages on the cards and warn once about an agent that has been working too long."""
        if self.closed:
            return GLib.SOURCE_REMOVE
        if self.agent_since and self.connected():
            self.queue_sidebar()
            feed = getattr(self.app, "feed", None)
            if self.right_mode() == "feed" and not (feed and feed.requests):  # a rebuild would drop what is typed in a request
                self.feed_panel.refresh()
        limit = self.settings["agent_stuck_minutes"] * 60
        for surface, state in list(self.agents.items()):
            if limit > 0 and state == "working" and surface not in self.stuck_warned and time.time() - self.agent_since.get(surface, time.time()) >= limit:
                self.stuck_warned.add(surface)
                self.warn_stuck(surface, limit)
        return GLib.SOURCE_CONTINUE

    def warn_stuck(self, surface, limit):
        loc = locate(self.tree, surface)
        if loc is None:
            return
        ws, _pane, tab, _index = loc
        title = f"Agent working for over {ago(limit)}"
        where = f"{self.tab_title(tab)} · {self.workspace_title(ws)}"
        self.toast(f"{title}: {where}", ("Go", lambda: self.jump_to_surface(surface)))
        if self.settings["notification_sound"] and not self.is_active():
            play_sound()
        if self.settings["desktop_notifications"] and not self.is_active():
            note = Gio.Notification.new(title)
            note.set_body(where)
            self.app.send_notification(f"cmux-{self.session}-stuck-{surface}", note)

    def workspace_info(self, key):
        return self.state["workspaces"].setdefault(key, {})

    def save_state(self):
        """Under the lock `cmux-gtk tasks` takes: first fold in what it wrote since this window last looked, so this save
        never undoes it, then write."""
        with locked(self.state.path):
            changed = self.sync_from_disk()
            self.state.save()
            self.state_base = copy.deepcopy(self.state["workspaces"])
        if changed:
            self.tasks_changed()

    def save_state_soon(self):
        """URL changes come in bursts (redirects, single-page apps): one write after a quiet second, not one each."""
        if not self.state_save_pending:
            self.state_save_pending = GLib.timeout_add(1000, self.flush_state)

    def flush_state(self):
        self.state_save_pending = 0
        self.save_state()
        return GLib.SOURCE_REMOVE

    def flush_pending_state(self):
        """Closing the window: a write still waiting for its timer happens now."""
        if self.state_save_pending:
            GLib.source_remove(self.state_save_pending)
            self.flush_state()

    def tab_title(self, tab):
        widget = self.surfaces.get(tab["surface"])
        cwd = self.meta.cwd.get(tab["surface"])
        return (tab.get("name") or (widget and widget.title()) or self.titles.get(tab["surface"]) or tab.get("title")
                or (cwd and short_path(cwd)) or ("Browser" if tab["kind"] == "browser" else "Terminal"))

    def workspace_title(self, ws):
        """A custom name, or the focused tab's title as the Mac app shows for unnamed workspaces."""
        name = ws.get("name") or ""
        if name and not DEFAULT_NAME.match(name):
            return name
        tab = focused_tab(ws)
        return (tab and self.tab_title(tab)) or name or "Workspace"

    def workspace_name(self, key):
        ws = next((w for w in (self.tree or {}).get("workspaces", []) if ws_key(w) == key), None)
        return ws and self.workspace_title(ws)

    def tab_anchor(self, surface):
        for view in self.pane_views.values():
            if surface in view.buttons:
                return view.buttons[surface]
        return self.title_widget

    # Focus, history and notifications ------------------------------------

    def on_surface_focus(self, widget):
        if not self.connected():
            return
        self.focused = widget.surface
        if widget.pane in self.dock.views:  # the Dock keeps its focus to itself: the main area's pane stays active
            self.dock_focused = widget.pane
            self.mark_seen(widget.surface)
            return
        self.focus_target, self.dock_focused = widget, None
        if widget.pane is not None and widget.pane != self.active_pane:
            self.active_pane = widget.pane
            self.ctl.call("focus-pane", pane=widget.pane)
        self.mark_seen(widget.surface)
        self.push_history()

    def on_tab_title(self, _surface):
        self.queue_titles()

    def mark_seen(self, surface):
        if not self.is_active() or not self.connected():
            return
        loc = locate(self.tree, surface)
        if loc and unread(loc[2]):
            self.ctl.call("ack-tab-notifications", surface=surface)
        self.notifications.mark_surface_read(surface)

    def push_history(self):
        ws = self.active_ws()
        if self.navigating is not None:
            target, self.navigating = self.navigating, None
            if target == self.focused:
                return
        if ws is None or self.history[self.history_pos:self.history_pos + 1] == [self.focused]:
            return
        del self.history[self.history_pos + 1:]
        self.history.append(self.focused)
        del self.history[:-100]
        self.history_pos = len(self.history) - 1

    def go_history(self, step):
        pos = self.history_pos + step
        while 0 <= pos < len(self.history):
            if locate(self.tree, self.history[pos]):
                self.history_pos, self.navigating = pos, self.history[pos]
                return self.jump_to_surface(self.history[pos])
            pos += step

    def jump_to_surface(self, surface):
        loc = locate(self.tree, surface)
        if loc is None:
            return self.toast("That tab is no longer open")
        ws, pane, _tab, index = loc
        self.ctl.call("select-tab", pane=pane["id"], index=index)
        if ws is self.window_dock:  # the shared Dock is not a workspace to switch to
            self.show_right("dock")
            widget = self.surfaces.get(surface)
            if widget is not None:
                GLib.idle_add(self.focus_once, widget)
        else:
            self.ctl.call("focus-pane", pane=pane["id"])
        self.present()

    def open_notification(self, nid):
        item = self.notifications.find(nid)
        if item:
            self.notifications.set_read([item])
            if item["surface"] is not None:
                self.jump_to_surface(item["surface"])
        self.present()

    # Find ----------------------------------------------------------------

    def find(self, text, backwards=False):
        widget = self.focused_widget()
        if widget is not None:
            widget.find(text, backwards)

    def on_find_closed(self):
        widget = self.focused_widget()
        if widget is not None:
            widget.find("")
            widget.focus_surface()

    # Browser -------------------------------------------------------------

    def browser_pane(self):
        screen = self.active_screen()
        for pane in screen["panes"] if screen else []:
            tab = current_tab(pane)
            if tab and tab["kind"] == "browser":
                return pane["id"]
        return None

    def open_url(self, url, split=False):
        """Links open in the in-app browser, like the Mac app: in a visible browser pane, else in a new split."""
        if not self.connected():
            return
        if not re.match(r"^(https?://|about:blank$)", url):
            return self.toast(f"Not opened: {url[:80]}")
        target = None if split else self.browser_pane()
        if target is not None:
            return self.ctl.call("new-browser-tab", url=url, pane=target)
        if self.active_pane is None:
            return self.ctl.call("new-browser-tab", url=url)

        self.ctl.call("split", lambda msg: self.fill_new_pane(
            msg, lambda pane, done: self.ctl.call("new-browser-tab", done, url=url, pane=pane)), pane=self.active_pane, dir="right")

    def fill_new_pane(self, msg, fill):
        """`split` and `new-workspace` always start a terminal. fill(pane, done) puts the wanted tab in the new pane;
        when it succeeds, that starter terminal is closed."""
        shell = (msg.get("data") or {}).get("surface")
        if not msg.get("ok") or shell is None:
            return self.toast(msg.get("error") or "Could not create the pane")

        def listed(listing):
            loc = locate(listing.get("data"), shell)
            if loc:
                # a refused fill keeps the default error report that its own callback replaced
                fill(loc[1]["id"], lambda r: self.close_tab(loc[2], listing["data"]) if r.get("ok") else self.ctl._report(r))
        self.ctl.call("list-workspaces", listed)

    # Menus and prompts ---------------------------------------------------

    def popup_menu(self, widget, menu, x, y):
        popover = Gtk.PopoverMenu.new_from_model(menu)
        open_on(popover, widget)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.set_has_arrow(False)
        popover.popup()

    def prompt(self, anchor, text, placeholder, on_done):
        if not anchor.get_mapped():  # a row of the hidden sidebar: a popover there never shows, then pops up when it returns
            anchor = self.title_widget
        entry = Gtk.Entry(text=text, placeholder_text=placeholder, width_chars=28)
        popover = Gtk.Popover(child=entry)
        open_on(popover, anchor)
        entry.connect("activate", lambda e: (on_done(e.get_text()), popover.popdown()))

        def show():  # next idle: opened from a context menu, the menu is still mapped and Wayland refuses a second grab
            popover.popup()
            entry.grab_focus()
            return GLib.SOURCE_REMOVE
        GLib.idle_add(show)

    def workspace_menu(self, row, x, y):
        ws = self.ws_by_id(row.id)
        if ws is None:
            return
        ident, info = row.id, self.state["workspaces"].get(ws_key(ws), {})
        gid = organize.group_of(self.state, ws)
        if organize.is_anchor(self.state, ws):
            return self.popup_menu(row, self.group_menu(gid), x, y)
        menu, names, more, close = Gio.Menu(), Gio.Menu(), Gio.Menu(), Gio.Menu()
        names.append_item(menu_item("Rename Workspace…", "ws-rename", ident))
        if ws.get("name") and not DEFAULT_NAME.match(ws["name"]):
            names.append_item(menu_item("Remove Custom Workspace Name", "ws-clear-name", ident))
        names.append_item(menu_item("Edit Workspace Description…", "ws-describe", ident))
        if info.get("description"):
            names.append_item(menu_item("Clear Workspace Description", "ws-clear-description", ident))
        colors = Gio.Menu()
        for label, value in list(COLORS.items()) + [("Clear Color", "")]:
            colors.append_item(menu_item(label, "ws-color", GLib.Variant("(xs)", (ident, value))))
        colors.append_item(menu_item("Choose Custom Color…", "ws-custom-color", ident))
        names.append_submenu("Workspace Color", colors)
        for label, action in (("Mark as Read", "ws-read"), ("Move Up", "ws-move-up"), ("Move Down", "ws-move-down")):
            more.append_item(menu_item(label, action, ident))
        status = Gio.Menu()
        for value, label in STATUSES:
            status.append_item(menu_item(("✓ " if (info.get("status") or "") == value else "") + label, "ws-status", GLib.Variant("(xs)", (ident, value))))
        more.append_submenu("Status", status)
        more.append_item(menu_item("Mark Workspace as Done", "ws-done", ident))
        more.append_item(menu_item("Open New Terminals in the Current Folder", "ws-set-root", ident))
        more.append_item(menu_item("Add Checklist Item…", "ws-add-check", ident))
        if any(item.get("done") for item in info.get("checklist") or []):
            more.append_item(menu_item("Clear Completed Checklist Items", "ws-clear-checks", ident))
        org = Gio.Menu()
        if len(self.selected_workspaces()) > 1:
            org.append("New Group from Selection", "win.group-selection")
        if gid is None:
            org.append_item(menu_item("Unpin Workspace" if info.get("pinned") else "Pin Workspace", "ws-pin", ident))
            org.append_item(menu_item("New Group from Workspace", "ws-group-new", ident))
        others = Gio.Menu()
        for other, group in self.state["groups"].items():
            if other != gid:
                others.append_item(menu_item(group.get("name") or other, "ws-move-to-group", GLib.Variant("(xs)", (ident, other))))
        if others.get_n_items():
            org.append_submenu("Move to Group", others)
        if gid is not None:
            org.append_item(menu_item("Remove from Group", "ws-ungroup", ident))
        org.append("New Empty Workspace Group", "win.new-group")
        close.append_item(menu_item("End All Processes…", "ws-kill", ident))
        close.append_item(menu_item("Close Workspace", "ws-close", ident))
        for section in (names, org, more, close):
            menu.append_section(None, section)
        self.popup_menu(row, menu, x, y)

    def group_menu(self, gid):
        group, menu, first, second = self.state["groups"][gid], Gio.Menu(), Gio.Menu(), Gio.Menu()
        for label, action in (("Rename Group…", "group-rename"), ("Unpin Group" if group.get("pinned") else "Pin Group", "group-pin"),
                              ("New Workspace in Group", "group-new-workspace"), ("Edit Group Config…", "group-edit-config")):
            first.append_item(menu_item(label, action, gid))
        for label, action in (("Ungroup Workspaces", "group-ungroup"), ("Delete Group…", "group-delete")):
            second.append_item(menu_item(label, action, gid))
        menu.append_section(None, first)
        custom = Gio.Menu()  # the group's cmux.json contextMenu; a separator starts a new section
        for index, item in enumerate(self.group_settings(gid)["menu"]):
            if item is None:
                menu.append_section(None, custom)
                custom = Gio.Menu()
            else:
                custom.append_item(menu_item(item["title"], "group-run", GLib.Variant("(si)", (gid, index))))
        if custom.get_n_items():
            menu.append_section(None, custom)
        menu.append_section(None, second)
        return menu

    def tab_menu(self, widget, surface, x, y):
        menu, first, second = Gio.Menu(), Gio.Menu(), Gio.Menu()
        for label, action in (("Rename Tab…", "tab-rename"), ("Move Tab to New Workspace", "tab-new-workspace")):
            first.append_item(menu_item(label, action, surface))
        loc = locate(self.tree, surface)
        if loc and loc[2]["kind"] == "pty":
            first.append_item(menu_item("Unpin Tab" if self.tab_pinned(loc[2]) else "Pin Tab", "tab-pin", surface))
        for label, action in (("Close Tab", "tab-close"), ("Close Other Tabs", "tab-close-others")):
            second.append_item(menu_item(label, action, surface))
        menu.append_section(None, first)
        menu.append_section(None, second)
        self.popup_menu(widget, menu, x, y)

    # Workspace commands --------------------------------------------------

    def on_workspace_clicked(self, _list, row):
        # A MULTIPLE ListBox that activates on one click adds the row to the selection; as on the Mac, only
        # Ctrl or Shift extends it, and a plain click leaves the clicked card the only selected one.
        keyboard = self.get_display().get_default_seat().get_keyboard()
        if not (keyboard and keyboard.get_modifier_state() & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)):
            self.sidebar.unselect_all()
            self.sidebar.select_row(row)
        self.select_workspace(row.id)

    def select_workspace(self, ident):
        index = self.ws_index(ident)
        if index is not None and self.connected():
            self.ctl.call("select-workspace", index=index)

    def move_workspace(self, ident, insertion):
        self.ctl.call("move-workspace", workspace=ident, index=insertion)

    def on_ws_rename(self, ident):
        ws, row = self.ws_by_id(ident), self.rows.get(ident)
        if ws and row:
            name = "" if DEFAULT_NAME.match(ws.get("name") or "") else ws.get("name") or ""
            self.prompt(row.title, name, "Workspace name",
                        lambda text: self.ctl.call("rename-workspace", workspace=ident, name=text.strip()))

    def on_ws_clear_name(self, ident):
        self.ctl.call("rename-workspace", workspace=ident, name="")

    def on_ws_describe(self, ident):
        ws = self.ws_by_id(ident)
        if ws is None:
            return
        info = self.workspace_info(ws_key(ws))
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                            top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        view.get_buffer().set_text(info.get("description") or "")
        dialog = Adw.AlertDialog(heading="Workspace Description", body=self.workspace_title(ws),
                                 extra_child=Gtk.ScrolledWindow(child=view, min_content_height=100, css_classes=["card"]))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def done(_dialog, response):
            if response == "save":
                buf = view.get_buffer()
                info["description"] = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip() or None
                self.save_state()
                self.queue_sidebar()
        dialog.connect("response", done)
        dialog.present(self)
        view.grab_focus()

    def on_ws_clear_description(self, ident):
        ws = self.ws_by_id(ident)
        if ws:
            self.workspace_info(ws_key(ws)).pop("description", None)
            self.save_state()
            self.queue_sidebar()

    def set_workspace_status(self, ident, status):
        ws = self.ws_by_id(ident)
        if ws:
            self.workspace_info(ws_key(ws))["status"] = status or None
            self.save_state()
            self.queue_sidebar()

    def on_ws_done(self, ident):
        self.set_workspace_status(ident, "done")

    def act_mark_done(self):
        ws = self.active_ws()
        if ws:
            self.on_ws_done(ws["id"])

    def on_ws_add_check(self, ident):
        ws, row = self.ws_by_id(ident), self.rows.get(ident)
        if ws and row:
            def add(text):
                if text.strip():
                    self.workspace_info(ws_key(ws)).setdefault("checklist", []).append({"text": text.strip(), "done": False})
                    self.save_state()
                    self.queue_sidebar()
            self.prompt(row.title, "", "Checklist item", add)

    def act_add_checklist_item(self):
        ws = self.active_ws()
        if ws:
            self.on_ws_add_check(ws["id"])

    def on_ws_clear_checks(self, ident):
        ws = self.ws_by_id(ident)
        if ws:
            info = self.workspace_info(ws_key(ws))
            info["checklist"] = [i for i in info.get("checklist") or [] if not i.get("done")]
            self.save_state()
            self.queue_sidebar()

    def toggle_check(self, key, index, done):
        items = self.workspace_info(key).get("checklist") or []
        if 0 <= index < len(items) and items[index].get("done") != done:
            items[index]["done"] = done
            self.save_state()

    def selected_workspaces(self):
        return [row.id for row in self.sidebar.get_selected_rows()]

    def act_group_selection(self):
        """Mac ⌘⇧G: the selected workspaces (Ctrl+click in the sidebar) become a group; the first one is its anchor."""
        selected = [ws for ws in self.tree["workspaces"] if ws["id"] in self.selected_workspaces()]
        if len(selected) < 2:
            return self.toast("Select two or more workspaces with Ctrl+click first")
        gid = organize.new_group_id(self.state)
        self.state["groups"][gid] = {"name": organize.new_group_name(self.state), "anchor": ws_key(selected[0]), "collapsed": False, "pinned": False}
        for ws in selected:
            self.workspace_info(ws_key(ws))["group"] = gid
        self.save_state()
        self.refresh()

    def on_ws_custom_color(self, ident):
        ws = self.ws_by_id(ident)
        if ws is None:
            return
        current = theme.rgba(self.workspace_info(ws_key(ws)).get("color") or "#0090ff")

        def chosen(dialog, result):
            try:
                rgba = dialog.choose_rgba_finish(result)
            except GLib.Error:
                return  # cancelled
            self.set_workspace_color(ident, "#%02x%02x%02x" % (round(rgba.red * 255), round(rgba.green * 255), round(rgba.blue * 255)))
        Gtk.ColorDialog(with_alpha=False, title="Workspace Color").choose_rgba(self, current, None, chosen)

    def set_workspace_color(self, ident, color):
        ws = self.ws_by_id(ident)
        if ws:
            self.workspace_info(ws_key(ws))["color"] = color or None
            self.save_state()
            self.queue_sidebar()

    def on_ws_read(self, ident):
        ws = self.ws_by_id(ident)
        for _pane, tab in tabs_of(ws) if ws else []:
            if unread(tab):
                self.ctl.call("ack-tab-notifications", surface=tab["surface"])
            self.notifications.mark_surface_read(tab["surface"])

    def on_ws_move_up(self, ident):
        index = self.ws_index(ident)
        if index:
            self.move_workspace(ident, index - 1)

    def on_ws_move_down(self, ident):
        index = self.ws_index(ident)
        if index is not None and index < len(self.tree["workspaces"]) - 1:
            self.move_workspace(ident, index + 2)  # insertion index; the server removes the source first

    def on_ws_close(self, ident):
        ws = self.ws_by_id(ident)
        if ws is None:
            return
        if any(self.tab_pinned(t) for _p, t in tabs_of(ws)):  # refused anyway: say so before asking to confirm
            return self.toast(f"“{self.workspace_title(ws)}” has pinned tabs: unpin them to close it")
        dialog = Adw.AlertDialog(heading="Close workspace?", body=history.close_note(self, ws))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("close", "Close Workspace")
        dialog.set_response_appearance("close", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", lambda _d, r: r == "close" and self.close_workspace(ident))
        dialog.present(self)

    # Tab commands --------------------------------------------------------

    def new_tab(self, pane, command=None):
        """A new tab starts at the size of the tab it sits behind, so the shell's first prompt is drawn for that grid.
        `command` is typed into it once it starts."""
        ws = self.active_ws()
        params = {"pane": pane, "cwd": self.terminal_dir(ws)}
        shown = current_tab(self.pane_data(pane))
        widget = shown and self.surfaces.get(shown["surface"])
        if isinstance(widget, Term) and widget.size:
            params["cols"], params["rows"] = widget.size
        self.ctl.call("new-tab", lambda msg: self.bootstrap(msg, self.bootstrap_ws(pane, ws), command), **params)

    def bootstrap_ws(self, pane, ws):
        """The workspace whose ssh line a new terminal in `pane` types: none for a Dock pane, which is no remote shell."""
        return None if pane in self.dock.views else ws

    def bootstrap(self, msg, ws, command=None):
        """After creating a terminal in `ws`: type the workspace's bootstrap (ssh into its host, cmux.json env), then `command`."""
        if not msg.get("ok"):
            return self.toast(msg.get("error") or "Could not open a terminal")
        text = ws and self.state["workspaces"].get(ws_key(ws), {}).get("bootstrap")
        for line in filter(None, [text, command]):
            self.ctl.call("send", surface=msg["data"]["surface"], text=line + "\r")

    def new_browser_tab(self, pane):
        self.ctl.call("new-browser-tab", url="about:blank", pane=pane)

    def split(self, pane, direction):
        """With other tabs in the pane, the shown tab moves into the new split. A lone tab stays (moving it would leave
        an empty pane), so the split opens a new terminal in the same directory, as on macOS."""
        if pane is None:
            return
        data = self.pane_data(pane)
        shown = current_tab(data)
        if shown is None or len(data.get("tabs", [])) < 2:
            ws = self.active_ws()
            root = self.terminal_dir(ws)
            if shown is not None and self.meta.cwd.get(shown["surface"]) != root:
                # `split` has no cwd and starts in the pane's directory: replace that starter with a terminal in `root`
                return self.ctl.call("split", lambda msg: self.fill_new_pane(msg, lambda new, done: self.ctl.call(
                    "new-tab", lambda r: (self.bootstrap(r, self.bootstrap_ws(pane, ws)), r.get("ok") and done(r)),
                    pane=new, cwd=root)), pane=pane, dir=direction)
            return self.ctl.call("split", lambda msg: self.bootstrap(msg, self.bootstrap_ws(pane, ws)), pane=pane, dir=direction)
        self.ctl.call("split", lambda msg: self.fill_new_pane(msg, lambda new, done: self.move_tab(shown["surface"], new, done)),
                      pane=pane, dir=direction)

    def select_tab(self, pane, index):
        self.ctl.call("select-tab", pane=pane, index=index)
        if pane != self.active_pane:
            self.ctl.call("focus-pane", pane=pane)

    def close_surface(self, surface, remember=True):
        """Closing a terminal tab ends its shell, as on macOS. The server only removes the placement and would keep the
        terminal running unseen. Uses a fresh listing when the tab is newer than this window's tree.
        `remember` keeps it for Reopen Last Closed; tabs the app opened only for a moment pass False."""
        def close(tab, tree):
            if remember and self.tab_pinned(tab):  # only the person closes tabs with remember; a pinned one stays
                return self.toast(f"“{self.tab_title(tab)}” is pinned: unpin it to close it")
            if remember:
                history.remember_tab(self, tab)
            self.close_tab(tab, tree)
        loc = locate(self.tree, surface)
        if loc:
            return close(loc[2], self.tree)

        def listed(listing):
            found = locate(listing.get("data"), surface)
            if found:
                close(found[2], listing["data"])
        self.ctl.call("list-workspaces", listed)

    def close_tab(self, tab, tree, done=None):
        """A terminal shown nowhere else is closed (ending its process and placement); a browser tab, or a terminal
        also placed elsewhere, loses only this placement. Falls back to close-surface if terminal.close is refused."""
        shared = any(t is not tab and t.get("terminal_id") and t.get("terminal_id") == tab.get("terminal_id")
                     for ws in tree["workspaces"] for _p, t in tabs_of(ws))
        if tab["kind"] != "pty" or shared or not tab.get("terminal_resource_id"):
            return self.ctl.call("close-surface", done, surface=tab["surface"])
        def closed(reply):
            if reply.get("ok"):
                self.refresh()  # resource API mutations send no tree event to protocol-v12 subscribers
                self.sweep([tab["terminal_resource_id"]])
                return done and done(reply)
            self.toast("The tab closed, but its terminal may still be running on the server")
            self.ctl.call("close-surface", done, surface=tab["surface"])
        self.ctl.request("terminal.close", closed, idempotency_key=close_key(tab), terminal=tab["terminal_resource_id"])

    def sweep(self, ids, label=None, wait=2.0):
        """Ends what the server's close left running. It signals the terminal's process groups, which a program that
        started its own session (a daemon, an MCP server that outlived its agent) survives, and that keeps using memory
        unseen. They are found by the terminal id in their environment (procs.py) once `wait` seconds have let the normal
        shutdown finish. A `label` (the kill switch) always reports; otherwise only leftovers are mentioned."""
        ids = [i for i in ids if i]
        if not ids:
            return

        def work():
            time.sleep(wait)
            found = procs.listing(ids)
            survivors = procs.end(found) if found else []
            GLib.idle_add(self.swept, label, len(found), procs.summary(found)[1], len(survivors))
        threading.Thread(target=work, daemon=True).start()

    def swept(self, label, count, megabytes, survivors):
        plural = f"{count} leftover process{'es' if count != 1 else ''}"
        if survivors:
            self.toast(f"{survivors} process{'es' if survivors != 1 else ''} would not stop: check them with a task manager")
        elif label:
            self.toast(f"“{label}”: every process ended" + (f" ({plural} of the closed terminals, about {megabytes} MB)" if count else ""))
        elif count:
            self.toast(f"Ended {plural} of the closed terminal (about {megabytes} MB)")
        return GLib.SOURCE_REMOVE

    def workspace_terminals(self, ws):
        """The tabs of `ws` that run a terminal the server can close."""
        return [t for _p, t in tabs_of(ws) if t["kind"] == "pty" and t.get("terminal_resource_id")]

    def on_ws_kill(self, ident):
        """Kill switch: ends every process of the workspace's terminals, whatever they are doing, and closes those tabs. The
        workspace itself, its name, color and Tasks board stay."""
        ws = self.ws_by_id(ident)
        if ws is None:
            return
        tabs, title = self.workspace_terminals(ws), self.workspace_title(ws)
        if not tabs:
            return self.toast(f"“{title}” has no terminal running")
        ids = [t["terminal_resource_id"] for t in tabs]
        count, megabytes = procs.summary(procs.listing(ids))
        dialog = Adw.AlertDialog(
            heading=f"End all processes in “{title}”?",
            body=f"{count} process{'es' if count != 1 else ''} in {len(tabs)} terminal{'s' if len(tabs) != 1 else ''} "
                 f"(about {megabytes} MB) will be stopped and those tabs close. Unsaved work in them is lost. "
                 "The workspace, its Tasks board and settings stay.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("kill", "End All Processes")
        dialog.set_response_appearance("kill", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.connect("response", lambda _d, r: r == "kill" and self.kill_workspace(ident, tabs, title))
        dialog.present(self)

    def kill_workspace(self, ident, tabs, title):
        left = [len(tabs)]

        def closed(_reply):
            left[0] -= 1
            if not left[0]:
                self.refresh()
        for tab in tabs:
            self.ctl.request("terminal.close", closed, idempotency_key=close_key(tab), terminal=tab["terminal_resource_id"])
        self.sweep([t["terminal_resource_id"] for t in tabs], label=title)

    def close_workspace(self, ident, done=None, remember=True):
        """close-workspace keeps its terminals running unplaced. By default they are ended first, as on macOS, so nothing
        keeps running unseen; with the setting on they stay (Terminals Without a Tab, and Reopen Closed Workspace puts
        them back). A terminal also shown in another workspace is never ended here."""
        ws = self.ws_by_id(ident)
        if ws and remember and any(self.tab_pinned(t) for _p, t in tabs_of(ws)):
            return self.toast(f"“{self.workspace_title(ws)}” has pinned tabs: unpin them to close it")
        if ws and remember:
            history.remember_workspace(self, ws)
        elsewhere = {t.get("terminal_id") for other in self.tree["workspaces"] if other is not ws for _p, t in tabs_of(other)}
        ended = []
        for tab in self.workspace_terminals(ws) if ws and not (remember and self.settings["keep_terminals_on_workspace_close"]) else []:
            if tab.get("terminal_id") and tab["terminal_id"] in elsewhere:
                continue
            ended.append(tab["terminal_resource_id"])
            self.ctl.request("terminal.close", lambda _r: None, idempotency_key=close_key(tab), terminal=tab["terminal_resource_id"])
        self.sweep(ended)
        self.ctl.call("close-workspace", done, workspace=ident)

    def rename_tab(self, surface, anchor):
        loc = locate(self.tree, surface)
        if loc:
            self.prompt(anchor, loc[2].get("name") or "", "Tab name",
                        lambda text: self.ctl.call("rename-surface", surface=surface, name=text.strip()))

    def drop_tab(self, value, pane, index):
        kind, ident = parse_payload(value, self.session) or (None, None)
        if kind == "tab" and pane is not None:
            self.ctl.call("move-tab", surface=ident, pane=pane, index=index)

    def move_tab_to_workspace(self, surface, ws_id):
        ws = self.ws_by_id(ws_id)
        screen = ws and active(ws["screens"])
        pane = screen and next((p for p in screen["panes"] if p["id"] == screen["active_pane"]), None)
        if pane:
            self.ctl.call("move-tab", surface=surface, pane=pane["id"], index=len(pane.get("tabs", [])))

    def on_tab_rename(self, surface):
        self.rename_tab(surface, self.tab_anchor(surface))

    def on_tab_close(self, surface):
        self.close_surface(surface)

    def on_tab_close_others(self, surface):
        loc = locate(self.tree, surface)
        for tab in loc[1].get("tabs", []) if loc else []:
            if tab["surface"] != surface and not self.tab_pinned(tab):
                self.close_surface(tab["surface"])

    def on_tab_new_workspace(self, surface):
        self.ctl.call("new-workspace", lambda msg: self.fill_new_pane(msg, lambda pane, done: self.move_tab(surface, pane, done)))

    def move_tab(self, surface, pane, done=None):
        self.ctl.call("move-tab", done, surface=surface, pane=pane, index=0)

    def tab_pinned(self, tab):
        return bool(tab.get("terminal_id")) and tab["terminal_id"] in self.state.get("pinned_tabs", [])

    def on_tab_pin(self, surface):
        """A pinned terminal tab is not closed by Close Tab, Close Other Tabs or Close Workspace, and the server
        never closes it for idleness (its idle-close policy is cleared)."""
        loc = locate(self.tree, surface)
        if not loc or not loc[2].get("terminal_id"):
            return
        pinned, ident = self.state.setdefault("pinned_tabs", []), loc[2]["terminal_id"]
        if ident in pinned:
            pinned.remove(ident)
        else:
            pinned.append(ident)
            self.ctl.call("set-terminal-idle-policy", surface=surface, idle_close_seconds=None)
        self.save_state()
        self.queue_render()

    def workspace_root(self, ws):
        """The folder the user pinned for the workspace's new terminals; None when none is pinned or it is gone."""
        root = self.state["workspaces"].get(ws_key(ws), {}).get("pinned_root")
        return root if root and os.path.isdir(root) else None

    def start_root(self, ws):
        """The folder the workspace's first terminal reported (note_root); None until one did or when it is gone."""
        root = self.state["workspaces"].get(ws_key(ws), {}).get("root")
        return root if root and os.path.isdir(root) else None

    def note_root(self, surface, cwd):
        """The first directory a workspace's terminal reports is where the workspace started."""
        loc = cwd and locate(self.tree, surface)
        if loc and not self.start_root(loc[0]):
            self.workspace_info(ws_key(loc[0]))["root"] = cwd
            self.save_state()

    def terminal_dir(self, ws):
        """Where a new terminal opens: the pinned folder, else the folder the workspace started in, else home."""
        return (ws and (self.workspace_root(ws) or self.start_root(ws))) or os.path.expanduser("~")

    def on_ws_set_root(self, ident):
        ws = self.ws_by_id(ident)
        cwd = ws and self.meta.summary(ws)[0]
        if cwd:
            self.workspace_info(ws_key(ws))["pinned_root"] = cwd
            self.save_state()
            self.toast(f"New terminals open in {short_path(cwd)}")

    # Actions -------------------------------------------------------------

    def run_action(self, name):
        if not self.connected() and name not in LOCAL_ACTIONS:
            return
        numbered = re.fullmatch(r"(workspace|tab)-(\d)", name)
        if numbered:
            return (self.jump_workspace if numbered[1] == "workspace" else self.jump_tab)(int(numbered[2]))
        kind, _, direction = name.partition("-")
        if kind in ("focus", "resize") and direction in DIRECTIONS:
            return self.focus_direction(direction) if kind == "focus" else self.resize_pane(direction)
        getattr(self, "act_" + name.replace("-", "_"))()

    def act_new_workspace(self):
        ws = self.active_ws()
        gid = ws and organize.group_of(self.state, ws)
        if gid:
            return self.new_workspace_in_group(gid, after=ws["id"])
        self.ctl.call("new-workspace")

    # Pins and groups ------------------------------------------------------

    def created_workspace(self, then):
        """new-workspace, then then(new workspace, fresh listing) once the server lists it."""
        def created(msg):
            surface = (msg.get("data") or {}).get("surface")
            if surface is None:
                return self.toast(msg.get("error") or "Could not create a workspace")

            def listed(listing):
                loc = locate(listing.get("data"), surface)
                if loc:
                    then(loc[0], listing["data"]["workspaces"])
            self.ctl.call("list-workspaces", listed)
        self.ctl.call("new-workspace", created)

    def new_workspace_in_group(self, gid, after):
        """A new workspace inside a group, placed by cmux.json `newWorkspacePlacement` (Mac): afterCurrent (after
        `after`, or after the anchor for the header's + button), top (after the anchor) or end (after the last member)."""
        placement = self.group_settings(gid)["placement"]

        def place(new, workspaces):
            group = self.state["groups"].get(gid)
            if group is None:
                return
            self.workspace_info(ws_key(new))["group"] = gid
            self.save_state()
            anchor = next((ws["id"] for ws in workspaces if ws_key(ws) == group.get("anchor")), None)
            members = [ws["id"] for ws in organize.members(self.state, workspaces, gid) if ws["id"] != new["id"]]
            ref = members[-1] if placement == "end" and members else after if placement == "afterCurrent" and after is not None else anchor
            index = next((i for i, ws in enumerate(workspaces) if ws["id"] == ref), None)
            if index is not None:
                self.move_workspace(new["id"], index + 1)
        self.created_workspace(place)

    def group_anchor_cwd(self, gid):
        anchor = (self.state["groups"].get(gid) or {}).get("anchor")
        ws = next((w for w in (self.tree or {}).get("workspaces", []) if ws_key(w) == anchor), None)
        return ws and self.meta.summary(ws)[0]

    def group_settings(self, gid):
        return group_config(self.group_anchor_cwd(gid))

    def on_group_edit_config(self, gid):
        """Mac "Edit Group Config…": ~/.config/cmux/cmux.json, started with an entry for this group's directory."""
        path = user_config()
        if not os.path.exists(path):
            cwd = self.group_anchor_cwd(gid) or os.path.expanduser("~")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"workspaceGroups": {"byCwd": {cwd: {"color": "", "newWorkspacePlacement": "afterCurrent",
                                                               "contextMenu": ["newWorkspace"]}}}}, f, indent=2)
        self.open_in_editor(path, 1)

    def on_group_run(self, gid, index):
        menu = self.group_settings(gid)["menu"]
        if 0 <= index < len(menu) and menu[index] is not None:
            self.run_config_action(menu[index], self.group_anchor_cwd(gid))

    def run_config_action(self, action, cwd=None):
        """Run a cmux.json action: a built-in, a named `commands` entry, or a command or agent typed into the current
        terminal or (by default) a new tab in the current pane. A project's actions ask first, as its commands do."""
        kind, run = action["kind"], action["run"]
        if kind == "builtin":
            if run in ("copyWorkingDirectory", "copyProjectRoot"):
                path = self.project_root() if run == "copyProjectRoot" else self.meta.cwd.get(self.focused) or os.path.expanduser("~")
                self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(path))
                return self.toast(f"Copied {path}")
            return self.run_action(BUILTINS[run][0])
        if kind == "workspaceCommand":
            command = next((c for c in custom_commands(cwd or self.meta.cwd.get(self.focused) or os.path.expanduser("~")) if c["name"] == run), None)
            if command is None:
                return self.toast(f"cmux.json has no command named “{run}”")
            return self.run_workspace_command(command) if command["workspace"] else self.run_custom_command(command, self.focused_widget())

        def go():
            widget = self.focused_widget()
            if action["target"] == "currentTerminal":
                if not isinstance(widget, Term):
                    return self.toast("Focus a terminal to run this")
                return self.ctl.call("send", surface=widget.surface, text=run + "\r")
            self.new_tab(self.target_pane(), command=run)
        if action["personal"] and not action["confirm"]:
            return go()
        dialog = Adw.AlertDialog(heading=f"Run “{action['title']}”?", body=run)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("run", "Run")
        dialog.set_response_appearance("run", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _d, r: r == "run" and go())
        dialog.present(self)

    def act_new_group(self):
        """New empty group: a fresh workspace becomes its anchor, named Group N (Mac ⌃⌘G)."""
        self.created_workspace(lambda new, _all: self.make_group(new))

    def make_group(self, ws):
        gid = organize.new_group_id(self.state)
        self.state["groups"][gid] = {"name": organize.new_group_name(self.state), "anchor": ws_key(ws), "collapsed": False, "pinned": False}
        self.workspace_info(ws_key(ws))["group"] = gid
        self.save_state()
        self.refresh()

    def toggle_group(self, gid):
        if gid in self.state["groups"]:
            self.state["groups"][gid]["collapsed"] = not self.state["groups"][gid].get("collapsed")
            self.save_state()
            self.queue_sidebar()

    def set_flag(self, info, key):
        info[key] = not info.get(key)
        self.save_state()
        self.refresh()  # the next render moves rows to match

    def act_toggle_pin(self):
        ws = self.active_ws()
        if ws:
            gid = organize.group_of(self.state, ws)
            self.set_flag(self.state["groups"][gid] if gid else self.workspace_info(ws_key(ws)), "pinned")

    def on_ws_pin(self, ident):
        ws = self.ws_by_id(ident)
        if ws:
            self.set_flag(self.workspace_info(ws_key(ws)), "pinned")

    def on_ws_group_new(self, ident):
        ws = self.ws_by_id(ident)
        if ws:
            self.make_group(ws)

    def on_ws_ungroup(self, ident):
        ws = self.ws_by_id(ident)
        if ws:
            self.workspace_info(ws_key(ws)).pop("group", None)
            self.save_state()
            self.refresh()

    def on_ws_move_to_group(self, ident, gid):
        ws = self.ws_by_id(ident)
        if ws and gid in self.state["groups"]:
            self.workspace_info(ws_key(ws))["group"] = gid
            self.save_state()
            self.refresh()

    def on_group_rename(self, gid):
        anchor = next((ws for ws in self.tree["workspaces"] if organize.is_anchor(self.state, ws) and organize.group_of(self.state, ws) == gid), None)
        row = anchor and self.rows.get(anchor["id"])
        if row:
            def rename(text):
                if text.strip() and gid in self.state["groups"]:
                    self.state["groups"][gid]["name"] = text.strip()
                    self.save_state()
                    self.queue_sidebar()
            self.prompt(row.title, self.state["groups"][gid].get("name", ""), "Group name", rename)

    def on_group_pin(self, gid):
        self.set_flag(self.state["groups"][gid], "pinned")

    def on_group_new_workspace(self, gid):
        self.new_workspace_in_group(gid, after=None)

    def on_group_ungroup(self, gid):
        for ws in organize.members(self.state, self.tree["workspaces"], gid):
            self.workspace_info(ws_key(ws)).pop("group", None)
        self.state["groups"].pop(gid, None)
        self.save_state()
        self.refresh()

    def on_group_delete(self, gid):
        group = self.state["groups"].get(gid)
        members = organize.members(self.state, self.tree["workspaces"], gid)
        if group is None:
            return
        dialog = Adw.AlertDialog(heading=f"Delete “{group.get('name')}”?",
                                 body=f"Its {len(members)} workspaces will be closed. " + (
                                     "Their terminals keep running (see Terminals Without a Tab) and each workspace can come back with Reopen Closed Workspace."
                                     if self.settings["keep_terminals_on_workspace_close"] else "Every terminal in them will end."))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete Group")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)

        def done(_d, response):
            if response == "delete":
                for ws in members:
                    self.close_workspace(ws["id"])
        dialog.connect("response", done)
        dialog.present(self)

    # Find in directory ----------------------------------------------------

    def act_find_in_directory(self):
        find_open = self.right_mode() == "find"
        self.show_search(not find_open)

    def show_search(self, on):
        """The Mac's ⌘⇧F search, rooted at the focused terminal's repository (or its directory)."""
        if not on:
            return self.show_right(None)
        self.show_right("find")
        if on:
            self.search.start(self.project_root())

    def open_in_editor(self, path, line):
        """A search result opens at its line in $VISUAL or $EDITOR, in a new tab of the focused pane."""
        def opened(msg):
            if not msg.get("ok"):
                return self.toast(msg.get("error") or "Could not open a terminal")
            command = f'${{VISUAL:-${{EDITOR:-vi}}}} +{int(line)} {shlex.quote(path)}'
            self.ctl.call("send", surface=msg["data"]["surface"], text=command + "\r")
        self.ctl.call("new-tab", opened, pane=self.active_pane, cwd=os.path.dirname(path))

    def drop_files(self, term, paths):
        """Files dropped on a terminal: their quoted paths are typed in. In an SSH workspace they are uploaded first
        (scp over the workspace's shared connection) and the remote paths are typed, as the Mac app does."""
        if not paths:
            return
        loc = locate(self.tree, term.surface)
        destination = loc and self.state["workspaces"].get(ws_key(loc[0]), {}).get("ssh")
        if not destination:
            return term.insert(" ".join(shlex.quote(p) for p in paths) + " ")
        remote = [f"/tmp/cmux-upload-{uuid.uuid4().hex[:8]}-{os.path.basename(p)}" for p in paths]
        argv = ["scp", *self.ssh_options(), "-o", "BatchMode=yes", "-q"]
        self.toast(f"Uploading {len(paths)} file{'s' if len(paths) > 1 else ''} to {destination}…")

        def upload(i):
            if i == len(paths):
                return term.insert(" ".join(shlex.quote(r) for r in remote) + " ")
            proc = Gio.Subprocess.new([*argv, paths[i], f"{destination}:{remote[i]}"], Gio.SubprocessFlags.STDERR_PIPE)

            def done(proc, result):
                ok, _out, err = proc.communicate_utf8_finish(result)
                if proc.get_exit_status() != 0:
                    return self.toast(f"Upload failed: {(err or '').strip()[:120] or 'no SSH connection'}")
                upload(i + 1)
            proc.communicate_utf8_async(None, None, done)
        upload(0)

    def insert_path(self, text):
        widget = self.focused_widget()
        if not isinstance(widget, Term):
            return self.toast("Focus a terminal to insert the path")
        widget.conn.call("send", surface=widget.surface, text=shlex.quote(text))

    # SSH workspaces -------------------------------------------------------

    @staticmethod
    def ssh_options():
        # One shared connection per host: later tabs, splits and the browser proxy reuse it without asking again.
        control = os.path.join(GLib.get_user_runtime_dir(), "cmux-ssh-%C")
        return ["-o", "ControlMaster=auto", "-o", f"ControlPath={control}", "-o", "ControlPersist=600"]

    def act_new_ssh_workspace(self):
        destination = Adw.EntryRow(title="Destination: user@host or a host from ~/.ssh/config")
        command = Adw.EntryRow(title="Initial command (optional)")
        tmux = Adw.EntryRow(title="Attach to tmux session (optional)")
        rows = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
        for row in (destination, command, tmux):
            rows.append(row)
        dialog = Adw.AlertDialog(heading="New SSH Workspace", extra_child=rows)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("connect", "Connect")
        dialog.set_response_appearance("connect", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("connect")
        dialog.connect("response", lambda _d, r: r == "connect" and self.new_ssh_workspace(
            destination.get_text().strip(), command.get_text().strip(), tmux.get_text().strip()))
        dialog.present(self)

    @staticmethod
    def ssh_terminal(argv):
        """Run ssh so that a failure stays readable: the tab waits for Enter after an error instead of vanishing.
        A session that ends normally closes the tab."""
        script = ('"$@"; status=$?; if [ "$status" -ne 0 ]; then printf "\\nssh exited with status %s. Press Enter to close.\\n" "$status"; '
                  'read -r _; fi')
        return ["sh", "-c", script, "cmux-ssh", *argv]

    def new_ssh_workspace(self, destination, command="", tmux=""):
        """A workspace for a remote machine (Mac `cmux ssh`): its terminals, later tabs and splits run on the host."""
        if not SSH_DESTINATION.match(destination) or destination.startswith("-"):
            return self.toast("That is not an SSH destination")
        shell = self.ssh_terminal(["ssh", *self.ssh_options(), destination])
        if tmux:  # attach to (or create) a tmux session on the host, so the work there survives disconnects
            first = self.ssh_terminal(["ssh", *self.ssh_options(), "-t", destination, f"tmux new-session -A -s {shlex.quote(tmux)}"])
        else:
            first = self.ssh_terminal(["ssh", *self.ssh_options(), "-t", destination, f'{command}; exec "$SHELL" -l']) if command else shell

        def created(msg):
            if not msg.get("ok"):
                return self.toast(msg.get("error") or "Could not create the workspace")
            data = msg["data"]
            info = self.workspace_info(data["key"])
            info["ssh"], info["bootstrap"] = destination, "exec " + shlex.join(shell)
            self.save_state()
            self.ctl.call("create-terminal", lambda r: r.get("ok") and self.ctl.call("select-workspace", index=data["index"]),
                          workspace=data["workspace"], argv=first, name=destination)
        self.ctl.call("create-workspace", created, name=destination)

    def ssh_proxy(self, ws):
        """A SOCKS proxy through the workspace's SSH connection, so its browser tabs see the remote network (and
        remote localhost). None for a local workspace, or when the connection is not up yet."""
        destination = ws and self.state["workspaces"].get(ws_key(ws), {}).get("ssh")
        if not destination:
            return None
        if destination not in self.proxies:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            try:
                done = subprocess.run(["ssh", *self.ssh_options(), "-O", "forward", "-D", f"127.0.0.1:{port}", destination],
                                      capture_output=True, timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired):
                done = None
            if done is None or done.returncode != 0:
                self.toast(f"No SSH connection to {destination} yet; this browser tab uses the local network")
                return None
            self.proxies[destination] = f"socks5://127.0.0.1:{port}"
        return self.proxies[destination]

    # Default terminal -----------------------------------------------------

    def open_terminal(self, cwd=None, command=None, title=None, hold=False):
        """What Ctrl+Alt+T, Open in Terminal and `-e` ask a default terminal for: a new workspace in `cwd`, running
        `command` (argv). Without --hold the workspace closes when the command ends."""
        if self.tree is None or not self.connected():
            return self.after_connect.append(lambda: self.open_terminal(cwd, command, title, hold))
        name = title or (command and os.path.basename(command[0])) or (cwd and os.path.basename(cwd.rstrip("/"))) or ""
        params = {"cwd": cwd} if cwd else {}
        if command and not hold:
            params["argv"] = command

        def created(msg):
            if not msg.get("ok"):
                return self.toast(msg.get("error") or "Could not create the workspace")
            data = msg["data"]
            if command and not hold:
                self.ephemeral.add(data["key"])

            def made(result):
                if not result.get("ok"):
                    return self.toast(result.get("error") or "Could not start the terminal")
                if command and hold:  # typed into a shell, so the shell stays after the command
                    self.ctl.call("send", surface=result["data"]["surface"], text=shlex.join(command) + "\r")
                self.ctl.call("select-workspace", index=data["index"])
            self.ctl.call("create-terminal", made, workspace=data["workspace"], **params)
        self.ctl.call("create-workspace", created, **({"name": name} if name else {}))
        self.present()

    def act_close_workspace(self):
        ws = self.active_ws()
        if ws:
            self.on_ws_close(ws["id"])

    def act_rename_workspace(self):
        ws = self.active_ws()
        if ws:
            self.on_ws_rename(ws["id"])

    def act_edit_description(self):
        ws = self.active_ws()
        if ws:
            self.on_ws_describe(ws["id"])

    def step_workspace(self, delta):
        workspaces, ws = self.tree["workspaces"], self.active_ws()
        if ws:
            self.ctl.call("select-workspace", index=(workspaces.index(ws) + delta) % len(workspaces))

    def act_next_workspace(self):
        self.step_workspace(1)

    def act_previous_workspace(self):
        self.step_workspace(-1)

    def jump_workspace(self, n):
        count = len(self.tree["workspaces"]) if self.tree else 0
        if count and (n == 9 or n <= count):
            self.ctl.call("select-workspace", index=count - 1 if n == 9 else n - 1)

    def act_toggle_sidebar(self):
        self.side.set_visible(not self.side.get_visible())
        self.on_geometry_changed()

    def on_geometry_changed(self, *_):
        """Saved a moment after the change, so it is kept even when the app is killed rather than closed."""
        if self.geometry_timer:
            GLib.source_remove(self.geometry_timer)
        self.geometry_timer = GLib.timeout_add(500, self.on_geometry_timer)

    def on_geometry_timer(self):
        self.geometry_timer = 0
        return self.save_geometry()

    def save_geometry(self):
        if self.geometry_timer:
            GLib.source_remove(self.geometry_timer)
            self.geometry_timer = 0
        width, height = self.get_default_size()  # GTK keeps the unmaximized size here
        now = {"window_width": width, "window_height": height, "window_maximized": self.is_maximized(),
               "sidebar_visible": self.side.get_visible()}
        if any(self.settings.get(key) != value for key, value in now.items()):
            self.settings.update(now)
            self.settings.save()
        return GLib.SOURCE_REMOVE

    def on_sidebar_resized(self, paned, _pspec):
        if self.side.get_visible() and paned.get_position() != self.settings["sidebar_width"]:
            self.settings["sidebar_width"] = paned.get_position()
            if getattr(self, "width_timer", None):
                GLib.source_remove(self.width_timer)
            self.width_timer = GLib.timeout_add(500, lambda: setattr(self, "width_timer", None) or self.settings.save())

    def act_new_tab(self):
        self.new_tab(self.target_pane())

    def act_close_tab(self):
        if self.focused is not None:
            self.close_surface(self.focused)

    def act_rename_tab(self):
        if self.focused is not None:
            self.on_tab_rename(self.focused)

    def act_next_tab(self):
        self.ctl.call("select-tab", pane=self.target_pane(), delta=1)

    def act_previous_tab(self):
        self.ctl.call("select-tab", pane=self.target_pane(), delta=-1)

    def jump_tab(self, n):
        pane = self.target_pane()
        tabs = (self.pane_data(pane) or {}).get("tabs") or []
        if tabs and (n == 9 or n <= len(tabs)):
            self.ctl.call("select-tab", pane=pane, index=len(tabs) - 1 if n == 9 else n - 1)

    def act_split_right(self):
        self.split(self.target_pane(), "right")

    def act_split_down(self):
        self.split(self.target_pane(), "down")

    def focus_direction(self, direction):
        self.ctl.call("focus-direction", lambda _m: None, pane=self.active_pane, dir=direction)  # no neighbor is not an error here

    def resize_pane(self, direction):
        """Move the nearest divider of the right orientation, as Mac ⌃⇧HJKL does."""
        screen = self.active_screen()
        axis = "right" if direction in ("left", "right") else "down"
        path = (screen and ancestors(screen["layout"], self.active_pane)) or []
        node = next((n for n in reversed(path) if n["dir"] == axis), None)
        if node:
            step = 0.05 if direction in ("right", "down") else -0.05
            self.ctl.call("set-split-ratio", split=node["split"], ratio=round(min(max(node["ratio"] + step, 0.05), 0.95), 4))

    def act_toggle_zoom(self):
        self.ctl.call("zoom-pane", pane=self.active_pane)

    def act_equalize_splits(self):
        screen = self.active_screen()
        for node in splits(screen["layout"]) if screen else []:
            self.ctl.call("set-split-ratio", split=node["split"], ratio=0.5)

    def act_flash_pane(self):
        view = self.pane_views.get(self.active_pane)
        if view:
            view.add_css_class("flash")
            GLib.timeout_add(500, lambda: view.remove_css_class("flash") or GLib.SOURCE_REMOVE)

    def act_new_browser(self):
        self.open_url("about:blank", split=True)

    def act_new_browser_tab(self):
        self.new_browser_tab(self.target_pane())

    def act_focus_address(self):
        widget = self.focused_widget()
        if isinstance(widget, Browser):
            return widget.focus_entry()
        browser = next((self.surfaces.get(current_tab(p)["surface"]) for p in (self.active_screen() or {}).get("panes", [])
                        if current_tab(p) and current_tab(p)["kind"] == "browser"), None)
        if browser:
            browser.focus_entry()
        else:
            self.act_new_browser()

    def act_import_browser(self):
        import_browser(self)

    def act_devtools(self):
        widget = self.focused_widget()
        if isinstance(widget, Browser):
            widget.devtools()

    def act_show_notifications(self):
        self.bell.popup()

    def act_jump_unread(self):
        marked = [(t["notification"].get("sequence", 0), t["surface"]) for ws in self.tree["workspaces"]
                  for _p, t in tabs_of(ws) if unread(t)]
        if marked:
            return self.jump_to_surface(max(marked)[1])
        item = next((i for i in self.notifications.unread() if i["surface"] is not None and locate(self.tree, i["surface"])), None)
        if item:
            return self.open_notification(item["id"])
        self.toast("No unread notifications")

    def act_toggle_unread(self):
        item = next((i for i in self.notifications.items if i["surface"] == self.focused), None)
        if item:
            self.notifications.set_read([item], not item["read"])

    def act_defer_unread(self):
        """Mac ⌃⌘U: put the current item back as the oldest unread, then go to the newest other unread."""
        items = [i for i in self.notifications.items if i["surface"] == self.focused]
        if items:
            items[0]["read"], items[0]["time"] = False, min(i["time"] for i in self.notifications.items) - 1
            self.notifications.items.sort(key=lambda i: -i["time"])
            self.notifications.win.on_notifications_changed()
        target = next((i for i in self.notifications.unread() if i["surface"] not in (None, self.focused) and locate(self.tree, i["surface"])), None)
        if target:
            self.jump_to_surface(target["surface"])
        else:
            self.toast("No other unread notifications")

    def act_mark_all_read(self):
        self.notifications.set_read(self.notifications.items)
        for ws in self.tree["workspaces"] if self.tree and self.connected() else []:
            for _pane, tab in tabs_of(ws):
                if unread(tab):
                    self.ctl.call("ack-tab-notifications", surface=tab["surface"])

    def act_clear_notifications(self):
        self.act_mark_all_read()
        self.notifications.clear()

    def act_find(self):
        self.find_bar.set_search_mode(True)
        self.find_entry.grab_focus()

    def act_find_next(self):
        self.find(self.find_entry.get_text())

    def act_find_previous(self):
        self.find(self.find_entry.get_text(), True)

    def act_use_selection_for_find(self):
        widget = self.focused_widget()
        text = widget.selection() if widget else ""
        if text:
            self.find_entry.set_text(text.strip())
            self.find_bar.set_search_mode(True)

    def act_clear_scrollback(self):
        widget = self.focused_widget()
        if widget:
            widget.clear_scrollback()

    def act_copy(self):
        widget = self.focused_widget()
        if widget and widget.kind == "pty" and not widget.selection():
            # The server may have moved focus since the user selected text in another pane: copy where the selection is.
            widget = next((w for w in self.surfaces.values() if w.kind == "pty" and w.selection()), widget)
            if not widget.selection():
                return self.toast("Nothing selected. In apps that use the mouse, hold Shift while dragging to select.")
        if widget:
            widget.copy()

    def copy_text(self, scrollback):
        """Put the focused terminal's screen (or all of its scrollback) on the clipboard: the way to take a long answer."""
        widget = self.focused_widget()
        if not widget or widget.kind != "pty":
            return
        text = widget.text(scrollback)
        if not text:
            return self.toast("Nothing to copy")
        self.get_clipboard().set(text)
        lines = text.count("\n") + 1
        self.toast(f"Copied {lines} line{'s' if lines != 1 else ''}")

    def answer_of(self, tab):
        """The last answer of the agent in `tab` as it wrote it (Claude Code's transcript), or "" when there is none."""
        path = codeblocks.transcript_for(self.terminal_ids(tab), self.meta.cwd.get(tab["surface"]))
        return (path and codeblocks.last_answer(path)) or ""

    def last_answer(self):
        """The focused terminal's agent's last answer, or "" with a toast."""
        tab = focused_tab(self.active_ws()) if self.active_ws() else None
        text = self.answer_of(tab) if tab else ""
        if not text:
            self.toast("No Claude Code answer found for this terminal")
        return text

    def put_on_clipboard(self, text, what):
        self.get_clipboard().set(text)
        lines = text.count("\n") + 1
        self.toast(f"Copied: {what} ({lines} line{'s' if lines != 1 else ''})")

    def act_copy_answer(self):
        text = self.last_answer()
        if text:
            self.put_on_clipboard(text, "the last answer")

    def act_copy_code(self):
        self.copy_menu(self.target_pane(), self.content)

    def copy_choices(self, tab):
        """[(title, value)] offered for a terminal tab. The agent's answer comes from its transcript, so a command that
        the screen cuts or wraps is copied whole; the screen itself covers a terminal without an agent."""
        answer = self.answer_of(tab)
        choices = codeblocks.snippets(answer)
        if answer:
            choices.append(("whole answer", answer))
        widget = self.surfaces.get(tab["surface"])
        screen = widget.text(False) if isinstance(widget, Term) else ""
        if screen:
            choices.append(("visible screen", screen))
        return choices

    def copy_menu(self, pane_id, anchor):
        """The list behind the Copy button of a pane: one click on a row copies it."""
        tab = current_tab(self.pane_data(pane_id))
        if not tab:
            return
        if tab["kind"] == "browser":
            url = self.state["browser_urls"].get(tab.get("tab_resource_id")) or tab.get("url")
            return url and self.put_on_clipboard(url, "the address")
        choices = self.copy_choices(tab)
        if not choices:
            return self.toast("Nothing to copy yet")
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for title, value in choices:
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            inner.append(Gtk.Label(label=title, xalign=0, css_classes=["dim-label", "caption"]))
            if title not in ("whole answer", "visible screen"):
                preview = "\n".join(value.strip().split("\n")[:3])
                inner.append(Gtk.Label(label=preview, xalign=0, width_chars=52, max_width_chars=52,
                                       ellipsize=Pango.EllipsizeMode.END, css_classes=["monospace"]))
            button = Gtk.Button(child=inner, css_classes=["flat"], tooltip_text="Copy")
            button.connect("clicked", lambda _b, title=title, value=value: (
                popover.popdown(), self.put_on_clipboard(value, title)))
            box.append(button)
        popover.set_child(Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=440,
                                             propagate_natural_height=True, propagate_natural_width=True))
        open_on(popover, anchor)
        popover.popup()

    def act_copy_screen(self):
        self.copy_text(False)

    def act_copy_scrollback(self):
        self.copy_text(True)

    def act_paste(self):
        widget = self.focused_widget()
        if widget:
            widget.paste()

    def zoom_focused(self, factor):
        widget = self.focused_widget()
        if widget:
            widget.zoom(1.0 if factor is None else min(max(widget.scale * factor, 0.5), 3.0))

    def act_zoom_in(self):
        self.zoom_focused(1.1)

    def act_zoom_out(self):
        self.zoom_focused(1 / 1.1)

    def act_zoom_reset(self):
        self.zoom_focused(None)

    def act_command_palette(self):
        items = []
        for name, label, _defaults in ACTIONS:
            if not re.fullmatch(r"(workspace|tab)-\d", name):
                shortcut = accels(self.settings, name)
                items.append((label, "", accel_label(shortcut[:1]) if shortcut else "", lambda name=name: self.run_action(name)))
        for ws in (self.tree or {}).get("workspaces", []):
            title = self.workspace_title(ws)
            items.append((title, "Workspace", "", lambda i=ws["id"]: self.select_workspace(i)))
            for _pane, tab in tabs_of(ws):
                items.append((self.tab_title(tab), f"Tab in {title}", "", lambda s=tab["surface"]: self.jump_to_surface(s)))
        cwd = self.meta.cwd.get(self.focused) or os.path.expanduser("~")
        target = self.focused_widget()
        for command in custom_commands(cwd):
            run = ((lambda c=command: self.run_workspace_command(c)) if command["workspace"]
                   else (lambda c=command: self.run_custom_command(c, target)))
            items.append((command["name"], command.get("description") or command["command"] or "Workspace layout", "", run))
        for action in custom_actions(cwd).values():
            if action["palette"]:
                items.append((action["title"], action["subtitle"] or "Action", "", lambda a=action: self.run_config_action(a, cwd)))
        CommandPalette(items).present(self)

    def run_custom_command(self, command, widget):
        """cmux.json `command`: typed into `widget`. A project's cmux.json is untrusted, so its commands always ask first."""
        if not isinstance(widget, Term) or widget.surface not in self.surfaces:
            return self.toast("Focus a terminal to run a command")

        def run():
            self.ctl.call("send", surface=widget.surface, text=command["command"] + "\r")
        if not command.get("confirm") and command.get("global"):
            return run()
        dialog = Adw.AlertDialog(heading=f"Run “{command['name']}”?", body=command["command"])
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("run", "Run")
        dialog.set_response_appearance("run", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _d, r: r == "run" and run())
        dialog.present(self)

    def run_workspace_command(self, command):
        """A cmux.json `workspace` command, with the Mac's `restart` rule when a workspace of that name is open.
        A project's cmux.json is untrusted, so first show what it would type and ask."""
        definition = dict(command["workspace"])
        if not isinstance(definition.get("name"), str) or not definition["name"].strip():
            definition["name"] = command["name"]
        try:
            _layout, panes, _cwd = layouts.plan(definition, command["base"])
        except (ValueError, TypeError) as e:
            return self.toast(f"cmux.json workspace: {e}")

        def go():
            existing = next((ws for ws in self.tree["workspaces"] if ws.get("name") == definition["name"]), None)
            build = lambda: layouts.build(self, definition, command["base"])  # noqa: E731
            if existing is None or command["restart"] == "new":
                return build()
            if command["restart"] == "ignore":
                return self.select_workspace(existing["id"])
            if command["restart"] == "recreate":
                return self.close_workspace(existing["id"], lambda r: r.get("ok") and build(), remember=False)
            dialog = Adw.AlertDialog(heading=f"“{definition['name']}” is already open")
            for response, label in (("cancel", "Cancel"), ("switch", "Switch to It"), ("recreate", "Recreate"), ("new", "Open Another")):
                dialog.add_response(response, label)
            dialog.set_default_response("switch")
            dialog.connect("response", lambda _d, r: (self.select_workspace(existing["id"]) if r == "switch" else
                                                      self.close_workspace(existing["id"], lambda m: m.get("ok") and build(), remember=False)
                                                      if r == "recreate" else build() if r == "new" else None))
            dialog.present(self)
        if command["global"]:
            return go()
        typed = [s for s in [definition.get("setup")] + [spec["command"] for pane in panes for spec in pane] if isinstance(s, str) and s.strip()]
        dialog = Adw.AlertDialog(heading=f"Open workspace “{definition['name']}”?",
                                 body=f"From {command['base']}/cmux.json. It will type:\n" + ("\n".join(typed) or "(no commands)"))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("open", "Open")
        dialog.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _d, r: r == "open" and go())
        dialog.present(self)

    def act_back(self):
        self.go_history(-1)

    def act_forward(self):
        self.go_history(1)

    def act_new_window(self):
        self.app.new_window()

    def act_settings(self):
        SettingsDialog(self.app).present(self)

    def act_reload_config(self):
        self.app.apply_settings()
        self.toast("Configuration reloaded")

    def act_quit(self):
        self.app.quit()

    def act_quit_all(self):
        """Quit leaves every terminal and the cmux-tui server running for the next launch. This ends them: each terminal
        of the session (with a tab or without), the server, and what they left running, then quits."""
        def listed(reply):
            ids = [t["id"] for t in reply.get("result") or []] if reply.get("ok") else []
            count, megabytes = procs.summary(procs.listing(ids))
            dialog = Adw.AlertDialog(
                heading="Quit and end everything?",
                body=f"{len(ids)} terminal{'s' if len(ids) != 1 else ''} ({count} process{'es' if count != 1 else ''}, about "
                     f"{megabytes} MB), agents included, and the cmux-tui server will stop. Unsaved work in them is lost. "
                     "Workspaces, their settings and Tasks boards stay.")
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("end", "End Everything and Quit")
            dialog.set_response_appearance("end", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.connect("response", lambda _d, r: r == "end" and self.end_everything(ids))
            dialog.present(self)
        self.ctl.request("terminal.list", listed)

    def end_everything(self, ids):
        from .app import server_exe  # app imports this module
        left = [len(ids)]

        def closed(_reply=None):
            left[0] -= 1
            if left[0] <= 0:
                threading.Thread(target=stop, daemon=True).start()

        def stop():
            exe = server_exe()
            try:  # stopping the server alone leaves its terminals running; they are closed first
                exe and subprocess.run([exe, "server", "stop", "--socket", self.path], capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                pass  # quitting still ends what it can
            procs.end(procs.listing(ids))  # a program that started its own session outlives its terminal's close
            GLib.idle_add(self.app.quit)
        for tid in ids:
            self.ctl.request("terminal.close", closed, idempotency_key=f"cmux-gtk-close-{tid}", terminal=tid)
        if not ids:
            closed()

    def act_about(self):
        Adw.AboutDialog(application_name="cmux", application_icon="com.cmuxterm.gtk", developer_name="Manaflow", version=__version__,
                        website="https://cmux.com", license_type=Gtk.License.GPL_3_0,
                        comments="The terminal built for coding agents. Linux frontend for cmux-tui.").present(self)

    # Settings and lifetime ----------------------------------------------

    def apply_settings(self):
        for widget in self.surfaces.values():
            if isinstance(widget, Term):
                widget.restyle()
        if self.connected():
            self.send_default_colors()
        self.queue_render()

    def on_close_request(self, _window):
        self.flush_pending_state()
        self.save_geometry()
        self.closed = True
        self.state_monitor.cancel()
        if self.ctl:
            self.ctl.close()
        self.app.on_window_closed(self)
        return False
