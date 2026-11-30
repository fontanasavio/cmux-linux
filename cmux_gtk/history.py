"""Reopening closed things (Mac ⌘⇧T Reopen Last Closed, Reopen Closed Workspace), and terminals that run without a tab.

A closed tab ends its terminal, as on macOS, so reopening starts a new one where the old one was (directory, name,
URL). Terminals the server keeps running without any tab (closed by older builds or other clients, or started
unplaced) can be put back into a tab with their process and screen intact.
"""
import time
import uuid

from gi.repository import Adw, Gtk

from .conn import ws_key

LIMIT = 30  # closed items remembered per session


def push(win, entry):
    closed = win.state.setdefault("closed", [])
    closed.append({**entry, "time": time.time()})
    del closed[:-LIMIT]
    win.save_state()


def remember_tab(win, tab):
    if tab["kind"] == "browser":
        widget = win.surfaces.get(tab["surface"])
        url = (widget and widget.view and widget.view.get_uri()) or tab.get("url") or "about:blank"
        push(win, {"kind": "browser", "title": win.tab_title(tab), "url": url})
    else:
        push(win, {"kind": "terminal", "title": win.tab_title(tab), "name": tab.get("name"), "cwd": win.meta.cwd.get(tab["surface"])})


def remember_workspace(win, ws):
    info = win.state["workspaces"].get(ws_key(ws), {})
    push(win, {"kind": "workspace", "title": win.workspace_title(ws), "name": ws.get("name"), "cwd": win.meta.summary(ws)[0],
               "description": info.get("description"), "color": info.get("color")})


def reopen(win, kinds=("terminal", "browser", "workspace")):
    closed = win.state.get("closed", [])
    index = next((i for i in range(len(closed) - 1, -1, -1) if closed[i]["kind"] in kinds), None)
    if index is None:
        return win.toast("Nothing closed to reopen")
    entry = closed.pop(index)
    win.save_state()
    cwd = {"cwd": entry["cwd"]} if entry.get("cwd") else {}
    if entry["kind"] == "browser":
        return win.ctl.call("new-browser-tab", url=entry.get("url") or "about:blank", pane=win.target_pane())
    if entry["kind"] == "terminal":
        def named(msg):
            if msg.get("ok") and entry.get("name"):
                win.ctl.call("rename-surface", surface=msg["data"]["surface"], name=entry["name"])
        return win.ctl.call("new-tab", named, pane=win.target_pane(), **cwd)

    def created(msg):
        if not msg.get("ok"):
            return win.toast(msg.get("error") or "Could not reopen the workspace")
        data = msg["data"]
        info = win.workspace_info(data["key"])
        info.update({k: entry[k] for k in ("description", "color") if entry.get(k)})
        win.save_state()
        win.ctl.call("create-terminal", lambda r: r.get("ok") and win.ctl.call("select-workspace", index=data["index"]),
                     workspace=data["workspace"], **cwd)
    win.ctl.call("create-workspace", created, **({"name": entry["name"]} if entry.get("name") else {}))


def unplaced(win, then):
    """then(terminal snapshots that run with no tab) from the server's terminal.list."""
    def listed(reply):
        terminals = reply.get("result") if reply.get("ok") else None
        then([t for t in terminals or [] if not t.get("tab_ids")])
    win.ctl.request("terminal.list", listed)


def announce(win):
    """After connecting: say so when terminals are running unseen, with a way to see them."""
    def found(terminals):
        running = [t for t in terminals if t.get("running")]
        if running:
            toast = Adw.Toast(title=f"{len(running)} terminal{'s' if len(running) > 1 else ''} running without a tab",
                              button_label="Show", timeout=10)
            toast.connect("button-clicked", lambda _t: show_unplaced(win))
            win.toasts.add_toast(toast)
    unplaced(win, found)


def show_unplaced(win):
    unplaced(win, lambda terminals: UnplacedDialog(win, terminals).present(win))


class UnplacedDialog(Adw.Dialog):
    def __init__(self, win, terminals):
        super().__init__(title="Terminals Without a Tab", content_width=600, content_height=520)
        self.win = win
        self.list = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START)
        for terminal in terminals:
            self.list.append(self.row(terminal))
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        body.append(Gtk.Label(label="These terminals are still running on the server but are not shown in any tab. "
                                    "Open one to get it back with its process and screen, or end it.",
                              wrap=True, xalign=0, css_classes=["dim-label"]))
        body.append(self.list)
        self.stack = Gtk.Stack()
        self.stack.add_named(Gtk.ScrolledWindow(child=body, vexpand=True), "list")
        self.stack.add_named(Adw.StatusPage(icon_name="utilities-terminal-symbolic", title="Every terminal has a tab"), "empty")
        self.stack.set_visible_child_name("list" if terminals else "empty")
        header = Adw.HeaderBar()
        self.end_all = Gtk.Button(label="End All", css_classes=["destructive-action"], sensitive=bool(terminals))
        self.end_all.connect("clicked", lambda _b: self.confirm_end_all())
        header.pack_start(self.end_all)
        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        self.set_child(view)

    def row(self, terminal):
        last = (terminal.get("extra") or {}).get("last_command") or {}
        state = "running" if terminal.get("running") else f"exited {terminal.get('lifecycle', '')}".strip()
        if last.get("exit_code") is not None and terminal.get("running"):
            state += f" · last command exited {last['exit_code']}"
        row = Adw.ActionRow(title=terminal.get("title") or terminal["id"], subtitle=" · ".join(filter(None, [terminal.get("cwd"), state])),
                            title_lines=1, subtitle_lines=2, use_markup=False)
        row.terminal = terminal
        for label, css, fn in (("Open Here", "suggested-action", self.open), ("End", "destructive-action", self.end)):
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER, css_classes=[css])
            button.connect("clicked", lambda _b, fn=fn: fn(terminal, row))
            row.add_suffix(button)
        return row

    def drop(self, row):
        if row.get_parent() is self.list:
            self.list.remove(row)
        if self.list.get_first_child() is None:
            self.stack.set_visible_child_name("empty")
            self.end_all.set_sensitive(False)

    def open(self, terminal, row):
        """Place the terminal as a new tab in the focused pane; its process, history and screen are unchanged."""
        place = self.win.pane_place(self.win.target_pane())
        if place is None:
            return self.win.toast("Open a workspace with a pane first")
        ws, screen, pane = place

        def done(reply):
            if reply.get("ok"):
                self.drop(row)
                self.win.refresh()  # resource API mutations send no tree event to protocol-v12 subscribers
            else:
                self.win.toast(str((reply.get("error") or {}).get("message", "Could not open the terminal")))
        self.win.ctl.request("terminal.project", done, idempotency_key=f"cmux-gtk-project-{uuid.uuid4().hex}",
                             terminal=terminal["id"], destination_workspace=ws["resource_id"],
                             destination_screen=screen["resource_id"], destination_pane=pane["resource_id"],
                             index=len(pane.get("tabs", [])))

    def end(self, terminal, row):
        self.win.ctl.request("terminal.close", lambda r: r.get("ok") and self.drop(row),
                             idempotency_key=f"cmux-gtk-close-{terminal['id']}", terminal=terminal["id"])

    def confirm_end_all(self):
        rows, child = [], self.list.get_first_child()
        while child is not None:
            rows.append(child)
            child = child.get_next_sibling()
        dialog = Adw.AlertDialog(heading=f"End {len(rows)} terminals?",
                                 body="Their processes stop, including any agent or server running in them.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("end", "End All")
        dialog.set_response_appearance("end", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", lambda _d, r: r == "end" and [self.end(row.terminal, row) for row in rows])
        dialog.present(self)
