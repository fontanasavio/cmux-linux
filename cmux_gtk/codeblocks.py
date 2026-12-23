"""The code and queries an agent answered with, taken from its transcript instead of the screen, so copying them
gives the exact text: no indent, no wrapped lines, no box characters.

Claude Code keeps every session as JSON lines. Its SessionStart hook (agent_hint.py) records which transcript belongs to
which terminal; for a session started before that, the newest transcript of the terminal's directory is used.
"""
import glob
import json
import os
import re

TAIL_BYTES = 8 * 1024 * 1024  # a transcript can pass 70 MB; the last answer is at its end, and this runs on the UI thread

FENCE = re.compile(r"^([ \t]*)(`{3,}|~{3,})[ \t]*([\w+#.-]*)[^\n]*\n(.*?)\n?[ \t]*\2[ \t]*$", re.M | re.S)
INLINE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
URL = re.compile(r"https?://[^\s<>\"'`\[\]()]*[^\s<>\"'`\[\]().,;:!?*_]")


def state_dir():
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "cmux-gtk", "transcripts")


def record_path(terminal_id):
    return os.path.join(state_dir(), re.sub(r"[^\w.-]", "_", terminal_id))


def transcript_for(terminal_ids, cwd):
    """The transcript file of the agent in a terminal: the one its hook recorded, else the newest in the directory's project."""
    for terminal_id in terminal_ids:
        try:
            with open(record_path(terminal_id), encoding="utf-8") as f:
                path = f.read().strip()
        except OSError:
            continue
        if os.path.isfile(path):
            return path
    if cwd:
        folder = os.path.expanduser(os.path.join("~/.claude/projects", re.sub(r"[^A-Za-z0-9]", "-", cwd)))
        files = glob.glob(os.path.join(folder, "*.jsonl"))
        if files:
            return max(files, key=os.path.getmtime)
    return None


def last_answer(path):
    """The text the assistant wrote since the person's last message, in order (tool calls and thinking left out)."""
    texts = []
    try:
        with open(path, "rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - TAIL_BYTES)
            f.seek(start)
            data = f.read()
    except OSError:
        return ""
    if start:  # the first line is cut in half
        data = data.split(b"\n", 1)[-1]
    for line in data.decode("utf-8", "replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        message = row.get("message") if isinstance(row, dict) else None
        if not isinstance(message, dict) or row.get("isSidechain"):
            continue
        content = message.get("content")
        if row.get("type") == "assistant" and isinstance(content, list):
            texts += [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip()]
        elif row.get("type") == "user":
            answers = isinstance(content, list) and content and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            if not answers and not row.get("isMeta"):
                texts = []  # a new message from the person starts a new answer
    return "\n\n".join(texts)


def _block(m):
    indent, code = m.group(1), m.group(4)
    if indent:
        code = "\n".join(line[len(indent):] if line.startswith(indent) else line.lstrip() for line in code.split("\n"))
    return m.group(3), code


def blocks(text):
    """[(language, code)] for each fenced block, indentation of the fence removed, in order."""
    return [_block(m) for m in FENCE.finditer(text)]


def snippets(text):
    """[(title, value)] of what a person copies from an answer: the code blocks, then the links, then the `inline code`
    (commands, paths, names) outside those blocks. Each value once."""
    found = []
    for lang, code in blocks(text):
        lines = code.count("\n") + 1
        found.append((f"{lang or 'code'} · {lines} line{'s' if lines != 1 else ''}", code))
    prose = FENCE.sub("\n", text)
    found += [("link", url) for url in URL.findall(prose)]
    found += [("inline", value.strip()) for value in INLINE.findall(prose) if value.strip()]
    seen = set()
    return [(title, value) for title, value in found if value and not (value in seen or seen.add(value))]
