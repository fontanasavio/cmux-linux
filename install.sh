#!/bin/sh
# Install cmux for Linux for the current user: the app, its launcher, the cmux-tui server, a desktop entry and an icon.
#   install.sh                     install or update (builds the cmux-tui server the first time)
#   install.sh --default-terminal  also make it the terminal xdg-terminal-exec opens (Ctrl+Alt+T, Open in Terminal)
#   install.sh --uninstall         remove everything this script installed (sessions and settings are kept)
# CMUX_TUI_BIN=/path/to/cmux-tui install.sh uses that server binary instead of building one.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
bin=$HOME/.local/bin
app=$data/cmux-gtk
entry=com.cmuxterm.gtk.desktop
icon=$data/icons/hicolor/512x512/apps/com.cmuxterm.gtk.png

# The server comes from the upstream cmux repository, at the commit this port is tested with (protocol v12).
CMUX_REPO=https://github.com/manaflow-ai/cmux.git
CMUX_REF=581bdeabaa7a658f4730e5aaea10863de09368af
src=$here/.build/cmux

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
    rm -rf "$app/cmux_gtk" "$app/cmux-gtk" "$app/installed-server" "$data/applications/$entry" "$icon" \
        "$data/icons/hicolor/scalable/apps/com.cmuxterm.gtk.svg"
    rm -f "$bin/cmux-gtk"
    terminal_lists | while read -r list; do
        if [ -f "$list" ]; then sed -i "/^$entry\$/d" "$list"; fi
    done
    echo "cmux removed. Settings, session state and browser data ($app/browser) are kept."
    exit 0
fi

build_server() {
    for tool in git cargo zig; do
        command -v "$tool" >/dev/null || { echo "Building the cmux-tui server needs $tool; see README.md" >&2; exit 1; }
    done
    case $(zig version) in 0.16.*) ;; *) echo "The cmux-tui server needs Zig 0.16 (found $(zig version)); see README.md" >&2; exit 1 ;; esac
    if [ ! -d "$src/.git" ]; then
        git init -q "$src"
        git -C "$src" remote add origin "$CMUX_REPO"
        git -C "$src" sparse-checkout set cmux-tui ghostty  # the server and its terminal engine; not the macOS app
    fi
    if [ "$(git -C "$src" rev-parse -q --verify HEAD || true)" != "$CMUX_REF" ]; then
        echo "Fetching cmux-tui $CMUX_REF from $CMUX_REPO ..."
        git -C "$src" fetch -q --depth 1 --filter=blob:none origin "$CMUX_REF"
        git -C "$src" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
        git -C "$src" submodule update -q --init --depth 1 ghostty
    fi
    echo "Building the cmux-tui server (the first build takes several minutes) ..."
    (cd "$src/cmux-tui" && cargo build --release -p cmux-tui)
}

server=${CMUX_TUI_BIN:-}
if [ -z "$server" ]; then
    build_server
    server=$src/cmux-tui/target/release/cmux-tui
fi
[ -x "$server" ] || { echo "No cmux-tui server at $server" >&2; exit 1; }

mkdir -p "$app" "$bin" "$data/applications" "$(dirname "$icon")"
rm -rf "$app/cmux_gtk"
cp -r "$here/cmux_gtk" "$app/cmux_gtk"
find "$app" -name __pycache__ -prune -exec rm -rf {} +
install -m 755 "$here/cmux-gtk" "$app/cmux-gtk"
# A new binary is used by servers started from now on; a session already running keeps its own.
install -m 755 "$server" "$bin/cmux-tui.new" && mv -f "$bin/cmux-tui.new" "$bin/cmux-tui"
echo "$server" > "$app/installed-server"
ln -sf "$app/cmux-gtk" "$bin/cmux-gtk"
rm -f "$data/icons/hicolor/scalable/apps/com.cmuxterm.gtk.svg"  # the icon of older installs
install -m 644 "$here/assets/cmux.png" "$icon"
sed "s|@BIN@|$bin/cmux-gtk|" "$here/$entry" > "$data/applications/$entry"
update-desktop-database -q "$data/applications" 2>/dev/null || true
gtk-update-icon-cache -q -t "$data/icons/hicolor" 2>/dev/null || true
echo "cmux $(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$here/cmux_gtk/__init__.py") installed: $bin/cmux-gtk (server: $server)"
case ":$PATH:" in *":$bin:"*) ;; *) echo "Add $bin to your PATH to run cmux-gtk from a terminal." ;; esac

if [ "${1:-}" = "--default-terminal" ]; then
    terminal_lists | while read -r list; do
        { echo "$entry"; [ -f "$list" ] && grep -vx "$entry" "$list" || true; } > "$list.new"
        mv -f "$list.new" "$list"
    done
    echo "cmux is now the default terminal (xdg-terminal-exec: $(xdg-terminal-exec --print-id 2>/dev/null || echo '?'))"
fi
