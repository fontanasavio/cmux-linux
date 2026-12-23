"""The Dock (docs/dock.md): terminals and browsers beside the main area, with the same splits and tabs.

Each workspace's Dock is a screen named `cmux-dock` in that workspace, so the server keeps it across restarts.
`dock.json` (`.cmux/dock.json` up from the workspace's directory, else `~/.config/cmux/dock.json`) seeds a Dock that
was never opened; a project's config asks for trust first, again whenever it changes.
"""
import hashlib
import json
import os

from gi.repository import Adw, GLib, Gtk

from .conn import DOCK, dock_screen, ws_key
from .layouts import env_line, resolve


def find_config(cwd):
    """(path, base directory, is a project config) of the Dock config for `cwd`, or None."""
    current = cwd
    while current:
        path = os.path.join(current, ".cmux", "dock.json")
        if os.path.isfile(path):
            return path, current, True
        parent = os.path.dirname(current)
        current = None if parent == current else parent
    path = os.path.join(GLib.get_user_config_dir(), "cmux", "dock.json")
    return (path, os.path.expanduser("~"), False) if os.path.isfile(path) else None


def read_controls(path, base):
    """The valid controls of a dock.json, with cwd resolved against `base`. Raises ValueError for a broken file."""
    try:
        with open(path, encoding="utf-8") as f:
            controls = json.load(f).get("controls")
    except (OSError, ValueError, AttributeError) as e:
        raise ValueError(f"{path}: {e}") from None
    out = []
    for c in controls if isinstance(controls, list) else []:
        if not isinstance(c, dict):
            continue
        kind = "browser" if c.get("type") == "browser" else "terminal"
        text = {k: c.get(k) if isinstance(c.get(k), str) else None for k in ("id", "title", "command", "url")}
        if (kind == "terminal" and not text["command"]) or (kind == "browser" and not text["url"]):
            continue
        height = c.get("height") if isinstance(c.get("height"), (int, float)) and not isinstance(c.get("height"), bool) else None
        out.append({"kind": kind, **text, "cwd": resolve(c.get("cwd"), base), "height": height, "chrome": c.get("chrome") is not False,
                    "env": c.get("env") if isinstance(c.get("env"), dict) else None})
    return out


def stack_layout(controls):
    """Controls top to bottom as nested down-splits; a control's height sets its share, the rest share equally."""
    known = [c["height"] for c in controls if c["height"]]
    weights = [c["height"] or (sum(known) / len(known) if known else 1) for c in controls]

    def node(i):
        if i == len(controls) - 1:
            return {"type": "leaf", "cwd": controls[i]["cwd"]}
        ratio = min(max(weights[i] / sum(weights[i:]), 0.1), 0.9)
        return {"type": "split", "dir": "down", "ratio": round(ratio, 4), "a": {"type": "leaf", "cwd": controls[i]["cwd"]}, "b": node(i + 1)}
    return node(0)


def fingerprint(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class DockPanel(Gtk.Stack):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.content = Adw.Bin(vexpand=True, hexpand=True)
        self.empty = Adw.StatusPage(icon_name="sidebar-show-right-symbolic", title="Dock",
                                    description="Terminals and browsers that stay beside your work: logs, servers, tests.")
        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER)
        for label, fn in (("New Terminal", lambda: self.create("terminal")), ("New Browser", lambda: self.create("browser")),
                          ("Load dock.json", lambda: self.seed(force=True))):
            button = Gtk.Button(label=label, css_classes=["pill"] + (["suggested-action"] if label == "New Terminal" else []))
            button.connect("clicked", lambda _b, fn=fn: fn())
            buttons.append(button)
        self.load_button = buttons.get_last_child()
        self.empty.set_child(buttons)
        self.add_named(self.empty, "empty")
        self.add_named(self.content, "content")

    def shared(self):
        return bool(self.win.settings["shared_dock"])

    def config(self, ws):
        # The shared Dock starts from the personal config only (find_config(None) skips the project walk), as on macOS.
        return find_config(None if self.shared() else self.cwd(ws))

    def render(self, ws):
        """Show this workspace's Dock, or the window's shared one; returns the Dock screen or None."""
        if self.shared():
            ws = self.win.window_dock
        screen = ws and dock_screen(ws)
        self.set_visible_child_name("content" if screen else "empty")
        if screen is None and self.shared():
            self.load_button.set_visible(bool(self.config(None)))
            if not self.win.state.get("window_dock_seeded"):
                self.win.state["window_dock_seeded"] = True  # one automatic try per window, like a workspace's
                self.win.save_state()
                GLib.idle_add(lambda: self.seed(force=False) and False)
        elif screen is None and ws is not None:
            self.load_button.set_visible(bool(self.config(ws)))
            info = self.win.workspace_info(ws_key(ws))
            if not info.get("dock_seeded"):
                if self.win.meta.summary(ws)[0] is None:  # the terminal's directory is not known yet: look again shortly
                    return self.retry(ws) or screen
                info["dock_seeded"] = True  # one automatic try per workspace, even if trust is declined; the button retries
                self.win.save_state()
                GLib.idle_add(lambda: self.seed(force=False) and False)
        return screen

    def retry(self, ws):
        if getattr(self, "retrying", None) == ws["id"]:
            return
        self.retrying = ws["id"]

        def again():
            self.retrying = None
            if self.win.tree and self.win.active_ws() and self.win.active_ws()["id"] == ws["id"]:
                self.win.render_dock(self.win.active_ws())
            return GLib.SOURCE_REMOVE
        GLib.timeout_add(800, again)

    def cwd(self, ws):
        return self.win.meta.summary(ws)[0] or os.path.expanduser("~")

    def target(self, then):
        """The workspace that holds the Dock: the active one, or the shared Dock's own (made on first use)."""
        win = self.win
        if not self.shared():
            ws = win.active_ws()
            if ws is not None:
                win.workspace_info(ws_key(ws))["dock_seeded"] = True
                win.save_state()
                then(ws["id"], self.cwd(ws))
            return
        if win.window_dock is not None:
            return then(win.window_dock["id"], os.path.expanduser("~"))

        def created(msg):
            if not msg.get("ok"):
                return win.toast(msg.get("error") or "Could not open the Dock")
            win.state["window_dock"] = msg["data"]["key"]
            win.save_state()
            then(msg["data"]["workspace"], os.path.expanduser("~"))
        win.ctl.call("create-workspace", created, name="Dock")

    def create(self, kind, layout=None, then=None):
        """Make the Dock screen; the first pane starts with a terminal, or a browser when asked."""
        self.target(lambda workspace, cwd: self.make(workspace, cwd, kind, layout, then))

    def make(self, workspace, cwd, kind, layout, then):
        win = self.win

        def made(msg):
            if not msg.get("ok"):
                return win.toast(msg.get("error") or "Could not open the Dock")
            if then:
                return then(msg["data"]["panes"])
            if kind == "browser":
                first = msg["data"]["panes"][0]
                win.ctl.call("new-browser-tab", lambda r: r.get("ok") and win.close_surface(first["surface"], remember=False),
                             url="about:blank", pane=first["pane"])
            win.refresh()
        win.ctl.call("apply-layout", made, workspace=workspace, name=DOCK, layout=layout or {"type": "leaf", "cwd": cwd})

    def seed(self, force):
        """Build the Dock from dock.json. A workspace's Dock is seeded once; an emptied Dock stays empty unless asked."""
        ws, win = self.win.active_ws(), self.win
        found = (ws or self.shared()) and self.config(ws)
        if not found:
            if force:
                win.toast("No dock.json: add .cmux/dock.json to the project or ~/.config/cmux/dock.json")
            return
        path, base, project = found
        seen = fingerprint(path)  # what is shown below is what gets trusted
        try:
            controls = read_controls(path, base)
        except ValueError as e:
            return win.toast(f"Dock config: {e}")
        if not controls:
            return force and win.toast(f"{path} has no usable controls")
        trusted = win.settings.setdefault("trusted_docks", {})
        if project and trusted.get(path) != seen:
            return self.ask_trust(path, controls, seen)
        self.build(controls)

    def ask_trust(self, path, controls, seen):
        typed = [f"{c['title'] or c['id'] or c['kind']}: {c['command'] or c['url']}" for c in controls]
        dialog = Adw.AlertDialog(heading="Run this project's Dock?", body=f"{path} starts:\n" + "\n".join(typed))
        dialog.add_response("cancel", "Not Now")
        dialog.add_response("trust", "Trust and Run")
        dialog.set_response_appearance("trust", Adw.ResponseAppearance.SUGGESTED)

        def answered(_d, response):
            if response == "trust":
                self.win.settings["trusted_docks"][path] = seen  # changing the file asks again
                self.win.settings.save()
                self.build(controls)
        dialog.connect("response", answered)
        dialog.present(self.win)

    def build(self, controls):
        win = self.win

        def fill(panes):
            if len(panes) != len(controls):
                return win.toast("Dock: the server built a different layout")
            for leaf, control in zip(panes, controls, strict=True):
                if control["kind"] == "browser":
                    def opened(r, s=leaf["surface"], chrome=control["chrome"]):
                        if r.get("ok"):
                            win.close_surface(s, remember=False)
                            if not chrome:
                                win.hide_browser_chrome(r["data"]["surface"])
                    win.ctl.call("new-browser-tab", opened, url=control["url"], pane=leaf["pane"])
                    continue
                if control["title"]:
                    win.ctl.call("rename-surface", surface=leaf["surface"], name=control["title"])
                text = "; ".join(filter(None, [env_line(control["env"]), control["command"]]))
                win.ctl.call("send", surface=leaf["surface"], text=text + "\r")
            win.refresh()
        self.create("terminal", layout=stack_layout(controls), then=fill)

    def reload(self):
        """Replace this workspace's Dock with the dock.json contents."""
        ws = self.win.window_dock if self.shared() else self.win.active_ws()
        screen = ws and dock_screen(ws)
        if screen is None:
            return self.seed(force=True)
        for pane in screen["panes"]:
            for tab in pane.get("tabs", []):
                self.win.close_surface(tab["surface"], remember=False)
        GLib.timeout_add(300, lambda: self.seed(force=True) and False)
