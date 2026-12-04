# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Runs INSIDE the PCB editor (KIGAD_SELFTEST=<this file>, see plugin._selftest): empties the board
and designs it again from the schematic through the tools, every edit being an undo step recorded
by KiCad - then undoes part of it. Proves the edit path does not upset the editor. No API calls."""
import json
import os
import time
import traceback

import pcbnew
import wx

from kigad import config, context, memory, plugin, project, tools, ui

OUT = os.environ.get("KIGAD_SELFTEST_OUT") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUT, exist_ok=True)
R = {"steps": []}
frame = ui.pcb_frame()
ref = project.of(pcbnew.GetBoard())
env = {"config": config.Config.load(), "confirm": None, "commit": plugin.committer.run,
       "user_mem": memory.Memory.load_user(), "board_mem": memory.Memory.load_board(ref)}


def save():
    with open(os.path.join(OUT, "design.json"), "w", encoding="utf-8") as f:
        json.dump(R, f, indent=1, default=str)


def call(tool, **inp):
    t = time.time()
    entry = {"tool": tool}
    R["steps"].append(entry)
    save()                                  # written BEFORE the call: a crash shows which step did it
    try:
        r = tools.execute(tool, inp, env)
        entry["ok"] = True
        entry["result"] = r[:400] if isinstance(r, str) else "%d blocks" % len(r)
        entry["s"] = round(time.time() - t, 1)
        save()
        return r
    except Exception:
        entry["ok"] = False
        entry["error"] = traceback.format_exc(limit=4)
        save()
        return None


def undo():
    bar = frame.GetMenuBar()
    edit = bar.GetMenu(bar.FindMenu("Edit"))
    item = next(it for it in edit.GetMenuItems() if it.GetItemLabelText().startswith("Undo"))
    ev = wx.CommandEvent(wx.wxEVT_MENU, item.GetId())
    ev.SetEventObject(edit)
    edit.ProcessEvent(ev)


def counts():
    return tools._counts(pcbnew.GetBoard())


board = pcbnew.GetBoard()
edge = context.edge_summary(board)
R["start"] = counts()
call("delete_tracks", all=True)
call("delete_items", ids=[z["id"] for z in context.zones(board)])
call("delete_items", refs=[fp.GetReference() for fp in board.GetFootprints()])
R["emptied"] = counts()
call("sync_from_schematic")
R["synced"] = counts()

board = pcbnew.GetBoard()
x1, y1 = edge["bbox"][0], edge["bbox"][1]
fps = sorted(board.GetFootprints(), key=lambda f: -(context.fp_body_box(f).GetWidth() * context.fp_body_box(f).GetHeight()))
items, cx, cy, row_h, x_max = [], x1 + 4, y1 + 4, 0, x1
for fp in fps:
    b = context.fp_body_box(fp)
    w, h = context.mm(b.GetWidth()), context.mm(b.GetHeight())
    if cx + w > x1 + 150:
        cx, cy, row_h = x1 + 4, cy + row_h + 3, 0
    p = fp.GetPosition()
    items.append({"ref": fp.GetReference(), "x": round(cx + context.mm(p.x - b.GetLeft()), 3),
                  "y": round(cy + context.mm(p.y - b.GetTop()), 3)})
    cx += w + 3
    x_max = max(x_max, cx)
    row_h = max(row_h, h)
call("set_board_outline", rect=[x1, y1, x_max + 2, cy + row_h + 4], corner_radius=3)
call("place_footprints", items=items)
call("autoroute", exclude_nets=["GND"], time_limit=60)
R["routed"] = counts()
call("add_zone", net="GND", layers=["B.Cu"], outline="board")
call("fill_zones")
call("run_python", purpose="selftest", code="for t in list(board.GetTracks())[:3]:\n    board.Remove(t)\nlen(board.GetTracks())")
call("run_drc", limit=5)
R["designed"] = counts()
call("take_screenshot")
for i in range(4):                          # run_python, fill_zones, add_zone, autoroute
    undo()
    R["after_undo_%d" % (i + 1)] = counts()
    save()
call("compare_with_schematic")
R["undo_available"] = plugin.committer.undo_available
R["done"] = True
save()
