# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Draws the board to a PNG for the model to look at.

A KiCad plot is made for fabrication; this picture is made for reasoning about a layout: copper
layers in distinct colours, footprint outlines with reference labels, pad numbers when zoomed in,
the ratsnest of what is still unrouted, and a millimetre scale along the edges so positions in
the image can be read back as board coordinates. Works on any region and needs no GUI.
"""
import io
import math

import pcbnew

from . import context

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:               # Pillow ships with KiCad; without it the tool reports a clear error
    Image = None

SS = 2                          # supersampling factor (drawn at SS x, then scaled down)
MARGIN = 34                     # px around the drawing for the mm scale
BG = (16, 22, 30)
COLORS = {"F.Cu": (214, 60, 60), "B.Cu": (70, 130, 220), "In1.Cu": (90, 190, 90), "In2.Cu": (220, 160, 50),
          "In3.Cu": (190, 90, 200), "In4.Cu": (70, 200, 200)}
INNER = (150, 150, 110)
EDGE = (240, 220, 70)
SILK_F, SILK_B = (200, 200, 200), (140, 120, 170)
PAD_THT = (214, 180, 70)
VIA = (190, 190, 190)
RATS = (255, 255, 255)
LABEL = (255, 255, 255)
HILITE = (255, 240, 90)


def _font(size):
    for name in ("arial.ttf", "DejaVuSans.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def _color(layer_name):
    return COLORS.get(layer_name, INNER)


def _dim(c, f=0.35):
    return tuple(int(BG[i] + (c[i] - BG[i]) * f) for i in range(3))


def _chain_points(chain):
    pts = context._try(lambda: [(p.x, p.y) for p in chain.CPoints()])
    if pts is None:
        pts = [(chain.CPoint(i).x, chain.CPoint(i).y) for i in range(chain.PointCount())]
    return pts


def _arc_points(s, m, e, steps=24):
    """Polyline through start/mid/end of a circular arc (nm tuples)."""
    ax, ay, bx, by, cx, cy = s[0], s[1], m[0], m[1], e[0], e[1]
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-6:
        return [s, e]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    a0, a1, a2 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))
    two_pi = 2 * math.pi
    sweep = (a2 - a0) % two_pi
    if (a1 - a0) % two_pi > sweep:              # mid point lies on the other way round
        sweep -= two_pi
    return [(ux + r * math.cos(a0 + sweep * i / steps), uy + r * math.sin(a0 + sweep * i / steps))
            for i in range(steps + 1)]


class _View:
    def __init__(self, box_nm, width_px):
        x1, y1, x2, y2 = box_nm
        w, h = max(x2 - x1, 1), max(y2 - y1, 1)
        inner = max(width_px - 2 * MARGIN, 100)
        self.scale = inner * SS / float(w)                     # supersampled px per nm
        self.x0, self.y0 = x1, y1
        self.box = box_nm
        self.w = int(inner * SS + 2 * MARGIN * SS)
        self.h = int(h * self.scale + 2 * MARGIN * SS)
        self.px_per_mm = self.scale * 1e6 / SS                 # final px per mm

    def pt(self, x, y):
        return ((x - self.x0) * self.scale + MARGIN * SS, (y - self.y0) * self.scale + MARGIN * SS)

    def pts(self, points):
        return [self.pt(x, y) for x, y in points]

    def length(self, v):
        return v * self.scale

    def visible(self, b):
        x1, y1, x2, y2 = self.box
        return not (b.GetRight() < x1 or b.GetLeft() > x2 or b.GetBottom() < y1 or b.GetTop() > y2)


def _line(draw, view, pts, width_nm, color, min_px=1):
    w = max(int(round(view.length(width_nm))), min_px * SS // 2 if min_px else 1, 1)
    p = view.pts(pts)
    draw.line(p, fill=color, width=w, joint="curve")
    if w >= 4:                                              # round caps
        r = w / 2.0
        for x, y in (p[0], p[-1]):
            draw.ellipse((x - r, y - r, x + r, y + r), fill=color)


def _shape(draw, view, d, color, min_px=1):
    """Draw one PCB_SHAPE (segment / rect / circle / arc / polygon)."""
    info = context._try(lambda: context.shape_info(d))
    if not info or info.get("class") != "PCB_SHAPE":
        return
    width = context._try(lambda: d.GetWidth(), 0) or 0
    kind = info.get("shape")
    try:
        if kind == "circle":
            c, r = d.GetCenter(), d.GetRadius()
            x, y = view.pt(c.x, c.y)
            rr = view.length(r)
            draw.ellipse((x - rr, y - rr, x + rr, y + rr), outline=color,
                         width=max(int(view.length(width)), min_px * SS // 2, 1))
        elif kind == "rect":
            s, e = d.GetStart(), d.GetEnd()
            _line(draw, view, [(s.x, s.y), (e.x, s.y), (e.x, e.y), (s.x, e.y), (s.x, s.y)], width, color, min_px)
        elif kind == "arc":
            s, m, e = d.GetStart(), d.GetArcMid(), d.GetEnd()
            _line(draw, view, _arc_points((s.x, s.y), (m.x, m.y), (e.x, e.y)), width, color, min_px)
        elif kind == "poly":
            pts = [(context.nm(p[0]), context.nm(p[1])) for p in info.get("points") or []]
            if len(pts) >= 2:
                _line(draw, view, pts + [pts[0]], width, color, min_px)
        else:
            s, e = d.GetStart(), d.GetEnd()
            _line(draw, view, [(s.x, s.y), (e.x, e.y)], width, color, min_px)
    except Exception:
        pass


def _poly_mask(view, polyset):
    """'L' mask of a SHAPE_POLY_SET (outlines minus holes), or None."""
    n = context._try(lambda: polyset.OutlineCount(), 0) or 0
    if not n:
        return None
    mask = Image.new("L", (view.w, view.h), 0)
    md = ImageDraw.Draw(mask)
    for i in range(n):
        pts = _chain_points(polyset.Outline(i))
        if len(pts) >= 3:
            md.polygon(view.pts(pts), fill=255)
        for j in range(context._try(lambda: polyset.HoleCount(i), 0) or 0):
            hp = _chain_points(polyset.Hole(i, j))
            if len(hp) >= 3:
                md.polygon(view.pts(hp), fill=0)
    return mask


def _nice_step(mm_span):
    for s in (0.5, 1, 2, 5, 10, 20, 25, 50, 100, 200):
        if mm_span / s <= 14:
            return s
    return 500


def default_region(board):
    """Board outline, grown to include every footprint (which may still sit outside it)."""
    box = None
    edge = context._try(lambda: board.GetBoardEdgesBoundingBox())
    if edge is not None and edge.GetWidth() > 0:
        box = [edge.GetLeft(), edge.GetTop(), edge.GetRight(), edge.GetBottom()]
    for fp in board.GetFootprints():
        b = context.fp_body_box(fp)
        if box is None:
            box = [b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom()]
        else:
            box = [min(box[0], b.GetLeft()), min(box[1], b.GetTop()), max(box[2], b.GetRight()), max(box[3], b.GetBottom())]
    if box is None:
        box = [0, 0, context.nm(100), context.nm(80)]
    pad = max(box[2] - box[0], box[3] - box[1]) * 0.03 + context.nm(1)
    return [box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad]


def render(board, region=None, width=1400, layers=None, show_refs=True, show_ratsnest=True,
           show_zones=True, highlight_net=None):
    """PNG bytes + a text legend. `region` is [x1, y1, x2, y2] in mm (default: whole board);
    `layers` is a list of copper layer names to draw (default: all)."""
    if Image is None:
        raise RuntimeError("Pillow (PIL) is not available in this KiCad's Python, so the board cannot be rendered.")
    if region:
        xs, ys = sorted((region[0], region[2])), sorted((region[1], region[3]))
        box = [context.nm(xs[0]), context.nm(ys[0]), context.nm(xs[1]), context.nm(ys[1])]
    else:
        box = default_region(board)
    width = max(400, min(int(width or 1400), 1568))
    view = _View(box, width)
    max_h = 1568 * SS
    if view.h > max_h:                                      # tall region: shrink to keep the long side in bounds
        width = max(300, int(width * max_h / float(view.h)))
        view = _View(box, width)

    cu_ids = context.copper_layers(board)
    cu_names = [context.std_layer_name(l) for l in cu_ids]
    want = [n for n in cu_names if not layers or n in set(layers)]
    order = [n for n in reversed(cu_names) if n in want]     # bottom first, top last (on top)
    name_of = {l: context.std_layer_name(l) for l in cu_ids}
    hl = (highlight_net or "").strip() or None

    def col(layer_name, net):
        c = _color(layer_name)
        if hl:
            return HILITE if net == hl else _dim(c)
        return c

    img = Image.new("RGB", (view.w, view.h), BG)
    draw = ImageDraw.Draw(img)

    # ---- zones (translucent fills or outlines)
    if show_zones:
        for z in board.Zones():
            if not view.visible(z.GetBoundingBox()):
                continue
            rule = context._try(lambda: z.GetIsRuleArea(), False)
            for lname in context.zone_layers(board, z):
                if lname not in want and not rule:
                    continue
                c = (150, 150, 150) if rule else col(lname, z.GetNetname())
                lid = context.layer_id(board, lname)
                filled = None if rule else context._try(lambda: z.GetFilledPolysList(lid))
                mask = _poly_mask(view, filled) if filled is not None else None
                if mask is not None:
                    alpha = mask.point(lambda v: 70 if v else 0)
                    img.paste(Image.new("RGB", img.size, c), (0, 0), alpha)
                    draw = ImageDraw.Draw(img)
                outline = context._try(lambda: z.Outline())
                for i in range(context._try(lambda: outline.OutlineCount(), 0) or 0):
                    pts = _chain_points(outline.Outline(i))
                    if len(pts) >= 2:
                        draw.line(view.pts(pts + [pts[0]]), fill=_dim(c, 0.8), width=SS)

    # ---- tracks, layer by layer (bottom first)
    tracks = list(board.GetTracks())
    for lname in order:
        for t in tracks:
            cls = t.GetClass()
            if cls == "PCB_VIA" or name_of.get(t.GetLayer()) != lname:
                continue
            s, e = t.GetStart(), t.GetEnd()
            pts = [(s.x, s.y), (e.x, e.y)]
            if cls == "PCB_ARC":
                m = t.GetMid()
                pts = _arc_points((s.x, s.y), (m.x, m.y), (e.x, e.y))
            _line(draw, view, pts, t.GetWidth(), col(lname, t.GetNetname()))

    # ---- footprints: silkscreen body, pads
    pad_font = _font(max(8, min(int(view.px_per_mm * 0.9), 15)) * SS)
    for fp in board.GetFootprints():
        if not view.visible(fp.GetBoundingBox()):
            continue
        back = fp.IsFlipped()
        silk = SILK_B if back else SILK_F
        for g in fp.GraphicalItems():
            if g.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS, pcbnew.F_Fab, pcbnew.B_Fab) and g.GetClass() == "PCB_SHAPE":
                _shape(draw, view, g, _dim(silk, 0.75), min_px=1)
        b = context.fp_body_box(fp)
        draw.rectangle(view.pt(b.GetLeft(), b.GetTop()) + view.pt(b.GetRight(), b.GetBottom()),
                       outline=_dim(silk, 0.55), width=1)
        for pad in fp.Pads():
            names = [n for n in context.item_layers(board, pad)]
            tht = len(names) > 1
            lname = next((n for n in reversed(order) if n in names), None)
            if lname is None and names:
                continue                                    # pad only on layers that are switched off
            c = PAD_THT if tht else _color(lname or ("B.Cu" if back else "F.Cu"))
            if hl:
                c = HILITE if pad.GetNetname() == hl else _dim(c, 0.5)
            lid = context.layer_id(board, lname) if lname else (pcbnew.B_Cu if back else pcbnew.F_Cu)
            poly = context._try(lambda: pad.GetEffectivePolygon(lid, pcbnew.ERROR_INSIDE))
            drawn = False
            if poly is not None and (context._try(lambda: poly.OutlineCount(), 0) or 0) > 0:
                pts = _chain_points(poly.Outline(0))
                if len(pts) >= 3:
                    draw.polygon(view.pts(pts), fill=c)
                    drawn = True
            if not drawn:
                pb = pad.GetBoundingBox()
                draw.rectangle(view.pt(pb.GetLeft(), pb.GetTop()) + view.pt(pb.GetRight(), pb.GetBottom()), fill=c)
            drill = context._try(lambda: pad.GetDrillSize())
            p = pad.GetPosition()
            x, y = view.pt(p.x, p.y)
            if drill is not None and drill.x > 0:
                r = view.length(min(drill.x, drill.y)) / 2.0
                draw.ellipse((x - r, y - r, x + r, y + r), fill=BG)
            if view.px_per_mm >= 16 and pad.GetNumber():
                draw.text((x, y), pad.GetNumber(), fill=(0, 0, 0) if not (drill is not None and drill.x > 0) else LABEL,
                          font=pad_font, anchor="mm")

    # ---- vias
    for t in tracks:
        if t.GetClass() != "PCB_VIA":
            continue
        p = t.GetPosition()
        x, y = view.pt(p.x, p.y)
        size = context._try(lambda: t.GetWidth(pcbnew.F_Cu)) or context._try(lambda: t.GetWidth(), 0) or 0
        r = max(view.length(size) / 2.0, SS)
        c = HILITE if hl and t.GetNetname() == hl else (_dim(VIA) if hl else VIA)
        draw.ellipse((x - r, y - r, x + r, y + r), fill=c)
        rd = view.length(context._try(lambda: t.GetDrillValue(), 0) or 0) / 2.0
        if rd >= 1:
            draw.ellipse((x - rd, y - rd, x + rd, y + rd), fill=BG)

    # ---- board graphics: outline and silkscreen drawings
    for d in board.GetDrawings():
        lid = d.GetLayer()
        if lid == pcbnew.Edge_Cuts:
            _shape(draw, view, d, EDGE, min_px=2)
        elif lid in (pcbnew.F_SilkS, pcbnew.B_SilkS):
            _shape(draw, view, d, _dim(SILK_F if lid == pcbnew.F_SilkS else SILK_B, 0.75))

    # ---- ratsnest
    n_rats = 0
    if show_ratsnest:
        data = context._try(lambda: context.all_unrouted(board, limit=3000), None)
        for cdef in (data or {}).get("connections", []):
            if "from_pos" not in cdef:
                continue
            a = view.pt(context.nm(cdef["from_pos"][0]), context.nm(cdef["from_pos"][1]))
            b = view.pt(context.nm(cdef["to_pos"][0]), context.nm(cdef["to_pos"][1]))
            c = HILITE if hl and cdef["net"] == hl else (_dim(RATS, 0.5) if hl else RATS)
            draw.line([a, b], fill=c, width=max(SS // 2, 1))
            n_rats += 1

    # ---- reference labels
    if show_refs:
        size = max(9, min(int(view.px_per_mm * 1.6), 17)) * SS
        font = _font(size)
        for fp in board.GetFootprints():
            b = context.fp_body_box(fp)
            if not view.visible(b):
                continue
            c = b.GetCenter()
            x, y = view.pt(c.x, c.y)
            try:
                draw.text((x, y), fp.GetReference(), fill=LABEL if not fp.IsFlipped() else (190, 205, 255),
                          font=font, anchor="mm", stroke_width=SS, stroke_fill=(0, 0, 0))
            except Exception:
                draw.text((x, y), fp.GetReference(), fill=LABEL, font=font)

    # ---- mm scale along the edges
    x1, y1, x2, y2 = (context.mm(v) for v in box)
    step = _nice_step(max(x2 - x1, y2 - y1))
    tick_font = _font(11 * SS)
    grid = (38, 48, 60)
    v = math.ceil(x1 / step) * step
    while v <= x2 + 1e-9:
        x, _ = view.pt(context.nm(v), 0)
        draw.line([(x, MARGIN * SS), (x, view.h - MARGIN * SS)], fill=grid, width=1)
        draw.text((x, MARGIN * SS - 4 * SS), "%g" % v, fill=(170, 180, 190), font=tick_font, anchor="mb")
        v += step
    v = math.ceil(y1 / step) * step
    while v <= y2 + 1e-9:
        _, y = view.pt(0, context.nm(v))
        draw.line([(MARGIN * SS, y), (view.w - MARGIN * SS, y)], fill=grid, width=1)
        draw.text((MARGIN * SS - 4 * SS, y), "%g" % v, fill=(170, 180, 190), font=tick_font, anchor="rm")
        v += step
    draw.rectangle((MARGIN * SS, MARGIN * SS, view.w - MARGIN * SS, view.h - MARGIN * SS), outline=(70, 82, 96), width=1)

    out = img.resize((view.w // SS, view.h // SS), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    legend = ("Board rendering %dx%d px, region x %g..%g mm, y %g..%g mm (Y grows down), %.1f px/mm, grid every %g mm "
              "with mm labels on the top and left edges. Colours: %s; through-hole pads gold, vias grey, board outline "
              "yellow, footprint courtyard boxes and silkscreen grey (back side violet)%s%s."
              % (out.size[0], out.size[1], x1, x2, y1, y2, view.px_per_mm, step,
                 ", ".join("%s %s" % (n, _color_name(n)) for n in want),
                 (", %d unrouted connections as white lines" % n_rats) if show_ratsnest else "",
                 (", net %s highlighted in yellow" % hl) if hl else ""))
    return buf.getvalue(), legend


def _color_name(layer_name):
    return {"F.Cu": "red", "B.Cu": "blue", "In1.Cu": "green", "In2.Cu": "orange", "In3.Cu": "purple",
            "In4.Cu": "cyan"}.get(layer_name, "olive")
