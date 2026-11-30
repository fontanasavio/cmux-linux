"""Pinned workspaces and workspace groups (docs/workspace-groups.md).

The server has neither, so they live in this window's state file. The window mirrors them into the server's
workspace order (pinned rows first, each group contiguous with its anchor first), so the sidebar, Alt+1…9 and
drag-and-drop all see one order.
"""
from .conn import ws_key


def info(state, ws):
    return state["workspaces"].get(ws_key(ws), {})


def group_of(state, ws):
    gid = info(state, ws).get("group")
    return gid if gid in state["groups"] else None


def members(state, workspaces, gid):
    return [ws for ws in workspaces if group_of(state, ws) == gid]


def normalize(state, workspaces):
    """Drop groups with no live workspace; when an anchor is gone, its next member becomes the anchor. True if changed."""
    changed = False
    for gid in list(state["groups"]):
        keys = [ws_key(ws) for ws in members(state, workspaces, gid)]
        if not keys:
            del state["groups"][gid]
            changed = True
        elif state["groups"][gid].get("anchor") not in keys:
            state["groups"][gid]["anchor"] = keys[0]
            changed = True
    return changed


def is_anchor(state, ws):
    gid = group_of(state, ws)
    return gid is not None and state["groups"][gid].get("anchor") == ws_key(ws)


def desired_order(state, workspaces):
    """Workspace ids in sidebar order: pinned rows (workspaces or whole groups) first, each group kept together with
    its anchor first; everything else keeps its current order."""
    blocks, by_group = [], {}
    for ws in workspaces:
        gid = group_of(state, ws)
        if gid is None:
            blocks.append((bool(info(state, ws).get("pinned")), None, [ws]))
        elif gid in by_group:
            by_group[gid].append(ws)
        else:
            by_group[gid] = [ws]
            blocks.append((bool(state["groups"][gid].get("pinned")), gid, by_group[gid]))
    order = []
    for tier in (True, False):
        for pinned, gid, block in blocks:
            if pinned == tier:
                anchor = gid and state["groups"][gid].get("anchor")
                order += sorted(block, key=lambda ws: ws_key(ws) != anchor)  # stable sort: the anchor first
    return [ws["id"] for ws in order]


def next_move(current, desired):
    """(workspace id, insertion index) for the first misplaced workspace, or None when the order matches.
    Everything before the mismatch already matches, so the move is always leftwards and the index is final."""
    for index, (have, want) in enumerate(zip(current, desired, strict=True)):
        if have != want:
            return want, index
    return None


def new_group_id(state):
    n = 1
    while f"g{n}" in state["groups"]:
        n += 1
    return f"g{n}"


def new_group_name(state):
    names = {g.get("name") for g in state["groups"].values()}
    n = 1
    while f"Group {n}" in names:
        n += 1
    return f"Group {n}"
