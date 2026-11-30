#!/usr/bin/env python3
"""Agent permission hook for the cmux Feed (docs/feed.md): ask the cmux window, wait for its answer.

Claude Code calls it as a PermissionRequest hook. `--source <agent>` marks another agent's PreToolUse hook (Gemini,
Grok, Copilot, CodeBuddy, Factory, Qoder); the answer then goes back in the PreToolUse shape those agents read.

`--first <command>` (repeatable) runs other PermissionRequest hooks first with the same input, such as an automatic
reviewer: the first one that decides wins, unchanged. Only when none decides does the Feed ask the person, with
their messages as context. It decides nothing, and Claude shows its usual prompt, when the agent is not in a cmux
terminal, cmux is not running, or nobody answers in time.

Runs as a plain script (standard library only, no GTK), so it starts fast.
"""
import json
import os
import socket
import subprocess
import sys

WAIT_SECONDS = 110  # time the person has to answer in the Feed
FIRST_SECONDS = 300  # time each --first hook gets


def feed_socket():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/cmux-gtk-{os.getuid()}"
    return os.environ.get("CMUX_GTK_FEED_SOCKET") or os.path.join(runtime, "cmux-gtk", "feed.sock")


def ask(request, path):
    """The window's reply, or None when there is no answer."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(WAIT_SECONDS)
            sock.connect(path)
            sock.sendall((json.dumps(request) + "\n").encode())
            reply = b""
            while not reply.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                reply += chunk
        return json.loads(reply) if reply.strip() else None
    except (OSError, ValueError):
        return None


def decision_output(reply, source="claude"):
    """The agent's hook output for the window's reply; None to let the agent ask as usual.

    The reply may carry `updatedInput` (AskUserQuestion answers, an approved plan) and `updatedPermissions`
    (Always Allow's suggested rules, a mode change), which Claude Code applies, as with the Mac Feed."""
    if not isinstance(reply, dict) or reply.get("decision") not in ("allow", "deny"):
        return None
    message = str(reply.get("message") or ("Denied in the cmux Feed" if reply["decision"] == "deny" else ""))
    if source == "claude":
        decision = {"behavior": reply["decision"]}
        if reply["decision"] == "deny":
            decision["message"] = message
        for key in ("updatedInput", "updatedPermissions"):
            if reply.get(key):
                decision[key] = reply[key]
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}
    permission = reply["decision"]
    answers = (reply.get("updatedInput") or {}).get("answers") if isinstance(reply.get("updatedInput"), dict) else None
    if answers:  # these agents cannot take answers in the tool input: they get them as the reason, as on macOS
        permission = "deny"
        message = ("[cmux Feed] The user answered: " + "; ".join(f"{q}: {a}" for q, a in answers.items())
                   + ". Treat these as the user's response to your question; do not ask it again.")
    specific = {"hookEventName": "PreToolUse", "permissionDecision": permission}
    out = {"hookSpecificOutput": specific, "decision": "block" if permission == "deny" else "approve"}
    if message:
        specific["permissionDecisionReason"] = message
        out["reason"] = message
    if answers:
        specific["additionalContext"] = message
    return out


def decided(output):
    decision = isinstance(output, dict) and (output.get("hookSpecificOutput") or {}).get("decision")
    return isinstance(decision, dict) and decision.get("behavior") in ("allow", "deny")


def run_first(command, raw):
    """A chained hook's JSON output for the same input, or None when it printed nothing usable."""
    try:
        done = subprocess.run(command, shell=True, input=raw, capture_output=True, timeout=FIRST_SECONDS, check=False)  # noqa: S602  (the person's own hook command)
        text = done.stdout.decode("utf-8", "replace").strip()
        return json.loads(text) if text else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def firsts(argv):
    return [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "--first"]


def source_of(argv):
    return next((argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "--source"), "claude")


def main(argv=None):
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    argv = sys.argv[1:] if argv is None else argv
    source, context = source_of(argv), []
    for command in firsts(argv):
        output = run_first(command, raw)
        if decided(output):
            print(json.dumps(output))  # the first reviewer that decides wins, exactly as it answered
            return 0
        if isinstance(output, dict) and output.get("systemMessage"):
            context.append(str(output["systemMessage"]))
    base = {"systemMessage": " ".join(context)} if context else {}
    terminal = os.environ.get("CMUX_TUI_TERMINAL_ID")
    if terminal and os.path.exists(feed_socket()):
        event = "PermissionRequest" if source == "claude" else "PreToolUse"
        reply = ask({"agent": source, "event": event, "terminal_id": terminal, "context": context,
                     "session": os.environ.get("CMUX_TUI_SESSION_ID"), "payload": payload}, feed_socket())
        output = decision_output(reply, source)
        if output:
            print(json.dumps({**base, **output}))
            return 0
    if base:
        print(json.dumps(base))  # nobody decided: Claude asks in the terminal, showing the reviewers' messages
    return 0


if __name__ == "__main__":
    sys.exit(main())
