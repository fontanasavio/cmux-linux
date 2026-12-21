"""`cmux-gtk tasks`: read and change a workspace's Tasks board from a terminal or an agent (Codex, Claude Code).

The board lives in the session's state file; the running window watches that file, so a change made here shows up at once.
Run inside a cmux terminal, the workspace is the one holding that terminal; elsewhere pass --workspace (name, `ws_…` id or key).
"""
import argparse
import copy
import json
import os
import socket
import sys

from . import kanban, log
from .conn import socket_path, tabs_of, ws_key
from .store import locked, state_file


def list_workspaces(path):
    # shortcut: one blocking request on a local socket, no reconnect; a dead session just fails with the OSError text.
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(path)
        s.sendall(b'{"id":1,"cmd":"list-workspaces"}\n')
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                raise OSError("server closed the connection")
            buf += chunk
    reply = json.loads(buf.split(b"\n", 1)[0])
    if not reply.get("ok"):
        raise OSError(str(reply.get("error")))
    return reply["data"]["workspaces"]


def pick_workspace(workspaces, selector, terminal):
    names = ", ".join(w.get("name") or w["resource_id"] for w in workspaces)
    if selector:
        found = [w for w in workspaces if selector in (w.get("name"), w.get("resource_id"), w.get("key"), w.get("short_id"))]
        found = found or [w for w in workspaces if (w.get("name") or "").lower() == selector.lower()]
        if len(found) != 1:
            sys.exit(f"cmux tasks: {'no workspace matches' if not found else 'several workspaces match'} {selector!r} (one of: {names})")
        return found[0]
    found = [w for w in workspaces if terminal and any(terminal in (t.get("terminal_resource_id"), t.get("content_resource_id"))
                                                       for _p, t in tabs_of(w))]
    if len(found) != 1:
        sys.exit(f"cmux tasks: not inside a cmux terminal; pass --workspace (one of: {names})")
    return found[0]


def find_task(info, prefix):
    """A task by the number the board shows (`7` or `#7`) or by id prefix. Ids are random hex, so a digit-only selector
    like `2` is also the start of some ids: the exact id comes first, then the number, and only then an id prefix, so
    `move 2 done` always means card #2 and never depends on which ids happen to start with a 2."""
    every = kanban.tasks(info)
    number = prefix.removeprefix("#")
    found = [] if prefix.startswith("#") else [t for t in every if t["id"] == prefix]
    if not found and number.isascii() and number.isdigit():
        found = [t for t in every if t["number"] == int(number)]
    if not found and not prefix.startswith("#"):
        found = [t for t in every if t["id"].startswith(prefix)]
    if len(found) != 1:
        sys.exit(f"cmux tasks: {'no task' if not found else 'several tasks'} with id or number {prefix!r}")
    return found[0]


def parse_tags(text):
    tags = [t.strip() for t in text.split(",") if t.strip()]
    bad = [t for t in tags if t not in kanban.TAG_IDS]
    if bad:
        sys.exit(f"cmux tasks: unknown tag {bad[0]!r} (use: {', '.join(kanban.TAG_IDS)})")
    return [t for t in kanban.TAG_IDS if t in tags]


def apply(info, task, args):
    """Set the fields a verb passed on `task`, with the same validation as the board's own menus."""
    if getattr(args, "priority", None) is not None:
        level = None if args.priority == "none" else args.priority
        kanban.set_priority(info, task["id"], level)  # argparse already limited the choices
    if getattr(args, "tags", None) is not None:
        tags = parse_tags(args.tags)
        if "waiting" in tags and "waiting" not in task.get("tags", []):
            kanban.forget_answer(task)  # waiting again: the last answer no longer applies
        if tags:
            task["tags"] = tags
        else:
            task.pop("tags", None)
    if getattr(args, "description", None) is not None:
        kanban.set_description(info, task["id"], args.description)
    if getattr(args, "title", None) is not None and not kanban.edit(info, task["id"], args.title):
        sys.exit("cmux tasks: the title cannot be empty")
    if getattr(args, "column", None):
        kanban.move(info, task["id"], args.column)


def run(args):
    socket_env = os.environ.get("CMUX_TUI_SOCKET", "")
    session = args.session or os.path.basename(socket_env).removesuffix(".sock") or "main"
    path = socket_env if socket_env and not args.session else socket_path(session)
    try:
        every = list_workspaces(path)
        live = {ws_key(w) for w in every}
        ws = pick_workspace(every, args.workspace, os.environ.get("CMUX_TUI_TERMINAL_ID"))
    except (OSError, ValueError) as e:
        sys.exit(f"cmux tasks: cannot read the session {session!r}: {e}")
    state = state_file(session)
    with locked(state.path):  # a CLI read-modify-write is atomic against other CLI calls and the window's own saves
        state = state_file(session)  # read again under the lock
        info = state["workspaces"].setdefault(ws_key(ws), {})
        args.workspaces, args.live = state["workspaces"], live
        args.terminals = {i for w in every for _p, t in tabs_of(w) for i in terminal_ids(t)}  # the open terminals
        out = args.verb_run(info, args)
        if not getattr(args, "readonly", False):
            state.save()
    return out


def terminal_ids(tab):
    """Every id a terminal tab goes by; $CMUX_TUI_TERMINAL_ID is one of them."""
    return {i for i in (tab.get("terminal_resource_id"), tab.get("content_resource_id")) if i}


def show(task):
    return {k: task[k] for k in ("id", "number", "title", "column", "created_at", "resolved_at", "priority", "tags",
                                 "result", "description", "claim")
            if k in task}


def do_list(info, args):
    tasks = [t for t in kanban.tasks(info) if not args.column or t["column"] == args.column]
    if args.json:
        return json.dumps([show(t) for t in tasks], ensure_ascii=False, indent=1)
    lines = []
    for col, label in kanban.COLUMNS:
        rows = [t for t in kanban.column(info, col) if t in tasks]  # oldest first, as on the board
        if rows:
            lines.append(f"{label}:")
            lines += [f"  {t['id']}  #{t['number']}  {t['title']}"
                      + "".join(f" [{x}]" for x in [t.get("priority"), *t.get("tags", []), t.get("result") and f"result: {t['result']}",
                                                  t.get("claim") and f"claimed: {t['claim'].get('agent')}"] if x)
                      for t in rows]
    return "\n".join(lines) or "(no tasks)"


def do_add(info, args):
    task = kanban.add(info, args.title, args.column)
    if task is None:
        sys.exit("cmux tasks: the title cannot be empty")
    apply(info, task, args)
    return task["id"]


def do_update(info, args):
    apply(info, find_task(info, args.id), args)
    return "ok"


def do_resolve(info, args):
    task = find_task(info, args.id)
    if not kanban.resolve(info, task["id"], args.result):
        sys.exit(f"cmux tasks: task {task['id']} is not tagged waiting, so it has no answer to record")
    return "ok"


def do_move(info, args):
    kanban.move(info, find_task(info, args.id)["id"], args.column)
    return "ok"


def do_claim(info, args):
    """The agent in this terminal takes the task. A task another live terminal already holds is refused (--force takes it)."""
    terminal = os.environ.get("CMUX_TUI_TERMINAL_ID")
    if not terminal:
        sys.exit("cmux tasks: claim needs a cmux terminal ($CMUX_TUI_TERMINAL_ID is not set)")
    task = find_task(info, args.id)
    held = task.get("claim")
    if held and held["terminal"] != terminal and held["terminal"] in args.terminals and not args.force:
        sys.exit(f"cmux tasks: task #{task['number']} is already taken by {held.get('agent') or 'an agent'} in another terminal "
                 "(use --force to take it over)")
    if task["column"] == "done":
        sys.exit(f"cmux tasks: task #{task['number']} is already done")
    agent = args.agent or ("claude" if os.environ.get("CLAUDECODE") else "agent")
    kanban.claim(info, task["id"], terminal, agent)
    return "ok"


def do_release(info, args):
    kanban.release(info, find_task(info, args.id)["id"])
    return "ok"


def do_orphans(info, args):
    found = kanban.orphans(args.workspaces, args.live)
    return "\n".join(f"{key}  {count} task{'s' if count != 1 else ''}" for key, count in found) or "(no orphan boards)"


def do_adopt(info, args):
    source = args.workspaces.get(args.key)
    if args.key in args.live or not isinstance(source, dict) or not kanban.tasks(copy.deepcopy(source)):
        sys.exit(f"cmux tasks: {args.key!r} is not an orphan board (see `cmux-gtk tasks orphans`)")
    added = kanban.adopt(info, source)
    return f"{added} task{'s' if added != 1 else ''} added"


def do_delete(info, args):
    kanban.delete(info, find_task(info, args.id)["id"])
    return "ok"


def base(prog, description):
    """(parser, the options every verb takes, its verb subparsers)."""
    p = argparse.ArgumentParser(prog=prog, description=description)
    where = [("--workspace", "-w", "workspace name, ws_… id or key (default: the workspace of this terminal)"),
             ("--session", None, "cmux-tui session (default: the one this terminal belongs to, else main)")]
    common = argparse.ArgumentParser(add_help=False)  # accepted before or after the verb
    for p_, long, short, text in [(p, o[0], o[1], o[2]) for o in where] + [(common, o[0], o[1], o[2]) for o in where]:
        flags = [f for f in (long, short) if f]
        p_.add_argument(*flags, help=text, **({"default": argparse.SUPPRESS} if p_ is common else {}))
    return p, common, p.add_subparsers(dest="verb", required=True)


def parser():
    p, common, sub = base("cmux-gtk tasks", __doc__.split("\n\n")[0])
    cols = kanban.COLUMN_IDS

    def fields(s):
        s.add_argument("--priority", choices=["none", *kanban.PRIORITY_IDS])
        s.add_argument("--tags", help=f"comma list of {', '.join(kanban.TAG_IDS)}; on update, empty clears")
        s.add_argument("--description")

    s = sub.add_parser("list", parents=[common], help="show the board (--json for scripts)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--column", choices=cols)
    s.set_defaults(verb_run=do_list, readonly=True)
    s = sub.add_parser("add", parents=[common], help="add a task; prints its id")
    s.add_argument("title")
    s.add_argument("--column", choices=cols, default="todo")
    fields(s)
    s.set_defaults(verb_run=do_add)
    s = sub.add_parser("update", parents=[common], help="change a task's title, description, priority, tags or column")
    s.add_argument("id", help="task id, a unique prefix, or the card number (7 or #7)")
    s.add_argument("--title")
    s.add_argument("--column", choices=cols)
    fields(s)
    s.set_defaults(verb_run=do_update)
    s = sub.add_parser("resolve", parents=[common], help="answer a waiting task: ok moves it to done, failed back to doing")
    s.add_argument("id")
    s.add_argument("result", choices=kanban.RESULT_IDS)
    s.set_defaults(verb_run=do_resolve)
    s = sub.add_parser("move", parents=[common], help="move a task to a column")
    s.add_argument("id")
    s.add_argument("column", choices=cols)
    s.set_defaults(verb_run=do_move)
    s = sub.add_parser("claim", parents=[common], help="say this terminal's agent works on a task: it goes In progress, with a chip that opens this terminal")
    s.add_argument("id")
    s.add_argument("--agent", help="name shown on the card (claude, codex, gemini…)")
    s.add_argument("--force", action="store_true", help="take a task another live terminal holds")
    s.set_defaults(verb_run=do_claim)
    s = sub.add_parser("release", parents=[common], help="drop a task's claim, leaving its column as it is")
    s.add_argument("id")
    s.set_defaults(verb_run=do_release)
    s = sub.add_parser("orphans", parents=[common], help="list boards of workspaces that no longer exist")
    s.set_defaults(verb_run=do_orphans, readonly=True)
    s = sub.add_parser("adopt", parents=[common], help="add a copy of an orphan board's tasks to this workspace; the orphan stays")
    s.add_argument("key", help="an orphan board key from `orphans`")
    s.set_defaults(verb_run=do_adopt)
    s = sub.add_parser("delete", parents=[common], help="delete a task")
    s.add_argument("id")
    s.set_defaults(verb_run=do_delete)
    return p


def do_log_add(info, args):
    text = sys.stdin.read() if args.text == "-" else args.text
    entry = log.add(info, text)
    if entry is None:
        sys.exit("cmux log: the entry cannot be empty")
    return entry["id"]


def do_log_list(info, args):
    entries = log.entries(info)[:args.last] if args.last else log.entries(info)
    if args.json:
        return json.dumps(entries, ensure_ascii=False, indent=1)
    return "\n\n".join(f"[{e['id']}] {log.stamp(e)}\n{e['text']}" for e in entries) or "(the log is empty)"


def do_log_delete(info, args):
    if not log.delete(info, args.id):
        sys.exit(f"cmux log: no entry with id {args.id!r}")
    return "ok"


def log_parser():
    p, common, sub = base("cmux-gtk log", log.__doc__.split("\n\n")[0])
    s = sub.add_parser("add", parents=[common], help="save a session summary; prints its id")
    s.add_argument("text", help="the summary, or - to read it from stdin")
    s.set_defaults(verb_run=do_log_add)
    s = sub.add_parser("list", parents=[common], help="show the log, newest first")
    s.add_argument("--last", type=int, default=0, help="only the newest N entries")
    s.add_argument("--json", action="store_true")
    s.set_defaults(verb_run=do_log_list, readonly=True)
    s = sub.add_parser("delete", parents=[common], help="delete an entry")
    s.add_argument("id")
    s.set_defaults(verb_run=do_log_delete)
    return p


def main(argv, which="tasks"):
    print(run((log_parser() if which == "log" else parser()).parse_args(argv)))
    return 0
