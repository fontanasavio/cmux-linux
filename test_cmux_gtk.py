"""End-to-end check of the frontend's protocol path against a real cmux-tui server.

Run: CMUX_TUI_BIN=../../target/debug/cmux-tui python3 -m unittest test_cmux_gtk
"""
import glob
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime

from gi.repository import GLib

import cmux_gtk

EXE = os.environ.get("CMUX_TUI_BIN") or shutil.which("cmux-tui")


@unittest.skipUnless(EXE, "set CMUX_TUI_BIN to a built cmux-tui")
class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.runtime = tempfile.mkdtemp(prefix="cmux-gtk-")
        # Socket, session registry and agent shims all stay in the temp dir, never in the user's home.
        self.env = {**os.environ, "XDG_RUNTIME_DIR": self.runtime,
                    "XDG_STATE_HOME": os.path.join(self.runtime, "state"),
                    "XDG_DATA_HOME": os.path.join(self.runtime, "data")}
        self.session = f"gtk-test-{os.getpid()}"
        self.server = subprocess.Popen([EXE, "server", "start", "--session", self.session], env=self.env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.old_runtime = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.runtime  # socket_path() must find the same place
        self.path = cmux_gtk.socket_path(self.session)
        self.loop = GLib.MainLoop()

    def tearDown(self):
        self.close_terminals()  # `server stop` keeps terminal hosts running for a later owner; end them for good
        subprocess.run([EXE, "server", "stop", "--session", self.session], env=self.env, capture_output=True, timeout=10)
        try:
            self.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.server.kill()
        shutil.rmtree(self.runtime, ignore_errors=True)
        if self.old_runtime is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self.old_runtime

    def close_terminals(self):
        import json
        import socket
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(self.path)
                stream = sock.makefile("rw")

                def send(message):
                    stream.write(json.dumps(message) + "\n")
                    stream.flush()
                    while "event" in (reply := json.loads(stream.readline())):
                        pass
                    return reply
                tree = send({"id": 1, "cmd": "list-workspaces"})["data"]
                for ws in tree["workspaces"]:
                    for tab in cmux_gtk.conn.tabs_of(ws):
                        if tab[1].get("terminal_resource_id"):
                            send({"protocol": "cmux.protocol/2", "type": "request", "id": "c", "operation": "terminal.close",
                                  "idempotency_key": f"test-close-{tab[1]['terminal_resource_id']}",
                                  "params": {"machine": "current", "session": "current", "terminal": tab[1]["terminal_resource_id"]}})
        except (OSError, ValueError, KeyError):
            pass

    def run_until(self, done, seconds=15):
        timer = GLib.timeout_add_seconds(seconds, self.loop.quit)
        poll = GLib.timeout_add(50, lambda: (self.loop.quit() if done() else None) or True)
        self.loop.run()
        GLib.source_remove(timer)
        GLib.source_remove(poll)
        return done()

    def kill_session(self):
        """A reboot: the server and every terminal host and shell of this test session die at once."""
        import signal
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/environ", "rb") as f:
                    mine = f"XDG_RUNTIME_DIR={self.runtime}".encode() in f.read().split(b"\0")
                if mine and int(pid) != os.getpid():
                    os.kill(int(pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        self.server.wait(timeout=5)
        self.server.stderr.close()

    def test_reboot_restores_layout_tabs_and_text(self):
        """After a reboot the server kept the workspace but not its terminals; the Mac rebuilds them from its snapshot."""
        from types import SimpleNamespace

        from cmux_gtk import restore
        self.assertTrue(self.run_until(lambda: os.path.exists(self.path), 5), "server socket never appeared")
        replies = {}

        def call(ctl, cmd, **params):
            key = object()
            (ctl.request if "." in cmd else ctl.call)(cmd, lambda m: replies.__setitem__(key, m), **params)
            self.run_until(lambda: key in replies)
            return replies.pop(key)

        ctl = cmux_gtk.Conn(self.path, lambda ev: None, lambda: None)
        ws = call(ctl, "create-workspace", name="proj")["data"]
        layout = {"type": "split", "dir": "right", "ratio": 0.3, "a": {"type": "leaf", "cwd": "/tmp"}, "b": {"type": "leaf"}}
        (a, b) = call(ctl, "apply-layout", workspace=ws["workspace"], layout=layout)["data"]["panes"]
        logs = call(ctl, "new-tab", pane=b["pane"], cwd="/")["data"]["surface"]
        call(ctl, "rename-surface", surface=logs, name="logs")
        call(ctl, "send", surface=a["surface"], text="echo restore-$((6*7))\r")
        self.assertTrue(self.run_until(lambda: "restore-42" in call(ctl, "read-screen", surface=a["surface"])["data"]["text"]))

        folder = os.path.join(self.runtime, "scrollback")
        saved = lambda: [n for n in os.listdir(folder) if n.endswith(".txt")] if os.path.isdir(folder) else []
        win = SimpleNamespace(ctl=ctl, session=self.session, closed=False, connected=lambda: True, restore_checked=False,
                              captured={}, meta=SimpleNamespace(cwd={}), state={"workspaces": {}, "browser_urls": {}},
                              save_state=lambda: None, toast=self.fail, close_surface=None)
        with unittest.mock.patch.object(restore, "scrollback_dir", lambda _s: folder):
            win.tree = call(ctl, "list-workspaces")["data"]
            restore.check(win)  # the first boot it sees is only remembered
            restore.autosave(win)
            self.assertTrue(self.run_until(lambda: len(saved()) == 3 and ws["key"] in win.state["snapshot"]["workspaces"]))

            ctl.close()
            self.kill_session()
            self.server = subprocess.Popen([EXE, "server", "start", "--session", self.session], env=self.env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self.assertTrue(self.run_until(lambda: cmux_gtk.conn.reachable(self.path), 10), "server did not come back")
            win.ctl = ctl = cmux_gtk.Conn(self.path, lambda ev: None, lambda: None)
            win.tree, win.restore_checked = call(ctl, "list-workspaces")["data"], False
            self.assertEqual(win.tree["workspaces"][0]["screens"], [])  # what the person saw: the workspace, no terminals
            restore.check(win)

            def rebuilt():
                screens = call(ctl, "list-workspaces")["data"]["workspaces"][0]["screens"]
                panes = screens[0]["panes"] if screens else []
                return len(panes) == 2 and [len(p["tabs"]) for p in panes] == [1, 2] and panes
            self.assertTrue(self.run_until(rebuilt), call(ctl, "list-workspaces")["data"])
            left, right = rebuilt()
            self.assertEqual(right["tabs"][1].get("name"), "logs")
            text = lambda: call(ctl, "read-screen", surface=left["tabs"][0]["surface"])["data"]["text"]
            self.assertTrue(self.run_until(lambda: "restore-42" in text()), text())
            self.assertNotIn("printf", text())  # the replay command's echo is cleared
            self.assertTrue(self.run_until(lambda: not saved()), saved())  # each shell removes the file it printed
            restore.check(win)  # the same boot again rebuilds nothing
            self.assertEqual(len(call(ctl, "list-workspaces")["data"]["workspaces"][0]["screens"]), 1)
        ctl.close()

    def test_attach_send_and_read_output(self):
        self.assertTrue(self.run_until(lambda: os.path.exists(self.path), 5), "server socket never appeared")
        seen = {"identify": None, "output": b""}

        def on_attach_event(ev):
            if ev["event"] in ("vt-state", "output"):
                seen["output"] += base64.b64decode(ev["data"])

        ctl = cmux_gtk.Conn(self.path, lambda ev: None, lambda: None)

        def on_tree(msg):
            self.assertTrue(msg["ok"], msg)
            ws = cmux_gtk.active(msg["data"]["workspaces"])
            if ws is None:  # empty session: make one, then look again
                return ctl.call("new-workspace", lambda m: ctl.call("list-workspaces", on_tree))
            surface = cmux_gtk.surfaces_of(ws)[0]
            attach = cmux_gtk.Conn(self.path, on_attach_event, lambda: None)
            attach.call("attach-surface", lambda m: ctl.call("send", surface=surface, text="echo cmux-gtk-$((6*7))\r"),
                        surface=surface)

        def on_identify(msg):
            seen["identify"] = msg
            ctl.call("list-workspaces", on_tree)

        ctl.call("identify", on_identify)
        self.run_until(lambda: b"cmux-gtk-42" in seen["output"])
        self.assertEqual(seen["identify"]["data"]["protocol"], cmux_gtk.PROTOCOL)
        self.assertIn(b"cmux-gtk-42", seen["output"], seen["output"][-500:])


class HelperTest(unittest.TestCase):
    """The frontend's own logic, without a server or a window."""

    def test_terminal_query_replies_are_not_sent_twice(self):
        from types import SimpleNamespace

        from cmux_gtk.terminal import Term
        sent = []
        fake = SimpleNamespace(user_input=False, surface=4, conn=SimpleNamespace(call=lambda cmd, **p: sent.append(p["text"])))
        Term.on_commit(fake, None, "\x1b[3;1R", 0)  # VTE answering a cursor-position query on its own
        Term.on_commit(fake, None, "é", 0)  # an input-method commit outside a key event still goes through
        # A middle-click or Shift+Insert paste commits after the event: its bracketed-paste markers must still reach the program
        Term.on_commit(fake, None, "\x1b[200~", 0)
        Term.on_commit(fake, None, "\x1b[201~", 0)
        fake.user_input = True
        Term.on_commit(fake, None, "\x1b[A", 0)  # the Up key
        self.assertEqual(sent, ["é", "\x1b[200~", "\x1b[201~", "\x1b[A"])

    def test_replay_lands_on_the_server_grid(self):
        """A new tab's replay reached a VTE not yet on screen (80x24): its 38 line feeds scrolled 14 lines into history
        and the prompt showed mid-pane once the widget grew to 39 rows."""
        import time

        from gi.repository import Vte

        from cmux_gtk.terminal import Term
        vte = Vte.Terminal()
        Term.replay(vte, 105, 39, base64.b64encode(b"\r\n" * 38 + b"\x1b[1;1H$ ").decode())
        deadline = time.monotonic() + 2
        while vte.get_cursor_position()[0] != 2 and time.monotonic() < deadline:  # VTE parses fed bytes on the main loop
            GLib.MainContext.default().iteration(False)
        self.assertEqual((vte.get_column_count(), vte.get_row_count()), (105, 39))
        self.assertEqual(vte.get_cursor_position(), (2, 0))

    def test_listening_ports_from_ss_and_netstat(self):
        from cmux_gtk.metadata import parse_listeners
        out = parse_listeners('LISTEN 0 512 127.0.0.1:3000 0.0.0.0:* users:(("node",pid=41,fd=22),("node",pid=42,fd=22))\n'
                              'LISTEN 0 4096 [::]:5173 [::]:* users:(("vite",pid=43,fd=3))\n'
                              "tcp 0 0 0.0.0.0:8080 0.0.0.0:* LISTEN 44/python3\n"
                              "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n")
        self.assertEqual(out, {41: {3000}, 42: {3000}, 43: {5173}, 44: {8080}})

    def test_git_branch_from_repo_and_worktree(self):
        from cmux_gtk.metadata import git_info
        root = tempfile.mkdtemp(prefix="cmux-gtk-git-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "repo/.git/worktrees/wt"))
        os.makedirs(os.path.join(root, "repo/src/deep"))
        os.makedirs(os.path.join(root, "wt"))
        with open(os.path.join(root, "repo/.git/HEAD"), "w") as f:
            f.write("ref: refs/heads/issue-5323-sidebar\n")
        with open(os.path.join(root, "repo/.git/worktrees/wt/HEAD"), "w") as f:
            f.write("0123456789abcdef\n")
        with open(os.path.join(root, "wt/.git"), "w") as f:
            f.write("gitdir: ../repo/.git/worktrees/wt\n")
        self.assertEqual(git_info(os.path.join(root, "repo/src/deep")), (os.path.join(root, "repo"), "issue-5323-sidebar", True))
        self.assertEqual(git_info(os.path.join(root, "wt")), (os.path.join(root, "wt"), "0123456", False))  # detached
        self.assertIsNone(git_info(root))

    def test_address_bar_input(self):
        from cmux_gtk.browser import normalize_url
        engine = "https://search.example/?q=%s"
        self.assertEqual(normalize_url("example.com", engine), "https://example.com")
        self.assertEqual(normalize_url("localhost:3000", engine), "http://localhost:3000")
        self.assertEqual(normalize_url("127.0.0.1:8080/x", engine), "http://127.0.0.1:8080/x")
        # LAN machines speak http: an IP address or a dotless name with a port
        self.assertEqual(normalize_url("192.168.1.5:3000", engine), "http://192.168.1.5:3000")
        self.assertEqual(normalize_url("myhost:3000", engine), "http://myhost:3000")
        self.assertEqual(normalize_url("example.com:8080", engine), "https://example.com:8080")
        self.assertEqual(normalize_url("[abc.com", engine), "https://[abc.com")  # an unbalanced bracket must not raise
        self.assertEqual(normalize_url("https://a.b/c", engine), "https://a.b/c")
        self.assertEqual(normalize_url("about:blank", engine), "about:blank")
        self.assertEqual(normalize_url("split panes", engine), "https://search.example/?q=split%20panes")
        self.assertEqual(normalize_url("localhost.evil.com", engine), "https://localhost.evil.com")  # not plain http

    def test_drag_payloads_stay_in_their_session(self):
        from cmux_gtk.panes import parse_payload, payload
        self.assertEqual(parse_payload(payload("tab", "main", 5), "main"), ("tab", 5))
        self.assertEqual(parse_payload(payload("ws", "main-2", 3), "main-2"), ("ws", 3))
        self.assertIsNone(parse_payload(payload("tab", "main-2", 5), "main"))  # another window's surface 5
        self.assertIsNone(parse_payload("tab:x", "main"))  # text dragged in from elsewhere
        self.assertIsNone(parse_payload("hello world", "main"))

    def test_custom_commands_are_validated_and_project_ones_confirm(self):
        import json

        from cmux_gtk.palette import custom_commands
        root = tempfile.mkdtemp(prefix="cmux-gtk-cmds-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "proj/src"))
        with open(os.path.join(root, "proj/cmux.json"), "w") as f:
            json.dump({"commands": [{"name": "Test", "command": "npm test", "confirm": False},
                                    {"name": 123, "command": 1}, "junk", {"name": "No command"}]}, f)
        commands = custom_commands(os.path.join(root, "proj/src"))
        project = [c for c in commands if not c["global"]]
        self.assertEqual([(c["name"], c["command"], c["global"]) for c in project], [("Test", "npm test", False)])
        with open(os.path.join(root, "proj/cmux.json"), "w") as f:
            json.dump({"commands": 5}, f)
        self.assertEqual([c for c in custom_commands(os.path.join(root, "proj")) if not c["global"]], [])

    def test_pins_and_groups_order_the_sidebar(self):
        from cmux_gtk import organize
        ws = [{"id": i, "key": k} for i, k in enumerate("abcdef", start=1)]
        state = {"workspaces": {"e": {"pinned": True}, "b": {"group": "g1"}, "d": {"group": "g1"}, "f": {"group": "gone"}},
                 "groups": {"g1": {"name": "Group 1", "anchor": "d"}}}
        # e is pinned to the top; group g1 (anchor d first, then b) sits where its first member b was; f's group is gone.
        self.assertEqual(organize.desired_order(state, ws), [5, 1, 4, 2, 3, 6])
        self.assertEqual(organize.next_move([1, 2, 3, 4, 5, 6], [5, 1, 4, 2, 3, 6]), (5, 0))
        self.assertIsNone(organize.next_move([5, 1, 4, 2, 3, 6], [5, 1, 4, 2, 3, 6]))
        state["groups"]["g1"]["pinned"] = True
        self.assertEqual(organize.desired_order(state, ws)[:3], [4, 2, 5])  # pinned rows keep their relative order
        # The anchor closes: its next member takes over; an emptied group disappears.
        self.assertTrue(organize.normalize(state, [w for w in ws if w["key"] != "d"]))
        self.assertEqual(state["groups"]["g1"]["anchor"], "b")
        self.assertTrue(organize.normalize(state, [w for w in ws if w["key"] not in "bd"]))
        self.assertEqual(state["groups"], {})

    def test_cmux_json_workspace_layout(self):
        from cmux_gtk import layouts
        definition = {"cwd": "app", "layout": {"direction": "horizontal", "split": 0.7, "children": [
            {"pane": {"surfaces": [{"type": "terminal", "command": "npm run dev", "name": "dev"}, {"type": "browser", "url": "http://localhost:3000"}]}},
            {"direction": "vertical", "children": [{"pane": {"surfaces": [{"type": "terminal", "cwd": "../docs"}]}},
                                                   {"pane": {"surfaces": [{"type": "terminal", "focus": True}]}}]}]}}
        layout, panes, cwd = layouts.plan(definition, "/proj")
        self.assertEqual(cwd, "/proj/app")
        self.assertEqual(layout, {"type": "split", "dir": "right", "ratio": 0.7,
                                  "a": {"type": "leaf", "cwd": "/proj/app"},
                                  "b": {"type": "split", "dir": "down", "ratio": 0.5,
                                        "a": {"type": "leaf", "cwd": "/proj/docs"}, "b": {"type": "leaf", "cwd": "/proj/app"}}})
        self.assertEqual([[s["kind"] for s in pane] for pane in panes], [["terminal", "browser"], ["terminal"], ["terminal"]])
        self.assertTrue(panes[2][0]["focus"])
        for bad in ({"layout": {"direction": "diagonal", "children": [{}, {}]}}, {"layout": {"pane": {"surfaces": []}}},
                    {"layout": {"direction": "vertical", "children": [{"pane": {"surfaces": [{}]}}]}}, "nope"):
            with self.assertRaises(ValueError):
                layouts.plan(bad, "/proj")
        self.assertEqual(layouts.env_line({"API_URL": "http://x y", "bad-name": "1"}), "export API_URL='http://x y'")

    def test_find_in_directory_output(self):
        from cmux_gtk.search import parse_match
        rg = '{"type":"match","data":{"path":{"text":"/r/a.py"},"lines":{"text":"x = 1\\n"},"line_number":3}}'
        self.assertEqual(parse_match(rg, "/r"), ("/r/a.py", 3, "x = 1"))
        self.assertIsNone(parse_match('{"type":"begin","data":{}}', "/r"))
        self.assertEqual(parse_match("src/a.py\x0012\x00def f():", "/r"), ("/r/src/a.py", 12, "def f():"))  # git grep -z
        self.assertEqual(parse_match("/r/b.txt\x007:a:b", "/r"), ("/r/b.txt", 7, "a:b"))  # grep -Z
        self.assertIsNone(parse_match("Binary file x matches", "/r"))

    def test_find_in_directory_finishes_with_matches(self):
        """Search output was read line by line, which cut lines at their NULs and never saw the end of output."""
        import time
        from types import SimpleNamespace

        from cmux_gtk.search import SearchPanel
        for use_git in (False, True):
            root = tempfile.mkdtemp(prefix="cmux-gtk-search-")
            self.addCleanup(shutil.rmtree, root, True)
            os.makedirs(os.path.join(root, "src"))
            with open(os.path.join(root, "src", "a.py"), "w") as f:
                f.write("x = 1\ndef Detach(widget):\n    pass\n")
            if use_git:  # git grep path, with an untracked file
                subprocess.run(["git", "init", "-q", root], check=True)
            panel = SearchPanel(SimpleNamespace(show_search=lambda on: None))
            panel.start(root)
            panel.entry.set_text("detach")
            panel.run()
            deadline = time.monotonic() + 5
            while panel.status.get_label() in ("", "Searching…") and time.monotonic() < deadline:
                GLib.MainContext.default().iteration(False)
            self.assertEqual(panel.status.get_label(), "1 matches", f"git={use_git}")
            self.assertEqual([r.match for r in panel.list if hasattr(r, "match")], [(os.path.join(root, "src", "a.py"), 2)])

    def test_default_terminal_arguments(self):
        from cmux_gtk.app import CliError, parse_args
        args = parse_args(["--working-directory", "/tmp", "--title", "logs", "-e", "tail", "-f", "x.log"])
        self.assertEqual((args.working_directory, args.title, args.command), ("/tmp", "logs", ["tail", "-f", "x.log"]))
        self.assertEqual(parse_args(["--", "htop", "-d", "5"]).command, ["htop", "-d", "5"])
        # a `--` inside the command belongs to the command
        self.assertEqual(parse_args(["-e", "git", "log", "--", "file"]).command, ["git", "log", "--", "file"])
        self.assertEqual(parse_args(["--", "git", "log", "--", "file"]).command, ["git", "log", "--", "file"])
        self.assertEqual(parse_args(["--title", "t", "-e", "npm", "run", "x", "--", "--flag"]).command, ["npm", "run", "x", "--", "--flag"])
        self.assertEqual(parse_args(["--command=top", "-b"]).command, ["top", "-b"])
        for bad in (["--bogus"], ["-e"], ["--session"]):
            with self.assertRaises(CliError):
                parse_args(bad)

    def test_code_blocks_come_from_the_last_answer_of_the_transcript(self):
        from cmux_gtk import codeblocks
        text = "Run:\n\n```bash\nls -la\n```\n\nthen\n\n  ```sql\n  SELECT 1;\n  ```\n"
        self.assertEqual(codeblocks.blocks(text), [("bash", "ls -la"), ("sql", "SELECT 1;")])
        self.assertEqual(codeblocks.blocks("no code here"), [])

    def test_the_copy_list_has_blocks_links_and_inline_commands(self):
        from cmux_gtk import codeblocks
        text = ("Abra http://127.0.0.1:8765: e rode `python3 -m http.server -d /a b/site`.\n\n"
                "```bash\ncurl http://inside-the-block\n```\n(veja [docs](https://example.com/a_b).) `http://127.0.0.1:8765`")
        self.assertEqual(codeblocks.snippets(text), [
            ("bash · 1 line", "curl http://inside-the-block"), ("link", "http://127.0.0.1:8765"),
            ("link", "https://example.com/a_b"), ("inline", "python3 -m http.server -d /a b/site")])
        self.assertEqual(codeblocks.snippets(""), [])

        def line(kind, content, **extra):
            return json.dumps({"type": kind, "message": {"content": content}, **extra})
        path = os.path.join(tempfile.mkdtemp(prefix="cmux-gtk-transcript-"), "s.jsonl")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), ignore_errors=True)
        rows = [line("assistant", [{"type": "text", "text": "old answer"}]),
                line("user", "next question"),
                line("assistant", [{"type": "text", "text": "part one"}, {"type": "tool_use", "name": "Bash"}]),
                line("user", [{"type": "tool_result", "content": "ok"}]),
                line("assistant", [{"type": "text", "text": "side"}], isSidechain=True),
                line("assistant", [{"type": "text", "text": "part two"}]), "not json"]
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(rows) + "\n")
        self.assertEqual(codeblocks.last_answer(path), "part one\n\npart two")
        self.assertEqual(codeblocks.last_answer(path + ".missing"), "")
        # a transcript far bigger than the tail is read from its end, and its first, cut line is dropped
        with unittest.mock.patch.object(codeblocks, "TAIL_BYTES", 400):
            with open(path, "w", encoding="utf-8") as f:
                f.write(line("assistant", [{"type": "text", "text": "x" * 5000}]) + "\n")
                f.write(line("assistant", [{"type": "text", "text": "the end"}]) + "\n")
            self.assertEqual(codeblocks.last_answer(path), "the end")

    def test_the_session_hint_tells_the_agent_about_claims_and_the_log_only_inside_cmux(self):
        from cmux_gtk import agent_hint
        self.assertIsNone(agent_hint.output({}))
        with unittest.mock.patch.object(agent_hint, "recent_log", return_value=""):
            context = agent_hint.output({"CMUX_TUI_SOCKET": "/x"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("tasks claim N", context)
        self.assertIn("cmux-gtk log add", context)
        self.assertNotIn("Last entries", context)
        with unittest.mock.patch.object(agent_hint, "recent_log", return_value="[abc] 21/12/2026 07:39\nwhere we stopped"):
            context = agent_hint.output({"CMUX_TUI_SOCKET": "/x"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("where we stopped", context)

    def test_log_entries_written_by_the_cli_and_the_window_are_merged_not_overwritten(self):
        from cmux_gtk.store import merge_disk
        entry = lambda i: {"id": i, "at": "2026-12-21T07:00:00-03:00", "text": i}  # noqa: E731
        base = {"k": {"log": [entry("a")]}}
        mine = {"k": {"log": [entry("a"), entry("b")]}}  # the window added b
        disk = {"k": {"log": [entry("a"), entry("c")]}}  # `cmux-gtk log add` added c meanwhile
        self.assertTrue(merge_disk(mine, base, disk))
        self.assertEqual(sorted(e["id"] for e in mine["k"]["log"]), ["a", "b", "c"])

    def test_every_cmux_icon_named_in_the_code_ships_with_the_package(self):
        import cmux_gtk
        package = os.path.dirname(cmux_gtk.__file__)
        code = "".join(open(p, encoding="utf-8").read() for p in glob.glob(os.path.join(package, "*.py")))
        named = set(re.findall(r'"(cmux-[a-z-]+-symbolic)"', code))
        shipped = {os.path.basename(p)[:-4] for p in glob.glob(os.path.join(package, "icons", "hicolor", "scalable", "actions", "*.svg"))}
        self.assertEqual(named, shipped)

    def test_plain_click_leaves_one_selected_workspace(self):
        """A clicked card stayed selected after switching: the one-click MULTIPLE ListBox adds rows to the selection."""
        from types import SimpleNamespace

        from gi.repository import Gdk, Gtk

        from cmux_gtk.window import Window
        sidebar, switched = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE), []
        rows = [Gtk.ListBoxRow() for _ in range(2)]
        for ident, row in enumerate(rows):
            row.id = ident
            sidebar.append(row)
        sidebar.select_row(rows[0])
        sidebar.select_row(rows[1])  # what GTK's own click did: the earlier card stays selected
        win = SimpleNamespace(sidebar=sidebar, get_display=Gdk.Display.get_default, select_workspace=switched.append)
        Window.on_workspace_clicked(win, sidebar, rows[1])
        self.assertEqual(sidebar.get_selected_rows(), [rows[1]])
        self.assertEqual(switched, [1])

    def test_closing_a_terminal_tab_ends_its_terminal(self):
        """close-surface alone left every closed tab's shell running unseen on the server."""
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        sent = []
        ctl = SimpleNamespace(call=lambda cmd, cb=None, **p: sent.append((cmd, p)),
                              request=lambda op, cb=None, **p: (sent.append((op, p)), cb({"ok": False})))
        win = SimpleNamespace(ctl=ctl, toast=lambda text: sent.append(("toast", text)))
        term = {"surface": 1, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
        copy = {"surface": 2, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
        web = {"surface": 3, "kind": "browser", "terminal_id": None}
        tree = {"workspaces": [{"screens": [{"panes": [{"tabs": [term, web]}]}]}]}
        Window.close_tab(win, term, tree)  # its only placement: end the terminal; refused here, so fall back
        self.assertEqual(sent, [("terminal.close", {"idempotency_key": "cmux-gtk-close-t1", "terminal": "term_1"}),
                                ("toast", "The tab closed, but its terminal may still be running on the server"),
                                ("close-surface", {"surface": 1})])
        sent.clear()
        Window.close_tab(win, web, tree)
        self.assertEqual(sent, [("close-surface", {"surface": 3})])
        sent.clear()
        shared = {"workspaces": [{"screens": [{"panes": [{"tabs": [term]}, {"tabs": [copy]}]}]}]}
        Window.close_tab(win, term, shared)  # also shown elsewhere: only this placement goes
        self.assertEqual(sent, [("close-surface", {"surface": 1})])

    def test_feed_hook_output_and_install(self):
        import json

        from cmux_gtk import feed
        from cmux_gtk.feed_hook import decision_output
        self.assertEqual(decision_output({"decision": "allow"}),
                         {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}})
        self.assertEqual(decision_output({"decision": "deny"})["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertIsNone(decision_output({"decision": "none"}))  # no answer: Claude asks as usual
        self.assertIsNone(decision_output(None))
        self.assertEqual(feed.describe({"tool_name": "Bash", "tool_input": {"command": "rm -rf\n build"}}), ("Bash", "rm -rf build"))
        home = tempfile.mkdtemp(prefix="cmux-gtk-claude-")
        self.addCleanup(shutil.rmtree, home, True)
        path = os.path.join(home, "settings.json")
        theirs = {"matcher": "*", "hooks": [{"type": "command", "command": "node ~/.claude/hooks/juri.js"}]}
        with open(path, "w") as f:
            json.dump({"model": "x", "hooks": {"PermissionRequest": [theirs], "Stop": [{"hooks": []}]}}, f)
        for name, value in (("CLAUDE_SETTINGS", path), ("CHAINED", os.path.join(home, "chained.json"))):
            self.addCleanup(setattr, feed, name, getattr(feed, name))
            setattr(feed, name, value)
        feed.set_hook(True)
        feed.set_hook(True)  # twice: still one entry
        data = json.load(open(path))
        commands = [h["command"] for e in data["hooks"]["PermissionRequest"] for h in e["hooks"]]
        self.assertEqual(len(commands), 1)  # the reviewer now runs first, inside the Feed hook
        self.assertIn("--first 'node ~/.claude/hooks/juri.js'", commands[0])
        self.assertTrue(feed.hook_installed())
        self.assertEqual(data["model"], "x")
        feed.set_hook(False)  # the reviewer's entry comes back exactly as it was
        self.assertEqual(json.load(open(path))["hooks"]["PermissionRequest"], [theirs])
        self.assertFalse(feed.hook_installed())
        self.assertTrue(os.path.exists(path + ".cmux-gtk.bak"))
        with open(path, "w") as f:
            f.write("{broken")
        with self.assertRaises(ValueError):  # never overwrite a file it cannot read
            feed.set_hook(True)
        # A matcher ("Bash" only) or a non-command hook cannot run inside the Feed's "*" hook: they stay beside it untouched
        bash_only = {"matcher": "Bash", "hooks": [{"type": "command", "command": "a"}]}
        prompt = {"matcher": "*", "hooks": [{"type": "prompt", "prompt": "x"}]}
        with open(path, "w") as f:
            json.dump({"hooks": {"PermissionRequest": [bash_only, theirs, prompt]}}, f)
        feed.set_hook(True)
        entries = json.load(open(path))["hooks"]["PermissionRequest"]
        self.assertIn(bash_only, entries)
        self.assertIn(prompt, entries)
        self.assertIn("--first 'node ~/.claude/hooks/juri.js'", json.dumps(entries))
        self.assertNotIn("--first a", json.dumps(entries))
        feed.set_hook(False)
        self.assertCountEqual(json.load(open(path))["hooks"]["PermissionRequest"], [bash_only, theirs, prompt])

    def test_the_server_starts_without_a_vte_version(self):
        """Its shells must not run VTE's shell integration: with Ghostty's it printed "__ghostty_preexec_hook; }"."""
        from cmux_gtk import app
        launcher = unittest.mock.MagicMock()
        with unittest.mock.patch.object(app, "reachable", return_value=False), \
                unittest.mock.patch.object(app.Gio.SubprocessLauncher, "new", return_value=launcher), \
                unittest.mock.patch.object(app.GLib, "timeout_add"), \
                unittest.mock.patch.dict(os.environ, {"CMUX_TUI_BIN": "/bin/true", "VTE_VERSION": "8400"}):
            app.start_server("s", "/nonexistent.sock", lambda: None)
        launcher.unsetenv.assert_called_once_with("VTE_VERSION")
        self.assertEqual(launcher.spawnv.call_args[0][0][-5:], ["/bin/true", "server", "start", "--session", "s"])

    def test_claude_code_hears_about_the_tasks_board_only_in_a_cmux_terminal(self):
        import json
        import subprocess
        import sys

        from cmux_gtk import agent_hint, feed
        script = os.path.join(os.path.dirname(os.path.abspath(feed.__file__)), "agent_hint.py")
        run = lambda env: subprocess.run([sys.executable, script], input='{"source": "startup"}', capture_output=True,
                                         text=True, env={"PATH": os.environ["PATH"], **env}, timeout=10)
        inside = run({"CMUX_TUI_SOCKET": "/run/x/main.sock"})
        context = json.loads(inside.stdout)["hookSpecificOutput"]
        self.assertEqual((inside.returncode, context["hookEventName"]), (0, "SessionStart"))
        self.assertIn("cmux-gtk tasks", context["additionalContext"])
        outside = run({})
        self.assertEqual((outside.returncode, outside.stdout), (0, ""))  # any other terminal: nothing at all
        self.assertIsNone(agent_hint.output({}))

        home = tempfile.mkdtemp(prefix="cmux-gtk-claude-")
        self.addCleanup(shutil.rmtree, home, True)
        path = os.path.join(home, "settings.json")
        theirs = {"matcher": "*", "hooks": [{"type": "command", "command": "node ecc-session-start.js"}]}
        with open(path, "w") as f:
            json.dump({"model": "x", "hooks": {"SessionStart": [theirs]}}, f)
        self.addCleanup(setattr, feed, "CLAUDE_SETTINGS", feed.CLAUDE_SETTINGS)
        feed.CLAUDE_SETTINGS = path
        feed.set_hint_hook(True)
        feed.set_hint_hook(True)  # twice: still one entry
        entries = json.load(open(path))["hooks"]["SessionStart"]
        self.assertEqual((len(entries), entries[0]), (2, theirs))
        self.assertTrue(feed.hint_hook_installed())
        command = entries[1]["hooks"][0]["command"]
        self.assertIn("|| true", command)  # never a failing hook, even once the app is gone
        self.assertEqual(subprocess.run(command.replace("agent_hint.py", "gone.py"), shell=True).returncode, 0)
        feed.set_hint_hook(False)
        self.assertEqual(json.load(open(path)), {"model": "x", "hooks": {"SessionStart": [theirs]}})
        os.unlink(path)
        feed.set_hint_hook(False)  # no settings file and nothing to remove: none is created
        self.assertFalse(os.path.exists(path))

    def test_a_desktop_notification_answers_a_plan_like_its_card(self):
        from cmux_gtk import feed
        calls = []
        service = feed.FeedService.__new__(feed.FeedService)
        service.requests = {"r": {"request": {"payload": {"tool_name": "ExitPlanMode", "tool_input": {"plan": "p"}}}}}
        service.reply = lambda rid, decision, message=None, **extra: calls.append((decision, message, extra))
        service.answer("r", "allow")
        service.answer("r", "deny")
        self.assertEqual(calls, [("allow", None, {"updatedInput": {"plan": "p"}}),
                                 ("deny", "User rejected the plan via cmux Feed.", {})])

    def test_feed_answers_questions_plans_and_other_agents(self):
        import json

        from cmux_gtk import feed
        from cmux_gtk.feed_hook import decision_output
        question = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "Which DB?", "options": [{"label": "Postgres"}]}]}}
        self.assertEqual([feed.kind_of(p) for p in (question, {"tool_name": "ExitPlanMode"}, {"tool_name": "Bash"},
                                                   {"tool_name": "AskUserQuestion", "tool_input": {}})],
                         ["question", "plan", "permission", "permission"])
        answered = {"decision": "allow", "updatedInput": {**question["tool_input"], "answers": {"Which DB?": "Postgres"}}}
        self.assertEqual(decision_output(answered)["hookSpecificOutput"]["decision"]["updatedInput"]["answers"], {"Which DB?": "Postgres"})
        rules = [{"type": "addRules", "rules": [{"toolName": "Bash"}], "behavior": "allow", "destination": "session"}]
        self.assertEqual(decision_output({"decision": "allow", "updatedPermissions": rules})["hookSpecificOutput"]["decision"],
                         {"behavior": "allow", "updatedPermissions": rules})
        # Other agents get a PreToolUse decision; answers travel as the reason, since they cannot take an updated input.
        self.assertEqual(decision_output({"decision": "allow"}, "gemini"),
                         {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}, "decision": "approve"})
        denied = decision_output({"decision": "deny"}, "qoder")
        self.assertEqual((denied["decision"], denied["hookSpecificOutput"]["permissionDecision"]), ("block", "deny"))
        out = decision_output(answered, "gemini")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("Which DB?: Postgres", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(feed.describe({"toolName": "bash", "toolArgs": '{"command": "ls -la"}'}), ("bash", "ls -la"))
        home = tempfile.mkdtemp(prefix="cmux-gtk-agents-")
        self.addCleanup(shutil.rmtree, home, True)
        os.makedirs(os.path.join(home, ".gemini"))
        with open(os.path.join(home, ".gemini", "settings.json"), "w") as f:
            json.dump({"theme": "x", "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "mine"}]}]}}, f)
        with unittest.mock.patch.dict(os.environ, {"HOME": home}):
            for name in ("gemini", "copilot"):
                feed.set_agent_hook(name, True)
                feed.set_agent_hook(name, True)  # twice: still one entry
                self.assertTrue(feed.agent_hook_installed(name))
            gemini = json.load(open(os.path.join(home, ".gemini", "settings.json")))
            self.assertEqual([h["hooks"][0]["command"].split()[-3:] for h in gemini["hooks"]["PreToolUse"]],
                             [["mine"], ["--source", "gemini", feed.MARKER]])
            self.assertEqual(gemini["hooks"]["PreToolUse"][1]["hooks"][0]["timeout"], 120_000)
            copilot = json.load(open(os.path.join(home, ".copilot", "hooks", "cmux-gtk.json")))
            self.assertEqual((copilot["version"], len(copilot["hooks"]["preToolUse"]), copilot["hooks"]["preToolUse"][0]["timeoutSec"]), (1, 1, 120))
            for name in ("gemini", "copilot"):
                feed.set_agent_hook(name, False)
                self.assertFalse(feed.agent_hook_installed(name))
            self.assertEqual(json.load(open(os.path.join(home, ".gemini", "settings.json")))["hooks"]["PreToolUse"],
                             [{"hooks": [{"type": "command", "command": "mine"}]}])
            self.assertFalse(os.path.exists(os.path.join(home, ".copilot", "hooks", "cmux-gtk.json")))

    def test_feed_hook_asks_only_when_the_first_reviewer_abstains(self):
        import contextlib
        import io
        import json

        from cmux_gtk import feed_hook
        allow = {"systemMessage": "jury: approved", "hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}
        cases = [([f"echo '{json.dumps(allow)}'"], allow),  # the reviewer decided: passed through unchanged
                 (["echo '{\"systemMessage\": \"jury split 2x2\"}'"], {"systemMessage": "jury split 2x2"}),  # no Feed here: Claude asks
                 (["exit 3"], None)]  # a failing reviewer decides nothing
        old_env = {k: os.environ.pop(k, None) for k in ("CMUX_TUI_TERMINAL_ID",)}
        self.addCleanup(lambda: os.environ.update({k: v for k, v in old_env.items() if v}))
        for commands, expected in cases:
            argv = [arg for command in commands for arg in ("--first", command)]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), unittest.mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b'{"tool_name": "Bash"}'))):
                feed_hook.main(argv)
            self.assertEqual(json.loads(out.getvalue()) if out.getvalue().strip() else None, expected)

    def test_dock_config(self):
        import json

        from cmux_gtk import dock
        root = tempfile.mkdtemp(prefix="cmux-gtk-dock-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, ".cmux"))
        os.makedirs(os.path.join(root, "app", "src"))
        with open(os.path.join(root, ".cmux", "dock.json"), "w") as f:
            json.dump({"controls": [{"title": "Tests", "command": "pnpm test", "height": 300},
                                    {"title": "Logs", "command": "tail -f x.log", "cwd": "app"},
                                    {"type": "browser", "url": "http://localhost:3000"},
                                    {"title": "no command"}, "junk"]}, f)
        path, base, project = dock.find_config(os.path.join(root, "app", "src"))
        self.assertEqual((base, project), (root, True))
        controls = dock.read_controls(path, base)
        self.assertEqual([(c["kind"], c["cwd"]) for c in controls], [("terminal", root), ("terminal", os.path.join(root, "app")), ("browser", root)])
        layout = dock.stack_layout(controls)
        self.assertEqual((layout["dir"], layout["ratio"]), ("down", 0.3333))  # 300 of 900: unsized controls take the average
        self.assertEqual(layout["b"]["ratio"], 0.5)
        self.assertEqual(dock.stack_layout(controls[:1]), {"type": "leaf", "cwd": root})

    def test_dock_chromeless_browser_and_firefox_cookies(self):
        import json
        import sqlite3
        import time

        from cmux_gtk import browser, dock
        root = tempfile.mkdtemp(prefix="cmux-gtk-ff-")
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "dock.json"), "w") as f:
            json.dump({"controls": [{"type": "browser", "url": "http://localhost:3000", "chrome": False},
                                    {"type": "browser", "url": "http://localhost:4000"}]}, f)
        self.assertEqual([c["chrome"] for c in dock.read_controls(os.path.join(root, "dock.json"), root)], [False, True])
        profile = os.path.join(root, ".mozilla", "firefox", "abc.default")
        os.makedirs(profile)
        db = sqlite3.connect(os.path.join(profile, "cookies.sqlite"))
        db.execute("CREATE TABLE moz_cookies (host, name, value, path, expiry, isSecure, isHttpOnly, sameSite)")
        now = time.time()
        db.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?,?,?,?,?)", [
            (".example.com", "sid", "s", "/", int(now) + 3600, 1, 1, 1),  # seconds
            ("app.test", "ms", "m", "", int((now + 7200) * 1000), 0, 0, 0),  # milliseconds (newer Firefox)
            (".old.test", "gone", "x", "/", int(now) - 10, 0, 0, 0)])  # expired: left out
        db.commit()
        db.close()
        with unittest.mock.patch.dict(os.environ, {"HOME": root}):
            found, cookies = browser.firefox_cookies()
        self.assertEqual(found, profile)
        self.assertEqual([(c[0], c[1], c[3], c[5]) for c in cookies], [(".example.com", "sid", "/", True), ("app.test", "ms", "/", False)])
        self.assertTrue(3500 < cookies[0][4] <= 3600 and 7100 < cookies[1][4] <= 7200)

    def test_chromium_cookies_decrypt(self):
        import hashlib
        import sqlite3
        import time

        from cryptography.hazmat.primitives import hashes, padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

        from cmux_gtk import browser

        def encrypt(prefix, password, host, value):
            key = PBKDF2HMAC(algorithm=hashes.SHA1(), length=16, salt=b"saltysalt", iterations=1).derive(password)  # noqa: S303  (Chromium's scheme)
            padder = padding.PKCS7(128).padder()
            data = padder.update(hashlib.sha256(host.encode()).digest() + value.encode()) + padder.finalize()
            encryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).encryptor()
            return prefix + encryptor.update(data) + encryptor.finalize()
        home = tempfile.mkdtemp(prefix="cmux-gtk-chrome-")
        self.addCleanup(shutil.rmtree, home, True)
        profile = os.path.join(home, ".config", "google-chrome", "Default")
        os.makedirs(profile)
        db = sqlite3.connect(os.path.join(profile, "Cookies"))
        db.execute("CREATE TABLE meta (key, value)")
        db.execute("INSERT INTO meta VALUES ('version', '24')")
        db.execute("CREATE TABLE cookies (host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, samesite)")
        later = int((time.time() + browser.CHROME_EPOCH + 3600) * 1_000_000)
        db.executemany("INSERT INTO cookies VALUES (?,?,?,?,?,?,?,?,?)", [
            (".a.test", "v10", "", encrypt(b"v10", b"peanuts", ".a.test", "plain-10"), "/", later, 1, 1, -1),
            ("b.test", "v11", "", encrypt(b"v11", b"from-keyring", "b.test", "plain-11"), "/x", 0, 0, 0, 2),  # a session cookie
            ("c.test", "moved", "", encrypt(b"v10", b"peanuts", "other.test", "x"), "/", later, 0, 0, 0),  # host hash differs: left out
            ("d.test", "old", "", encrypt(b"v10", b"peanuts", "d.test", "x"), "/", 1, 0, 0, 0)])  # expired: left out
        db.commit()
        db.close()
        with unittest.mock.patch.dict(os.environ, {"HOME": home}), unittest.mock.patch.object(browser, "safe_storage_key", return_value="from-keyring"):
            self.assertEqual([name for name, _reader in browser.cookie_sources()], ["Chrome"])
            found, cookies = browser.chromium_cookies("google-chrome", "chrome")
        self.assertEqual(found, profile)
        self.assertEqual([(c[0], c[1], c[2], c[3], c[5], c[7]) for c in cookies],
                         [(".a.test", "v10", "plain-10", "/", True, 1), ("b.test", "v11", "plain-11", "/x", False, 2)])
        self.assertTrue(3500 < cookies[0][4] <= 3600 and cookies[1][4] == -1)
        with unittest.mock.patch.dict(os.environ, {"HOME": home}), unittest.mock.patch.object(browser, "safe_storage_key", return_value=None), \
                self.assertRaises(ValueError):  # v11 values without the keyring password: say so instead of importing garbage
            browser.chromium_cookies("google-chrome", "chrome")

    def test_cmux_json_actions_and_group_config(self):
        import json

        from cmux_gtk import palette
        root = tempfile.mkdtemp(prefix="cmux-gtk-groups-")
        self.addCleanup(shutil.rmtree, root, True)
        config, project = os.path.join(root, "config"), os.path.join(root, "src", "app")
        os.makedirs(os.path.join(config, "cmux"))
        os.makedirs(os.path.join(project, "pkg"))
        with open(os.path.join(config, "cmux", "cmux.json"), "w") as f:
            json.dump({"actions": {"lint": {"type": "command", "title": "Lint", "command": "npm run lint"},
                                   "claude": {"type": "agent", "agent": "claude", "args": "--resume"},
                                   "wt": {"type": "workspaceCommand", "commandName": "worktree", "palette": False},
                                   "bad": {"type": "setting"}},
                       "workspaceGroups": {"newWorkspacePlacement": "end", "byCwd": {
                           os.path.join(root, "src"): {"color": "#7A4FD8", "contextMenu": ["lint", "-", {"action": "claude", "title": "Ask Claude"}, "missing", "newWorkspace", "-"]},
                           os.path.join(root, "src", "a*"): {"newWorkspacePlacement": "top"}}}}, f)
        with open(os.path.join(project, "cmux.json"), "w") as f:  # a project file overrides the personal one, and is not trusted
            json.dump({"actions": {"lint": {"type": "command", "command": "make lint"}}}, f)
        with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": config}), unittest.mock.patch.object(palette.GLib, "get_user_config_dir", return_value=config):
            actions = palette.custom_actions(os.path.join(project, "pkg"))
            self.assertEqual(sorted(actions), ["claude", "lint", "wt"])
            self.assertEqual((actions["lint"]["run"], actions["lint"]["personal"]), ("make lint", False))
            self.assertEqual((actions["claude"]["run"], actions["claude"]["kind"], actions["claude"]["personal"]), ("claude --resume", "agent", True))
            self.assertFalse(actions["wt"]["palette"])
            group = palette.group_config(project)  # the glob (longer) wins over the prefix for placement; it sets no color
            self.assertEqual((group["placement"], group["color"], group["menu"]), ("top", None, []))
            group = palette.group_config(os.path.join(root, "src", "lib"))
            self.assertEqual((group["placement"], group["color"]), ("end", "#7A4FD8"))
            self.assertEqual([i and (i["title"], i["run"]) for i in group["menu"]],
                             [("Lint", "npm run lint"), None, ("Ask Claude", "claude --resume"), ("New Workspace", "newWorkspace")])
            self.assertEqual(palette.group_config("/elsewhere")["placement"], "end")
            self.assertEqual(palette.group_config(None), {"color": None, "menu": [], "placement": "end"})

    def test_agent_done_is_an_unseen_finished_turn(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        win = SimpleNamespace(agents={1: "idle", 2: "idle", 3: "done", 4: "working"})
        marked = {"notification": {"unread": True}}
        self.assertEqual(Window.agent_status(win, {"surface": 1, **marked}), "done")
        self.assertIsNone(Window.agent_status(win, {"surface": 2}))  # idle and already seen
        self.assertIsNone(Window.agent_status(win, {"surface": 3, **marked}))  # roster done: the session ended
        self.assertEqual(Window.agent_status(win, {"surface": 4}), "working")

    def test_palette_ranking(self):
        from cmux_gtk.palette import score
        self.assertIsNone(score("zzz", "Split Right"))
        self.assertGreater(score("split", "Split Right"), score("spr", "Split Right"))
        self.assertGreater(score("spr", "Split Right"), score("spr", "Show Previous Result Window"))

    def test_split_tree_helpers(self):
        from cmux_gtk.window import ancestors, layout_shape, leaves
        tree = {"type": "split", "split": 1, "dir": "right", "ratio": 0.5,
                "a": {"type": "split", "split": 2, "dir": "down", "ratio": 0.3,
                      "a": {"type": "leaf", "pane": 3}, "b": {"type": "leaf", "pane": 4}},
                "b": {"type": "stack", "panes": [5, 6], "expanded": 6}}
        self.assertEqual(leaves(tree), [3, 4, 6])
        self.assertEqual([n["split"] for n in ancestors(tree, 4)], [1, 2])
        self.assertIsNone(ancestors(tree, 9))
        moved = {**tree, "ratio": 0.7}
        self.assertEqual(layout_shape(tree), layout_shape(moved))  # a divider drag must not rebuild the panes

    def test_ghostty_theme_precedence(self):
        from cmux_gtk import theme
        home = tempfile.mkdtemp(prefix="cmux-gtk-theme-")
        self.addCleanup(shutil.rmtree, home, True)
        os.makedirs(os.path.join(home, "ghostty/themes"))
        files = {"ghostty/config": "theme = light:Day,dark:Night\nfont-family = Iosevka\nfont-family = Noto\nbackground = 101010\n",
                 "ghostty/config.ghostty": "palette = 2=#00ff00\n",  # palette only in the newer file name used to crash startup
                 "ghostty/themes/Night": "background = #000000\nforeground = #eeeeee\npalette = 1=#ff0000\n",
                 "ghostty/themes/Day": "foreground = #111111\n"}
        for name, text in files.items():
            with open(os.path.join(home, name), "w") as f:
                f.write(text)
        old = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = home
        try:
            dark = theme.load(dark=True)
            self.assertEqual((dark["foreground"], dark["background"], dark["palette"][1]), ("#eeeeee", "101010", "#ff0000"))
            self.assertEqual(dark["palette"][2], "#00ff00")
            self.assertEqual(dark["font-family"], "Iosevka")
            self.assertEqual(theme.load(dark=False)["foreground"], "#111111")
            self.assertEqual(theme.load("Night")["background"], "#000000")  # a theme picked in Settings wins
            self.assertTrue(theme.is_dark(dark))
        finally:
            if old is None:
                os.environ.pop("XDG_CONFIG_HOME")
            else:
                os.environ["XDG_CONFIG_HOME"] = old

    def test_builtin_themes_and_follow_system(self):
        from cmux_gtk import theme
        home = tempfile.mkdtemp(prefix="cmux-gtk-theme-")
        self.addCleanup(shutil.rmtree, home, True)
        os.makedirs(os.path.join(home, "ghostty"))
        old_xdg, old_res = os.environ.get("XDG_CONFIG_HOME"), os.environ.pop("GHOSTTY_RESOURCES_DIR", None)
        os.environ["XDG_CONFIG_HOME"] = home
        try:
            self.assertEqual(theme.theme_names()[:2], ["cmux Dark", "cmux Light"])  # there even with no themes installed
            light, dark = theme.load(theme.FOLLOW, dark=False), theme.load(theme.FOLLOW, dark=True)
            self.assertFalse(theme.is_dark(light))
            self.assertTrue(theme.is_dark(dark))
            self.assertEqual(light["palette"], theme.BUILTIN["cmux Light"]["palette"])
            self.assertEqual(theme.load("cmux Light")["background"], "#fafafa")
            self.assertTrue(theme.follows_system(theme.FOLLOW))
            self.assertFalse(theme.follows_system("cmux Light"))
            self.assertFalse(theme.follows_system(""))  # no Settings theme, no config theme
            with open(os.path.join(home, "ghostty/config"), "w") as f:
                f.write("theme = light:cmux Light,dark:cmux Dark\n")
            self.assertTrue(theme.follows_system(""))  # the config's pair applies when Settings is empty
            self.assertFalse(theme.follows_system("cmux Dark"))  # Settings wins
        finally:
            if old_res is not None:
                os.environ["GHOSTTY_RESOURCES_DIR"] = old_res
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME")
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg


class WorkspaceCardsTest(unittest.TestCase):
    """The CMUX board's cards: root folder, pinned tabs, sound-only notifications, the Waiting tag."""

    def window(self, tree, state=None):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        sent = []
        win = SimpleNamespace(tree=tree, state=state or {"workspaces": {}}, sent=sent, closed=False,
                              ctl=SimpleNamespace(call=lambda cmd, cb=None, **p: sent.append((cmd, p)),
                                                  request=lambda op, cb=None, **p: sent.append((op, p))),
                              toast=lambda text: sent.append(("toast", text)), save_state=lambda: sent.append(("save",)),
                              queue_render=lambda: None, tab_title=lambda tab: f"tab {tab['surface']}",
                              workspace_title=lambda ws: ws["name"], ws_by_id=lambda i: next(w for w in tree["workspaces"] if w["id"] == i))
        for name in ("tab_pinned", "workspace_root", "start_root", "note_root", "terminal_dir", "workspace_info", "close_tab", "close_surface"):
            setattr(win, name, getattr(Window, name).__get__(win))
        return win

    def test_new_terminals_always_open_in_home_unless_the_workspace_pins_a_folder(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        home, pinned = os.path.expanduser("~"), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, pinned, ignore_errors=True)
        tab = {"surface": 1, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
        ws = {"id": 7, "key": "k", "name": "W", "screens": [{"panes": [{"id": 3, "active_tab": 0, "tabs": [tab]}]}]}
        win = self.window({"workspaces": [ws]})
        win.active_ws, win.focused = lambda: ws, 1
        win.meta = SimpleNamespace(cwd={1: "/somewhere/else"}, summary=lambda w: (pinned, None, None, None))
        win.pane_data = lambda pane: ws["screens"][0]["panes"][0]
        win.surfaces, win.bootstrap = {}, None
        Window.new_tab(win, 3)
        self.assertEqual(win.sent[-1], ("new-tab", {"pane": 3, "cwd": home}))  # not the focused terminal's folder
        win.fill_new_pane = lambda msg, fill: fill(9, lambda r: None)
        win.ctl.call = lambda cmd, cb=None, **p: (win.sent.append((cmd, p)), cmd == "split" and cb({"ok": True}))
        Window.split(win, 3, "right")  # the pane's terminal is elsewhere: the new pane gets a terminal in home
        self.assertEqual(win.sent[-2:], [("split", {"pane": 3, "dir": "right"}), ("new-tab", {"pane": 9, "cwd": home})])
        win.ctl.call = lambda cmd, cb=None, **p: win.sent.append((cmd, p))
        Window.on_ws_set_root(win, 7)  # "Open New Terminals in the Current Folder" pins that folder
        self.assertEqual(win.workspace_root(ws), pinned)
        Window.new_tab(win, 3)
        self.assertEqual(win.sent[-1], ("new-tab", {"pane": 3, "cwd": pinned}))
        win.state["workspaces"]["k"]["root"] = "/an/old/automatic/start/folder"  # saved before roots had to be pinned
        win.state["workspaces"]["k"].pop("pinned_root")
        self.assertIsNone(win.workspace_root(ws))
        shutil.rmtree(pinned)
        win.state["workspaces"]["k"]["pinned_root"] = pinned
        self.assertEqual(win.terminal_dir(ws), home)  # a deleted pinned folder falls back to home

    def test_the_first_folder_a_terminal_reports_becomes_the_workspace_start_folder(self):
        from cmux_gtk.window import Window
        home, start, other = os.path.expanduser("~"), tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, start, ignore_errors=True)
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        tab = {"surface": 1, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
        ws = {"id": 7, "key": "k", "name": "W", "screens": [{"panes": [{"id": 3, "active_tab": 0, "tabs": [tab]}]}]}
        win = self.window({"workspaces": [ws]})
        self.assertEqual(win.terminal_dir(ws), home)  # nothing reported yet
        win.note_root(1, start)
        win.note_root(1, other)  # only the first report counts
        win.note_root(99, other)  # a surface outside every workspace is ignored
        self.assertEqual(win.state["workspaces"]["k"]["root"], start)
        self.assertEqual(win.terminal_dir(ws), start)
        self.assertIsNone(win.workspace_root(ws))  # it is not a pinned folder
        win.state["workspaces"]["k"]["pinned_root"] = other
        self.assertEqual(win.terminal_dir(ws), other)  # a pinned folder wins
        win.state["workspaces"]["k"].pop("pinned_root")
        shutil.rmtree(start)
        self.assertEqual(win.terminal_dir(ws), home)  # a deleted start folder falls back to home

    def test_a_pinned_tab_is_not_closed_by_tab_or_workspace_commands(self):
        from cmux_gtk.window import Window
        pinned = {"surface": 1, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
        other = {"surface": 2, "kind": "pty", "terminal_id": "t2", "terminal_resource_id": "term_2"}
        ws = {"id": 7, "key": "k", "name": "W", "screens": [{"panes": [{"id": 3, "tabs": [pinned, other]}]}]}
        win = self.window({"workspaces": [ws]}, {"workspaces": {}, "pinned_tabs": []})
        Window.on_tab_pin(win, 1)
        self.assertEqual(win.state["pinned_tabs"], ["t1"])
        self.assertIn(("set-terminal-idle-policy", {"surface": 1, "idle_close_seconds": None}), win.sent)
        win.sent.clear()
        win.close_surface(1)
        Window.close_workspace(win, 7)
        self.assertEqual([m[0] for m in win.sent], ["toast", "toast"])
        win.sent.clear()
        with unittest.mock.patch("cmux_gtk.history.remember_tab"):
            Window.on_tab_close_others(win, 2)  # skips the pinned tab
            self.assertEqual(win.sent, [])
            Window.on_tab_close_others(win, 1)
        self.assertEqual(win.sent, [("terminal.close", {"idempotency_key": "cmux-gtk-close-t2", "terminal": "term_2"})])
        win.sent.clear()
        Window.on_tab_pin(win, 1)  # unpinned: closes again
        self.assertEqual(win.state["pinned_tabs"], [])

    def test_sound_only_notifications(self):
        from types import SimpleNamespace

        from cmux_gtk import window
        for desktop, popups in ((False, 0), (True, 1)):
            win = SimpleNamespace(tree={"workspaces": []}, focused=None, is_active=lambda: False, refresh=lambda: None,
                                  settings={"notification_sound": True, "desktop_notifications": desktop}, session="main",
                                  notifications=SimpleNamespace(add=lambda ev, key: None), app=unittest.mock.Mock())
            with unittest.mock.patch.object(window, "play_sound") as sound:
                window.Window.on_notification(win, {"surface": 4, "notification": 1, "title": "done"})
            self.assertEqual((sound.call_count, win.app.send_notification.call_count), (1, popups))

    def test_waiting_tag_draws_the_card_apart(self):
        from types import SimpleNamespace

        from cmux_gtk import kanban
        info = {}
        task = kanban.add(info, "wait for review")
        self.assertTrue(kanban.toggle_tag(info, task["id"], "waiting"))
        self.assertTrue(kanban.toggle_tag(info, task["id"], "bug"))
        self.assertEqual(kanban.find(info, task["id"])["tags"], ["bug", "waiting"])
        panel = kanban.KanbanPanel(SimpleNamespace(settings={}, workspace_info=lambda key: info))
        frame = panel.card(task)  # the G2 frame around the card carries the task and draws its border
        self.assertEqual((frame.task_id, frame.border()[1:]), (task["id"], (1, [4, 3])))
        self.assertIn("waiting", frame.get_child().get_css_classes())
        kanban.toggle_tag(info, task["id"], "waiting")
        frame = panel.card(task)
        self.assertNotIn("waiting", frame.get_child().get_css_classes())
        self.assertIsNone(frame.border()[2])  # a solid hairline

    def test_header_buttons_leave_the_keyboard_in_the_terminal(self):
        """The Tasks button kept the focus after a click, so the next Space typed for the terminal closed the board."""
        from cmux_gtk.window import icon_button
        self.assertFalse(icon_button("checkbox-checked-symbolic", "Tasks", "win.show-tasks").get_focus_on_click())

    def test_g2_corners(self):
        """Superellipse corners: zero curvature where they meet the edges, the same 45-degree inset as a CSS radius."""
        import math

        from gi.repository import Gdk, Graphene, Gsk, Gtk

        from cmux_gtk import g2
        unit = g2.corner(steps=400)
        for got, want in zip(unit[0] + unit[-1], (0.0, 1.0, 1.0, 0.0)):  # from the left edge to the top edge
            self.assertAlmostEqual(got, want, places=6)

        def curvature(a, b, c):  # Menger curvature of three points
            ab, bc, ca = math.dist(a, b), math.dist(b, c), math.dist(c, a)
            area2 = abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]))
            return 2 * area2 / (ab * bc * ca)
        ends = curvature(*unit[:3]), curvature(*unit[-3:])
        middle = curvature(*unit[199:202])
        self.assertTrue(all(k < 0.05 * middle for k in ends), (ends, middle))  # a circle would be 1/r everywhere
        points = g2.outline(120, 60, 12)
        self.assertTrue(all(0 <= x <= 120 and 0 <= y <= 60 for x, y in points))
        self.assertEqual(len(points), 4 * (g2.STEPS + 1))
        snap = Gtk.Snapshot()
        snap.push_fill(g2.path(120, 60, 12), Gsk.FillRule.WINDING)
        snap.append_color(g2.rgba("#ffffff"), Graphene.Rect().init(0, 0, 120, 60))
        snap.pop()
        renderer = Gsk.CairoRenderer.new()
        renderer.realize_for_display(Gdk.Display.get_default())
        try:
            texture = renderer.render_texture(snap.to_node(), Graphene.Rect().init(0, 0, 120, 60))
        finally:
            renderer.unrealize()
        down = Gdk.TextureDownloader.new(texture)
        down.set_format(Gdk.MemoryFormat.R8G8B8A8)
        data, stride = down.download_bytes()
        pixels = data.get_data()

        def alpha(x, y):
            return pixels[y * stride + x * 4 + 3]
        self.assertEqual((alpha(0, 0), alpha(60, 30), alpha(60, 0), alpha(0, 30)), (0, 255, 255, 255))
        inset = next(i for i in range(24) if alpha(i, i) > 127)
        self.assertEqual(inset, round(12 * (1 - 2 ** -0.5)))  # as far in as a 12 px circular corner


class TasksCliTest(unittest.TestCase):
    """`cmux-gtk tasks` against a temporary state file and a fake workspace list."""

    def setUp(self):
        from cmux_gtk import store, tasks_cli
        self.dir = tempfile.mkdtemp(prefix="cmux-gtk-tasks-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        tab = {"terminal_resource_id": "term_mine"}
        mine = {"name": "CMUX", "key": "k-cmux", "resource_id": "ws_1", "short_id": "a", "screens": [{"panes": [{"tabs": [tab]}]}]}
        other = {"name": "Other", "key": "k-other", "resource_id": "ws_2", "short_id": "b", "screens": []}
        patches = [unittest.mock.patch.object(store.GLib, "get_user_state_dir", return_value=self.dir),
                   unittest.mock.patch.object(tasks_cli, "list_workspaces", return_value=[other, mine]),
                   unittest.mock.patch.dict(os.environ, {"CMUX_TUI_SOCKET": "/x/main.sock", "CMUX_TUI_TERMINAL_ID": "term_mine"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.store, self.cli = store, tasks_cli

    def call(self, *argv):
        with unittest.mock.patch("builtins.print") as out:
            self.cli.main(list(argv))
        return out.call_args[0][0]

    def call_log(self, *argv):
        with unittest.mock.patch("builtins.print") as out:
            self.cli.main(list(argv), "log")
        return out.call_args[0][0]

    def test_the_log_keeps_session_summaries_newest_first_and_can_delete_them(self):
        self.assertEqual(self.call_log("list"), "(the log is empty)")
        first = self.call_log("add", "first session")
        second = self.call_log("add", "second\nsession")
        listed = json.loads(self.call_log("list", "--json"))
        self.assertEqual([e["text"] for e in listed], ["second\nsession", "first session"])
        self.assertEqual([e["id"] for e in json.loads(self.call_log("list", "--last", "1", "--json"))], [second])
        with self.assertRaises(SystemExit):  # an empty entry is refused
            self.call_log("add", "   ")
        self.assertEqual(self.call_log("delete", first), "ok")
        with self.assertRaises(SystemExit):
            self.call_log("delete", first)
        self.assertEqual([e["text"] for e in json.loads(self.call_log("list", "--json"))], ["second\nsession"])
        self.assertEqual(self.call("list"), "(no tasks)")  # the board is untouched

    def test_a_claim_marks_a_task_in_progress_and_a_live_terminal_cannot_be_taken_over(self):
        ident = self.call("add", "build it")
        self.assertEqual(self.call("claim", "1", "--agent", "claude"), "ok")
        card = json.loads(self.call("list", "--json"))[0]
        self.assertEqual((card["column"], card["claim"]["terminal"], card["claim"]["agent"]), ("doing", "term_mine", "claude"))
        self.assertIn("claimed: claude", self.call("list"))
        # another terminal that is open may not take it, unless forced
        with unittest.mock.patch.dict(os.environ, {"CMUX_TUI_TERMINAL_ID": "term_other"}):
            with unittest.mock.patch.object(self.cli, "terminal_ids", return_value={"term_mine", "term_other"}):
                with self.assertRaises(SystemExit) as raised:
                    self.call("claim", ident, "-w", "CMUX")
                self.assertIn("already taken", str(raised.exception))
                self.assertEqual(self.call("claim", ident, "-w", "CMUX", "--force"), "ok")
        self.assertEqual(json.loads(self.call("list", "--json"))[0]["claim"]["terminal"], "term_other")
        # term_other is not open any more (only term_mine is): its claim is free to take; Done drops the claim
        self.assertEqual(self.call("claim", ident), "ok")
        self.call("move", ident, "done")
        self.assertNotIn("claim", json.loads(self.call("list", "--json"))[0])
        with self.assertRaises(SystemExit):  # a finished task cannot be claimed
            self.call("claim", ident)
        self.call("move", ident, "doing")
        self.call("claim", ident)
        self.assertEqual(self.call("release", ident), "ok")
        self.assertNotIn("claim", json.loads(self.call("list", "--json"))[0])

    def test_an_agent_adds_updates_moves_and_lists_cards_of_its_own_workspace(self):
        ident = self.call("add", "fix detached", "--tags", "bug", "--priority", "high", "--description", "why")
        self.call("add", "elsewhere", "-w", "Other")
        self.call("update", ident[:4], "--title", "fix [detached]", "--priority", "none")
        self.call("move", ident, "doing")
        listed = json.loads(self.call("list", "--json"))
        created = listed[0].pop("created_at")
        self.assertEqual(datetime.fromisoformat(created).tzinfo is not None, True)
        self.assertEqual(listed, [{"id": ident, "number": 1, "title": "fix [detached]", "column": "doing", "tags": ["bug"],
                                   "description": "why"}])
        state = self.store.state_file("main")
        self.assertEqual([t["title"] for t in state["workspaces"]["k-other"]["kanban"]], ["elsewhere"])
        self.call("delete", ident)
        self.assertEqual(self.call("list"), "(no tasks)")

    def test_a_card_is_found_by_the_number_the_board_shows_and_titles_stay_on_one_line(self):
        first = self.call("add", "first\nline")
        second = self.call("add", "second")
        self.call("move", "#2", "doing")
        self.call("update", "#1", "--title", "  renamed \n  card ")
        cards = {c["id"]: c for c in json.loads(self.call("list", "--json"))}
        self.assertEqual((cards[first]["title"], cards[first]["column"]), ("renamed card", "todo"))
        self.assertEqual(cards[second]["column"], "doing")
        with self.assertRaises(SystemExit) as raised:  # "#9" can only be a number, and there is no card #9
            self.call("move", "#9", "done")
        self.assertIn("no task", str(raised.exception))
        # a digit-only selector is the card number, even when some id starts with that digit; the id still works whole or as a longer prefix
        state = self.store.state_file("main")
        state["workspaces"]["k-cmux"]["kanban"][0]["id"] = "2abc"
        state["workspaces"]["k-cmux"]["kanban"][1]["id"] = "2def"
        state.save()
        self.call("move", "2", "done")  # card #2 (id 2def), not "several ids start with 2"
        self.call("update", "2ab", "--title", "by prefix")
        self.assertEqual({c["id"]: c["column"] for c in json.loads(self.call("list", "--json"))}, {"2abc": "todo", "2def": "done"})

    def test_an_agent_answers_a_waiting_card(self):
        ident = self.call("add", "wait for QA", "--tags", "waiting,bug", "--column", "doing")
        self.assertIn("#1", self.call("list"))
        self.assertEqual(self.call("resolve", ident[:4], "failed"), "ok")
        card = json.loads(self.call("list", "--json"))[0]
        self.assertEqual((card["column"], card["tags"], card["result"]), ("doing", ["bug"], "failed"))
        self.assertNotIn("resolved_at", card)  # Failed records no resolution time
        self.assertIn("result: failed", self.call("list"))
        with self.assertRaises(SystemExit) as raised:  # no longer waiting: nothing to answer
            self.call("resolve", ident, "ok")
        self.assertIn("not tagged waiting", str(raised.exception))
        self.call("update", ident, "--tags", "bug,waiting")
        self.assertNotIn("result", json.loads(self.call("list", "--json"))[0])  # waiting again clears the old answer
        self.call("resolve", ident, "ok")
        card = json.loads(self.call("list", "--json"))[0]
        self.assertEqual((card["column"], card["result"]), ("done", "ok"))
        self.assertEqual(datetime.fromisoformat(card["resolved_at"]).tzinfo is not None, True)  # OK records the time
        self.call("update", ident, "--tags", "waiting")
        self.assertNotIn("resolved_at", json.loads(self.call("list", "--json"))[0])  # waiting again clears it
        self.call("resolve", ident, "ok")
        self.assertEqual(json.loads(self.call("list", "--json", "--column", "done"))[0]["result"], "ok")

    def seed_orphan(self, cards=2, key="k-gone"):
        state = self.store.state_file("main")
        state["workspaces"][key] = {"root": "/work/old", "kanban": [
            {"id": f"o{i}", "title": f"old {i}", "column": "todo", "number": i + 1, "created_at": "2026-01-01T00:00:00+00:00"}
            for i in range(cards)]}
        state.save()
        return json.dumps(state["workspaces"][key], sort_keys=True)

    def test_orphan_boards_are_listed_with_their_cards_and_live_boards_are_not(self):
        self.call("add", "live card")
        self.seed_orphan()
        out = self.call("orphans")
        self.assertIn("k-gone", out)
        self.assertIn("2 tasks", out)
        self.assertNotIn("k-cmux", out)

    def test_adopt_adds_the_orphans_cards_renumbered_and_never_deletes_the_orphan(self):
        self.call("add", "mine")
        before = self.seed_orphan()
        self.assertEqual(self.call("adopt", "k-gone"), "2 tasks added")
        listed = json.loads(self.call("list", "--json"))
        self.assertEqual([(t["number"], t["title"]) for t in listed], [(1, "mine"), (2, "old 0"), (3, "old 1")])
        state = self.store.state_file("main")
        self.assertEqual(json.dumps(state["workspaces"]["k-gone"], sort_keys=True), before)  # untouched

    def test_adopting_twice_adds_nothing_the_second_time(self):
        self.seed_orphan()
        self.call("adopt", "k-gone")
        self.assertEqual(self.call("adopt", "k-gone"), "0 tasks added")
        self.assertEqual(len(json.loads(self.call("list", "--json"))), 2)

    def test_adopt_unknown_or_live_key_exits_without_changes(self):
        self.call("add", "mine")
        for key in ("nope", "k-other"):
            with self.assertRaises(SystemExit):
                self.call("adopt", key)
        self.assertEqual(len(json.loads(self.call("list", "--json"))), 1)

    def test_a_card_id_clash_with_different_content_still_keeps_both(self):
        self.call("add", "mine")
        mine = json.loads(self.call("list", "--json"))[0]
        state = self.store.state_file("main")
        state["workspaces"]["k-gone"] = {"kanban": [{"id": mine["id"], "title": "other card, same id", "column": "doing", "number": 1}]}
        state.save()
        self.call("adopt", "k-gone")
        self.assertEqual(sorted(t["title"] for t in json.loads(self.call("list", "--json"))), ["mine", "other card, same id"])

    def test_bad_input_exits_without_touching_the_board(self):
        for argv in (["add", "x", "--tags", "nope"], ["update", "zzz", "--title", "x"], ["add", "  "], ["list", "-w", "missing"]):
            with self.assertRaises(SystemExit):
                self.call(*argv)
        self.assertEqual(self.call("list"), "(no tasks)")


class TasksLiveReloadTest(unittest.TestCase):
    def test_the_window_takes_boards_from_disk_and_keeps_its_other_state(self):
        from types import SimpleNamespace
        from cmux_gtk import store
        from cmux_gtk.window import Window
        dir_ = tempfile.mkdtemp(prefix="cmux-gtk-live-")
        self.addCleanup(shutil.rmtree, dir_, ignore_errors=True)
        with unittest.mock.patch.object(store.GLib, "get_user_state_dir", return_value=dir_):
            state = store.state_file("main")
            state["workspaces"] = {"a": {"color": "red", "kanban": [{"id": "1", "title": "mine", "column": "todo"}]}}
            state.save()
            win = SimpleNamespace(state=state, state_reload=1, closed=False, tasks_changed=unittest.mock.Mock(),
                                  state_base=json.loads(json.dumps(state["workspaces"])))
            win.sync_from_disk = Window.sync_from_disk.__get__(win)
            disk = store.state_file("main")  # what `cmux-gtk tasks` writes: a new board and a board for a new workspace
            disk["workspaces"]["a"]["kanban"].append({"id": "2", "title": "from codex", "column": "todo"})
            disk["workspaces"]["b"] = {"kanban": [{"id": "3", "title": "new ws", "column": "doing"}]}
            disk.save()
            state["workspaces"]["a"]["color"] = "blue"  # unsaved window state is not overwritten by the reload
            Window.reload_tasks(win)
        self.assertEqual([t["id"] for t in state["workspaces"]["a"]["kanban"]], ["1", "2"])
        self.assertEqual(state["workspaces"]["a"]["color"], "blue")
        self.assertEqual(state["workspaces"]["b"]["kanban"][0]["title"], "new ws")
        self.assertEqual((win.state_reload, win.tasks_changed.call_count), (0, 1))
        with unittest.mock.patch.object(store.GLib, "get_user_state_dir", return_value=dir_):
            Window.reload_tasks(win)  # nothing new on disk: no redraw
        self.assertEqual(win.tasks_changed.call_count, 1)


class ReopenWorkspaceLayoutTest(unittest.TestCase):
    """Reopen Closed Workspace recreates the splits, tabs, folders and URLs, and puts still-running terminals back."""

    @staticmethod
    def tab(surface, kind="pty", **extra):
        base = {"surface": surface, "kind": kind, "name": None, "terminal_resource_id": f"term_{surface}" if kind == "pty" else None}
        return {**base, **extra}

    def workspace(self):
        panes = [{"id": 1, "active_tab": 1, "tabs": [self.tab(11, name="api"), self.tab(12)]},
                 {"id": 2, "active_tab": 0, "tabs": [self.tab(13, "browser", url="https://example.test/docs")]},
                 {"id": 3, "active_tab": 0, "tabs": [self.tab(14)]}]
        layout = {"type": "split", "dir": "right", "ratio": 0.6, "split": 7,
                  "a": {"type": "leaf", "pane": 1},
                  "b": {"type": "split", "dir": "down", "ratio": 0.25, "split": 8,
                        "a": {"type": "leaf", "pane": 2}, "b": {"type": "leaf", "pane": 3}}}
        return {"id": 5, "key": "old", "name": "API NF", "screens": [{"id": 50, "active": True, "active_pane": 1,
                                                                       "layout": layout, "panes": panes}]}

    def win(self, alive=(), project_ok=True):
        """A window whose server answers the calls reopening makes; `log` records every call in order."""
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        log, toasts = [], []
        state = {"workspaces": {"old": {"kanban": [{"id": "a", "title": "t", "column": "todo"}], "color": "#f76b15"}}}
        new_panes = lambda n: [{"pane": 100 + i, "surface": 200 + i} for i in range(n)]
        listing = {"workspaces": [{"id": 9, "resource_id": "ws_new", "screens": [
            {"id": 60, "resource_id": "scr_new", "panes": [{"id": 100 + i, "resource_id": f"pane_{100 + i}", "tabs": [{"surface": 200 + i}]}
                                                          for i in range(3)]}]}]}

        def call(cmd, cb=None, **p):
            log.append((cmd, p))
            replies = {"create-workspace": {"ok": True, "data": {"key": "NEW", "index": 3, "workspace": 9}},
                       "apply-layout": {"ok": True, "data": {"panes": new_panes(len(self.leaves(p.get("layout", {}))))}},
                       "new-tab": {"ok": True, "data": {"surface": 300 + len(log)}},
                       "list-workspaces": {"ok": True, "data": listing}}
            if cb and cmd in replies:
                cb(replies[cmd])

        def request(op, cb=None, **p):
            log.append((op, p))
            if op == "terminal.list":
                cb({"ok": True, "result": [{"id": t, "running": True, "tab_ids": []} for t in alive]})
            elif op == "terminal.project" and cb:
                cb({"ok": project_ok, "error": {"message": "refused"}})
        win = SimpleNamespace(state=state, log=log, toasts=toasts, ctl=SimpleNamespace(call=call, request=request),
                              toast=toasts.append, save_state=lambda: None, target_pane=lambda: 1, refresh=lambda: log.append(("refresh",)),
                              close_surface=lambda surface, remember=True: log.append(("close-surface", surface, remember)),
                              settings={"keep_terminals_on_workspace_close": True}, surfaces={},
                              workspace_title=lambda ws: ws["name"],
                              meta=SimpleNamespace(cwd={11: "/work/api", 12: "/work/api/tests", 14: "/work/web"}, summary=lambda ws: ("/work/api",)))
        win.workspace_info = Window.workspace_info.__get__(win)
        return win

    @staticmethod
    def params(win, op):
        return [entry[1] for entry in win.log if entry[0] == op and len(entry) == 2]

    @staticmethod
    def leaves(layout):
        return [layout] if layout.get("type") == "leaf" else ReopenWorkspaceLayoutTest.leaves(layout["a"]) + ReopenWorkspaceLayoutTest.leaves(layout["b"]) if layout else []

    def test_the_layout_keeps_splits_tabs_folders_names_urls_and_the_focused_tab(self):
        from cmux_gtk import history
        definition = history.layout_definition(self.win(), self.workspace())
        root = definition["layout"]
        self.assertEqual((root["direction"], root["split"]), ("horizontal", 0.6))
        first = root["children"][0]["pane"]["surfaces"]
        self.assertEqual([(s["type"], s.get("name"), s.get("cwd")) for s in first],
                         [("terminal", "api", "/work/api"), ("terminal", None, "/work/api/tests")])
        self.assertEqual([s.get("terminal") for s in first], ["term_11", "term_12"])
        self.assertEqual([bool(s.get("focus")) for s in first], [False, True])  # the pane's active tab
        down = root["children"][1]
        self.assertEqual((down["direction"], down["split"]), ("vertical", 0.25))
        self.assertEqual(down["children"][0]["pane"]["surfaces"], [{"type": "browser", "url": "https://example.test/docs", "name": None}])

    def test_the_saved_layout_is_a_valid_definition_for_the_existing_builder(self):
        from cmux_gtk import history, layouts
        definition = history.layout_definition(self.win(), self.workspace())
        layout, panes, _cwd = layouts.plan(definition, "/")
        self.assertEqual(len(panes), 3)
        self.assertEqual([[s["kind"] for s in leaf] for leaf in panes], [["terminal", "terminal"], ["browser"], ["terminal"]])
        self.assertEqual(layout["type"], "split")

    def test_a_stack_becomes_a_column_of_panes_and_nothing_is_dropped(self):
        from cmux_gtk import history, layouts
        ws = self.workspace()
        ws["screens"][0]["layout"] = {"type": "stack", "panes": [1, 2, 3], "expanded": 2}
        _layout, panes, _cwd = layouts.plan(history.layout_definition(self.win(), ws), "/")
        self.assertEqual(len(panes), 3)

    def test_a_workspace_without_screens_has_no_layout_and_an_empty_pane_gets_a_shell(self):
        from cmux_gtk import history, layouts
        self.assertIsNone(history.layout_definition(self.win(), {**self.workspace(), "screens": []}).get("layout"))
        ws = self.workspace()
        ws["screens"][0]["panes"][0]["tabs"] = []
        layouts.plan(history.layout_definition(self.win(), ws), "/")  # still valid

    def test_reopen_recreates_the_layout_restores_the_record_and_forgets_the_entry_only_after_creation(self):
        from cmux_gtk import history
        win = self.win()
        history.remember_workspace(win, self.workspace())
        history.reopen(win, ("workspace",))
        commands = [c[0] for c in win.log]
        self.assertEqual(commands[:2], ["terminal.list", "create-workspace"])
        self.assertIn("apply-layout", commands)
        self.assertEqual(win.state["workspaces"]["NEW"]["kanban"][0]["id"], "a")  # the board
        self.assertEqual(win.state["closed"], [])  # created: the entry is used up
        new_tabs = self.params(win, "new-tab")
        self.assertEqual(sorted(p["cwd"] for p in new_tabs), ["/work/api/tests"])  # the second tab of the first pane
        self.assertIn(("new-browser-tab", {"url": "https://example.test/docs", "pane": 101}), win.log)
        self.assertIn(("select-workspace", {"index": 3}), win.log)

    def test_still_running_terminals_are_put_back_instead_of_new_shells(self):
        from cmux_gtk import history
        win = self.win(alive=["term_11", "term_14"])
        history.remember_workspace(win, self.workspace())
        history.reopen(win, ("workspace",))
        projected = {p["terminal"]: p for p in self.params(win, "terminal.project")}
        self.assertEqual(sorted(projected), ["term_11", "term_14"])  # not term_12: it was not running
        self.assertEqual(projected["term_11"]["destination_pane"], "pane_100")
        self.assertEqual(projected["term_14"]["destination_pane"], "pane_102")
        self.assertEqual({p["destination_workspace"] for p in projected.values()}, {"ws_new"})
        closed = [c[1] for c in win.log if c[0] == "close-surface"]
        self.assertEqual(sorted(closed), [200, 201, 202])  # 201: the browser pane's own placeholder; 200, 202: replaced by the revived terminals
        self.assertTrue(all(c[2] is False for c in win.log if c[0] == "close-surface"))
        self.assertEqual([p["cwd"] for p in self.params(win, "new-tab")], ["/work/api/tests"])  # term_12 is a fresh shell

    def test_a_refused_projection_keeps_the_placeholder_shell_so_no_pane_is_left_empty(self):
        from cmux_gtk import history
        win = self.win(alive=["term_11"], project_ok=False)
        history.remember_workspace(win, self.workspace())
        history.reopen(win, ("workspace",))
        self.assertEqual([c for c in win.log if c[0] == "close-surface"], [("close-surface", 201, False)])  # only the browser pane's
        self.assertTrue(any("refused" in t for t in win.toasts))

    def test_the_picker_lists_closed_workspaces_newest_first_with_what_each_holds(self):
        from cmux_gtk import history
        win = self.win()
        history.remember_workspace(win, {**self.workspace(), "name": "First"})
        history.remember_workspace(win, {**self.workspace(), "name": "Second"})
        win.state["closed"].insert(0, {"kind": "terminal", "title": "t", "name": None, "cwd": None, "time": 1})
        rows = history.closed_workspaces(win)
        self.assertEqual([r["title"] for r in rows], ["Second", "First"])
        self.assertIn("4 tabs", rows[0]["detail"])
        self.assertIn("1 task", rows[0]["detail"])

    def test_nothing_closed_says_so_one_reopens_at_once_and_several_ask_which(self):
        from cmux_gtk import history
        win = self.win()
        history.choose_workspace(win)
        self.assertEqual(win.toasts, ["No closed workspace to reopen"])
        history.remember_workspace(win, self.workspace())
        history.choose_workspace(win)
        self.assertIn("create-workspace", [c[0] for c in win.log])  # the only one: no question
        win = self.win()
        history.remember_workspace(win, {**self.workspace(), "name": "A"})
        history.remember_workspace(win, {**self.workspace(), "name": "B"})
        with unittest.mock.patch.object(history, "ClosedWorkspacesDialog") as dialog:
            history.choose_workspace(win)
        self.assertEqual([r["title"] for r in dialog.call_args[0][1]], ["B", "A"])
        self.assertEqual(win.log, [])  # nothing created until one is picked

    def test_an_entry_with_an_unreadable_layout_still_reopens_with_its_board(self):
        from cmux_gtk import history
        win = self.win()
        win.state["closed"] = [{"kind": "workspace", "title": "Old", "name": "Old", "cwd": "/work", "time": 1,
                                "info": {"kanban": [{"id": "a", "title": "t", "column": "todo"}]},
                                "layout": {"name": "Old", "layout": {"direction": "diagonal", "children": "nope"}}}]
        history.choose_workspace(win)
        self.assertIn("apply-layout", [c[0] for c in win.log])
        self.assertEqual(win.state["workspaces"]["NEW"]["kanban"][0]["id"], "a")


class KanbanKeepsWhatItCannotShowTest(unittest.TestCase):
    """A card or a field this build does not understand (a newer build, a hand edit) is kept aside in the file, not deleted."""

    def test_a_card_with_an_unknown_column_leaves_the_board_but_stays_in_the_file(self):
        from cmux_gtk import kanban
        odd = {"id": "x", "title": "from a newer build", "column": "review", "number": 2}
        info = {"kanban": [{"id": "ok", "title": "good", "column": "todo", "number": 1}, odd, "not a card", {"id": 7}]}
        shown = kanban.tasks(info)
        self.assertEqual([t["id"] for t in shown], ["ok"])
        self.assertEqual(info["kanban_rejected"], [odd, "not a card", {"id": 7}])
        kanban.tasks(info)  # reading again adds nothing twice
        self.assertEqual(len(info["kanban_rejected"]), 3)

    def test_an_unknown_tag_or_priority_is_kept_in_the_cards_rejected_field(self):
        from cmux_gtk import kanban
        card = {"id": "c", "title": "t", "column": "todo", "number": 1, "priority": "asap", "tags": ["bug", "review", "bug"],
                "result": "maybe", "created_at": "yesterday", "description": 42}
        info = {"kanban": [card]}
        (shown,) = kanban.tasks(info)
        self.assertEqual((shown.get("priority"), shown.get("tags")), (None, ["bug"]))
        self.assertEqual(shown["rejected"], {"priority": "asap", "tags": ["bug", "review", "bug"], "result": "maybe",
                                             "created_at": "yesterday", "description": 42})
        kanban.tasks(info)
        self.assertEqual(shown["rejected"]["tags"], ["bug", "review", "bug"])  # the first original is the one kept

    def test_the_cli_listing_does_not_show_the_kept_fields(self):
        from cmux_gtk import tasks_cli
        task = {"id": "c", "number": 1, "title": "t", "column": "todo", "rejected": {"tags": ["x"]}}
        self.assertNotIn("rejected", tasks_cli.show(task))


class KanbanTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cmux-gtk-kanban-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def state(self):
        from cmux_gtk import store
        with unittest.mock.patch.object(store.GLib, "get_user_state_dir", return_value=self.dir):
            return store.state_file("main")

    def test_tasks_are_per_workspace_key_and_survive_a_restart(self):
        from cmux_gtk import kanban
        state = self.state()
        a = state["workspaces"].setdefault("ws-key-a", {"status": "review", "checklist": [{"text": "keep", "done": True}]})
        b = state["workspaces"].setdefault("ws-key-b", {})
        first, second = kanban.add(a, "write tests"), kanban.add(a, "ship", "doing")
        kanban.add(b, "other workspace")
        self.assertIsNone(kanban.add(a, "   "))
        state.save()

        again = self.state()  # a restart reads the file back
        a, b = again["workspaces"]["ws-key-a"], again["workspaces"]["ws-key-b"]
        self.assertEqual([t["title"] for t in kanban.column(a, "todo")], ["write tests"])
        self.assertEqual([t["title"] for t in kanban.column(a, "doing")], ["ship"])
        self.assertEqual([t["title"] for t in kanban.tasks(b)], ["other workspace"])
        self.assertEqual((a["status"], a["checklist"]), ("review", [{"text": "keep", "done": True}]))  # untouched
        self.assertEqual({first["id"], second["id"]}, {t["id"] for t in kanban.tasks(a)})

    def test_edit_move_order_and_delete(self):
        from cmux_gtk import kanban
        info = {}
        one, two, three = (kanban.add(info, t)["id"] for t in ("one", "two", "three"))
        self.assertTrue(kanban.edit(info, two, " two! "))
        self.assertFalse(kanban.edit(info, two, ""))
        self.assertEqual([t["title"] for t in kanban.column(info, "todo")], ["one", "two!", "three"])
        self.assertTrue(kanban.move(info, two, "done"))
        self.assertTrue(kanban.move(info, one, "done"))  # moved later, still listed by creation time
        self.assertEqual([t["title"] for t in kanban.column(info, "done")], ["one", "two!"])
        self.assertFalse(kanban.move(info, one, "nowhere"))
        self.assertTrue(kanban.delete(info, three))
        self.assertFalse(kanban.delete(info, three))
        self.assertEqual([t["title"] for t in kanban.tasks(info)], ["one", "two!"])

    def test_malformed_tasks_are_dropped(self):
        from cmux_gtk import kanban
        info = {"kanban": [{"id": "x", "title": "ok", "column": "doing"}, {"title": "no id"}, "junk", {"id": "y", "title": "t", "column": "later"}]}
        self.assertEqual(kanban.tasks(info), [{"id": "x", "title": "ok", "column": "doing", "number": 1}])
        self.assertEqual(kanban.tasks({"kanban": 3}), [])

    def test_cards_are_numbered_and_listed_oldest_first(self):
        """Each card gets the next number and the time it was made; older cards list above newer ones, and a card
        from before dates existed is the oldest."""
        from cmux_gtk import kanban
        info = {"kanban": [{"id": "old2", "title": "old two", "column": "todo", "number": 2},
                           {"id": "old1", "title": "old one", "column": "todo"},
                           {"id": "bad", "title": "bad time", "column": "todo", "created_at": "yesterday", "number": 9}]}
        new = kanban.add(info, "new")
        self.assertEqual(new["number"], 11)  # the card without a number took 10, after the highest stored one
        self.assertEqual(kanban.when(new).tzinfo is not None, True)
        self.assertEqual(len(new["created_at"]), len("2026-12-02T17:20:11-03:00"))
        later = kanban.add(info, "later")
        later["created_at"] = "2026-06-01T09:30:00-03:00"
        new["created_at"] = "2026-03-01T09:30:00-03:00"
        self.assertEqual([t["title"] for t in kanban.column(info, "todo")],
                         ["old two", "bad time", "old one", "new", "later"])  # undated by number, then by time
        info["kanban"][0]["created_at"] = "2026-12-24T18:05:00-03:00"
        self.assertEqual((kanban.date_text(info["kanban"][0]), kanban.time_text(info["kanban"][0])), ("24/12/2026", "18:05"))
        self.assertEqual(kanban.column(info, "todo")[-1]["title"], "old two")  # now the newest
        self.assertEqual(kanban.date_text({"created_at": None}), None)
        by_title = {t["title"]: t["number"] for t in kanban.tasks(info)}
        self.assertEqual(by_title, {"old two": 2, "old one": 10, "bad time": 9, "new": 11, "later": 12})

    def test_a_waiting_card_is_answered_ok_or_failed(self):
        from cmux_gtk import kanban
        info = {}
        task = kanban.add(info, "wait for review", "doing")
        self.assertFalse(kanban.resolve(info, task["id"], "ok"))  # not waiting: nothing to answer
        kanban.toggle_tag(info, task["id"], "bug")
        kanban.toggle_tag(info, task["id"], "waiting")
        self.assertFalse(kanban.resolve(info, task["id"], "maybe"))
        self.assertTrue(kanban.resolve(info, task["id"], "ok"))
        self.assertEqual((task["column"], task["tags"], task["result"]), ("done", ["bug"], "ok"))
        self.assertIsNotNone(kanban.when(task, "resolved_at"))  # OK records when it was resolved
        created = task["created_at"]
        kanban.toggle_tag(info, task["id"], "waiting")  # waiting again drops the old answer and its time
        self.assertNotIn("result", task)
        self.assertNotIn("resolved_at", task)
        self.assertTrue(kanban.resolve(info, task["id"], "failed"))
        self.assertEqual((task["column"], task["result"]), ("doing", "failed"))
        self.assertNotIn("resolved_at", task)  # Failed only sends the card back: no resolution time
        self.assertEqual(task["created_at"], created)
        self.assertTrue(kanban.clear_result(info, task["id"]))
        self.assertFalse(kanban.clear_result(info, task["id"]))
        task["result"] = "great"  # a hand edit
        self.assertNotIn("result", kanban.tasks(info)[0])
        task.update(result="failed", resolved_at="2026-12-02T20:00:00-03:00")  # a time only an OK answer can have
        self.assertNotIn("resolved_at", kanban.tasks(info)[0])
        task.update(result="ok", resolved_at="yesterday")  # not a time
        self.assertNotIn("resolved_at", kanban.tasks(info)[0])

    def test_board_follows_the_active_workspace(self):
        """Switching workspaces shows the other workspace's tasks, never a mix."""
        from types import SimpleNamespace

        from cmux_gtk import kanban
        state = {"workspaces": {"k1": {}, "k2": {}}}
        kanban.add(state["workspaces"]["k1"], "first board")
        current = {"ws": {"id": 1, "key": "k1"}}
        win = SimpleNamespace(state=state, active_ws=lambda: current["ws"], workspace_title=lambda ws: ws["key"],
                              workspace_info=lambda key: state["workspaces"].setdefault(key, {}), save_state=lambda: None,
                              tasks_changed=lambda: None, settings={})
        panel = kanban.KanbanPanel(win)

        def titles():
            found, stack = [], [panel.columns]
            while stack:
                widget = stack.pop()
                if hasattr(widget, "task_id"):
                    found.append(widget.task_title)
                child = widget.get_first_child()
                while child is not None:
                    stack.append(child)
                    child = child.get_next_sibling()
            return found
        panel.refresh()
        self.assertEqual(titles(), ["first board"])
        current["ws"] = {"id": 2, "key": "k2"}
        panel.refresh()
        self.assertEqual(titles(), [])
        kanban.add(panel.info(), "second board")
        panel.changed()
        self.assertEqual(state["workspaces"]["k1"]["kanban"][0]["title"], "first board")
        self.assertEqual(titles(), ["second board"])


    def test_dropping_a_card_on_another_column_changes_its_status(self):
        """A card dragged onto In progress, then onto Done, takes each column's status and stays saved."""
        from types import SimpleNamespace

        from gi.repository import GLib

        from cmux_gtk import kanban
        state, saved = {"workspaces": {"k1": {}}}, []
        info = state["workspaces"]["k1"]
        task = kanban.add(info, "ship it")
        kanban.add(info, "already doing", "doing")
        win = SimpleNamespace(state=state, active_ws=lambda: {"id": 1, "key": "k1"}, workspace_title=lambda ws: "W",
                              workspace_info=lambda key: state["workspaces"].setdefault(key, {}),
                              save_state=lambda: saved.append(1), tasks_changed=lambda: None, settings={})
        panel = kanban.KanbanPanel(win)
        panel.refresh()
        self.assertTrue(panel.on_drop(None, task["id"], 0, 10_000, "doing"))
        self.assertEqual([t["title"] for t in kanban.column(info, "doing")], ["ship it", "already doing"])  # by creation time
        self.assertTrue(panel.on_drop(None, task["id"], 0, 0, "done"))
        self.assertEqual(kanban.find(info, task["id"])["column"], "done")
        self.assertFalse(panel.on_drop(None, "missing", 0, 0, "todo"))
        while GLib.MainContext.default().iteration(False):
            pass
        self.assertTrue(saved)

    def panel(self, view="columns"):
        from types import SimpleNamespace

        from cmux_gtk import kanban
        state, saved = {"workspaces": {"k1": {}}}, []
        win = SimpleNamespace(state=state, active_ws=lambda: {"id": 1, "key": "k1"}, workspace_title=lambda ws: "W",
                              workspace_info=lambda key: state["workspaces"].setdefault(key, {}),
                              save_state=lambda: saved.append(1), tasks_changed=lambda: None, settings={"tasks_view": view},
                              prompt=lambda *a: None)
        return kanban.KanbanPanel(win), state["workspaces"]["k1"], saved

    @staticmethod
    def walk(widget):
        stack = [widget]
        while stack:
            current = stack.pop()
            yield current
            child = current.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()

    def test_the_list_view_has_sections_filters_and_the_same_cards(self):
        from cmux_gtk import kanban
        panel, info, _saved = self.panel("list")
        a = kanban.add(info, "fix login")
        kanban.set_description(info, a["id"], "button\nnever answers")
        kanban.toggle_tag(info, a["id"], "bug")
        b = kanban.add(info, "ship docs", "doing")
        kanban.set_priority(info, b["id"], "high")
        kanban.add(info, "old thing", "done")
        panel.refresh()
        self.assertTrue(panel.filters.get_visible())

        def titles():
            return sorted(w.task_title for w in self.walk(panel.columns) if hasattr(w, "task_id"))
        self.assertEqual(titles(), ["fix login", "old thing", "ship docs"])
        labels = lambda: [w.get_label() for w in self.walk(panel.columns) if isinstance(w, panel.title.__class__) and w.get_label()]
        self.assertIn("button never answers", labels())  # a one-line preview of the description
        self.assertIn(f"{kanban.date_text(a)} {kanban.time_text(a)}", labels())
        def cards_of(col):
            section = next(w for w in self.walk(panel.columns) if isinstance(w, kanban.Gtk.Box) and f"kanban-{col}" in w.get_css_classes())
            return section.get_last_child()  # the section's card list, after its header
        self.assertEqual([cards_of(c).get_visible() for c in kanban.COLUMN_IDS], [True, True, False])  # Done starts folded
        panel.collapsed.clear()
        panel.on_filter()
        self.assertTrue(cards_of("done").get_visible())
        panel.search.set_text("LOGIN")
        panel.on_filter()
        self.assertEqual(titles(), ["fix login"])
        panel.search.set_text("#2")  # a card's number
        panel.on_filter()
        self.assertEqual(titles(), ["ship docs"])
        panel.search.set_text("")
        panel.tag_drop.set_selected(2)  # Bug
        self.assertEqual(titles(), ["fix login"])
        panel.tag_drop.set_selected(0)
        panel.prio_drop.set_selected(2)  # High
        self.assertEqual(titles(), ["ship docs"])
        panel.prio_drop.set_selected(0)
        panel.win.settings["tasks_view"] = "columns"
        panel.refresh()
        self.assertFalse(panel.filters.get_visible())
        self.assertEqual(titles(), ["fix login", "old thing", "ship docs"])  # filters apply to the list only

    def test_the_eye_opens_the_whole_card_and_waiting_cards_get_answer_buttons(self):
        from gi.repository import Gtk

        from cmux_gtk import kanban
        panel, info, saved = self.panel()
        task = kanban.add(info, "wait for QA")
        kanban.set_description(info, task["id"], "line one\nline two " + "long " * 80)
        kanban.toggle_tag(info, task["id"], "waiting")
        info["kanban"][0]["created_at"] = "2026-12-02T17:20:11-03:00"
        panel.refresh()
        self.assertEqual([w.get_tooltip_text() for w in self.walk(panel.columns) if isinstance(w, Gtk.MenuButton)].count("Show Task"), 1)
        popover = panel.details(task)  # the eye builds this on click; popping it up needs a real window
        self.assertTrue(popover.get_autohide())  # a click outside closes it
        texts = [w.get_label() for w in self.walk(popover) if isinstance(w, Gtk.Label)]
        self.assertIn("#1  wait for QA", texts)
        self.assertCountEqual([t for t in texts if t in ("02/12/2026", "17:20", "In progress", "To do")], ["02/12/2026", "17:20", "To do"])
        self.assertTrue(any(t.startswith("line one\nline two long") and not t.endswith("…") for t in texts))  # nothing cut off
        close = next(w for w in self.walk(popover) if isinstance(w, Gtk.Button) and w.get_tooltip_text() == "Close")
        close.emit("clicked")
        self.assertFalse(popover.get_visible())
        answers = [w for w in self.walk(panel.columns) if isinstance(w, Gtk.Button) and w.get_label() in ("✓ OK", "✗ Failed")]
        self.assertEqual(len(answers), 2)
        next(b for b in answers if b.get_label() == "✓ OK").emit("clicked")
        from gi.repository import GLib
        while GLib.MainContext.default().iteration(False):
            pass
        self.assertEqual((info["kanban"][0]["column"], info["kanban"][0]["result"], "tags" in info["kanban"][0]), ("done", "ok", False))
        self.assertTrue(saved)
        panel.refresh(force=True)
        resolved = f"Resolved {kanban.date_text(info['kanban'][0], 'resolved_at')} {kanban.time_text(info['kanban'][0], 'resolved_at')}"
        shown = [w.get_label() for w in self.walk(panel.columns) if isinstance(w, Gtk.Label)]
        self.assertIn(resolved, shown)  # the card shows when it was resolved, and when it was created
        self.assertIn("Created 02/12/2026 17:20", shown)
        details = [w.get_label() for w in self.walk(panel.details(info["kanban"][0])) if isinstance(w, Gtk.Label)]
        self.assertIn(resolved.removeprefix("Resolved "), details)
        self.assertEqual([w for w in self.walk(panel.columns) if isinstance(w, Gtk.Button) and w.get_label() in ("✓ OK", "✗ Failed")], [])

    def test_a_closed_card_shows_three_lines_of_its_description_and_the_eye_shows_all(self):
        from gi.repository import Gtk, Pango

        from cmux_gtk import kanban
        panel, info, _saved = self.panel()
        task = kanban.add(info, "long note")
        text = "\n".join(f"line {n} " + "word " * 30 for n in range(1, 9))  # Pango limits lines per paragraph, so breaks matter
        kanban.set_description(info, task["id"], text)
        panel.refresh()
        preview = next(w for w in self.walk(panel.columns) if isinstance(w, Gtk.Label) and w.get_lines() == 3)
        self.assertEqual(preview.get_ellipsize(), Pango.EllipsizeMode.END)
        one_line = Gtk.Label(label="x", css_classes=list(preview.get_css_classes())).measure(Gtk.Orientation.VERTICAL, 260)[1]
        self.assertLessEqual(preview.measure(Gtk.Orientation.VERTICAL, 260)[1], 3 * one_line)  # closed: three lines at most
        whole = [w for w in self.walk(panel.details(task)) if isinstance(w, Gtk.Label) and w.get_label() == task["description"]]
        self.assertEqual([w.get_lines() for w in whole], [-1])  # the eye: the text as written, no line limit

    def test_the_tasks_pin_locks_the_panels_width(self):
        from types import SimpleNamespace

        from gi.repository import Gtk

        from cmux_gtk.window import Window
        start, end = Gtk.Label(), Gtk.Label()
        paned = Gtk.Paned(start_child=start, end_child=end)
        mode = {"now": "kanban"}
        win = SimpleNamespace(settings={"tasks_pinned": False}, right_split=paned, right_mode=lambda: mode["now"])
        for name in ("right_locked", "apply_right_lock"):
            setattr(win, name, getattr(Window, name).__get__(win))
        handle = start.get_next_sibling()
        win.apply_right_lock()
        self.assertEqual((handle.get_can_target(), handle.get_focusable()), (True, True))
        win.settings["tasks_pinned"] = True
        win.apply_right_lock()
        self.assertEqual((handle.get_can_target(), handle.get_focusable()), (False, False))  # divider cannot be dragged
        mode["now"] = "dock"  # the lock is the Tasks panel's: other right-sidebar tabs resize as before
        win.apply_right_lock()
        self.assertEqual(handle.get_can_target(), True)

    def test_priority_is_set_cleared_and_validated(self):
        """A task's urgency level is saved, can be removed, and a hand-edited unknown level is dropped, not the task."""
        from cmux_gtk import kanban
        info = {}
        task = kanban.add(info, "fix prod")
        self.assertTrue(kanban.set_priority(info, task["id"], "urgent"))
        self.assertEqual(kanban.find(info, task["id"])["priority"], "urgent")
        self.assertFalse(kanban.set_priority(info, task["id"], "whenever"))
        self.assertFalse(kanban.set_priority(info, "missing", "low"))
        self.assertTrue(kanban.set_priority(info, task["id"], None))
        self.assertNotIn("priority", kanban.find(info, task["id"]))
        info["kanban"][0]["priority"] = "asap"
        self.assertEqual(kanban.tasks(info), [task])  # still the same card, minus the bad level
        self.assertNotIn("priority", task)

    def test_tags_toggle_keep_order_and_drop_unknown(self):
        """Feature/Bug/Idea tags toggle on and off in a fixed order; unknown or duplicate tags from a hand edit are dropped."""
        from cmux_gtk import kanban
        info = {}
        task = kanban.add(info, "crash on save")
        self.assertTrue(kanban.toggle_tag(info, task["id"], "idea"))
        self.assertTrue(kanban.toggle_tag(info, task["id"], "bug"))
        self.assertEqual(kanban.find(info, task["id"])["tags"], ["bug", "idea"])
        self.assertFalse(kanban.toggle_tag(info, task["id"], "chore"))
        self.assertTrue(kanban.toggle_tag(info, task["id"], "bug"))
        self.assertTrue(kanban.toggle_tag(info, task["id"], "idea"))
        self.assertNotIn("tags", kanban.find(info, task["id"]))
        info["kanban"][0]["tags"] = ["idea", "x", "feature", "idea"]
        self.assertEqual(kanban.tasks(info)[0]["tags"], ["feature", "idea"])
        info["kanban"][0]["tags"] = "bug"
        self.assertNotIn("tags", kanban.tasks(info)[0])
        self.assertTrue(kanban.toggle_tag(info, task["id"], "doubt"))
        self.assertEqual(kanban.find(info, task["id"])["tags"], ["doubt"])

    def test_description_is_set_cleared_and_validated(self):
        """A task's plain-text description is trimmed, cleared by blank text, and dropped when a hand edit breaks it."""
        from cmux_gtk import kanban
        info = {}
        task = kanban.add(info, "refactor")
        self.assertTrue(kanban.set_description(info, task["id"], "  line one\nline two  "))
        self.assertEqual(kanban.find(info, task["id"])["description"], "line one\nline two")
        self.assertTrue(kanban.set_description(info, task["id"], "   "))
        self.assertNotIn("description", kanban.find(info, task["id"]))
        self.assertFalse(kanban.set_description(info, "missing", "x"))
        info["kanban"][0]["description"] = 42
        self.assertNotIn("description", kanban.tasks(info)[0])

class StateSafetyTest(unittest.TestCase):
    """The state file holds boards people rely on: an unreadable file is kept aside, and a window never undoes what the
    CLI or an agent wrote. Everything here runs on temporary files."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cmux-gtk-state-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "main.json")

    def backups(self):
        return sorted(n for n in os.listdir(self.dir) if ".corrupt-" in n)

    def test_an_unreadable_file_is_copied_aside_before_it_is_replaced(self):
        from cmux_gtk.store import JsonFile
        broken = '{"workspaces": {"k": {"kanban": [ {"id": "a", "title": "precious"'
        for content in (broken, "[1, 2]", ""):
            for n in self.backups():
                os.remove(os.path.join(self.dir, n))
            with open(self.path, "w") as f:
                f.write(content)
            with unittest.mock.patch("builtins.print"):
                JsonFile(self.path, {"workspaces": {}}).save()
            self.assertEqual([open(os.path.join(self.dir, n)).read() for n in self.backups()], [content], content)
            self.assertEqual(json.load(open(self.path)), {"workspaces": {}})

    def test_a_readable_file_leaves_no_backup_and_two_breakages_keep_two_copies(self):
        from cmux_gtk.store import JsonFile
        state = JsonFile(self.path, {"workspaces": {}})
        state.save()
        state.save()
        self.assertEqual(self.backups(), [])
        for text in ("{broken one", "{broken two"):
            with open(self.path, "w") as f:
                f.write(text)
            with unittest.mock.patch("builtins.print"):
                state.save()
        self.assertEqual(sorted(open(os.path.join(self.dir, n)).read() for n in self.backups()), ["{broken one", "{broken two"])

    def test_the_cli_lock_and_the_window_share_one_lock_file(self):
        from cmux_gtk import store
        with store.locked(self.path):
            self.assertTrue(os.path.exists(self.path + ".lock"))

    def merged(self, mine, base, disk):
        from cmux_gtk.store import merge_disk
        changed = merge_disk(mine, base, disk)
        return changed, mine, base

    def test_what_someone_else_wrote_is_taken_where_this_window_changed_nothing(self):
        board = [{"id": "a", "title": "one", "column": "todo"}]
        added = board + [{"id": "b", "title": "agent card", "column": "todo"}]
        mine = {"k": {"kanban": board, "color": "#111"}}
        base = {"k": {"kanban": board, "color": "#111"}}
        disk = {"k": {"kanban": added, "color": "#111", "root": "/work"}, "new": {"kanban": added}}
        changed, mine, base = self.merged(mine, base, disk)
        self.assertTrue(changed)
        self.assertEqual(mine["k"]["kanban"], added)  # the agent's card survives this window's save
        self.assertEqual(mine["k"]["root"], "/work")  # a field this window never knew
        self.assertEqual(mine["new"]["kanban"], added)  # a record only the disk has
        self.assertEqual(base["k"]["kanban"], added)  # now part of what this window knows

    def test_a_change_made_in_this_window_wins_and_other_boards_are_still_merged(self):
        old = [{"id": "a", "title": "one", "column": "todo"}]
        moved = [{"id": "a", "title": "one", "column": "doing"}]
        theirs = [{"id": "a", "title": "one", "column": "done"}]
        mine = {"k": {"kanban": moved}, "other": {"kanban": old}}
        base = {"k": {"kanban": old}, "other": {"kanban": old}}
        disk = {"k": {"kanban": theirs}, "other": {"kanban": old + [{"id": "z", "title": "z", "column": "todo"}]}}
        _changed, mine, _base = self.merged(mine, base, disk)
        self.assertEqual(mine["k"]["kanban"], moved)  # both edited the same board: the window's own edit is kept
        self.assertEqual(len(mine["other"]["kanban"]), 2)

    def test_a_field_removed_on_disk_is_removed_here_only_when_unchanged_here(self):
        mine = {"k": {"kanban": [1], "pinned": True}}
        base = {"k": {"kanban": [1], "pinned": True}}
        changed, mine, _base = self.merged(mine, base, {"k": {"kanban": [1]}})
        self.assertTrue(changed)
        self.assertNotIn("pinned", mine["k"])

    def test_merging_ignores_a_malformed_disk_and_never_raises(self):
        for disk in (None, [], {"k": "text"}, {"k": None}):
            mine, base = {"k": {"kanban": [1]}}, {"k": {"kanban": [1]}}
            from cmux_gtk.store import merge_disk
            self.assertFalse(merge_disk(mine, base, disk))
            self.assertEqual(mine, {"k": {"kanban": [1]}})

    def test_a_card_moved_in_the_window_and_a_card_added_by_an_agent_to_the_same_board_both_survive(self):
        old = [{"id": "a", "title": "one", "column": "todo"}, {"id": "gone", "title": "x", "column": "todo"}]
        mine = {"k": {"kanban": [{"id": "a", "title": "one", "column": "doing"}, {"id": "gone", "title": "x", "column": "todo"}]}}
        base = {"k": {"kanban": old}}
        agent = [{"id": "gone", "title": "x", "column": "done"}, {"id": "a", "title": "one", "column": "todo"},
                 {"id": "b", "title": "agent card", "column": "todo"}]
        _changed, mine, _base = self.merged(mine, base, {"k": {"kanban": agent}})
        cards = {c["id"]: c for c in mine["k"]["kanban"]}
        self.assertEqual(cards["a"]["column"], "doing")  # moved here: this window's version
        self.assertEqual(cards["gone"]["column"], "done")  # moved only by the agent: the agent's version
        self.assertIn("b", cards)  # added by the agent
        self.assertEqual(len(cards), 3)

    def test_a_card_deleted_here_is_not_brought_back_and_one_deleted_elsewhere_goes(self):
        card = lambda i: {"id": i, "title": i, "column": "todo"}
        mine = {"k": {"kanban": [card("keep"), card("theirs-deleted")]}}  # "mine-deleted" was removed in this window
        base = {"k": {"kanban": [card("keep"), card("mine-deleted"), card("theirs-deleted")]}}
        disk = {"k": {"kanban": [card("keep"), card("mine-deleted")]}}
        _changed, mine, _base = self.merged(mine, base, disk)
        self.assertEqual([c["id"] for c in mine["k"]["kanban"]], ["keep"])

    def test_random_interleavings_of_window_and_cli_never_lose_a_card(self):
        import random
        from types import SimpleNamespace

        from cmux_gtk import kanban, store
        from cmux_gtk.window import Window
        for seed in range(25):
            rng = random.Random(seed)
            for n in self.backups():
                os.remove(os.path.join(self.dir, n))
            with open(self.path, "w") as f:
                json.dump({"workspaces": {"k": {"kanban": []}}}, f)
            win = SimpleNamespace(state=store.JsonFile(self.path, {"workspaces": {}}), tasks_changed=lambda: None, closed=False)
            win.state_base = json.loads(json.dumps(win.state["workspaces"]))
            win.sync_from_disk = Window.sync_from_disk.__get__(win)
            added, deleted = set(), set()
            for step in range(60):
                op = rng.choice(["cli_add", "cli_move", "cli_delete", "win_add", "win_move", "win_delete", "win_save", "win_sync"])
                if op.startswith("cli"):
                    with store.locked(self.path):
                        cli = store.JsonFile(self.path, {"workspaces": {}})
                        info = cli["workspaces"]["k"]
                        if op == "cli_add":
                            added.add(kanban.add(info, f"cli{step}", "todo")["id"])
                        elif kanban.tasks(info):
                            card = rng.choice(kanban.tasks(info))
                            if op == "cli_move":
                                kanban.move(info, card["id"], rng.choice(kanban.COLUMN_IDS))
                            else:
                                deleted.add(card["id"])
                                kanban.delete(info, card["id"])
                        cli.save()
                elif op.startswith("win"):
                    info = win.state["workspaces"]["k"]
                    if op == "win_add":
                        added.add(kanban.add(info, f"win{step}", "todo")["id"])
                        Window.save_state(win)
                    elif op in ("win_move", "win_delete") and kanban.tasks(info):
                        card = rng.choice(kanban.tasks(info))
                        if op == "win_move":
                            kanban.move(info, card["id"], rng.choice(kanban.COLUMN_IDS))
                        else:
                            deleted.add(card["id"])
                            kanban.delete(info, card["id"])
                        Window.save_state(win)
                    elif op == "win_save":
                        Window.save_state(win)
                    else:
                        win.sync_from_disk()
                json.load(open(self.path))  # the file is valid JSON after every single step
            Window.save_state(win)
            on_disk = {c["id"] for c in json.load(open(self.path))["workspaces"]["k"]["kanban"]}
            self.assertEqual((seed, sorted((added - deleted) - on_disk)), (seed, []), "a card that was never deleted is gone")
            self.assertFalse(self.backups())

    def test_the_window_save_keeps_a_card_the_cli_wrote_after_the_window_last_looked(self):
        from types import SimpleNamespace

        from cmux_gtk import kanban, store
        from cmux_gtk.window import Window
        with open(self.path, "w") as f:
            json.dump({"workspaces": {"k": {"kanban": []}}}, f)
        with unittest.mock.patch.object(store.GLib, "get_user_state_dir", return_value=self.dir):
            window_state = store.JsonFile(self.path, {"workspaces": {}})
            win = SimpleNamespace(state=window_state, state_base=json.loads(json.dumps(window_state["workspaces"])),
                                  tasks_changed=lambda: None, closed=False)
            win.sync_from_disk = Window.sync_from_disk.__get__(win)
            cli_state = store.JsonFile(self.path, {"workspaces": {}})  # `cmux-gtk tasks add` in another process
            kanban.add(cli_state["workspaces"]["k"], "added by an agent", "todo")
            cli_state.save()
            Window.save_state(win)  # any save of the window, before its file monitor reacted
        self.assertEqual([t["title"] for t in json.load(open(self.path))["workspaces"]["k"]["kanban"]], ["added by an agent"])


class RecoverBoardTest(unittest.TestCase):
    def win(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        cards = lambda n: [{"id": f"o{i}", "title": f"old {i}", "column": "todo", "number": i + 1} for i in range(n)]
        live = {"id": 1, "key": "k-live", "name": "Live", "screens": []}
        state = {"workspaces": {"k-live": {"kanban": [{"id": "m", "title": "mine", "column": "todo", "number": 1}]},
                                "k-gone": {"kanban": cards(2)}, "k-empty": {"color": "#fff"}}}
        win = SimpleNamespace(state=state, tree={"workspaces": [live]}, toasts=[], saved=[], changed=[])
        win.toast, win.save_state, win.tasks_changed = win.toasts.append, lambda: win.saved.append(1), lambda: win.changed.append(1)
        win.active_ws = lambda: live
        win.workspace_title = lambda ws: ws["name"]
        win.workspace_info = lambda key: state["workspaces"].setdefault(key, {})
        return win

    def test_only_boards_with_cards_of_missing_workspaces_are_offered(self):
        from cmux_gtk import history
        self.assertEqual(history.orphan_boards(self.win()), [("k-gone", 2)])

    def test_recovering_adds_a_copy_saves_and_redraws_and_keeps_the_orphan(self):
        import copy

        from cmux_gtk import history
        win = self.win()
        before = copy.deepcopy(win.state["workspaces"]["k-gone"])
        history.recover_board(win, "k-gone")
        self.assertEqual([t["title"] for t in win.state["workspaces"]["k-live"]["kanban"]], ["mine", "old 0", "old 1"])
        self.assertEqual((len(win.saved), len(win.changed)), (1, 1))
        self.assertEqual(win.state["workspaces"]["k-gone"], before)
        self.assertIn("2 tasks", win.toasts[-1])

    def test_without_an_open_workspace_nothing_changes(self):
        from cmux_gtk import history
        win = self.win()
        win.active_ws = lambda: None
        history.recover_board(win, "k-gone")
        self.assertEqual(win.saved, [])
        self.assertEqual(len(win.state["workspaces"]["k-live"]["kanban"]), 1)

    def test_every_action_has_a_handler(self):
        from cmux_gtk.actions import ACTIONS
        from cmux_gtk.window import Window
        family = re.compile(r"(workspace|tab)-\d|(focus|resize)-(left|right|up|down)")  # dispatched by run_action itself
        missing = [n for n, _l, _a in ACTIONS if not family.fullmatch(n) and not hasattr(Window, "act_" + n.replace("-", "_"))]
        self.assertEqual(missing, [])


class ServerScopeTest(unittest.TestCase):
    """The server must not share the app's systemd scope, where one terminal out of memory ends everything."""

    class Launcher:
        def __init__(self, ok):
            self.argvs, self.ok = [], ok

        def spawnv(self, argv):
            self.argvs.append(argv)
            launcher = self

            class Process:
                def wait_async(self, _cancel, done):
                    done(self, None)

                def wait_finish(self, _result):
                    pass

                def get_successful(self):
                    return launcher.ok
            return Process()

    def spawn(self, ok):
        from unittest import mock

        from cmux_gtk import app
        launcher = self.Launcher(ok)
        with mock.patch.object(app.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(app.os.path, "isdir", return_value=True), mock.patch.object(app, "reachable", return_value=False):
            app.spawn_server(launcher, ["cmux-tui", "server"], "/nowhere.sock")
        return launcher.argvs

    def test_server_gets_its_own_scope(self):
        argvs = self.spawn(ok=True)
        self.assertEqual(len(argvs), 1)
        self.assertIn("--property=OOMPolicy=continue", argvs[0])
        self.assertEqual(argvs[0][-3:], ["--", "cmux-tui", "server"])

    def test_server_still_starts_when_the_scope_is_refused(self):
        self.assertEqual(self.spawn(ok=False)[-1], ["cmux-tui", "server"])


class PopoverAnchorTest(unittest.TestCase):
    """A tab or card rebuilt while its popover is open was finalized with the popover still parented to it."""

    def test_the_popover_is_unparented_when_its_anchor_goes(self):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Gtk

        from cmux_gtk.panes import open_on
        if not Gtk.init_check():
            self.skipTest("needs a display")
        window, anchor, popover = Gtk.Window(), Gtk.Button(), Gtk.Popover()
        self.addCleanup(window.destroy)
        window.set_child(anchor)
        window.realize()  # never shown; in the app the anchor is on screen, so realized
        anchor.realize()
        open_on(popover, anchor)
        self.assertIs(popover.get_parent(), anchor)
        window.set_child(None)
        self.assertIsNone(popover.get_parent())


class CopyMenuTest(unittest.TestCase):
    """The Copy button of a pane: one row per thing to copy, and a click copies exactly that."""

    def test_a_row_copies_its_whole_value(self):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from types import SimpleNamespace

        from gi.repository import Gtk

        from cmux_gtk.window import Window
        if not Gtk.init_check():
            self.skipTest("needs a display")
        host, anchor, copied = Gtk.Window(), Gtk.Button(), []
        self.addCleanup(host.destroy)
        host.set_child(anchor)
        command = "python3 -m http.server 8765 --bind 127.0.0.1 -d /a/very/long/folder/name/that/the/screen/cuts/site"
        fake = SimpleNamespace(pane_data=lambda _pane: {"tabs": [{"kind": "pty", "surface": 1}], "active_tab": 0},
                               copy_choices=lambda _tab: [("inline", command)], toast=self.fail,
                               put_on_clipboard=lambda value, what: copied.append((what, value)))
        Window.copy_menu(fake, 7, anchor)
        popover = next(w for w in self.children(anchor) if isinstance(w, Gtk.Popover))
        self.addCleanup(popover.unparent)
        next(w for w in self.children(popover) if isinstance(w, Gtk.Button)).emit("clicked")
        self.assertEqual(copied, [("inline", command)])

    def children(self, widget):
        child = widget.get_first_child()
        while child is not None:
            yield child
            yield from self.children(child)
            child = child.get_next_sibling()


class TitleChangeTest(unittest.TestCase):
    """A working agent renames its terminal many times a second: that must not rebuild the panes or the Feed."""

    def test_a_new_title_redraws_titles_and_nothing_else(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        labels, drawn, mode = {}, [], ["files"]
        button = SimpleNamespace(retitle=lambda title: labels.update({1: title}))
        tree = {"workspaces": [{"id": 1, "screens": [{"panes": [{"tabs": [{"surface": 1}]}]}]}]}
        fake = SimpleNamespace(
            tree=tree, closed=False, titles={}, titles_queued=False, connected=lambda: True,
            main=SimpleNamespace(views={7: SimpleNamespace(buttons={1: button})}), dock=SimpleNamespace(views={}),
            tab_title=lambda tab: fake.titles[tab["surface"]], render_sidebar=lambda: drawn.append("sidebar"),
            right_mode=lambda: mode[0], on_right_mode=lambda: drawn.append(mode[0]), queue_render=lambda: self.fail("full redraw"))
        fake._titles_idle = lambda: Window._titles_idle(fake)
        fake.queue_titles = lambda: Window.queue_titles(fake)
        with unittest.mock.patch.object(GLib, "idle_add") as idle:
            Window.on_event(fake, {"event": "title-changed", "surface": 1, "title": "first"})
            Window.on_event(fake, {"event": "title-changed", "surface": 1, "title": "second"})
        self.assertEqual(idle.call_count, 1)  # a burst costs one redraw
        idle.call_args.args[0]()
        self.assertEqual(labels, {1: "second"})
        self.assertEqual(drawn, ["sidebar", "files"])
        self.assertFalse(fake.titles_queued)
        mode[0], drawn[:] = "feed", []
        Window._titles_idle(fake)
        self.assertEqual(drawn, ["sidebar"])  # the Feed is not rebuilt, so what is typed in a request stays


class PortScanTest(unittest.TestCase):
    """Finding which workspace owns a listening port reads all of /proc: never on the UI thread."""

    def test_ports_are_found_off_the_ui_thread(self):
        import threading
        from types import SimpleNamespace

        from cmux_gtk import metadata
        redraws, posted, done, scanned_on = [], [], threading.Event(), []
        tree = {"workspaces": [{"id": 3, "screens": [{"panes": [{"tabs": [{"surface": 1}]}]}]}]}
        win = SimpleNamespace(tree=tree, closed=False, queue_sidebar=lambda: redraws.append(1))
        meta = SimpleNamespace(win=win, pid={1: 100}, ports={})
        meta.scan_ports = lambda *a: metadata.Metadata.scan_ports(meta, *a)
        meta.on_ports = lambda ports: metadata.Metadata.on_ports(meta, ports)
        reply = {"ok": True, "data": {"stdout": 'LISTEN 0 512 127.0.0.1:3000 0.0.0.0:* users:(("node",pid=101,fd=22))'}}
        children = lambda: scanned_on.append(threading.current_thread()) or {100: [101]}
        with unittest.mock.patch.object(metadata, "process_children", children), \
                unittest.mock.patch.object(GLib, "idle_add", lambda *call: (posted.append(call), done.set())):
            metadata.Metadata.on_listeners(meta, reply)
            self.assertTrue(done.wait(5))
        self.assertIsNot(scanned_on[0], threading.main_thread())
        self.assertEqual(redraws, [])  # nothing is touched until the main loop runs the result
        posted[0][0](*posted[0][1:])
        self.assertEqual(meta.ports, {3: [3000]})
        self.assertEqual(redraws, [1])


class FeedKeepsInputTest(unittest.TestCase):
    """The Feed is redrawn by many events: what you typed or ticked in a pending request must survive that."""

    def test_a_pending_request_keeps_its_widgets(self):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from types import SimpleNamespace

        from gi.repository import Gtk

        from cmux_gtk.feed import FeedPanel
        if not Gtk.init_check():
            self.skipTest("needs a display")

        def plan(rid):
            return {"id": rid, "request": {"payload": {"tool_name": "ExitPlanMode", "tool_input": {"plan": "p"}}}}
        feed = SimpleNamespace(requests={"a": plan("a")})
        app = SimpleNamespace(feed=feed, windows=list)
        panel = FeedPanel(SimpleNamespace(app=app, tree={"workspaces": []}, notifications=SimpleNamespace(items=[])))
        panel.refresh()
        entry = next(w for w in self.widgets(panel.list) if isinstance(w, Gtk.Entry))
        entry.set_text("use the other file")
        row, moves = panel.request_rows["a"], []
        row.connect("notify::parent", lambda *_: moves.append(1))
        feed.requests["b"] = plan("b")
        panel.refresh()
        self.assertEqual(entry.get_text(), "use the other file")
        self.assertEqual(moves, [])  # never taken out of the list, so the cursor stays in the entry
        self.assertEqual([row.get_index() for row in panel.request_rows.values()], [0, 1])
        del feed.requests["a"]  # answered
        panel.refresh()
        self.assertEqual(list(panel.request_rows), ["b"])
        self.assertIsNone(row.get_parent())

    def widgets(self, widget):
        child = widget.get_first_child()
        while child is not None:
            yield child
            yield from self.widgets(child)
            child = child.get_next_sibling()


class BrowserHelpersTest(unittest.TestCase):
    def test_popups_only_open_web_pages(self):
        from cmux_gtk import browser
        for ok in ("https://a.test/x", "http://localhost:3000", "about:blank", "HTTPS://A.TEST"):
            self.assertTrue(browser.popup_allowed(ok), ok)
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,x", "ssh://h", "", None, "view-source:https://a.test"):
            self.assertFalse(browser.popup_allowed(bad), bad)

    def test_download_names_never_overwrite_and_never_leave_the_folder(self):
        from cmux_gtk import browser
        taken = {"/d/a.txt", "/d/a (1).txt"}
        self.assertEqual(browser.download_path("/d", "a.txt", taken.__contains__), "/d/a (2).txt")
        self.assertEqual(browser.download_path("/d", "b.txt", taken.__contains__), "/d/b.txt")
        self.assertEqual(browser.download_path("/d", "../../etc/passwd", taken.__contains__), "/d/passwd")
        self.assertEqual(browser.download_path("/d", "", taken.__contains__), "/d/download")
        self.assertEqual(browser.download_path("/d", "..", taken.__contains__), "/d/download")
        self.assertEqual(browser.download_path("/d", "archive.tar.gz", {"/d/archive.tar.gz"}.__contains__), "/d/archive.tar (1).gz")

    def test_the_error_page_escapes_everything_and_offers_a_retry_only_for_web_addresses(self):
        from cmux_gtk import browser
        page = browser.error_page('https://x.test/?q=<script>alert(1)</script>', "Could not connect <b>now</b>")
        self.assertNotIn("<script>", page)
        self.assertNotIn("<b>now", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("Try again", page)
        self.assertNotIn("Try again", browser.error_page("file:///etc/passwd", "no"))
        self.assertIn("Continue anyway", browser.error_page("https://localhost:8443/", "bad certificate", can_continue=True))
        self.assertNotIn("Continue anyway", browser.error_page("https://localhost:8443/", "bad certificate"))

    def test_only_local_hosts_may_be_continued_past_a_certificate_error(self):
        from cmux_gtk import browser
        for ok in ("https://localhost:8443/a", "https://127.0.0.1/", "https://[::1]:9/"):
            self.assertTrue(browser.may_continue_past_tls(ok), ok)
        for bad in ("https://example.com/", "https://localhost.evil.test/", "https://127.0.0.1.evil.test/", "", None):
            self.assertFalse(browser.may_continue_past_tls(bad), bad)

    def test_tls_problems_are_described_in_words(self):
        from cmux_gtk import browser
        self.assertEqual(browser.tls_reason(["no-flags", "unknown-ca", "expired"]),
                         "The site's security certificate is not trusted: the issuer is not known, it has expired.")
        self.assertEqual(browser.tls_reason(["no-flags"]), "The site's security certificate is not trusted.")
        self.assertIn("mystery", browser.tls_reason(["mystery"]))  # a flag from a newer GLib is shown, not hidden

    def test_cancelled_and_policy_failures_do_not_get_an_error_page(self):
        import gi
        gi.require_version("WebKit", "6.0")
        from gi.repository import GLib, WebKit

        from cmux_gtk import browser
        make = lambda quark, code: GLib.Error.new_literal(quark, "m", int(code))
        self.assertTrue(browser.ignorable_failure(make(WebKit.NetworkError.quark(), WebKit.NetworkError.CANCELLED)))
        self.assertTrue(browser.ignorable_failure(make(WebKit.PolicyError.quark(), WebKit.PolicyError.FRAME_LOAD_INTERRUPTED_BY_POLICY_CHANGE)))
        self.assertFalse(browser.ignorable_failure(make(WebKit.NetworkError.quark(), WebKit.NetworkError.FAILED)))

    def test_permission_prompts_name_the_site_and_the_thing_asked_for(self):
        from cmux_gtk import browser
        self.assertEqual(browser.permission_text("GeolocationPermissionRequest", "https://maps.test"), "maps.test wants to know your location.")
        self.assertIn("camera", browser.permission_text("UserMediaPermissionRequest", "https://meet.test", video=True))
        self.assertIn("microphone", browser.permission_text("UserMediaPermissionRequest", "https://meet.test", audio=True))
        self.assertIsNone(browser.permission_text("PointerLockPermissionRequest", "https://g.test"))  # not asked about: denied

    def test_mobile_mode_sets_a_phone_user_agent_and_a_narrow_view_and_off_restores_both(self):
        from cmux_gtk import browser
        agent, width = browser.device_profile(True)
        self.assertIn("Mobile", agent)
        self.assertLessEqual(width, 430)
        self.assertEqual(browser.device_profile(False), (None, -1))

    def test_cookie_import_can_be_limited_to_a_domain(self):
        from cmux_gtk import browser
        cookies = [(".example.com", "a", "1", "/", 10, True, False, 0), ("www.other.test", "b", "2", "/", 10, False, False, 0),
                   ("example.com", "c", "3", "/", 10, False, False, 0)]
        self.assertEqual([c[1] for c in browser.filter_cookies(cookies, "example.com")], ["a", "c"])
        self.assertEqual(len(browser.filter_cookies(cookies, "")), 3)
        self.assertEqual(len(browser.filter_cookies(cookies, "  ")), 3)
        self.assertEqual(browser.filter_cookies(cookies, "nomatch"), [])

    def encrypt(self, key, plain):
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        padder = padding.PKCS7(128).padder()
        data = padder.update(plain) + padder.finalize()
        encryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).encryptor()
        return encryptor.update(data) + encryptor.finalize()

    def test_chromium_values_decrypt_with_v10_and_v11_keys_and_the_v24_host_hash(self):
        import hashlib

        from cmux_gtk import browser
        k10, k11 = browser.derive_key("peanuts"), browser.derive_key("from-keyring")
        keys = {b"v10": k10, b"v11": k11}
        self.assertEqual(browser.decrypt_cookie(b"v10" + self.encrypt(k10, b"secret"), keys, ".a.test", 20), "secret")
        self.assertEqual(browser.decrypt_cookie(b"v11" + self.encrypt(k11, "pässword".encode()), keys, ".a.test", 20), "pässword")
        hashed = hashlib.sha256(b".a.test").digest() + b"value"
        self.assertEqual(browser.decrypt_cookie(b"v10" + self.encrypt(k10, hashed), keys, ".a.test", 24), "value")
        self.assertIsNone(browser.decrypt_cookie(b"v10" + self.encrypt(k10, hashed), keys, ".other.test", 24))  # host mismatch
        self.assertIsNone(browser.decrypt_cookie(b"v10" + self.encrypt(k11, b"x"), keys, ".a.test", 20))  # wrong key
        self.assertIsNone(browser.decrypt_cookie(b"v99" + b"x" * 16, keys, ".a.test", 20))  # unknown scheme
        self.assertIsNone(browser.decrypt_cookie(b"v10" + b"short", keys, ".a.test", 20))  # damaged


class ClosedWorkspaceTest(unittest.TestCase):
    """Closing a workspace must not lose what it holds: its Tasks board and settings come back with Reopen Closed Workspace."""

    BOARD = [{"id": "a1", "number": 1, "title": "one", "column": "todo", "tags": ["bug"]},
             {"id": "b2", "number": 2, "title": "two", "column": "done"}]
    WS = {"id": 5, "key": "old", "name": "API NF", "screens": []}
    CREATED = {"ok": True, "data": {"key": "new", "index": 2, "workspace": 9}}

    def win(self, create_reply=None):
        """A window stand-in whose create-workspace call answers with `create_reply` (None: never answers)."""
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        sent, toasts = [], []
        state = {"workspaces": {"old": {"kanban": self.BOARD, "checklist": ["x"], "color": "#f76b15", "pinned": True,
                                        "description": "notes"}}}

        def call(cmd, cb=None, **params):
            sent.append((cmd, params))
            if cmd == "create-workspace" and cb and create_reply is not None:
                cb(create_reply)
        request = lambda op, cb=None, **p: cb({"ok": True, "result": []}) if op == "terminal.list" else None  # nothing still runs
        win = SimpleNamespace(state=state, sent=sent, toasts=toasts, ctl=SimpleNamespace(call=call, request=request),
                              toast=toasts.append, save_state=lambda: None, target_pane=lambda: 1, refresh=lambda: None, surfaces={},
                              workspace_title=lambda ws: ws["name"], meta=SimpleNamespace(summary=lambda ws: ("/home/me",)),
                              tree={"workspaces": []}, swept=[], sweep=lambda ids, label=None: win.swept.append((list(ids), label)))
        win.workspace_info = Window.workspace_info.__get__(win)
        win.workspace_terminals = Window.workspace_terminals.__get__(win)
        return win

    def test_reopen_brings_back_the_board_and_settings_without_touching_the_old_record(self):
        from cmux_gtk import history
        win = self.win(self.CREATED)
        history.remember_workspace(win, self.WS)
        history.reopen(win, ("workspace",))
        new = win.state["workspaces"]["new"]
        self.assertEqual(new["kanban"], self.BOARD)
        self.assertEqual((new["checklist"], new["color"], new["pinned"], new["description"]), (["x"], "#f76b15", True, "notes"))
        self.assertIsNot(new["kanban"], win.state["workspaces"]["old"]["kanban"])  # a copy: editing one never edits the other
        self.assertEqual(win.state["workspaces"]["old"]["kanban"], self.BOARD)  # nothing is deleted

    def test_reopen_without_a_saved_record_still_restores_color_and_description(self):
        from cmux_gtk import history
        win = self.win(self.CREATED)
        win.state["closed"] = [{"kind": "workspace", "name": "Old", "cwd": None, "color": "#112233", "description": "d", "time": 1}]
        history.reopen(win, ("workspace",))
        self.assertEqual((win.state["workspaces"]["new"]["color"], win.state["workspaces"]["new"]["description"]), ("#112233", "d"))

    def test_a_failed_reopen_keeps_the_closed_entry(self):
        from cmux_gtk import history
        win = self.win({"ok": False, "error": "no room"})
        history.remember_workspace(win, self.WS)
        history.reopen(win, ("workspace",))
        self.assertEqual(win.toasts, ["no room"])
        self.assertEqual([e["kind"] for e in win.state["closed"]], ["workspace"])  # can be tried again

    def test_closing_tabs_never_pushes_a_closed_workspace_out_of_the_list(self):
        from cmux_gtk import history
        win = self.win()
        history.remember_workspace(win, self.WS)
        for n in range(history.LIMIT + 10):
            history.push(win, {"kind": "terminal", "title": f"t{n}", "name": None, "cwd": None})
        kinds = [e["kind"] for e in win.state["closed"]]
        self.assertEqual(kinds.count("workspace"), 1)
        self.assertEqual(kinds.count("terminal"), history.LIMIT)

    def test_a_burst_of_url_changes_writes_the_state_once_and_closing_flushes_it(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        saves, timers = [], []
        win = SimpleNamespace(state_save_pending=0, save_state=lambda: saves.append(1))
        win.flush_state = Window.flush_state.__get__(win)
        with unittest.mock.patch("cmux_gtk.window.GLib.timeout_add", lambda ms, fn: timers.append(fn) or len(timers)), \
                unittest.mock.patch("cmux_gtk.window.GLib.source_remove") as remove:
            for _ in range(5):  # redirects and single-page apps change the URL in bursts
                Window.save_state_soon(win)
            self.assertEqual((len(timers), saves), (1, []))  # one timer, nothing written yet
            timers[0]()  # GLib calls the bound method with no argument
            self.assertEqual(saves, [1])
            Window.save_state_soon(win)  # a new burst after the write starts a new timer
            self.assertEqual(len(timers), 2)
            Window.flush_pending_state(win)  # closing the window: nothing may stay unwritten
            self.assertEqual((saves, win.state_save_pending), ([1, 1], 0))
            remove.assert_called_once()

    PTY = {"surface": 1, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
    FULL = {**WS, "screens": [{"panes": [{"id": 3, "tabs": [PTY, {**PTY, "surface": 2, "terminal_id": "t2", "terminal_resource_id": "term_2"},
                                                            {"surface": 3, "kind": "browser"}]}]}]}

    def test_the_close_dialog_says_what_ends_and_what_is_kept(self):
        from cmux_gtk import history
        win = self.win()
        win.settings = {"keep_terminals_on_workspace_close": False}
        note = history.close_note(win, self.FULL)
        self.assertIn("2 terminals will end", note)
        self.assertIn("2 tasks", note)
        self.assertIn("Reopen Closed Workspace", note)

    def test_the_close_dialog_says_terminals_keep_running_when_the_setting_is_on(self):
        from cmux_gtk import history
        win = self.win()
        win.settings = {"keep_terminals_on_workspace_close": True}
        note = history.close_note(win, self.FULL)
        self.assertIn("2 terminals keep running", note)
        self.assertNotIn("will end", note)

    def closing(self, keeps):
        from cmux_gtk.window import Window
        win = self.win()
        win.settings = {"keep_terminals_on_workspace_close": keeps}
        requests = []
        win.ctl.request = lambda op, cb=None, **p: requests.append((op, p))
        win.tab_pinned = lambda tab: False
        win.ws_by_id = lambda ident: self.FULL
        Window.close_workspace(win, 5)
        return win, requests

    def test_closing_a_workspace_keeps_its_terminals_running_by_default(self):
        win, requests = self.closing(True)
        self.assertEqual(requests, [])  # no terminal.close: nothing the person had running is ended
        self.assertIn(("close-workspace", {"workspace": 5}), win.sent)
        self.assertEqual([e["kind"] for e in win.state["closed"]], ["workspace"])

    def test_with_the_setting_off_closing_ends_the_terminals_as_on_the_mac(self):
        _win, requests = self.closing(False)
        self.assertEqual(sorted(p["terminal"] for _op, p in requests), ["term_1", "term_2"])

    def test_the_setting_exists_and_defaults_to_ending_the_terminals(self):
        """Terminals left running unseen were using gigabytes of memory; keeping them is now the opt-in."""
        from cmux_gtk.store import SETTINGS_DEFAULTS
        self.assertIs(SETTINGS_DEFAULTS["keep_terminals_on_workspace_close"], False)

    def test_closing_a_workspace_sweeps_what_its_terminals_left_behind(self):
        win, _requests = self.closing(False)
        self.assertEqual(win.swept, [(["term_1", "term_2"], None)])
        win, _requests = self.closing(True)
        self.assertEqual(win.swept, [([], None)])  # kept running: nothing to sweep

    def test_a_terminal_also_shown_in_another_workspace_is_not_ended_by_closing_this_one(self):
        from cmux_gtk.window import Window
        win = self.win()
        win.settings = {"keep_terminals_on_workspace_close": False}
        requests = []
        win.ctl.request = lambda op, cb=None, **p: requests.append((op, p))
        win.tab_pinned = lambda tab: False
        other = {"id": 6, "key": "o", "name": "Other", "screens": [{"panes": [{"id": 4, "tabs": [dict(self.PTY, surface=9)]}]}]}
        win.tree = {"workspaces": [self.FULL, other]}
        win.ws_by_id = lambda ident: self.FULL
        Window.close_workspace(win, 5)
        self.assertEqual([p["terminal"] for _op, p in requests], ["term_2"])  # term_1 (t1) is also in "Other"
        self.assertEqual(win.swept, [(["term_2"], None)])

    def test_the_kill_switch_ends_every_terminal_of_the_workspace_and_reports(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        win = self.win()
        requests, refreshed = [], []
        replies = []
        win.ctl.request = lambda op, cb=None, **p: (requests.append((op, p)), replies.append(cb))
        win.refresh = lambda: refreshed.append(1)
        Window.kill_workspace(win, 5, Window.workspace_terminals(win, self.FULL), "API NF")
        self.assertEqual(sorted(p["terminal"] for _op, p in requests), ["term_1", "term_2"])
        self.assertEqual(win.swept, [(["term_1", "term_2"], "API NF")])  # the browser tab has no process to end
        replies[0]({"ok": True})
        self.assertEqual(refreshed, [])  # refreshes once, after the last terminal answered
        replies[1]({"ok": True})
        self.assertEqual(refreshed, [1])
        self.assertIsInstance(SimpleNamespace(), object)

    def test_the_kill_switch_on_a_workspace_without_terminals_only_says_so(self):
        from cmux_gtk.window import Window
        win = self.win()
        win.ws_by_id = lambda ident: self.WS
        win.on_ws_kill = Window.on_ws_kill.__get__(win)
        win.on_ws_kill(5)
        self.assertEqual(win.toasts, ["“API NF” has no terminal running"])


class EndProcessesTest(unittest.TestCase):
    """procs.py and Window.sweep: closing a terminal must really end its processes, including those that left its session."""

    def spawn(self, terminal, code="import time; time.sleep(60)", **kw):
        import subprocess
        import sys
        proc = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, CMUX_TUI_TERMINAL_ID=terminal),
                                start_new_session=True, **kw)
        self.addCleanup(proc.wait)  # cleanups run last-in first-out: kill, then wait
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def test_it_finds_only_the_processes_of_the_terminals_asked_for(self):
        from cmux_gtk import procs
        mine, other = self.spawn("term_ut_a"), self.spawn("term_ut_b")
        time.sleep(0.3)
        self.assertEqual(set(procs.listing(["term_ut_a"])), {mine.pid})
        self.assertEqual({mine.pid, other.pid} - set(procs.listing()), set())
        self.assertEqual(procs.listing(["term_ut_nobody"]), {})

    def test_end_stops_a_process_that_ignores_sigterm_and_leaves_the_others_alone(self):
        from cmux_gtk import procs
        stubborn = self.spawn("term_ut_c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)")
        polite, other = self.spawn("term_ut_c"), self.spawn("term_ut_d")
        time.sleep(0.5)
        self.assertEqual(procs.end(procs.listing(["term_ut_c"]), grace=0.5), [])
        stubborn.wait(5)
        polite.wait(5)
        self.assertEqual((stubborn.returncode, polite.returncode), (-signal.SIGKILL, -signal.SIGTERM))
        self.assertIsNone(other.poll())

    def test_a_pid_that_now_belongs_to_another_terminal_is_not_signalled(self):
        from cmux_gtk import procs
        victim = self.spawn("term_ut_e")
        time.sleep(0.3)
        stale = {victim.pid: ("term_ut_old", "python3", 0)}  # the listing said this pid was another terminal's
        self.assertEqual(procs.end(stale, grace=0.2), [])
        self.assertIsNone(victim.poll())

    def test_this_app_and_the_cmux_tui_server_are_never_listed(self):
        import subprocess
        import sys

        from cmux_gtk import procs
        env = dict(os.environ, CMUX_TUI_TERMINAL_ID="term_ut_f")
        server = subprocess.Popen(["bash", "-c", f'exec -a cmux-tui {sys.executable} -c "import time; time.sleep(60)" server'],
                                  env=env, start_new_session=True)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        time.sleep(0.4)
        self.assertTrue(procs.is_server(server.pid))
        self.assertNotIn(server.pid, procs.listing(["term_ut_f"]))
        with unittest.mock.patch.dict(os.environ, {"CMUX_TUI_TERMINAL_ID": "term_ut_g"}):
            self.assertNotIn(os.getpid(), procs.listing(["term_ut_g"]))  # even if this app started in that terminal
        self.assertIn(os.getpid(), procs.protected())

    def test_stray_lists_processes_of_terminals_that_no_longer_exist(self):
        from cmux_gtk import procs
        left = self.spawn("term_ut_gone")
        alive = self.spawn("term_ut_here")
        time.sleep(0.3)
        stray = procs.stray(["term_ut_here"])
        self.assertIn(left.pid, stray)
        self.assertNotIn(alive.pid, stray)

    def test_sweep_ends_the_leftovers_after_the_server_closed_the_terminal_and_tells_the_person(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        toasts = []
        win = SimpleNamespace(toast=toasts.append)
        win.swept = Window.swept.__get__(win)
        leftover = {41: ("term_x", "sleep", 2048), 42: ("term_x", "node", 4096)}

        class Now:  # runs the thread's work at once
            def __init__(self, target, daemon=None):
                self.target = target

            def start(self):
                self.target()
        with unittest.mock.patch("cmux_gtk.window.threading.Thread", Now), unittest.mock.patch("cmux_gtk.window.time.sleep") as nap, \
                unittest.mock.patch("cmux_gtk.window.GLib.idle_add", lambda f, *a: f(*a)), \
                unittest.mock.patch("cmux_gtk.window.procs.listing", return_value=leftover) as listing, \
                unittest.mock.patch("cmux_gtk.window.procs.end", return_value=[]) as end:
            Window.sweep(win, ["term_x", None])
            nap.assert_called_with(2.0)  # waits for the server's own shutdown first
            listing.assert_called_with(["term_x"])
            end.assert_called_once_with(leftover)
            self.assertEqual(toasts, ["Ended 2 leftover processes of the closed terminal (about 6 MB)"])
            toasts.clear()
            Window.sweep(win, ["term_x"], label="API NF")
            self.assertEqual(toasts, ["“API NF”: every process ended (2 leftover processes of the closed terminals, about 6 MB)"])
            toasts.clear()
            listing.return_value = {}
            Window.sweep(win, ["term_x"])
            self.assertEqual(toasts, [])  # nothing was left: no noise
            Window.sweep(win, ["term_x"], label="API NF")
            self.assertEqual(toasts, ["“API NF”: every process ended"])
            toasts.clear()
            listing.return_value, end.return_value = leftover, [41]
            Window.sweep(win, ["term_x"])
            self.assertEqual(toasts, ["1 process would not stop: check them with a task manager"])

    def test_quit_and_end_everything_closes_each_terminal_before_stopping_the_server(self):
        """server stop alone leaves the terminals running: each is closed first, then the server stops, leftovers end, cmux quits."""
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        order, replies = [], []
        win = SimpleNamespace(path="/run/x/main.sock", app=SimpleNamespace(quit=lambda: order.append("quit")))
        win.ctl = SimpleNamespace(request=lambda op, cb=None, **p: (order.append((op, p["terminal"])), replies.append(cb)))

        class Now:
            def __init__(self, target, daemon=None):
                self.target = target

            def start(self):
                self.target()
        with unittest.mock.patch("cmux_gtk.window.threading.Thread", Now), \
                unittest.mock.patch("cmux_gtk.window.GLib.idle_add", lambda f, *a: f(*a)), \
                unittest.mock.patch("cmux_gtk.app.server_exe", return_value="/bin/cmux-tui"), \
                unittest.mock.patch("cmux_gtk.window.subprocess.run", side_effect=lambda argv, **k: order.append(argv)), \
                unittest.mock.patch("cmux_gtk.window.procs.listing", return_value={9: ("term_a", "node", 1)}) as listing, \
                unittest.mock.patch("cmux_gtk.window.procs.end", side_effect=lambda found: order.append("sweep")):
            Window.end_everything(win, ["term_a", "term_b"])
            replies[0]({"ok": True})
            self.assertNotIn("quit", order)  # waits for the last close
            replies[1]({"ok": False})  # a refused close does not block quitting
            listing.assert_called_with(["term_a", "term_b"])
        self.assertEqual(order, [("terminal.close", "term_a"), ("terminal.close", "term_b"),
                                 ["/bin/cmux-tui", "server", "stop", "--socket", "/run/x/main.sock"], "sweep", "quit"])

    def test_sweeping_nothing_starts_no_thread(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        with unittest.mock.patch("cmux_gtk.window.threading.Thread") as thread:
            Window.sweep(SimpleNamespace(), [None, ""])
        thread.assert_not_called()


class SharedDockTest(unittest.TestCase):
    def test_a_render_keeps_the_shared_docks_surfaces_and_state(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        closed = []
        widget = SimpleNamespace(close=lambda: closed.append(1), get_parent=lambda: None)
        dock_tab = {"surface": 50, "kind": "browser", "terminal_id": "t50", "tab_resource_id": "tab_50"}
        dock_ws = {"id": 2, "key": "dock", "screens": [{"panes": [{"id": 9, "active_tab": 0, "tabs": [dock_tab]}]}]}
        main_ws = {"id": 1, "key": "k", "active": True, "screens": []}
        win = SimpleNamespace(tree={"workspaces": [main_ws], "hidden": [dock_ws]}, surfaces={50: widget},
                              state={"pinned_tabs": ["t50"], "browser_urls": {"tab_50": "https://x"}, "chromeless": ["tab_50"]},
                              save_state=lambda: None, render_dock=lambda ws: None, main=SimpleNamespace(reset=lambda: None),
                              empty_state=lambda ws: None)
        Window.render_content(win)
        self.assertEqual((closed, list(win.surfaces)), ([], [50]))
        self.assertEqual((win.state["pinned_tabs"], win.state["browser_urls"], win.state["chromeless"]),
                         (["t50"], {"tab_50": "https://x"}, ["tab_50"]))

    def test_hiding_the_right_sidebar_hands_focus_back_to_the_main_area(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        focused = []
        main = SimpleNamespace(surface=1, focus_surface=lambda: focused.append(1))
        win = SimpleNamespace(right=SimpleNamespace(set_visible=lambda v: None), search=SimpleNamespace(stop=lambda: None),
                              focus_target=main, focused=77, dock_focused=9)  # 77: a Dock tab that held focus
        win.focus_main = Window.focus_main.__get__(win)
        Window.show_right(win, None)
        self.assertEqual((win.focused, win.dock_focused, focused), (1, None, [1]))

    def test_a_reconnect_clears_a_reorder_whose_reply_was_dropped(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        w = SimpleNamespace(close=lambda: None)
        win = SimpleNamespace(surfaces={1: w}, main=SimpleNamespace(reset=lambda: None), dock=SimpleNamespace(reset=lambda: None),
                              focus_target=1, dock_focused=2, reordering=True, titles={}, agents={}, agent_since={}, stuck_warned=set(), closed=True)
        Window.on_lost(win)
        self.assertFalse(win.reordering)


if __name__ == "__main__":
    unittest.main()
