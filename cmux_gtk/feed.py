"""Feed (docs/feed.md): what agents need from you, in the right sidebar.

Agents that wait for input, finished turns nobody has seen, and agents at work come from the server's agent states.
Permission requests come from feed_hook.py: Claude Code's PermissionRequest hook connects to this app's socket and
waits until Allow or Deny is chosen here, in the desktop notification, or the request expires.
"""
import contextlib
import json
import os
import shlex
import shutil
import time
import uuid

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from .conn import tabs_of
from .feed_hook import WAIT_SECONDS, feed_socket
from .notifications import ago

MARKER = "#cmux-gtk-feed"
CLAUDE_SETTINGS = os.path.expanduser("~/.claude/settings.json")
# The PermissionRequest entries the Feed hook took over (they now run first, inside it), restored when it is turned off.
CHAINED = os.path.join(GLib.get_user_config_dir(), "cmux-gtk", "chained-permission-hooks.json")


# Other agents with a PreToolUse permission hook: name -> (binary, config file under ~, the event, its timeout value).
# Codex is left out on purpose: it runs its own reviewer after this hook, so blocking here would pre-empt it.
AGENTS = {
    "gemini": ("Gemini", "gemini", ".gemini/settings.json", "PreToolUse", 120_000),  # milliseconds
    "grok": ("Grok", "grok", ".grok/hooks/cmux-session.json", "PreToolUse", 120),  # seconds
    "codebuddy": ("CodeBuddy", "codebuddy", ".codebuddy/settings.json", "PreToolUse", 120_000),
    "factory": ("Factory", "droid", ".factory/settings.json", "PreToolUse", 120_000),
    "qoder": ("Qoder", "qodercli", ".qoder/settings.json", "PreToolUse", 120_000),
    "copilot": ("Copilot", "copilot", ".copilot/hooks/cmux-gtk.json", "preToolUse", 120),  # its own file, version 1
}


def tool_input(payload):
    data = payload.get("tool_input", payload.get("toolArgs"))
    if isinstance(data, str):  # Copilot sends its arguments as a JSON string
        try:
            data = json.loads(data)
        except ValueError:
            data = {"command": data}
    return data if isinstance(data, dict) else {}


def describe(payload):
    """(tool name, one line saying what it wants to do) from a permission hook payload."""
    tool = str(payload.get("tool_name") or payload.get("toolName") or "a tool")
    data = tool_input(payload)
    detail = next((str(data[k]) for k in ("command", "file_path", "path", "url", "pattern", "description", "prompt") if data.get(k)), "")
    return tool, " ".join(detail.split())[:300]


def kind_of(payload):
    """"plan", "question" or "permission": which card and which answers a request gets."""
    tool, data = payload.get("tool_name") or payload.get("toolName"), tool_input(payload)
    if tool == "ExitPlanMode":
        return "plan"
    if tool == "AskUserQuestion" and isinstance(data.get("questions"), list) and data["questions"]:
        return "question"
    return "permission"


class FeedService:
    """The socket feed_hook.py talks to. Each request keeps its connection open until it is answered or expires."""

    def __init__(self, app):
        self.app, self.requests, self.service = app, {}, None
        path = feed_socket()
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            if os.path.exists(path):
                os.unlink(path)  # this is the single app instance; a socket file left here belongs to a dead one
            self.service = Gio.SocketService.new()
            self.service.add_address(Gio.UnixSocketAddress.new(path), Gio.SocketType.STREAM, Gio.SocketProtocol.DEFAULT, None)
            os.chmod(path, 0o600)
        except (OSError, GLib.Error) as e:
            print(f"cmux: Feed socket unavailable: {getattr(e, 'message', e)}", flush=True)
            self.service = None
            return
        self.service.connect("incoming", self.on_incoming)
        self.service.start()
        GLib.timeout_add_seconds(5, self.expire)

    def on_incoming(self, _service, connection, _source):
        stream = Gio.DataInputStream.new(connection.get_input_stream())
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self.on_request, connection)
        return True

    def on_request(self, stream, result, connection):
        try:
            line, _ = stream.read_line_finish_utf8(result)
            request = json.loads(line) if line and len(line) < 1_000_000 else None
        except (GLib.Error, ValueError):
            request = None
        if not isinstance(request, dict) or not isinstance(request.get("payload"), dict):
            return connection.close(None)
        rid = uuid.uuid4().hex
        self.requests[rid] = {"id": rid, "request": request, "connection": connection, "time": time.monotonic()}
        self.app.on_feed_request(self.requests[rid])
        # The hook sends nothing more; EOF means it died (answered in the terminal, Esc), so the card must go.
        connection.get_input_stream().read_bytes_async(1, GLib.PRIORITY_DEFAULT, None, self.on_hangup, rid)

    def on_hangup(self, stream, result, rid):
        try:
            if stream.read_bytes_finish(result).get_size():
                return
        except GLib.Error:
            pass  # closed by reply(), or the peer vanished
        self.reply(rid, "none")  # no-op when it was already answered

    def reply(self, rid, decision, message=None, **extra):
        """`extra` carries updatedInput / updatedPermissions for the agent (see feed_hook.decision_output)."""
        item = self.requests.pop(rid, None)
        if item is None:
            return
        try:
            answer = {"decision": decision, "message": message, **extra}
            item["connection"].get_output_stream().write_all((json.dumps(answer) + "\n").encode(), None)
            item["connection"].close(None)
        except GLib.Error:
            pass  # the agent stopped waiting; it falls back to its own prompt
        self.app.withdraw_notification(f"cmux-feed-{rid}")
        self.app.on_feed_changed()

    def answer(self, rid, decision):
        """A desktop-notification button: the same reply the card's button sends (a plan carries its input / reason)."""
        item = self.requests.get(rid)
        if item and kind_of(item["request"]["payload"]) == "plan":
            if decision == "allow":
                return self.reply(rid, decision, updatedInput=tool_input(item["request"]["payload"]))
            return self.reply(rid, decision, message="User rejected the plan via cmux Feed.")
        self.reply(rid, decision)

    def stop(self):
        if self.service:
            self.service.stop()
            self.service.close()
            self.service = None
            with contextlib.suppress(OSError):
                os.unlink(feed_socket())

    def expire(self):
        for rid, item in list(self.requests.items()):
            if time.monotonic() - item["time"] > WAIT_SECONDS:
                self.reply(rid, "none")
        return GLib.SOURCE_CONTINUE


def hook_command(first=()):
    script = shlex.quote(os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed_hook.py"))
    chained = "".join(f" --first {shlex.quote(command)}" for command in first)
    return f"python3 {script}{chained} {MARKER}"


def agent_config(name):
    return os.path.join(os.path.expanduser("~"), AGENTS[name][2])


def agent_hook_installed(name):
    data = read_claude_settings(agent_config(name)) or {}
    return MARKER in json.dumps(data.get("hooks") or {})


def set_agent_hook(name, enabled):
    """Add or remove the Feed's permission hook in another agent's config, keeping everything else in it."""
    label, _binary, _rel, event, timeout = AGENTS[name]
    path = agent_config(name)
    data = read_claude_settings(path)
    if data is None:
        raise ValueError(f"{path} is not valid JSON; edit it first")
    hooks = data.setdefault("hooks", {})
    entries = [e for e in hooks.get(event) or [] if MARKER not in json.dumps(e)]
    if enabled:
        script = shlex.quote(os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed_hook.py"))
        command = f"python3 {script} --source {name} {MARKER}"
        if name == "copilot":
            data["version"] = 1
            entries.append({"type": "command", "bash": command, "timeoutSec": timeout})
        else:
            entries.append({"hooks": [{"type": "command", "command": command, "timeout": timeout}]})
    if entries:
        hooks[event] = entries
    else:
        hooks.pop(event, None)
    if name == "copilot" and not enabled and not hooks:
        if os.path.exists(path):
            os.unlink(path)  # the whole file is ours
        return
    write_json(path, data)


def read_claude_settings(path=None):
    path = path or CLAUDE_SETTINGS
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None  # unreadable: never overwrite it


def hook_installed():
    data = read_claude_settings() or {}
    entries = (data.get("hooks") or {}).get("PermissionRequest") or []
    return any(MARKER in str(h.get("command", "")) for e in entries if isinstance(e, dict) for h in e.get("hooks") or [])


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def set_hook(enabled):
    """Turn the Feed's PermissionRequest hook on or off in ~/.claude/settings.json.

    On: the other PermissionRequest hooks (an automatic reviewer such as juri.js) move inside it and run first, so the
    Feed only asks when none of them decides. Off: those entries come back exactly as they were."""
    data = read_claude_settings()
    if data is None:
        raise ValueError(f"{CLAUDE_SETTINGS} is not valid JSON; edit it first")
    hooks = data.setdefault("hooks", {})
    entries = [e for e in hooks.get("PermissionRequest") or [] if isinstance(e, dict)]
    ours = [e for e in entries if any(MARKER in str(h.get("command", "")) for h in e.get("hooks") or [])]
    others = [e for e in entries if e not in ours]
    # Only matcher-less/"*" entries made of command hooks can run inside ours; the rest stay untouched beside it.
    chain = [e for e in others if e.get("matcher") in (None, "", "*") and all(h.get("type") == "command" for h in e.get("hooks") or [])]
    kept = [e for e in others if e not in chain]
    if enabled:
        if not ours:
            write_json(CHAINED, chain)
            first = [h["command"] for e in chain for h in e.get("hooks") or [] if h.get("command")]
            seconds = 300 * len(first) + 130  # the chained hooks' time, then the Feed's
            hook = {"type": "command", "command": hook_command(first), "timeout": seconds}
            status = next((h["statusMessage"] for e in chain for h in e.get("hooks") or [] if h.get("statusMessage")), None)
            if status:  # keep showing what the first reviewer shows while it runs
                hook["statusMessage"] = status
            entries = kept + [{"matcher": "*", "hooks": [hook]}]
    else:
        try:
            with open(CHAINED, encoding="utf-8") as f:
                restored = json.load(f)
        except (OSError, ValueError):
            restored = []
        entries = others + [e for e in restored if isinstance(e, dict)] if ours else entries
        if ours and os.path.exists(CHAINED):
            os.unlink(CHAINED)
    if entries:
        hooks["PermissionRequest"] = entries
    else:
        hooks.pop("PermissionRequest", None)
    backup = CLAUDE_SETTINGS + ".cmux-gtk.bak"
    if os.path.exists(CLAUDE_SETTINGS) and not os.path.exists(backup):
        shutil.copy2(CLAUDE_SETTINGS, backup)
    write_json(CLAUDE_SETTINGS, data)


HINT_MARKER = "#cmux-gtk-hint"


def hint_hook_installed():
    data = read_claude_settings() or {}
    return HINT_MARKER in json.dumps((data.get("hooks") or {}).get("SessionStart") or [])


def set_hint_hook(enabled):
    """Add or remove the SessionStart hook that tells Claude Code about this app (agent_hint.py), keeping every other
    hook; the file is written only when that changes something."""
    data = read_claude_settings()
    if data is None:
        raise ValueError(f"{CLAUDE_SETTINGS} is not valid JSON; edit it first")
    before = json.dumps(data, sort_keys=True)
    hooks = data.setdefault("hooks", {})
    entries = [e for e in hooks.get("SessionStart") or [] if HINT_MARKER not in json.dumps(e)]
    if enabled:
        script = shlex.quote(os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_hint.py"))
        # silent and successful even once the app is gone, so an uninstall never leaves Claude a failing hook
        entries.append({"hooks": [{"type": "command", "command": f"python3 {script} 2>/dev/null || true {HINT_MARKER}",
                                   "timeout": 10}]})
    if entries:
        hooks["SessionStart"] = entries
    else:
        hooks.pop("SessionStart", None)
    if not hooks:
        data.pop("hooks")
    if json.dumps(data, sort_keys=True) == before:
        return
    backup = CLAUDE_SETTINGS + ".cmux-gtk.bak"
    if os.path.exists(CLAUDE_SETTINGS) and not os.path.exists(backup):
        shutil.copy2(CLAUDE_SETTINGS, backup)
    write_json(CLAUDE_SETTINGS, data)


class FeedPanel(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=8, margin_start=8, margin_end=8)
        self.win = win
        self.request_rows, self.status_rows = {}, []  # a request keeps its row until answered: it holds what was typed
        self.list = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START)
        self.list.connect("row-activated", lambda _l, row: getattr(row, "surface", None) is not None and win.jump_to_surface(row.surface))
        self.empty = Adw.StatusPage(icon_name="object-select-symbolic", title="Nothing needs you",
                                    description="Agents that wait for input, permission requests and finished turns show up here.",
                                    vexpand=True)
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(Gtk.ScrolledWindow(child=self.list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER), "list")
        self.stack.add_named(self.empty, "empty")
        self.append(self.stack)

    def surface_of(self, terminal_id):
        for ws in (self.win.tree or {}).get("workspaces", []):
            for _pane, tab in tabs_of(ws):
                if terminal_id and tab.get("terminal_id") == terminal_id:
                    return tab["surface"], ws
        return None, None

    def refresh(self):
        win, feed = self.win, getattr(self.win.app, "feed", None)
        pending = {}
        for item in list(feed.requests.values()) if feed else []:
            surface, ws = self.surface_of(item["request"].get("terminal_id"))
            if surface is None and win.app.windows() and win is not win.app.windows()[0]:
                continue  # a request from no visible terminal shows in the first window only
            pending[item["id"]] = item, surface, ws
        for row in self.status_rows:
            self.list.remove(row)
        self.status_rows = []
        for rid in [r for r in self.request_rows if r not in pending]:
            self.list.remove(self.request_rows.pop(rid))
        for index, (rid, (item, surface, ws)) in enumerate(pending.items()):
            row = self.request_rows.get(rid)
            if row is None:
                row = self.request_rows[rid] = self.permission_row(item)
                self.list.insert(row, index)
            row.surface = surface
            row.set_activatable(surface is not None)
            row.where.set_label(win.workspace_title(ws) if ws is not None else "")
            row.where.set_visible(ws is not None)
        count = len(pending)
        groups = {"blocked": [], "done": [], "working": []}
        for ws in (win.tree or {}).get("workspaces", []):
            for _pane, tab in tabs_of(ws):
                status = win.agent_status(tab)
                if status in groups:
                    groups[status].append((ws, tab))
        for status, icon, label in (("blocked", "dialog-warning-symbolic", "Needs input"), ("done", "object-select-symbolic", "Finished"),
                                    ("working", "content-loading-symbolic", "Working")):
            for ws, tab in groups[status]:
                note = next((n["body"] or n["title"] for n in win.notifications.items if n["surface"] == tab["surface"]), "")
                age = win.agent_age(tab)
                row = Adw.ActionRow(title=win.tab_title(tab), activatable=True, use_markup=False, subtitle_lines=2,
                                    subtitle=" · ".join(filter(None, [f"{label} · {ago(age)}" if age is not None else label,
                                                                      win.workspace_title(ws), note])))
                row.add_prefix(Gtk.Image(icon_name=icon))
                row.surface = tab["surface"]
                self.list.append(row)
                self.status_rows.append(row)
                count += 1
        self.stack.set_visible_child_name("list" if count else "empty")

    def permission_row(self, item):
        request, payload = item["request"], item["request"]["payload"]
        tool, detail = describe(payload)
        data, agent = tool_input(payload), str(request.get("agent") or "agent")
        kind = kind_of(payload)
        reply = lambda decision, **extra: self.win.app.feed.reply(item["id"], decision, **extra)  # noqa: E731
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=8, margin_bottom=8, margin_start=10, margin_end=10)
        heading = {"plan": "finished planning", "question": "is asking"}.get(kind, f"wants to use {tool}")
        box.append(Gtk.Label(label=f"{agent.title()} {heading}", xalign=0, css_classes=["heading"], wrap=True))
        buttons = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        if kind == "plan":  # the plan in full; Keep Planning sends what you typed as the change to make
            text = Gtk.Label(label=str(data.get("plan") or ""), xalign=0, yalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True)
            box.append(Gtk.ScrolledWindow(child=text, max_content_height=320, propagate_natural_height=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
            feedback = Gtk.Entry(placeholder_text="What to change (optional)")
            box.append(feedback)

            def keep_planning():
                wanted = feedback.get_text().strip()
                reply("deny", message=f"User rejected the plan via cmux Feed and wants this change: {wanted}" if wanted
                      else "User rejected the plan via cmux Feed.")
            choices = [("Keep Planning", "destructive-action", keep_planning),
                       ("Approve", "", lambda: reply("allow", updatedInput=data)),
                       ("Approve, Auto Mode", "suggested-action", lambda: reply(
                           "allow", updatedInput=data, updatedPermissions=[{"type": "setMode", "mode": "auto", "destination": "session"}]))]
        elif kind == "question":  # each question with its options; Submit answers them all
            picks = []
            for question in data["questions"]:
                if not isinstance(question, dict):
                    continue
                title = " · ".join(filter(None, [str(question.get("header") or ""), str(question.get("question") or "")]))
                box.append(Gtk.Label(label=title, xalign=0, wrap=True, css_classes=["caption-heading"]))
                group, checks = None, []
                for option in question.get("options") or []:
                    label = str(option.get("label") if isinstance(option, dict) else option)
                    check = Gtk.CheckButton(label=label, tooltip_text=str(option.get("description") or "") if isinstance(option, dict) else None)
                    if not question.get("multiSelect"):  # a radio group
                        check.set_group(group)
                        group = group or check
                    checks.append((label, check))
                    box.append(check)
                picks.append((str(question.get("question") or f"Answer {len(picks) + 1}"), checks))

            def submit():
                answers = {q: ", ".join(label for label, check in checks if check.get_active()) for q, checks in picks}
                reply("allow", updatedInput={**data, "answers": answers})
            choices = [("Answer in Terminal", "", lambda: reply("none")), ("Submit", "suggested-action", submit)]
        else:
            if detail:
                box.append(Gtk.Label(label=detail, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, lines=4,
                                     ellipsize=Pango.EllipsizeMode.END, css_classes=["monospace", "caption"]))
            choices = [("Deny", "destructive-action", lambda: reply("deny"))]
            suggestions = payload.get("permission_suggestions")
            if agent == "claude" and isinstance(suggestions, list) and suggestions:  # Claude's own "don't ask again" rules
                choices.append(("Always Allow", "", lambda: reply("allow", updatedPermissions=suggestions)))
            choices.append(("Allow", "suggested-action", lambda: reply("allow")))
        for note in request.get("context") or []:  # what the automatic reviewers said before asking you
            box.append(Gtk.Label(label=str(note), xalign=0, wrap=True, css_classes=["caption", "warning"]))
        where = Gtk.Label(xalign=0, css_classes=["dim-label", "caption"])  # the workspace, filled in by refresh()
        box.append(where)
        for label, css, fn in choices:
            button = Gtk.Button(label=label, css_classes=[css] if css else [])
            button.connect("clicked", lambda _b, fn=fn: fn())
            buttons.append(button)
        box.append(buttons)
        row = Gtk.ListBoxRow(child=box)
        row.where = where
        return row
