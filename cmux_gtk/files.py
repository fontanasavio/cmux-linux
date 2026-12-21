"""Files: the workspace's repository (or directory) as a tree in the right sidebar, like the Mac app's file explorer."""
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

IGNORED = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target", ".cache", ".mypy_cache", ".ruff_cache"}
ATTRS = "standard::name,standard::display-name,standard::type,standard::symbolic-icon"


def info_path(info):
    gfile = info.get_attribute_object("standard::file")
    return gfile and gfile.get_path()


def compare(a, b, _data=None):
    """Directories first, then names without case."""
    a_dir, b_dir = a.get_file_type() == Gio.FileType.DIRECTORY, b.get_file_type() == Gio.FileType.DIRECTORY
    if a_dir != b_dir:
        return -1 if a_dir else 1
    an, bn = a.get_display_name().lower(), b.get_display_name().lower()
    return (an > bn) - (an < bn)


class FilesPanel(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_start=6, margin_end=6)
        self.win, self.root = win, None
        header = Gtk.Box(spacing=6)
        self.root_label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.START, css_classes=["dim-label", "caption"])
        reload = Gtk.Button(icon_name="cmux-view-refresh-symbolic", tooltip_text="Reload", css_classes=["flat", "circular"])
        reload.connect("clicked", lambda _b: self.start(self.root, force=True))
        header.append(self.root_label)
        header.append(reload)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.setup)
        factory.connect("bind", self.bind)
        self.view = Gtk.ListView(factory=factory, css_classes=["navigation-sidebar"])
        self.view.connect("activate", lambda _v, position: self.activate(position))
        menu = Gtk.GestureClick(button=3)
        menu.connect("pressed", self.on_menu)
        self.view.add_controller(menu)
        self.append(header)
        self.append(Gtk.ScrolledWindow(child=self.view, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))

    def start(self, root, force=False):
        if not root or (root == self.root and not force):
            return
        self.root = root
        self.root_label.set_label(root)
        tree = Gtk.TreeListModel.new(self.children(Gio.File.new_for_path(root)), False, False, self.expand)
        self.view.set_model(Gtk.SingleSelection(model=tree, autoselect=False))

    def children(self, gfile):
        listing = Gtk.DirectoryList.new(ATTRS, gfile)
        listing.set_monitored(True)
        shown = Gtk.FilterListModel.new(listing, Gtk.CustomFilter.new(lambda info: info.get_name() not in IGNORED))
        return Gtk.SortListModel.new(shown, Gtk.CustomSorter.new(compare, None))

    def expand(self, info):
        if info.get_file_type() == Gio.FileType.DIRECTORY:
            return self.children(info.get_attribute_object("standard::file"))
        return None

    @staticmethod
    def setup(_factory, item):
        box = Gtk.Box(spacing=6)
        box.append(Gtk.Image())
        box.append(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END))
        item.set_child(Gtk.TreeExpander(child=box))

    @staticmethod
    def bind(_factory, item):
        row, expander = item.get_item(), item.get_child()
        expander.set_list_row(row)
        info = row.get_item()
        icon, label = expander.get_child().get_first_child(), expander.get_child().get_last_child()
        icon.set_from_gicon(info.get_symbolic_icon() or Gio.ThemedIcon.new("cmux-text-x-generic-symbolic"))
        label.set_label(info.get_display_name())

    def activate(self, position):
        row = self.view.get_model().get_item(position)
        info = row.get_item()
        if info.get_file_type() == Gio.FileType.DIRECTORY:
            row.set_expanded(not row.get_expanded())
        else:
            self.win.open_in_editor(info_path(info), 1)

    def on_menu(self, _gesture, _n, x, y):
        picked = self.view.pick(x, y, Gtk.PickFlags.DEFAULT)
        while picked is not None and not isinstance(picked, Gtk.TreeExpander):
            picked = picked.get_parent()
        row = picked and picked.get_list_row()
        path = row and info_path(row.get_item())
        if not path:
            return
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for label, fn in (("Insert Path in Terminal", lambda: self.win.insert_path(path)),
                          ("Copy Path", lambda: self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(path)))):
            button = Gtk.Button(label=label, css_classes=["flat"])
            button.connect("clicked", lambda _b, fn=fn: (popover.popdown(), fn()))
            box.append(button)
        popover.set_child(box)
        popover.set_parent(picked)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()
