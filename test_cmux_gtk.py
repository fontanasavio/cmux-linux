"""End-to-end check of the frontend's protocol path against a real cmux-tui server.

Run: CMUX_TUI_BIN=.build/cmux/cmux-tui/target/release/cmux-tui python3 -m unittest test_cmux_gtk
"""
import base64
import json
import os
import shutil
import subprocess
import tempfile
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
        fake.user_input = True
        Term.on_commit(fake, None, "\x1b[A", 0)  # the Up key
        self.assertEqual(sent, ["é", "\x1b[A"])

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
        for bad in (["--bogus"], ["-e"], ["--session"]):
            with self.assertRaises(CliError):
                parse_args(bad)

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
        for name in ("tab_pinned", "workspace_root", "workspace_info", "close_tab", "close_surface"):
            setattr(win, name, getattr(Window, name).__get__(win))
        return win

    def test_new_terminals_open_where_the_workspace_started(self):
        from types import SimpleNamespace

        from cmux_gtk.window import Window
        root, later = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.addCleanup(shutil.rmtree, later, ignore_errors=True)
        tab = {"surface": 1, "kind": "pty", "terminal_id": "t1", "terminal_resource_id": "term_1"}
        ws = {"id": 7, "key": "k", "name": "W", "screens": [{"panes": [{"id": 3, "active_tab": 0, "tabs": [tab]}]}]}
        win = self.window({"workspaces": [ws]})
        Window.note_root(win, 1, root)
        Window.note_root(win, 1, later)  # a later directory does not move the start folder
        self.assertEqual(win.workspace_root(ws), root)
        win.active_ws, win.focused = lambda: ws, 1
        win.meta = SimpleNamespace(cwd={1: later})
        win.pane_data = lambda pane: ws["screens"][0]["panes"][0]
        win.surfaces, win.bootstrap = {}, None
        Window.new_tab(win, 3)
        self.assertEqual(win.sent[-1], ("new-tab", {"pane": 3, "cwd": root}))
        win.fill_new_pane = lambda msg, fill: fill(9, lambda r: None)
        win.ctl.call = lambda cmd, cb=None, **p: (win.sent.append((cmd, p)), cmd == "split" and cb({"ok": True}))
        Window.split(win, 3, "right")  # the pane's terminal is elsewhere: the new pane gets a terminal in the root
        self.assertEqual(win.sent[-2:], [("split", {"pane": 3, "dir": "right"}), ("new-tab", {"pane": 9, "cwd": root})])
        shutil.rmtree(root)
        self.assertIsNone(win.workspace_root(ws))  # a deleted folder falls back to the focused terminal's directory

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

    def test_an_agent_answers_a_waiting_card(self):
        ident = self.call("add", "wait for QA", "--tags", "waiting,bug", "--column", "doing")
        self.assertIn("#1", self.call("list"))
        self.assertEqual(self.call("resolve", ident[:4], "failed"), "ok")
        card = json.loads(self.call("list", "--json"))[0]
        self.assertEqual((card["column"], card["tags"], card["result"]), ("doing", ["bug"], "failed"))
        self.assertIn("result: failed", self.call("list"))
        with self.assertRaises(SystemExit) as raised:  # no longer waiting: nothing to answer
            self.call("resolve", ident, "ok")
        self.assertIn("not tagged waiting", str(raised.exception))
        self.call("update", ident, "--tags", "bug,waiting")
        self.assertNotIn("result", json.loads(self.call("list", "--json"))[0])  # waiting again clears the old answer
        self.call("resolve", ident, "ok")
        self.assertEqual(json.loads(self.call("list", "--json", "--column", "done"))[0]["result"], "ok")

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
            win = SimpleNamespace(state=state, state_reload=1, closed=False, tasks_changed=unittest.mock.Mock())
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
        kanban.toggle_tag(info, task["id"], "waiting")  # waiting again drops the old answer
        self.assertNotIn("result", task)
        self.assertTrue(kanban.resolve(info, task["id"], "failed"))
        self.assertEqual((task["column"], task["result"]), ("doing", "failed"))
        self.assertTrue(kanban.clear_result(info, task["id"]))
        self.assertFalse(kanban.clear_result(info, task["id"]))
        task["result"] = "great"  # a hand edit
        self.assertNotIn("result", kanban.tasks(info)[0])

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
        self.assertEqual([w for w in self.walk(panel.columns) if isinstance(w, Gtk.Button) and w.get_label() in ("✓ OK", "✗ Failed")], [])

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

if __name__ == "__main__":
    unittest.main()
