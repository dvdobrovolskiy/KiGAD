# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Tool schemas + executors. Every executor runs on the GUI thread (see ui.MainBridge).

Board edits go through env["commit"], which the plugin implements so that each tool call becomes
ONE undo step in the PCB editor (see plugin.Committer). Items are always removed with remove_item()
- see there for why neither board.Remove() nor board.Delete() is safe on its own.
"""
import base64
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback

import pcbnew

try:
    import wx
except Exception:
    wx = None

from . import context, libs, project, render, router, schedit, schematic, symlibs

MAX_IMAGE_PX = 1568


# ------------------------------------------------------------------ schemas

def _tool(name, desc, props=None, required=None):
    schema = {"type": "object", "properties": {}}
    for p in (props or []):
        pname, ptype, pdesc = p[0], p[1], p[2]
        spec = {"type": ptype, "description": pdesc}
        if len(p) > 3:
            spec.update(p[3])
        schema["properties"][pname] = spec
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": desc, "input_schema": schema}


_POINT = {"items": {}}          # a point is [x, y] or a pad reference string such as "U1.5"
_STRINGS = {"items": {"type": "string"}}
_NUMBERS = {"items": {"type": "number"}}
_OBJECTS = {"items": {"type": "object"}}


def schemas():
    return [
        # ---- reading the board ----
        _tool("get_context",
              "Refresh and return the compact snapshot of the board: file, layers, outline, counts, design "
              "constraints, net classes, schematic sheets and schematic/board parity, the footprint table "
              "(ref, value, footprint, side, position, rotation, courtyard size, sheet), the net table and zones. "
              "Call it after big changes instead of trusting the snapshot from the start of the conversation."),

        _tool("list_footprints",
              "List footprints on the board, optionally filtered. Use it when the snapshot table was truncated "
              "or to pick a subset (one schematic sheet, one side, everything on a net).",
              [("filter", "string", "Case-insensitive substring of reference, value or footprint name (e.g. 'C', '100nF', 'SOT-23')."),
               ("sheet", "string", "Schematic sheet path substring, e.g. '/power/'."),
               ("side", "string", "'F' or 'B'."),
               ("net", "string", "Only footprints with a pad on this net."),
               ("offset", "integer", "Skip matching footprints for paging."),
               ("limit", "integer", "Max footprints to return (default 150).")]),

        _tool("get_footprint",
              "Full detail of footprints by reference: every pad (number, pin name and electrical type from the "
              "schematic, net, absolute position, size, shape, drill, layers), courtyard bbox, fields, schematic "
              "path. This is what you need before placing or routing to a part.",
              [("refs", "array", "References, e.g. ['U1', 'C3'] (max 12 per call).", _STRINGS)], ["refs"]),

        _tool("list_nets",
              "List nets with class, pad count, routed length and how many connections are still missing.",
              [("filter", "string", "Case-insensitive substring of the net name."),
               ("netclass", "string", "Only nets of this net class."),
               ("unrouted_only", "boolean", "Only nets that still have missing connections."),
               ("limit", "integer", "Max nets to return (default 150).")]),

        _tool("get_net",
              "Everything about one net: its pads with positions and layers, routed length per layer, vias, zones, "
              "how many separate copper islands it currently forms and the pad-to-pad connections still missing.",
              [("name", "string", "Exact net name, e.g. 'GND' or '/CLOCK-RB6'.")], ["name"]),

        _tool("get_unrouted",
              "The ratsnest: every connection that is not routed yet, as pad pairs with positions and distance "
              "(a minimum spanning tree over the copper islands of each net).",
              [("net", "string", "Optional net-name substring."),
               ("limit", "integer", "Max connections to list (default 200).")]),

        _tool("get_tracks",
              "List track segments, arcs and vias (net, layer, endpoints, width, id), filtered by net, layer and/or region.",
              [("net", "string", "Exact net name."),
               ("layer", "string", "Copper layer, e.g. 'F.Cu'."),
               ("region", "array", "[x1, y1, x2, y2] in mm; items with an end point inside are listed.", _NUMBERS),
               ("offset", "integer", "Skip matching track items for paging."),
               ("limit", "integer", "Max items (default 200).")]),

        _tool("get_zones", "Copper zones and rule areas (keep-outs): net, layers, priority, fill state, bbox, id."),

        _tool("get_graphics",
              "Graphic items (lines, arcs, circles, rectangles, polygons, texts) on one layer - by default the "
              "board outline on Edge.Cuts.",
              [("layer", "string", "Layer name (default 'Edge.Cuts'), e.g. 'F.SilkS', 'Dwgs.User'."),
               ("limit", "integer", "Max items (default 200).")]),

        _tool("get_design_rules",
              "Design constraints (minimum clearance, track width, via and hole sizes, edge clearance), net classes "
              "with their clearance / track width / via size, net-class patterns, copper layers, stackup, predefined "
              "track and via sizes and the custom rules file (.kicad_dru)."),

        _tool("get_selection", "What the user has selected in the PCB editor right now (footprints, pads, tracks, zones...)."),

        # ---- the schematic ----
        _tool("get_schematic",
              "Read the schematic this board belongs to (exported with kicad-cli from the saved .kicad_sch files - "
              "it is the source of truth for what must be on the board and how it is connected).\n"
              "  what='summary'    sheets and every component as 'ref value footprint', grouped by sheet\n"
              "  what='components' component list, filter by ref / value / footprint / sheet\n"
              "  what='component'  full detail of the refs in `filter` (comma separated): fields, datasheet, every "
              "pin with its name, electrical type and net\n"
              "  what='nets'       nets with their pins as REF.PIN(pin name), filter by net name\n"
              "Use it to understand the circuit before placing: which parts form a functional block, which pins are "
              "power / inputs / outputs, which nets are critical.",
              [("what", "string", "summary | components | component | nets (default summary)."),
               ("filter", "string", "Substring filter; for what='component' a comma-separated list of references."),
               ("sheet", "string", "Sheet path substring, e.g. '/power/'."),
               ("limit", "integer", "Max entries (default 200).")]),

        _tool("view_schematic",
              "Render schematic sheets to images so you can SEE the circuit as drawn (signal flow, grouping, notes "
              "the designer wrote on the sheet). Without `sheet` the root sheet is returned. Use `area` to zoom into "
              "part of a sheet when the text is too small.",
              [("sheet", "string", "Sheet path substring ('/' = root, '/power/'); 'all' renders up to 4 sheets."),
               ("area", "array", "[x1, y1, x2, y2] as fractions 0..1 of the sheet to zoom into, e.g. [0, 0, 0.5, 0.5] "
                                 "= top-left quarter.", _NUMBERS)]),

        _tool("compare_with_schematic",
              "Parity check between schematic and board: components missing on the board, footprints that are not in "
              "the schematic, differing values / footprints, pads whose net differs from the schematic."),

        _tool("get_schematic_layout",
              "The DRAWING of one schematic sheet (get_schematic gives the connectivity): paper size and usable area, "
              "every placed symbol with position, rotation and bounding box, net labels, sub-sheets, texts and the "
              "area already in use - what you need before adding to a sheet. Name parts in `refs` to also get the "
              "sheet position of each of their pins and the wire segments.",
              [("sheet", "string", "Sheet path ('/' = root, '/power/') or file name. Default: root."),
               ("refs", "array", "References whose pin positions you need, e.g. ['U1'].", _STRINGS)]),

        _tool("search_symbols",
              "Search the schematic symbol libraries (global and project sym-lib-table) by words, e.g. 'LM358', "
              "'Conn_01x04', 'STM32F103C8', 'Device:C'. Returns 'Library:Symbol' ids. Generic parts live in "
              "'Device' (R, C, L, LED, D, Q_NPN_BCE ...), connectors in 'Connector_Generic', power symbols and "
              "PWR_FLAG in 'power'.",
              [("query", "string", "Words that must all appear in 'Library:Symbol' (case-insensitive)."),
               ("library", "string", "Optional library nickname substring, e.g. 'Regulator_Linear'."),
               ("limit", "integer", "Max results (default 40).")], ["query"]),

        _tool("get_symbol",
              "Inspect a library symbol before placing it: description, reference prefix, default footprint and "
              "footprint filters, number of units, and for each unit its size and every pin (number, name, "
              "electrical type, side, and position relative to the symbol origin as it lands on the sheet at "
              "rotation 0: X right, Y down).",
              [("symbol", "string", "'Library:Symbol' id, e.g. 'Device:R'.")], ["symbol"]),

        _tool("run_erc",
              "Run KiCad's electrical rules check on the schematic as saved on disk and return the violations "
              "(unconnected pins, power pins that nothing drives, conflicting outputs, duplicate references ...). "
              "Run it after edit_schematic and fix what it reports.",
              [("limit", "integer", "Max violations to list in detail (default 60).")]),

        _tool("edit_schematic",
              "Create or change the schematic. KiCad has no live API for its schematic editor, so this edits the "
              ".kicad_sch files on disk; KiCad itself then re-saves and re-reads them, and the result tells you which "
              "net every pin of the new parts ended up on (the edit is rolled back if KiCad rejects the file). The "
              "files are backed up first (undo_schematic_edit). If the board has no schematic yet, the first edit "
              "creates it. One call = one batch on one sheet; everything is optional except that something must change:\n"
              "  add_symbols: [{ref, symbol: 'Library:Symbol', at: [x, y], rot: 0|90|180|270, mirror: 'x'|'y', value, "
              "footprint: 'Library:Footprint', unit, fields: {MPN: ...}, dnp}] - one entry per UNIT for multi-unit "
              "parts (same ref, unit 1, 2, ... including the power unit of op-amps and logic ICs).\n"
              "  connect: [{net: 'GND', pins: ['U1.4', 'C1.2'], global: false}] - puts a net label on each listed pin; "
              "pins with the same net name are connected. This is the reliable way to wire: no geometry to get wrong. "
              "Use global: true for nets shared between sheets.\n"
              "  wires: [[p1, p2, ...]] - a drawn wire through points that are [x, y] or pin references ('R1.2'); "
              "use it for neighbouring parts in a row. A wire that crosses another pin's end connects to it - prefer labels.\n"
              "  no_connect: ['U1.7'] - marks pins that are deliberately unused.\n"
              "  set: [{ref, value, footprint, datasheet, fields: {...}, dnp}] - change existing symbols on any sheet "
              "(this is how to assign or fix footprints before sync_from_schematic).\n"
              "  remove: ['R5'] deletes symbols; remove_ids: [...] deletes labels / wires by id (get_schematic_layout).\n"
              "  texts: [{text, at}] notes on the sheet.\n"
              "Coordinates are mm from the top-left corner of the sheet, Y down, snapped to the 1.27 mm grid; an A4 "
              "sheet is 297 x 210. Leave ~25 mm between small parts and more around ICs so labels stay readable; "
              "lay the circuit out left to right (inputs, power in on the left). Get pin numbers from get_symbol "
              "first. Every power net needs a source for ERC: a regulator output or power:PWR_FLAG on nets that come "
              "from a connector. Afterwards: check the result's pin-to-net table, run_erc, view_schematic - then "
              "sync_from_schematic brings the change to the PCB. If the sheet is open in the Schematic Editor the "
              "user must reload it there (File > Revert) and must not have unsaved changes; the result says so.",
              [("sheet", "string", "Sheet to draw on: '/' (root, default), '/power/' or a file name."),
               ("add_symbols", "array", "New symbols (see description).", _OBJECTS),
               ("connect", "array", "[{net, pins: ['REF.PIN', ...], global}]", _OBJECTS),
               ("wires", "array", "Polylines: [[p1, p2, ...], ...].", {"items": {"type": "array", "items": {}}}),
               ("no_connect", "array", "Pins to flag as not connected.", _STRINGS),
               ("set", "array", "[{ref, value, footprint, datasheet, fields, dnp}]", _OBJECTS),
               ("remove", "array", "References of symbols to delete.", _STRINGS),
               ("remove_ids", "array", "Ids of labels / wires / other items to delete.", _STRINGS),
               ("texts", "array", "[{text, at: [x, y]}]", _OBJECTS)]),

        _tool("undo_schematic_edit",
              "Restore the schematic files to what they were before the most recent edit_schematic (call again to go "
              "back further). The schematic editor's own undo does not know about these edits."),

        # ---- libraries ----
        _tool("search_footprints",
              "Search the footprint libraries (global and project fp-lib-table) by words, e.g. 'SOT-23-5', "
              "'QFN 32 5x5', 'USB_C Receptacle'. Returns 'Library:Footprint' ids.",
              [("query", "string", "Words that must all appear in 'Library:Footprint' (case-insensitive)."),
               ("library", "string", "Optional library nickname substring, e.g. 'Package_SO'."),
               ("limit", "integer", "Max results (default 40).")], ["query"]),

        _tool("get_library_footprint",
              "Inspect a library footprint without placing it: pads (number, position relative to the anchor, size, "
              "shape, drill), courtyard size, description.",
              [("footprint", "string", "'Library:Footprint' id.")], ["footprint"]),

        # ---- looking and checking ----
        _tool("take_screenshot",
              "Render the board to an image so you can SEE the layout: copper layers in colour, footprint courtyards "
              "with reference labels, pad numbers when zoomed in, unrouted connections as white lines and a mm grid "
              "with labels so you can read coordinates off the picture. Zoom with `region` or `refs` - a full view of "
              "a dense board hides detail. source='editor' captures the PCB editor window as the user sees it instead.",
              [("region", "array", "[x1, y1, x2, y2] in mm. Default: the whole board and all footprints.", _NUMBERS),
               ("refs", "array", "Zoom to these footprints (with a margin) instead of giving a region.", _STRINGS),
               ("layers", "array", "Copper layers to draw (default all), e.g. ['F.Cu'].", _STRINGS),
               ("highlight_net", "string", "Draw this net in yellow and dim everything else."),
               ("ratsnest", "boolean", "Draw unrouted connections (default true)."),
               ("source", "string", "'render' (default) or 'editor' (screen capture of the PCB editor window).")]),

        _tool("run_drc",
              "Run KiCad's design rule check on the board as it is now and return the violations (type, severity, "
              "description, position, items) plus unconnected items. Run it after routing and before saying the "
              "board is done.",
              [("limit", "integer", "Max violations to list in detail (default 60).")]),

        _tool("focus",
              "Pan/zoom the PCB editor to a footprint so the user sees what you are talking about. No confirmation.",
              [("ref", "string", "Footprint reference.")], ["ref"]),

        # ---- editing (each asks the user to confirm unless auto-approve is on; one undo step per call) ----
        _tool("sync_from_schematic",
              "Update the PCB from the schematic (like KiCad's F8): add the footprints of components that are missing "
              "on the board (loaded from the footprint libraries, linked to their schematic symbols), update values, "
              "fields and pad nets of existing ones, and optionally replace footprints that changed or remove ones "
              "that are no longer in the schematic. New footprints are parked in a grid next to the board outline, "
              "grouped by schematic sheet - place them afterwards with place_footprints. This is the first step of "
              "designing a board from a schematic. The user must have saved the schematic.",
              [("add_missing", "boolean", "Add footprints for components not yet on the board (default true)."),
               ("update_existing", "boolean", "Update value, fields and pad nets of footprints already on the board (default true)."),
               ("replace_footprints", "boolean", "Swap footprints whose library footprint differs from the schematic (default false)."),
               ("remove_extra", "boolean", "Delete unlocked footprints that are not in the schematic (default false).")]),

        _tool("place_footprints",
              "Move / rotate / flip footprints in one batch. Positions are the footprint anchor in mm. Returns the new "
              "placement plus courtyard overlaps and parts sticking out of the board outline, so you can correct them. "
              "Place by function: connectors and mounting holes first (edges), then ICs, then each IC's decoupling "
              "capacitors and passives right next to the pins they connect to; keep the ratsnest short.",
              [("items", "array", "[{ref, x, y, rot, side, locked}] - any of x/y/rot/side/locked may be omitted; "
                                  "rot in degrees CCW, side 'F' or 'B'.", _OBJECTS)], ["items"]),

        _tool("set_board_outline",
              "Draw the board outline on Edge.Cuts: a rectangle (optionally with rounded corners), a circle or a "
              "polygon. By default the existing outline is replaced.",
              [("rect", "array", "[x1, y1, x2, y2] in mm.", _NUMBERS),
               ("corner_radius", "number", "Corner radius in mm for `rect` (default 0)."),
               ("polygon", "array", "[[x, y], ...] closed automatically.", _POINT),
               ("circle", "object", "{center: [x, y], radius: r}."),
               ("replace", "boolean", "Delete the existing Edge.Cuts graphics first (default true).")]),

        _tool("add_tracks",
              "Route copper by hand: add track segments and vias in one batch. A track is a polyline on one layer; "
              "each point is [x, y] in mm or a pad reference like 'U1.5' (the pad centre). Tracks connect only when "
              "their end points coincide exactly, so start and end on pad references or on points you used before. "
              "Use 45-degree bends, keep clear of other nets' pads and tracks (see get_design_rules), change layers "
              "with a via whose position is also a track end point on both layers. Width / via size default to the "
              "net class. Returns how many connections of each touched net are still missing.",
              [("tracks", "array", "[{net, layer, width, points: [p1, p2, ...]}] - net may be omitted when a point is "
                                   "a pad reference; layer defaults to F.Cu.", _OBJECTS),
               ("vias", "array", "[{net, at: [x, y] or 'REF.PAD', diameter, drill, layers: ['F.Cu', 'B.Cu']}].", _OBJECTS)]),

        _tool("autoroute",
              "Route missing connections automatically with KiGAD's built-in grid router (shortest paths on a grid, "
              "45-degree moves, vias between layers, honours net-class width and clearance, pads, existing copper, "
              "the board outline and keep-outs). Good for simple and medium boards and for finishing what is left; "
              "route critical nets yourself first with add_tracks (they are kept). It does not rip up existing "
              "tracks. Typical order: place well -> autoroute signal nets -> add_zone for GND -> run_drc.",
              [("nets", "array", "Net names to route (default: every net with missing connections).", _STRINGS),
               ("exclude_nets", "array", "Nets to leave alone, e.g. ['GND'] when a ground zone will connect them.", _STRINGS),
               ("layers", "array", "Copper layers the router may use (default: all).", _STRINGS),
               ("grid", "number", "Routing grid in mm (default: chosen from the clearance, usually 0.25)."),
               ("allow_vias", "boolean", "Allow layer changes (default true)."),
               ("time_limit", "number", "Seconds before the router stops and reports what is left (default 60).")]),

        _tool("delete_tracks",
              "Delete tracks and vias selected by net, layer, region or id. At least one filter is required "
              "(use all=true to rip up everything).",
              [("nets", "array", "Net names.", _STRINGS),
               ("layer", "string", "Copper layer."),
               ("region", "array", "[x1, y1, x2, y2] in mm - items with both ends inside.", _NUMBERS),
               ("ids", "array", "Item ids from get_tracks.", _STRINGS),
               ("include_vias", "boolean", "Also delete vias (default true)."),
               ("all", "boolean", "Delete every track and via on the board.")]),

        _tool("add_zone",
              "Add a copper zone (pour) for a net - typically GND on one or both layers - or a keep-out rule area, and "
              "fill it. outline='board' covers the board outline (the fill is clipped to the edge clearance).",
              [("net", "string", "Net of the copper zone (omit for a keep-out)."),
               ("layers", "array", "Layers, e.g. ['F.Cu', 'B.Cu'].", _STRINGS),
               ("outline", "array", "'board' or polygon [[x, y], ...] in mm.", {"items": {}}),
               ("clearance", "number", "Zone clearance in mm (default 0.3)."),
               ("min_width", "number", "Minimum fill width in mm (default 0.25)."),
               ("priority", "integer", "Higher priority zones are filled first (default 0)."),
               ("pad_connection", "string", "'thermal' (default), 'solid' or 'none'."),
               ("name", "string", "Optional zone name."),
               ("keepout", "array", "Make it a rule area that keeps out any of: tracks, vias, pads, copper_pour, footprints.", _STRINGS)],
              ["layers", "outline"]),

        _tool("fill_zones", "Refill all copper zones (after moving parts or routing). No confirmation."),

        _tool("delete_items",
              "Delete footprints (by reference) or zones / graphics / tracks (by id).",
              [("refs", "array", "Footprint references.", _STRINGS),
               ("ids", "array", "Item ids from get_zones / get_graphics / get_tracks.", _STRINGS)]),

        _tool("run_python",
              "Execute Python inside KiCad's PCB editor for anything the other tools do not cover (net classes and "
              "design rules, texts and silkscreen, footprint fields, teardrops, measurements, bulk edits). Pre-bound: "
              "pcbnew, board (the live BOARD), and helpers mm(nm)->mm, nm(mm)->internal units, vec(x_mm, y_mm), "
              "fp('R1'), pad('U1.5'), net('GND'), layer('F.Cu'), add_track(net, layer, [(x, y), ...], width=None), "
              "add_via(net, x, y, diameter=None, drill=None). Internal units are nanometres; Y grows down. Print what "
              "you want to see; stdout and the value of a final expression are returned. The whole script is one undo "
              "step. Remove items with board.Delete(item). Do not open dialogs, do not call pcbnew.SaveBoard on the "
              "open board, and do not load another board. The script blocks the editor and is aborted after a time "
              "limit (120 s unless the user changed it).",
              [("code", "string", "Python source to execute."),
               ("purpose", "string", "One line shown to the user describing what the code does.")],
              ["code", "purpose"]),

        # ---- memory (no confirmation: these write notes, never the board) ----
        _tool("remember",
              "Save a durable note that will be given back to you in later sessions. Two scopes:\n"
              "  scope='board' - facts about THIS project: what the board is and what it is for, constraints (size, "
              "enclosure, connector positions, layer count, fab house rules), placement and routing decisions made "
              "with the user, problems found and fixed.\n"
              "  scope='user' - facts about THIS user that hold across boards: preferred fab and its design rules, "
              "favourite footprints / packages, track widths, naming conventions, how they like answers presented.\n"
              "Be proactive: save notes after substantive analysis/edits, on first contact with a new board, whenever "
              "the user states a preference or corrects you, and always when they say 'remember'. Don't save raw "
              "coordinates you can re-read from the board - save the intent and the decision. One self-contained "
              "sentence per note.",
              [("scope", "string", "'board' (this project only) or 'user' (all boards)."),
               ("text", "string", "The fact, as one self-contained sentence."),
               ("category", "string", "Optional short tag, e.g. 'intent', 'decision', 'constraint', 'issue', 'convention'.")],
              ["scope", "text"]),

        _tool("forget",
              "Delete a remembered note by its id (the [id] shown in the memory listing). Use when a note is wrong or "
              "out of date - if it is merely incomplete, save a corrected one instead.",
              [("scope", "string", "'board' or 'user' - which store the id belongs to."),
               ("id", "string", "The note id to delete.")],
              ["scope", "id"]),
    ]


WRITE_TOOLS = {"sync_from_schematic", "place_footprints", "set_board_outline", "add_tracks", "autoroute",
               "delete_tracks", "add_zone", "delete_items", "run_python", "edit_schematic", "undo_schematic_edit"}


# ------------------------------------------------------------------ helpers

def _j(o):
    return json.dumps(o, ensure_ascii=False, default=str)


def _board(env):
    b = env.get("board")
    if b is None:
        b = pcbnew.GetBoard()
    if b is None:
        raise ValueError("No board is open in the PCB editor.")
    return b


def _ref(env):
    return project.of(_board(env))


def _confirm(env, title, text):
    if env.get("config") is not None and env["config"].auto_approve:
        return True
    fn = env.get("confirm")
    if fn is None:
        return True
    return bool(fn(title, text))


def _commit(env, fn):
    """Run a board edit as one undo step, then rebuild connectivity and repaint."""
    board = _board(env)

    def work():
        r = fn()
        try:
            board.BuildConnectivity()
        except Exception:
            pass
        return r

    runner = env.get("commit")
    result = runner(work) if runner else work()
    try:
        pcbnew.Refresh()
    except Exception:
        pass
    return result


def _net(board, name):
    net = board.FindNet(name) if name else None
    if net is None or net.GetNetCode() <= 0:
        low = (name or "").lower()
        cands = sorted(n for n in context.net_pads(board) if low and low in n.lower())[:10]
        raise ValueError("No net named '%s' on the board.%s" % (name, (" Similar: " + ", ".join(cands)) if cands else ""))
    return net


def _point(board, p):
    """[x, y] in mm or 'REF.PAD' -> (VECTOR2I, PAD or None)."""
    if isinstance(p, str):
        pad = context.find_pad(board, p)
        return pad.GetPosition(), pad
    if isinstance(p, dict) and "x" in p and "y" in p:
        return context.vec(p["x"], p["y"]), None
    if isinstance(p, (list, tuple)) and len(p) >= 2:
        return context.vec(p[0], p[1]), None
    raise ValueError("A point must be [x, y] in mm or a pad reference like 'U1.5', got %r." % (p,))


def _cu_layer(board, name, default=None):
    if not name:
        return default if default is not None else pcbnew.F_Cu
    lid = context.layer_id(board, name)
    if lid not in context.copper_layers(board):
        raise ValueError("'%s' is not an enabled copper layer of this board (%s)."
                         % (name, ", ".join(context.std_layer_name(l) for l in context.copper_layers(board))))
    return lid


def _flip(fp):
    try:
        fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    except Exception:
        fp.Flip(fp.GetPosition(), False)


def remove_item(board, item):
    """Take an item off the board - the only safe way in both situations we run in:

    * inside an undo-recorded edit (KiCad is running our plugin's Run()): the item must only be
      DETACHED. KiCad's undo bookkeeping still looks at it afterwards and takes ownership of it;
      deleting it there crashes the editor.
    * outside (no undo recording, tests): the item must be DELETED by KiCad. board.Remove() would
      make Python the owner of the C++ object, and KiCad 10's bindings are corrupted when such a
      proxy is garbage-collected.
    """
    if pcbnew.IsActionRunning():
        board.RemoveNative(item)
    else:
        board.Delete(item)


def make_track(board, net, layer_id, a, b, width_nm):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(a)
    t.SetEnd(b)
    t.SetWidth(int(width_nm))
    t.SetLayer(layer_id)
    t.SetNet(net)
    board.Add(t)
    return t


def make_via(board, net, pos, diameter_nm, drill_nm, top=None, bottom=None):
    cu = context.copper_layers(board)
    top = cu[0] if top is None else top
    bottom = cu[-1] if bottom is None else bottom
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(pos)
    try:
        v.SetViaType(pcbnew.VIATYPE_THROUGH if (top, bottom) == (cu[0], cu[-1]) else pcbnew.VIATYPE_BLIND_BURIED)
    except Exception:
        pass
    v.SetLayerPair(top, bottom)
    try:
        v.SetWidth(pcbnew.F_Cu, int(diameter_nm))
    except Exception:
        v.SetWidth(int(diameter_nm))
    v.SetDrill(int(drill_nm))
    v.SetNet(net)
    board.Add(v)
    return v


def _net_status(board, names):
    """Remaining work on the nets a tool touched."""
    pads = context.net_pads(board)
    out = {}
    for n in sorted(set(names), key=context.natural):
        ps = pads.get(n) or []
        islands, edges = context.unrouted_edges(board, ps) if len(ps) > 1 else (1, [])
        if islands <= 1:
            out[n] = "fully connected"
        elif edges is None:
            out[n] = "%d copper islands" % islands
        else:
            out[n] = {"missing_connections": len(edges),
                      "missing": ["%s -> %s (%.2f mm)" % (context.pad_label(a), context.pad_label(b), d)
                                  for a, b, d in edges[:8]]}
    return out


def _png_block(png_bytes):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                        "data": base64.b64encode(png_bytes).decode("ascii")}}


# ------------------------------------------------------------------ executors: reading

def execute(name, inp, env):
    """Return a string or a list of content blocks. Raises on error (caller marks is_error)."""
    fn = _EXEC.get(name)
    if fn is None:
        raise ValueError(f"Unknown tool '{name}'.")
    return fn(inp or {}, env)


def t_get_context(inp, env):
    return context.context_text(_board(env))


def t_list_footprints(inp, env):
    board = _board(env)
    f = (inp.get("filter") or "").lower()
    sheet = (inp.get("sheet") or "").lower()
    side = (inp.get("side") or "").upper()[:1]
    net = inp.get("net")
    limit = int(inp.get("limit") or 150)
    offset = max(0, int(inp.get("offset") or 0))
    out, total = [], 0
    for fp in context.footprints_sorted(board):
        b = context.fp_brief(fp)
        if f and f not in b["ref"].lower() and f not in (b["value"] or "").lower() and f not in b["footprint"].lower():
            continue
        if sheet and sheet not in (b["sheet"] or "").lower():
            continue
        if side and b["side"] != side:
            continue
        if net and not any(p.GetNetname() == net for p in fp.Pads()):
            continue
        total += 1
        if total > offset and len(out) < limit:
            out.append(b)
    result = {"count": total, "listed": len(out), "footprints": out}
    if out and total > offset + len(out):
        result["next_offset"] = offset + len(out)
    return _j(result)


def t_get_footprint(inp, env):
    board = _board(env)
    refs = inp.get("refs") or ([inp["ref"]] if inp.get("ref") else [])
    if isinstance(refs, str):
        refs = [r.strip() for r in refs.split(",") if r.strip()]
    if not refs:
        raise ValueError("Give at least one reference in `refs`.")
    out = []
    for r in refs[:12]:
        try:
            out.append(context.fp_full(board, context.find_footprint(board, r)))
        except ValueError as ex:
            out.append({"ref": r, "error": str(ex)})
    return _j(out)


def t_list_nets(inp, env):
    board = _board(env)
    f = (inp.get("filter") or "").lower()
    cls = (inp.get("netclass") or "").lower()
    only = bool(inp.get("unrouted_only"))
    limit = int(inp.get("limit") or 150)
    out, total = [], 0
    for name, pads in sorted(context.net_pads(board).items(), key=lambda kv: context.natural(kv[0])):
        if f and f not in name.lower():
            continue
        net = pads[0].GetNet()
        cname = context.net_class_name(net)
        if cls and cls != cname.lower():
            continue
        islands, edges = context.unrouted_edges(board, pads) if len(pads) > 1 else (1, [])
        missing = max(islands - 1, 0)
        if only and not missing:
            continue
        total += 1
        if len(out) < limit:
            st = context.track_stats(board, net.GetNetCode())
            out.append({"net": name, "class": cname, "pads": len(pads), "missing_connections": missing,
                        "routed_mm": round(sum(st["length_mm"].values()), 2), "vias": st["vias"]})
    return _j({"count": total, "listed": len(out), "nets": out})


def t_get_net(inp, env):
    return _j(context.net_detail(_board(env), inp.get("name")))


def t_get_unrouted(inp, env):
    return _j(context.all_unrouted(_board(env), inp.get("net"), int(inp.get("limit") or 200)))


def t_get_tracks(inp, env):
    board = _board(env)
    net, layer, region = inp.get("net"), inp.get("layer"), inp.get("region")
    lid = _cu_layer(board, layer) if layer else None
    limit = int(inp.get("limit") or 200)
    offset = max(0, int(inp.get("offset") or 0))
    out, total = [], 0
    for t in board.GetTracks():
        if net and t.GetNetname() != net:
            continue
        is_via = t.GetClass() == "PCB_VIA"
        if lid is not None and not (t.IsOnLayer(lid) if is_via else t.GetLayer() == lid):
            continue
        if region and not (context.in_box(t.GetStart(), region) or context.in_box(t.GetEnd(), region)):
            continue
        total += 1
        if total > offset and len(out) < limit:
            out.append(context.uuid_of(t) if env.get("plan_steps") else context.track_info(t))
    result = {"count": total, "listed": len(out), "items": out}
    if out and total > offset + len(out):
        result["next_offset"] = offset + len(out)
    return _j(result)


def t_get_zones(inp, env):
    return _j(context.zones(_board(env)))


def t_get_graphics(inp, env):
    board = _board(env)
    lid = context.layer_id(board, inp.get("layer") or "Edge.Cuts")
    limit = int(inp.get("limit") or 200)
    items = [d for d in board.GetDrawings() if d.GetLayer() == lid]
    return _j({"layer": context.std_layer_name(lid), "count": len(items),
               "items": [context.shape_info(d) for d in items[:limit]]})


def t_get_design_rules(inp, env):
    board = _board(env)
    return _j(context.design_rules(board, project.of(board)))


def t_get_selection(inp, env):
    return _j(context.selection(_board(env)))


# ------------------------------------------------------------------ executors: schematic

def _pin_label(node):
    ref, pin, fn, _ty = node
    return "%s.%s(%s)" % (ref, pin, fn) if fn and fn != pin else "%s.%s" % (ref, pin)


def t_get_schematic(inp, env):
    ref = _ref(env)
    nl = schematic.load(ref)
    what = (inp.get("what") or "summary").lower()
    f = (inp.get("filter") or "").strip()
    low = f.lower()
    sheet = (inp.get("sheet") or "").lower()
    limit = int(inp.get("limit") or 200)
    comps = sorted(nl.components.values(), key=lambda c: context.natural(c.ref))
    if sheet:
        comps = [c for c in comps if sheet in c.sheet_names.lower()]

    if what == "component":
        refs = [r.strip() for r in f.split(",") if r.strip()]
        if not refs:
            raise ValueError("what='component' needs references in `filter`, e.g. 'U1,U2'.")
        out = []
        for r in refs[:20]:
            c = nl.components.get(r) or next((x for x in nl.components.values() if x.ref.lower() == r.lower()), None)
            out.append(c.full() if c else {"ref": r, "error": "not in the schematic"})
        return _j(out)

    if what == "components":
        hits = [c for c in comps if not low or low in c.ref.lower() or low in (c.value or "").lower()
                or low in (c.footprint or "").lower() or low in (c.description or "").lower()]
        return _j({"count": len(hits), "listed": min(len(hits), limit), "components": [c.brief() for c in hits[:limit]]})

    if what == "nets":
        nets = [n for n in nl.nets if (not low or low in n["name"].lower())]
        if sheet:
            refs = {c.ref for c in comps}
            nets = [n for n in nets if any(node[0] in refs for node in n["nodes"])]
        nets.sort(key=lambda n: (-len(n["nodes"]), context.natural(n["name"])))
        out = [{"net": n["name"], "class": n["class"], "pins": [_pin_label(x) for x in n["nodes"][:60]]
                + (["... +%d more" % (len(n["nodes"]) - 60)] if len(n["nodes"]) > 60 else [])} for n in nets[:limit]]
        return _j({"count": len(nets), "listed": len(out), "nets": out})

    lines = ["Schematic %s (%s)" % (os.path.basename(ref.sch_path), nl.tool),
             "%d sheets, %d components, %d nets" % (len(nl.sheets), len(nl.components), len(nl.nets))]
    for s in nl.sheets:
        if sheet and sheet not in s["name"].lower():
            continue
        members = [c for c in comps if c.sheet_names == s["name"]]
        lines.append("")
        lines.append("## Sheet %s  (%s)%s - %d components" % (s["name"], s["file"],
                                                               (" " + s["title"]) if s["title"] else "", len(members)))
        for c in members[:limit]:
            lines.append("%s | %s | %s%s%s" % (c.ref, c.value, c.footprint or "(no footprint)",
                                               (" | " + c.description) if c.description else "",
                                               " | DNP" if c.dnp else ""))
        if len(members) > limit:
            lines.append("... %d more (use what='components' with sheet filter)" % (len(members) - limit))
    return "\n".join(lines)


def _rasterize_svg(path, width_px, area=None):
    """SVG file -> PNG bytes via wxWidgets' built-in renderer (GUI thread)."""
    if wx is None:
        raise RuntimeError("wxPython is not available, so the schematic cannot be rendered.")
    probe = wx.BitmapBundle.FromSVGFile(path, wx.Size(1000, 1000))
    if not probe.IsOk():
        raise RuntimeError("Could not read the plotted schematic sheet.")
    # Aspect ratio comes from the SVG's own viewBox.
    w0, h0 = _svg_size(path)
    aspect = (h0 / w0) if w0 and h0 else 0.7071
    zoom = 1.0
    if area:
        x1, x2 = sorted((max(0.0, float(area[0])), min(1.0, float(area[2]))))
        y1, y2 = sorted((max(0.0, float(area[1])), min(1.0, float(area[3]))))
        if x2 - x1 < 0.02 or y2 - y1 < 0.02:
            raise ValueError("`area` is too small; give fractions like [0, 0, 0.5, 0.5].")
        zoom = 1.0 / max(x2 - x1, (y2 - y1))
    full_w = int(min(width_px * zoom, 7000))
    full_h = int(full_w * aspect)
    bmp = wx.BitmapBundle.FromSVGFile(path, wx.Size(full_w, full_h)).GetBitmap(wx.Size(full_w, full_h))
    img = bmp.ConvertToImage()
    if area:
        rect = wx.Rect(int(x1 * full_w), int(y1 * full_h), max(int((x2 - x1) * full_w), 1), max(int((y2 - y1) * full_h), 1))
        img = img.GetSubImage(rect)
    # white paper behind the (transparent) plot
    if img.HasAlpha():
        w, h = img.GetWidth(), img.GetHeight()
        paper = wx.Bitmap(w, h)
        dc = wx.MemoryDC(paper)
        dc.SetBackground(wx.Brush(wx.Colour(255, 255, 255)))
        dc.Clear()
        dc.DrawBitmap(wx.Bitmap(img), 0, 0, True)
        dc.SelectObject(wx.NullBitmap)
        img = paper.ConvertToImage()
    long_side = max(img.GetWidth(), img.GetHeight())
    if long_side > MAX_IMAGE_PX:
        k = MAX_IMAGE_PX / float(long_side)
        img = img.Scale(max(int(img.GetWidth() * k), 1), max(int(img.GetHeight() * k), 1), wx.IMAGE_QUALITY_HIGH)
    stream = io.BytesIO()
    img.SaveFile(stream, wx.BITMAP_TYPE_PNG)
    return stream.getvalue()


def _svg_size(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(3000)
        m = re.search(r'viewBox="\s*([-\d.]+)[\s,]+([-\d.]+)[\s,]+([-\d.]+)[\s,]+([-\d.]+)', head)
        if m:
            return float(m.group(3)), float(m.group(4))
    except Exception:
        pass
    return 0, 0


def t_view_schematic(inp, env):
    ref = _ref(env)
    want = (inp.get("sheet") or "/").strip()
    area = inp.get("area")
    tmp = tempfile.mkdtemp(prefix="kigad_sch_")
    try:
        sheets = schematic.export_sheet_svgs(ref, tmp)
        names = [s[0] for s in sheets]
        if want.lower() == "all":
            chosen = sheets[:4]
        elif want in ("/", ""):
            chosen = sheets[:1]
        else:
            low = want.lower().strip("/")
            chosen = [s for s in sheets if low in s[0].lower()][:2]
            if not chosen:
                raise ValueError("No sheet matches '%s'. Sheets: %s" % (want, ", ".join(names)))
        blocks = []
        for label, path in chosen:
            blocks.append(_png_block(_rasterize_svg(path, MAX_IMAGE_PX, area)))
            blocks.append({"type": "text", "text": "Schematic sheet %s%s." % (
                label, (" (zoomed to area %s)" % area) if area else "")})
        blocks.append({"type": "text", "text": "All sheets: %s. Use `area` to zoom in if text is too small; "
                                               "get_schematic gives the exact connectivity." % ", ".join(names)})
        return blocks
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def t_compare_with_schematic(inp, env):
    board = _board(env)
    nl = schematic.load(project.of(board), force=True)
    par = schematic.compare(context.board_parity_input(board), nl)
    for key in ("value_mismatch", "footprint_mismatch", "net_mismatch"):
        if len(par[key]) > 80:
            par[key + "_total"] = len(par[key])
            par[key] = par[key][:80]
    return _j(par)


def t_get_schematic_layout(inp, env):
    proj = schedit.Project(_ref(env))
    return _j(schedit.layout(proj, inp.get("sheet"), inp.get("refs")))


def t_search_symbols(inp, env):
    hits, total = symlibs.search(inp.get("query") or "", inp.get("library"), _ref(env).dir, int(inp.get("limit") or 40))
    return _j({"matches": total, "listed": len(hits), "symbols": hits})


def t_get_symbol(inp, env):
    return _j(symlibs.describe(inp.get("symbol") or "", _ref(env).dir))


def t_run_erc(inp, env):
    return _j(schedit.run_erc(_ref(env), int(inp.get("limit") or 60)))


def t_edit_schematic(inp, env):
    ref = _ref(env)
    edit = schedit.Edit(ref, inp)                  # plans everything; raises before anything is written
    if not _confirm(env, "Edit the schematic", edit.describe()):
        return "User declined the schematic edit."
    result = edit.apply()
    footprints = {}
    for spec in list(inp.get("add_symbols") or []) + list(inp.get("set") or []):
        fp = spec.get("footprint")
        if fp and fp not in footprints:
            try:
                libs.resolve(fp, ref.dir)
            except Exception as ex:
                footprints[fp] = str(ex)
    if footprints:
        result["footprint_problems"] = footprints
    result["next"] = "run_erc and view_schematic to check; sync_from_schematic to bring it to the PCB."
    return _j(result)


def t_undo_schematic_edit(inp, env):
    ref = _ref(env)
    if not _confirm(env, "Undo the last schematic edit", "Restore the schematic files from the most recent KiGAD backup."):
        return "User declined."
    return _j(schedit.undo_last(ref))


# ------------------------------------------------------------------ executors: libraries

def t_search_footprints(inp, env):
    hits, total = libs.search(inp.get("query") or "", inp.get("library"), _ref(env).dir, int(inp.get("limit") or 40))
    return _j({"matches": total, "listed": len(hits), "footprints": hits})


def t_get_library_footprint(inp, env):
    board = _board(env)
    fp = libs.load(inp.get("footprint") or "", project.of(board).dir)
    b = context.fp_body_box(fp)
    pads = []
    for p in sorted(fp.Pads(), key=lambda p: context.natural(p.GetNumber())):
        d = context.pad_info(board, p)
        d.pop("net", None)
        d.pop("layers", None)
        pads.append(d)
    return _j({"footprint": inp.get("footprint"), "description": context._try(lambda: fp.GetLibDescription(), ""),
               "keywords": context._try(lambda: fp.GetKeywords(), ""), "kind": context.fp_kind(fp),
               "courtyard_size": [context.mm(b.GetWidth()), context.mm(b.GetHeight())],
               "courtyard_bbox_relative_to_anchor": context.bbox(b), "pads": pads})


# ------------------------------------------------------------------ executors: looking and checking

def _editor_frame():
    if wx is None:
        return None
    for w in wx.GetTopLevelWindows():
        try:
            if w.GetName() == "PcbFrame" or "PCB Editor" in w.GetTitle():
                return w
        except Exception:
            pass
    return None


def _capture_editor():
    frame = _editor_frame()
    if frame is None:
        raise RuntimeError("The PCB editor window was not found.")
    rect = frame.GetScreenRect()
    bmp = wx.Bitmap(rect.width, rect.height)
    mem = wx.MemoryDC(bmp)
    scr = wx.ScreenDC()
    mem.Blit(0, 0, rect.width, rect.height, scr, rect.x, rect.y)
    mem.SelectObject(wx.NullBitmap)
    img = bmp.ConvertToImage()
    long_side = max(img.GetWidth(), img.GetHeight())
    if long_side > MAX_IMAGE_PX:
        k = MAX_IMAGE_PX / float(long_side)
        img = img.Scale(int(img.GetWidth() * k), int(img.GetHeight() * k), wx.IMAGE_QUALITY_HIGH)
    stream = io.BytesIO()
    img.SaveFile(stream, wx.BITMAP_TYPE_PNG)
    return stream.getvalue()


def t_take_screenshot(inp, env):
    board = _board(env)
    if (inp.get("source") or "render").lower() == "editor":
        return [_png_block(_capture_editor()),
                {"type": "text", "text": "Screen capture of the PCB editor window as the user sees it now."}]
    region = inp.get("region")
    refs = inp.get("refs")
    if refs and not region:
        box = None
        for r in refs:
            b = context.fp_body_box(context.find_footprint(board, r))
            cur = [b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom()]
            box = cur if box is None else [min(box[0], cur[0]), min(box[1], cur[1]), max(box[2], cur[2]), max(box[3], cur[3])]
        pad = max(box[2] - box[0], box[3] - box[1]) * 0.25 + context.nm(2)
        region = [context.mm(box[0] - pad), context.mm(box[1] - pad), context.mm(box[2] + pad), context.mm(box[3] + pad)]
    png, legend = render.render(board, region=region, layers=inp.get("layers"),
                                show_ratsnest=inp.get("ratsnest", True), highlight_net=inp.get("highlight_net"))
    return [_png_block(png), {"type": "text", "text": legend}]


def _drc_report(board, ref):
    """DRC as a dict {violations, unconnected_items, schematic_parity}: in-process when the editor
    is running (uses the live board and rules), otherwise kicad-cli on a temporary copy."""
    tmp = tempfile.mkdtemp(prefix="kigad_drc_")
    try:
        report = os.path.join(tmp, "drc.json")
        if _editor_frame() is not None:           # outside the editor WriteDRCReport aborts the process
            try:
                pcbnew.WriteDRCReport(board, report, pcbnew.EDA_UNITS_MM, True)
            except Exception:
                pass
        data = _read_json(report)
        if data is None and os.path.isfile(report):   # the editor writes its plain-text report
            with open(report, "r", encoding="utf-8", errors="replace") as f:
                data = parse_drc_text(f.read())
        if data is None:
            copy = os.path.join(tmp, (ref.name or "board") + ".kicad_pcb")
            pcbnew.SaveBoard(copy, board, True)
            for src in (ref.pro_path, ref.dru_path):
                if src and os.path.isfile(src):
                    shutil.copy(src, tmp)
            code, out = schematic.run_cli(["pcb", "drc", "--format", "json", "--severity-all", "--units", "mm",
                                           "-o", report, copy], timeout=300)
            data = _read_json(report)
            if data is None:
                raise RuntimeError("DRC failed: " + (out[-600:] or "exit code %d" % code))
        return data
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_DRC_ENTRY = re.compile(r"^\[(\w+)\]:\s*(.*)$")
_DRC_ITEM = re.compile(r"^\s+@\(\s*([-\d.,]+)\s*mm\s*,\s*([-\d.,]+)\s*mm\s*\)\s*:\s*(.*)$")
_DRC_SECTIONS = (("unconnected", "unconnected_items"), ("footprint", "schematic_parity"), ("violation", "violations"))


def parse_drc_text(text):
    """KiCad's text DRC report -> the same shape as the JSON report of kicad-cli."""
    data = {"violations": [], "unconnected_items": [], "schematic_parity": []}
    bucket = data["violations"]
    entry = None
    for line in text.splitlines():
        if line.startswith("** Found"):
            low = line.lower()
            bucket = data[next((key for word, key in _DRC_SECTIONS if word in low), "violations")]
            entry = None
            continue
        m = _DRC_ENTRY.match(line)
        if m:
            entry = {"type": m.group(1), "description": m.group(2), "severity": "", "items": []}
            bucket.append(entry)
            continue
        if entry is None:
            continue
        m = _DRC_ITEM.match(line)
        if m:
            def num(v):
                try:
                    return float(v.replace(",", "."))
                except ValueError:
                    return v
            entry["items"].append({"description": m.group(3), "pos": {"x": num(m.group(1)), "y": num(m.group(2))}})
        elif line.strip() and not entry["severity"]:
            tail = line.strip().rsplit(";", 1)[-1].strip().lower()        # "Rule: ...; error"
            entry["severity"] = tail if tail in ("error", "warning", "ignore", "exclusion") else ""
            if entry["severity"] == "" and "severity:" in line.lower():
                entry["severity"] = line.lower().rsplit("severity:", 1)[-1].strip()
    return data


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _drc_entry(v):
    d = {"type": v.get("type"), "severity": v.get("severity"), "description": v.get("description")}
    items = []
    for it in v.get("items") or []:
        pos = it.get("pos") or {}
        items.append("%s @ (%s, %s)" % (it.get("description"), pos.get("x"), pos.get("y")))
    d["items"] = items
    return d


def summarize_drc(data, limit=60):
    out = {}
    for key in ("violations", "unconnected_items", "schematic_parity"):
        entries = data.get(key) or []
        by_type = {}
        for v in entries:
            k = "%s (%s)" % (v.get("type"), v.get("severity"))
            by_type[k] = by_type.get(k, 0) + 1
        out[key] = {"count": len(entries), "by_type": by_type, "listed": [_drc_entry(v) for v in entries[:limit]]}
    errors = sum(1 for v in data.get("violations") or [] if v.get("severity") == "error")
    out["summary"] = "%d violations (%d errors), %d unconnected items" % (
        len(data.get("violations") or []), errors, len(data.get("unconnected_items") or []))
    return _j(out)


def t_run_drc(inp, env):
    board = _board(env)
    return summarize_drc(_drc_report(board, project.of(board)), int(inp.get("limit") or 60))


def t_focus(inp, env):
    board = _board(env)
    fp = context.find_footprint(board, inp.get("ref"))
    pcbnew.FocusOnItem(fp)
    return "The editor now shows %s." % fp.GetReference()


# ------------------------------------------------------------------ executors: editing

def _staging_origin(board):
    """Where new footprints are parked: to the right of the outline (or of what is already there)."""
    edge = context._try(lambda: board.GetBoardEdgesBoundingBox())
    x = y = None
    if edge is not None and edge.GetWidth() > 0:
        x, y = edge.GetRight() + context.nm(8), edge.GetTop()
    for fp in board.GetFootprints():
        b = context.fp_body_box(fp)
        if x is None:
            x, y = b.GetRight() + context.nm(8), b.GetTop()
        else:
            x = max(x, b.GetRight() + context.nm(8))
            y = min(y, b.GetTop())
    if x is None:
        x, y = context.nm(60), context.nm(50)
    return x, y


def _apply_component(board, fp, comp, net_of, nets_cache):
    """Stamp schematic data onto a footprint: reference, value, symbol link, fields, pad nets."""
    fp.SetReference(comp.ref)
    fp.SetValue(comp.value)
    if comp.path:
        fp.SetPath(pcbnew.KIID_PATH(comp.path))
    context._try(lambda: fp.SetSheetname(comp.sheet_names))
    context._try(lambda: fp.SetSheetfile(comp.properties.get("Sheetfile", "")))
    had = {context._try(lambda: f.GetName(), "") for f in (context._try(lambda: list(fp.GetFields()), []) or [])}
    wanted = [(n, v) for n, v in (("Datasheet", comp.datasheet), ("Description", comp.description)) if v]
    wanted += [(n, v) for n, v in comp.fields.items() if n not in ("Reference", "Value")]
    for name, val in wanted:
        context._try(lambda: fp.SetField(name, val))
    fresh = {n for n, _v in wanted} - had
    if fresh:                                   # like KiCad's own update: new fields come in hidden
        for f in context._try(lambda: list(fp.GetFields()), []) or []:
            if context._try(lambda: f.GetName(), "") in fresh:
                context._try(lambda: f.SetVisible(False))
    context._try(lambda: fp.SetDNP(comp.dnp))
    pins = {p["pin"]: p for p in comp.pins}
    changed = 0
    for pad in fp.Pads():
        num = pad.GetNumber()
        want = net_of.get((comp.ref, num))
        if want is None:
            if num and pad.GetNetCode() > 0 and num in pins:
                pad.SetNetCode(0)
                changed += 1
        elif pad.GetNetname() != want:
            net = nets_cache.get(want)
            if net is None:
                net = board.FindNet(want)
                if net is None:
                    net = pcbnew.NETINFO_ITEM(board, want)
                    board.Add(net)
                nets_cache[want] = net
            pad.SetNet(net)
            changed += 1
        pin = pins.get(num)
        if pin:
            context._try(lambda: pad.SetPinFunction(pin["name"] or ""))
            context._try(lambda: pad.SetPinType(pin["type"] or ""))
    return changed


def t_sync_from_schematic(inp, env):
    board = _board(env)
    ref = project.of(board)
    nl = schematic.load(ref, force=True)
    add_missing = inp.get("add_missing", True)
    update = inp.get("update_existing", True)
    replace = bool(inp.get("replace_footprints", False))
    remove = bool(inp.get("remove_extra", False))

    comps = nl.board_components()
    net_of = nl.net_of()
    by_path, by_ref = {}, {}
    for fp in board.GetFootprints():
        p = context._try(lambda: fp.GetPath().AsString(), "")
        if p:
            by_path[p] = fp
        by_ref[fp.GetReference()] = fp

    matched, missing = {}, []
    used = set()
    for r, c in sorted(comps.items(), key=lambda kv: context.natural(kv[0])):
        fp = by_path.get(c.path) or by_ref.get(r)
        if fp is not None and context.uuid_of(fp) not in used:
            matched[r] = fp
            used.add(context.uuid_of(fp))
        else:
            missing.append(c)
    extra = [fp for fp in board.GetFootprints()
             if context.uuid_of(fp) not in used and not context._try(lambda: fp.IsBoardOnly(), False)]
    to_replace = [(r, fp) for r, fp in matched.items()
                  if replace and comps[r].footprint and comps[r].footprint != context.fp_id(fp)]

    # Resolve library footprints before asking, so the user sees what cannot be added.
    unresolved = {}
    for c in (missing if add_missing else []) + [comps[r] for r, _ in to_replace]:
        try:
            libs.resolve(c.footprint, ref.dir)
        except Exception as ex:
            unresolved[c.ref] = str(ex)

    plan = []
    if add_missing:
        plan.append("Add %d footprints: %s" % (len(missing), ", ".join(c.ref for c in missing[:60]) or "-"))
    if update:
        plan.append("Update value / fields / pad nets of %d footprints already on the board" % len(matched))
    if to_replace:
        plan.append("Replace footprint of: " + ", ".join(r for r, _ in to_replace))
    if remove:
        plan.append("Delete %d footprints not in the schematic: %s" % (
            len(extra), ", ".join(fp.GetReference() for fp in extra[:60]) or "-"))
    if unresolved:
        plan.append("CANNOT load (library footprint not found): " + _j(unresolved))
    if not _confirm(env, "Update PCB from schematic", "\n".join(plan) or "Nothing to do."):
        return "User declined the update."

    result = {"added": [], "updated": 0, "pad_nets_changed": 0, "replaced": [], "removed": [], "failed": unresolved}

    def work():
        nets_cache = {}
        if update:
            for r, fp in matched.items():
                result["pad_nets_changed"] += _apply_component(board, fp, comps[r], net_of, nets_cache)
                result["updated"] += 1
        for r, old in to_replace:
            c = comps[r]
            if r in unresolved:
                continue
            new = libs.load(c.footprint, ref.dir)
            pos, rot, flipped, locked = old.GetPosition(), old.GetOrientationDegrees(), old.IsFlipped(), old.IsLocked()
            new.SetPosition(pos)
            board.Add(new)
            if flipped:
                _flip(new)
            new.SetOrientationDegrees(rot)
            new.SetLocked(locked)
            _apply_component(board, new, c, net_of, nets_cache)
            remove_item(board, old)
            result["replaced"].append(r)
        if add_missing and missing:
            x0, y0 = _staging_origin(board)
            gap, row_w = context.nm(1.5), context.nm(110)
            cx, cy, row_h = x0, y0, 0
            sheet = None
            for c in sorted(missing, key=lambda c: (c.sheet_names, context.natural(c.ref))):
                if c.ref in unresolved:
                    continue
                try:
                    fp = libs.load(c.footprint, ref.dir)
                except Exception as ex:
                    result["failed"][c.ref] = str(ex)
                    continue
                if sheet is not None and c.sheet_names != sheet:      # new sheet: new block of rows
                    cx, cy, row_h = x0, cy + row_h + context.nm(6), 0
                sheet = c.sheet_names
                fp.SetPosition(pcbnew.VECTOR2I(0, 0))
                b = context.fp_body_box(fp)
                if cx > x0 and cx + b.GetWidth() > x0 + row_w:
                    cx, cy, row_h = x0, cy + row_h + gap, 0
                fp.SetPosition(pcbnew.VECTOR2I(int(cx - b.GetLeft()), int(cy - b.GetTop())))
                board.Add(fp)
                _apply_component(board, fp, c, net_of, nets_cache)
                cx += b.GetWidth() + gap
                row_h = max(row_h, b.GetHeight())
                result["added"].append(context.fp_brief(fp))
        if remove:
            for fp in extra:
                if fp.IsLocked():
                    continue
                result["removed"].append(fp.GetReference())
                remove_item(board, fp)

    _commit(env, work)
    par = schematic.compare(context.board_parity_input(board), nl)
    result["parity_after"] = "in sync" if par["in_sync"] else {k: (v if not isinstance(v, list) else v[:30])
                                                               for k, v in par.items() if v and k != "in_sync"}
    result["unrouted_connections"] = context.unrouted_count(board)
    if result["added"]:
        result["note"] = ("New footprints are parked right of the board in sheet groups; "
                          "place them with place_footprints.")
    return _j(result)


def _place(fp, it):
    side = (it.get("side") or "").upper()[:1]
    if side in ("F", "B") and side != context.fp_side(fp):
        rot = fp.GetOrientationDegrees()
        _flip(fp)
        if "rot" not in it:
            fp.SetOrientationDegrees(rot)
    if "x" in it or "y" in it:
        p = fp.GetPosition()
        fp.SetPosition(pcbnew.VECTOR2I(context.nm(it["x"]) if "x" in it else p.x,
                                       context.nm(it["y"]) if "y" in it else p.y))
    if "rot" in it:
        fp.SetOrientationDegrees(float(it["rot"]))
    if "locked" in it:
        fp.SetLocked(bool(it["locked"]))


def t_place_footprints(inp, env):
    board = _board(env)
    items = inp.get("items") or []
    if not items:
        raise ValueError("`items` is empty.")
    plan, errors = [], {}
    for it in items:
        try:
            fp = context.find_footprint(board, it.get("ref"))
        except ValueError as ex:
            errors[str(it.get("ref"))] = str(ex)
            continue
        plan.append((fp, it))
    lines = []
    for fp, it in plan:
        old = context.fp_brief(fp)
        lines.append("%-8s (%s, %s) rot %s side %s  ->  (%s, %s) rot %s side %s" % (
            old["ref"], old["pos"][0], old["pos"][1], old["rot"], old["side"],
            it.get("x", old["pos"][0]), it.get("y", old["pos"][1]), it.get("rot", old["rot"]),
            (it.get("side") or old["side"])))
    if not plan:
        raise ValueError("None of the references exist: " + _j(errors))
    if env.get("plan_steps"):
        return {"steps": [("place", context.uuid_of(fp), it, context.fp_brief(fp)) for fp, it in plan],
                "errors": errors, "preview": lines}
    if not _confirm(env, "Place %d footprints" % len(plan), "\n".join(lines)):
        return "User declined the placement."

    def work():
        for fp, it in plan:
            _place(fp, it)

    _commit(env, work)
    refs = [fp.GetReference() for fp, _ in plan]
    out = {"placed": [context.fp_brief(fp) for fp, _ in plan]}
    out.update(context.courtyard_overlaps(board, refs))
    out["unrouted_connections"] = context.unrouted_count(board)
    if errors:
        out["errors"] = errors
    return _j(out)


def _edge_shape(board, kind):
    s = pcbnew.PCB_SHAPE(board)
    s.SetShape(kind)
    s.SetLayer(pcbnew.Edge_Cuts)
    s.SetWidth(context.nm(0.1))
    return s


def t_set_board_outline(inp, env):
    board = _board(env)
    rect, poly, circle = inp.get("rect"), inp.get("polygon"), inp.get("circle")
    radius = float(inp.get("corner_radius") or 0)
    replace = inp.get("replace", True)
    if not (rect or poly or circle):
        raise ValueError("Give one of rect, polygon or circle.")
    old = [d for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
    desc = ("rectangle %s%s" % (rect, (" radius %s" % radius) if radius else "")) if rect else \
        ("polygon with %d corners" % len(poly)) if poly else "circle %s" % circle
    if not _confirm(env, "Set board outline", "New outline: %s\n%s" % (
            desc, ("Replaces %d existing Edge.Cuts items." % len(old)) if (replace and old) else "Existing outline is kept.")):
        return "User declined the outline change."

    def seg(a, b):
        s = _edge_shape(board, pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(context.vec(*a))
        s.SetEnd(context.vec(*b))
        board.Add(s)

    def work():
        if replace:
            for d in old:
                remove_item(board, d)
        if rect:
            x1, x2 = sorted((float(rect[0]), float(rect[2])))
            y1, y2 = sorted((float(rect[1]), float(rect[3])))
            r = min(radius, (x2 - x1) / 2.0, (y2 - y1) / 2.0)
            if r <= 0:
                s = _edge_shape(board, getattr(pcbnew, "SHAPE_T_RECT", None) or pcbnew.SHAPE_T_RECTANGLE)
                s.SetStart(context.vec(x1, y1))
                s.SetEnd(context.vec(x2, y2))
                board.Add(s)
            else:
                seg((x1 + r, y1), (x2 - r, y1))
                seg((x2, y1 + r), (x2, y2 - r))
                seg((x2 - r, y2), (x1 + r, y2))
                seg((x1, y2 - r), (x1, y1 + r))
                k = r * (1 - 0.70710678)
                for start, mid, end in (((x1, y1 + r), (x1 + k, y1 + k), (x1 + r, y1)),
                                        ((x2 - r, y1), (x2 - k, y1 + k), (x2, y1 + r)),
                                        ((x2, y2 - r), (x2 - k, y2 - k), (x2 - r, y2)),
                                        ((x1 + r, y2), (x1 + k, y2 - k), (x1, y2 - r))):
                    a = _edge_shape(board, pcbnew.SHAPE_T_ARC)
                    a.SetArcGeometry(context.vec(*start), context.vec(*mid), context.vec(*end))
                    board.Add(a)
        elif poly:
            pts = [(float(p[0]), float(p[1])) for p in poly]
            if len(pts) < 3:
                raise ValueError("A polygon needs at least 3 points.")
            for i in range(len(pts)):
                seg(pts[i], pts[(i + 1) % len(pts)])
        else:
            c = circle.get("center") or [0, 0]
            s = _edge_shape(board, pcbnew.SHAPE_T_CIRCLE)
            s.SetCenter(context.vec(c[0], c[1]))
            s.SetEnd(context.vec(float(c[0]) + float(circle.get("radius") or 10), c[1]))
            board.Add(s)

    _commit(env, work)
    return _j({"outline": context.edge_summary(board), **context.courtyard_overlaps(board)})


def t_add_tracks(inp, env):
    board = _board(env)
    tracks, vias = inp.get("tracks") or [], inp.get("vias") or []
    if not tracks and not vias:
        raise ValueError("Give `tracks` and/or `vias`.")
    jobs, vjobs, lines = [], [], []
    for i, t in enumerate(tracks):
        pts = t.get("points") or []
        if len(pts) < 2:
            raise ValueError("tracks[%d] needs at least two points." % i)
        resolved = [_point(board, p) for p in pts]
        net_name = t.get("net") or next((pad.GetNetname() for _v, pad in resolved if pad is not None and pad.GetNetname()), None)
        if not net_name:
            raise ValueError("tracks[%d]: give `net` (or use a pad reference as a point)." % i)
        net = _net(board, net_name)
        for _v, pad in resolved:
            if pad is not None and pad.GetNetname() != net.GetNetname():
                raise ValueError("tracks[%d]: pad %s is on net '%s', not '%s' - that would be a short."
                                 % (i, context.pad_label(pad), pad.GetNetname() or "(none)", net.GetNetname()))
        lid = _cu_layer(board, t.get("layer"), pcbnew.F_Cu)
        nc = context.netclass_for(board, net.GetNetname())
        width = float(t.get("width") or nc.get("track_width") or 0.25)
        jobs.append((net, lid, context.nm(width), [v for v, _p in resolved]))
        lines.append("track %s on %s, %.3f mm: %s" % (net.GetNetname(), context.std_layer_name(lid), width,
                                                       " -> ".join(str(p) if isinstance(p, str) else "(%s, %s)" % (p[0], p[1])
                                                                   for p in pts)))
    for i, v in enumerate(vias):
        at = v.get("at") or ([v.get("x"), v.get("y")] if v.get("x") is not None else None)
        if at is None:
            raise ValueError("vias[%d] needs `at`: [x, y] or a pad reference." % i)
        pos, pad = _point(board, at)
        net_name = v.get("net") or (pad.GetNetname() if pad is not None else None)
        if not net_name:
            raise ValueError("vias[%d]: give `net`." % i)
        net = _net(board, net_name)
        nc = context.netclass_for(board, net.GetNetname())
        dia = float(v.get("diameter") or nc.get("via_diameter") or 0.8)
        drill = float(v.get("drill") or nc.get("via_drill") or 0.4)
        if drill >= dia:
            raise ValueError("vias[%d]: drill %.3f must be smaller than diameter %.3f." % (i, drill, dia))
        lay = v.get("layers") or []
        top = _cu_layer(board, lay[0]) if len(lay) > 0 else None
        bottom = _cu_layer(board, lay[1]) if len(lay) > 1 else None
        vjobs.append((net, pos, context.nm(dia), context.nm(drill), top, bottom))
        lines.append("via %s at %s, %.2f/%.2f mm" % (net.GetNetname(), at, dia, drill))
    if env.get("plan_steps"):
        steps = [("track", net.GetNetname(), lid, w, (a.x, a.y), (b.x, b.y))
                 for net, lid, w, pts in jobs for a, b in zip(pts, pts[1:]) if (a.x, a.y) != (b.x, b.y)]
        steps.extend(("via", net.GetNetname(), (pos.x, pos.y), dia, drill, top, bottom)
                     for net, pos, dia, drill, top, bottom in vjobs)
        return {"steps": steps, "preview": lines}
    if not _confirm(env, "Add %d tracks, %d vias" % (len(jobs), len(vjobs)), "\n".join(lines)):
        return "User declined the routing."

    made = {"segments": 0, "vias": 0}

    def work():
        for net, lid, w, pts in jobs:
            for a, b in zip(pts, pts[1:]):
                if a.x == b.x and a.y == b.y:
                    continue
                make_track(board, net, lid, a, b, w)
                made["segments"] += 1
        for net, pos, dia, drill, top, bottom in vjobs:
            make_via(board, net, pos, dia, drill, top, bottom)
            made["vias"] += 1

    _commit(env, work)
    touched = [j[0].GetNetname() for j in jobs] + [j[0].GetNetname() for j in vjobs]
    return _j({"added": made, "nets": _net_status(board, touched),
               "unrouted_connections": context.unrouted_count(board)})


def t_autoroute(inp, env):
    board = _board(env)
    opts = router.Options(
        nets=inp.get("nets"), exclude=inp.get("exclude_nets"),
        layers=[_cu_layer(board, n) for n in (inp.get("layers") or [])] or None,
        grid_mm=float(inp["grid"]) if inp.get("grid") else None,
        allow_vias=inp.get("allow_vias", True), time_limit=float(inp.get("time_limit") or 60))
    plan = router.plan(board, opts)
    if not plan.jobs:
        return _j({"routed": 0, "note": "Nothing to route: no missing connections in the selected nets."})
    text = ("Route %d missing connections in %d nets on %s, grid %.3f mm%s.\nNets: %s" % (
        plan.connection_count, len(plan.jobs), ", ".join(context.std_layer_name(l) for l in plan.layers),
        plan.grid_mm, "" if opts.allow_vias else ", no vias",
        ", ".join(sorted(plan.jobs, key=context.natural)[:80])))
    if not _confirm(env, "Autoroute", text):
        return "User declined the autorouting."
    result = {}

    def work():
        result.update(router.run(board, plan, make_track, make_via))

    _commit(env, work)
    result["unrouted_connections"] = context.unrouted_count(board)
    return _j(result)


def t_delete_tracks(inp, env):
    board = _board(env)
    nets = set(inp.get("nets") or ([inp["net"]] if inp.get("net") else []))
    layer, region, ids = inp.get("layer"), inp.get("region"), set(inp.get("ids") or [])
    everything = bool(inp.get("all"))
    include_vias = inp.get("include_vias", True)
    if not (nets or layer or region or ids or everything):
        raise ValueError("Give at least one of nets, layer, region, ids - or all=true.")
    lid = _cu_layer(board, layer) if layer else None
    victims = []
    for t in board.GetTracks():
        is_via = t.GetClass() == "PCB_VIA"
        if ids:
            if context.uuid_of(t) not in ids:
                continue
        else:
            if is_via and not include_vias:
                continue
            if nets and t.GetNetname() not in nets:
                continue
            if lid is not None and not (t.IsOnLayer(lid) if is_via else t.GetLayer() == lid):
                continue
            if region and not (context.in_box(t.GetStart(), region) and context.in_box(t.GetEnd(), region)):
                continue
        victims.append(t)
    if not victims:
        return _j({"deleted": 0, "note": "No track or via matches."})
    n_vias = sum(1 for t in victims if t.GetClass() == "PCB_VIA")
    touched = sorted({t.GetNetname() for t in victims}, key=context.natural)
    if env.get("plan_steps"):
        return {"steps": [("delete", context.uuid_of(t), t.GetClass()) for t in victims],
                "preview": ["Delete %d tracks and vias on %s" % (len(victims), ", ".join(touched))]}
    if not _confirm(env, "Delete tracks", "Delete %d track segments and %d vias.\nNets: %s" % (
            len(victims) - n_vias, n_vias, ", ".join(touched[:80]))):
        return "User declined the deletion."

    count = len(victims)

    def work():
        while victims:
            remove_item(board, victims.pop())

    _commit(env, work)
    return _j({"deleted": count, "vias": n_vias, "unrouted_connections": context.unrouted_count(board)})


_PAD_CONN = {"thermal": "ZONE_CONNECTION_THERMAL", "solid": "ZONE_CONNECTION_FULL", "none": "ZONE_CONNECTION_NONE"}


def fill_all_zones(board):
    zones = board.Zones()
    if len(list(zones)):
        pcbnew.ZONE_FILLER(board).Fill(zones)


def t_add_zone(inp, env):
    board = _board(env)
    keepout = inp.get("keepout") or []
    net = _net(board, inp["net"]) if inp.get("net") else None
    if net is None and not keepout:
        raise ValueError("Give `net` for a copper zone, or `keepout` for a rule area.")
    names = inp.get("layers") or []
    if isinstance(names, str):
        names = [names]
    lids = [_cu_layer(board, n) for n in names]
    if not lids:
        raise ValueError("Give at least one copper layer in `layers`.")
    outline = inp.get("outline")
    if isinstance(outline, str):
        if outline.lower() != "board":
            raise ValueError("outline must be 'board' or a list of [x, y] points.")
        e = context.edge_summary(board)
        if not e:
            raise ValueError("The board has no outline yet; draw it with set_board_outline or give a polygon.")
        x1, y1, x2, y2 = e["bbox"]
        pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    else:
        pts = [(float(p[0]), float(p[1])) for p in (outline or [])]
    if len(pts) < 3:
        raise ValueError("The zone outline needs at least 3 points.")
    clearance = float(inp.get("clearance") or 0.3)
    min_width = float(inp.get("min_width") or 0.25)
    what = ("keep-out (%s)" % ", ".join(keepout)) if keepout else "copper zone for net %s" % net.GetNetname()
    if not _confirm(env, "Add zone", "%s on %s\noutline: %s\nclearance %.2f mm, min width %.2f mm" % (
            what, ", ".join(context.std_layer_name(l) for l in lids), pts, clearance, min_width)):
        return "User declined the zone."
    made = {}

    def work():
        z = pcbnew.ZONE(board)
        ls = pcbnew.LSET()
        for l in lids:
            ls.AddLayer(l)
        z.SetLayerSet(ls)
        ol = z.Outline()
        ol.NewOutline()
        for x, y in pts:
            ol.Append(context.nm(x), context.nm(y))
        if inp.get("name"):
            z.SetZoneName(inp["name"])
        if keepout:
            z.SetIsRuleArea(True)
            ks = {k.lower() for k in keepout}
            z.SetDoNotAllowTracks("tracks" in ks)
            z.SetDoNotAllowVias("vias" in ks)
            z.SetDoNotAllowPads("pads" in ks)
            context._try(lambda: z.SetDoNotAllowZoneFills("copper_pour" in ks))
            z.SetDoNotAllowFootprints("footprints" in ks)
        else:
            z.SetNet(net)
            z.SetLocalClearance(context.nm(clearance))
            z.SetMinThickness(context.nm(min_width))
            z.SetAssignedPriority(int(inp.get("priority") or 0))
            conn = getattr(pcbnew, _PAD_CONN.get((inp.get("pad_connection") or "thermal").lower(), ""), None)
            if conn is not None:
                z.SetPadConnection(conn)
        context._try(lambda: z.SetBorderDisplayStyle(pcbnew.ZONE_BORDER_DISPLAY_STYLE_DIAGONAL_EDGE, context.nm(0.5), True))
        board.Add(z)
        made["id"] = context.uuid_of(z)
        if not keepout:
            fill_all_zones(board)

    _commit(env, work)
    out = {"zone": next((z for z in context.zones(board) if z["id"] == made.get("id")), made)}
    if net is not None:
        out["nets"] = _net_status(board, [net.GetNetname()])
    out["unrouted_connections"] = context.unrouted_count(board)
    return _j(out)


def t_fill_zones(inp, env):
    board = _board(env)
    _commit(env, lambda: fill_all_zones(board))
    return _j({"zones": [{"net": z.get("net"), "layers": z["layers"], "filled": z.get("filled")}
                         for z in context.zones(board) if "keepout" not in z],
               "unrouted_connections": context.unrouted_count(board)})


def t_delete_items(inp, env):
    board = _board(env)
    refs = inp.get("refs") or []
    ids = set(inp.get("ids") or [])
    victims, lines, errors = [], [], {}
    for r in refs:
        try:
            fp = context.find_footprint(board, r)
            victims.append(fp)
            lines.append("footprint %s (%s)" % (fp.GetReference(), fp.GetValue()))
        except ValueError as ex:
            errors[r] = str(ex)
    if ids:
        pools = (("track", board.GetTracks()), ("zone", board.Zones()), ("graphic", board.GetDrawings()))
        for kind, pool in pools:
            for it in pool:
                u = context.uuid_of(it)
                if u in ids:
                    victims.append(it)
                    ids.discard(u)
                    lines.append("%s %s" % (kind, u))
        for u in ids:
            errors[u] = "no track, zone or graphic with this id"
    if not victims:
        raise ValueError("Nothing to delete: " + _j(errors))
    if env.get("plan_steps"):
        return {"steps": [("delete", context.uuid_of(t), t.GetClass()) for t in victims],
                "errors": errors, "preview": lines}
    if not _confirm(env, "Delete %d items" % len(victims), "\n".join(lines)):
        return "User declined the deletion."

    count = len(victims)

    def work():
        while victims:
            remove_item(board, victims.pop())

    _commit(env, work)
    out = {"deleted": count, "unrouted_connections": context.unrouted_count(board)}
    if errors:
        out["errors"] = errors
    return _j(out)


# ------------------------------------------------------------------ run_python

RUN_PYTHON_TIMEOUT_S = 120    # scripts over this budget are aborted with TimeoutError; 0 = no limit
_PUMP_EVERY_S = 0.5           # how often the GUI gets to repaint while a script runs


class _Watchdog:
    """Trace hook active while run_python executes on the GUI thread: aborts scripts that exceed
    the time budget and pumps paint events so KiCad never looks frozen. It acts between Python
    lines only - a single long C++ call still blocks until it returns."""

    def __init__(self, timeout_s):
        self.timeout_s = timeout_s
        self.deadline = (time.time() + timeout_s) if timeout_s else None
        self.next_pump = 0.0

    def trace(self, frame, event, arg):
        if event == "line":
            now = time.time()
            if self.deadline is not None and now > self.deadline:
                raise TimeoutError(
                    "Script exceeded the %d s budget and was aborted (work done so far is kept, one undo step). "
                    "Split the job into smaller run_python calls." % self.timeout_s)
            if now >= self.next_pump:
                self.next_pump = now + _PUMP_EVERY_S
                if wx is not None and wx.GetApp() is not None:
                    try:
                        wx.SafeYield(None, True)
                    except Exception:
                        pass
        return self.trace


@contextlib.contextmanager
def _safe_remove():
    """While a script runs, board.Remove(item) and board.Delete(item) both do the safe thing for
    the situation we are in (see remove_item) - a script cannot crash the editor by picking the
    wrong one."""
    orig_remove, orig_delete = pcbnew.BOARD.Remove, pcbnew.BOARD.Delete
    pcbnew.BOARD.Remove = remove_item
    pcbnew.BOARD.Delete = remove_item
    try:
        yield
    finally:
        pcbnew.BOARD.Remove, pcbnew.BOARD.Delete = orig_remove, orig_delete


def _short(val, maxlen=2000):
    try:
        s = repr(val)
    except Exception as ex:
        return f"<unprintable: {ex}>"
    return s if len(s) <= maxlen else s[:maxlen] + "..."


def _counts(board):
    tracks = list(board.GetTracks())
    vias = sum(1 for t in tracks if t.GetClass() == "PCB_VIA")
    return {"footprints": len(list(board.GetFootprints())), "tracks": len(tracks) - vias, "vias": vias,
            "zones": len(list(board.Zones())), "graphics": len(list(board.GetDrawings())),
            "unrouted": context.unrouted_count(board)}


def _script_namespace(board):
    def add_track(net, layer, points, width=None):
        n = _net(board, net) if isinstance(net, str) else net
        lid = _cu_layer(board, layer) if isinstance(layer, str) else layer
        w = context.nm(width or context.netclass_for(board, n.GetNetname()).get("track_width") or 0.25)
        pts = [_point(board, list(p) if isinstance(p, tuple) else p)[0] for p in points]
        return [make_track(board, n, lid, a, b, w) for a, b in zip(pts, pts[1:])]

    def add_via(net, x, y, diameter=None, drill=None):
        n = _net(board, net) if isinstance(net, str) else net
        nc = context.netclass_for(board, n.GetNetname())
        return make_via(board, n, context.vec(x, y), context.nm(diameter or nc.get("via_diameter") or 0.8),
                        context.nm(drill or nc.get("via_drill") or 0.4))

    return {"pcbnew": pcbnew, "board": board, "__name__": "__kigad__",
            "mm": context.mm, "nm": context.nm, "vec": context.vec,
            "fp": lambda ref: context.find_footprint(board, ref),
            "pad": lambda spec: context.find_pad(board, spec),
            "net": lambda name: _net(board, name),
            "layer": lambda name: context.layer_id(board, name),
            "add_track": add_track, "add_via": add_via}


def t_run_python(inp, env):
    code = inp.get("code") or ""
    purpose = inp.get("purpose") or "Run Python in the PCB editor"
    if not code.strip():
        raise ValueError("code is empty.")
    if not _confirm(env, purpose, code):
        return "User declined to run this code. Ask them what they'd prefer instead."

    board = _board(env)
    ns = _script_namespace(board)
    before = _counts(board)
    buf = io.StringIO()
    result = {"purpose": purpose}
    state = {"ok": True}
    cfg = env.get("config")
    wd = _Watchdog(RUN_PYTHON_TIMEOUT_S if cfg is None else cfg.script_timeout)
    t0 = time.time()

    def work():
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), _safe_remove():
            old_trace = sys.gettrace()
            sys.settrace(wd.trace)
            try:
                # Try to evaluate the last line as an expression so its value is returned.
                lines = code.rstrip().split("\n")
                if len(lines) > 1:
                    exec(compile("\n".join(lines[:-1]) + "\n", "<kigad>", "exec"), ns)
                try:
                    val = eval(compile(lines[-1].strip(), "<kigad>", "eval"), ns)
                    if val is not None:
                        result["value"] = _short(val)
                except SyntaxError:
                    exec(compile(lines[-1] + "\n", "<kigad>", "exec"), ns)
            except Exception:
                state["ok"] = False
                result["traceback"] = traceback.format_exc(limit=6)
            finally:
                sys.settrace(old_trace)

    _commit(env, work)
    ns.clear()
    result["seconds"] = round(time.time() - t0, 1)
    out = buf.getvalue()
    if out:
        result["stdout"] = out[-6000:]
    after = _counts(board)
    delta = {k: "%s -> %s" % (before[k], after[k]) for k in after if after[k] != before[k]}
    if delta:
        result["changed"] = delta
    result["ok"] = state["ok"]
    s = _j(result)
    if not state["ok"]:
        raise RuntimeError(s)
    return s


# ------------------------------------------------------------------ memory

def _mem(env, scope):
    scope = (scope or "").lower()
    if scope == "user":
        return env["user_mem"]
    if scope in ("board", "project", "document", "doc", "pcb"):
        if env.get("board_mem") is None:
            raise ValueError("No board memory: no board is open.")
        return env["board_mem"]
    raise ValueError("scope must be 'board' or 'user'.")


def t_remember(inp, env):
    m = _mem(env, inp.get("scope"))
    e = m.add(inp.get("text"), inp.get("category"))
    return f"Saved to {m.scope} memory as [{e.id}]."


def t_forget(inp, env):
    m = _mem(env, inp.get("scope"))
    t = m.remove(inp.get("id"))
    return f"Forgot: {t}" if t else f"No note with id '{inp.get('id')}' in {m.scope} memory."


_EXEC = {
    "get_context": t_get_context,
    "list_footprints": t_list_footprints,
    "get_footprint": t_get_footprint,
    "list_nets": t_list_nets,
    "get_net": t_get_net,
    "get_unrouted": t_get_unrouted,
    "get_tracks": t_get_tracks,
    "get_zones": t_get_zones,
    "get_graphics": t_get_graphics,
    "get_design_rules": t_get_design_rules,
    "get_selection": t_get_selection,
    "get_schematic": t_get_schematic,
    "view_schematic": t_view_schematic,
    "compare_with_schematic": t_compare_with_schematic,
    "get_schematic_layout": t_get_schematic_layout,
    "search_symbols": t_search_symbols,
    "get_symbol": t_get_symbol,
    "run_erc": t_run_erc,
    "edit_schematic": t_edit_schematic,
    "undo_schematic_edit": t_undo_schematic_edit,
    "search_footprints": t_search_footprints,
    "get_library_footprint": t_get_library_footprint,
    "take_screenshot": t_take_screenshot,
    "run_drc": t_run_drc,
    "focus": t_focus,
    "sync_from_schematic": t_sync_from_schematic,
    "place_footprints": t_place_footprints,
    "set_board_outline": t_set_board_outline,
    "add_tracks": t_add_tracks,
    "autoroute": t_autoroute,
    "delete_tracks": t_delete_tracks,
    "add_zone": t_add_zone,
    "fill_zones": t_fill_zones,
    "delete_items": t_delete_items,
    "run_python": t_run_python,
    "remember": t_remember,
    "forget": t_forget,
}
