"""Settings: appearance (Ghostty theme and font), terminal, sidebar lines, notifications, browser and keyboard shortcuts."""
import shutil

from gi.repository import Adw, Gdk, Gtk

from . import theme
from .actions import ACTIONS, accels
from .feed import AGENTS, agent_hook_installed, hook_installed, set_agent_hook, set_hint_hook, set_hook

ENGINES = [("Google", "https://www.google.com/search?q=%s"), ("DuckDuckGo", "https://duckduckgo.com/?q=%s"),
           ("Bing", "https://www.bing.com/search?q=%s"), ("Kagi", "https://kagi.com/search?q=%s")]


def accel_label(names):
    return ", ".join(Gtk.accelerator_get_label(*Gtk.accelerator_parse(a)[1:]) for a in names if Gtk.accelerator_parse(a)[0]) or "—"


class SettingsDialog(Adw.PreferencesDialog):
    def __init__(self, app):
        super().__init__(title="Settings", search_enabled=True)
        self.app, self.settings = app, app.settings

        page = Adw.PreferencesPage(title="General", icon_name="cmux-preferences-system-symbolic")
        look = Adw.PreferencesGroup(title="Appearance", description="Defaults come from your Ghostty config, like cmux on macOS. "
                                    "Follow system switches between cmux Light and cmux Dark with the desktop.")
        names = ["Ghostty config", "Follow system (light/dark)"] + theme.theme_names()
        values = ["", theme.FOLLOW] + names[2:]
        current = self.settings["theme"]
        themes = Adw.ComboRow(title="Theme", model=Gtk.StringList.new(names), enable_search=True)
        # a custom light:/dark: pair shows as Follow system and is kept until another entry is picked
        themes.set_selected(values.index(current) if current in values else 1 if "light:" in current or "dark:" in current else 0)
        themes.connect("notify::selected", lambda row, _p: self.set("theme", values[row.get_selected()]))
        look.add(themes)
        font_row = Adw.ActionRow(title="Font", subtitle="Empty uses the Ghostty config")
        font = Gtk.FontDialogButton(dialog=Gtk.FontDialog(), valign=Gtk.Align.CENTER, use_font=True)
        font.set_font_desc(theme.font(app.theme, self.settings["font"]))
        picked = font.connect("notify::font-desc", lambda b, _p: self.set("font", b.get_font_desc().to_string()))
        reset = Gtk.Button(icon_name="cmux-edit-clear-symbolic", tooltip_text="Use the Ghostty config", valign=Gtk.Align.CENTER, css_classes=["flat"])

        def use_ghostty_font(_button):
            self.set("font", "")
            with font.handler_block(picked):  # showing the Ghostty font must not pin it as a choice
                font.set_font_desc(theme.font(app.theme))
        reset.connect("clicked", use_ghostty_font)
        font_row.add_suffix(font)
        font_row.add_suffix(reset)
        look.add(font_row)
        page.add(look)

        terminal = Adw.PreferencesGroup(title="Terminal")
        scrollback = Adw.SpinRow.new_with_range(0, 1_000_000, 1000)
        scrollback.set_title("Scrollback lines")
        scrollback.set_value(self.settings["scrollback"])
        scrollback.connect("notify::value", lambda row, _p: self.set("scrollback", int(row.get_value())))
        terminal.add(scrollback)
        page.add(terminal)

        sidebar = Adw.PreferencesGroup(title="Sidebar", description="Lines shown on each workspace card.")
        for key, title in (("sidebar_notification_text", "Latest notification text"), ("sidebar_git", "Git branch and directory"),
                           ("sidebar_pr", "Linked pull request (needs the gh CLI, signed in)"), ("sidebar_ports", "Listening ports")):
            sidebar.add(self.switch(key, title))
        page.add(sidebar)

        workspaces = Adw.PreferencesGroup(title="Workspaces")
        workspaces.add(self.switch("keep_terminals_on_workspace_close",
                                   "Closing a workspace leaves its terminals running (uses memory), so Reopen Closed Workspace can put them back (off: they end)"))
        page.add(workspaces)

        dock = Adw.PreferencesGroup(title="Dock")
        dock.add(self.switch("shared_dock", "One Dock for the window, shared by all workspaces (as on macOS); it starts from ~/.config/cmux/dock.json"))
        page.add(dock)

        notes = Adw.PreferencesGroup(title="Notifications")
        notes.add(self.switch("desktop_notifications", "Desktop pop-ups while cmux is in the background (off with sound on: sound only)"))
        notes.add(self.switch("notification_sound", "Play a sound for notifications and agent requests you are not looking at"))
        stuck = Adw.SpinRow.new_with_range(0, 600, 5)
        stuck.set_title("Warn when an agent has been working for (minutes)")
        stuck.set_subtitle("Once per run; 0 never warns")
        stuck.set_value(self.settings["agent_stuck_minutes"])
        stuck.connect("notify::value", lambda row, _p: self.set("agent_stuck_minutes", int(row.get_value())))
        notes.add(stuck)
        feed_row = Adw.SwitchRow(title="Answer Claude Code permission requests in the Feed",
                                 subtitle="Adds a PermissionRequest hook to ~/.claude/settings.json (a backup is kept). "
                                          "Other PermissionRequest hooks still run; without an answer here, Claude asks as usual.",
                                 active=hook_installed())

        def toggled(row, _pspec):
            try:
                set_hook(row.get_active())
            except (OSError, ValueError) as e:
                self.add_toast(Adw.Toast(title=str(e)))
        feed_row.connect("notify::active", toggled)
        notes.add(feed_row)
        hint_row = Adw.SwitchRow(title="Tell Claude Code about cmux",
                                 subtitle="A SessionStart hook in ~/.claude/settings.json tells Claude Code started in a cmux "
                                          "terminal about the Tasks board and `cmux-gtk tasks`. Elsewhere it says nothing.",
                                 active=self.settings["agent_hint"])

        def hint_toggled(row, _pspec):
            try:
                set_hint_hook(row.get_active())
            except (OSError, ValueError) as e:
                return self.add_toast(Adw.Toast(title=str(e)))
            self.set("agent_hint", row.get_active())
        hint_row.connect("notify::active", hint_toggled)
        notes.add(hint_row)
        for name, (label, binary, rel, _event, _timeout) in AGENTS.items():
            if not shutil.which(binary) and not agent_hook_installed(name):
                continue  # offered only for agents on this machine
            row = Adw.SwitchRow(title=f"Answer {label} permission requests in the Feed", subtitle=f"Adds a hook to ~/{rel}",
                                active=agent_hook_installed(name))

            def agent_toggled(row, _pspec, name=name):
                try:
                    set_agent_hook(name, row.get_active())
                except (OSError, ValueError) as e:
                    self.add_toast(Adw.Toast(title=str(e)))
            row.connect("notify::active", agent_toggled)
            notes.add(row)
        page.add(notes)

        browser = Adw.PreferencesGroup(title="Browser")
        engines = Adw.ComboRow(title="Search engine", model=Gtk.StringList.new([n for n, _u in ENGINES]))
        urls = [u for _n, u in ENGINES]
        engines.set_selected(urls.index(self.settings["search_engine"]) if self.settings["search_engine"] in urls else 0)
        engines.connect("notify::selected", lambda row, _p: self.set("search_engine", urls[row.get_selected()]))
        browser.add(engines)
        page.add(browser)
        self.add(page)

        keys = Adw.PreferencesPage(title="Keyboard Shortcuts", icon_name="cmux-input-keyboard-symbolic")
        group = Adw.PreferencesGroup(title="Keyboard Shortcuts", description="Click a shortcut to record a new one.")
        reset_all = Gtk.Button(label="Reset All", css_classes=["flat"], valign=Gtk.Align.CENTER)
        reset_all.connect("clicked", lambda _b: self.reset_shortcuts())
        group.set_header_suffix(reset_all)
        self.shortcut_rows = {}
        for name, label, _defaults in ACTIONS:
            row = Adw.ActionRow(title=label, activatable=True)
            value = Gtk.Label(label=accel_label(accels(self.settings, name)), css_classes=["dim-label", "numeric"])
            row.add_suffix(value)
            row.connect("activated", lambda _r, name=name, label=label: self.record(name, label))
            self.shortcut_rows[name] = value
            group.add(row)
        keys.add(group)
        self.add(keys)

    def switch(self, key, title):
        row = Adw.SwitchRow(title=title, active=self.settings[key])
        row.connect("notify::active", lambda r, _p: self.set(key, r.get_active()))
        return row

    def set(self, key, value):
        if self.settings[key] != value:
            self.settings[key] = value
            self.settings.save()
            self.app.apply_settings()

    def record(self, name, label):
        """A small dialog that takes the next key chord; Backspace clears the shortcut, Escape cancels."""
        dialog = Adw.AlertDialog(heading=label, body="Press the new shortcut. Backspace clears it, Escape cancels.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("default", "Use Default")
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)

        def pressed(_c, keyval, _code, state):
            mods = state & Gtk.accelerator_get_default_mod_mask()
            if keyval == Gdk.KEY_Escape and not mods:
                dialog.close()
            elif keyval == Gdk.KEY_BackSpace and not mods:
                self.save_shortcut(name, [])
                dialog.close()
            elif Gtk.accelerator_valid(keyval, mods) and not (Gdk.keyval_name(keyval) or "").endswith(("_L", "_R")):
                accel = Gtk.accelerator_name(keyval, mods)
                taken = next((l for n, l, _d in ACTIONS if n != name and accel in accels(self.settings, n)), None)
                if not mods & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK) \
                        and not Gdk.KEY_F1 <= keyval <= Gdk.KEY_F12:
                    dialog.set_body("Add Ctrl, Alt or Super: a bare key would steal typing from the terminal.")
                elif taken:
                    dialog.set_body(f"{accel_label([accel])} is already used by {taken}.")
                else:
                    self.save_shortcut(name, [accel])
                    dialog.close()
            return True

        keys.connect("key-pressed", pressed)
        dialog.add_controller(keys)
        dialog.connect("response", lambda _d, r: r == "default" and self.save_shortcut(name, None))
        dialog.present(self)

    def save_shortcut(self, name, value):
        if value is None:
            self.settings["shortcuts"].pop(name, None)
        else:
            self.settings["shortcuts"][name] = value
        self.settings.save()
        self.shortcut_rows[name].set_label(accel_label(accels(self.settings, name)))
        self.app.apply_settings()

    def reset_shortcuts(self):
        self.settings["shortcuts"] = {}
        self.settings.save()
        for name, value in self.shortcut_rows.items():
            value.set_label(accel_label(accels(self.settings, name)))
        self.app.apply_settings()

