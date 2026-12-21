"""Every window action with its label and default Linux shortcut.

Mac ⌘ maps to Ctrl+Shift (Ctrl alone belongs to the terminal), ⌘⇧ to Ctrl+Shift+Alt and ⌥⌘ to Ctrl+Alt.
Settings can override any shortcut; the command palette lists every entry.
"""

ACTIONS = [
    # Workspaces
    ("new-workspace", "New Workspace", ["<Ctrl><Shift>n"]),
    ("close-workspace", "Close Workspace", ["<Ctrl><Shift><Alt>w"]),
    ("rename-workspace", "Rename Workspace…", ["<Ctrl><Shift><Alt>r"]),
    ("edit-description", "Edit Workspace Description…", ["<Ctrl><Alt>e"]),
    ("next-workspace", "Next Workspace", ["<Ctrl><Shift>Page_Down"]),
    ("previous-workspace", "Previous Workspace", ["<Ctrl><Shift>Page_Up"]),
    ("toggle-sidebar", "Toggle Sidebar", ["<Ctrl><Shift>b"]),
    ("toggle-right-sidebar", "Toggle Right Sidebar", ["<Ctrl><Alt>b"]),
    ("show-dock", "Show Dock", []),
    ("show-feed", "Show Feed", []),
    ("show-files", "Show Files", []),
    ("show-tasks", "Toggle Tasks", []),
    ("reload-dock-config", "Reload Dock Config", []),
    ("toggle-pin", "Pin or Unpin Workspace", []),
    ("new-group", "New Workspace Group", []),
    ("group-selection", "New Group from Selection", ["<Ctrl><Shift><Alt>g"]),
    ("mark-done", "Mark Workspace as Done", []),
    ("add-checklist-item", "Add Checklist Item…", []),
    ("new-ssh-workspace", "New SSH Workspace…", []),
    # Surfaces
    ("new-tab", "New Terminal Tab", ["<Ctrl><Shift>t"]),
    ("close-tab", "Close Tab", ["<Ctrl><Shift>w"]),
    ("rename-tab", "Rename Tab…", []),
    ("reopen-closed", "Reopen Last Closed", ["<Ctrl><Shift><Alt>t"]),
    ("reopen-closed-workspace", "Reopen Closed Workspace", []),
    ("unplaced-terminals", "Terminals Without a Tab…", []),
    ("recover-tasks", "Recover Tasks Board…", []),
    ("next-tab", "Next Tab", ["<Ctrl>Tab", "<Ctrl>Page_Down"]),
    ("previous-tab", "Previous Tab", ["<Ctrl><Shift>ISO_Left_Tab", "<Ctrl>Page_Up"]),
    # Split panes
    ("split-right", "Split Right", ["<Ctrl><Shift>d"]),
    ("split-down", "Split Down", ["<Ctrl><Shift><Alt>d"]),
    ("focus-left", "Focus Pane Left", ["<Ctrl><Alt>Left"]),
    ("focus-right", "Focus Pane Right", ["<Ctrl><Alt>Right"]),
    ("focus-up", "Focus Pane Up", ["<Ctrl><Alt>Up"]),
    ("focus-down", "Focus Pane Down", ["<Ctrl><Alt>Down"]),
    ("resize-left", "Resize Pane Left", ["<Ctrl><Shift><Alt>Left"]),
    ("resize-right", "Resize Pane Right", ["<Ctrl><Shift><Alt>Right"]),
    ("resize-up", "Resize Pane Up", ["<Ctrl><Shift><Alt>Up"]),
    ("resize-down", "Resize Pane Down", ["<Ctrl><Shift><Alt>Down"]),
    ("toggle-zoom", "Zoom Pane", ["<Ctrl><Shift>Return"]),
    ("equalize-splits", "Equalize Splits", []),
    ("flash-pane", "Flash Focused Pane", ["<Ctrl><Shift><Alt>h"]),
    # Browser
    ("new-browser", "Open Browser in Split", ["<Ctrl><Shift><Alt>l"]),
    ("new-browser-tab", "New Browser Tab", []),
    ("focus-address", "Focus Address Bar", ["<Ctrl><Shift>l"]),
    ("devtools", "Toggle Developer Tools", ["<Ctrl><Alt>i"]),
    ("import-browser", "Import Logins from Another Browser…", []),
    # Notifications
    ("show-notifications", "Show Notifications", ["<Ctrl><Shift>i"]),
    ("jump-unread", "Jump to Latest Unread", ["<Ctrl><Shift><Alt>u"]),
    ("toggle-unread", "Toggle Unread", ["<Ctrl><Alt>u"]),
    ("defer-unread", "Mark as Oldest Unread and Jump to Next", ["<Ctrl><Super>u"]),
    ("mark-all-read", "Mark All Notifications Read", []),
    ("clear-notifications", "Clear All Notifications", []),
    # Find
    ("find", "Find", ["<Ctrl><Shift>f"]),
    ("find-next", "Find Next", ["<Ctrl><Shift>g"]),
    ("find-previous", "Find Previous", ["<Ctrl><Alt>g"]),
    ("use-selection-for-find", "Use Selection for Find", ["<Ctrl><Shift>e"]),
    ("find-in-directory", "Find in Directory…", ["<Ctrl><Shift><Alt>f"]),
    # Terminal
    ("clear-scrollback", "Clear Scrollback", ["<Ctrl><Shift>k"]),
    ("copy", "Copy", ["<Ctrl><Shift>c"]),
    ("copy-code", "Copy Code from the Agent's Last Answer…", ["<Ctrl><Shift>y"]),
    ("copy-answer", "Copy the Agent's Last Answer", ["<Ctrl><Shift><Alt>y"]),
    ("copy-screen", "Copy Visible Screen", ["<Ctrl><Shift><Alt>c"]),
    ("copy-scrollback", "Copy Whole Scrollback", ["<Ctrl><Shift><Alt>a"]),
    ("paste", "Paste", ["<Ctrl><Shift>v"]),
    ("zoom-in", "Increase Font Size", ["<Ctrl>plus", "<Ctrl>equal", "<Ctrl>KP_Add"]),
    ("zoom-out", "Decrease Font Size", ["<Ctrl>minus", "<Ctrl>KP_Subtract"]),
    ("zoom-reset", "Reset Font Size", ["<Ctrl>0"]),
    # Window
    ("command-palette", "Command Palette", ["<Ctrl><Shift>p"]),
    ("back", "Back", []),
    ("forward", "Forward", []),
    ("new-window", "New Window", ["<Ctrl><Shift><Alt>n"]),
    ("settings", "Settings", ["<Ctrl>comma"]),
    ("reload-config", "Reload Configuration", ["<Ctrl><Shift>comma"]),
    ("quit", "Quit", ["<Ctrl><Shift>q"]),
    ("quit-all", "Quit and End Everything", []),
]
# Workspace 1–8 and last (Mac ⌘1–9), tab 1–8 and last (Mac ⌃1–9).
ACTIONS += [(f"workspace-{n}", f"Workspace {n}" if n < 9 else "Last Workspace", [f"<Alt>{n}"]) for n in range(1, 10)]
ACTIONS += [(f"tab-{n}", f"Tab {n}" if n < 9 else "Last Tab", [f"<Ctrl>{n}"]) for n in range(1, 10)]

LABELS = {name: label for name, label, _accels in ACTIONS}


def accels(settings, name):
    if name in settings["shortcuts"]:  # an empty list is a cleared shortcut, not a missing one
        return settings["shortcuts"][name]
    return next(a for n, _l, a in ACTIONS if n == name)
