# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Headless smoke test of the tool layer. Run with KiCad's own Python on a COPY of a project:

    "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe" tests\\smoke_tools.py <copy of project>.kicad_pcb [out dir]

It reads the board with every read tool, then empties it and designs it again from the schematic:
sync_from_schematic -> outline -> placement -> autoroute -> ground zone -> DRC (through kicad-cli,
because the in-process DRC only works inside the PCB editor). Images are written to the out dir.
"""
import base64
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault("KIGAD_HOME", os.path.join(HERE, "_home"))
os.environ["KIGAD_NO_REGISTER"] = "1"

import pcbnew   # noqa: E402
import wx       # noqa: E402

from kigad import config, context, memory, project, tools   # noqa: E402

app = wx.App(False)
src = sys.argv[1]
out_dir = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "_out")
os.makedirs(out_dir, exist_ok=True)
board = pcbnew.LoadBoard(src)
ref = project.of(board)
env = {"board": board, "config": config.Config.load(), "confirm": None,
       "user_mem": memory.Memory.load_user(), "board_mem": memory.Memory.load_board(ref)}
failures = []


def call(tool, **inp):
    name = tool
    t = time.time()
    try:
        r = tools.execute(name, inp, env)
    except Exception as ex:
        failures.append(name)
        print("FAIL %-24s %s: %s" % (name, type(ex).__name__, str(ex)[:600]))
        return None
    dt = time.time() - t
    if isinstance(r, list):
        n = 0
        for b in r:
            if b.get("type") == "image":
                n += 1
                path = os.path.join(out_dir, "%s_%d_%d.png" % (name, int(time.time() * 10) % 100000, n))
                with open(path, "wb") as f:
                    f.write(base64.b64decode(b["source"]["data"]))
        text = " ".join(b.get("text", "") for b in r if b.get("type") == "text")
        print("ok   %-24s %.2fs  %d image(s)  %s" % (name, dt, n, text[:160]))
    else:
        print("ok   %-24s %.2fs  %d chars  %s" % (name, dt, len(r), r[:200].replace("\n", " | ")))
    return r


some_ref = context.footprints_sorted(board)[0].GetReference()
some_net = sorted(context.net_pads(board).items(), key=lambda kv: -len(kv[1]))[0][0]

print("== read tools (%s, net %s)" % (some_ref, some_net))
call("get_context")
call("list_footprints", filter="R", limit=5)
call("get_footprint", refs=[some_ref, "NOPE1"])
call("list_nets", limit=5)
call("get_net", name=some_net)
call("get_unrouted")
call("get_tracks", net=some_net, limit=3)
call("get_zones")
call("get_graphics")
call("get_design_rules")
call("get_selection")
call("get_schematic")
call("get_schematic", what="components", filter="R", limit=5)
call("get_schematic", what="component", filter=some_ref)
call("get_schematic", what="nets", limit=5)
call("view_schematic")
call("view_schematic", sheet="/", area=[0, 0, 0.5, 0.5])
call("compare_with_schematic")
call("search_footprints", query="R_0603 1608")
call("get_library_footprint", footprint="Resistor_SMD:R_0603_1608Metric")
call("take_screenshot")
call("take_screenshot", refs=[some_ref], highlight_net=some_net)
call("run_drc", limit=5)

print("== design from the schematic")
edge = context.edge_summary(board)
call("delete_tracks", all=True)
call("delete_items", ids=[z["id"] for z in context.zones(board)])
call("delete_items", refs=[fp.GetReference() for fp in board.GetFootprints()])
print("     board is empty:", tools._counts(board))
r = call("sync_from_schematic")
if r:
    d = json.loads(r)
    print("     added %d, failed %s, parity %s" % (len(d["added"]), d["failed"], str(d["parity_after"])[:200]))

# crude placement: rows, biggest parts first; then an outline around the result
x1, y1 = (edge["bbox"][0], edge["bbox"][1]) if edge else (50, 50)
row_w = 150
fps = sorted(board.GetFootprints(), key=lambda f: -(context.fp_body_box(f).GetWidth() * context.fp_body_box(f).GetHeight()))
items, cx, cy, row_h, x_max = [], x1 + 4, y1 + 4, 0, x1
for fp in fps:
    b = context.fp_body_box(fp)
    w, h = context.mm(b.GetWidth()), context.mm(b.GetHeight())
    if cx + w > x1 + row_w:
        cx, cy, row_h = x1 + 4, cy + row_h + 3, 0
    p = fp.GetPosition()
    items.append({"ref": fp.GetReference(), "x": round(cx + context.mm(p.x - b.GetLeft()), 3),
                  "y": round(cy + context.mm(p.y - b.GetTop()), 3)})
    cx += w + 3
    x_max = max(x_max, cx)
    row_h = max(row_h, h)
call("set_board_outline", rect=[x1, y1, x_max + 2, cy + row_h + 4], corner_radius=3)
r = call("place_footprints", items=items)
if r:
    d = json.loads(r)
    print("     overlaps %s, outside %s" % (d["overlapping_pairs"][:5], d["outside_board_outline"][:8]))
call("take_screenshot")

gnd = "GND" if board.FindNet("GND") is not None else None
r = call("autoroute", exclude_nets=[gnd] if gnd else [], time_limit=90)
if r:
    d = json.loads(r)
    print("     " + json.dumps({k: v for k, v in d.items() if k not in ("failed", "hint")}))
    for f in d.get("failed", [])[:8]:
        print("       failed:", f)
if gnd:
    call("add_zone", net=gnd, layers=["B.Cu"], outline="board")
call("fill_zones")
call("get_unrouted", limit=10)
call("run_python", purpose="count pads", code="n = len(board.GetPads())\nprint('pads', n)\nmm(nm(1.5))")
call("remember", scope="board", text="Smoke test note.", category="test")
call("take_screenshot")
r = call("run_drc", limit=12)
if r:
    try:
        d = json.loads(r)
        print("     DRC:", d["summary"])
        print("     by type:", d["violations"]["by_type"])
        for v in d["violations"]["listed"][:6]:
            print("      ", v["type"], "|", v["description"], "|", v["items"][:2])
    except Exception:
        print(r[:1500])
save_as = os.path.join(out_dir, "designed.kicad_pcb")
pcbnew.SaveBoard(save_as, board, True)
print("saved", save_as)
print("FAILURES:", failures or "none")
