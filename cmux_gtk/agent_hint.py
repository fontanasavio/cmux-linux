#!/usr/bin/env python3
"""Claude Code SessionStart hook: tells an agent started in a cmux terminal what this app adds (the Tasks board) and
where its guide is. Outside a cmux terminal it prints nothing, so the agent sees no difference.

Runs as a plain script (standard library only, no GTK), so it starts fast. Installed by feed.set_hint_hook.
"""
import json
import os
import subprocess
import sys

HINT = ("cmux-gtk: this terminal is in cmux for Linux. Its workspace has a Tasks board (kanban columns To do, "
        "In progress, Done) shown beside the terminal; when the user mentions cards, tasks or the board, they mean it. "
        "Read it with `cmux-gtk tasks list` (`--json` for scripts) and change it with `cmux-gtk tasks "
        "add|update|move|resolve|delete` (a card by its number, as in `cmux-gtk tasks move 2 done`, or by id); "
        "`cmux-gtk tasks --help` lists every option. Change cards only when the user asks. When the user has you start a "
        "card, run `cmux-gtk tasks claim N --agent claude` (use your own name): it goes to In progress with a chip that "
        "opens this terminal, and another agent cannot take it. `cmux-gtk tasks release N` drops the claim. "
        "Beside the board there is a Log of session summaries: `cmux-gtk log add \"…\"` saves one (what was done, "
        "decisions, what is left; `-` reads stdin) and `cmux-gtk log list --last 3` reads them. Write to the Log only "
        "when the user asks to save or wrap up the session.")


def recent_log():
    """The newest Log entries of this workspace, so a new session starts where the last one stopped ("" if none)."""
    launcher = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cmux-gtk")
    try:
        done = subprocess.run([sys.executable, launcher, "log", "list", "--last", "3"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = done.stdout.strip()
    return "" if done.returncode or not text or text.startswith("(") else text


def output(environ):
    """The hook's JSON object, or None outside a cmux terminal."""
    if not environ.get("CMUX_TUI_SOCKET"):
        return None
    log = recent_log()
    context = HINT + (f"\n\nLast entries of this workspace's Log (newest first), from earlier sessions:\n{log}" if log else "")
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}


def record_transcript(payload, environ):
    """Remember which transcript belongs to this terminal, so Copy Code finds the right session (codeblocks.py)."""
    try:
        path = json.loads(payload).get("transcript_path")
        if path and environ.get("CMUX_TUI_TERMINAL_ID"):
            import codeblocks  # next to this script, which is sys.path[0]
            target = codeblocks.record_path(environ["CMUX_TUI_TERMINAL_ID"])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(path)
    except (ValueError, OSError, AttributeError, ImportError):
        pass  # the hint matters more than this


def main():
    record_transcript(sys.stdin.read(), os.environ)  # take the payload, so Claude Code's write never meets a closed pipe
    hint = output(os.environ)
    if hint:
        print(json.dumps(hint))
    return 0  # never stop Claude Code from starting


if __name__ == "__main__":
    sys.exit(main())
