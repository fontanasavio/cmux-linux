"""Custom sidebars: named views in the left sidebar, composed in an editor from native blocks. No code runs.

Definitions are declarative JSON in ~/.config/cmux-gtk/sidebars.json, shared by every window:
  {"version": 1, "selected": <view id or null for the workspace list>,
   "views": [{"id": "...", "name": "...", "blocks": [{"type": ..., "fields": [...], "group": ..., "filter": ..., "sort": ...}]}]}
Only the block types and option values in BLOCKS are accepted; anything else is dropped with a message. The only
actions a view offers are selecting a workspace and opening its task board.
"""
import copy
import json
import os
import re
import sys
import uuid

from gi.repository import Adw, GLib, Gtk, Pango

from .conn import tabs_of, unread, ws_key
from .kanban import COLUMNS, tasks

STATUS = {"": "No Status", "todo": "Todo", "working": "Working", "review": "In Review", "done": "Done"}
AGENT = {"blocked": "Needs input", "working": "Working", "done": "Done"}
COLUMN = dict(COLUMNS)
# type -> label, the fields it can show, and the allowed group / filter / sort values (the first is the default)
BLOCKS = {
    "workspaces": {"label": "Workspaces", "fields": ["status", "branch", "unread", "agent", "tasks"],
                   "group": ["none", "status"], "filter": ["all", "unread", "agents", "todo", "working", "review", "done"],
                   "sort": ["sidebar", "title", "status", "unread"]},
    "status": {"label": "Status Summary", "fields": [], "group": ["none"], "filter": ["all"], "sort": ["sidebar"]},
    "tasks": {"label": "Tasks", "fields": ["workspace", "column"], "group": ["none", "workspace", "column"],
              "filter": ["all", "todo", "doing", "done"], "sort": ["board", "title"]},
    "agents": {"label": "Agent Activity", "fields": ["workspace", "tab"], "group": ["none", "workspace"],
               "filter": ["all", "working", "blocked", "done"], "sort": ["sidebar", "state"]},
}
LABELS = {"none": "None", "status": "Status", "all": "All", "unread": "Unread", "agents": "With agents", "todo": "To do",
          "working": "Working", "review": "In Review", "done": "Done", "doing": "In progress", "blocked": "Needs input",
          "sidebar": "Sidebar order", "title": "Title", "board": "Board order", "state": "State", "workspace": "Workspace",
          "column": "Column", "branch": "Branch", "agent": "Agent", "tasks": "Tasks", "tab": "Tab"}
OPTIONS = ("group", "filter", "sort")
ID = re.compile(r"^[\w-]{1,40}$")
MAX_VIEWS, MAX_BLOCKS, MAX_NAME = 20, 12, 40


def new_block(kind):
    spec = BLOCKS[kind]
    return {"type": kind, "fields": list(spec["fields"]), **{k: spec[k][0] for k in OPTIONS}}


def clean_block(raw, errors, where):
    kind = raw.get("type") if isinstance(raw, dict) else None
    if kind not in BLOCKS:
        errors.append(f"{where}: unknown block {kind!r} ignored")
        return None
    spec, block = BLOCKS[kind], new_block(kind)
    extra = sorted(set(raw) - {"type", "fields", *OPTIONS})
    if extra:
        errors.append(f"{where}: {kind} block keys {', '.join(extra)} are not supported and were ignored")
    if "fields" in raw:
        fields = raw["fields"] if isinstance(raw["fields"], list) else []
        block["fields"] = [f for f in spec["fields"] if f in fields]
        if not isinstance(raw["fields"], list) or any(f not in spec["fields"] for f in fields):
            errors.append(f"{where}: {kind} block has unknown fields; only {', '.join(spec['fields']) or 'none'} are allowed")
    for key in OPTIONS:
        if key in raw and raw[key] not in spec[key]:
            errors.append(f"{where}: {kind} block {key} {raw[key]!r} is not one of {', '.join(spec[key])}")
        elif key in raw:
            block[key] = raw[key]
    return block


def validate(raw):
    """(clean definitions, list of problems). Never raises: whatever is invalid is dropped or reset to its default."""
    errors, views, seen = [], [], set()
    if not isinstance(raw, dict):
        return {"version": 1, "selected": None, "views": []}, ["the file is not a JSON object"]
    if not isinstance(raw.get("views", []), list):
        errors.append("views is not a list")
    for i, view in enumerate(raw.get("views") if isinstance(raw.get("views"), list) else []):
        if not isinstance(view, dict):
            errors.append(f"view {i + 1} is not an object")
            continue
        if len(views) == MAX_VIEWS:
            errors.append(f"only {MAX_VIEWS} views are kept")
            break
        name = view.get("name").strip()[:MAX_NAME] if isinstance(view.get("name"), str) else ""
        if not name:
            name = f"View {len(views) + 1}"
            errors.append(f"view {i + 1} has no name; called it {name}")
        ident = view.get("id")
        if not (isinstance(ident, str) and ID.match(ident)) or ident in seen:
            ident = uuid.uuid4().hex[:8]
            errors.append(f"{name}: missing or duplicate id; given a new one")
        seen.add(ident)
        blocks = view.get("blocks", [])
        if not isinstance(blocks, list):
            errors.append(f"{name}: blocks is not a list")
            blocks = []
        clean = [b for b in (clean_block(b, errors, name) for b in blocks) if b]
        if len(clean) > MAX_BLOCKS:
            errors.append(f"{name}: only {MAX_BLOCKS} blocks are kept")
        views.append({"id": ident, "name": name, "blocks": clean[:MAX_BLOCKS]})
    selected = raw.get("selected")
    return {"version": 1, "selected": selected if selected in seen else None, "views": views}, errors


class Sidebars:
    """The views file: load with validation, change, save atomically."""

    def __init__(self, path):
        self.path, self.errors = path, []
        raw = {}
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            keep = path + ".invalid"
            try:
                os.replace(path, keep)  # keep the person's file instead of overwriting it on the next change
            except OSError:
                keep = path
            self.errors.append(f"could not read it ({e}); kept as {keep}")
        self.data, problems = validate(raw)
        self.errors += problems
        if self.errors:
            print(f"cmux: {path}: " + "; ".join(self.errors), file=sys.stderr)

    @property
    def views(self):
        return self.data["views"]

    def view(self, ident):
        return next((v for v in self.views if v["id"] == ident), None)

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    def add(self, name, blocks=None):
        if len(self.views) >= MAX_VIEWS:
            return None
        view = {"id": uuid.uuid4().hex[:8], "name": (name.strip() or f"View {len(self.views) + 1}")[:MAX_NAME],
                "blocks": blocks if blocks is not None else [new_block("workspaces")]}
        self.views.append(view)
        self.data["selected"] = view["id"]
        return view

    def update(self, ident, name, blocks):
        """Replace a view's name and blocks with validated ones; returns the problems found."""
        view = self.view(ident)
        if view is None:
            return ["that view no longer exists"]
        clean, errors = validate({"views": [{"id": ident, "name": name, "blocks": blocks}]})
        view.update(name=clean["views"][0]["name"], blocks=clean["views"][0]["blocks"])
        return errors

    def remove(self, ident):
        self.data["views"] = [v for v in self.views if v["id"] != ident]
        if self.data["selected"] == ident:
            self.data["selected"] = None

    def move(self, ident, delta):
        i = next((i for i, v in enumerate(self.views) if v["id"] == ident), None)
        if i is None or not 0 <= i + delta < len(self.views):
            return False
        self.views.insert(i + delta, self.views.pop(i))
        return True

    def select(self, ident):
        self.data["selected"] = ident if self.view(ident) else None


def snapshot(win):
    """What blocks draw from: the window's workspaces in sidebar order, with their local status, tasks and agents."""
    out = []
    for order, ws in enumerate((win.tree or {}).get("workspaces", [])):
        info = win.state["workspaces"].get(ws_key(ws), {})
        agents = [(win.tab_title(t), win.agent_status(t)) for _p, t in tabs_of(ws) if win.agent_status(t)]
        out.append({"id": ws["id"], "key": ws_key(ws), "order": order, "title": win.workspace_title(ws),
                    "status": info.get("status") or "", "branch": win.meta.summary(ws)[1] or "",
                    "unread": sum(unread(t) for _p, t in tabs_of(ws)), "agents": agents, "tasks": tasks(dict(info))})
    return out


def item(title, subtitle="", action=None):
    return {"kind": "item", "title": title, "subtitle": subtitle, "action": action}


def grouped(entries, key, label):
    """Header rows between runs of entries with the same `key`; entries keep their order within a group."""
    order = []
    for entry in entries:
        if key(entry) not in order:
            order.append(key(entry))
    rows = []
    for value in order:
        rows.append({"kind": "header", "title": label(value)})
        rows += [e[1] for e in entries if key(e) == value]
    return rows


def rows(block, workspaces):
    """The rows a block shows: header rows and item rows, each item with an allowed action (or none)."""
    kind, fields = block["type"], block["fields"]
    if kind == "status":
        counts = {s: sum(w["status"] == s for w in workspaces) for s in STATUS}
        return [item(label, f"{counts[s]} workspace{'s' * (counts[s] != 1)}") for s, label in STATUS.items()]
    if kind == "workspaces":
        flt = block["filter"]
        shown = [w for w in workspaces if flt == "all" or (flt == "unread" and w["unread"]) or (flt == "agents" and w["agents"])
                 or w["status"] == flt]
        sort = {"sidebar": lambda w: w["order"], "title": lambda w: w["title"].lower(),
                "status": lambda w: list(STATUS).index(w["status"]), "unread": lambda w: -w["unread"]}[block["sort"]]
        entries = []
        for w in sorted(shown, key=sort):
            done = sum(t["column"] == "done" for t in w["tasks"])
            parts = {"status": w["status"] and STATUS[w["status"]], "branch": w["branch"], "unread": w["unread"] and f"{w['unread']} unread",
                     "agent": ", ".join(sorted({AGENT[s] for _t, s in w["agents"]})), "tasks": w["tasks"] and f"{done}/{len(w['tasks'])} tasks done"}
            entries.append((w, item(w["title"], " · ".join(str(parts[f]) for f in fields if parts[f]), ("select", w["id"]))))
        if block["group"] == "status":
            return grouped(entries, lambda e: e[0]["status"], STATUS.get)
        return [e[1] for e in entries]
    if kind == "tasks":
        entries = []
        for w in workspaces:
            for t in w["tasks"]:
                if block["filter"] in ("all", t["column"]):
                    parts = {"workspace": w["title"], "column": COLUMN[t["column"]]}
                    entries.append(((w, t), item(t["title"], " · ".join(parts[f] for f in fields), ("task", w["id"]))))
        if block["sort"] == "title":
            entries.sort(key=lambda e: e[0][1]["title"].lower())
        else:
            entries.sort(key=lambda e: (e[0][0]["order"], [c for c, _ in COLUMNS].index(e[0][1]["column"])))
        if block["group"] == "workspace":
            return grouped(entries, lambda e: e[0][0]["id"], {w["id"]: w["title"] for w in workspaces}.get)
        if block["group"] == "column":
            entries.sort(key=lambda e: [c for c, _ in COLUMNS].index(e[0][1]["column"]))  # stable: keeps the chosen order inside
            return grouped(entries, lambda e: e[0][1]["column"], COLUMN.get)
        return [e[1] for e in entries]
    entries = []  # agents
    for w in workspaces:
        for tab, state in w["agents"]:
            if block["filter"] in ("all", state):
                parts = {"workspace": w["title"], "tab": tab}
                entries.append(((w, state), item(AGENT[state], " · ".join(parts[f] for f in fields), ("select", w["id"]))))
    if block["sort"] == "state":
        entries.sort(key=lambda e: list(AGENT).index(e[0][1]))
    if block["group"] == "workspace":
        return grouped(entries, lambda e: e[0][0]["id"], {w["id"]: w["title"] for w in workspaces}.get)
    return [e[1] for e in entries]


def store(app):
    if getattr(app, "sidebars", None) is None:
        app.sidebars = Sidebars(os.path.join(GLib.get_user_config_dir(), "cmux-gtk", "sidebars.json"))
    return app.sidebars


class ViewsBar(Gtk.Box):
    """Tabs above the left sidebar: Workspaces (the standard list) and each custom view; + adds one, ⋮ edits it."""

    def __init__(self, win, stack):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win, self.stack, self.shown, self.drawn = win, stack, None, None
        self.store = store(win.app)
        bar = Gtk.Box(spacing=2, margin_start=6, margin_end=6, margin_bottom=4)
        self.tabs = Gtk.Box(spacing=2)
        bar.append(Gtk.ScrolledWindow(child=self.tabs, hexpand=True, vscrollbar_policy=Gtk.PolicyType.NEVER,
                                      hscrollbar_policy=Gtk.PolicyType.EXTERNAL))
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="New Sidebar View", css_classes=["flat", "circular"])
        add.update_property([Gtk.AccessibleProperty.LABEL], ["New sidebar view"])
        add.connect("clicked", lambda b: win.prompt(b, "", "View name", self.create))
        bar.append(add)
        self.edit = Gtk.MenuButton(icon_name="view-more-symbolic", tooltip_text="Edit Sidebar View", css_classes=["flat", "circular"])
        self.edit.update_property([Gtk.AccessibleProperty.LABEL], ["Sidebar view actions"])
        bar.append(self.edit)
        self.append(bar)
        self.list = Gtk.ListBox(css_classes=["navigation-sidebar"], selection_mode=Gtk.SelectionMode.NONE)
        self.list.connect("row-activated", lambda _l, row: self.run(row.action))
        self.list.set_placeholder(Gtk.Label(label="Nothing to show. Edit the view to add blocks.", wrap=True, margin_top=24,
                                            css_classes=["dim-label"]))
        stack.add_named(Gtk.ScrolledWindow(child=self.list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER), "view")
        if self.store.errors:
            GLib.idle_add(lambda: win.toast(f"Sidebar views: {self.store.errors[0]}") and False)
        self.refresh()

    def changed(self):
        self.store.save()
        for window in self.win.app.get_windows():
            if hasattr(window, "views_changed"):
                window.views_changed()

    def create(self, name):
        if self.store.add(name) is None:
            return self.win.toast(f"At most {MAX_VIEWS} views")
        self.changed()

    def pick(self, ident):
        if ident != self.store.data["selected"]:
            self.store.select(ident)
            self.changed()

    def refresh(self):
        """Redraw the tabs when the views change, and the shown view's rows when its data changes."""
        selected, views = self.store.data["selected"], self.store.views
        tabs = (selected, [(v["id"], v["name"]) for v in views])
        if tabs != self.shown:
            self.shown = tabs
            while child := self.tabs.get_first_child():
                self.tabs.remove(child)
            first = None
            for ident, name in [(None, "Workspaces")] + tabs[1]:
                button = Gtk.ToggleButton(label=name, active=ident == selected, css_classes=["flat"], group=first)
                # after the signal: picking redraws the tabs, destroying this button
                button.connect("toggled", lambda b, ident=ident: b.get_active() and GLib.idle_add(lambda: self.pick(ident) and False))
                first = first or button
                self.tabs.append(button)
            self.edit.set_visible(selected is not None)
            self.edit.set_menu_model(None)
            self.edit.set_popover(self.view_menu(selected) if selected else None)
            self.stack.set_visible_child_name("view" if selected else "workspaces")
        view = self.store.view(selected)
        if view is None or self.win.tree is None:
            return
        drawn = [r for block in view["blocks"] for r in [{"kind": "header", "title": BLOCKS[block["type"]]["label"], "block": True}]
                 + rows(block, snapshot(self.win))]
        if drawn == self.drawn:
            return
        self.drawn = drawn
        while child := self.list.get_first_child():
            self.list.remove(child)
        for r in drawn:
            if r["kind"] == "header":
                label = Gtk.Label(label=r["title"], xalign=0, css_classes=["heading" if r.get("block") else "caption-heading"],
                                  margin_top=10 if r.get("block") else 4, margin_start=6)
                row = Gtk.ListBoxRow(child=label, activatable=False, selectable=False)
                row.action = None
            else:
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                box.append(Gtk.Label(label=r["title"], xalign=0, ellipsize=Pango.EllipsizeMode.END))
                if r["subtitle"]:
                    box.append(Gtk.Label(label=r["subtitle"], xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption"]))
                row = Gtk.ListBoxRow(child=box, activatable=r["action"] is not None)
                row.action = r["action"]
            self.list.append(row)

    def run(self, action):
        """The allowed actions: select a workspace, or select it and open its Tasks board."""
        if not action:
            return
        kind, ident = action
        self.win.select_workspace(ident)
        if kind == "task":
            self.win.show_right("kanban")

    def view_menu(self, ident):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        popover = Gtk.Popover(child=box)
        view = self.store.view(ident)
        entries = [("Edit View…", lambda: ViewEditor(self, ident).present(self.win)),
                   ("Rename…", lambda: self.win.prompt(self.edit, view["name"], "View name",
                                                       lambda text: text.strip() and not self.store.update(ident, text, view["blocks"]) and self.changed())),
                   ("Move Left", lambda: self.store.move(ident, -1) and self.changed()),
                   ("Move Right", lambda: self.store.move(ident, 1) and self.changed()),
                   ("Delete View", lambda: (self.store.remove(ident), self.changed()))]
        for label, fn in entries:
            button = Gtk.Button(label=label, css_classes=["flat"] + (["error"] if label == "Delete View" else []))
            button.connect("clicked", lambda _b, fn=fn: (popover.popdown(), GLib.idle_add(lambda: fn() and False)))
            box.append(button)
        return popover


class ViewEditor(Adw.Dialog):
    """Name and blocks of one view, edited on a copy; Save validates and stores it."""

    def __init__(self, bar, ident):
        super().__init__(title="Edit Sidebar View", content_width=420, content_height=560)
        self.bar, self.ident = bar, ident
        view = bar.store.view(ident)
        self.blocks = copy.deepcopy(view["blocks"])
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel, save = Gtk.Button(label="Cancel"), Gtk.Button(label="Save", css_classes=["suggested-action"])
        cancel.connect("clicked", lambda _b: self.close())
        save.connect("clicked", lambda _b: self.save())
        header.pack_start(cancel)
        header.pack_end(save)
        self.name = Adw.EntryRow(title="Name", text=view["name"])
        self.body = Adw.Bin()
        toolbar = Adw.ToolbarView(content=self.body)
        toolbar.add_top_bar(header)
        self.set_child(toolbar)
        self.build()

    def build(self):
        page = Adw.PreferencesPage()
        names = Adw.PreferencesGroup()
        self.name = Adw.EntryRow(title="Name", text=self.name.get_text())  # a fresh row: the old page goes away with its widgets
        names.add(self.name)
        page.add(names)
        for i, block in enumerate(self.blocks):
            spec = BLOCKS[block["type"]]
            group = Adw.PreferencesGroup(title=spec["label"])
            tools = Gtk.Box(spacing=2)
            for icon, tip, fn, ok in (("go-up-symbolic", "Move Block Up", lambda i=i: self.swap(i, i - 1), i > 0),
                                      ("go-down-symbolic", "Move Block Down", lambda i=i: self.swap(i, i + 1), i < len(self.blocks) - 1),
                                      ("user-trash-symbolic", "Remove Block", lambda i=i: self.remove(i), True)):
                button = Gtk.Button(icon_name=icon, tooltip_text=tip, sensitive=ok, css_classes=["flat", "circular"])
                button.update_property([Gtk.AccessibleProperty.LABEL], [f"{tip}: {spec['label']}"])
                button.connect("clicked", lambda _b, fn=fn: GLib.idle_add(lambda: fn() and False))
                tools.append(button)
            group.set_header_suffix(tools)
            for key in OPTIONS:
                if len(spec[key]) > 1:
                    combo = Adw.ComboRow(title=key.capitalize(), model=Gtk.StringList.new([LABELS[v] for v in spec[key]]),
                                         selected=spec[key].index(block[key]))
                    combo.connect("notify::selected", lambda c, _p, block=block, key=key, values=spec[key]: block.__setitem__(key, values[c.get_selected()]))
                    group.add(combo)
            for field in spec["fields"]:
                switch = Adw.SwitchRow(title=f"Show {LABELS[field].lower()}", active=field in block["fields"])
                switch.connect("notify::active", lambda s, _p, block=block, field=field, order=spec["fields"]: block.__setitem__(
                    "fields", [f for f in order if (f == field and s.get_active()) or (f != field and f in block["fields"])]))
                group.add(switch)
            page.add(group)
        adding = Adw.PreferencesGroup(title="Add Block", description="Blocks show current cmux data; selecting a row selects its workspace.")
        for kind, spec in BLOCKS.items():
            row = Adw.ActionRow(title=spec["label"], activatable=True, sensitive=len(self.blocks) < MAX_BLOCKS)
            row.add_suffix(Gtk.Image(icon_name="list-add-symbolic"))
            row.connect("activated", lambda _r, kind=kind: GLib.idle_add(lambda: self.blocks.append(new_block(kind)) or self.build() or False))
            adding.add(row)
        page.add(adding)
        self.body.set_child(page)

    def swap(self, i, j):
        self.blocks[i], self.blocks[j] = self.blocks[j], self.blocks[i]
        self.build()

    def remove(self, i):
        del self.blocks[i]
        self.build()

    def save(self):
        errors = self.bar.store.update(self.ident, self.name.get_text(), self.blocks)
        if errors:
            self.bar.win.toast(f"Sidebar view: {errors[0]}")
        self.bar.changed()
        self.close()
