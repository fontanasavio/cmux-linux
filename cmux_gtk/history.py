"""Reopening closed things (Mac ⌘⇧T Reopen Last Closed, Reopen Closed Workspace), and terminals that run without a tab.

A closed tab ends its terminal, as on macOS, so reopening starts a new one where the old one was (directory, name,
URL). Terminals the server keeps running without any tab (closed by older builds or other clients, or started
unplaced) can be put back into a tab with their process and screen intact.
"""
import copy
import os
import time
import uuid

from gi.repository import Adw, Gtk

from . import kanban, layouts
from .conn import main_screen, tabs_of, ws_key

LIMIT = 30  # closed tabs, and closed workspaces, remembered per session (counted apart)


def push(win, entry):
    closed = win.state.setdefault("closed", [])
    closed.append({**entry, "time": time.time()})
    # Counted apart: a workspace carries a whole board, and closing a few dozen tabs must not push it out of the list.
    for is_workspace in (True, False):
        same = [e for e in closed if (e["kind"] == "workspace") == is_workspace]
        for old in same[:-LIMIT]:
            closed.remove(old)
    win.save_state()


def remember_tab(win, tab):
    if tab["kind"] == "browser":
        widget = win.surfaces.get(tab["surface"])
        url = (widget and widget.view and widget.view.get_uri()) or tab.get("url") or "about:blank"
        push(win, {"kind": "browser", "title": win.tab_title(tab), "url": url})
    else:
        push(win, {"kind": "terminal", "title": win.tab_title(tab), "name": tab.get("name"), "cwd": win.meta.cwd.get(tab["surface"])})


def layout_definition(win, ws):
    """The workspace's main screen as a cmux.json `workspace` definition (layouts.py): splits and their ratios, tabs with
    their folders, names and URLs, and the focused tab. A terminal carries its id, so Reopen Closed Workspace can put a
    still-running one back. shortcut: only the main screen is saved, and a stack becomes a column of panes."""
    definition = {"name": ws.get("name") or "", "cwd": win.meta.summary(ws)[0]}
    screen = main_screen(ws) if ws.get("screens") else None
    if not screen:
        return definition
    panes = {p["id"]: p for p in screen["panes"]}

    def surface(tab, focused):
        if tab["kind"] == "browser":
            widget = win.surfaces.get(tab["surface"])
            url = (widget and widget.view and widget.view.get_uri()) or tab.get("url") or "about:blank"
            spec = {"type": "browser", "url": url, "name": tab.get("name")}
        else:
            spec = {"type": "terminal", "name": tab.get("name"), "cwd": win.meta.cwd.get(tab["surface"])}
            if tab.get("terminal_resource_id") and not tab.get("dead"):
                spec["terminal"] = tab["terminal_resource_id"]
        if focused:
            spec["focus"] = True
        return spec

    def leaf(pane_id):
        pane = panes.get(pane_id) or {}
        tabs = pane.get("tabs", [])
        focus = pane_id == screen.get("active_pane") and pane.get("active_tab", 0)
        return {"pane": {"surfaces": [surface(t, pane_id == screen.get("active_pane") and i == focus) for i, t in enumerate(tabs)]
                         or [{"type": "terminal"}]}}

    def column(ids):
        if len(ids) == 1:
            return leaf(ids[0])
        return {"direction": "vertical", "split": 1 / len(ids), "children": [leaf(ids[0]), column(ids[1:])]}

    def node(n):
        if n["type"] == "split":
            return {"direction": "horizontal" if n["dir"] == "right" else "vertical", "split": n.get("ratio", 0.5),
                    "children": [node(n["a"]), node(n["b"])]}
        if n["type"] == "stack":
            return column(n["panes"])
        return leaf(n["pane"])
    try:
        definition["layout"] = node(screen["layout"])
    except (KeyError, TypeError, IndexError):
        pass  # an unfamiliar shape: the workspace reopens with one terminal, its board and settings still come back
    return definition


def remember_workspace(win, ws):
    """Keeps a copy of the workspace's whole record (Tasks board, checklist, pinned, color, description…) and its layout so
    Reopen Closed Workspace gives it all back; the original record stays in the state file, never deleted."""
    info = win.state["workspaces"].get(ws_key(ws), {})
    push(win, {"kind": "workspace", "title": win.workspace_title(ws), "name": ws.get("name"), "cwd": win.meta.summary(ws)[0],
               "description": info.get("description"), "color": info.get("color"), "key": ws_key(ws),
               "info": copy.deepcopy(info), "layout": layout_definition(win, ws)})


def close_note(win, ws):
    """What closing `ws` ends and what it keeps, for the confirmation: the person should not have to guess."""
    terminals = sum(1 for _pane, tab in tabs_of(ws) if tab["kind"] == "pty")
    cards = len(kanban.tasks(win.state["workspaces"].get(ws_key(ws), {})))
    plural = f"{terminals} terminal{'s' if terminals != 1 else ''}"
    if not terminals:
        ends = "No terminal is running in it"
    elif win.settings["keep_terminals_on_workspace_close"]:
        ends = f"{plural} keep running (see Terminals Without a Tab)"
    else:
        ends = f"{plural} will end (their running programs stop)"
    keeps = (f" Its Tasks board ({cards} task{'s' if cards != 1 else ''}) and settings are kept: "
             "Reopen Closed Workspace brings them back.") if cards else " Reopen Closed Workspace brings back its settings."
    return f"“{win.workspace_title(ws)}”: {ends}.{keeps}"


def surface_count(node):
    if not isinstance(node, dict):
        return 0
    if "pane" in node:
        return len((node["pane"] or {}).get("surfaces", []))
    return sum(surface_count(child) for child in node.get("children", []))


def time_ago(when):
    seconds = max(0, time.time() - when)
    for limit, unit, size in ((60, "", 0), (3600, " min", 60), (86400, " h", 3600), (None, " d", 86400)):
        if limit is None or seconds < limit:
            return "just now" if not unit else f"{int(seconds // size)}{unit} ago"
    return "a while ago"


def closed_workspaces(win):
    """The closed workspaces, newest first, each with what it holds, for the picker."""
    rows = []
    for entry in reversed(win.state.get("closed", [])):
        if entry["kind"] != "workspace":
            continue
        tabs = surface_count((entry.get("layout") or {}).get("layout")) or 1
        cards = len(kanban.tasks(copy.deepcopy(entry.get("info") or {})))  # a copy: tasks() tidies the record it reads
        detail = " · ".join([f"{tabs} tab{'s' if tabs != 1 else ''}", f"{cards} task{'s' if cards != 1 else ''}",
                             f"closed {time_ago(entry['time'])}"])
        rows.append({"entry": entry, "title": entry.get("title") or entry.get("name") or "Workspace", "detail": detail})
    return rows


def reopen(win, kinds=("terminal", "browser", "workspace")):
    closed = win.state.get("closed", [])
    index = next((i for i in range(len(closed) - 1, -1, -1) if closed[i]["kind"] in kinds), None)
    if index is None:
        return win.toast("Nothing closed to reopen")
    entry = closed[index]
    if entry["kind"] == "workspace":  # stays listed until its reopening worked
        return reopen_workspace(win, entry)
    closed.pop(index)
    win.save_state()
    cwd = {"cwd": entry["cwd"]} if entry.get("cwd") else {}
    if entry["kind"] == "browser":
        return win.ctl.call("new-browser-tab", url=entry.get("url") or "about:blank", pane=win.target_pane())

    def named(msg):
        if msg.get("ok") and entry.get("name"):
            win.ctl.call("rename-surface", surface=msg["data"]["surface"], name=entry["name"])
    win.ctl.call("new-tab", named, pane=win.target_pane(), **cwd)


def reopen_workspace(win, entry):
    """A new workspace with the saved layout (splits, tabs, folders, URLs), the saved record (Tasks board, checklist, color…)
    and every terminal that is still running put back with its process and screen; the rest start fresh shells."""
    closed = win.state.get("closed", [])
    saved = entry.get("info") or {k: entry[k] for k in ("description", "color") if entry.get(k)}  # older entries: these two only
    base = entry.get("cwd") or os.path.expanduser("~")
    definition = entry.get("layout") or {"name": entry.get("name") or "", "cwd": entry.get("cwd")}
    try:
        layouts.plan(definition, base)
    except (ValueError, TypeError, KeyError):
        definition = {"name": entry.get("name") or "", "cwd": entry.get("cwd")}  # an unreadable layout: one terminal

    def forget():
        if entry in closed:
            closed.remove(entry)
            win.save_state()
    unplaced(win, lambda terminals: layouts.build(
        win, definition, base, restore=saved, alive={t["id"] for t in terminals if t.get("running")}, created_cb=forget))


def choose_workspace(win):
    """Reopen Closed Workspace: the only one closed reopens at once; with several, pick which."""
    rows = closed_workspaces(win)
    if not rows:
        return win.toast("No closed workspace to reopen")
    if len(rows) == 1:
        return reopen_workspace(win, rows[0]["entry"])
    ClosedWorkspacesDialog(win, rows).present(win)


class ClosedWorkspacesDialog(Adw.Dialog):
    def __init__(self, win, rows):
        super().__init__(title="Reopen Closed Workspace", content_width=520, content_height=460)
        self.win = win
        listing = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START)
        for row in rows:
            item = Adw.ActionRow(title=row["title"], subtitle=row["detail"], title_lines=1, use_markup=False)
            button = Gtk.Button(label="Reopen", valign=Gtk.Align.CENTER, css_classes=["suggested-action"])
            button.connect("clicked", lambda _b, entry=row["entry"]: self.choose(entry))
            item.add_suffix(button)
            listing.append(item)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        body.append(listing)
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=body, vexpand=True))
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)

    def choose(self, entry):
        self.close()
        reopen_workspace(self.win, entry)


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


def orphan_boards(win):
    """[(key, task count)]: Tasks boards whose workspace is gone (closed for good, or the server restarted)."""
    live = {ws_key(ws) for ws in (win.tree or {}).get("workspaces", [])}
    return kanban.orphans(win.state["workspaces"], live)


def recover_board(win, key):
    """Add a copy of an orphan board's tasks to the active workspace's board; the orphan board itself stays."""
    ws = win.active_ws()
    source = win.state["workspaces"].get(key)
    if ws is None or not isinstance(source, dict):
        return win.toast("Open the workspace that should receive the tasks first")
    added = kanban.adopt(win.workspace_info(ws_key(ws)), source)
    win.save_state()
    win.tasks_changed()
    win.toast(f"{added} task{'s' if added != 1 else ''} added to “{win.workspace_title(ws)}”")


class OrphanBoardsDialog(Adw.Dialog):
    def __init__(self, win, boards):
        super().__init__(title="Recover Tasks Board", content_width=520, content_height=420)
        listing = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START)
        for key, count in boards:
            row = Adw.ActionRow(title=(win.state["workspaces"][key].get("root") or key), use_markup=False, title_lines=1,
                                subtitle=f"{count} task{'s' if count != 1 else ''} · {key}", subtitle_lines=1)
            button = Gtk.Button(label="Add to This Workspace", valign=Gtk.Align.CENTER)
            button.connect("clicked", lambda _b, key=key: (recover_board(win, key), self.close()))
            row.add_suffix(button)
            listing.append(row)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        body.append(Gtk.Label(label="Tasks of workspaces that no longer exist. Adding copies them to the open workspace; the original board stays.",
                              wrap=True, xalign=0, css_classes=["dim-label"]))
        body.append(listing)
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=body, vexpand=True))
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)


def show_orphan_boards(win):
    boards = orphan_boards(win)
    if not boards:
        return win.toast("No orphan Tasks boards")
    OrphanBoardsDialog(win, boards).present(win)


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
        self.stack.add_named(Adw.StatusPage(icon_name="cmux-utilities-terminal-symbolic", title="Every terminal has a tab"), "empty")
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
        def closed(reply):
            if reply.get("ok"):
                self.drop(row)
                self.win.sweep([terminal["id"]])  # what the server's close left running (a program in its own session)
        self.win.ctl.request("terminal.close", closed, idempotency_key=f"cmux-gtk-close-{terminal['id']}", terminal=terminal["id"])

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
