# cmux for Linux

An unofficial Linux port of [cmux](https://github.com/manaflow-ai/cmux), the terminal built for coding agents: a
GTK4/libadwaita desktop app modeled on the cmux Mac app. It is not made or supported by Manaflow.

The app is a client of `cmux-tui`, the cmux session server: the server owns workspaces, splits, tabs and terminals,
and this window mirrors them over [protocol v12](https://github.com/manaflow-ai/cmux/blob/main/cmux-tui/docs/protocol.md),
with VTE for terminals and WebKitGTK for browser tabs. `install.sh` builds the server from the upstream cmux
repository, pinned to the commit this port is tested with.

## Requirements

Tested on Ubuntu with GNOME (Wayland and X11). Other distributions work with the same libraries.

The app:

```bash
sudo apt install git python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91
# optional: browser tabs, browser login import, faster Find, pull request status
sudo apt install gir1.2-webkit-6.0 gir1.2-soup-3.0 gir1.2-secret-1 python3-cryptography ripgrep gh
```

To build the `cmux-tui` server (once, the first install):

- A C toolchain and libclang (bindgen reads Ghostty's C header with it): `sudo apt install build-essential libclang-dev`
- Rust through [rustup](https://rustup.rs) (the build selects its own toolchain version):
  `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh`
- [Zig 0.16](https://ziglang.org/download/), unpacked anywhere with `zig` on your `PATH`; it builds Ghostty's
  terminal engine.

## Install

```bash
git clone https://github.com/fontanasavio/cmux-linux.git
cd cmux-linux
./install.sh --default-terminal
```

The first run fetches only the server's sources (`cmux-tui` and the `ghostty` submodule of
[manaflow-ai/cmux](https://github.com/manaflow-ai/cmux)) into `.build/` and compiles them, which takes several minutes.
Then it copies the app to `~/.local/share/cmux-gtk`, puts `cmux-gtk` and `cmux-tui` in `~/.local/bin`, and adds a
desktop entry and icon. `--default-terminal` puts cmux first in the `xdg-terminal-exec` lists, so Ctrl+Alt+T and
"Open in Terminal" open it; leave it out to keep your current terminal. Programs that call `x-terminal-emulator` use
a system alternative:
`sudo update-alternatives --install /usr/bin/x-terminal-emulator x-terminal-emulator ~/.local/bin/cmux-gtk 60`.

Already have a `cmux-tui` built from the pinned commit? `CMUX_TUI_BIN=/path/to/cmux-tui ./install.sh` skips the build.

Update with `git pull && ./install.sh`; the server is rebuilt only when the pinned commit changes. A session that is
already running keeps its server until it is restarted. Remove with `./install.sh --uninstall` (settings, sessions
and browser data stay).

## Run

```bash
cmux-gtk                                  # the windows open at last quit, else session "main"
cmux-gtk --working-directory ~/src/app    # a new workspace there (in the running app, if any)
cmux-gtk -e htop                          # a workspace running a command; closes when it ends (--hold keeps it)
cmux-gtk --session work
```

One instance runs per user: launching again hands the request to it. The server starts when the session is not
running, using `$CMUX_TUI_BIN`, `cmux-tui` on `PATH`, `~/.local/bin/cmux-tui`, or this checkout's build. Closing the
window leaves the server and its terminals running, so reopening shows them again. Sign in with `gh auth login` to see
linked pull requests. Fonts and colors come from `~/.config/ghostty/config`; Settings (Ctrl+,) can override them.
`--socket` runs a separate instance on an explicit socket, and `CMUX_GTK_APP_ID` gives a dev build its own
single-instance identity.

## What it has

- Sidebar cards: unread count, agent state (working, needs input, done), latest notification, description, linked PR,
  listening ports, branch • directory, color. Drag to reorder; drop a tab on a card to move it there; right-click menu.
- Workspace cards and the Tasks board's columns and cards have G2 corners: superellipse corners whose curvature
  starts at zero on each edge and changes continuously, drawn by `cmux_gtk/g2.py` (CSS `border-radius` can only
  draw circular arcs, which are G1). The selected and drop rings, and the Waiting dash, follow the same outline.
- Workspace status (Todo, Working, In Review, Done) and a checklist on the card; Mark as Done; any color through
  Choose Custom Color. Ctrl+click selects several cards; New Group from Selection groups them.
- Pinned workspaces stay on top. Workspace groups are collapsible sections headed by their anchor workspace, with a
  `+` for a new workspace in the group; Ctrl+Shift+N inside a group adds after the current one.
- Panes with tab bars: new terminal, new browser, split right/down (a pane with several tabs moves the shown tab into
  the split); drag tabs between panes; double-click to rename, middle-click to close. Drag dividers to resize.
  New terminals and splits open in the folder the workspace's first terminal reported, or in `~` until one did; the
  card's Open New Terminals in the Current Folder pins another folder, which wins.
- A pane and its tab turn amber while an agent waits for you: it is blocked, or its permission request sits in the Feed
  (a blue ring means an unread notification). Cards and the Feed show how long an agent has been in its state ("Done ·
  12m", "Working · 3m"); one that works longer than Settings → Notifications says (30 minutes by default, 0 never) is
  reported once, and when an agent that claimed a task stops, a toast offers to move it to Done.
- Copy: Ctrl+Shift+Alt+C copies the visible screen and Ctrl+Shift+Alt+A the whole scrollback; Ctrl+Shift+Y copies a code
  block of Claude Code's last answer (a list when there are several) and Ctrl+Shift+Alt+Y the whole answer, taken from its
  transcript so no indent, wrapped lines or box characters come along.
- Pin Tab (tab right-click menu): the tab shows a pin instead of its close button, Close Tab, middle-click, Close Other
  Tabs and Close Workspace leave it alone, and the server's idle-close policy for its terminal is cleared.
  A terminal whose attach stream the server drops (`detached` without a reason, as when a fast program like Codex
  outruns it) reattaches by itself instead of stopping at `[detached]`.
- Session restore, as on the Mac: every 8 seconds each workspace's splits, tabs, tab names, working directories,
  browser URLs and last 4000 lines of terminal text are saved. After a reboot the workspaces come back with fresh
  shells in the same places, each showing its earlier text. Running programs do not come back.
- Notifications: blue ring on panes and dot on tabs that need attention, bell popover, jump to latest unread, desktop
  pop-ups while in the background and a sound, set apart in Settings (sound only: turn the pop-ups off; agent
  permission requests follow the same switches); Ctrl+Super+U puts the current one back as oldest unread and
  jumps to the next.
- Browser tabs with address bar, back/forward/reload, developer tools and find; Ctrl+click a link in a terminal.
  A page that does not load shows why (with Try again; a local https address with a self-signed certificate also offers
  Continue anyway, for that tab session only). Camera, microphone, location and notification requests ask first.
  Sign-in popups (window.open) open as a real popup tied to the page; a clicked new-window link opens a tab, web
  addresses only. The phone button sends a phone user agent in a 390 px view; Ctrl+wheel zooms, Ctrl+P prints, the
  site icon shows in the address bar. Downloads go to the Downloads folder, with a Show in Folder button when done.
  Import Logins from Another Browser copies the cookies of Firefox, Chrome, Chromium, Brave or Edge (Chromium browsers'
  cookies are decrypted with their key from the desktop keyring), all sites or one (`github.com`), read off the UI thread.
- Drop files on a terminal to type their quoted paths; in an SSH workspace they are uploaded to the host first.
- Right sidebar (Ctrl+Alt+B) with these modes:
  - Dock: terminals and browsers beside the main area, with the same splits and tabs, kept per workspace. A project's
    `.cmux/dock.json` (or `~/.config/cmux/dock.json`) seeds it, after a trust prompt for project files; a browser
    control with `"chrome": false` has no toolbar. Settings can make it one Dock for the window, shared by all
    workspaces as on macOS, seeded from `~/.config/cmux/dock.json`.
  - Feed: agents waiting for input, finished turns you have not seen, agents at work, and Claude Code permission
    requests with Allow / Always Allow / Deny (also as desktop notification buttons). AskUserQuestion shows its
    options and Submit answers them; a finished plan shows in full with Approve, Approve in Auto Mode, or Keep
    Planning with what to change. Settings turns on the PermissionRequest hook that sends requests here, and can add
    the hook to Gemini, Grok, Copilot, CodeBuddy, Factory and Qoder when they are installed; without an answer, the
    agent asks in the terminal as usual.
  - Files: the repository's file tree; a file opens in `$VISUAL`/`$EDITOR`, right-click inserts or copies its path.
  - Find: text search of the focused terminal's repository (ripgrep, else git grep or grep); a result opens at its
    line in `$VISUAL`/`$EDITOR`.
  - Tasks (the ☑ button beside the bell, or Toggle Tasks in the palette; the button toggles it), its own panel without the other tabs: the current workspace's board, as three columns (To do, In progress, Done) or as a list, chosen with the two buttons in its header and remembered. The 📌 pin beside the title locks the panel's width: while it is on, the divider cannot be dragged (other right-sidebar tabs still resize). `+` adds a task
    to a column. Every card has a number (`#1`, `#2`, … in order of creation) and the date and time it was made, and a column lists its cards oldest first, so the order is the order of creation (there is no manual reordering). Drag a card to another column or section to change its status, or use its ⋮ menu (Edit, Description… (plain text, shown under the title), Move to…, Priority: Urgent/High/Medium/Low in the workspace red/orange/yellow/blue, Tag: Feature/Bug/Idea/Doubt in teal/pink/purple/gray, Waiting (on someone's answer) as an amber outline with a dashed card, Clear Result, Delete),
    which also works from the keyboard. The 👁 button beside ⋮ (or Enter on a focused card) opens the whole card in a popover: number, name, date, time, status and the full description; its close button or a click outside closes it. A Waiting card has ✓ OK and ✗ Failed buttons: OK moves it to Done, Failed back to In progress; either way it stops waiting and keeps an OK or Failed chip (Resolve in the ⋮ menu does the same).
    The list view shows To do, In progress and Done as sections (click a header to fold it; Done starts folded) with a filter bar (text, `#number`, tag, priority) and G2 rows with the same chips, date and a one-line description. Cards made before dates existed are numbered by their stored order and sort first. Tasks are kept in this window's session state under the workspace's durable
    key, separate from its status and checklist, and stay local: nothing is synced.
    `cmux-gtk tasks` reads and changes the board from a terminal or an agent (Codex, Claude Code), and the open window
    follows the change at once, by watching the session state file. Inside a cmux terminal it acts on that terminal's
    workspace; elsewhere pass `-w <name|ws_id|key>` (and `--session`). `list [--json] [--column C]` (oldest first, with number, date and result),
    `add TITLE [--column C] [--priority P] [--tags a,b] [--description T]` (prints the id), `update ID [--title]
    [--column] [--priority none|urgent|high|medium|low] [--tags a,b|""] [--description]`, `move ID COLUMN`,
    `resolve ID ok|failed` (answers a Waiting task: ok moves it to done, failed back to doing), `claim ID [--agent NAME]`
    (this terminal's agent takes the task: it goes In progress, with a chip that opens the terminal; another open terminal
    cannot take it without `--force`) and `release ID`, `delete ID`;
    an id may be a unique prefix, or the card's number (`7` or `#7`; a digit-only selector is the number first). Columns: todo, doing, done. Tags: feature, bug,
    idea, doubt, waiting. Claude Code started in a cmux terminal is told about the board, claims and the Log at the start
    of each session (and gets the last Log entries), through a SessionStart hook the app keeps in `~/.claude/settings.json`
    (Settings → Tell Claude Code about cmux; on by default, and silent in any other terminal).
  - Log (the Log tab of the Tasks panel): what each session did, decided and left open, per workspace, newest first, kept
    beside the board. `cmux-gtk log add "text"` (or `-` to read stdin), `log list [--last N] [--json]` and `log delete ID` work
    from a terminal or an agent; the panel also adds, copies and deletes (with Undo) entries.
    To let another agent use the board (Codex, Gemini…), add to its AGENTS.md: "The cmux Tasks board of this workspace is
    managed with `cmux-gtk tasks` (run `cmux-gtk tasks --help`): `list --json`, `add "title" --column todo`,
    `claim N --agent NAME`, `move N doing|done`, `update N --description …`, `resolve N ok|failed` for a card tagged
    waiting. Do not edit the state file by hand."
- Closing a tab ends its terminal, as on macOS, and so does closing a workspace (Settings, Workspaces: turn on "leaves its
  terminals running" to keep them, listed under Terminals Without a Tab). Reopen Closed Workspace lists the closed ones
  (one is reopened at once) and rebuilds the splits, tabs, folders and URLs, puts back every terminal that is still
  running with its process and screen, and restores the Tasks board, checklist, color and description (only the main
  screen of a workspace is rebuilt). Recover Tasks Board… (palette) and `cmux-gtk tasks orphans` / `adopt KEY` copy the
  board of a workspace that no longer exists into this one; the original is never deleted. A state file that cannot be
  read is copied to `main.json.corrupt-<time>` before it is replaced. Reopen Last Closed brings back the tab, browser or workspace in the
  same place; Terminals Without a Tab lists terminals the server still runs unseen and puts them back into a tab.
- Quit leaves the terminals and the `cmux-tui` server running for the next launch. Main menu → Quit and End
  Everything… ends every terminal of the session (agents included), stops the server and what they left running, then quits.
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
| Copy / paste | Ctrl+Shift+C (or Ctrl+C while text is selected) / Ctrl+Shift+V | ⌘C / ⌘V |
| Clear scrollback | Ctrl+Shift+K | ⌘K |
| Reopen last closed | Ctrl+Shift+Alt+T | ⌘⇧T |
| Toggle right sidebar | Ctrl+Alt+B | ⌥⌘B |
| Toggle sidebar / palette / settings | Ctrl+Shift+B / Ctrl+Shift+P / Ctrl+, | ⌘B / ⌘⇧P / ⌘, |

In a program that uses the mouse (Claude Code, vim, htop), hold Shift while dragging to select text.

## Not ported

Services the Mac app gets from cmux Cloud or Apple platforms: Cloud workspaces and machines, iOS pairing and the iOS
simulator, account and billing, agent chat. The Mac's custom sidebars written in a SwiftUI format. Resuming agent sessions
(Claude Code, Codex) after a restart. Codex, OpenCode and the YAML/TOML-configured agents (Hermes, Kimi, Kiro) have no
Feed bridge here; SF Symbol icons in `cmux.json` are ignored.

## Repository layout

| Path | What it is |
| --- | --- |
| `cmux_gtk/` | The app (Python, GTK4, libadwaita, VTE, WebKitGTK) |
| `cmux-gtk` | Launcher |
| `install.sh` | Builds the server and installs or removes the app for the current user |
| `build-deb.sh` | Builds `dist/cmux-gtk_<version>_<arch>.deb` (app, server, desktop entry, icon) after `./install.sh` |
| `com.cmuxterm.gtk.desktop` | Desktop entry template |
| `assets/cmux.png` | App icon, from the cmux macOS app |
| `cmux_gtk/icons/` | Tab bar icons (New Terminal, New Browser, Split Right, Split Down) from [Phosphor Icons](https://github.com/phosphor-icons/core), MIT, see `LICENSE-phosphor.txt` |
| `test_cmux_gtk.py` | Tests, including end-to-end ones against a real server |

## Test

```bash
CMUX_TUI_BIN=.build/cmux/cmux-tui/target/release/cmux-tui python3 -m unittest test_cmux_gtk
```

The end-to-end tests start their own server in a temporary directory and never touch your sessions.

## License

GPL-3.0-or-later, like cmux; see [LICENSE](LICENSE). cmux is © Manaflow, Inc. and its contributors. The server is
built from their repository at install time and is not part of this one.
