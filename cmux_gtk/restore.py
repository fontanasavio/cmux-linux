"""Session restore, as on the Mac (SessionPersistence): every few seconds each workspace's split layout, tabs, working
directories, tab names, browser URLs and recent terminal text are saved. The server keeps its workspace registry across
a reboot but not the terminals, so when a new server boot hands back a workspace with no screens, it is rebuilt from
that snapshot with fresh shells, and each shell first prints its saved text. Workspaces emptied on purpose stay empty:
only a different server boot `generation` restores."""
import os
import re
import shlex
import time

from gi.repository import GLib

from .conn import main_screen, ws_key

AUTOSAVE_SECONDS = 8  # the Mac's SessionPersistencePolicy.autosaveInterval
MAX_LINES = 4000  # maxScrollbackLinesPerTerminal
MAX_CHARS = 400_000  # maxScrollbackCharactersPerTerminal
PRUNE_AFTER = 300  # an unreferenced text file may still be waiting for a restored shell to print it


def scrollback_dir(session):
    return os.path.join(GLib.get_user_state_dir(), "cmux-gtk", "scrollback", re.sub(r"[^\w.-]", "_", session))


def pane_order(node):
    if node["type"] == "split":
        return pane_order(node["a"]) + pane_order(node["b"])
    return list(node["panes"]) if node["type"] == "stack" else [node["pane"]]


def declarative(node, cwd_of):
    """The server's canonical split tree as an `apply-layout` input, each leaf starting in its first tab's directory."""
    if node["type"] == "split":
        return {"type": "split", "dir": node["dir"], "ratio": node["ratio"],
                "a": declarative(node["a"], cwd_of), "b": declarative(node["b"], cwd_of)}
    if node["type"] == "stack":  # shortcut: stacked panes start in the daemon's directory; per-member cwd needs a server field
        return {"type": "stack", "panes": list(node["panes"]), "expanded": node["expanded"]}
    cwd = cwd_of.get(node["pane"])
    return {"type": "leaf", **({"cwd": cwd} if cwd else {})}


def state(win):
    snap = win.state.get("snapshot")
    if not isinstance(snap, dict) or not isinstance(snap.get("workspaces"), dict):
        snap = win.state["snapshot"] = {"generation": None, "workspaces": {}}
    return snap


def check(win):
    """On the first tree of a connection: rebuild the empty workspaces of a new server boot, then start saving."""
    snap, generation = state(win), win.tree.get("generation")
    if snap["generation"] and generation and generation != snap["generation"]:
        for ws in win.tree["workspaces"]:
            entry = snap["workspaces"].get(ws_key(ws))
            if not ws["screens"] and isinstance(entry, dict):
                rebuild(win, ws, entry)
    win.restore_checked = True
    if generation != snap["generation"]:
        snap["generation"] = generation
        win.save_state()


def rebuild(win, ws, entry):
    ctl, panes = win.ctl, entry.get("panes") or []
    bootstrap = win.state["workspaces"].get(ws_key(ws), {}).get("bootstrap")

    def fill(surface, spec):
        if spec.get("name"):
            ctl.call("rename-surface", surface=surface, name=spec["name"])
        path = spec.get("scrollback")
        # A leading space keeps the line out of shell history; the clear removes its echo before the text prints.
        replay = path and os.path.isfile(path) and (
            f" printf '\\033[3J\\033[H\\033[2J'; cat -- {shlex.quote(path)}; rm -f -- {shlex.quote(path)}")
        for line in filter(None, [replay, bootstrap]):  # before an ssh bootstrap, while the file is still local
            ctl.call("send", surface=surface, text=line + "\r")

    def laid_out(msg):
        if not msg.get("ok"):
            return win.toast(msg.get("error") or "Could not restore the workspace")
        created = msg["data"]["panes"]
        if len(created) != len(panes):  # never put a tab in the wrong pane
            return win.toast("Restore: the server built a different layout")
        for leaf, saved in zip(created, panes, strict=True):
            pane, starter, tabs = leaf["pane"], leaf["surface"], saved["tabs"]
            for position, spec in enumerate(tabs):
                if spec["kind"] == "browser":
                    ctl.call("new-browser-tab", url=spec.get("url") or "about:blank", pane=pane)
                elif position == 0:
                    fill(starter, spec)
                else:
                    ctl.call("new-tab", lambda r, spec=spec: r.get("ok") and fill(r["data"]["surface"], spec),
                             pane=pane, **({"cwd": spec["cwd"]} if spec.get("cwd") else {}))
            if tabs[0]["kind"] == "browser":  # the leaf started with a terminal; the browser replaces it
                win.close_surface(starter, remember=False)
            ctl.call("select-tab", pane=pane, index=min(max(int(saved.get("active") or 0), 0), len(tabs) - 1))
        index = entry.get("active_pane") or 0
        if 0 <= index < len(created):
            ctl.call("focus-pane", pane=created[index]["pane"])

    if panes and all(p.get("tabs") for p in panes) and isinstance(entry.get("layout"), dict):
        ctl.call("apply-layout", laid_out, workspace=ws["id"], layout=entry["layout"])


def autosave(win):
    if win.closed:
        return GLib.SOURCE_REMOVE
    if win.connected() and win.tree is not None and win.restore_checked:
        win.ctl.request("terminal.list", lambda reply: capture(win, reply))
    return GLib.SOURCE_CONTINUE


def capture(win, reply):
    if not reply.get("ok") or win.tree is None or win.closed:
        return
    terms = {t["id"]: t for t in reply.get("result") or [] if isinstance(t, dict) and "id" in t}
    folder, entries, keep = scrollback_dir(win.session), {}, set()
    for ws in win.tree["workspaces"]:
        screen = main_screen(ws)
        if screen is None:
            continue
        by_id, order = {p["id"]: p for p in screen["panes"]}, pane_order(screen["layout"])
        saved = []
        for pane_id in order:
            pane, tabs = by_id.get(pane_id) or {}, []
            for tab in pane.get("tabs", []):
                if tab["kind"] == "browser":
                    url = win.state["browser_urls"].get(tab.get("tab_resource_id")) or tab.get("url")
                    tabs.append({"kind": "browser", "name": tab.get("name"), "url": url or "about:blank"})
                    continue
                tid = tab.get("terminal_resource_id")
                term = terms.get(tid) or {}
                spec = {"kind": "terminal", "name": tab.get("name"), "cwd": win.meta.cwd.get(tab["surface"]) or term.get("cwd")}
                if tid and term.get("running"):
                    spec["scrollback"] = os.path.join(folder, re.sub(r"[^\w.-]", "_", tid) + ".txt")
                    keep.add(spec["scrollback"])
                    read_text(win, tid, term.get("stream_revision"), spec["scrollback"])
                tabs.append(spec)
            saved.append({"tabs": tabs, "active": pane.get("active_tab", 0)})
        if not saved or not all(s["tabs"] for s in saved):
            continue
        first_cwd = {pid: s["tabs"][0].get("cwd") for pid, s in zip(order, saved) if s["tabs"][0]["kind"] == "terminal"}
        entries[ws_key(ws)] = {"layout": declarative(screen["layout"], first_cwd), "panes": saved,
                               "active_pane": order.index(screen["active_pane"]) if screen.get("active_pane") in order else 0}
    snap = state(win)
    if entries != snap["workspaces"]:
        snap["workspaces"] = entries
        win.save_state()
    prune(folder, keep)


def read_text(win, terminal, revision, path):
    """Re-read a terminal's last lines only when its output changed since the last save."""
    if revision is not None and win.captured.get(terminal) == revision and os.path.isfile(path):
        return

    def done(reply):
        text = ((reply.get("result") or {}).get("text") or "").rstrip() if reply.get("ok") else ""
        if not text:
            return
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:  # terminal text is private
            f.write(text[-MAX_CHARS:] + "\n")
        os.replace(tmp, path)
        win.captured[terminal] = revision

    win.ctl.request("terminal.screen.read", done, terminal=terminal, lines=MAX_LINES, unwrap=True)


def prune(folder, keep):
    try:
        names = os.listdir(folder)
    except OSError:
        return
    now = time.time()
    for name in names:
        path = os.path.join(folder, name)
        try:
            if path not in keep and now - os.path.getmtime(path) > PRUNE_AFTER:
                os.remove(path)
        except OSError:
            pass
