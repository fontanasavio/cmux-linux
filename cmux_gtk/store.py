"""Frontend-local JSON files: settings, and per-session view state the server does not keep (descriptions, colors, browser URLs)."""
import json
import os
import re
import sys

from gi.repository import GLib

SETTINGS_DEFAULTS = {
    "theme": "",  # empty: the Ghostty config's theme
    "font": "",  # empty: the Ghostty config's font-family and font-size
    "scrollback": 10000,
    "desktop_notifications": True,
    "notification_sound": True,
    "shared_dock": False,
    "sidebar_notification_text": True,
    "sidebar_git": True,
    "sidebar_pr": True,
    "sidebar_ports": True,
    "search_engine": "https://www.google.com/search?q=%s",
    "shortcuts": {},  # action name -> list of GTK accelerators, overriding actions.ACTIONS
    "sidebar_width": 260,
    "right_width": 420,
    "tasks_pinned": False,  # the Tasks panel keeps its width: its divider cannot be dragged
    "tasks_view": "columns",  # or "list"
    "trusted_docks": {},  # project dock.json path -> sha256 of the content the person trusted
    "windows": [],  # sessions open at quit, reopened at launch
}


class JsonFile(dict):
    def __init__(self, path, defaults):
        super().__init__(json.loads(json.dumps(defaults)))
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, dict):
            self.update(saved)
        elif os.path.exists(path):
            print(f"cmux: ignoring unreadable {path}; it will be rewritten on the next change", file=sys.stderr)

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"  # one per process: several cmux-gtk processes can save at once
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self, f, indent=1)
        os.replace(tmp, self.path)


def settings_file():
    return JsonFile(os.path.join(GLib.get_user_config_dir(), "cmux-gtk", "settings.json"), SETTINGS_DEFAULTS)


def state_file(session):
    name = re.sub(r"[^\w.-]", "_", session)
    return JsonFile(os.path.join(GLib.get_user_state_dir(), "cmux-gtk", f"{name}.json"), {"workspaces": {}, "groups": {}, "browser_urls": {}})
