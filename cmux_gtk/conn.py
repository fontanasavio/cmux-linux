"""Protocol v12 plumbing (https://github.com/manaflow-ai/cmux/blob/main/cmux-tui/docs/protocol.md): socket lookup, tree helpers, one JSON-lines connection."""
import json
import os
import socket
import sys
import traceback
from types import SimpleNamespace

from gi.repository import Gio, GLib

PROTOCOL = 12


def socket_path(session):
    # Same lookup as cmux-tui-core server::default_socket_path_in_runtime_dir: a path that does not fit
    # sockaddr_un (108 bytes with the NUL) moves to /tmp.
    # shortcut: the server's further sha256-named fallback for very long session names is not mirrored; pass --socket then.
    base = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
    path = os.path.join(base, f"cmux-tui-{os.getuid()}", f"{session}.sock")
    if len(os.fsencode(path)) >= 108:
        path = os.path.join("/tmp", f"cmux-tui-{os.getuid()}", f"{session}.sock")
    return path


def check_socket(path):
    """Refuse a socket another user could have planted, as in the predictable /tmp fallback directory."""
    sock, parent = os.lstat(path), os.lstat(os.path.dirname(path))
    if sock.st_uid != os.getuid() or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise PermissionError(f"{path} is not owned by this user")


def reachable(path):
    """True when a server answers on `path`; a socket file left by a dead server is not enough."""
    try:
        check_socket(path)
        with socket.socket(socket.AF_UNIX) as probe:
            probe.connect(path)
        return True
    except OSError:
        return False


def ws_key(workspace):
    """The durable workspace key; `key` is optional in the protocol, so fall back to the id."""
    return workspace.get("key") or f"id-{workspace['id']}"


# A connection that could not be opened: calls are dropped, like on a closed Conn.
DEAD = SimpleNamespace(closed=True, call=lambda *_a, **_k: None, close=lambda: None)


def active(items):
    return next((i for i in items if i.get("active")), items[0] if items else None)


DOCK = "cmux-dock"  # name of the screen that holds a workspace's Dock


def main_screen(workspace):
    """The screen the main area shows: the active one unless that is the Dock."""
    return active([s for s in workspace["screens"] if s.get("name") != DOCK])


def dock_screen(workspace):
    return next((s for s in workspace["screens"] if s.get("name") == DOCK), None)


def tabs_of(workspace):
    """(pane, tab) for every tab in every screen of a workspace."""
    return [(p, t) for s in workspace["screens"] for p in s["panes"] for t in p.get("tabs", [])]


def surfaces_of(workspace):
    return [t["surface"] for _p, t in tabs_of(workspace)]


def current_tab(pane):
    tabs = pane and not pane.get("dead") and pane.get("tabs")
    return tabs[min(pane["active_tab"], len(tabs) - 1)] if tabs else None


def focused_tab(workspace):
    screen = main_screen(workspace)
    if screen is None:
        return None
    return current_tab(next((p for p in screen["panes"] if p["id"] == screen["active_pane"]), None))


def unread(tab):
    return bool((tab.get("notification") or {}).get("unread"))


class Conn:
    """One JSON-lines connection: responses go to per-request callbacks, event lines to on_event."""

    def __init__(self, path, on_event, on_close, on_error=None):
        check_socket(path)
        self.sock = Gio.SocketClient.new().connect(Gio.UnixSocketAddress.new(path), None)
        self.out = self.sock.get_output_stream()
        self.inp = Gio.DataInputStream.new(self.sock.get_input_stream())
        self.next_id, self.pending, self.closed = 1, {}, False
        self.on_event, self.on_close, self.on_error = on_event, on_close, on_error
        self.inp.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_line)

    def call(self, cmd, callback=None, **params):
        rid = self.next_id
        self._send(rid, {"id": rid, "cmd": cmd, **params}, callback, cmd)

    def request(self, operation, callback=None, idempotency_key=None, **params):
        """A resource API (cmux.protocol/2) request on this socket, for what protocol v12 lacks, such as terminal.close.
        Mutations require an idempotency key; a retry with the same key replays instead of acting twice."""
        rid = f"r{self.next_id}"
        message = {"protocol": "cmux.protocol/2", "type": "request", "id": rid, "operation": operation,
                   "params": {"machine": "current", "session": "current", **params}}
        if idempotency_key:
            message["idempotency_key"] = idempotency_key
        self._send(rid, message, callback, operation)

    def _send(self, rid, message, callback, name):
        if self.closed:
            return
        self.next_id += 1
        self.pending[rid] = callback or self._report
        try:
            # shortcut: blocking write on the UI thread; fine on a local socket, switch to write_all_async if the server can stall.
            self.out.write_all((json.dumps(message) + "\n").encode(), None)
        except GLib.Error as e:
            print(f"cmux: {name}: {e.message}", file=sys.stderr)
            self.close()

    def _report(self, msg):
        if not msg.get("ok"):
            error = msg.get("error")
            error = (error.get("message") or error.get("code")) if isinstance(error, dict) else error  # v2 errors are objects
            print(f"cmux: {error}", file=sys.stderr)
            if self.on_error:
                self.on_error(str(error or "request failed"))

    def _on_line(self, inp, res):
        try:
            line, _ = inp.read_line_finish_utf8(res)
            msg = json.loads(line) if line is not None else None
        except (GLib.Error, ValueError) as e:
            if not self.closed:
                print(f"cmux: connection error: {e}", file=sys.stderr)
            msg = None
        if msg is None:
            return self.close()
        try:
            if "event" in msg:
                self.on_event(msg)
            else:
                self.pending.pop(msg.get("id"), self._report)(msg)
        except Exception:  # a failing handler must not stop the read loop and freeze the window
            traceback.print_exc()
        if not self.closed:
            self.inp.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_line)

    def close(self):
        if not self.closed:
            self.closed = True
            self.sock.close(None)
            self.on_close()
