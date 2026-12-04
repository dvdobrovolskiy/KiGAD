# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Editing the schematic - on disk, because KiCad (up to version 10) has no API for the schematic editor.

A .kicad_sch file is an S-expression tree. We read the sheets of the project, change the trees
(add symbols with their library definitions, labels, wires, no-connect flags; change values,
footprints and fields; delete things) and write them back. Then KiCad itself is the judge:
kicad-cli re-saves the root sheet in its canonical format and exports the netlist - if either step
fails, the files are restored from the backup taken before the edit. The netlist that comes back is
also the proof of what got connected to what, and it is what the PCB side syncs from.

Every edit backs up the files it touches (%APPDATA%/KiGAD/backups/<project>/<time>/), so it can be
undone even though the schematic editor's own undo knows nothing about it.

The schematic editor does not notice files changing under it: if the sheet is open there, the user
has to reload it (File > Revert) - and must not have unsaved work in it.
"""
import datetime
import json
import os
import re
import shutil
import uuid

from . import config, schematic, sexpr, symlibs

Q = sexpr.QStr
GRID = 1.27
MARGIN = 12.7                   # keep clear of the drawing frame
MAX_BACKUPS = 30
PAPERS = {"A5": (210, 148), "A4": (297, 210), "A3": (420, 297), "A2": (594, 420), "A1": (841, 594), "A0": (1189, 841),
          "A": (279.4, 215.9), "B": (431.8, 279.4), "C": (558.8, 431.8), "D": (863.6, 558.8), "E": (1117.6, 863.6),
          "USLetter": (279.4, 215.9), "USLegal": (355.6, 215.9), "USLedger": (431.8, 279.4)}
_LABEL_KINDS = {"label": "local", "global_label": "global", "hierarchical_label": "hierarchical"}


class SchematicEditError(Exception):
    pass


# ------------------------------------------------------------------ small helpers

def new_uuid():
    return Q(str(uuid.uuid4()))


def fmt(v):
    s = "%.4f" % float(v)
    s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def snap(v):
    return round(round(float(v) / GRID) * GRID, 4)


def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def _natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]


def _effects(size=1.27, justify=None, hide=False):
    eff = ["effects", ["font", ["size", fmt(size), fmt(size)]]]
    if justify:
        eff.append(["justify"] + justify.split())
    return eff


def _property(name, value, x, y, angle=0, hide=False, justify=None):
    n = ["property", Q(name), Q(value), ["at", fmt(x), fmt(y), fmt(angle)]]
    if hide:
        n.append(["hide", "yes"])
    n.append(_effects(justify=justify))
    return n


def lock_path(sch_file):
    return os.path.join(os.path.dirname(sch_file), "~" + os.path.basename(sch_file) + ".lck")


def is_open_in_editor(sch_file):
    return os.path.exists(lock_path(sch_file))


# ------------------------------------------------------------------ the project's sheets

class Symbol:
    """One placed symbol (one unit of a component) on a sheet."""

    def __init__(self, sheet, node):
        self.sheet = sheet
        self.node = node

    @property
    def lib_id(self):
        return sexpr.value(self.node, "lib_id")

    @property
    def uuid(self):
        return sexpr.value(self.node, "uuid")

    @property
    def unit(self):
        return int(_num(sexpr.value(self.node, "unit", "1"), 1))

    @property
    def at(self):
        a = sexpr.child(self.node, "at") or ["at", "0", "0", "0"]
        return (_num(a[1]), _num(a[2]))

    @property
    def rot(self):
        a = sexpr.child(self.node, "at") or []
        return int(_num(a[3])) if len(a) > 3 else 0

    @property
    def mirror(self):
        m = sexpr.value(self.node, "mirror")
        return m if m in ("x", "y") else None

    def prop(self, name, default=""):
        for c in self.node:
            if isinstance(c, list) and c and c[0] == "property" and len(c) > 2 and c[1] == name:
                return str(c[2])
        return default

    @property
    def ref(self):
        """Reference in this sheet instance (hierarchical designs keep one per instance path)."""
        inst = sexpr.child(self.node, "instances")
        if inst:
            fallback = None
            for proj in sexpr.children(inst, "project"):
                for path in sexpr.children(proj, "path"):
                    r = sexpr.value(path, "reference")
                    if len(path) > 1 and path[1] == self.sheet.instance_path and r:
                        return r
                    fallback = fallback or r
            if fallback:
                return fallback
        return self.prop("Reference")

    @property
    def is_power(self):
        return self.ref.startswith("#")

    def set_prop(self, name, value):
        for c in self.node:
            if isinstance(c, list) and c and c[0] == "property" and len(c) > 2 and c[1] == name:
                c[2] = Q(value)
                return
        x, y = self.at
        node = _property(name, value, x, y, hide=True)
        idx = next((i for i, c in enumerate(self.node) if isinstance(c, list) and c and c[0] in ("pin", "instances")),
                   len(self.node))
        self.node.insert(idx, node)

    def set_flag(self, name, on):
        c = sexpr.child(self.node, name)
        if c is None:
            idx = next((i for i, x in enumerate(self.node) if isinstance(x, list) and x and x[0] == "uuid"), len(self.node))
            self.node.insert(idx, [name, "yes" if on else "no"])
        else:
            c[1:] = ["yes" if on else "no"]

    def definition(self):
        return self.sheet.lib_symbol(self.lib_id)

    def pins(self):
        """{pin number: ((x, y) on the sheet, outward direction)} of this unit."""
        defn = self.definition()
        if defn is None:
            return {}
        out = {}
        for p in symlibs.pins(defn, self.unit):
            out.setdefault(p["number"], symlibs.pin_point(p, self.at, self.rot, self.mirror) + (p,))
        return out

    def box(self):
        defn = self.definition()
        b = symlibs.body_box(defn, self.unit) if defn is not None else (-2.54, -2.54, 2.54, 2.54)
        pts = [symlibs.transform(x, y, self.rot, self.mirror) for x, y in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3]))]
        x, y = self.at
        return (x + min(p[0] for p in pts), y + min(p[1] for p in pts), x + max(p[0] for p in pts), y + max(p[1] for p in pts))


class Sheet:
    def __init__(self, path, tree, name, instance_path, instances=1):
        self.path = path
        self.tree = tree
        self.name = name                    # human path: "/" or "/power/"
        self.instance_path = instance_path  # "/<root uuid>[/<sheet symbol uuid>...]"
        self.instances = instances          # how many times this file is used in the hierarchy
        self.dirty = False

    @property
    def uuid(self):
        return sexpr.value(self.tree, "uuid")

    def symbols(self):
        return [Symbol(self, n) for n in sexpr.children(self.tree, "symbol")]

    def lib_symbols(self):
        node = sexpr.child(self.tree, "lib_symbols")
        if node is None:
            node = ["lib_symbols"]
            idx = next((i for i, c in enumerate(self.tree) if isinstance(c, list) and c and c[0] in ("title_block", "paper")), 1)
            self.tree.insert(idx + 1, node)
        return node

    def lib_symbol(self, lib_id):
        for c in sexpr.children(self.lib_symbols(), "symbol"):
            if len(c) > 1 and c[1] == lib_id:
                return c
        return None

    def paper(self):
        p = sexpr.child(self.tree, "paper") or ["paper", "A4"]
        if len(p) > 3 and p[1] == "User":
            return (_num(p[2], 297), _num(p[3], 210))
        w, h = PAPERS.get(str(p[1]), PAPERS["A4"])
        return (h, w) if "portrait" in p else (w, h)

    def append(self, node):
        """Add a drawing item before the trailing bookkeeping sections."""
        tail = ("sheet_instances", "symbol_instances", "embedded_fonts", "embedded_files")
        idx = next((i for i, c in enumerate(self.tree) if isinstance(c, list) and c and c[0] in tail), len(self.tree))
        self.tree.insert(idx, node)
        self.dirty = True

    def wires(self):
        out = []
        for w in sexpr.children(self.tree, "wire"):
            pts = [(_num(p[1]), _num(p[2])) for p in sexpr.children(sexpr.child(w, "pts") or [], "xy")]
            if len(pts) >= 2:
                out.append((pts[0], pts[-1], sexpr.value(w, "uuid")))
        return out

    def labels(self):
        out = []
        for kind in _LABEL_KINDS:
            for n in sexpr.children(self.tree, kind):
                at = sexpr.child(n, "at") or ["at", "0", "0"]
                out.append({"net": str(n[1]) if len(n) > 1 else "", "kind": _LABEL_KINDS[kind],
                            "at": [_num(at[1]), _num(at[2])], "id": sexpr.value(n, "uuid")})
        return out


class Project:
    """All sheets of the schematic, loaded as editable trees."""

    def __init__(self, ref, create=False):
        self.ref = ref
        self.name = ref.name
        self.created = []
        self.sheets = []                    # root first
        if not ref.saved:
            raise SchematicEditError("The board has not been saved yet, so its project folder is unknown.")
        if not os.path.isfile(ref.sch_path):
            if not create:
                raise SchematicEditError("No schematic found next to the board (expected %s)." % ref.sch_path)
            tree = ["kicad_sch", ["version", "20250114"], ["generator", Q("eeschema")], ["generator_version", Q("9.0")],
                    ["uuid", new_uuid()], ["paper", Q("A4")], ["lib_symbols"],
                    ["sheet_instances", ["path", Q("/"), ["page", Q("1")]]], ["embedded_fonts", "no"]]
            root = Sheet(ref.sch_path, tree, "/", "/" + tree[4][1])
            root.dirty = True
            self.created.append(ref.sch_path)
            self.sheets.append(root)
            return
        self._load(ref.sch_path, "/", None, {})

    def _load(self, path, name, parent_path, seen):
        tree = self._read(path)
        if parent_path is None:
            instance_path = "/" + sexpr.value(tree, "uuid")
        else:
            instance_path = parent_path
        sheet = seen.get(path)
        if sheet is None:
            sheet = Sheet(path, tree, name, instance_path)
            seen[path] = sheet
            self.sheets.append(sheet)
        else:
            sheet.instances += 1
        for s in sexpr.children(tree, "sheet"):
            fname = sname = ""
            for p in sexpr.children(s, "property"):
                if len(p) > 2 and p[1] in ("Sheetfile", "Sheet file"):
                    fname = str(p[2])
                elif len(p) > 2 and p[1] in ("Sheetname", "Sheet name"):
                    sname = str(p[2])
            if not fname:
                continue
            child = os.path.normpath(os.path.join(os.path.dirname(path), fname))
            if os.path.isfile(child) and len(seen) < 200:
                self._load(child, name + sname + "/", instance_path + "/" + sexpr.value(s, "uuid"), seen)

    @staticmethod
    def _read(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            tree = sexpr.parse(f.read(), keep_quotes=True)
        if not tree or tree[0] != "kicad_sch":
            raise SchematicEditError("%s is not a KiCad schematic file." % os.path.basename(path))
        return tree

    @property
    def root(self):
        return self.sheets[0]

    def sheet(self, which=None):
        """Sheet by human path ('/', '/power/'), file name, or substring of either. Default: root."""
        if not which or which in ("/", "root"):
            return self.root
        low = which.lower().strip("/")
        for s in self.sheets:
            if s.name.lower().strip("/") == low or os.path.basename(s.path).lower() in (low, low + ".kicad_sch"):
                return s
        hits = [s for s in self.sheets if low in s.name.lower() or low in os.path.basename(s.path).lower()]
        if len(hits) == 1:
            return hits[0]
        raise SchematicEditError("No sheet matches '%s'. Sheets: %s" % (which, ", ".join(s.name for s in self.sheets)))

    def all_symbols(self):
        return [sym for sh in self.sheets for sym in sh.symbols()]

    def by_ref(self, ref):
        low = (ref or "").strip().lower()
        return [s for s in self.all_symbols() if s.ref.lower() == low]

    def write(self):
        for s in self.sheets:
            if s.dirty:
                tmp = s.path + ".kigad.tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(sexpr.dump(s.tree))
                os.replace(tmp, s.path)


# ------------------------------------------------------------------ backups

def backup_root(ref):
    return os.path.join(config.app_dir(), "backups", ref.key)


def make_backup(ref, files, created=()):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    d = os.path.join(backup_root(ref), stamp)
    os.makedirs(d, exist_ok=True)
    manifest = {"files": [], "created": list(created), "time": stamp}
    for i, p in enumerate(files):
        if os.path.isfile(p) and p not in created:
            name = "%d_%s" % (i, os.path.basename(p))
            shutil.copy2(p, os.path.join(d, name))
            manifest["files"].append({"backup": name, "original": p})
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    sets = sorted(x for x in os.listdir(backup_root(ref)) if os.path.isdir(os.path.join(backup_root(ref), x)))
    for old in sets[:-MAX_BACKUPS]:
        shutil.rmtree(os.path.join(backup_root(ref), old), ignore_errors=True)
    return d


def restore_backup(backup_dir, remove=True):
    with open(os.path.join(backup_dir, "manifest.json"), "r", encoding="utf-8") as f:
        manifest = json.load(f)
    restored = []
    for entry in manifest["files"]:
        shutil.copy2(os.path.join(backup_dir, entry["backup"]), entry["original"])
        restored.append(os.path.basename(entry["original"]))
    for p in manifest.get("created") or []:
        if os.path.isfile(p):
            os.remove(p)
            restored.append(os.path.basename(p) + " (removed)")
    if remove:
        shutil.rmtree(backup_dir, ignore_errors=True)
    return restored


def undo_last(ref):
    root = backup_root(ref)
    sets = sorted(x for x in os.listdir(root) if os.path.isdir(os.path.join(root, x))) if os.path.isdir(root) else []
    if not sets:
        raise SchematicEditError("There is no schematic edit to undo.")
    restored = restore_backup(os.path.join(root, sets[-1]))
    schematic._cache.clear()
    return {"restored": restored, "backup": sets[-1], "more_undo_steps": len(sets) - 1}


# ------------------------------------------------------------------ reading the drawing

def layout(project, which=None, refs=None):
    """What is where on one sheet: symbols with position / rotation (and pin positions when `refs`
    names them), labels, wire and text counts, the paper size and the area already in use."""
    sh = project.sheet(which)
    w, h = sh.paper()
    want = {r.lower() for r in (refs or [])}
    symbols = []
    used = None
    for s in sorted(sh.symbols(), key=lambda s: _natural(s.ref)):
        b = s.box()
        used = b if used is None else (min(used[0], b[0]), min(used[1], b[1]), max(used[2], b[2]), max(used[3], b[3]))
        if s.is_power and not want:
            continue
        d = {"ref": s.ref, "symbol": s.lib_id, "value": s.prop("Value"), "at": [s.at[0], s.at[1]], "rot": s.rot,
             "box": [round(v, 2) for v in b]}
        if s.mirror:
            d["mirror"] = s.mirror
        if len(symlibs.units(s.definition() or [])) > 1:
            d["unit"] = s.unit
        fp = s.prop("Footprint")
        if fp:
            d["footprint"] = fp
        if s.ref.lower() in want:
            d["pins"] = [{"pin": n, "name": p["name"], "type": p["type"], "at": [pos[0], pos[1]]}
                         for n, (pos, _out, p) in sorted(s.pins().items(), key=lambda kv: _natural(kv[0]))]
        symbols.append(d)
    labels = sh.labels()
    wires = sh.wires()
    for a, b, _u in wires:
        box = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
        used = box if used is None else (min(used[0], box[0]), min(used[1], box[1]), max(used[2], box[2]), max(used[3], box[3]))
    subsheets = []
    for s in sexpr.children(sh.tree, "sheet"):
        at, size = sexpr.child(s, "at") or ["at", 0, 0], sexpr.child(s, "size") or ["size", 0, 0]
        names = {str(p[1]): str(p[2]) for p in sexpr.children(s, "property") if len(p) > 2}
        subsheets.append({"name": names.get("Sheetname", ""), "file": names.get("Sheetfile", ""),
                          "at": [_num(at[1]), _num(at[2])], "size": [_num(size[1]), _num(size[2])],
                          "pins": [str(p[1]) for p in sexpr.children(s, "pin") if len(p) > 1]})
    out = {"sheet": sh.name, "file": os.path.basename(sh.path), "paper_mm": [w, h],
           "usable_area": [MARGIN, MARGIN, w - MARGIN, h - 3 * MARGIN],
           "area_in_use": [round(v, 2) for v in used] if used else None,
           "open_in_schematic_editor": is_open_in_editor(sh.path),
           "symbols": symbols, "labels": labels, "wire_segments": len(wires),
           "texts": [{"text": str(t[1])[:80], "at": [_num((sexpr.child(t, "at") or [0, 0, 0])[1]),
                                                       _num((sexpr.child(t, "at") or [0, 0, 0])[2])]}
                     for t in sexpr.children(sh.tree, "text")[:40]]}
    if subsheets:
        out["sub_sheets"] = subsheets
    if refs:
        out["wires"] = [[a[0], a[1], b[0], b[1]] for a, b, _u in wires[:400]]
    return out


# ------------------------------------------------------------------ building items

def _field_layout(defn, unit, at, rot, mirror, ref_text, value_text):
    """Where Reference and Value go: beside the body on a side that has no pins. Returns two
    (x, y) centres - the texts are written centred, so mirroring and rotation cannot flip them
    onto the body the way a left / right justification would."""
    b = symlibs.body_box(defn, unit)
    corners = [symlibs.transform(x, y, rot, mirror) for x, y in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3]))]
    x1, y1 = at[0] + min(c[0] for c in corners), at[1] + min(c[1] for c in corners)
    x2, y2 = at[0] + max(c[0] for c in corners), at[1] + max(c[1] for c in corners)
    sides = set()
    for p in symlibs.pins(defn, unit):
        _pos, out = symlibs.pin_point(p, at, rot, mirror)
        sides.add(out)
    cy = (y1 + y2) / 2.0
    cx = (x1 + x2) / 2.0
    half_r, half_v = len(ref_text) * 0.55 + 0.4, len(value_text) * 0.55 + 0.4      # ~ half the text width, mm
    if (1, 0) not in sides:                     # nothing sticks out to the right: fields go there
        return (x2 + GRID + half_r, cy - GRID), (x2 + GRID + half_v, cy + GRID)
    if (-1, 0) not in sides:
        return (x1 - GRID - half_r, cy - GRID), (x1 - GRID - half_v, cy + GRID)
    if (0, -1) not in sides and (0, 1) not in sides:
        return (cx, y1 - GRID * 1.2), (cx, y2 + GRID * 1.2)
    if (0, -1) not in sides:
        return (cx, y1 - GRID * 2.8), (cx, y1 - GRID * 1.2)
    if (0, 1) not in sides:
        return (cx, y2 + GRID * 1.2), (cx, y2 + GRID * 2.8)
    return (x1 + half_r, y1 - GRID * 1.2), (x1 + half_v, y2 + GRID * 1.2)


def build_symbol(project, sheet, defn, spec):
    """(symbol ...) node for a new instance described by spec = {ref, symbol, value, footprint, at,
    rot, mirror, unit, fields, dnp}."""
    lib_id = spec["symbol"]
    unit = int(spec.get("unit") or 1)
    rot = int(spec.get("rot") or 0) % 360
    if rot not in (0, 90, 180, 270):
        raise SchematicEditError("%s: rot must be 0, 90, 180 or 270." % spec["ref"])
    mirror = spec.get("mirror") or None
    if mirror not in (None, "x", "y"):
        raise SchematicEditError("%s: mirror must be 'x' or 'y'." % spec["ref"])
    at = (snap(spec["at"][0]), snap(spec["at"][1]))
    node = ["symbol", ["lib_id", Q(lib_id)], ["at", fmt(at[0]), fmt(at[1]), str(rot)]]
    if mirror:
        node.append(["mirror", mirror])
    power = sexpr.child(defn, "power") is not None
    node += [["unit", str(unit)], ["exclude_from_sim", "no"], ["in_bom", "no" if power else "yes"],
             ["on_board", "no" if power else "yes"], ["dnp", "yes" if spec.get("dnp") else "no"], ["uuid", new_uuid()]]
    value = spec.get("value") or symlibs.prop(defn, "Value") or lib_id.split(":")[-1]
    footprint = spec.get("footprint")
    if footprint is None:
        footprint = symlibs.prop(defn, "Footprint")
    (rx, ry), (vx, vy) = _field_layout(defn, unit, at, rot, mirror, spec["ref"], value)
    text_angle = 90 if rot in (90, 270) else 0          # stored relative to the symbol: this reads horizontally
    node.append(_property("Reference", spec["ref"], rx, ry, angle=text_angle, hide=power))
    node.append(_property("Value", value, vx, vy, angle=text_angle))
    node.append(_property("Footprint", footprint or "", at[0], at[1], hide=True))
    node.append(_property("Datasheet", (spec.get("fields") or {}).get("Datasheet") or symlibs.prop(defn, "Datasheet"),
                          at[0], at[1], hide=True))
    node.append(_property("Description", symlibs.prop(defn, "Description"), at[0], at[1], hide=True))
    for k, v in (spec.get("fields") or {}).items():
        if k not in ("Reference", "Value", "Footprint", "Datasheet", "Description"):
            node.append(_property(k, str(v), at[0], at[1], hide=True))
    for p in symlibs.pins(defn, unit):
        node.append(["pin", Q(p["number"]), ["uuid", new_uuid()]])
    node.append(["instances", ["project", Q(project.name),
                               ["path", Q(sheet.instance_path), ["reference", Q(spec["ref"])], ["unit", str(unit)]]]])
    return node


def build_label(net, pos, outward, global_=False):
    angle = {(1, 0): 0, (-1, 0): 180, (0, -1): 90, (0, 1): 270}.get(tuple(outward), 0)
    justify = "left" if angle in (0, 90) else "right"
    if global_:
        return ["global_label", Q(net), ["shape", "passive"], ["at", fmt(pos[0]), fmt(pos[1]), str(angle)],
                _effects(justify=justify), ["uuid", new_uuid()]]
    return ["label", Q(net), ["at", fmt(pos[0]), fmt(pos[1]), str(angle)], _effects(justify=justify + " bottom"),
            ["uuid", new_uuid()]]


def build_wire(a, b):
    return ["wire", ["pts", ["xy", fmt(a[0]), fmt(a[1])], ["xy", fmt(b[0]), fmt(b[1])]],
            ["stroke", ["width", "0"], ["type", "default"]], ["uuid", new_uuid()]]


def build_junction(p):
    return ["junction", ["at", fmt(p[0]), fmt(p[1])], ["diameter", "0"], ["color", "0", "0", "0", "0"], ["uuid", new_uuid()]]


def _on_segment(p, a, b):
    """p strictly inside the axis-aligned or diagonal segment a-b."""
    if p == a or p == b:
        return False
    cross = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    if abs(cross) > 1e-6:
        return False
    return min(a[0], b[0]) - 1e-6 <= p[0] <= max(a[0], b[0]) + 1e-6 and min(a[1], b[1]) - 1e-6 <= p[1] <= max(a[1], b[1]) + 1e-6


# ------------------------------------------------------------------ the edit

class Edit:
    """One batch of changes, planned first (so the user can be shown what will happen and nothing
    is half-done when an input is wrong), then applied and verified."""

    def __init__(self, ref, ops, create=True, project=None):
        self.ref = ref
        self.ops = ops or {}
        self.project = project if project is not None else Project(ref, create=create)
        self.sheet = self.project.sheet(self.ops.get("sheet"))
        self.lines = []             # human description for the confirmation dialog
        self.warnings = []
        self.added_refs = []
        self.connect_checks = []    # (net, ["R1.1", ...]) to verify against the netlist afterwards
        self.touched = set()
        self._plan()

    # ---- pin lookup on the target sheet
    def _pin(self, spec):
        m = re.match(r"^\s*([^.:\s]+)\s*[.:]\s*(\S+)\s*$", str(spec))
        if not m:
            raise SchematicEditError("A pin must be written as REF.PIN (e.g. U1.5), got '%s'." % spec)
        ref, num = m.group(1), m.group(2)
        units = [s for s in self.sheet.symbols() if s.ref.lower() == ref.lower()]
        if not units:
            elsewhere = self.project.by_ref(ref)
            if elsewhere:
                raise SchematicEditError("%s is on sheet %s, not on %s - connect it in an edit of that sheet."
                                         % (ref, elsewhere[0].sheet.name, self.sheet.name))
            raise SchematicEditError("No symbol %s on sheet %s." % (ref, self.sheet.name))
        for s in units:
            hit = s.pins().get(num)
            if hit:
                return hit[0], hit[1]
        known = sorted({n for s in units for n in s.pins()}, key=_natural)
        raise SchematicEditError("%s has no pin '%s' on this sheet (pins: %s)." % (ref, num, ", ".join(known[:60])))

    def _point(self, p):
        if isinstance(p, str):
            return self._pin(p)[0]
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            return (snap(p[0]), snap(p[1]))
        raise SchematicEditError("A point must be [x, y] in mm or a pin like 'R1.2', got %r." % (p,))

    def _plan(self):
        ops, sheet, project = self.ops, self.sheet, self.project
        if sheet.instances > 1 and (ops.get("add_symbols") or ops.get("remove")):
            raise SchematicEditError("Sheet %s is used %d times in the hierarchy; adding or removing symbols on a "
                                     "repeated sheet is not supported." % (sheet.name, sheet.instances))
        w, h = sheet.paper()
        existing_refs = {}
        for s in project.all_symbols():
            existing_refs.setdefault(s.ref.lower(), []).append(s)

        # ---- new symbols
        boxes = [(s.ref, s.box()) for s in sheet.symbols() if not s.is_power]
        for spec in ops.get("add_symbols") or []:
            ref = str(spec.get("ref") or "").strip()
            lib_id = str(spec.get("symbol") or "").strip()
            if not ref or not lib_id or "at" not in spec:
                raise SchematicEditError("Each new symbol needs ref, symbol and at: %r" % (spec,))
            spec = dict(spec, ref=ref, symbol=lib_id)
            defn = sheet.lib_symbol(lib_id)
            if defn is None:
                defn = symlibs.definition(lib_id, self.ref.dir)
                sheet.lib_symbols().append(defn)
            unit = int(spec.get("unit") or 1)
            if unit not in symlibs.units(defn):
                raise SchematicEditError("%s: symbol %s has units %s, not %d." % (ref, lib_id, symlibs.units(defn), unit))
            clash = existing_refs.get(ref.lower()) or []
            if any(c.unit == unit or c.lib_id != lib_id for c in clash):
                raise SchematicEditError("Reference %s is already used%s." % (
                    ref, " (give `unit` to add another unit of the same part)" if clash and clash[0].lib_id == lib_id else ""))
            node = build_symbol(project, sheet, defn, spec)
            sheet.append(node)
            sym = Symbol(sheet, node)
            existing_refs.setdefault(ref.lower(), []).append(sym)
            b = sym.box()
            if b[0] < MARGIN / 2 or b[1] < MARGIN / 2 or b[2] > w - MARGIN / 2 or b[3] > h - MARGIN / 2:
                raise SchematicEditError("%s at %s would be outside the %gx%g mm sheet." % (ref, list(sym.at), w, h))
            for other, ob in boxes:
                if b[0] < ob[2] and ob[0] < b[2] and b[1] < ob[3] and ob[1] < b[3]:
                    self.warnings.append("%s overlaps %s" % (ref, other))
            boxes.append((ref, b))
            self.added_refs.append(ref)
            self.lines.append("add %s = %s (%s)%s at (%s, %s) rot %s%s" % (
                ref, sym.prop("Value"), lib_id, (" unit %d" % unit) if len(symlibs.units(defn)) > 1 else "",
                fmt(sym.at[0]), fmt(sym.at[1]), sym.rot, (" footprint " + sym.prop("Footprint")) if sym.prop("Footprint") else ""))

        # ---- property edits of existing symbols (any sheet)
        for spec in ops.get("set") or []:
            ref = str(spec.get("ref") or "").strip()
            targets = project.by_ref(ref)
            if not targets:
                raise SchematicEditError("No symbol %s in the schematic." % ref)
            changes = []
            for key, prop_name in (("value", "Value"), ("footprint", "Footprint"), ("datasheet", "Datasheet")):
                if spec.get(key) is not None:
                    changes.append((prop_name, str(spec[key])))
            for k, v in (spec.get("fields") or {}).items():
                changes.append((str(k), str(v)))
            for s in targets:
                for name, value in changes:
                    if s.prop(name) != value:
                        self.lines.append("%s: %s '%s' -> '%s'" % (ref, name, s.prop(name), value))
                        s.set_prop(name, value)
                        s.sheet.dirty = True
                if spec.get("dnp") is not None:
                    s.set_flag("dnp", bool(spec["dnp"]))
                    s.sheet.dirty = True
                    self.lines.append("%s: DNP = %s" % (ref, bool(spec["dnp"])))

        # ---- removals
        ids = set(ops.get("remove_ids") or [])
        for ref in ops.get("remove") or []:
            targets = project.by_ref(ref)
            if not targets:
                raise SchematicEditError("No symbol %s in the schematic." % ref)
            for s in targets:
                ids.add(s.uuid)
            self.lines.append("remove symbol %s (%d unit%s)" % (ref, len(targets), "" if len(targets) == 1 else "s"))
        if ids:
            for sh in project.sheets:
                keep = []
                for c in sh.tree:
                    if isinstance(c, list) and c and c[0] != "lib_symbols" and sexpr.value(c, "uuid") in ids:
                        ids.discard(sexpr.value(c, "uuid"))
                        sh.dirty = True
                        if c[0] != "symbol":
                            self.lines.append("remove %s %s" % (c[0], str(c[1])[:40] if len(c) > 1 and isinstance(c[1], str) else ""))
                        continue
                    keep.append(c)
                sh.tree[:] = keep
            if ids:
                raise SchematicEditError("No schematic item with id: " + ", ".join(sorted(ids)))

        # ---- connections: a net label on every listed pin
        for conn in ops.get("connect") or []:
            net = str(conn.get("net") or "").strip()
            pins = conn.get("pins") or []
            if not net or not pins:
                raise SchematicEditError("Each connection needs `net` and `pins`: %r" % (conn,))
            for p in pins:
                pos, outward = self._pin(p)
                sheet.append(build_label(net, pos, outward, bool(conn.get("global"))))
            self.connect_checks.append((net, [str(p) for p in pins]))
            self.lines.append("net %s%s: %s" % (net, " (global)" if conn.get("global") else "", ", ".join(str(p) for p in pins)))

        # ---- wires, with junctions where a new end lands on other wires
        segments = [(a, b) for a, b, _u in sheet.wires()]
        junctions = {(_num(sexpr.child(j, "at")[1]), _num(sexpr.child(j, "at")[2])) for j in sexpr.children(sheet.tree, "junction")}
        new_segments = []
        for poly in ops.get("wires") or []:
            pts = [self._point(p) for p in poly]
            if len(pts) < 2:
                raise SchematicEditError("A wire needs at least two points: %r" % (poly,))
            for a, b in zip(pts, pts[1:]):
                if a != b:
                    new_segments.append((a, b))
            self.lines.append("wire " + " -> ".join(str(p) if isinstance(p, str) else "(%s, %s)" % (fmt(p[0]), fmt(p[1])) for p in poly))
        for a, b in new_segments:
            sheet.append(build_wire(a, b))
        allseg = segments + new_segments
        for a, b in new_segments:
            for end in (a, b):
                ends = sum(1 for s in allseg for e in s if e == end)
                mid = any(_on_segment(end, s[0], s[1]) for s in allseg)
                if (ends >= 3 or mid) and end not in junctions:
                    sheet.append(build_junction(end))
                    junctions.add(end)

        for p in ops.get("no_connect") or []:
            pos, _out = self._pin(p)
            sheet.append(["no_connect", ["at", fmt(pos[0]), fmt(pos[1])], ["uuid", new_uuid()]])
            self.lines.append("no-connect on %s" % p)
        for t in ops.get("texts") or []:
            at = t.get("at") or [MARGIN, MARGIN]
            sheet.append(["text", Q(str(t.get("text") or "")), ["exclude_from_sim", "no"],
                          ["at", fmt(snap(at[0])), fmt(snap(at[1])), "0"], _effects(justify="left bottom"), ["uuid", new_uuid()]])
            self.lines.append("text '%s'" % str(t.get("text") or "")[:60])

        self.touched = {s.path for s in project.sheets if s.dirty}
        if not self.lines:
            raise SchematicEditError("Nothing to change: give add_symbols, connect, wires, no_connect, set, remove or texts.")

    def describe(self):
        text = ["Schematic sheet %s (%s)" % (self.sheet.name, os.path.basename(self.sheet.path))]
        if self.project.created:
            text.append("NEW schematic file: " + ", ".join(os.path.basename(p) for p in self.project.created))
        open_ = [os.path.basename(p) for p in sorted(self.touched) if is_open_in_editor(p)]
        if open_:
            text.append("NOTE: %s is open in the Schematic Editor. Save your work there FIRST; after this edit use "
                        "File > Revert there to load the result (saving from the editor instead would overwrite it)."
                        % ", ".join(open_))
        text.append("")
        text += self.lines
        if self.warnings:
            text += ["", "Warnings: " + "; ".join(self.warnings)]
        return "\n".join(text)

    def apply(self):
        """Write, let KiCad re-save and re-read the result; roll back if KiCad rejects it."""
        files = sorted(self.touched)
        backup = make_backup(self.ref, files, created=self.project.created)
        try:
            self.project.write()
            root = self.ref.sch_path
            if root in self.touched:                 # canonical formatting; also the first sanity check
                code, out = schematic.run_cli(["sch", "upgrade", "--force", root])
                if code != 0:
                    raise SchematicEditError("KiCad could not load the edited schematic: " + out[-500:])
            nl = schematic.load(self.ref, force=True)
        except Exception as ex:
            restore_backup(backup)
            schematic._cache.clear()
            raise SchematicEditError("The edit was rolled back - %s" % ex)

        result = {"sheet": self.sheet.name, "changes": len(self.lines), "backup": os.path.basename(backup),
                  "components_total": len(nl.components)}
        if self.added_refs:
            added = {}
            for r in self.added_refs:
                c = nl.components.get(r)
                if c is None:
                    if not r.startswith("#"):
                        self.warnings.append("%s is not in the netlist KiCad exported" % r)
                    continue
                added[r] = {p["pin"]: p["net"] or "(unconnected)" for p in c.pins}
            result["added"] = added
        problems = []
        net_of = nl.net_of()
        for net, pins in self.connect_checks:
            nets = set()
            for p in pins:
                r, n = re.split(r"[.:]", p, 1)
                if r.startswith("#"):
                    continue                      # power symbols and flags are not part of the netlist
                actual = net_of.get((r, n)) or net_of.get((r.upper(), n)) or ""
                nets.add("(unconnected)" if not actual or actual.startswith("unconnected-") else actual)
            if nets and (len(nets) != 1 or "(unconnected)" in nets or next(iter(nets)).rsplit("/", 1)[-1] != net.rsplit("/", 1)[-1]):
                problems.append({"wanted": net, "pins": pins, "actual_nets": sorted(nets)})
        if problems:
            result["connection_problems"] = problems
        if self.warnings:
            result["warnings"] = self.warnings
        open_ = [os.path.basename(p) for p in files if is_open_in_editor(p)]
        if open_:
            result["reload_needed"] = ("%s is open in the Schematic Editor: use File > Revert there to see the change, "
                                       "and do not save the old version over it." % ", ".join(open_))
        return result


# ------------------------------------------------------------------ ERC

def run_erc(ref, limit=60):
    if not ref.has_schematic:
        raise SchematicEditError("No schematic found next to the board (expected %s)." % ref.sch_path)
    import tempfile
    tmp = tempfile.mkdtemp(prefix="kigad_erc_")
    try:
        report = os.path.join(tmp, "erc.json")
        code, out = schematic.run_cli(["sch", "erc", "--format", "json", "--severity-all", "--units", "mm",
                                       "-o", report, ref.sch_path], timeout=300)
        try:
            with open(report, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            raise SchematicEditError("ERC failed: " + (out[-600:] or "exit code %d" % code))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    entries = []
    coords = []
    for sh in data.get("sheets") or []:
        for v in sh.get("violations") or []:
            entries.append((sh.get("path") or "/", v))
            for it in v.get("items") or []:
                pos = it.get("pos") or {}
                coords += [abs(_num(pos.get("x"))), abs(_num(pos.get("y")))]
    # KiCad 9 / 10 write ERC positions in units of 100 mm; a real sheet never has every marker
    # within 15 mm of the corner, so a report like that is in those units.
    scale = 100.0 if coords and max(coords) < 15 else 1.0
    by_type = {}
    for _p, v in entries:
        k = "%s (%s)" % (v.get("type"), v.get("severity"))
        by_type[k] = by_type.get(k, 0) + 1
    listed = []
    for path, v in entries[:limit]:
        items = []
        for it in v.get("items") or []:
            pos = it.get("pos") or {}
            items.append("%s @ (%s, %s)" % (it.get("description"), round(_num(pos.get("x")) * scale, 2),
                                            round(_num(pos.get("y")) * scale, 2)))
        listed.append({"sheet": path, "type": v.get("type"), "severity": v.get("severity"),
                       "description": v.get("description"), "items": items})
    errors = sum(1 for _p, v in entries if v.get("severity") == "error")
    return {"summary": "%d ERC violations (%d errors, %d warnings)" % (len(entries), errors, len(entries) - errors),
            "by_type": by_type, "listed": listed}
