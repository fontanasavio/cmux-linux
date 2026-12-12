"""Processes that belong to a cmux terminal.

The server closes a terminal by signalling its process groups, which a program that started its own session
(a daemon, an MCP server that outlived its agent) survives. The server puts CMUX_TUI_TERMINAL_ID in every shell's
environment and children inherit it, so what a terminal left behind is found by that id and ended here."""
import os
import select
import signal
import time

KEY = b"CMUX_TUI_TERMINAL_ID="


def owner(pid):
    """The terminal id in `pid`'s environment, or None (also when it is not ours to read or already gone)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            for item in f.read().split(b"\0"):
                if item.startswith(KEY):
                    return item[len(KEY):].decode("utf-8", "replace")
    except OSError:
        pass
    return None


def parent(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def protected():
    """This app and every process above it: a window started from a cmux terminal carries that terminal's id."""
    pids, pid = set(), os.getpid()
    while pid > 1 and pid not in pids:
        pids.add(pid)
        pid = parent(pid)
    return pids


def is_server(pid):
    """Ending the cmux-tui server would end every terminal of the session, whoever started it."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = f.read().split(b"\0")
    except OSError:
        return False
    return any(a.endswith(b"cmux-tui") for a in argv[:2]) and (b"server" in argv or b"__terminal-host" in argv)


def memory_kb(pid):
    try:
        with open(f"/proc/{pid}/smaps_rollup") as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def name(pid):
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return "?"


def listing(ids=None, skip=()):
    """{pid: (terminal id, command, kB)} of every process that belongs to a terminal; only those of `ids` when given."""
    wanted = None if ids is None else set(ids)
    skip = set(skip) | protected()
    found = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) in skip:
            continue
        pid = int(entry)
        tid = owner(pid)
        if tid and (wanted is None or tid in wanted) and not is_server(pid):
            found[pid] = (tid, name(pid), memory_kb(pid))
    return found


def stray(live_ids):
    """Processes whose terminal is not in `live_ids` any more: nothing shows them and nothing will end them."""
    live = set(live_ids)
    return {pid: v for pid, v in listing().items() if v[0] not in live}


def summary(found):
    """(process count, megabytes) of a listing."""
    return len(found), round(sum(v[2] for v in found.values()) / 1024)


def _signal(pid, tid, sig):
    """Sends `sig` through a pidfd opened before the owner is checked again, so a recycled pid is never hit.
    Returns the pidfd, or None when the process is gone or no longer belongs to the terminal."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return None
    if owner(pid) != tid:
        os.close(fd)
        return None
    try:
        signal.pidfd_send_signal(fd, sig)
    except OSError:
        os.close(fd)
        return None
    return fd


def _wait(fds, timeout):
    """Waits until every pidfd is readable (its process exited) or `timeout` passes; returns those still running."""
    end, pending = time.monotonic() + timeout, dict(fds)
    while pending and (left := end - time.monotonic()) > 0:
        ready, _w, _x = select.select(list(pending.values()), [], [], left)
        pending = {p: fd for p, fd in pending.items() if fd not in ready}
    return pending


def end(found, grace=3.0):
    """Ends the processes of a listing: SIGTERM, then SIGKILL for what is left after `grace` seconds. Blocks, so call it
    from a thread. Returns the pids that survived."""
    fds = {pid: fd for pid, (tid, _n, _k) in found.items() if (fd := _signal(pid, tid, signal.SIGTERM)) is not None}
    left = _wait(fds, grace)
    killed = {pid: fd for pid, fd in ((p, _signal(p, found[p][0], signal.SIGKILL)) for p in left) if fd is not None}
    survivors = _wait(killed, 2.0)
    for fd in list(fds.values()) + list(killed.values()):
        try:
            os.close(fd)
        except OSError:
            pass
    return sorted(set(survivors) | {pid for pid in left if pid not in killed and os.path.exists(f"/proc/{pid}")})
