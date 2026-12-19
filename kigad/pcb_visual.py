# SPDX-License-Identifier: AGPL-3.0-or-later
"""PCB adapter. Only numbers, strings and snapshots cross GUI dispatches."""
import json
import pcbnew
import wx

from . import context, mcp, tools
from .mcp_activity import EDIT, INSPECT, LIMIT


def identity():
    board = pcbnew.GetBoard()
    return (context.uuid_of(board), board.GetFileName()) if board is not None else None


def _find(board, uid, kind):
    pools = {"FOOTPRINT": board.GetFootprints, "ZONE": board.Zones,
             "PCB_TRACK": board.GetTracks, "PCB_VIA": board.GetTracks, "PCB_ARC": board.GetTracks}
    pool = pools.get(kind, board.GetDrawings)
    for item in pool():
        if context.uuid_of(item) == uid and item.GetClass() == kind:
            return item
    raise RuntimeError("The target is no longer available.")


def _highlight(item, duration):
    # Never retain a SWIG object across a yield or clear a pre-existing highlight.
    try:
        if not wx.GetApp() or item.IsBrightened():
            return
        key, kind, uid = identity(), item.GetClass(), context.uuid_of(item)
        if not uid:
            return

        def clear():
            try:
                if identity() == key:
                    _find(pcbnew.GetBoard(), uid, kind).ClearBrightened()
                    pcbnew.Refresh()
            except Exception:
                pass  # The target may have been deleted.

        wx.CallLater(int(duration * 850), clear)
        item.SetBrightened()
        pcbnew.Refresh()
    except Exception:
        pass


def _report(ticket, item, action, index, count, duration):
    try:
        kind = item.GetClass()
        text = (item.GetReference() if kind == "FOOTPRINT" else
                {"PCB_VIA": "Via", "PCB_TRACK": "Track", "PCB_ARC": "Arc"}.get(kind, kind))
        path = [context.xy(item.GetPosition())]
        if kind in ("PCB_TRACK", "PCB_ARC"):
            path = [context.xy(item.GetStart()), context.xy(item.GetEnd())]
        world_path = tuple(tuple(point) for point in path)
        extent = (0, 0)
        box = pcbnew.GetBoard().GetBoardEdgesBoundingBox()
        if box.GetWidth() > 0 and box.GetHeight() > 0:
            left, top, right, bottom = context.bbox(box)
            if all(left <= x <= right and top <= y <= bottom for x, y in path):
                extent = (right - left, bottom - top)
                path = [(x - left, y - top) for x, y in path]
        ticket.progress(f"{action} {text}  {index+1}/{count}", path, extent, world_path=world_path)
        if action != "Delete":
            _highlight(item, duration)
    except Exception:
        ticket.progress(f"{action}  {index+1}/{count}")


def _read(name, args, ticket, invoke):
    if name == "get_footprint":
        targets = args.get("refs") or [args.get("ref")]
        if isinstance(targets, str):
            targets = [r.strip() for r in targets.split(",") if r.strip()]
        targets = targets[:12]
        if not targets or not all(targets):
            raise ValueError("Give at least one footprint reference.")
        result = out = []
    else:
        key = "items" if name == "get_tracks" else "footprints"
        query = dict(args, limit=max(1, min(int(args.get("limit") or LIMIT), LIMIT)))
        result = invoke(lambda: json.loads(tools.execute(name, query, {"plan_steps": True})))
        targets, out = result[key], []
        result[key] = out

    def inspect(target, index):
        board = tools._board({})
        if name == "get_tracks":
            obj = next((t for t in board.GetTracks() if context.uuid_of(t) == target), None)
            if obj is None:
                raise RuntimeError("Track changed. Query again.")
            data = context.track_info(obj)
        else:
            ref = target if name == "get_footprint" else target["ref"]
            try:
                obj = context.find_footprint(board, ref)
                data = context.fp_full(board, obj) if name == "get_footprint" else context.fp_brief(obj)
            except ValueError as exc:
                return {"ref": ref, "error": str(exc)}
        _report(ticket, obj, "Inspect", index, len(targets), INSPECT)
        return data

    for index, target in enumerate(targets):
        out.append(invoke(lambda: inspect(target, index)))
        ticket.pace(INSPECT, single=len(targets) == 1)
    return result


def _edit(step, ticket, index, count):
    board, env = tools._board({}), mcp.environment()
    kind = step[0]
    if kind == "place":
        _, uid, spec, original = step
        item = context.find_footprint(board, original["ref"])
        if context.uuid_of(item) != uid or context.fp_brief(item) != original:
            raise RuntimeError("Footprint changed since approval.")
        tools._commit(env, lambda: tools._place(item, spec))
        _report(ticket, item, "Place", index, count, EDIT)
        return context.fp_brief(item)
    if kind == "delete":
        item = _find(board, step[1], step[2])
        _report(ticket, item, "Delete", index, count, EDIT)
        tools._commit(env, lambda: tools.remove_item(board, item))
        return
    net = tools._net(board, step[1])
    if kind == "track":
        _, _, layer, width, a, b = step
        item = tools._commit(env, lambda: tools.make_track(
            board, net, layer, pcbnew.VECTOR2I(*a), pcbnew.VECTOR2I(*b), width))
    else:
        _, _, pos, dia, drill, top, bottom = step
        item = tools._commit(env, lambda: tools.make_via(
            board, net, pcbnew.VECTOR2I(*pos), dia, drill, top, bottom))
    _report(ticket, item, "Add", index, count, EDIT)


def _summary(name, plan, changes):
    board = tools._board({})
    steps = plan["steps"]
    result = {"unrouted_connections": context.unrouted_count(board)}
    if name == "place_footprints":
        result["placed"] = changes
        result.update(context.courtyard_overlaps(board, [r["ref"] for r in changes]))
    elif name == "add_tracks":
        vias = sum(s[0] == "via" for s in steps)
        result["added"] = {"segments": len(steps) - vias, "vias": vias}
        result["nets"] = tools._net_status(board, [s[1] for s in steps])
    else:
        result["deleted"] = len(steps)
        if name == "delete_tracks":
            result["vias"] = sum(s[2] == "PCB_VIA" for s in steps)
    if plan.get("errors"):
        result["errors"] = plan["errors"]
    return result


def execute(name, args, ticket, invoke):
    if name in ("get_footprint", "list_footprints", "get_tracks"):
        data = _read(name, args, ticket, invoke)
    elif name in ("place_footprints", "add_tracks", "delete_tracks", "delete_items"):
        plan = invoke(lambda: tools.execute(name, args, {"plan_steps": True}))
        if isinstance(plan, str):
            return mcp._text(plan), False  # no matching tracks
        steps = plan["steps"]
        if len(steps) > LIMIT:
            raise ValueError(f"Visual editing accepts up to {LIMIT} steps. No edits made. Narrow the request.")
        ids = [s[1] for s in steps if s[0] in ("place", "delete")]
        if len(set(ids)) != len(ids) or not all(ids):
            raise ValueError("Each target needs a unique ID. No edits made.")
        preview = "\n".join(plan["preview"])
        if len(steps) > 1:
            preview = f"{len(steps)} separate steps. Completed edits remain if interrupted.\n\n" + preview
        if not invoke(lambda: tools._confirm(mcp.environment(), name.replace("_", " "), preview)):
            return mcp._text("User declined the change."), False
        changes = []
        try:
            for i, step in enumerate(steps):
                changes.append(invoke(lambda: _edit(step, ticket, i, len(steps))))
                ticket.pace(EDIT, single=len(steps) == 1)
            data = invoke(lambda: _summary(name, plan, changes))
        except Exception as exc:
            raise RuntimeError(f"{exc} Finished {len(changes)} steps. Inspect the board before retrying.") from exc
    else:
        return invoke(lambda: mcp.execute(name, args))
    return mcp._text(mcp._clip(tools._j(data))), bool(isinstance(data, dict) and data.get("errors"))
