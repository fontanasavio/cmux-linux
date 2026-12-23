<div align="center">

<img src="assets/cmux.png" width="112" alt="cmux icon">

# cmux for Linux

**The terminal built for coding agents, as a native GTK4 desktop app.**

[![License: GPL v3+](https://img.shields.io/badge/license-GPL--3.0--or--later-blue)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-333?logo=linux&logoColor=white)
![GTK4 + libadwaita](https://img.shields.io/badge/GTK4-libadwaita-4a86cf?logo=gtk&logoColor=white)
![Python 3](https://img.shields.io/badge/python-3-3776ab?logo=python&logoColor=white)

[Quick start](#quick-start) · [Features](#features) · [Tasks board](#tasks-board) · [Shortcuts](#shortcuts) · [Troubleshooting](#troubleshooting) · [Development](#development)

</div>

---

An unofficial Linux port of [cmux](https://github.com/manaflow-ai/cmux), modeled on the cmux Mac app. It is not made or
supported by Manaflow.

Run several coding agents side by side and see at a glance which one is working, which one is done and which one is
**waiting for you**.

## Highlights

| | |
| --- | --- |
| 🧭 **Workspaces** | Sidebar cards with agent state, branch, directory, linked PR and listening ports |
| 🪟 **Splits and tabs** | Terminals and browser tabs in any layout, with drag and drop |
| 🔔 **Agent awareness** | Panes turn amber when an agent needs input; answer permission requests from the Feed |
| 📋 **Copy from the answer** | Commands, links and code taken from the agent's transcript, never cut or wrapped |
| ✅ **Tasks board** | A kanban per workspace that you and your agents share, from the window or the CLI |
| 💾 **Persistence** | Terminals outlive the window; layouts and recent output come back after a reboot |

## Contents

- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [Usage](#usage)
- [Features](#features)
- [Tasks board](#tasks-board)
- [Shortcuts](#shortcuts)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Phone panel for the Tasks board](#phone-panel-for-the-tasks-board-optional)
- [Not ported](#not-ported)
- [Development](#development)
- [License](#license)

## How it works

The app is a client of `cmux-tui`, the cmux session server. The server owns workspaces, splits, tabs and terminals, and
the window mirrors them over [protocol v12](https://github.com/manaflow-ai/cmux/blob/main/cmux-tui/docs/protocol.md),
with VTE for terminals and WebKitGTK for browser tabs.

```mermaid
flowchart LR
    subgraph app["cmux-gtk (window)"]
        VTE["VTE terminals"]
        WEB["WebKitGTK tabs"]
    end
    subgraph scope["its own systemd scope"]
        TUI["cmux-tui server"]
        SH["shells and agents"]
    end
    CLI["cmux-gtk tasks / log"]
    STATE[("session state")]
    VTE <-->|"protocol v12, Unix socket"| TUI
    TUI --> SH
    app <--> STATE
    SH --> CLI --> STATE
```

Closing the window leaves the server and its terminals running, so reopening shows them again.

## Quick start

> Tested on Ubuntu with GNOME (Wayland and X11). Other distributions work with the same libraries.

### 1. Install the dependencies

```bash
sudo apt install git python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91
```

<details>
<summary><b>Optional packages</b> (browser tabs, login import, faster Find, pull request status)</summary>

```bash
sudo apt install gir1.2-webkit-6.0 gir1.2-soup-3.0 gir1.2-secret-1 python3-cryptography ripgrep gh
```

</details>

<details>
<summary><b>Build tools for the server</b> (needed once, on the first install)</summary>

- A C toolchain and libclang (bindgen reads Ghostty's C header with it):
  `sudo apt install build-essential libclang-dev`
- Rust through [rustup](https://rustup.rs); the build selects its own toolchain version:
  `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh`
- [Zig 0.16](https://ziglang.org/download/), unpacked anywhere with `zig` on your `PATH`; it builds Ghostty's terminal
  engine.

</details>

### 2. Clone and install

```bash
git clone https://github.com/fontanasavio/cmux-linux.git
cd cmux-linux
./install.sh --default-terminal
```

The first run fetches only the server's sources (`cmux-tui` and the `ghostty` submodule of
[manaflow-ai/cmux](https://github.com/manaflow-ai/cmux), pinned to the commit this port is tested with) into `.build/`
and compiles them, which takes several minutes. Then it copies the app to `~/.local/share/cmux-gtk`, puts `cmux-gtk`
and `cmux-tui` in `~/.local/bin`, and adds a desktop entry and icon.

| Task | Command |
| --- | --- |
| Update | `git pull && ./install.sh` (the server is rebuilt only when the pinned commit changes) |
| Reuse a server you already built | `CMUX_TUI_BIN=/path/to/cmux-tui ./install.sh` |
| Build a `.deb` | `./build-deb.sh` (after `./install.sh`) |
| Uninstall | `./install.sh --uninstall` (settings, sessions and browser data stay) |

A session that is already running keeps its server until the server is restarted.

<details>
<summary><b>Making cmux the default terminal</b></summary>

`--default-terminal` puts cmux first in the `xdg-terminal-exec` lists, so <kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>T</kbd>
and "Open in Terminal" open it; leave it out to keep your current terminal. Programs that call `x-terminal-emulator`
use a system alternative:

```bash
sudo update-alternatives --install /usr/bin/x-terminal-emulator x-terminal-emulator ~/.local/bin/cmux-gtk 60
```

</details>

## Usage

```bash
cmux-gtk                                  # the windows open at last quit, else session "main"
cmux-gtk --working-directory ~/src/app    # a new workspace there (in the running app, if any)
cmux-gtk -e htop                          # a workspace running a command; closes when it ends (--hold keeps it)
cmux-gtk --session work                   # another session
```

- One instance runs per user: launching again hands the request to it.
- The server starts when the session is not running, using `$CMUX_TUI_BIN`, `cmux-tui` on `PATH`,
  `~/.local/bin/cmux-tui`, or this checkout's build.
- The window comes back with the size, maximized state and sidebar visibility you left it in.
- **Quit** leaves the terminals and the server running. **Main menu → Quit and End Everything…** ends every terminal of
  the session (agents included), stops the server and what they left running, then quits.
- `--socket` runs a separate instance on an explicit socket; `CMUX_GTK_APP_ID` gives a dev build its own
  single-instance identity.

## Features

Open a section to read the details.

<details>
<summary><b>Workspaces and sidebar</b></summary>

- Cards show unread count, agent state (working, needs input, done), latest notification, description, linked PR,
  listening ports, branch • directory and color. Drag to reorder; drop a tab on a card to move it there.
- Workspace status (Todo, Working, In Review, Done) and a checklist on the card; Mark as Done; any color through Choose
  Custom Color. <kbd>Ctrl</kbd>+click selects several cards; New Group from Selection groups them.
- Pinned workspaces stay on top. Groups are collapsible sections headed by their anchor workspace, with a `+` for a new
  workspace in the group.
- Cards and board columns have G2 (superellipse) corners, whose curvature changes continuously, drawn by
  `cmux_gtk/g2.py`.
- Sign in with `gh auth login` to see linked pull requests.

</details>

<details>
<summary><b>Panes, tabs and terminals</b></summary>

- Every pane has a tab bar: copy from the answer, new terminal, new browser, split right and split down.
- Drag tabs between panes, double-click to rename, middle-click to close, drag dividers to resize.
- New terminals and splits open in the folder the workspace's first terminal reported. The card's **Open New Terminals
  in the Current Folder** pins another folder.
- **Pin Tab** swaps the close button for a pin; Close Tab, middle-click, Close Other Tabs and Close Workspace leave it
  alone.
- Drop files on a terminal to type their quoted paths.
- A terminal whose stream the server drops (a very fast program can outrun it) reattaches by itself.
- Ghostty `window-padding-x`/`-y` apply.

> In a program that uses the mouse (Claude Code, vim, htop), hold <kbd>Shift</kbd> while dragging to select text.

</details>

<details>
<summary><b>Copy from the agent's answer</b></summary>

The **Copy** button of each pane (also <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Y</kbd> and the terminal's right-click
menu) lists, from Claude Code's last answer:

1. its code blocks,
2. its links,
3. its `inline commands`,
4. the whole answer and the visible screen.

One click copies. The text comes from the agent's transcript, so a command the screen cuts or wraps is copied whole. A
terminal without an agent offers its visible screen.

</details>

<details>
<summary><b>Agents, Feed and notifications</b></summary>

- A pane and its tab turn **amber** while an agent waits for you. A blue ring means an unread notification.
- Cards and the Feed show how long an agent has been in its state ("Done · 12m"). One that works longer than
  **Settings → Notifications** says (30 minutes by default, 0 never) is reported once.
- The **Feed** lists agents waiting for input, finished turns you have not seen, agents at work, and Claude Code
  permission requests with Allow / Always Allow / Deny (also as desktop notification buttons). `AskUserQuestion` shows
  its options; a finished plan shows in full with Approve, Approve in Auto Mode, or Keep Planning.
- Settings turns on the `PermissionRequest` hook that sends requests to the Feed, and can add it to Gemini, Grok,
  Copilot, CodeBuddy, Factory and Qoder when installed. Without an answer, the agent asks in the terminal as usual.
- Notifications: ring on panes, dot on tabs, bell popover, jump to latest unread, desktop pop-ups while in the
  background, and a sound, each switchable in Settings.

</details>

<details>
<summary><b>Right sidebar: Dock, Feed, Files and Find</b></summary>

Toggle it with <kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>B</kbd>.

- **Dock:** terminals and browsers beside the main area, kept per workspace. A project's `.cmux/dock.json` (or
  `~/.config/cmux/dock.json`) seeds it, after a trust prompt for project files. Settings can make it one Dock shared by
  all workspaces.
- **Files:** the repository's file tree; a file opens in `$VISUAL`/`$EDITOR`, right-click inserts or copies its path.
- **Find:** text search of the focused terminal's repository (ripgrep, else git grep or grep); a result opens at its
  line.

</details>

<details>
<summary><b>Built-in browser</b></summary>

- Address bar, back, forward, reload, developer tools and find. <kbd>Ctrl</kbd>+click a terminal link to open it here.
- A page that does not load shows why, with Try again. A local HTTPS address with a self-signed certificate also offers
  Continue anyway, for that tab session only.
- Camera, microphone, location and notification requests ask first.
- Sign-in popups open as real popups tied to the page; new-window links open a tab.
- Phone mode (mobile user agent, 390 px view), <kbd>Ctrl</kbd>+wheel zoom, printing, downloads with Show in Folder.
- **Import Logins from Another Browser** copies cookies from Firefox, Chrome, Chromium, Brave or Edge, all sites or one.

</details>

<details>
<summary><b>Sessions, restore and reopening</b></summary>

- Every 8 seconds each workspace's splits, tabs, names, working directories, browser URLs and last 4000 lines of output
  are saved. After a reboot the workspaces come back with fresh shells in the same places, showing the earlier text.
  Running programs do not come back.
- Closing a tab or a workspace ends its terminals, as on macOS. Settings → Workspaces can keep them running, listed
  under **Terminals Without a Tab**.
- **Reopen Closed Workspace** rebuilds splits, tabs, folders and URLs, puts back every terminal still running, and
  restores the Tasks board, checklist, color and description (main screen only).
- **Reopen Last Closed** brings back a tab, browser or workspace in the same place.
- **Recover Tasks Board…** copies the board of a workspace that no longer exists into the current one.
- A state file that cannot be read is copied to `main.json.corrupt-<time>` before it is replaced.

</details>

<details>
<summary><b>SSH workspaces</b></summary>

Terminals, new tabs and splits run on the host over one shared connection. Browser tabs go through it, so remote
`localhost` works. Files dropped on a terminal are uploaded to the host first. Optionally attach to (or create) a tmux
session there.

</details>

<details>
<summary><b>Command palette and <code>cmux.json</code></b></summary>

- The palette has every action, workspace, tab and `cmux.json` command. Settings has a shortcut editor. Each session
  gets one window (<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>N</kbd>), restored at launch.
- `cmux.json` (project `cmux.json` or `.cmux/cmux.json`, and `~/.config/cmux/cmux.json`) supports `command` entries,
  `workspace` layouts, `actions` and `workspaceGroups`.
- Commands and actions from a project's file always ask before running.

</details>

## Tasks board

Each workspace has a board with **To do**, **In progress** and **Done**, shown as columns or as a filterable list. Open
it with the Tasks button beside the bell. It stays local: nothing is synced.

- Cards are numbered (`#1`, `#2`, …) with creation date and time, and can carry a description, a priority
  (Urgent, High, Medium, Low) and a tag (Feature, Bug, Idea, Doubt).
- A **Waiting** card has ✓ OK and ✗ Failed buttons: OK moves it to Done, Failed back to In progress.
- The pin beside the title locks the panel's width.
- The **Log** tab keeps what each session did, decided and left open.

### From a terminal or an agent

The open window follows every change at once.

| Command | What it does |
| --- | --- |
| `cmux-gtk tasks list [--json] [--column todo\|doing\|done]` | Show the board |
| `cmux-gtk tasks add "Title" [--priority high] [--tags bug]` | Add a card |
| `cmux-gtk tasks move 2 done` | Move card #2 |
| `cmux-gtk tasks update 2 --description "…"` | Edit a card |
| `cmux-gtk tasks resolve 2 ok\|failed` | Answer a waiting card |
| `cmux-gtk tasks claim 2 --agent NAME` / `release 2` | Take or drop a card |
| `cmux-gtk tasks delete 2` | Delete a card |
| `cmux-gtk tasks orphans` / `adopt KEY` | Recover a board |
| `cmux-gtk log add "…"` / `log list --last 3` | Write and read the session log |

Inside a cmux terminal these act on that terminal's workspace; elsewhere pass `-w <name|ws_id|key>` (and `--session`).

<details>
<summary><b>Teaching an agent to use the board</b></summary>

Claude Code started in a cmux terminal is told about the board and the Log through a `SessionStart` hook the app keeps
in `~/.claude/settings.json` (**Settings → Tell Claude Code about cmux**, on by default, silent in other terminals).

For other agents, add this to their `AGENTS.md`:

```text
The cmux Tasks board of this workspace is managed with `cmux-gtk tasks` (run `cmux-gtk tasks --help`):
`list --json`, `add "title" --column todo`, `claim N --agent NAME`, `move N doing|done`,
`update N --description …`, `resolve N ok|failed` for a card tagged waiting.
Do not edit the state file by hand.
```

</details>

## Shortcuts

Mac <kbd>⌘</kbd> is <kbd>Ctrl</kbd>+<kbd>Shift</kbd> (plain <kbd>Ctrl</kbd> keys belong to the terminal), <kbd>⌘</kbd><kbd>⇧</kbd> is
<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>, and <kbd>⌥</kbd><kbd>⌘</kbd> is <kbd>Ctrl</kbd>+<kbd>Alt</kbd>. The command palette
(<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>P</kbd>) lists every action, and Settings can change any shortcut.

| Action | Linux | Mac |
| --- | --- | --- |
| New / close / rename workspace | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>N</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>W</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>R</kbd> | ⌘N / ⌘⇧W / ⌘⇧R |
| New group from selection | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>G</kbd> | ⌘⇧G |
| Workspace 1–8, last | <kbd>Alt</kbd>+<kbd>1</kbd>…<kbd>9</kbd> | ⌘1…9 |
| New / close tab | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>T</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>W</kbd> | ⌘T / ⌘W |
| Next / previous tab, tab 1–9 | <kbd>Ctrl</kbd>+<kbd>Tab</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Tab</kbd>, <kbd>Ctrl</kbd>+<kbd>1</kbd>…<kbd>9</kbd> | ⌃Tab / ⌃⇧Tab, ⌃1…9 |
| Split right / down | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>D</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>D</kbd> | ⌘D / ⌘⇧D |
| Focus / resize pane | <kbd>Ctrl</kbd>+<kbd>Alt</kbd>+arrows / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+arrows | ⌥⌘arrows / ⌃⇧HJKL |
| Browser in split / address bar | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>L</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>L</kbd> | ⌘⇧L / ⌘L |
| Notifications / latest unread | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>I</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>U</kbd> | ⌘I / ⌘⇧U |
| Find / find in directory | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>F</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>F</kbd> | ⌘F / ⌘⇧F |
| Copy / paste | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>C</kbd> (or <kbd>Ctrl</kbd>+<kbd>C</kbd> with a selection) / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>V</kbd> | ⌘C / ⌘V |
| Copy from answer / whole answer | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Y</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>Y</kbd> | — |
| Copy screen / scrollback | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>C</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>A</kbd> | — |
| Clear scrollback | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>K</kbd> | ⌘K |
| Reopen last closed | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>T</kbd> | ⌘⇧T |
| Toggle right sidebar | <kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>B</kbd> | ⌥⌘B |
| Sidebar / palette / settings | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>B</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>P</kbd> / <kbd>Ctrl</kbd>+<kbd>,</kbd> | ⌘B / ⌘⇧P / ⌘, |

## Configuration

| What | Where |
| --- | --- |
| Fonts and colors | `~/.config/ghostty/config`; **Settings** (<kbd>Ctrl</kbd>+<kbd>,</kbd>) can override them |
| App settings | `~/.config/cmux-gtk/settings.json` |
| Session state, boards and saved output | `~/.local/state/cmux-gtk/` |
| Commands, layouts and actions | `cmux.json` (project or `~/.config/cmux/`) |
| Dock | `.cmux/dock.json` or `~/.config/cmux/dock.json` |

## Troubleshooting

<details>
<summary><b>Everything closed at once when the machine ran out of memory</b></summary>

The server runs in its own systemd scope with `OOMPolicy=continue`, so an out-of-memory kill takes only the process the
kernel picks. This needs systemd 253 or newer, and applies to a server started by this version: restart the computer,
or use **Quit and End Everything…** and open cmux again. To see what was killed:

```bash
journalctl -k | grep -i "out of memory"
```

</details>

<details>
<summary><b>The window says it cannot reach the session</b></summary>

Check that `cmux-tui` is installed (`command -v cmux-tui`) and read its log at `~/.local/state/cmux-tui/client.log`.

</details>

<details>
<summary><b>The browser tab asks for WebKitGTK</b></summary>

```bash
sudo apt install gir1.2-webkit-6.0
```

Then reopen the tab.

</details>

<details>
<summary><b>An update does not seem to apply</b></summary>

Run `./install.sh` again and restart the window. The server is replaced only when it is restarted.

</details>

## Phone panel for the Tasks board (optional)

`web/` holds a small web app to read the boards from a phone, add cards, move them and answer waiting ones. It listens
on `127.0.0.1` only, keeps its login in MySQL (Argon2id, rate limited) and can be published through a Cloudflare
tunnel. It is not installed by `install.sh`.

<details>
<summary><b>Pieces</b></summary>

| File | Role |
| --- | --- |
| `web/server.py` | HTTP server; calls `cmux-gtk tasks`. `server.py create-user NAME` creates a login |
| `web/schema.sql` | MySQL tables |
| `web/tunnel.py` | Opens a `cloudflared` tunnel and records its address in Cloudflare KV |
| `web/*.service` | systemd user units; adjust the paths to your checkout |

It needs the Python packages `pymysql` and `argon2-cffi`, and reads `~/.config/cmux-tasks/env`.

</details>

## Not ported

- Services the Mac app gets from cmux Cloud or Apple platforms: Cloud workspaces and machines, iOS pairing and
  simulator, account and billing, agent chat.
- The Mac's custom sidebars written in a SwiftUI format.
- Resuming agent sessions after a restart.
- A Feed bridge for Codex, OpenCode and the YAML/TOML-configured agents (Hermes, Kimi, Kiro).
- SF Symbol icons in `cmux.json`.

## Development

| Path | What it is |
| --- | --- |
| `cmux_gtk/` | The app (Python, GTK4, libadwaita, VTE, WebKitGTK) |
| `cmux_gtk/icons/` | cmux's own symbolic icons, drawn to match the Yaru icons of the desktop |
| `cmux-gtk` | Launcher |
| `install.sh`, `build-deb.sh` | Install, uninstall and packaging |
| `com.cmuxterm.gtk.desktop` | Desktop entry template |
| `assets/cmux.png` | App icon, from the cmux macOS app |
| `web/` | Optional phone panel |
| `test_cmux_gtk.py` | Tests, including end-to-end ones against a real server |

Run the tests with:

```bash
CMUX_TUI_BIN=.build/cmux/cmux-tui/target/release/cmux-tui python3 -m unittest test_cmux_gtk
```

The end-to-end tests start their own server in a temporary directory and never touch your sessions.

Every change goes through a temporary branch and a pull request, merged into `main` only after it is tested and
approved: see [CONTRIBUTING.md](CONTRIBUTING.md). Issues and pull requests are welcome.

## License

GPL-3.0-or-later, like cmux; see [LICENSE](LICENSE). cmux is © Manaflow, Inc. and its contributors. The server is built
from their repository at install time and is not part of this one.
