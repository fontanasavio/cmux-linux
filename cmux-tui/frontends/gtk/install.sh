#!/bin/sh
# Install cmux for Linux for the current user: the app, its launcher, the cmux-tui server, a desktop entry and an icon.
#   install.sh                     install or update
#   install.sh --default-terminal  also make it the terminal xdg-terminal-exec opens (Ctrl+Alt+T, Open in Terminal)
#   install.sh --uninstall         remove everything this script installed (sessions and settings are kept)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../../.." && pwd)
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
bin=$HOME/.local/bin
app=$data/cmux-gtk
entry=com.cmuxterm.gtk.desktop

# xdg-terminal-exec reads <desktop>-xdg-terminals.list for each desktop in XDG_CURRENT_DESKTOP, then xdg-terminals.list.
terminal_lists() {
    for desktop in $(printf '%s' "${XDG_CURRENT_DESKTOP:-}" | tr ':' ' ' | tr '[:upper:]' '[:lower:]'); do
        printf '%s\n' "$config/$desktop-xdg-terminals.list"
    done
    printf '%s\n' "$config/xdg-terminals.list"
}

if [ "${1:-}" = "--uninstall" ]; then
    if [ -f "$app/installed-server" ]; then rm -f "$bin/cmux-tui"; fi  # only a server this script put there
    # The app's files only: $app/browser holds browser logins and cookies, which stay like the other user data.
    rm -rf "$app/cmux_gtk" "$app/cmux-gtk" "$app/installed-server" "$data/applications/$entry" "$data/icons/hicolor/scalable/apps/com.cmuxterm.gtk.svg"
    rm -f "$bin/cmux-gtk"
    terminal_lists | while read -r list; do
        if [ -f "$list" ]; then sed -i "/^$entry\$/d" "$list"; fi
    done
    echo "cmux removed. Settings, session state and browser data ($app/browser) are kept."
    exit 0
fi

server=${CMUX_TUI_BIN:-}
if [ -z "$server" ]; then
    for candidate in "$repo/cmux-tui/target/release/cmux-tui" "$repo/cmux-tui/target/debug/cmux-tui"; do
        if [ -x "$candidate" ]; then server=$candidate; break; fi
    done
fi
[ -n "$server" ] && [ -x "$server" ] || { echo "No cmux-tui build found; run: cargo build --release -p cmux-tui" >&2; exit 1; }

mkdir -p "$app" "$bin" "$data/applications" "$data/icons/hicolor/scalable/apps"
rm -rf "$app/cmux_gtk"
cp -r "$here/cmux_gtk" "$app/cmux_gtk"
find "$app" -name __pycache__ -prune -exec rm -rf {} +
install -m 755 "$here/cmux-gtk" "$app/cmux-gtk"
# A new binary is used by servers started from now on; a session already running keeps its own.
install -m 755 "$server" "$bin/cmux-tui.new" && mv -f "$bin/cmux-tui.new" "$bin/cmux-tui"
echo "$server" > "$app/installed-server"
ln -sf "$app/cmux-gtk" "$bin/cmux-gtk"
install -m 644 "$repo/web/public/cmux-icon.svg" "$data/icons/hicolor/scalable/apps/com.cmuxterm.gtk.svg"
sed "s|@BIN@|$bin/cmux-gtk|" "$here/$entry" > "$data/applications/$entry"
update-desktop-database -q "$data/applications" 2>/dev/null || true
gtk-update-icon-cache -q -t "$data/icons/hicolor" 2>/dev/null || true
echo "cmux $(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$here/cmux_gtk/__init__.py") installed: $bin/cmux-gtk (server: $server)"

if [ "${1:-}" = "--default-terminal" ]; then
    terminal_lists | while read -r list; do
        { echo "$entry"; [ -f "$list" ] && grep -vx "$entry" "$list" || true; } > "$list.new"
        mv -f "$list.new" "$list"
    done
    echo "cmux is now the default terminal (xdg-terminal-exec: $(xdg-terminal-exec --print-id 2>/dev/null || echo '?'))"
fi
