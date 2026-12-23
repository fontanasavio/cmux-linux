"""The application: settings, theme, shortcuts, and windows (one cmux-tui session each, restored at launch)."""
import argparse
import os
import shutil
import sys
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import theme  # noqa: E402
from .actions import ACTIONS, accels  # noqa: E402
from . import __version__  # noqa: E402
from .conn import reachable, socket_path  # noqa: E402
from .feed import FeedService, describe, kind_of, set_hint_hook  # noqa: E402
from .notifications import play_sound  # noqa: E402
from .sidebar import STRIPE_CSS  # noqa: E402
from .store import settings_file  # noqa: E402
from .window import Window  # noqa: E402

# CMUX_GTK_APP_ID gives a dev or test build its own single-instance identity, apart from the installed app.
APP_ID = os.environ.get("CMUX_GTK_APP_ID") or "com.cmuxterm.gtk"
if not Gio.Application.id_is_valid(APP_ID):
    raise SystemExit(f"cmux-gtk: invalid CMUX_GTK_APP_ID {APP_ID!r}")
# The server install.sh builds in this checkout (.build/cmux/cmux-tui/target), used when cmux-tui is not installed.
REPO_TARGET = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".build", "cmux", "cmux-tui", "target"))


def server_exe():
    candidates = [os.path.expanduser("~/.local/bin/cmux-tui")] + [os.path.join(REPO_TARGET, kind, "cmux-tui") for kind in ("release", "debug")]
    return os.environ.get("CMUX_TUI_BIN") or shutil.which("cmux-tui") or next((p for p in candidates if os.access(p, os.X_OK)), None)


def spawn_server(launcher, argv, path):
    """Run the server in its own systemd scope with OOMPolicy=continue. Left in the app's scope (where OOMPolicy is
    stop), one program in one terminal running out of memory makes systemd kill the window, the server and every terminal."""
    systemd = shutil.which("systemd-run")
    if not systemd or not os.path.isdir(os.path.join(GLib.get_user_runtime_dir(), "systemd")):
        return launcher.spawnv(argv)

    def exited(process, result):
        process.wait_finish(result)
        if not process.get_successful() and not reachable(path):  # no scope (systemd older than 253): run it directly
            launcher.spawnv(argv)

    launcher.spawnv([systemd, "--user", "--scope", "--collect", "--quiet", "--property=OOMPolicy=continue",
                     "--description=cmux-tui server and its terminals", "--", *argv]).wait_async(None, exited)


def start_server(session, path, ready):
    """Start `cmux-tui server start` when the session socket is missing, then call ready()."""
    if reachable(path):
        return ready()
    exe = server_exe()
    if exe is None:
        return ready()  # the window reports the missing socket
    try:
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_SILENCE)
        launcher.set_cwd(os.path.expanduser("~"))  # a terminal the server starts without a cwd opens here, not where cmux-gtk was run from
        # The server's terminals are Ghostty's, not VTE's. A VTE_VERSION inherited from a launch in GNOME Terminal makes
        # /etc/profile.d/vte-2.91.sh write its own PS0 before Ghostty's, and together they print "__ghostty_preexec_hook; }".
        launcher.unsetenv("VTE_VERSION")
        spawn_server(launcher, [exe, "server", "start", "--session", session], path)
    except GLib.Error as e:
        print(f"cmux: cannot start {exe}: {e.message}", file=sys.stderr)
        return ready()  # the window reports the missing session
    tries = [50]  # 5 seconds

    def poll():
        tries[0] -= 1
        if reachable(path) or tries[0] == 0:
            ready()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    GLib.timeout_add(100, poll)


class CliError(Exception):
    pass


def parse_args(argv):
    """The options of cmux-gtk, including the ones xdg-terminal-exec passes to a default terminal
    (-e, --working-directory, --title, --hold; see the desktop entry). Raises CliError instead of exiting, because
    the parse runs in the running instance for every launch."""
    parser = argparse.ArgumentParser(prog="cmux-gtk", add_help=False, exit_on_error=False,
                                     description="cmux for Linux: GTK windows for cmux-tui sessions")
    parser.add_argument("-h", "--help", action="store_true", help="show this help")
    parser.add_argument("--version", action="store_true", help="show the version")
    parser.add_argument("--session", help="cmux-tui session to open (default: the windows open at last quit, else main)")
    parser.add_argument("--socket", help="explicit session socket path (runs a separate, non-unique instance)")
    parser.add_argument("--working-directory", "--dir", help="open a new workspace in this directory")
    parser.add_argument("--title", help="name for the new workspace")
    parser.add_argument("--hold", action="store_true", help="keep the terminal open after the command ends")
    parser.add_argument("-e", "-x", "--command", nargs=argparse.REMAINDER, help="run this command in a new workspace")
    # Everything after -e/-x/--command, or after a bare `--` when no such flag came first, is the command, kept as typed:
    # argparse would stop at a `--` inside it (`-e git log -- file`) and leave the rest unparsed.
    flags = [i for i, a in enumerate(argv) if a in ("-e", "-x", "--command") or a.startswith("--command=")]
    cut = next((i for i, a in enumerate(argv) if a == "--"), None)
    command = None
    if flags and (cut is None or flags[0] < cut):
        first = flags[0]
        command = ([argv[first].partition("=")[2]] if argv[first].startswith("--command=") else []) + argv[first + 1:]
        argv = argv[:first]
    elif cut is not None:
        command, argv = argv[cut + 1:], argv[:cut]
    try:
        args, unknown = parser.parse_known_args(argv)
    except argparse.ArgumentError as e:
        raise CliError(str(e)) from None
    if unknown:
        raise CliError(f"unrecognized arguments: {' '.join(unknown)}")
    if command is not None:
        args.command = command
    if args.command == []:
        raise CliError("-e needs a command")
    args.help_text = parser.format_help()
    return args


class App(Adw.Application):
    def __init__(self, unique=True):
        # One instance: a second launch (Ctrl+Alt+T, Open in Terminal) hands its arguments to the running one.
        flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE | (0 if unique else Gio.ApplicationFlags.NON_UNIQUE)
        super().__init__(application_id=APP_ID, flags=flags)
        self.session = self.socket = self.feed = None
        self.started, self.unique = False, unique
        self.settings = settings_file()
        self.theme = theme.load(self.settings["theme"])
        self.connect("command-line", self.on_command_line)
        action = Gio.SimpleAction.new("open-notification", GLib.VariantType.new("(sx)"))
        action.connect("activate", lambda _a, param: self.open_notification(*param.unpack()))
        self.add_action(action)
        reply = Gio.SimpleAction.new("feed-reply", GLib.VariantType.new("(ss)"))
        reply.connect("activate", lambda _a, param: self.feed and self.feed.answer(*param.unpack()))
        self.add_action(reply)
        show_feed = Gio.SimpleAction.new("show-feed", None)
        show_feed.connect("activate", lambda *_: self.windows() and (self.windows()[0].present(), self.windows()[0].show_right("feed")))
        self.add_action(show_feed)

    def on_command_line(self, _app, cmdline):
        # The launching process waits for this exit status; an exception here would leave it hanging forever.
        try:
            return self.handle_command_line(cmdline)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            cmdline.printerr_literal(f"cmux-gtk: {e}\n")
            return 1

    def handle_command_line(self, cmdline):
        try:
            args = parse_args(cmdline.get_arguments()[1:])
        except CliError as e:
            cmdline.printerr_literal(f"cmux-gtk: {e}\n")
            return 2
        if args.help or args.version:
            cmdline.print_literal(args.help_text if args.help else f"cmux-gtk {__version__}\n")
            return 0
        here = cmdline.get_cwd() or os.path.expanduser("~")
        cwd = (os.path.abspath(os.path.join(here, os.path.expanduser(args.working_directory))) if args.working_directory
               else here if args.command else None)  # a command runs where it was launched, as in any terminal
        wants_terminal = bool(args.command or args.working_directory)
        if not self.started:
            self.started = True
            self.session, self.socket = args.session, args.socket
            self.start(then=(lambda win: win.open_terminal(cwd, args.command, args.title, args.hold)) if wants_terminal else None)
        else:
            win = self.get_active_window() or next(iter(self.windows()), None)
            if win is None:
                self.open_window(self.session or "main", self.socket,
                                 then=lambda w: w.open_terminal(cwd or os.path.expanduser("~"), args.command, args.title, args.hold))
            else:  # a launch while running asks for a new terminal, like a second Ctrl+Alt+T in any terminal
                win.open_terminal(cwd or os.path.expanduser("~"), args.command, args.title, args.hold)
        return 0

    def start(self, then=None):
        # The Feed socket belongs to the single app instance; a --socket dev instance must not take it over.
        if self.unique or os.environ.get("CMUX_GTK_FEED_SOCKET"):
            self.feed = FeedService(self)
        if self.unique:  # the installed app keeps Claude Code's hint hook as Settings says; a dev instance leaves it alone
            try:
                set_hint_hook(self.settings["agent_hint"])
            except (OSError, ValueError) as e:  # an unreadable ~/.claude/settings.json is never overwritten
                print(f"cmux: agent hint: {e}", file=sys.stderr)
        css = Gtk.CssProvider()
        css.load_from_path(os.path.join(os.path.dirname(__file__), "style.css"))
        stripes = Gtk.CssProvider()
        stripes.load_from_string(STRIPE_CSS)
        for provider in (css, stripes):
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(os.path.join(os.path.dirname(__file__), "icons"))
        self.apply_settings()
        if self.socket or self.session:
            return self.open_window(self.session or "main", self.socket, then)
        for index, session in enumerate(self.settings["windows"] or ["main"]):
            self.open_window(session, then=then if index == 0 else None)

    def windows(self):
        return [w for w in self.get_windows() if isinstance(w, Window) and not w.closed]

    def open_window(self, session, path=None, then=None):
        path = path or socket_path(session)
        self.hold()

        def ready():
            try:
                win = Window(self, session, path)
                win.present()
                self.remember()
                if then:
                    then(win)
            finally:
                self.release()
        self.ensure_server(session, path, ready)

    def ensure_server(self, session, path, ready):
        if self.socket:  # an explicit --socket names a server we cannot start; only reconnect to it
            return ready()
        start_server(session, path, ready)

    def new_window(self):
        """A Mac window has its own workspaces; here that is its own cmux-tui session."""
        base, taken = self.session or "main", {w.session for w in self.windows()}
        n = 2
        while f"{base}-{n}" in taken:
            n += 1
        self.open_window(f"{base}-{n}")

    def remember(self, closing=None):
        sessions = [w.session for w in self.windows() if w is not closing]
        if sessions and not self.socket:
            self.settings["windows"] = sessions
            self.settings.save()

    def on_window_closed(self, win):
        self.remember(closing=win)  # the last window stays remembered, so the next launch reopens it

    def quit(self):
        self.remember()
        for win in self.windows():  # Quit does not send close-request
            win.flush_pending_state()
            win.save_geometry()
        if self.feed:
            self.feed.stop()
        super().quit()

    def on_feed_request(self, item):
        """A permission request arrived: show it, and notify when no cmux window is in front."""
        self.on_feed_changed()
        if any(w.is_active() for w in self.windows()):
            return
        if self.settings["notification_sound"]:
            play_sound()
        if not self.settings["desktop_notifications"]:
            return
        payload, agent = item["request"]["payload"], str(item["request"].get("agent", "Agent")).title()
        tool, detail = describe(payload)
        kind = kind_of(payload)
        note = Gio.Notification.new({"plan": f"{agent} finished planning", "question": f"{agent} is asking"}.get(kind, f"{agent} wants to use {tool}"))
        if detail:
            note.set_body(detail)
        note.set_priority(Gio.NotificationPriority.HIGH)
        note.set_default_action("app.show-feed")
        if kind != "question":  # questions are answered in the Feed, where the options are
            for label, decision in (("Keep Planning", "deny"), ("Approve", "allow")) if kind == "plan" else (("Deny", "deny"), ("Allow", "allow")):
                note.add_button_with_target(label, "app.feed-reply", GLib.Variant("(ss)", (item["id"], decision)))
        self.send_notification(f"cmux-feed-{item['id']}", note)

    def on_feed_changed(self):
        for win in self.windows():
            win.on_feed_changed()

    def open_notification(self, session, nid):
        win = next((w for w in self.windows() if w.session == session), None)
        if win:
            win.open_notification(nid)

    def apply_settings(self):
        manager = Adw.StyleManager.get_default()
        if not getattr(self, "dark_hooked", False):  # restyle live when the desktop flips light/dark
            self.dark_hooked = True
            manager.connect("notify::dark", self.on_dark_changed)
        self.applying = True  # our own scheme changes below also notify `dark`
        try:
            manager.set_color_scheme(Adw.ColorScheme.DEFAULT)  # read the desktop preference for `theme = light:A,dark:B`
            self.theme = theme.load(self.settings["theme"], manager.get_dark())
            if not theme.follows_system(self.settings["theme"]):  # following keeps DEFAULT so the chrome tracks the desktop
                manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK if theme.is_dark(self.theme) else Adw.ColorScheme.FORCE_LIGHT)
        finally:
            self.applying = False
        for name, _label, _defaults in ACTIONS:
            self.set_accels_for_action(f"win.{name}", accels(self.settings, name))
        padding = [int(v) if v.isdigit() else 2 for v in (str(self.theme.get(k, "2")).split(",")[0].strip() for k in ("window-padding-y", "window-padding-x"))]
        if getattr(self, "padding_css", None) is None:
            self.padding_css = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.padding_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.padding_css.load_from_string(f"vte-terminal {{ padding: {padding[0]}px {padding[1]}px; }}")  # Ghostty window-padding
        for win in self.windows():
            win.apply_settings()

    def on_dark_changed(self, _manager, _pspec):
        if not self.applying and theme.follows_system(self.settings["theme"]):
            self.apply_settings()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # An explicit socket is a private dev or test session: never hand it to (or take launches from) the running app.
    unique = not any(a == "--socket" or a.startswith("--socket=") for a in argv)
    return App(unique).run([sys.argv[0], *argv])
