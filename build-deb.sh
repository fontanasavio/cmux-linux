#!/bin/sh
# Build a .deb of cmux for Linux (app, cmux-tui server, desktop entry, icon) into ./dist. Needs a cmux-tui release build.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
# The server binary: $CMUX_TUI_BIN, else the one install.sh built.
server=${CMUX_TUI_BIN:-$here/.build/cmux/cmux-tui/target/release/cmux-tui}
[ -x "$server" ] || { echo "No release build at $server; run ./install.sh first or set CMUX_TUI_BIN" >&2; exit 1; }
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$here/cmux_gtk/__init__.py")
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/DEBIAN" "$stage/usr/bin" "$stage/usr/share/cmux-gtk" "$stage/usr/share/applications" "$stage/usr/share/icons/hicolor/512x512/apps"
cp -r "$here/cmux_gtk" "$stage/usr/share/cmux-gtk/cmux_gtk"
find "$stage" -name __pycache__ -prune -exec rm -rf {} +
install -m 755 "$here/cmux-gtk" "$stage/usr/share/cmux-gtk/cmux-gtk"
ln -s ../share/cmux-gtk/cmux-gtk "$stage/usr/bin/cmux-gtk"
install -m 755 "$server" "$stage/usr/bin/cmux-tui"
install -m 644 "$here/assets/cmux.png" "$stage/usr/share/icons/hicolor/512x512/apps/com.cmuxterm.gtk.png"
sed "s|@BIN@|/usr/bin/cmux-gtk|" "$here/com.cmuxterm.gtk.desktop" > "$stage/usr/share/applications/com.cmuxterm.gtk.desktop"
cat > "$stage/DEBIAN/control" <<CONTROL
Package: cmux-gtk
Version: $version
Section: x11
Priority: optional
Architecture: $(dpkg --print-architecture)
Depends: python3, python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-vte-3.91
Recommends: gir1.2-webkit-6.0, gir1.2-soup-3.0, gir1.2-secret-1, python3-cryptography, libcanberra-gtk3-module | gnome-session-canberra, ripgrep
Maintainer: Sávio Fontana <fontanasavio@users.noreply.github.com>
Homepage: https://github.com/fontanasavio/cmux-linux
Description: cmux for Linux, an unofficial GTK port of the cmux terminal for coding agents
 GTK4/libadwaita frontend for cmux-tui sessions: workspaces, splits, tabs,
 an in-app browser, notifications, Dock, Feed and SSH workspaces.
CONTROL
mkdir -p "$here/dist"
dpkg-deb --build --root-owner-group "$stage" "$here/dist/cmux-gtk_${version}_$(dpkg --print-architecture).deb" >/dev/null
echo "$here/dist/cmux-gtk_${version}_$(dpkg --print-architecture).deb"
