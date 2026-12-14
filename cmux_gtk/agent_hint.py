#!/usr/bin/env python3
"""Claude Code SessionStart hook: tells an agent started in a cmux terminal what this app adds (the Tasks board) and
where its guide is. Outside a cmux terminal it prints nothing, so the agent sees no difference.

Runs as a plain script (standard library only, no GTK), so it starts fast. Installed by feed.set_hint_hook.
"""
import json
import os
import sys

HINT = ("cmux-gtk: this terminal is in cmux for Linux. Its workspace has a Tasks board (kanban columns To do, "
        "In progress, Done) shown beside the terminal; when the user mentions cards, tasks or the board, they mean it. "
        "Read it with `cmux-gtk tasks list` (`--json` for scripts) and change it with `cmux-gtk tasks "
        "add|update|move|resolve|delete` (a card by its number, as in `cmux-gtk tasks move 2 done`, or by id); "
        "`cmux-gtk tasks --help` lists every option. Change cards only when the user asks.")


def output(environ):
    """The hook's JSON object, or None outside a cmux terminal."""
    if not environ.get("CMUX_TUI_SOCKET"):
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": HINT}}


def main():
    sys.stdin.read()  # take the payload, so Claude Code's write never meets a closed pipe
    hint = output(os.environ)
    if hint:
        print(json.dumps(hint))
    return 0  # never stop Claude Code from starting


if __name__ == "__main__":
    sys.exit(main())
