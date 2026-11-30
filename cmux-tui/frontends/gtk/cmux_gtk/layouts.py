"""cmux.json `workspace` commands: a named workspace built from a split layout of terminals and browsers.

Same schema as the Mac app's CmuxWorkspaceDefinition: name, cwd, color, env, setup, and a layout of
{direction: horizontal|vertical, split, children: [a, b]} nodes and {pane: {surfaces: [...]}} leaves, where a
surface is {type: terminal|browser, name, command, cwd, url, focus}. Commands are typed into interactive shells,
as on the Mac, so the shell stays when the command ends.
"""
import os
import re
import shlex

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def resolve(path, base):
    if not isinstance(path, str) or not path.strip():
        return base
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else os.path.normpath(os.path.join(base, path))


def env_line(env):
    """`export A='1' B='2'` for a workspace's shells; None when there is nothing valid to export."""
    pairs = [f"{k}={shlex.quote(str(v))}" for k, v in (env or {}).items() if isinstance(k, str) and ENV_NAME.match(k)]
    return "export " + " ".join(pairs) if pairs else None


def plan(definition, base):
    """Validate a workspace definition. Returns (server declarative layout, surfaces of each leaf in leaf order, cwd).
    Raises ValueError with a message for the person."""
    if not isinstance(definition, dict):
        raise ValueError("`workspace` must be an object")
    cwd = resolve(definition.get("cwd"), base)
    panes = []

    def surface(raw):
        if not isinstance(raw, dict) or raw.get("type", "terminal") not in ("terminal", "browser", "project"):
            raise ValueError("a surface needs `type` terminal or browser")
        text = {k: raw.get(k) if isinstance(raw.get(k), str) and raw.get(k).strip() else None for k in ("name", "command", "url")}
        kind = "browser" if raw.get("type") == "browser" else "terminal"  # shortcut: `project` surfaces open as terminals
        return {"kind": kind, **text, "cwd": resolve(raw.get("cwd"), cwd), "focus": raw.get("focus") is True,
                "url": text["url"] or "about:blank"}

    def walk(node):
        if not isinstance(node, dict) or ("pane" in node) == ("direction" in node):
            raise ValueError("each layout node needs either `pane` or `direction`")
        if "pane" in node:
            surfaces = node["pane"].get("surfaces") if isinstance(node["pane"], dict) else None
            if not isinstance(surfaces, list) or not surfaces:
                raise ValueError("each pane needs at least one surface")
            panes.append([surface(s) for s in surfaces])
            return {"type": "leaf", "cwd": panes[-1][0]["cwd"]}
        if node["direction"] not in ("horizontal", "vertical"):
            raise ValueError("`direction` must be horizontal or vertical")
        children = node.get("children")
        if not isinstance(children, list) or len(children) != 2:
            raise ValueError("a split needs exactly 2 children")
        ratio = node.get("split", 0.5)
        ratio = min(max(float(ratio), 0.1), 0.9) if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) else 0.5
        # horizontal lays children side by side, as Bonsplit does
        return {"type": "split", "dir": "right" if node["direction"] == "horizontal" else "down", "ratio": ratio,
                "a": walk(children[0]), "b": walk(children[1])}

    layout = definition.get("layout")
    return walk(layout if layout is not None else {"pane": {"surfaces": [{"type": "terminal"}]}}), panes, cwd


def build(win, definition, base):
    """Create the workspace on the server, fill its panes, focus the requested surface and select it."""
    try:
        layout, panes, _cwd = plan(definition, base)
    except (ValueError, TypeError) as e:
        return win.toast(f"cmux.json workspace: {e}")
    name = definition.get("name") if isinstance(definition.get("name"), str) else ""
    exports = env_line(definition.get("env"))
    setup = definition.get("setup") if isinstance(definition.get("setup"), str) and definition["setup"].strip() else None
    ctl = win.ctl

    def created(msg):
        if not msg.get("ok"):
            return win.toast(msg.get("error") or "Could not create the workspace")
        data = msg["data"]
        info = win.workspace_info(data["key"])
        if isinstance(definition.get("color"), str):
            info["color"] = definition["color"]
        if exports:
            info["bootstrap"] = exports  # later terminals in this workspace get the same environment
        win.save_state()
        ctl.call("apply-layout", lambda r: laid_out(r, data["index"]), workspace=data["workspace"], layout=layout)

    def laid_out(msg, index):
        if not msg.get("ok"):
            return win.toast(msg.get("error") or "Could not apply the layout")
        if len(msg["data"]["panes"]) != len(panes):  # never type a command into the wrong pane
            return win.toast("cmux.json workspace: the server built a different layout")
        focus, first_terminal = None, True
        for leaf, surfaces in zip(msg["data"]["panes"], panes, strict=True):
            pane, starter = leaf["pane"], leaf["surface"]
            for position, spec in enumerate(surfaces):
                if spec["focus"]:
                    focus = (pane, position)
                lines = [exports] if exports and spec["kind"] == "terminal" else []
                if first_terminal and spec["kind"] == "terminal":
                    lines += [setup] if setup else []
                    first_terminal = False
                lines += [spec["command"]] if spec["command"] else []
                if position == 0 and spec["kind"] == "terminal":
                    fill(starter, spec, lines)
                elif spec["kind"] == "terminal":
                    ctl.call("new-tab", lambda r, spec=spec, lines=lines: r.get("ok") and fill(r["data"]["surface"], spec, lines),
                             pane=pane, cwd=spec["cwd"])
                else:
                    ctl.call("new-browser-tab", url=spec["url"], pane=pane)
            if surfaces[0]["kind"] == "browser":  # the leaf started with a terminal; the browser replaces it
                win.close_surface(starter, remember=False)
        ctl.call("select-workspace", index=index)
        if focus:
            ctl.call("focus-pane", pane=focus[0])
            ctl.call("select-tab", pane=focus[0], index=focus[1])

    def fill(surface, spec, lines):
        if spec["name"]:
            ctl.call("rename-surface", surface=surface, name=spec["name"])
        if lines:
            ctl.call("send", surface=surface, text="; ".join(lines) + "\r")

    ctl.call("create-workspace", created, **({"name": name} if name else {}))
