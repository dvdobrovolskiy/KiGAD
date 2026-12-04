# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Symbol libraries: nickname -> file, search, and the symbol definitions themselves.

A schematic carries its own copy of every symbol it uses (the lib_symbols section), flattened:
a derived symbol ("AMS1117-3.3 extends AP1117-15") is stored with its parent's graphics and pins
merged in. To place a symbol we therefore have to read its definition from the library, resolve
the inheritance and hand back one self-contained tree - plus the pins with their positions, which
is what connecting a symbol needs.

KiCad 10 ships its stock libraries twice: Device.kicad_sym (one big file) and Device.kicad_symdir
(one small file per symbol). The folder form is used when it exists - listing and loading are
instant - and the big file is scanned otherwise (third-party libraries).
"""
import copy
import math
import os
import re

from . import libs, sexpr

_names = {}             # library file -> (mtime, [symbol names])
_TOP_SYMBOL = re.compile(r'^(?:\t|  )\(symbol\s+"((?:[^"\\]|\\.)*)"', re.M)     # one indent level = a top-level symbol
_UNIT_NAME = re.compile(r"^(.*)_(\d+)_(\d+)$")


def table(project_dir=""):
    return libs.table(project_dir, "sym-lib-table")


def _symdir(lib_file):
    d = os.path.splitext(lib_file)[0] + ".kicad_symdir"
    if os.path.isdir(lib_file):
        return lib_file
    return d if os.path.isdir(d) else None


def symbol_names(lib_file):
    d = _symdir(lib_file)
    src = d or lib_file
    try:
        mtime = os.stat(src).st_mtime_ns
    except Exception:
        return []
    hit = _names.get(src)
    if hit and hit[0] == mtime:
        return hit[1]
    names = []
    try:
        if d:
            names = sorted(n[:-10] for n in os.listdir(d) if n.endswith(".kicad_sym"))
        else:
            with open(lib_file, "r", encoding="utf-8", errors="replace") as f:
                names = sorted(m.group(1) for m in _TOP_SYMBOL.finditer(f.read()))
    except Exception:
        names = []
    _names[src] = (mtime, names)
    return names


def split_id(lib_id):
    if ":" not in (lib_id or ""):
        raise ValueError("Symbol id must look like 'Library:Symbol' (e.g. Device:R), got '%s'." % lib_id)
    lib, name = lib_id.split(":", 1)
    return lib.strip(), name.strip()


def _lib_file(lib, project_dir):
    path = table(project_dir).get(lib)
    if not path:
        raise ValueError("Symbol library '%s' is not in the sym-lib-table (global or project)." % lib)
    return path


def _read_definition(lib_file, name):
    """Tree of (symbol "name" ...) as written in the library (may still say `extends`)."""
    d = _symdir(lib_file)
    text = None
    if d:
        p = os.path.join(d, name + ".kicad_sym")
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
    if text is None and os.path.isfile(lib_file):
        with open(lib_file, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    if text is None:
        return None
    m = re.search(r'\(symbol\s+%s' % re.escape(sexpr.quote(name)), text)
    if not m:
        return None
    return sexpr.parse(sexpr.balanced(text, m.start()), keep_quotes=True)


def definition(lib_id, project_dir=""):
    """Self-contained definition of a library symbol: inheritance resolved, named 'Library:Symbol'
    the way a schematic's lib_symbols section stores it."""
    lib, name = split_id(lib_id)
    lib_file = _lib_file(lib, project_dir)
    tree = _flatten(lib_file, name, 0)
    if tree is None:
        close = [n for n in symbol_names(lib_file) if name.lower() in n.lower()][:8]
        raise ValueError("Library '%s' has no symbol '%s'.%s" % (lib, name, (" Similar: " + ", ".join(close)) if close else ""))
    tree[1] = sexpr.QStr(lib + ":" + name)
    return tree


def _flatten(lib_file, name, depth):
    tree = _read_definition(lib_file, name)
    if tree is None or depth > 8:
        return None
    ext = sexpr.child(tree, "extends")
    if ext is None:
        return tree
    parent_name = ext[1]
    parent = _flatten(lib_file, parent_name, depth + 1)
    if parent is None:
        raise ValueError("Symbol '%s' extends '%s', which is missing from its library." % (name, parent_name))
    out = copy.deepcopy(parent)
    out[1] = sexpr.QStr(name)
    for c in out:                                   # unit sub-symbols are named after the symbol
        if isinstance(c, list) and c and c[0] == "symbol":
            m = _UNIT_NAME.match(c[1])
            if m:
                c[1] = sexpr.QStr("%s_%s_%s" % (name, m.group(2), m.group(3)))
    for c in tree[2:]:
        if not isinstance(c, list) or not c or c[0] == "extends":
            continue
        if c[0] == "property":
            for i, o in enumerate(out):
                if isinstance(o, list) and o and o[0] == "property" and o[1] == c[1]:
                    out[i] = c
                    break
            else:
                first_unit = next((i for i, o in enumerate(out) if isinstance(o, list) and o and o[0] == "symbol"), len(out))
                out.insert(first_unit, c)
        elif c[0] != "symbol":
            for i, o in enumerate(out):
                if isinstance(o, list) and o and o[0] == c[0]:
                    out[i] = c
                    break
    return out


# ------------------------------------------------------------------ reading a definition

def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def prop(defn, name, default=""):
    for c in defn:
        if isinstance(c, list) and c and c[0] == "property" and len(c) > 2 and c[1] == name:
            return str(c[2])
    return default


def units(defn):
    """Unit numbers the symbol has (unit 0 holds what is common to all and is not listed)."""
    found = set()
    for c in sexpr.children(defn, "symbol"):
        m = _UNIT_NAME.match(c[1])
        if m and int(m.group(2)) > 0:
            found.add(int(m.group(2)))
    return sorted(found) or [1]


def pins(defn, unit=None):
    """Pins of a definition in LIBRARY coordinates (Y up): [{number, name, type, x, y, angle, length, unit, hidden}].
    `unit` limits them to one unit (pins of unit 0 belong to every unit). De Morgan bodies are skipped."""
    out = []
    for c in sexpr.children(defn, "symbol"):
        m = _UNIT_NAME.match(c[1])
        u, style = (int(m.group(2)), int(m.group(3))) if m else (0, 1)
        if style > 1:
            continue
        if unit is not None and u not in (0, unit):
            continue
        for p in sexpr.children(c, "pin"):
            at = sexpr.child(p, "at") or ["at", "0", "0", "0"]
            name = sexpr.child(p, "name")
            number = sexpr.child(p, "number")
            hidden = "hide" in p or sexpr.value(p, "hide") == "yes"
            out.append({"number": str(number[1]) if number and len(number) > 1 else "",
                        "name": str(name[1]) if name and len(name) > 1 else "",
                        "type": str(p[1]) if len(p) > 1 and isinstance(p[1], str) else "",
                        "x": _num(at[1]), "y": _num(at[2]), "angle": _num(at[3]) if len(at) > 3 else 0.0,
                        "length": _num(sexpr.value(p, "length"), 0.0), "unit": u, "hidden": hidden})
    return out


def body_box(defn, unit=None):
    """Bounding box of graphics and pins in library coordinates: (x1, y1, x2, y2), Y up."""
    xs, ys = [], []

    def add(x, y):
        xs.append(_num(x))
        ys.append(_num(y))

    for c in sexpr.children(defn, "symbol"):
        m = _UNIT_NAME.match(c[1])
        u, style = (int(m.group(2)), int(m.group(3))) if m else (0, 1)
        if style > 1 or (unit is not None and u not in (0, unit)):
            continue
        for g in c[2:]:
            if not isinstance(g, list) or not g:
                continue
            if g[0] == "rectangle":
                for k in ("start", "end"):
                    n = sexpr.child(g, k)
                    if n:
                        add(n[1], n[2])
            elif g[0] in ("polyline", "bezier"):
                for n in sexpr.children(sexpr.child(g, "pts") or [], "xy"):
                    add(n[1], n[2])
            elif g[0] == "circle":
                cen, r = sexpr.child(g, "center"), _num(sexpr.value(g, "radius"))
                if cen:
                    add(_num(cen[1]) - r, _num(cen[2]) - r)
                    add(_num(cen[1]) + r, _num(cen[2]) + r)
            elif g[0] == "arc":
                for k in ("start", "mid", "end"):
                    n = sexpr.child(g, k)
                    if n:
                        add(n[1], n[2])
            elif g[0] == "pin":
                at = sexpr.child(g, "at")
                if at:
                    add(at[1], at[2])
    if not xs:
        return (-2.54, -2.54, 2.54, 2.54)
    return (min(xs), min(ys), max(xs), max(ys))


# ------------------------------------------------------------------ placing: library -> sheet coordinates

def transform(x, y, rot=0, mirror=None):
    """A point (or vector) of a symbol, library coordinates (Y up) -> offset on the sheet (Y down)
    for a symbol instance with this rotation (degrees, counter-clockwise) and mirror ('x' / 'y').
    KiCad rotates first and mirrors the rotated symbol (checked against KiCad's own netlist for all
    12 combinations in tests/smoke_schematic.py)."""
    a = math.radians(rot or 0)
    rx = x * math.cos(a) - y * math.sin(a)
    ry = x * math.sin(a) + y * math.cos(a)
    if mirror == "x":           # mirror about the X axis: flips vertically
        ry = -ry
    elif mirror == "y":         # mirror about the Y axis: flips horizontally
        rx = -rx
    return (round(rx, 4), round(-ry, 4))


def pin_point(pin, at, rot=0, mirror=None):
    """Sheet position of a pin's connection point and the direction (unit vector) pointing away
    from the symbol body - where a wire or label attaches."""
    dx, dy = transform(pin["x"], pin["y"], rot, mirror)
    a = math.radians(pin["angle"])
    ox, oy = transform(-math.cos(a), -math.sin(a), rot, mirror)       # the pin line runs INTO the body
    return (round(at[0] + dx, 4), round(at[1] + dy, 4)), (int(round(ox)), int(round(oy)))


# ------------------------------------------------------------------ search / describe

def search(query, library=None, project_dir="", limit=40):
    """Symbols whose 'Library:Name' contains every word of the query (case-insensitive)."""
    words = [w for w in re.split(r"[\s,]+", (query or "").lower()) if w]
    libf = (library or "").lower()
    hits, total = [], 0
    for lib, path in sorted(table(project_dir).items()):
        if libf and libf not in lib.lower():
            continue
        for name in symbol_names(path):
            full = lib + ":" + name
            low = full.lower()
            if all(w in low for w in words):
                total += 1
                if len(hits) < limit:
                    hits.append(full)
    return hits, total


def describe(lib_id, project_dir=""):
    """What the model needs to choose and place a symbol: pins with positions as they land on the
    sheet at rotation 0 (X right, Y DOWN, relative to the symbol origin), units, size, defaults."""
    defn = definition(lib_id, project_dir)
    us = units(defn)
    out = {"symbol": lib_id, "reference_prefix": prop(defn, "Reference", "U"), "value": prop(defn, "Value"),
           "default_footprint": prop(defn, "Footprint"), "footprint_filters": prop(defn, "ki_fp_filters"),
           "description": prop(defn, "Description"), "keywords": prop(defn, "ki_keywords"),
           "datasheet": prop(defn, "Datasheet"), "power_symbol": sexpr.child(defn, "power") is not None,
           "units": len(us)}
    listed = []
    for u in us:
        b = body_box(defn, u)
        entry = {"unit": u, "size": [round(b[2] - b[0], 2), round(b[3] - b[1], 2)],
                 "box": [round(b[0], 2), round(-b[3], 2), round(b[2], 2), round(-b[1], 2)], "pins": []}
        for p in sorted(pins(defn, u), key=lambda p: _natural(p["number"])):
            if len(us) > 1 and p["unit"] == 0 and u != us[0]:
                continue                        # pins common to all units are listed once
            (x, y), (ox, oy) = pin_point(p, (0, 0))
            side = {(1, 0): "right", (-1, 0): "left", (0, -1): "top", (0, 1): "bottom"}.get((ox, oy), "?")
            d = {"pin": p["number"], "name": p["name"], "type": p["type"], "at": [x, y], "side": side}
            if p["hidden"]:
                d["hidden"] = True
            entry["pins"].append(d)
        listed.append(entry)
    out["unit_details"] = listed
    return out


def _natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]
