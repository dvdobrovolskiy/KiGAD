# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""A small grid autorouter (KiCad has none built in).

The board is sampled on a grid. For every net class in use there is an "owner" map per copper
layer: each cell holds the net whose copper (grown by clearance + half the track width) covers
it, 0 when it is free, or -1 when it can never be used (two nets, board edge, keep-out, a pad
without a net). A net may walk over free cells and its own cells, so clearance to every other net
is built in. Missing connections are routed shortest-first with A* (8 directions, vias between
layers); each finished route is stamped into the maps before the next one starts.

It does not rip up and retry, so it finishes simple and medium boards and leaves the hard
connections to the designer - the result always goes through KiCad's DRC afterwards.
"""
import heapq
import math
import time

import pcbnew

from . import context

try:
    import numpy as np
except Exception:               # numpy ships with KiCad; without it the tool reports a clear error
    np = None

DEFAULT_GRID_MM = 0.25
MAX_CELLS = 1500000             # per layer; the grid is coarsened above this
VIA_COST_MM = 6.0               # a via costs as much as this much extra track
HEURISTIC_WEIGHT = 1.15
SQRT2 = 1.41421356


class Options:
    def __init__(self, nets=None, exclude=None, layers=None, grid_mm=None, allow_vias=True, time_limit=60.0):
        self.nets = set(nets) if nets else None
        self.exclude = set(exclude or [])
        self.layers = layers
        self.grid_mm = grid_mm
        self.allow_vias = allow_vias
        self.time_limit = time_limit


class Plan:
    def __init__(self):
        self.jobs = {}              # net name -> {"groups": [[PAD]], "edges": [(ga, gb, pad a, pad b, dist nm)]}
        self.layers = []
        self.grid_mm = DEFAULT_GRID_MM
        self.bounds = None          # nm: x1, y1, x2, y2
        self.options = None

    @property
    def connection_count(self):
        return sum(len(j["edges"]) for j in self.jobs.values())


def _bounds(board):
    edge = context._try(lambda: board.GetBoardEdgesBoundingBox())
    if edge is not None and edge.GetWidth() > 0 and edge.GetHeight() > 0:
        return [edge.GetLeft(), edge.GetTop(), edge.GetRight(), edge.GetBottom()]
    box = None
    for p in board.GetPads():
        b = p.GetBoundingBox()
        cur = [b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom()]
        box = cur if box is None else [min(box[0], cur[0]), min(box[1], cur[1]), max(box[2], cur[2]), max(box[3], cur[3])]
    if box is None:
        return None
    m = context.nm(5)
    return [box[0] - m, box[1] - m, box[2] + m, box[3] + m]


def plan(board, opts):
    """What would be routed: the missing connections of the selected nets."""
    if np is None:
        raise RuntimeError("numpy is not available in this KiCad's Python, so the autorouter cannot run.")
    p = Plan()
    p.options = opts
    cu = context.copper_layers(board)
    p.layers = [l for l in cu if not opts.layers or l in opts.layers]
    if not p.layers:
        raise ValueError("None of the requested layers is an enabled copper layer.")
    p.bounds = _bounds(board)
    if p.bounds is None:
        raise ValueError("The board has no outline and no pads - nothing to route.")
    g = opts.grid_mm or DEFAULT_GRID_MM
    w, h = context.mm(p.bounds[2] - p.bounds[0]), context.mm(p.bounds[3] - p.bounds[1])
    while (w / g) * (h / g) > MAX_CELLS:
        g *= 2
    p.grid_mm = g
    for name, pads in context.net_pads(board).items():
        if opts.nets is not None and name not in opts.nets:
            continue
        if name in opts.exclude or len(pads) < 2:
            continue
        groups = context.clusters(board, pads)
        if len(groups) < 2:
            continue
        p.jobs[name] = {"groups": groups, "edges": context.mst_edges(groups)}
    return p


class _Router:
    def __init__(self, board, plan_):
        self.board = board
        self.plan = plan_
        self.layers = plan_.layers
        self.L = len(self.layers)
        self.layer_index = {l: i for i, l in enumerate(self.layers)}
        self.g = float(context.nm(plan_.grid_mm))
        x1, y1, x2, y2 = plan_.bounds
        self.x0, self.y0 = float(x1), float(y1)
        self.nx = int(math.ceil((x2 - x1) / self.g)) + 3      # one blocked cell of border on every side
        self.ny = int(math.ceil((y2 - y1) / self.g)) + 3
        self.x0 -= self.g
        self.y0 -= self.g
        self.N = self.nx * self.ny
        self.xs = self.x0 + self.g * np.arange(self.nx)
        self.ys = self.y0 + self.g * np.arange(self.ny)
        ds = board.GetDesignSettings()
        # Clearance between two nets is the larger of their classes' values; one map serves every
        # pairing only if it uses the largest clearance on the board.
        self.clearance = max([context._try(lambda: ds.m_MinClearance, 0) or 0, context.nm(0.15)] +
                             [context.nm(nc.get("clearance") or 0) for nc in context.netclasses(board).values()])
        self.edge_clearance = max(context._try(lambda: ds.m_CopperEdgeClearance, 0) or 0, context.nm(0.3))
        self.obstacles = []           # (kind, layer indices or None, geometry, half width nm, net code)
        self.maps = {}                # class key -> (track maps [L], via maps [L], track extra, via extra)
        self._collect()

    # ---- geometry -> cells
    def cell(self, p):
        ix = int(round((p.x - self.x0) / self.g))
        iy = int(round((p.y - self.y0) / self.g))
        return min(max(ix, 1), self.nx - 2), min(max(iy, 1), self.ny - 2)

    def _window(self, xa, ya, xb, yb, r):
        x_lo = max(int(math.floor((min(xa, xb) - r - self.x0) / self.g)), 0)
        x_hi = min(int(math.ceil((max(xa, xb) + r - self.x0) / self.g)), self.nx - 1)
        y_lo = max(int(math.floor((min(ya, yb) - r - self.y0) / self.g)), 0)
        y_hi = min(int(math.ceil((max(ya, yb) + r - self.y0) / self.g)), self.ny - 1)
        if x_lo > x_hi or y_lo > y_hi:
            return None
        return x_lo, x_hi, y_lo, y_hi

    def _capsule_mask(self, ax, ay, bx, by, r):
        win = self._window(ax, ay, bx, by, r)
        if win is None:
            return None, None
        x_lo, x_hi, y_lo, y_hi = win
        X = self.xs[x_lo:x_hi + 1][None, :]
        Y = self.ys[y_lo:y_hi + 1][:, None]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 0:
            d2 = (X - ax) ** 2 + (Y - ay) ** 2
        else:
            t = np.clip(((X - ax) * dx + (Y - ay) * dy) / l2, 0.0, 1.0)
            d2 = (X - ax - t * dx) ** 2 + (Y - ay - t * dy) ** 2
        return d2 <= r * r, win

    def _poly_mask(self, pts, r):
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        win = self._window(min(xs), min(ys), max(xs), max(ys), r)
        if win is None:
            return None, None
        x_lo, x_hi, y_lo, y_hi = win
        X = self.xs[x_lo:x_hi + 1][None, :]
        Y = self.ys[y_lo:y_hi + 1][:, None]
        inside = np.zeros((y_hi - y_lo + 1, x_hi - x_lo + 1), dtype=bool)
        near = np.zeros_like(inside)
        n = len(pts)
        for i in range(n):
            ax, ay = pts[i]
            bx, by = pts[(i + 1) % n]
            if ay != by:
                cross = ((ay > Y) != (by > Y)) & (X < (bx - ax) * (Y - ay) / (by - ay) + ax)
                inside ^= cross
            dx, dy = bx - ax, by - ay
            l2 = dx * dx + dy * dy
            if l2 <= 0:
                d2 = (X - ax) ** 2 + (Y - ay) ** 2
            else:
                t = np.clip(((X - ax) * dx + (Y - ay) * dy) / l2, 0.0, 1.0)
                d2 = (X - ax - t * dx) ** 2 + (Y - ay - t * dy) ** 2
            near |= d2 <= r * r
        return inside | near, win

    @staticmethod
    def _stamp(arr, mask, win, code):
        x_lo, x_hi, y_lo, y_hi = win
        sub = arr[y_lo:y_hi + 1, x_lo:x_hi + 1]
        if code < 0:
            sub[mask] = -1
        else:
            clash = mask & (sub != 0) & (sub != code)
            sub[mask & (sub == 0)] = code
            sub[clash] = -1

    def _apply(self, maps, ob, extra):
        kind, lidx, geo, half, code = ob
        r = half + extra
        if kind == "cap":
            mask, win = self._capsule_mask(geo[0], geo[1], geo[2], geo[3], r)
        else:
            mask, win = self._poly_mask(geo, r)
        if mask is None:
            return
        for i in (range(self.L) if lidx is None else lidx):
            self._stamp(maps[i], mask, win, code)

    # ---- what is already on the board
    def _layers_of(self, item):
        return [self.layer_index[l] for l in item.GetLayerSet().CuStack() if l in self.layer_index]

    def _pad_points(self, pad):
        for lid in (pad.GetLayerSet().CuStack() or [pcbnew.F_Cu]):
            poly = context._try(lambda: pad.GetEffectivePolygon(lid, pcbnew.ERROR_OUTSIDE))
            if poly is not None and (context._try(lambda: poly.OutlineCount(), 0) or 0) > 0:
                chain = poly.Outline(0)
                n = chain.PointCount()
                step = max(1, n // 16)
                pts = [(float(chain.CPoint(i).x), float(chain.CPoint(i).y)) for i in range(0, n, step)]
                if len(pts) >= 3:
                    return pts
        b = pad.GetBoundingBox()
        return [(float(b.GetLeft()), float(b.GetTop())), (float(b.GetRight()), float(b.GetTop())),
                (float(b.GetRight()), float(b.GetBottom())), (float(b.GetLeft()), float(b.GetBottom()))]

    def _collect(self):
        board = self.board
        add = self.obstacles.append
        for pad in board.GetPads():
            code = pad.GetNetCode() if pad.GetNetCode() > 0 else -1
            lidx = self._layers_of(pad)
            drill = context._try(lambda: pad.GetDrillSize())
            if drill is not None and drill.x > 0:
                lidx = None                               # a hole goes through every layer
            elif not lidx:
                continue
            add(("poly", lidx, self._pad_points(pad), 0.0, code))
        for t in board.GetTracks():
            code = t.GetNetCode() if t.GetNetCode() > 0 else -1
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                size = context._try(lambda: t.GetWidth(pcbnew.F_Cu)) or context._try(lambda: t.GetWidth(), 0) or 0
                add(("cap", None, (float(p.x), float(p.y), float(p.x), float(p.y)), size / 2.0, code))
            else:
                li = self.layer_index.get(t.GetLayer())
                if li is None:
                    continue
                s, e = t.GetStart(), t.GetEnd()
                add(("cap", [li], (float(s.x), float(s.y), float(e.x), float(e.y)), t.GetWidth() / 2.0, code))
        for d in board.GetDrawings():
            if d.GetLayer() == pcbnew.Edge_Cuts and d.GetClass() == "PCB_SHAPE":
                for a, b in self._shape_segments(d):
                    add(("cap", None, (a[0], a[1], b[0], b[1]), float(self.edge_clearance), -1))
            else:
                self._copper_graphic(d)
        for fp in board.GetFootprints():
            for d in fp.GraphicalItems():
                self._copper_graphic(d)
        for z in board.Zones():
            if not context._try(lambda: z.GetIsRuleArea(), False):
                continue
            if not (context._try(lambda: z.GetDoNotAllowTracks(), False) or context._try(lambda: z.GetDoNotAllowVias(), False)):
                continue
            lidx = [self.layer_index[l] for l in (context._try(lambda: list(z.GetLayerSet().Seq()), []) or [])
                    if l in self.layer_index]
            outline = context._try(lambda: z.Outline())
            for i in range(context._try(lambda: outline.OutlineCount(), 0) or 0):
                chain = outline.Outline(i)
                pts = [(float(chain.CPoint(k).x), float(chain.CPoint(k).y)) for k in range(chain.PointCount())]
                if len(pts) >= 3 and lidx:
                    add(("poly", lidx, pts, 0.0, -1))

    def _copper_graphic(self, d):
        """Text and drawings on a copper layer are copper without a net: nothing may touch them."""
        li = self.layer_index.get(d.GetLayer())
        if li is None:
            return
        if d.GetClass() == "PCB_SHAPE":
            half = (context._try(lambda: d.GetWidth(), 0) or 0) / 2.0
            for a, b in self._shape_segments(d):
                self.obstacles.append(("cap", [li], (float(a[0]), float(a[1]), float(b[0]), float(b[1])), half, -1))
            return
        b = context._try(lambda: d.GetBoundingBox())
        if b is not None and b.GetWidth() > 0:
            self.obstacles.append(("poly", [li], [(float(b.GetLeft()), float(b.GetTop())), (float(b.GetRight()), float(b.GetTop())),
                                                  (float(b.GetRight()), float(b.GetBottom())), (float(b.GetLeft()), float(b.GetBottom()))],
                                   0.0, -1))

    @staticmethod
    def _shape_segments(d):
        from .render import _arc_points
        info = context._try(lambda: context.shape_info(d)) or {}
        kind = info.get("shape")
        try:
            if kind == "rect":
                s, e = d.GetStart(), d.GetEnd()
                c = [(s.x, s.y), (e.x, s.y), (e.x, e.y), (s.x, e.y)]
                return [(c[i], c[(i + 1) % 4]) for i in range(4)]
            if kind == "circle":
                c, r = d.GetCenter(), d.GetRadius()
                pts = [(c.x + r * math.cos(2 * math.pi * i / 48), c.y + r * math.sin(2 * math.pi * i / 48)) for i in range(48)]
                return [(pts[i], pts[(i + 1) % 48]) for i in range(48)]
            if kind == "arc":
                s, m, e = d.GetStart(), d.GetArcMid(), d.GetEnd()
                pts = _arc_points((s.x, s.y), (m.x, m.y), (e.x, e.y), 16)
                return list(zip(pts, pts[1:]))
            if kind == "poly":
                pts = [(context.nm(p[0]), context.nm(p[1])) for p in info.get("points") or []]
                return [(pts[i], pts[(i + 1) % len(pts)]) for i in range(len(pts))] if len(pts) > 1 else []
            s, e = d.GetStart(), d.GetEnd()
            return [((s.x, s.y), (e.x, e.y))]
        except Exception:
            return []

    # ---- owner maps per net class
    def maps_for(self, key):
        hit = self.maps.get(key)
        if hit is not None:
            return hit
        width, clearance, via_d = key
        tol = self.g * 0.3
        t_extra = clearance + width / 2.0 + tol
        v_extra = clearance + via_d / 2.0 + tol
        tmaps = [np.zeros((self.ny, self.nx), dtype=np.int32) for _ in range(self.L)]
        vmaps = [np.zeros((self.ny, self.nx), dtype=np.int32) for _ in range(self.L)]
        for ob in self.obstacles:
            self._apply(tmaps, ob, t_extra)
            self._apply(vmaps, ob, v_extra)
        self.maps[key] = (tmaps, vmaps, t_extra, v_extra)
        return self.maps[key]

    def add_copper(self, ob):
        """A new track or via: remember it and stamp it into every map built so far."""
        self.obstacles.append(ob)
        for tmaps, vmaps, t_extra, v_extra in self.maps.values():
            self._apply(tmaps, ob, t_extra)
            self._apply(vmaps, ob, v_extra)

    # ---- one connection
    def search(self, ok, via_ok, sources, targets, goal, deadline):
        nx, N, L = self.nx, self.N, self.L
        gx, gy = goal
        via_cost = VIA_COST_MM / self.plan.grid_mm
        moves = ((1, 1.0, 0, 0), (-1, 1.0, 0, 0), (nx, 1.0, 0, 0), (-nx, 1.0, 0, 0),
                 (nx + 1, SQRT2, 1, nx), (nx - 1, SQRT2, -1, nx), (-nx + 1, SQRT2, 1, -nx), (-nx - 1, SQRT2, -1, -nx))
        best = {}
        came = {}
        heap = []

        def h(c):
            dx, dy = abs(c % nx - gx), abs(c // nx - gy)
            return HEURISTIC_WEIGHT * ((dx + dy) + (SQRT2 - 2.0) * min(dx, dy))

        for key in sources:
            best[key] = 0.0
            heapq.heappush(heap, (h(key % N), 0.0, key))
        pops = 0
        while heap:
            _f, gc, key = heapq.heappop(heap)
            if gc > best.get(key, 1e18):
                continue
            if key in targets:
                path = [key]
                while key in came:
                    key = came[key]
                    path.append(key)
                path.reverse()
                return path
            pops += 1
            if pops % 4000 == 0 and time.time() > deadline:
                return None
            l, c = divmod(key, N)
            okl = ok[l]
            for d, cost, o1, o2 in moves:
                c2 = c + d
                if not okl[c2]:
                    continue
                if o1 and not (okl[c + o1] and okl[c + o2]):        # no squeezing diagonally between two blocked cells
                    continue
                k2 = key + d
                ng = gc + cost
                if ng < best.get(k2, 1e18):
                    best[k2] = ng
                    came[k2] = key
                    heapq.heappush(heap, (ng + h(c2), ng, k2))
            if via_ok is not None and via_ok[c]:
                for l2 in range(L):
                    if l2 == l or not ok[l2][c]:
                        continue
                    k2 = l2 * N + c
                    ng = gc + via_cost
                    if ng < best.get(k2, 1e18):
                        best[k2] = ng
                        came[k2] = key
                        heapq.heappush(heap, (ng + h(c), ng, k2))
        return None

    def enclosed(self, ok, via_ok, keys, limit=6000):
        """True when the cells reachable from `keys` number fewer than `limit` - the pads are boxed
        in, so a full search for a way out would only burn time."""
        nx, N, L = self.nx, self.N, self.L
        seen = set(keys)
        stack = list(keys)
        steps = (1, -1, nx, -nx)
        while stack:
            if len(seen) >= limit:
                return False
            key = stack.pop()
            l, c = divmod(key, N)
            okl = ok[l]
            for d in steps:
                if okl[c + d] and (key + d) not in seen:
                    seen.add(key + d)
                    stack.append(key + d)
            if via_ok is not None and via_ok[c]:
                for l2 in range(L):
                    k2 = l2 * N + c
                    if l2 != l and ok[l2][c] and k2 not in seen:
                        seen.add(k2)
                        stack.append(k2)
        return True

    def pad_keys(self, pads):
        """{node key: PAD} for the cells at the centres of these pads, on every layer each pad is on."""
        out = {}
        for p in pads:
            ix, iy = self.cell(p.GetPosition())
            c = iy * self.nx + ix
            for li in self._layers_of(p):
                out.setdefault(li * self.N + c, p)
        return out

    def node_pos(self, key):
        c = key % self.N
        return self.x0 + (c % self.nx) * self.g, self.y0 + (c // self.nx) * self.g


def run(board, plan_, make_track, make_via):
    """Route the plan. make_track(board, net, layer id, VECTOR2I a, VECTOR2I b, width nm) and
    make_via(board, net, VECTOR2I pos, diameter nm, drill nm) create the copper."""
    t0 = time.time()
    opts = plan_.options
    deadline = t0 + max(float(opts.time_limit or 60), 1.0)
    R = _Router(board, plan_)
    N = R.N

    # every missing connection of every net, shortest first
    todo = []
    for name, job in plan_.jobs.items():
        for ga, gb, a, b, d in job["edges"]:
            todo.append((d, name, ga, gb, a, b))
    todo.sort(key=lambda x: x[0])
    merged = {name: list(range(len(job["groups"]))) for name, job in plan_.jobs.items()}   # union-find per net

    def find(name, i):
        par = merged[name]
        while par[i] != i:
            par[i] = par[par[i]]
            i = par[i]
        return i

    routed, failed = 0, []
    segs = vias = 0
    length = 0.0
    border = np.ones((R.ny, R.nx), dtype=bool)
    border[1:-1, 1:-1] = False
    timed_out = False

    for dist, name, ga, gb, pad_a, pad_b in todo:
        if time.time() > deadline:
            timed_out = True
            failed.append({"net": name, "from": context.pad_label(pad_a), "to": context.pad_label(pad_b), "reason": "time limit"})
            continue
        net = board.FindNet(name)
        code = net.GetNetCode()
        nc = context.netclass_for(board, name)
        width = context.nm(nc.get("track_width") or 0.25)
        clearance = R.clearance
        via_d = context.nm(nc.get("via_diameter") or 0.8)
        via_drill = context.nm(nc.get("via_drill") or 0.4)
        tmaps, vmaps, _te, _ve = R.maps_for((width, clearance, via_d))

        groups = plan_.jobs[name]["groups"]
        ra, rb = find(name, ga), find(name, gb)
        if ra == rb:
            routed += 1                                     # already joined by an earlier route
            continue
        src_pads = [p for i, grp in enumerate(groups) if find(name, i) == ra for p in grp]
        dst_pads = [p for i, grp in enumerate(groups) if find(name, i) == rb for p in grp]
        sources = R.pad_keys(src_pads)
        targets = R.pad_keys(dst_pads)
        if not sources or not targets:
            failed.append({"net": name, "from": context.pad_label(pad_a), "to": context.pad_label(pad_b),
                           "reason": "pads are not on the layers the router may use"})
            continue

        # The copper of the pads being joined is always enterable for their own net, even where a
        # neighbour's clearance halo covers it (fine-pitch parts) - otherwise such pads have no way out.
        own = []
        for p in src_pads + dst_pads:
            mask, win = R._poly_mask(R._pad_points(p), 0.0)
            if mask is not None:
                own.append((R._layers_of(p), mask, win))
        ok = []
        for li in range(R.L):
            free = (tmaps[li] == 0) | (tmaps[li] == code)
            for lidx, mask, (x_lo, x_hi, y_lo, y_hi) in own:
                if li in lidx:
                    free[y_lo:y_hi + 1, x_lo:x_hi + 1] |= mask
            free[border] = False
            flat = free.reshape(-1)
            for key in list(sources) + list(targets):
                if key // N == li:
                    flat[key % N] = True
            ok.append(flat.astype(np.uint8).tobytes())
        via_ok = None
        if opts.allow_vias and R.L > 1:
            v = np.ones((R.ny, R.nx), dtype=bool)
            for li in range(R.L):
                v &= (vmaps[li] == 0) | (vmaps[li] == code)
            v[border] = False
            via_ok = v.reshape(-1).astype(np.uint8).tobytes()

        hit_targets = set(targets)
        boxed = None
        if R.enclosed(ok, via_ok, sources) and not any(k in hit_targets for k in sources):
            boxed = pad_a
        elif R.enclosed(ok, via_ok, targets):
            boxed = pad_b
        path = None if boxed is not None else R.search(ok, via_ok, sources, targets, R.cell(pad_b.GetPosition()), deadline)
        if path is None:
            reason = ("time limit" if time.time() > deadline else
                      ("%s is boxed in by other copper / clearances" % context.pad_label(boxed)) if boxed is not None
                      else "no free path at this grid / clearance")
            failed.append({"net": name, "from": context.pad_label(pad_a), "to": context.pad_label(pad_b), "reason": reason})
            continue

        # path -> polylines per layer, starting and ending exactly on the pad centres
        start_pad, end_pad = sources[path[0]], targets[path[-1]]
        runs = []                                           # [(layer index, [(x, y), ...])]
        cur_layer = path[0] // N
        sp = start_pad.GetPosition()
        pts = [(float(sp.x), float(sp.y))]
        via_points = []
        for key in path:
            l = key // N
            pos = R.node_pos(key)
            if l != cur_layer:
                via_points.append(pts[-1])
                runs.append((cur_layer, pts))
                pts = [pts[-1]]
                cur_layer = l
            if pos != pts[-1]:
                pts.append(pos)
        ep = end_pad.GetPosition()
        if (float(ep.x), float(ep.y)) != pts[-1]:
            pts.append((float(ep.x), float(ep.y)))
        runs.append((cur_layer, pts))

        for li, pts in runs:
            pts = _simplify(pts)
            for a, b in zip(pts, pts[1:]):
                va = pcbnew.VECTOR2I(int(round(a[0])), int(round(a[1])))
                vb = pcbnew.VECTOR2I(int(round(b[0])), int(round(b[1])))
                if va.x == vb.x and va.y == vb.y:
                    continue
                make_track(board, net, R.layers[li], va, vb, width)
                R.add_copper(("cap", [li], (a[0], a[1], b[0], b[1]), width / 2.0, code))
                segs += 1
                length += math.hypot(b[0] - a[0], b[1] - a[1])
        for x, y in via_points:
            make_via(board, net, pcbnew.VECTOR2I(int(round(x)), int(round(y))), via_d, via_drill)
            R.add_copper(("cap", None, (x, y, x, y), via_d / 2.0, code))
            vias += 1
        merged[name][ra] = rb
        routed += 1

    out = {"routed_connections": routed, "failed_connections": len(failed), "track_segments_added": segs,
           "vias_added": vias, "track_length_mm": round(length / 1e6, 1), "grid_mm": plan_.grid_mm,
           "seconds": round(time.time() - t0, 1)}
    if failed:
        out["failed"] = failed[:60]
        out["hint"] = ("Unrouted connections remain. Options: move the parts involved to open up channels, allow more "
                       "layers / vias, use a finer grid, route them by hand with add_tracks, or let a ground zone "
                       "connect a power net (add_zone) and exclude it from routing.")
    if timed_out:
        out["timed_out"] = True
    return out


def _simplify(pts):
    """Drop points that lie on a straight line between their neighbours."""
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, b, c = out[-1], pts[i], pts[i + 1]
        cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
        if abs(cross) > 1.0:
            out.append(b)
    out.append(pts[-1])
    return out
