"""Find in Directory (Mac ⌘⇧F): text search of the focused terminal's project, in a panel on the right.

Uses ripgrep with the Mac app's flags when it is installed, else `git grep` inside a repository, else `grep`.
"""
import json
import os
import shutil

from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from .metadata import git_info

LIMIT = 500  # matches shown; the search stops there
RG_EXCLUDES = ["!.git/**", "!**/.git/**", "!node_modules/**", "!**/node_modules/**", "!dist/**", "!**/dist/**",
               "!build/**", "!**/build/**"]
DIR_EXCLUDES = [".git", "node_modules", "dist", "build"]


def search_argv(query, root):
    rg = shutil.which("rg")
    if rg:
        return [rg, "--json", "--line-number", "--smart-case", "--fixed-strings", "--max-columns", "300",
                "--max-columns-preview", "--color", "never", "--hidden",
                *[arg for glob in RG_EXCLUDES for arg in ("--glob", glob)], "--", query, root]
    case = [] if any(c.isupper() for c in query) else ["-i"]  # smart case, like rg
    if git_info(root):
        return ["git", "-C", root, "grep", "-n", "-I", "-F", "-z", "--untracked", "--exclude-standard", "--no-color",
                *case, "-e", query]
    return ["grep", "-r", "-n", "-I", "-F", "-Z", *[f"--exclude-dir={d}" for d in DIR_EXCLUDES], *case, "-e", query, root]


def parse_match(line, root):
    """(absolute path, line number, text) from one output line of rg --json, git grep -z or grep -Z; else None."""
    if line.startswith("{"):
        try:
            msg = json.loads(line)
            data = msg["data"]
            if msg.get("type") != "match":
                return None
            return data["path"]["text"], data["line_number"], data["lines"].get("text", "").rstrip("\n")
        except (ValueError, KeyError, TypeError):
            return None
    path, nul, rest = line.partition("\0")
    number, _, text = (rest.partition("\0") if "\0" in rest else rest.partition(":"))
    if not nul or not number.isdigit():
        return None
    return os.path.join(root, path), int(number), text  # git grep prints paths relative to root; join keeps absolute ones


class SearchPanel(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=360, css_classes=["search-panel"])
        self.win, self.root, self.proc, self.count, self.last_path, self.pending = win, None, None, 0, None, b""
        header = Gtk.Box(spacing=6)
        header.append(Gtk.Label(label="Find in Directory", xalign=0, hexpand=True, css_classes=["heading"]))
        close = Gtk.Button(icon_name="cmux-window-close-symbolic", tooltip_text="Close", css_classes=["flat", "circular"])
        close.connect("clicked", lambda _b: win.show_search(False))
        header.append(close)
        self.root_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.START, css_classes=["dim-label", "caption"])
        self.entry = Gtk.SearchEntry(placeholder_text="Search text in files")
        self.entry.connect("search-changed", lambda _e: self.run())
        self.entry.connect("stop-search", lambda _e: win.show_search(False))
        self.entry.connect("activate", lambda _e: self.open(self.list.get_row_at_index(1)))
        self.status = Gtk.Label(xalign=0, css_classes=["dim-label", "caption"])
        self.list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.list.connect("row-activated", lambda _l, row: self.open(row))
        menu = Gtk.GestureClick(button=3)
        menu.connect("pressed", self.on_menu)
        self.list.add_controller(menu)
        for widget in (header, self.root_label, self.entry, self.status):
            self.append(widget)
        self.append(Gtk.ScrolledWindow(child=self.list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))

    def start(self, root):
        self.root = root
        self.root_label.set_label(root)
        self.entry.grab_focus()
        self.run()

    def stop(self):
        if self.proc is not None:
            self.proc.force_exit()
            self.proc = None

    def run(self):
        self.stop()
        self.list.remove_all()
        self.count, self.last_path, self.pending = 0, None, b""
        query = self.entry.get_text()
        if not query or not self.root:
            return self.status.set_label("")
        try:
            proc = Gio.Subprocess.new(search_argv(query, self.root), Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error as e:
            return self.status.set_label(f"Search failed: {e.message}")
        self.proc = proc
        self.status.set_label("Searching…")
        stream = proc.get_stdout_pipe()
        stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, self.on_chunk, proc)

    def on_chunk(self, stream, result, proc):
        """Raw chunks, split here: line readers in PyGObject cut a line at its first NUL (git grep -z and grep -Z put
        NULs inside lines) and report end of output as an empty line rather than None."""
        if proc is not self.proc:  # a newer search replaced this one
            return
        try:
            data = stream.read_bytes_finish(result).get_data() or b""
        except GLib.Error:
            data = b""
        lines = (self.pending + data).split(b"\n")
        self.pending = lines.pop() if data else b""
        for raw in lines:
            match = raw and parse_match(raw.decode("utf-8", "replace"), self.root)
            if match:
                self.add(*match)
            if self.count >= LIMIT:
                self.stop()
                return self.status.set_label(f"First {LIMIT} matches")
        if not data:
            self.proc = None
            return self.status.set_label(f"{self.count} matches")
        stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, self.on_chunk, proc)

    def add(self, path, number, text):
        if path != self.last_path:
            self.last_path = path
            title = Gtk.Label(label=os.path.relpath(path, self.root), xalign=0, ellipsize=Pango.EllipsizeMode.START,
                              css_classes=["heading", "caption"], margin_top=6)
            self.list.append(Gtk.ListBoxRow(child=title, activatable=False, selectable=False))
        self.count += 1
        line = Gtk.Box(spacing=8)
        line.append(Gtk.Label(label=str(number), css_classes=["dim-label", "caption", "numeric"], width_chars=4, xalign=1))
        line.append(Gtk.Label(label=text.strip(), xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                              css_classes=["monospace", "caption"]))
        row = Gtk.ListBoxRow(child=line)
        row.match = (path, number)
        self.list.append(row)

    def open(self, row):
        while row is not None and not hasattr(row, "match"):  # Enter in the entry opens the first match
            row = self.list.get_row_at_index(row.get_index() + 1)
        if row is not None:
            self.win.open_in_editor(*row.match)

    def on_menu(self, _gesture, _n, x, y):
        row = self.list.get_row_at_y(int(y))
        if row is None or not hasattr(row, "match"):
            return
        path = row.match[0]
        menu = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for label, fn in (("Insert Path in Terminal", lambda: self.win.insert_path(os.path.relpath(path, self.root))),
                          ("Copy Path", lambda: self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(path)))):
            button = Gtk.Button(label=label, css_classes=["flat"])
            button.connect("clicked", lambda _b, fn=fn: (menu.popdown(), fn()))
            box.append(button)
        menu.set_child(box)
        menu.set_parent(row)
        menu.connect("closed", lambda p: GLib.idle_add(p.unparent))
        menu.popup()
