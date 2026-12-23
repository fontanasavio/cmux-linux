"""Sidebar facts the Mac app gets from its shell integration: working directory, git branch, linked PR and listening ports."""
import json
import os
import re
import shutil
import threading
import time

from gi.repository import Gio, GLib

from .conn import focused_tab, tabs_of

PR_TTL = 120  # seconds between `gh pr view` runs for one repository and branch


def git_info(cwd):
    """(repository root, branch or short commit, on a branch) by reading HEAD directly, so polling never spawns git."""
    path = os.path.abspath(cwd)
    while path:
        dotgit = os.path.join(path, ".git")
        try:
            if os.path.isfile(dotgit):  # worktree or submodule: `gitdir: <path>`
                with open(dotgit, encoding="utf-8") as f:
                    line = f.read().strip()
                gitdir = os.path.normpath(os.path.join(path, line.removeprefix("gitdir:").strip()))
            elif os.path.isdir(dotgit):
                gitdir = dotgit
            else:
                parent = os.path.dirname(path)
                path = None if parent == path else parent
                continue
            with open(os.path.join(gitdir, "HEAD"), encoding="utf-8") as f:
                head = f.read().strip()
        except OSError:
            return None
        if head.startswith("ref: refs/heads/"):
            return path, head.removeprefix("ref: refs/heads/"), True
        return path, head[:7], False
    return None


def parse_listeners(stdout):
    """{pid: {port}} from `ss -ltnp` (users:(("x",pid=1,…))) or `netstat -ltnp` (1/x) output."""
    out = {}
    for line in stdout.splitlines():
        cols = line.split()
        port = next((c.rsplit(":", 1)[1] for c in cols[3:5] if ":" in c and c.rsplit(":", 1)[1].isdigit()), None)
        if port is None:
            continue
        for pid in re.findall(r"pid=(\d+)", line) or re.findall(r"\s(\d+)/", line):
            out.setdefault(int(pid), set()).add(int(port))
    return out


def process_children():
    kids = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as f:
                    ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            kids.setdefault(ppid, []).append(int(name))
    return kids


def descendants(roots, kids):
    seen, todo = set(), list(roots)
    while todo:
        pid = todo.pop()
        if pid not in seen:
            seen.add(pid)
            todo.extend(kids.get(pid, ()))
    return seen


class Metadata:
    def __init__(self, win):
        self.win = win
        self.cwd, self.pid, self.ports, self.prs, self.pr_checked = {}, {}, {}, {}, {}
        self.tick = 0
        GLib.timeout_add_seconds(3, self.poll)

    def poll(self):
        ctl = self.win.ctl
        if self.win.closed:
            return GLib.SOURCE_REMOVE
        if ctl and not ctl.closed and self.win.tree:
            for ws in self.win.tree["workspaces"]:
                for _pane, tab in tabs_of(ws):
                    if tab["kind"] == "pty" and not tab.get("dead"):
                        surface = tab["surface"]
                        ctl.call("process-info", lambda m, s=surface: self.on_info(s, m), surface=surface)
            if self.tick % 2 == 0 and self.win.settings["sidebar_ports"]:
                ctl.call("machine-listening-tcp", self.on_listeners)
        self.tick += 1
        return GLib.SOURCE_CONTINUE

    def on_info(self, surface, msg):
        data = msg.get("data") or {}
        cwd = data.get("foreground_cwd") or data.get("cwd")
        if msg.get("ok"):
            self.win.note_root(surface, data.get("cwd") or cwd)  # the spawn directory, before any foreground program's
        if msg.get("ok") and (self.cwd.get(surface), self.pid.get(surface)) != (cwd, data.get("pid")):
            self.cwd[surface], self.pid[surface] = cwd, data.get("pid")
            self.win.queue_sidebar()

    def on_listeners(self, msg):
        if not msg.get("ok") or self.win.tree is None:
            return
        roots = {ws["id"]: [self.pid[t["surface"]] for _p, t in tabs_of(ws) if self.pid.get(t["surface"])]
                 for ws in self.win.tree["workspaces"]}
        # Reading every /proc/*/stat takes long enough to drop a frame, so it happens off the UI thread.
        threading.Thread(target=self.scan_ports, args=(parse_listeners(msg["data"].get("stdout", "")), roots), daemon=True).start()

    def scan_ports(self, listeners, roots):
        kids = process_children()
        ports = {ws: sorted({p for pid in descendants(pids, kids) for p in listeners.get(pid, ())}) for ws, pids in roots.items()}
        GLib.idle_add(self.on_ports, ports)

    def on_ports(self, ports):
        if not self.win.closed and ports != self.ports:
            self.ports = ports
            self.win.queue_sidebar()
        return GLib.SOURCE_REMOVE

    def fetch_pr(self, root, branch):
        if branch.startswith("-"):  # read from .git/HEAD, so it must never turn into a gh option
            return
        key = (root, branch)
        if time.monotonic() - self.pr_checked.get(key, -PR_TTL) < PR_TTL:
            return
        self.pr_checked[key] = time.monotonic()
        gh = shutil.which("gh")
        if gh is None:
            return
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE)
        launcher.set_cwd(root)
        try:
            proc = launcher.spawnv([gh, "pr", "view", "--json", "number,state,url,title,isDraft", "--", branch])
        except GLib.Error:
            return
        proc.communicate_utf8_async(None, None, lambda p, r: self.on_pr(key, p, r))

    def on_pr(self, key, proc, result):
        try:
            _ok, out, _err = proc.communicate_utf8_finish(result)
            pr = json.loads(out) if proc.get_exit_status() == 0 else None
        except (GLib.Error, ValueError):
            pr = None
        if self.prs.get(key) != pr:
            self.prs[key] = pr
            self.win.queue_sidebar()

    def summary(self, ws):
        """(cwd, branch, pr, ports) for a workspace card; the directory follows its focused terminal, as on the Mac."""
        tab = focused_tab(ws)
        cwd = (tab and self.cwd.get(tab["surface"])) or next((self.cwd[t["surface"]] for _p, t in tabs_of(ws) if t["surface"] in self.cwd), None)
        git = cwd and git_info(cwd)
        pr = None
        if git and git[2] and self.win.settings["sidebar_pr"]:  # a detached HEAD has no pull request to look up
            self.fetch_pr(git[0], git[1])
            pr = self.prs.get((git[0], git[1]))
        return cwd, git and git[1], pr, self.ports.get(ws["id"], [])
