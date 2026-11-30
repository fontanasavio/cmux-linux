"""One screen's split tree drawn into a container. The main area and the Dock each have one."""
import json

from gi.repository import Gtk

from .panes import PaneView, detach


def layout_shape(node):
    """The split tree without ratios, so a divider drag does not rebuild the panes."""
    if node["type"] == "split":
        return ["split", node["split"], node["dir"], layout_shape(node["a"]), layout_shape(node["b"])]
    return [node["type"], node.get("expanded", node.get("pane"))]


def splits(node):
    if node["type"] == "split":
        yield node
        yield from splits(node["a"])
        yield from splits(node["b"])


def leaves(node):
    if node["type"] == "split":
        return leaves(node["a"]) + leaves(node["b"])
    return [node["expanded"] if node["type"] == "stack" else node["pane"]]


def ancestors(node, pane):
    """Split nodes from the root down to `pane`, or None when it is not in this tree."""
    if node["type"] != "split":
        return [] if pane in leaves(node) else None
    for child in (node["a"], node["b"]):
        path = ancestors(child, pane)
        if path is not None:
            return [node] + path
    return None


class ScreenView:
    def __init__(self, win, container):
        self.win, self.container, self.views, self.paneds, self.shape = win, container, {}, {}, None

    def reset(self):
        for view in self.views.values():
            detach(view)
        self.views, self.paneds, self.shape = {}, {}, None

    def render(self, screen):
        """Draw `screen` (rebuilding only when its shape changed); returns the widget shown in its active pane."""
        panes = {p["id"]: p for p in screen["panes"]}
        zoomed = screen.get("zoomed_pane")
        layout = {"type": "leaf", "pane": zoomed} if zoomed in panes else screen["layout"]
        shape = json.dumps([screen["id"], layout_shape(layout)])
        if shape != self.shape:
            self.shape = shape
            for view in self.views.values():
                detach(view)
            self.views = {pid: self.views.get(pid) or PaneView(self.win, pid) for pid in leaves(layout)}
            self.paneds = {}
            self.container.set_child(self.build(layout))
        else:
            for node in splits(layout):
                paned = self.paneds.get(node["split"])
                if paned is not None and abs(paned.ratio - node["ratio"]) > 1e-3:
                    paned.ratio = node["ratio"]
                    self.win.apply_ratio(paned)
        target = None
        for pid, view in self.views.items():
            widget = view.update(panes.get(pid), pid == screen["active_pane"])
            if pid == screen["active_pane"]:
                target = widget
        return target

    def build(self, node):
        if node["type"] != "split":
            return self.views[leaves(node)[0]]
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL if node["dir"] == "right" else Gtk.Orientation.VERTICAL,
                          start_child=self.build(node["a"]), end_child=self.build(node["b"]),
                          shrink_start_child=False, shrink_end_child=False)
        paned.split_id, paned.ratio = node["split"], node["ratio"]
        paned.connect("notify::max-position", lambda p, _pspec: self.win.apply_ratio(p))
        drag = Gtk.GestureDrag(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        drag.connect("drag-end", lambda *_: self.win.on_divider_moved(paned))
        paned.add_controller(drag)
        self.paneds[node["split"]] = paned
        return paned
