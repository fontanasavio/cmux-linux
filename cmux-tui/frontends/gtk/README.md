# cmux for Linux (GTK)

A GTK4/libadwaita desktop app for cmux-tui sessions, modeled on the cmux Mac app. The cmux-tui server owns
workspaces, splits, tabs and terminals (and keeps them across restarts); this window mirrors them over
[protocol v12](../../docs/protocol.md), with VTE for terminals and WebKitGTK for browser tabs.

## Install

```bash
sudo apt install gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91 gir1.2-webkit-6.0
cargo build --release -p cmux-tui            # in cmux-tui/
cmux-tui/frontends/gtk/install.sh --default-terminal
```

`install.sh` copies the app to `~/.local/share/cmux-gtk`, puts `cmux-gtk` and the `cmux-tui` server in `~/.local/bin`,
and adds a desktop entry and icon. `--default-terminal` puts cmux first in the `xdg-terminal-exec` lists, so
Ctrl+Alt+T and "Open in Terminal" open it. Run the script again to update; `--uninstall` removes it (settings and
sessions stay). Programs that call `x-terminal-emulator` use a system alternative:
`sudo update-alternatives --install /usr/bin/x-terminal-emulator x-terminal-emulator ~/.local/bin/cmux-gtk 60`.

## Run

```bash
cmux-gtk                                  # the windows open at last quit, else session "main"
cmux-gtk --working-directory ~/src/app    # a new workspace there (in the running app, if any)
cmux-gtk -e htop                          # a workspace running a command; closes when it ends (--hold keeps it)
cmux-gtk --session work
```

One instance runs per user: launching again hands the request to it. The server starts when the session is not
running, using `$CMUX_TUI_BIN`, `cmux-tui` on `PATH`, `~/.local/bin/cmux-tui`, or this checkout's build. Sign in with
`gh auth login` to see linked pull requests. Fonts and colors come from `~/.config/ghostty/config`; Settings (Ctrl+,)
can override them. `--socket` runs a separate instance on an explicit socket, and `CMUX_GTK_APP_ID` gives a dev build
its own single-instance identity.

## What it has

- Sidebar cards: unread count, agent state (working, needs input, done), latest notification, description, linked PR,
  listening ports, branch • directory, color. Drag to reorder; drop a tab on a card to move it there; right-click menu.
- Workspace status (Todo, Working, In Review, Done) and a checklist on the card; Mark as Done; any color through
  Choose Custom Color. Ctrl+click selects several cards; New Group from Selection groups them.
- Pinned workspaces stay on top. Workspace groups are collapsible sections headed by their anchor workspace, with a
  `+` for a new workspace in the group; Ctrl+Shift+N inside a group adds after the current one.
- Panes with tab bars: new terminal, new browser, split right/down (a pane with several tabs moves the shown tab into
  the split); drag tabs between panes; double-click to rename, middle-click to close. Drag dividers to resize.
- Notifications: blue ring on panes and dot on tabs that need attention, bell popover, jump to latest unread, desktop
  notifications and a sound while in the background; Ctrl+Super+U puts the current one back as oldest unread and
  jumps to the next.
- Browser tabs with address bar, back/forward/reload, developer tools and find; Ctrl+click a link in a terminal.
  Downloads go to the Downloads folder. Import Logins from Another Browser copies the cookies of Firefox, Chrome,
  Chromium, Brave or Edge (Chromium browsers' cookies are decrypted with their key from the desktop keyring).
- Drop files on a terminal to type their quoted paths; in an SSH workspace they are uploaded to the host first.
- Right sidebar (Ctrl+Alt+B) with three modes:
  - Dock: terminals and browsers beside the main area, with the same splits and tabs, kept per workspace. A project's
    `.cmux/dock.json` (or `~/.config/cmux/dock.json`) seeds it, after a trust prompt for project files; a browser
    control with `"chrome": false` has no toolbar. Settings can make it one Dock for the window, shared by all
    workspaces as on macOS, seeded from `~/.config/cmux/dock.json`.
  - Feed: agents waiting for input, finished turns you have not seen, agents at work, and Claude Code permission
    requests with Allow / Always Allow / Deny (also as desktop notification buttons). AskUserQuestion shows its
    options and Submit answers them; a finished plan shows in full with Approve, Approve in Auto Mode, or Keep
    Planning with what to change. Settings also adds the hook to Gemini, Grok, Copilot, CodeBuddy, Factory and
    Qoder when they are installed. Settings turns on the PermissionRequest hook
    that sends requests here; without an answer, Claude asks in the terminal as usual.
  - Files: the repository's file tree; a file opens in `$VISUAL`/`$EDITOR`, right-click inserts or copies its path.
  - Find: text search of the focused terminal's repository (ripgrep, else git grep or grep); a result opens at its
    line in `$VISUAL`/`$EDITOR`.
- Closing a tab ends its terminal, as on macOS. Reopen Last Closed brings back the tab, browser or workspace in the
  same place; Terminals Without a Tab lists terminals the server still runs unseen and puts them back into a tab.
- `cmux.json` (project `cmux.json` or `.cmux/cmux.json`, and `~/.config/cmux/cmux.json`): `command` entries,
  `workspace` layouts (splits, terminals with commands, browsers, env, setup, color, `restart`), `actions` (command,
  agent, builtin, workspaceCommand) in the palette, and `workspaceGroups`: `newWorkspacePlacement` and per-directory
  `byCwd` color, placement and group menu items. A group's menu has Edit Group Config. Commands and actions from a
  project's file always ask before running.
- SSH workspaces: terminals, new tabs and splits run on the host over one shared connection; browser tabs in the
  workspace go through it, so remote `localhost` works. Optionally attach to (or create) a tmux session there.
- Ghostty `window-padding-x`/`-y` apply to terminals.
- Command palette with every action, workspace, tab and `cmux.json` command; find in terminal; settings with a shortcut
  editor; one window per session (Ctrl+Shift+Alt+N), restored at launch.

## Shortcuts

Mac ⌘ is Ctrl+Shift (plain Ctrl keys belong to the terminal), ⌘⇧ is Ctrl+Shift+Alt, ⌥⌘ is Ctrl+Alt. The palette
(Ctrl+Shift+P) and Settings list them all; Settings can change any of them.

| Action | Linux | Mac |
| --- | --- | --- |
| New workspace / close / rename | Ctrl+Shift+N / Ctrl+Shift+Alt+W / Ctrl+Shift+Alt+R | ⌘N / ⌘⇧W / ⌘⇧R |
| New group from selection | Ctrl+Shift+Alt+G | ⌘⇧G |
| Workspace 1–8, last | Alt+1…9 | ⌘1…9 |
| New tab / close tab | Ctrl+Shift+T / Ctrl+Shift+W | ⌘T / ⌘W |
| Next / previous tab, tab 1–9 | Ctrl+Tab / Ctrl+Shift+Tab, Ctrl+1…9 | ⌃Tab / ⌃⇧Tab, ⌃1…9 |
| Split right / down | Ctrl+Shift+D / Ctrl+Shift+Alt+D | ⌘D / ⌘⇧D |
| Focus / resize pane | Ctrl+Alt+arrows / Ctrl+Shift+Alt+arrows | ⌥⌘arrows / ⌃⇧HJKL |
| Browser in split / address bar | Ctrl+Shift+Alt+L / Ctrl+Shift+L | ⌘⇧L / ⌘L |
| Notifications / latest unread | Ctrl+Shift+I / Ctrl+Shift+Alt+U | ⌘I / ⌘⇧U |
| Find / find in directory | Ctrl+Shift+F / Ctrl+Shift+Alt+F | ⌘F / ⌘⇧F |
| Clear scrollback | Ctrl+Shift+K | ⌘K |
| Reopen last closed | Ctrl+Shift+Alt+T | ⌘⇧T |
| Toggle right sidebar | Ctrl+Alt+B | ⌥⌘B |
| Toggle sidebar / palette / settings | Ctrl+Shift+B / Ctrl+Shift+P / Ctrl+, | ⌘B / ⌘⇧P / ⌘, |

## Not ported

Services the Mac app gets from cmux Cloud or Apple platforms: Cloud workspaces and machines, iOS pairing and the iOS
simulator, account and billing, agent chat. Custom sidebars (written in a SwiftUI format). Codex, OpenCode and the
YAML/TOML-configured agents (Hermes, Kimi, Kiro) have no Feed bridge here; SF Symbol icons in `cmux.json` are ignored.

## Package

`./build-deb.sh` builds `dist/cmux-gtk_<version>_<arch>.deb` (app, `cmux-tui` server, desktop entry, icon) from a
`cmux-tui` release build.

## Test

```bash
cd cmux-tui/frontends/gtk && CMUX_TUI_BIN=../../target/debug/cmux-tui python3 -m unittest test_cmux_gtk
```
