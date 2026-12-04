# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""The schematic side of the project, read without a schematic API.

KiCad has no scripting API for Eeschema yet, but it ships kicad-cli, which exports exactly what
"Update PCB from Schematic" consumes: the netlist (every component with value, footprint, fields
and sheet path; every net with its pins, pin names and pin types). We run it on the saved
.kicad_sch next to the board, parse the result and cache it until a schematic file changes.
kicad-cli also plots the sheets, so the model can LOOK at the schematic as well.
"""
import os
import shutil
import subprocess
import sys
import tempfile

from . import sexpr

CLI_TIMEOUT_S = 120
_cache = {}             # sch_path -> (signature, Netlist)


class SchematicError(Exception):
    pass


def kicad_cli():
    """kicad-cli lives next to the running executable (pcbnew.exe / kicad.exe / python.exe)."""
    exe = "kicad-cli.exe" if os.name == "nt" else "kicad-cli"
    for base in (os.path.dirname(sys.executable), os.path.dirname(os.path.realpath(sys.argv[0] or ""))):
        p = os.path.join(base, exe)
        if base and os.path.isfile(p):
            return p
    p = shutil.which("kicad-cli")
    if p:
        return p
    raise SchematicError("kicad-cli was not found next to KiCad's executables.")


def run_cli(args, timeout=CLI_TIMEOUT_S):
    """Run kicad-cli quietly; returns (returncode, combined output)."""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000        # CREATE_NO_WINDOW
    try:
        r = subprocess.run([kicad_cli()] + list(args), capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, **kw)
    except subprocess.TimeoutExpired:
        raise SchematicError("kicad-cli did not finish within %d s." % timeout)
    out = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
    return r.returncode, out.strip()


def _signature(ref):
    """Changes whenever any schematic file of the project is saved."""
    sig = []
    try:
        for root, dirs, files in os.walk(ref.dir):
            depth = root[len(ref.dir):].count(os.sep)
            if depth >= 3:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".") and not d.endswith(("-backups", ".pretty"))]
            for n in files:
                if n.endswith(".kicad_sch"):
                    st = os.stat(os.path.join(root, n))
                    sig.append((os.path.join(root, n), st.st_mtime_ns, st.st_size))
    except Exception:
        pass
    return tuple(sorted(sig))


# ------------------------------------------------------------------ netlist model

class Component:
    __slots__ = ("ref", "value", "footprint", "datasheet", "description", "fields", "lib", "part",
                 "sheet_names", "sheet_tstamps", "tstamp", "properties", "pins")

    @property
    def path(self):
        """KIID path the board footprint carries: sheet path + symbol UUID."""
        return (self.sheet_tstamps.rstrip("/") + "/" + self.tstamp) if self.tstamp else ""

    @property
    def dnp(self):
        return "dnp" in self.properties

    @property
    def on_board(self):
        return "exclude_from_board" not in self.properties and bool(self.footprint)

    def brief(self):
        d = {"ref": self.ref, "value": self.value, "footprint": self.footprint, "sheet": self.sheet_names}
        if self.description:
            d["description"] = self.description
        if self.dnp:
            d["dnp"] = True
        return d

    def full(self):
        d = self.brief()
        d.update({"symbol": "%s:%s" % (self.lib, self.part), "datasheet": self.datasheet,
                  "fields": self.fields, "pins": self.pins})
        flags = [k for k in ("dnp", "exclude_from_bom", "exclude_from_board") if k in self.properties]
        if flags:
            d["flags"] = flags
        return d


class Netlist:
    def __init__(self):
        self.source = ""
        self.tool = ""
        self.sheets = []            # [{number, name, tstamps, file, title, rev}]
        self.components = {}        # ref -> Component
        self.nets = []              # [{name, class, nodes: [(ref, pin, pinfunction, pintype)]}]
        self.libparts = {}          # (lib, part) -> {pins: {num: (name, type)}, fp_filters}

    def net_of(self):
        """(ref, pin) -> net name."""
        m = {}
        for n in self.nets:
            for ref, pin, _fn, _ty in n["nodes"]:
                m[(ref, pin)] = n["name"]
        return m

    def board_components(self):
        """Components that are meant to appear on the PCB (have a footprint, not excluded)."""
        return {r: c for r, c in self.components.items() if c.on_board}


def _fields(node):
    out = {}
    fs = sexpr.child(node, "fields")
    if fs:
        for f in sexpr.children(fs, "field"):
            name = sexpr.value(f, "name")
            val = ""
            for v in f[1:]:
                if isinstance(v, str):
                    val = v
            if name and val:
                out[name] = val
    return out


def parse_netlist(text):
    root = sexpr.parse(text)
    if not root or root[0] != "export":
        raise SchematicError("Unexpected netlist format.")
    nl = Netlist()
    design = sexpr.child(root, "design") or []
    nl.source = sexpr.value(design, "source")
    nl.tool = sexpr.value(design, "tool")
    for s in sexpr.children(design, "sheet"):
        tb = sexpr.child(s, "title_block") or []
        nl.sheets.append({"number": sexpr.value(s, "number"), "name": sexpr.value(s, "name"),
                          "tstamps": sexpr.value(s, "tstamps"), "file": sexpr.value(tb, "source"),
                          "title": sexpr.value(tb, "title"), "rev": sexpr.value(tb, "rev")})

    for lp in sexpr.children(sexpr.child(root, "libparts") or [], "libpart"):
        pins = {}
        for p in sexpr.children(sexpr.child(lp, "pins") or [], "pin"):
            pins[sexpr.value(p, "num")] = (sexpr.value(p, "name"), sexpr.value(p, "type"))
        filters = [f[1] for f in sexpr.children(sexpr.child(lp, "footprints") or [], "fp") if len(f) > 1]
        nl.libparts[(sexpr.value(lp, "lib"), sexpr.value(lp, "part"))] = {"pins": pins, "fp_filters": filters}

    for c in sexpr.children(sexpr.child(root, "components") or [], "comp"):
        comp = Component()
        comp.ref = sexpr.value(c, "ref")
        comp.value = sexpr.value(c, "value")
        comp.footprint = sexpr.value(c, "footprint")
        comp.datasheet = sexpr.value(c, "datasheet")
        comp.description = sexpr.value(c, "description")
        comp.fields = {k: v for k, v in _fields(c).items()
                       if k not in ("Footprint", "Datasheet", "Description")}
        src = sexpr.child(c, "libsource") or []
        comp.lib, comp.part = sexpr.value(src, "lib"), sexpr.value(src, "part")
        if not comp.description:
            comp.description = sexpr.value(src, "description")
        sp = sexpr.child(c, "sheetpath") or []
        comp.sheet_names = sexpr.value(sp, "names", "/")
        comp.sheet_tstamps = sexpr.value(sp, "tstamps", "/")
        comp.tstamp = (sexpr.value(c, "tstamps") or "").split(" ")[0]
        comp.properties = {sexpr.value(p, "name"): sexpr.value(p, "value")
                           for p in sexpr.children(c, "property")}
        comp.pins = []
        if comp.ref:
            nl.components[comp.ref] = comp

    for n in sexpr.children(sexpr.child(root, "nets") or [], "net"):
        nodes = [(sexpr.value(x, "ref"), sexpr.value(x, "pin"), sexpr.value(x, "pinfunction"),
                  sexpr.value(x, "pintype")) for x in sexpr.children(n, "node")]
        net = {"name": sexpr.value(n, "name"), "class": sexpr.value(n, "class"), "nodes": nodes}
        nl.nets.append(net)
        for ref, pin, fn, ty in nodes:
            comp = nl.components.get(ref)
            if comp is not None:
                comp.pins.append({"pin": pin, "name": fn, "type": ty, "net": net["name"]})

    # Pins that are not on any net (unconnected) still exist on the symbol: add them from the libpart.
    for comp in nl.components.values():
        lp = nl.libparts.get((comp.lib, comp.part))
        if lp:
            have = {p["pin"] for p in comp.pins}
            for num, (name, ty) in lp["pins"].items():
                if num not in have:
                    comp.pins.append({"pin": num, "name": name, "type": ty, "net": None})
        comp.pins.sort(key=lambda p: _natural(p["pin"]))
    return nl


def _natural(s):
    import re
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]


def load(ref, force=False):
    """Netlist of the schematic that belongs to the board (cached until a .kicad_sch changes)."""
    if not ref.saved:
        raise SchematicError("The board has not been saved yet, so its schematic cannot be located.")
    if not ref.has_schematic:
        raise SchematicError("No schematic found next to the board (expected %s)." % ref.sch_path)
    sig = _signature(ref)
    hit = _cache.get(ref.sch_path)
    if hit and hit[0] == sig and not force:
        return hit[1]
    fd, tmp = tempfile.mkstemp(prefix="kigad_", suffix=".net")
    os.close(fd)
    try:
        code, out = run_cli(["sch", "export", "netlist", "--format", "kicadsexpr", "-o", tmp, ref.sch_path])
        if code != 0 or not os.path.getsize(tmp):
            raise SchematicError("kicad-cli could not export the netlist: " + (out[-600:] or "exit code %d" % code))
        with open(tmp, "r", encoding="utf-8", errors="replace") as f:
            nl = parse_netlist(f.read())
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
    _cache[ref.sch_path] = (sig, nl)
    return nl


def try_load(ref):
    """(netlist, None) or (None, reason) - for callers that treat the schematic as optional."""
    try:
        return load(ref), None
    except Exception as ex:
        return None, str(ex)


# ------------------------------------------------------------------ schematic vs board

def compare(board_footprints, nl):
    """Parity report. `board_footprints` is a list of dicts {ref, value, footprint, path, pads:{num: net}}."""
    comps = nl.board_components()
    net_of = nl.net_of()
    on_board = {f["ref"]: f for f in board_footprints}
    missing = sorted((r for r in comps if r not in on_board), key=_natural)
    extra = sorted((r for r in on_board if r not in nl.components and not r.startswith(("REF**", "#"))), key=_natural)
    value_diff, fp_diff, net_diff = [], [], []
    for r, f in on_board.items():
        c = comps.get(r)
        if c is None:
            continue
        if (c.value or "") != (f.get("value") or ""):
            value_diff.append({"ref": r, "schematic": c.value, "board": f.get("value")})
        if c.footprint and c.footprint != f.get("footprint"):
            fp_diff.append({"ref": r, "schematic": c.footprint, "board": f.get("footprint")})
        for num, bnet in (f.get("pads") or {}).items():
            snet = net_of.get((r, num))
            if snet is None:
                continue                      # pad without a schematic pin (mounting pad) or unconnected pin
            if (bnet or "") != snet:
                net_diff.append({"pad": "%s.%s" % (r, num), "schematic": snet, "board": bnet or "(no net)"})
    return {
        "in_sync": not (missing or extra or value_diff or fp_diff or net_diff),
        "schematic_components": len(comps),
        "board_footprints": len(on_board),
        "missing_on_board": missing,
        "not_in_schematic": extra,
        "value_mismatch": value_diff,
        "footprint_mismatch": fp_diff,
        "net_mismatch": net_diff,
    }


# ------------------------------------------------------------------ pictures of the sheets

def export_sheet_svgs(ref, out_dir):
    """Plot every sheet to SVG; returns [(sheet label, svg path)] in sheet order."""
    if not ref.has_schematic:
        raise SchematicError("No schematic found next to the board (expected %s)." % ref.sch_path)
    code, out = run_cli(["sch", "export", "svg", "--exclude-drawing-sheet", "--no-background-color",
                         "-o", out_dir, ref.sch_path])
    files = sorted(f for f in os.listdir(out_dir) if f.lower().endswith(".svg"))
    if not files:
        raise SchematicError("kicad-cli could not plot the schematic: " + (out[-600:] or "exit code %d" % code))
    # Root sheet is "<project>.svg", sub-sheets "<project>-<sheet path>.svg".
    root = ref.name + ".svg"
    files.sort(key=lambda f: (f != root, f.lower()))
    result = []
    for f in files:
        label = "/" if f == root else "/" + f[len(ref.name) + 1:-4].replace("-", "/") + "/"
        result.append((label, os.path.join(out_dir, f)))
    return result
