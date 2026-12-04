# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""What the model sees of the board: the compact snapshot that goes into every conversation and
the detail readers behind the tools. Everything is reported in millimetres and degrees, in the
coordinate system the PCB editor shows (X to the right, Y DOWN), with standard layer names (F.Cu).

All functions take the live pcbnew BOARD and must run on the GUI thread.
"""
import json
import os
import re

import pcbnew

from . import project, schematic, sexpr

MAX_FOOTPRINT_LINES = 350       # snapshot caps; the tools page through the rest
MAX_NET_LINES = 350
MAX_PADS_PER_NET = 14
RATSNEST_MAX_PADS = 600         # nets with more pads get a cluster count only


# ------------------------------------------------------------------ units, layers, small helpers

def mm(v):
    return round(pcbnew.ToMM(int(v)), 4)


def nm(v):
    return int(round(float(v) * 1e6))


def xy(p):
    return [mm(p.x), mm(p.y)]


def vec(x, y):
    return pcbnew.VECTOR2I(nm(x), nm(y))


def natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]


def _try(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def std_layer_name(lid):
    return _try(lambda: str(pcbnew.BOARD.GetStandardLayerName(lid))) or _try(lambda: str(pcbnew.LayerName(lid))) or str(lid)


_layer_ids = {}


def layer_id(board, name):
    """Layer id from a standard name ('F.Cu', 'Edge.Cuts'), a name the user gave it, or 'top'/'bottom'."""
    if isinstance(name, int):
        return name
    key = (name or "").strip()
    if not _layer_ids:
        for lid in range(int(getattr(pcbnew, "PCB_LAYER_ID_COUNT", 128))):
            n = std_layer_name(lid)
            if n and not n.isdigit():
                _layer_ids[n.lower()] = lid
    low = key.lower()
    alias = {"top": "f.cu", "front": "f.cu", "f": "f.cu", "bottom": "b.cu", "back": "b.cu", "b": "b.cu"}
    low = alias.get(low, low)
    if low in _layer_ids:
        return _layer_ids[low]
    lid = _try(lambda: board.GetLayerID(key), -1)
    if lid is not None and lid >= 0:
        return lid
    raise ValueError("Unknown layer '%s'. Use names like F.Cu, B.Cu, In1.Cu, Edge.Cuts, F.SilkS." % name)


def copper_layers(board):
    """Enabled copper layer ids, top to bottom."""
    return list(board.GetEnabledLayers().CuStack())


def item_layers(board, item):
    """Standard names of the enabled copper layers an item is on."""
    enabled = set(copper_layers(board))
    return [std_layer_name(l) for l in item.GetLayerSet().CuStack() if l in enabled]


def uuid_of(item):
    return _try(lambda: item.m_Uuid.AsString(), "")


def bbox(box):
    return [mm(box.GetLeft()), mm(box.GetTop()), mm(box.GetRight()), mm(box.GetBottom())]


# ------------------------------------------------------------------ footprints and pads

_PAD_SHAPES = {}
_PAD_TYPES = {}


def _enum_names():
    if not _PAD_SHAPES:
        for n in ("CIRCLE", "RECT", "RECTANGLE", "OVAL", "TRAPEZOID", "ROUNDRECT", "CHAMFERED_RECT", "CUSTOM"):
            v = getattr(pcbnew, "PAD_SHAPE_" + n, None)
            if v is not None:
                _PAD_SHAPES[v] = n.lower().replace("rectangle", "rect")
        for n, label in (("PTH", "tht"), ("SMD", "smd"), ("CONN", "edge-connector"), ("NPTH", "npth")):
            v = getattr(pcbnew, "PAD_ATTRIB_" + n, None)
            if v is not None:
                _PAD_TYPES[v] = label


def fp_side(fp):
    return "B" if fp.IsFlipped() else "F"


def fp_id(fp):
    return _try(lambda: fp.GetFPID().GetUniStringLibId()) or _try(lambda: fp.GetFPIDAsString(), "")


def fp_body_box(fp):
    """Courtyard bounding box (falls back to the body without texts) as a BOX2I."""
    for layer in ((pcbnew.B_CrtYd, pcbnew.F_CrtYd) if fp.IsFlipped() else (pcbnew.F_CrtYd, pcbnew.B_CrtYd)):
        poly = _try(lambda: fp.GetCourtyard(layer))
        if poly is not None and _try(lambda: poly.OutlineCount(), 0) > 0:
            b = poly.BBox()
            if b.GetWidth() > 0 and b.GetHeight() > 0:
                return b
    b = _try(lambda: fp.GetBoundingBox(False))
    if b is None:
        b = _try(lambda: fp.GetBoundingBox(False, False))
    if b is None:
        b = fp.GetBoundingBox()
    return b


def fp_kind(fp):
    a = _try(lambda: fp.GetAttributes(), 0) or 0
    if a & getattr(pcbnew, "FP_SMD", 2):
        return "smd"
    if a & getattr(pcbnew, "FP_THROUGH_HOLE", 1):
        return "tht"
    return "other"


def fp_brief(fp):
    b = fp_body_box(fp)
    d = {"ref": fp.GetReference(), "value": fp.GetValue(), "footprint": fp_id(fp), "side": fp_side(fp),
         "pos": xy(fp.GetPosition()), "rot": round(fp.GetOrientationDegrees(), 2),
         "size": [mm(b.GetWidth()), mm(b.GetHeight())], "pads": _try(lambda: fp.GetPadCount(), 0),
         "sheet": _try(lambda: fp.GetSheetname(), "") or ""}
    if fp.IsLocked():
        d["locked"] = True
    if _try(lambda: fp.IsDNP(), False):
        d["dnp"] = True
    return d


def pad_info(board, pad):
    _enum_names()
    size = _try(lambda: pad.GetSize(pcbnew.F_Cu)) or _try(lambda: pad.GetSize())
    shape = _try(lambda: pad.GetShape(pcbnew.F_Cu))
    if shape is None:
        shape = _try(lambda: pad.GetShape())
    d = {"pad": pad.GetNumber(), "net": pad.GetNetname() or None, "pos": xy(pad.GetPosition()),
         "type": _PAD_TYPES.get(_try(lambda: pad.GetAttribute()), "?"),
         "shape": _PAD_SHAPES.get(shape, "?")}
    if size is not None:
        d["size"] = [mm(size.x), mm(size.y)]
    fn = _try(lambda: pad.GetPinFunction(), "")
    if fn and fn != pad.GetNumber():
        d["pin_name"] = fn
    ty = _try(lambda: pad.GetPinType(), "")
    if ty:
        d["pin_type"] = ty
    drill = _try(lambda: pad.GetDrillSize())
    if drill is not None and drill.x > 0:
        d["drill"] = mm(drill.x) if drill.x == drill.y else [mm(drill.x), mm(drill.y)]
    d["layers"] = item_layers(board, pad)
    rot = _try(lambda: pad.GetOrientationDegrees(), 0)
    if rot:
        d["rot"] = round(rot, 2)
    return d


def fp_full(board, fp):
    d = fp_brief(fp)
    d["bbox"] = bbox(fp_body_box(fp))
    d["kind"] = fp_kind(fp)
    d["description"] = _try(lambda: fp.GetLibDescription(), "") or ""
    d["schematic_path"] = _try(lambda: fp.GetPath().AsString(), "")
    d["sheet_file"] = _try(lambda: fp.GetSheetfile(), "") or ""
    fields = {}
    for f in _try(lambda: list(fp.GetFields()), []) or []:
        name, text = _try(lambda: f.GetName(), ""), _try(lambda: f.GetText(), "")
        if name and text and name not in ("Reference", "Value"):
            fields[name] = text
    d["fields"] = fields
    flags = []
    for label, fn in (("exclude_from_bom", "IsExcludedFromBOM"), ("exclude_from_pos_files", "IsExcludedFromPosFiles"),
                      ("board_only", "IsBoardOnly")):
        if _try(lambda: getattr(fp, fn)(), False):
            flags.append(label)
    if flags:
        d["flags"] = flags
    d["pads"] = [pad_info(board, p) for p in sorted(fp.Pads(), key=lambda p: natural(p.GetNumber()))]
    return d


def find_footprint(board, ref):
    ref = (ref or "").strip()
    fp = board.FindFootprintByReference(ref)
    if fp is None:
        low = ref.lower()
        for f in board.GetFootprints():
            if f.GetReference().lower() == low:
                return f
        raise ValueError("No footprint with reference '%s' on the board." % ref)
    return fp


def find_pad(board, spec):
    """'U1.5' / 'U1-5' / 'U1:5' -> PAD."""
    m = re.match(r"^\s*([^.:\s]+)\s*[.:]\s*(\S+)\s*$", spec or "") or re.match(r"^\s*(.+)-(\w+)\s*$", spec or "")
    if not m:
        raise ValueError("Pad must be written as REF.PAD (e.g. U1.5), got '%s'." % spec)
    fp = find_footprint(board, m.group(1))
    for p in fp.Pads():
        if p.GetNumber() == m.group(2):
            return p
    raise ValueError("Footprint %s has no pad '%s'." % (fp.GetReference(), m.group(2)))


def footprints_sorted(board):
    return sorted(board.GetFootprints(), key=lambda f: natural(f.GetReference()))


def board_parity_input(board):
    """Footprints in the shape schematic.compare() wants."""
    out = []
    for fp in board.GetFootprints():
        if _try(lambda: fp.IsBoardOnly(), False):
            continue
        out.append({"ref": fp.GetReference(), "value": fp.GetValue(), "footprint": fp_id(fp),
                    "pads": {p.GetNumber(): p.GetNetname() for p in fp.Pads() if p.GetNumber()}})
    return out


def courtyard_overlaps(board, refs=None, limit=60):
    """Pairs of footprints on the same side whose courtyard boxes intersect, and footprints that
    stick out of the board outline. Box test only - a cheap sanity check, not DRC."""
    fps = list(board.GetFootprints())
    boxes = [(f, fp_body_box(f), f.IsFlipped()) for f in fps]
    only = set(refs) if refs else None
    pairs = []
    for i in range(len(boxes)):
        fa, ba, sa = boxes[i]
        for j in range(i + 1, len(boxes)):
            fb, bb, sb = boxes[j]
            if sa != sb:
                continue
            if only is not None and fa.GetReference() not in only and fb.GetReference() not in only:
                continue
            if ba.GetLeft() < bb.GetRight() and bb.GetLeft() < ba.GetRight() and \
                    ba.GetTop() < bb.GetBottom() and bb.GetTop() < ba.GetBottom():
                pairs.append([fa.GetReference(), fb.GetReference()])
                if len(pairs) >= limit:
                    break
        if len(pairs) >= limit:
            break
    outside = []
    edge = _try(lambda: board.GetBoardEdgesBoundingBox())
    if edge is not None and edge.GetWidth() > 0 and edge.GetHeight() > 0:
        for f, b, _s in boxes:
            if only is not None and f.GetReference() not in only:
                continue
            if b.GetLeft() < edge.GetLeft() or b.GetRight() > edge.GetRight() or \
                    b.GetTop() < edge.GetTop() or b.GetBottom() > edge.GetBottom():
                outside.append(f.GetReference())
    return {"overlapping_pairs": pairs, "outside_board_outline": sorted(outside, key=natural)}


# ------------------------------------------------------------------ nets, connectivity

def net_pads(board):
    """{net name: [PAD, ...]} for every net that has pads."""
    out = {}
    for p in board.GetPads():
        n = p.GetNetname()
        if n:
            out.setdefault(n, []).append(p)
    return out


def pad_label(pad):
    fp = pad.GetParentFootprint()
    return "%s.%s" % (fp.GetReference() if fp else "?", pad.GetNumber())


def net_class_name(net):
    return _try(lambda: net.GetNetClassName(), "") or "Default"


def clusters(board, pads):
    """Split the pads of one net into groups that are already connected by copper."""
    conn = board.GetConnectivity()
    seen = {}
    groups = []
    for p in pads:
        k = uuid_of(p)
        if k in seen:
            continue
        idx = len(groups)
        seen[k] = idx
        members = [p]
        for it in _try(lambda: conn.GetConnectedItems(p, 0), []) or []:
            if _try(lambda: it.GetClass(), "") != "PAD":
                continue
            kk = uuid_of(it)
            if kk not in seen:
                seen[kk] = idx
                members.append(it)
        groups.append(members)
    return groups


def _dist(a, b):
    pa, pb = a.GetPosition(), b.GetPosition()
    return ((pa.x - pb.x) ** 2 + (pa.y - pb.y) ** 2) ** 0.5


def mst_edges(groups):
    """Minimum spanning tree over groups of pads: [(group index a, group index b, pad a, pad b, distance nm)]."""
    n = len(groups)
    if n <= 1:
        return []
    in_tree = {0}
    owner = {0: 0}
    edges = []
    best = {}                       # group -> (dist, pad in tree, pad in group, tree group index)

    def relax(src):
        for j in range(n):
            if j in in_tree:
                continue
            for a in groups[src]:
                for b in groups[j]:
                    d = _dist(a, b)
                    if j not in best or d < best[j][0]:
                        best[j] = (d, a, b, src)

    relax(0)
    while len(in_tree) < n:
        j = min((k for k in best if k not in in_tree), key=lambda k: best[k][0])
        d, a, b, src = best[j]
        edges.append((src, j, a, b, d))
        in_tree.add(j)
        relax(j)
    return edges


def unrouted_edges(board, pads):
    """Missing connections of one net: a minimum spanning tree over its copper islands.
    Returns (island count, [(pad a, pad b, distance mm)]) - the list is None for huge nets."""
    groups = clusters(board, pads)
    n = len(groups)
    if n <= 1:
        return n, []
    if len(pads) > RATSNEST_MAX_PADS:
        return n, None
    return n, [(a, b, mm(d)) for _i, _j, a, b, d in mst_edges(groups)]


def unrouted_count(board):
    return _try(lambda: board.GetConnectivity().GetUnconnectedCount(True), None)


def track_stats(board, netcode):
    """Routed copper of one net: length per layer, segment and via counts."""
    length = {}
    segs = vias = 0
    for t in board.TracksInNet(netcode):
        if t.GetClass() == "PCB_VIA":
            vias += 1
            continue
        segs += 1
        name = std_layer_name(t.GetLayer())
        length[name] = length.get(name, 0) + t.GetLength()
    return {"segments": segs, "vias": vias, "length_mm": {k: mm(v) for k, v in length.items()}}


def net_detail(board, name):
    net = board.FindNet(name)
    if net is None or net.GetNetCode() <= 0:
        low = (name or "").lower()
        cands = [n for n in net_pads(board) if low in n.lower()]
        raise ValueError("No net named '%s'.%s" % (name, (" Similar: " + ", ".join(sorted(cands)[:12])) if cands else ""))
    pads = [p for p in board.GetPads() if p.GetNetCode() == net.GetNetCode()]
    d = {"net": net.GetNetname(), "class": net_class_name(net),
         "pads": [dict(pad=pad_label(p), pos=xy(p.GetPosition()), layers=item_layers(board, p),
                       **({"pin_name": p.GetPinFunction()} if _try(lambda: p.GetPinFunction(), "") else {}))
                  for p in sorted(pads, key=lambda p: natural(pad_label(p)))]}
    d.update(track_stats(board, net.GetNetCode()))
    d["zones"] = [z["name"] or z["layers"] for z in zones(board) if z.get("net") == net.GetNetname()]
    islands, edges = unrouted_edges(board, pads)
    d["copper_islands"] = islands
    if edges is None:
        d["unrouted"] = "%d islands (too many pads to list connections)" % islands
    else:
        d["unrouted"] = [{"from": pad_label(a), "to": pad_label(b), "distance": dist} for a, b, dist in edges]
    return d


def all_unrouted(board, net_filter=None, limit=200):
    out = []
    total = 0
    low = (net_filter or "").lower()
    for name, pads in sorted(net_pads(board).items(), key=lambda kv: natural(kv[0])):
        if low and low not in name.lower():
            continue
        if len(pads) < 2:
            continue
        islands, edges = unrouted_edges(board, pads)
        if islands <= 1:
            continue
        if edges is None:
            total += islands - 1
            if len(out) < limit:
                out.append({"net": name, "note": "%d copper islands, %d pads" % (islands, len(pads))})
            continue
        for a, b, dist in edges:
            total += 1
            if len(out) < limit:
                out.append({"net": name, "from": pad_label(a), "from_pos": xy(a.GetPosition()),
                            "to": pad_label(b), "to_pos": xy(b.GetPosition()), "distance": dist})
    return {"unrouted_connections": total, "listed": len(out), "connections": out}


# ------------------------------------------------------------------ tracks, zones, graphics

def track_info(t):
    if t.GetClass() == "PCB_VIA":
        d = {"type": "via", "net": t.GetNetname(), "pos": xy(t.GetPosition()),
             "size": mm(_try(lambda: t.GetWidth(pcbnew.F_Cu)) or _try(lambda: t.GetWidth(), 0)),
             "drill": mm(_try(lambda: t.GetDrillValue(), 0) or 0),
             "layers": [std_layer_name(t.TopLayer()), std_layer_name(t.BottomLayer())]}
    else:
        d = {"type": "arc" if t.GetClass() == "PCB_ARC" else "track", "net": t.GetNetname(),
             "layer": std_layer_name(t.GetLayer()), "start": xy(t.GetStart()), "end": xy(t.GetEnd()),
             "width": mm(t.GetWidth())}
        if t.GetClass() == "PCB_ARC":
            d["mid"] = xy(t.GetMid())
    if t.IsLocked():
        d["locked"] = True
    d["id"] = uuid_of(t)
    return d


def in_box(p, box):
    """box = [x1, y1, x2, y2] in mm (any corner order)."""
    x, y = mm(p.x), mm(p.y)
    return min(box[0], box[2]) <= x <= max(box[0], box[2]) and min(box[1], box[3]) <= y <= max(box[1], box[3])


def zone_layers(board, z):
    enabled = set(_try(lambda: list(board.GetEnabledLayers().Seq()), []) or [])
    ids = _try(lambda: list(z.GetLayerSet().Seq()), []) or [z.GetLayer()]
    return [std_layer_name(l) for l in ids if not enabled or l in enabled]


def zones(board):
    out = []
    for z in board.Zones():
        rule = _try(lambda: z.GetIsRuleArea(), False)
        d = {"name": _try(lambda: z.GetZoneName(), "") or "", "layers": zone_layers(board, z),
             "bbox": bbox(z.GetBoundingBox()), "corners": _try(lambda: z.GetNumCorners(), None),
             "id": uuid_of(z)}
        if rule:
            d["keepout"] = [k for k, fn in (("tracks", "GetDoNotAllowTracks"), ("vias", "GetDoNotAllowVias"),
                                            ("pads", "GetDoNotAllowPads"), ("copper_pour", "GetDoNotAllowZoneFills"),
                                            ("footprints", "GetDoNotAllowFootprints"))
                            if _try(lambda: getattr(z, fn)(), False)]
        else:
            d.update({"net": z.GetNetname(), "priority": _try(lambda: z.GetAssignedPriority(), 0),
                      "filled": bool(_try(lambda: z.IsFilled(), False)),
                      "clearance": mm(_try(lambda: z.GetLocalClearance(), 0) or 0),
                      "min_width": mm(_try(lambda: z.GetMinThickness(), 0) or 0)})
        out.append(d)
    return out


_SHAPES = {}


def shape_info(d):
    """One graphic item (PCB_SHAPE / PCB_TEXT ...) as a dict."""
    if not _SHAPES:
        for n in ("SEGMENT", "RECT", "RECTANGLE", "ARC", "CIRCLE", "POLY", "BEZIER"):
            v = getattr(pcbnew, "SHAPE_T_" + n, None)
            if v is not None:
                _SHAPES[v] = n.lower().replace("rectangle", "rect")
    cls = d.GetClass()
    out = {"class": cls, "layer": std_layer_name(d.GetLayer()), "id": uuid_of(d)}
    if cls == "PCB_SHAPE":
        kind = _SHAPES.get(_try(lambda: d.GetShape()), "?")
        out["shape"] = kind
        if kind == "circle":
            out["center"] = xy(d.GetCenter())
            out["radius"] = mm(d.GetRadius())
        elif kind == "poly":
            pts = _try(lambda: [xy(p) for p in d.GetPolyShape().Outline(0).CPoints()])
            if pts is None:
                o = _try(lambda: d.GetPolyShape().Outline(0))
                pts = [xy(o.CPoint(i)) for i in range(o.PointCount())] if o is not None else []
            out["points"] = pts
        else:
            out["start"] = xy(d.GetStart())
            out["end"] = xy(d.GetEnd())
            if kind == "arc":
                out["mid"] = _try(lambda: xy(d.GetArcMid()))
        out["width"] = mm(_try(lambda: d.GetWidth(), 0) or 0)
    elif "TEXT" in cls:
        out["text"] = _try(lambda: d.GetText(), "")
        out["pos"] = xy(d.GetPosition())
    else:
        out["bbox"] = bbox(d.GetBoundingBox())
    return out


def edge_summary(board):
    edges = [d for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
    if not edges:
        return None
    b = board.GetBoardEdgesBoundingBox()
    return {"items": len(edges), "bbox": bbox(b), "width": mm(b.GetWidth()), "height": mm(b.GetHeight())}


# ------------------------------------------------------------------ rules, stackup, project file

_RULES = (("min_clearance", "m_MinClearance"), ("min_track_width", "m_TrackMinWidth"),
          ("min_via_diameter", "m_ViasMinSize"), ("min_via_annular_width", "m_ViasMinAnnularWidth"),
          ("min_through_hole", "m_MinThroughDrill"), ("hole_clearance", "m_HoleClearance"),
          ("hole_to_hole", "m_HoleToHoleMin"), ("copper_to_edge_clearance", "m_CopperEdgeClearance"),
          ("min_microvia_diameter", "m_MicroViasMinSize"), ("min_microvia_drill", "m_MicroViasMinDrill"),
          ("silk_clearance", "m_SilkClearance"), ("solder_mask_expansion", "m_SolderMaskExpansion"))


def netclass_info(nc):
    d = {"name": _try(lambda: str(nc.GetName()), "?")}
    for key, fn in (("clearance", "GetClearance"), ("track_width", "GetTrackWidth"),
                    ("via_diameter", "GetViaDiameter"), ("via_drill", "GetViaDrill"),
                    ("diff_pair_width", "GetDiffPairWidth"), ("diff_pair_gap", "GetDiffPairGap")):
        v = _try(lambda: getattr(nc, fn)())
        if isinstance(v, int) and v > 0:
            d[key] = mm(v)
    return d


def netclasses(board):
    """{name: info}; 'Default' always first."""
    out = {}
    ns = _try(lambda: board.GetDesignSettings().m_NetSettings)
    if ns is None:
        return out
    dflt = _try(lambda: ns.GetDefaultNetclass())
    if dflt is not None:
        out["Default"] = netclass_info(dflt)
    for name, nc in (_try(lambda: list(ns.GetNetclasses().items()), []) or []):
        out[str(name)] = netclass_info(nc)
    return out


def netclass_for(board, net_name):
    """Effective track/via sizes of a net (falls back to the Default class)."""
    ncs = netclasses(board)
    net = board.FindNet(net_name) if net_name else None
    name = net_class_name(net) if net is not None else "Default"
    d = dict(ncs.get("Default") or {})
    for part in name.split(","):                  # composite classes are comma-joined
        d.update({k: v for k, v in (ncs.get(part.strip()) or {}).items() if k != "name"})
    d["name"] = name
    return d


def stackup(ref):
    """Stackup section of the saved board file (the scripting API does not expose it)."""
    if not ref.saved or not os.path.isfile(ref.path):
        return None
    try:
        with open(ref.path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(200000)
        node = sexpr.parse(sexpr.extract(head, "stackup") or "")
    except Exception:
        return None
    if not node:
        return None
    layers = []
    for l in sexpr.children(node, "layer"):
        ty = sexpr.value(l, "type")
        if ty not in ("copper", "core", "prepreg"):
            continue
        d = {"layer": l[1] if len(l) > 1 and isinstance(l[1], str) else "", "type": ty}
        for k in ("thickness", "material", "epsilon_r", "loss_tangent"):
            v = sexpr.value(l, k)
            if v:
                d[k] = _try(lambda: float(v), v)
        layers.append(d)
    return layers or None


def project_settings(ref):
    """Saved net-class patterns and DRC severities from the .kicad_pro (as of the last save)."""
    try:
        with open(ref.pro_path, "r", encoding="utf-8") as f:
            pro = json.load(f)
    except Exception:
        return {}
    out = {}
    ns = pro.get("net_settings") or {}
    pats = [{"pattern": p.get("pattern"), "netclass": p.get("netclass")} for p in ns.get("netclass_patterns") or []]
    if pats:
        out["netclass_patterns"] = pats
    return out


def design_rules(board, ref):
    ds = board.GetDesignSettings()
    rules = {}
    for key, attr in _RULES:
        v = _try(lambda: getattr(ds, attr))
        if isinstance(v, int):
            rules[key] = mm(v)
    d = {"units": "mm", "constraints": rules, "netclasses": list(netclasses(board).values()),
         "copper_layers": [std_layer_name(l) for l in copper_layers(board)],
         "board_thickness": mm(_try(lambda: ds.GetBoardThickness(), 0) or 0),
         "predefined_track_widths": [w for w in (_try(lambda: [mm(w) for w in ds.m_TrackWidthList], []) or []) if w > 0],
         "predefined_vias": [v for v in (_try(lambda: [{"diameter": mm(v.m_Diameter), "drill": mm(v.m_Drill)}
                                                       for v in ds.m_ViasDimensionsList], []) or []) if v["diameter"] > 0]}
    d.update(project_settings(ref))
    st = stackup(ref)
    if st:
        d["stackup"] = st
    try:
        if os.path.isfile(ref.dru_path):
            with open(ref.dru_path, "r", encoding="utf-8", errors="replace") as f:
                d["custom_rules_file"] = f.read()[:6000]
    except Exception:
        pass
    return d


# ------------------------------------------------------------------ selection

def describe_item(board, it):
    cls = _try(lambda: it.GetClass(), "?")
    if cls == "FOOTPRINT":
        return dict(fp_brief(it), type="footprint")
    if cls == "PAD":
        return dict(pad_info(board, it), type="pad", pad=pad_label(it))
    if cls in ("PCB_TRACK", "PCB_ARC", "PCB_VIA"):
        return track_info(it)
    if cls == "ZONE":
        return {"type": "zone", "net": it.GetNetname(), "layers": zone_layers(board, it), "id": uuid_of(it)}
    return dict(shape_info(it), type="graphic")


def selection(board):
    items = _try(lambda: list(pcbnew.GetCurrentSelection()), []) or []
    out = []
    for it in items[:200]:
        d = _try(lambda: describe_item(board, _try(lambda: it.Cast(), it) or it))
        if d:
            out.append(d)
    return {"count": len(items), "items": out}


# ------------------------------------------------------------------ the snapshot

def title_block(board):
    tb = board.GetTitleBlock()
    d = {}
    for key, fn in (("title", "GetTitle"), ("revision", "GetRevision"), ("date", "GetDate"), ("company", "GetCompany")):
        v = _try(lambda: getattr(tb, fn)(), "")
        if v:
            d[key] = v
    return d


def counts(board):
    fps = list(board.GetFootprints())
    tracks = list(board.GetTracks())
    vias = sum(1 for t in tracks if t.GetClass() == "PCB_VIA")
    return {"footprints": len(fps), "front": sum(1 for f in fps if not f.IsFlipped()),
            "back": sum(1 for f in fps if f.IsFlipped()), "track_segments": len(tracks) - vias, "vias": vias,
            "zones": len(list(board.Zones())), "nets": len(net_pads(board)),
            "unrouted": unrouted_count(board)}


def context_text(board):
    """Compact, line-oriented snapshot of the board (and of its schematic, when there is one)."""
    ref = project.of(board)
    L = []
    add = L.append
    add("Board file: %s" % (ref.path or "(not saved yet)"))
    add("KiCad %s. All coordinates/sizes are millimetres in the editor's page coordinates: X grows to the RIGHT, "
        "Y grows DOWN. Rotation in degrees, counter-clockwise positive. Side F = front/top, B = back/bottom." % pcbnew.Version())
    tb = title_block(board)
    if tb:
        add("Title block: " + ", ".join("%s=%s" % kv for kv in tb.items()))

    cu = copper_layers(board)
    names = []
    for l in cu:
        std, user = std_layer_name(l), board.GetLayerName(l)
        names.append(std if std == user else "%s (named '%s')" % (std, user))
    add("Copper layers (%d): %s. Board thickness %s." % (len(cu), ", ".join(names),
                                                         mm(_try(lambda: board.GetDesignSettings().GetBoardThickness(), 0) or 0)))
    edge = edge_summary(board)
    if edge:
        add("Board outline (Edge.Cuts): bounding box x %s..%s, y %s..%s = %s x %s mm (%d edge items)."
            % (edge["bbox"][0], edge["bbox"][2], edge["bbox"][1], edge["bbox"][3], edge["width"], edge["height"], edge["items"]))
    else:
        add("Board outline: NONE - nothing is drawn on Edge.Cuts yet.")

    c = counts(board)
    add("Contents: %d footprints (%d front, %d back), %d track segments, %d vias, %d zones, %d nets with pads; "
        "unrouted connections: %s." % (c["footprints"], c["front"], c["back"], c["track_segments"], c["vias"],
                                       c["zones"], c["nets"], "?" if c["unrouted"] is None else c["unrouted"]))

    rules = design_rules(board, ref)
    add("Design constraints: " + ", ".join("%s %s" % (k.replace("_", " "), v) for k, v in rules["constraints"].items()
                                           if k in ("min_clearance", "min_track_width", "min_via_diameter",
                                                    "min_through_hole", "hole_clearance", "copper_to_edge_clearance")))
    for nc in rules["netclasses"]:
        add("Net class %s: %s" % (nc["name"], ", ".join("%s %s" % (k.replace("_", " "), v)
                                                         for k, v in nc.items() if k != "name")))

    # ---- schematic
    nl, why = (None, "board not saved") if not ref.saved else schematic.try_load(ref)
    if nl is None:
        add("Schematic: not available (%s). The footprints and nets below come from the board only." % why)
    else:
        add("Schematic: %s - %d sheets, %d components, %d nets."
            % (os.path.basename(ref.sch_path), len(nl.sheets), len(nl.components), len(nl.nets)))
        for s in nl.sheets:
            n = sum(1 for comp in nl.components.values() if comp.sheet_names == s["name"])
            add("  sheet %s  file %s  %d components%s" % (s["name"], s["file"], n,
                                                           ("  title: " + s["title"]) if s["title"] else ""))
        par = schematic.compare(board_parity_input(board), nl)
        if par["in_sync"]:
            add("Schematic/board parity: IN SYNC (every schematic component is on the board with matching nets).")
        else:
            bits = []
            for key, label in (("missing_on_board", "missing on board"), ("not_in_schematic", "on board but not in schematic"),
                               ("footprint_mismatch", "footprint differs"), ("value_mismatch", "value differs"),
                               ("net_mismatch", "pad nets differ")):
                v = par[key]
                if v:
                    shown = v[:25] if isinstance(v[0], str) else [x.get("ref") or x.get("pad") for x in v[:25]]
                    bits.append("%s: %d (%s%s)" % (label, len(v), ", ".join(shown), ", ..." if len(v) > 25 else ""))
            add("Schematic/board parity: OUT OF SYNC - " + "; ".join(bits) +
                ". (compare_with_schematic gives detail; sync_from_schematic fixes it.)")

    # ---- footprints
    fps = footprints_sorted(board)
    add("")
    add("# Footprints (ref | value | footprint | side | x,y | rot | courtyard w x h | pads | sheet)")
    for fp in fps[:MAX_FOOTPRINT_LINES]:
        b = fp_brief(fp)
        add("%s | %s | %s | %s | %s,%s | %s | %sx%s | %d | %s%s" % (
            b["ref"], b["value"], b["footprint"], b["side"], b["pos"][0], b["pos"][1], b["rot"],
            b["size"][0], b["size"][1], b["pads"], b["sheet"] or "-",
            (" | locked" if b.get("locked") else "") + (" | DNP" if b.get("dnp") else "")))
    if len(fps) > MAX_FOOTPRINT_LINES:
        add("... %d more footprints - use list_footprints." % (len(fps) - MAX_FOOTPRINT_LINES))
    if not fps:
        add("(no footprints on the board yet)")

    # ---- nets
    nets = sorted(net_pads(board).items(), key=lambda kv: (-len(kv[1]), natural(kv[0])))
    add("")
    add("# Nets (name | class | pads) - most connected first")
    for name, pads in nets[:MAX_NET_LINES]:
        labels = sorted((pad_label(p) for p in pads), key=natural)
        more = len(labels) - MAX_PADS_PER_NET
        net = pads[0].GetNet()
        add("%s | %s | %s%s" % (name, net_class_name(net), " ".join(labels[:MAX_PADS_PER_NET]),
                                (" ... +%d more" % more) if more > 0 else ""))
    if len(nets) > MAX_NET_LINES:
        add("... %d more nets - use list_nets." % (len(nets) - MAX_NET_LINES))
    if not nets:
        add("(no nets on the board yet)")

    zs = zones(board)
    if zs:
        add("")
        add("# Zones")
        for z in zs:
            if "keepout" in z:
                add("rule area '%s' on %s, keeps out: %s, bbox %s" % (z["name"], ",".join(z["layers"]),
                                                                       ",".join(z["keepout"]) or "-", z["bbox"]))
            else:
                add("copper zone net %s on %s, priority %s, %s, bbox %s" % (
                    z["net"] or "(none)", ",".join(z["layers"]), z["priority"],
                    "filled" if z["filled"] else "NOT filled", z["bbox"]))

    sel = selection(board)
    if sel["count"]:
        add("")
        add("# Selected in the editor (%d items)" % sel["count"])
        for it in sel["items"][:30]:
            add(json.dumps(it, ensure_ascii=False, default=str))
    return "\n".join(L)
