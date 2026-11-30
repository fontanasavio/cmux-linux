"""cmux for Linux: GTK4/libadwaita windows for cmux-tui sessions, modeled on the cmux Mac app."""
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Vte", "3.91")

__version__ = "1.0.0"

from .conn import PROTOCOL, Conn, active, socket_path, surfaces_of  # noqa: F401, E402  (test_cmux_gtk uses these)
