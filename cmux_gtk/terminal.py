"""One VTE widget mirroring one server PTY surface: attach stream in, input and size reports out."""
import base64

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Vte", "3.91")
from gi.repository import Gdk, GLib, Gtk, Vte  # noqa: E402

from . import theme  # noqa: E402
from .conn import DEAD, Conn  # noqa: E402

PCRE2_CASELESS, PCRE2_MULTILINE = 0x8, 0x400
URL_PATTERN = r"(?:https?|file)://[^\s<>\"'`]*[^\s<>\"'`.,;:!?)\]]"
BRACKETED_PASTE = ("\x1b[200~", "\x1b[201~")
MODS = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK


class Term(Vte.Terminal):
    kind = "pty"

    def __init__(self, win, surface):
        super().__init__(hexpand=True, vexpand=True, allow_hyperlink=True, audible_bell=False,
                         scrollback_lines=win.settings["scrollback"], context_menu_model=win.terminal_menu)
        self.win, self.surface, self.pane, self.size = win, surface, None, None
        self.user_input, self.find_text, self.scale, self.closing, self.gone, self.conn = False, None, 1.0, False, False, DEAD
        self.connect("commit", self.on_commit)
        events = Gtk.EventControllerLegacy(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        events.connect("event", self.on_input_event)
        self.add_controller(events)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        self.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda *_: win.on_surface_focus(self))
        self.add_controller(focus)
        click = Gtk.GestureClick(button=1, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self.on_click)
        self.add_controller(click)
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", lambda _t, files, _x, _y: self.win.drop_files(self, [f.get_path() for f in files.get_files() if f.get_path()]) or True)
        self.add_controller(drop)
        tag = self.match_add_regex(Vte.Regex.new_for_match(URL_PATTERN, -1, PCRE2_MULTILINE), 0)
        self.match_set_cursor_name(tag, "pointer")
        # The size report belongs to this view's own attach connection; a hidden view releases it (spec/commands.md#sizing).
        self.connect("map", lambda *_: self.get_width() > 0 and self.report_size())
        self.connect("unmap", lambda *_: self.release_size())
        self.restyle()
        self.attach()

    def attach(self):
        try:
            self.conn = Conn(self.win.path, self.on_event, self.on_stream_closed)
        except (GLib.Error, OSError) as e:  # shown in the terminal instead of breaking the window's render
            self.conn = DEAD
            return self.feed(f"\r\ncmux: {getattr(e, 'message', e)}\r\n".encode())
        self.size = None  # a new stream is a new view; it reports its own size
        self.conn.call("attach-surface", self.on_attached, surface=self.surface)
        if self.get_mapped() and self.get_width() > 0:
            self.report_size()

    def on_stream_closed(self):
        if not self.closing:
            self.feed(b"\r\n\x1b[2m[stream closed]\x1b[0m\r\n")

    def restyle(self):
        cfg, win = self.win.app.theme, self.win
        self.set_font(theme.font(cfg, win.settings["font"]))
        self.set_font_scale(self.scale)
        palette = [theme.rgba(cfg["palette"].get(i)) for i in range(16)]
        self.set_colors(theme.rgba(cfg["foreground"]), theme.rgba(cfg["background"]), palette if all(palette) else None)
        self.set_color_cursor(theme.rgba(cfg.get("cursor-color")))
        self.set_color_cursor_foreground(theme.rgba(cfg.get("cursor-text")))
        self.set_color_highlight(theme.rgba(cfg.get("selection-background")))
        self.set_color_highlight_foreground(theme.rgba(cfg.get("selection-foreground")))
        self.set_cursor_shape({"bar": Vte.CursorShape.IBEAM, "underline": Vte.CursorShape.UNDERLINE}.get(
            cfg.get("cursor-style"), Vte.CursorShape.BLOCK))
        blink = cfg.get("cursor-style-blink")
        self.set_cursor_blink_mode({"true": Vte.CursorBlinkMode.ON, "false": Vte.CursorBlinkMode.OFF}.get(
            blink, Vte.CursorBlinkMode.SYSTEM))
        self.set_scrollback_lines(win.settings["scrollback"])

    # Input ---------------------------------------------------------------

    def on_input_event(self, _controller, _event):
        if not self.user_input:
            self.user_input = True
            GLib.idle_add(self._input_done, priority=GLib.PRIORITY_HIGH)
        return False

    def _input_done(self):
        self.user_input = False
        return GLib.SOURCE_REMOVE

    def on_key(self, _controller, keyval, _code, state):
        # Ctrl+C with text selected copies it and drops the selection, so the next Ctrl+C interrupts as usual.
        if keyval in (Gdk.KEY_c, Gdk.KEY_C) and state & MODS == Gdk.ModifierType.CONTROL_MASK and self.get_has_selection():
            self.copy()
            self.unselect_all()
            return True
        return False

    def on_commit(self, _term, text, _size):
        # VTE answers terminal queries (cursor position, device attributes, colors) by itself, but the server's terminal
        # already answered them, so a second reply would reach the program. Replies start with ESC and arrive while VTE
        # parses output; escape sequences pass only while a key, mouse or paste event is being handled. Plain text (IME) always passes.
        # Bracketed-paste markers always pass: VTE's own pastes (middle-click, Shift+Insert) commit them after the event, and
        # without them a TUI such as Claude Code reads each pasted newline as Enter and sends the message in pieces.
        if text.startswith("\x1b") and not self.user_input and not text.startswith(BRACKETED_PASTE):
            return
        self.conn.call("send", surface=self.surface, text=text)  # input is size activity, so it goes on this view's connection

    def on_click(self, gesture, _n, x, y):
        if not gesture.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return
        url = self.check_hyperlink_at(x, y) or self.check_match_at(x, y)[0]
        if url:  # Mac: ⌘-click opens the link in the cmux browser
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.win.open_url(url)

    def paste(self):
        self.get_clipboard().read_text_async(None, self._on_paste)

    def _on_paste(self, clipboard, result):
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error:
            return
        if text:
            self.user_input = True
            self.paste_text(text)  # applies bracketed-paste mode; commits synchronously
            self.user_input = False

    def insert(self, text):
        """Type text at the prompt without running it, like a paste."""
        self.user_input = True
        self.paste_text(text)
        self.user_input = False

    def copy(self):
        self.copy_clipboard_format(Vte.Format.TEXT)

    def text(self, scrollback):
        """The visible screen, or everything kept in the scrollback too, as plain text without trailing blanks. The
        selection is borrowed to read the scrollback, so it is cleared afterwards."""
        if scrollback:
            self.select_all()
            text = self.get_text_selected(Vte.Format.TEXT) or ""
            self.unselect_all()
        else:
            text = (self.get_text_format(Vte.Format.TEXT) or "")
        return "\n".join(line.rstrip() for line in text.rstrip().splitlines())

    def selection(self):
        return self.get_text_selected(Vte.Format.TEXT) if self.get_has_selection() else ""

    # Server stream -------------------------------------------------------

    def on_attached(self, msg):
        if not msg.get("ok"):
            self.feed(f"\r\ncmux: {msg.get('error')}\r\n".encode())

    def on_event(self, ev):
        kind = ev["event"]
        if kind == "vt-state":
            self.apply_colors(ev.get("colors"))
            self.replay(ev["cols"], ev["rows"], ev["data"])
        elif kind == "output":
            self.feed(base64.b64decode(ev["data"]))
        elif kind == "resized":  # the server sends a fresh replay at the new size; drop the old mirror
            self.replay(ev["cols"], ev["rows"], ev["replay"])
        elif kind == "colors-changed":
            self.apply_colors(ev)
        elif kind == "detached" and ev.get("surface") in (None, self.surface):
            # spec/events.md: an absent or unknown reason is `network`, and the client reconnects. A stream that fell
            # behind ends with `detached` alone (the `overflow` that follows never arrives), so this is the only signal.
            if ev.get("reason") in ("disconnected-by", "host-shutdown"):
                self.feed(b"\r\n\x1b[2m[detached]\x1b[0m\r\n")
            elif ev.get("scope") == "view":
                self.conn.call("reattach-view", surface=self.surface)
            else:
                self.reattach()
        elif kind == "overflow" and ev.get("surface") in (None, self.surface):
            self.reattach()  # the server dropped this stream because it fell behind; the spec says reattach

    def reattach(self):
        self.closing = True
        self.conn.close()
        self.closing = False
        # shortcut: fixed 200 ms retry; if a surface keeps overflowing this loops, add backoff then.
        GLib.timeout_add(200, self._reattach_now)

    def _reattach_now(self):
        if not self.gone:
            self.attach()
        return GLib.SOURCE_REMOVE

    def replay(self, cols, rows, data):
        # A replay only fits the grid it was captured at. Fed into a VTE of another size (one not yet on screen is
        # 80x24), its line feeds scroll into history and the prompt lands mid-screen once the widget grows.
        self.reset(True, True)
        if (self.get_column_count(), self.get_row_count()) != (cols, rows):
            self.set_size(cols, rows)
        self.feed(base64.b64decode(data))

    def apply_colors(self, colors):
        """Colors a program set through OSC 10/11 override the theme until it resets them."""
        for key, setter in (("fg", self.set_color_foreground), ("bg", self.set_color_background)):
            color = theme.rgba(colors and colors.get(key))
            if color:
                setter(color)

    def do_size_allocate(self, width, height, baseline):
        Vte.Terminal.do_size_allocate(self, width, height, baseline)
        self.report_size()

    def report_size(self):
        size = (self.get_column_count(), self.get_row_count())
        if size != self.size:
            self.size = size
            self.conn.call("resize-surface", surface=self.surface, cols=size[0], rows=size[1])

    def release_size(self):
        if self.size is not None:
            self.size = None
            self.conn.call("release-surface-size", surface=self.surface)

    # Window commands -----------------------------------------------------

    def focus_surface(self):
        self.grab_focus()

    def title(self):
        return None

    def find(self, text, backwards=False):
        if text != self.find_text:
            self.find_text = text
            regex = text and Vte.Regex.new_for_search(GLib.Regex.escape_string(text, -1), -1, PCRE2_CASELESS | PCRE2_MULTILINE)
            self.search_set_regex(regex or None, 0)
            self.search_set_wrap_around(True)
        if text:
            (self.search_find_previous if backwards else self.search_find_next)()

    def zoom(self, scale):
        self.scale = scale
        self.set_font_scale(scale)

    def clear_scrollback(self):
        self.win.ctl.call("clear-history", surface=self.surface)
        self.feed(b"\x1b[3J")  # erase the local scrollback too; reset() would also drop the mirrored modes

    def close(self):
        self.closing = self.gone = True
        self.conn.close()
