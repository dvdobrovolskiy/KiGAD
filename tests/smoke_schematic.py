# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Headless test of schematic editing. Run with KiCad's own Python; it works in a scratch folder:

    "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe" tests\\smoke_schematic.py [scratch dir]

1. Geometry: one transistor in all 12 orientations (4 rotations x no / x / y mirror) with a label on
   every pin - KiCad's own netlist must report every pin on the net we asked for.
2. A small circuit drawn from nothing (regulator, LED, op-amp with several units, connector), then
   ERC, property edits, removal, undo - and the PCB side syncing from the result.
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault("KIGAD_HOME", os.path.join(tempfile.gettempdir(), "kigad_test_home"))
os.environ["KIGAD_NO_REGISTER"] = "1"

import pcbnew   # noqa: E402,F401

from kigad import project, schedit, schematic, symlibs   # noqa: E402

work = sys.argv[1] if len(sys.argv) > 1 else os.path.join(tempfile.gettempdir(), "kigad_sch_test")
shutil.rmtree(work, ignore_errors=True)
os.makedirs(work)
failures = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ((" - " + str(detail)[:600]) if (detail and not cond) else ""))
    if not cond:
        failures.append(name)


def edit(ref, ops):
    e = schedit.Edit(ref, ops)
    return e, e.apply()


# ---- libraries
hits, total = symlibs.search("BC547", project_dir=work)
check("search_symbols finds BC547", "Transistor_BJT:BC547" in hits, hits)
d = symlibs.describe("Transistor_BJT:BC547", work)
check("describe: derived symbol flattened, 3 pins", len(d["unit_details"][0]["pins"]) == 3, d)
d = symlibs.describe("Amplifier_Operational:LM358", work)
check("describe: LM358 has 3 units", d["units"] == 3, d["units"])
print("     LM358 unit 1 pins:", [(p["pin"], p["name"], p["at"], p["side"]) for p in d["unit_details"][0]["pins"]])

# ---- 1. orientations
ref = project.BoardRef(os.path.join(work, "orient.kicad_pcb"))
ops = {"add_symbols": [], "connect": []}
i = 0
for mirror in (None, "x", "y"):
    for rot in (0, 90, 180, 270):
        i += 1
        r = "Q%d" % i
        spec = {"ref": r, "symbol": "Transistor_BJT:BC547", "at": [30 + (i - 1) % 6 * 40, 40 + (i - 1) // 6 * 50], "rot": rot}
        if mirror:
            spec["mirror"] = mirror
        ops["add_symbols"].append(spec)
        for pin in ("1", "2", "3"):
            ops["connect"].append({"net": "%s_P%s" % (r, pin), "pins": ["%s.%s" % (r, pin)]})
e, res = edit(ref, ops)
check("orientations: schematic created and accepted by KiCad", os.path.isfile(ref.sch_path) and res["components_total"] == 12, res)
check("orientations: every pin landed on its label (12 orientations x 3 pins)", not res.get("connection_problems"),
      res.get("connection_problems"))
nl = schematic.load(ref)
wrong = [(n["name"], n["nodes"]) for n in nl.nets
         if not (len(n["nodes"]) == 1 and n["name"].lstrip("/") == "%s_P%s" % (n["nodes"][0][0], n["nodes"][0][1]))]
check("orientations: each net holds exactly its own pin", not wrong, wrong[:4])

# ---- 2. a small circuit from nothing
ref = project.BoardRef(os.path.join(work, "demo.kicad_pcb"))
ops = {
    "add_symbols": [
        {"ref": "J1", "symbol": "Connector_Generic:Conn_01x02", "value": "PWR", "at": [40, 60],
         "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"},
        {"ref": "U1", "symbol": "Regulator_Linear:AMS1117-3.3", "at": [90, 60]},
        {"ref": "C1", "symbol": "Device:C", "value": "10u", "at": [70, 75], "footprint": "Capacitor_SMD:C_0805_2012Metric"},
        {"ref": "C2", "symbol": "Device:C", "value": "10u", "at": [112, 75], "footprint": "Capacitor_SMD:C_0805_2012Metric"},
        {"ref": "R1", "symbol": "Device:R", "value": "1k", "at": [130, 75], "footprint": "Resistor_SMD:R_0603_1608Metric"},
        {"ref": "D1", "symbol": "Device:LED", "value": "GREEN", "at": [130, 95], "rot": 90,
         "footprint": "LED_SMD:LED_0603_1608Metric"},
        {"ref": "U2", "symbol": "Amplifier_Operational:LM358", "unit": 1, "at": [190, 60],
         "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"},
        {"ref": "U2", "symbol": "Amplifier_Operational:LM358", "unit": 2, "at": [190, 95]},
        {"ref": "U2", "symbol": "Amplifier_Operational:LM358", "unit": 3, "at": [230, 75]},
        {"ref": "#FLG01", "symbol": "power:PWR_FLAG", "at": [55, 45]},
        {"ref": "#FLG02", "symbol": "power:PWR_FLAG", "at": [55, 100]},
    ],
    "connect": [
        {"net": "VIN", "pins": ["J1.1", "U1.3", "C1.1", "#FLG01.1"]},
        {"net": "GND", "pins": ["J1.2", "U1.1", "C1.2", "C2.2", "U2.4", "U2.3", "U2.5", "#FLG02.1"]},
        {"net": "+3V3", "pins": ["U1.2", "C2.1", "R1.1", "U2.8"]},
        {"net": "OUT_A", "pins": ["U2.1", "U2.2"]},
        {"net": "OUT_B", "pins": ["U2.7", "U2.6"]},
    ],
    "wires": [["R1.2", "D1.2"]],
    "texts": [{"text": "KiGAD schematic test", "at": [30, 30]}],
}
e, res = edit(ref, ops)
print("     confirmation text:\n       " + e.describe().replace("\n", "\n       ")[:900])
check("circuit: accepted, 7 components (power flags are not components)", res["components_total"] == 7, res)
check("circuit: no connection problems", not res.get("connection_problems"), res.get("connection_problems"))
print("     U2 pins:", res["added"].get("U2"))
check("circuit: wire R1.2 - D1.2 made one net", res["added"]["R1"]["2"] == res["added"]["D1"]["2"] != "(unconnected)", res["added"])
check("circuit: LED cathode still unconnected (as drawn)", res["added"]["D1"]["1"].startswith("unconnected") or res["added"]["D1"]["1"] == "(unconnected)",
      res["added"]["D1"])

erc = schedit.run_erc(ref)
print("     ERC:", erc["summary"], erc["by_type"])
for v in erc["listed"][:6]:
    print("       ", v["type"], "|", v["description"], "|", v["items"][:2])

e, res = edit(ref, {"connect": [{"net": "GND", "pins": ["D1.1"]}],
                    "set": [{"ref": "R1", "value": "2k2", "fields": {"MPN": "RC0603FR-072K2L"}},
                            {"ref": "C2", "footprint": "Capacitor_SMD:C_0603_1608Metric", "dnp": True}]})
nl = schematic.load(ref)
check("edit: value / field / footprint / DNP changed", nl.components["R1"].value == "2k2"
      and nl.components["R1"].fields.get("MPN") == "RC0603FR-072K2L"
      and nl.components["C2"].footprint == "Capacitor_SMD:C_0603_1608Metric" and nl.components["C2"].dnp,
      nl.components["R1"].full())
check("edit: LED cathode now on GND", nl.net_of().get(("D1", "1")) in ("GND", "/GND"), nl.net_of().get(("D1", "1")))
erc2 = schedit.run_erc(ref)
print("     ERC after fix:", erc2["summary"], erc2["by_type"])

lay = schedit.layout(schedit.Project(ref), refs=["U2"])
check("layout lists symbols with pins", any(s["ref"] == "U2" and s.get("pins") for s in lay["symbols"]) and lay["labels"],
      json.dumps(lay)[:400])
print("     layout: paper %s, in use %s, %d symbols, %d labels, %d wires" % (
    lay["paper_mm"], lay["area_in_use"], len(lay["symbols"]), len(lay["labels"]), lay["wire_segments"]))

e, res = edit(ref, {"remove": ["R1"]})
check("remove: R1 gone", "R1" not in schematic.load(ref).components)
u = schedit.undo_last(ref)
check("undo: R1 back", "R1" in schematic.load(ref, force=True).components, u)

try:
    schedit.Edit(ref, {"add_symbols": [{"ref": "R1", "symbol": "Device:R", "at": [100, 100]}]})
    check("duplicate reference refused", False)
except schedit.SchematicEditError as ex:
    check("duplicate reference refused", "already used" in str(ex), ex)
try:
    schedit.Edit(ref, {"connect": [{"net": "X", "pins": ["U1.99"]}]})
    check("unknown pin refused", False)
except schedit.SchematicEditError as ex:
    check("unknown pin refused", "no pin" in str(ex), ex)
before = open(ref.sch_path, encoding="utf-8").read()
try:
    schedit.Edit(ref, {"add_symbols": [{"ref": "X1", "symbol": "Device:NoSuchSymbolAnywhere", "at": [100, 100]}]})
    check("unknown symbol refused", False)
except Exception as ex:
    check("unknown symbol refused, file untouched", open(ref.sch_path, encoding="utf-8").read() == before, ex)

# ---- 3. the same through the tool layer, ending on the board: schematic -> PCB
import wx   # noqa: E402

from kigad import config, context, memory, tools   # noqa: E402

app = wx.App(False)
ref = project.BoardRef(os.path.join(work, "viatools.kicad_pcb"))
board = pcbnew.CreateEmptyBoard()
pcbnew.SaveBoard(ref.path, board, True)
board = pcbnew.LoadBoard(ref.path)
env = {"board": board, "config": config.Config.load(), "confirm": None,
       "user_mem": memory.Memory.load_user(), "board_mem": memory.Memory.load_board(ref)}


def call(tool, **inp):
    try:
        r = tools.execute(tool, inp, env)
    except Exception as ex:
        check("tool " + tool, False, "%s: %s" % (type(ex).__name__, ex))
        return None
    text = r if isinstance(r, str) else "%d blocks" % len(r)
    print("ok   tool %-22s %s" % (tool, text[:150].replace("\n", " ")))
    return r


call("search_symbols", query="AMS1117-3.3")
r = call("get_symbol", symbol="Device:LED")
check("get_symbol lists LED pins K and A", r and '"name": "K"' in r and '"name": "A"' in r, r)
r = call("edit_schematic", add_symbols=[
    {"ref": "J1", "symbol": "Connector_Generic:Conn_01x02", "at": [50, 60],
     "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"},
    {"ref": "R1", "symbol": "Device:R", "value": "330", "at": [90, 60], "rot": 90, "footprint": "Resistor_SMD:R_0603_1608Metric"},
    {"ref": "D1", "symbol": "Device:LED", "at": [125, 60], "footprint": "LED_SMD:LED_0603_1608Metric"},
    {"ref": "C1", "symbol": "Device:C", "value": "100n", "at": [70, 80], "footprint": "Bad_Lib:Nope"},
    {"ref": "#FLG01", "symbol": "power:PWR_FLAG", "at": [50, 40]}, {"ref": "#FLG02", "symbol": "power:PWR_FLAG", "at": [50, 95]}],
    connect=[{"net": "VCC", "pins": ["J1.1", "R1.1", "C1.1", "#FLG01.1"]},
             {"net": "GND", "pins": ["J1.2", "D1.1", "C1.2", "#FLG02.1"]},
             {"net": "LED_A", "pins": ["R1.2", "D1.2"]}])
d = json.loads(r) if r else {}
check("edit_schematic: 4 components, connections as asked", d.get("components_total") == 4 and not d.get("connection_problems"), d)
check("edit_schematic: unknown footprint reported", "Bad_Lib:Nope" in (d.get("footprint_problems") or {}), d)
call("edit_schematic", set=[{"ref": "C1", "footprint": "Capacitor_SMD:C_0603_1608Metric"}])
r = call("run_erc")
check("run_erc: clean", r and json.loads(r)["summary"].startswith("0 ERC"), r)
r = call("get_schematic_layout", refs=["R1"])
check("get_schematic_layout", r and '"ref": "R1"' in r and '"pins"' in r, r)
r = call("view_schematic")
if r:
    import base64
    with open(os.path.join(work, "viatools.png"), "wb") as f:
        f.write(base64.b64decode(r[0]["source"]["data"]))
call("get_schematic")
r = call("sync_from_schematic")
d = json.loads(r) if r else {}
check("sync_from_schematic: 4 footprints on the board, in sync", len(d.get("added") or []) == 4 and d.get("parity_after") == "in sync", d)
check("board nets follow the schematic", {p.GetNetname() for p in board.GetPads()} >= {"/VCC", "/GND", "/LED_A"},
      sorted({p.GetNetname() for p in board.GetPads()}))
r = call("undo_schematic_edit")
check("undo_schematic_edit restores the previous footprint", schematic.load(ref, force=True).components["C1"].footprint == "Bad_Lib:Nope")

# pictures of the result
ref = project.BoardRef(os.path.join(work, "demo.kicad_pcb"))
out = os.path.join(work, "svg")
os.makedirs(out, exist_ok=True)
print("     sheets plotted:", schematic.export_sheet_svgs(ref, out))
print("     work dir:", work)
print("FAILURES:", failures or "none")
