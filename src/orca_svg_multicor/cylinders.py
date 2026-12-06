# -*- coding: utf-8 -*-
"""
Outer cylindrical and conical surfaces standing upright, and the way a design
wraps on them.

The side of a cylinder in a mesh is a ring of flat facets. It is unrolled
facet by facet into a flat 2D region (u = length along the facets, v = height),
where the design is placed and painted as on a flat face. Back on the object,
the extruded parts are cut at every facet edge and each piece follows its
facet, so they sit exactly on the mesh, however coarse it is.

A cone (a cup, a vase, a lampshade) unrolls the same way into a sector around
its apex: the facets fan out, and the parts are cut along the rays between them.
"""

import math

import numpy as np
import shapely

from .geometry import GRID, polygons_of

SMOOTH = math.cos(math.radians(25.0))   # neighbouring triangles turning less are one surface
MIN_FACETS = 6
MIN_ARC = math.radians(60.0)
OPEN_GAP = math.radians(30.0)           # a wider step between facets: not a full turn
SAME_FACET = math.radians(0.2)
FLATNESS = 0.05                         # mm off a facet, or off the fitted circle
SEAM = 0.005                            # mm kept free on each side of a full turn's seam
MAX_SLOPE = 0.5                         # |normal . axis|: cones up to 30 degrees from upright
APEX = 2.0                              # mm kept free around a cone's apex


class Wrap:
    """From the unrolled surface (u, v, height above it) to the object."""

    band = None                         # a cone's; a cylinder's design fits the whole face

    def middle(self, poly):
        x0, y0, x1, y1 = poly.bounds
        return (x0 + x1) / 2.0, (y0 + y1) / 2.0

    def __init__(self, center, right, front, axis, edges, points, miters, radius):
        self.center, self.right, self.front, self.axis = center, right, front, axis
        self.edges = edges              # u of every facet edge, increasing
        self.points = points            # (n, 2) the edges, in (right, front)
        self.miters = miters            # (n, 2) how an edge moves per mm of height
        self.radius = radius
        self.du = self.dv = 0.0         # the face's own center in the unrolled surface
        self.full = False               # a whole turn: a design may cross the seam

    def ends(self):
        """The outward directions at the left and right ends of the unrolled surface."""
        return [m[0] * self.right + m[1] * self.front for m in self.miters[[0, -1]]]

    def apply(self, V, F):
        """(V, F) of a mesh in the face's frame, wrapped around the object."""
        V, F = slice_x(V, F, self.edges[1:-1] - self.du)
        u = V[:, 0] + self.du
        k = np.clip(np.searchsorted(self.edges, u, side="right") - 1, 0, len(self.edges) - 2)
        s = ((u - self.edges[k]) / (self.edges[k + 1] - self.edges[k]))[:, None]
        p = self.points[k] + s * (self.points[k + 1] - self.points[k])
        m = self.miters[k] + s * (self.miters[k + 1] - self.miters[k])
        p = p + V[:, 2:3] * m
        out = (self.center + p[:, :1] * self.right + p[:, 1:] * self.front
               + (V[:, 1:2] + self.dv) * self.axis)
        return out, F


class Cone:
    """From the unrolled sector (u, v, height above it) to the object."""

    full = False                        # the design does not cross a cone's seam
    band = 0.0                          # mm along the slant: what a design's automatic size fits

    def __init__(self, apex, right, front, axis, angles, rays, miters, down, radius):
        self.apex, self.right, self.front, self.axis = apex, right, front, axis
        self.angles = angles            # of every facet edge around the apex, increasing, 0 at the middle
        self.rays = rays                # (n, 3) unit directions of the edges on the object
        self.miters = miters            # (n, 3) how an edge moves per mm of height
        self.down = down                # +1: the sector opens downward (apex on top); -1: upward
        self.radius = radius
        self.du = self.dv = 0.0

    def middle(self, poly):
        """(u, v) of the face's center: halfway up the slant at the front (the box's is off a curved band)."""
        x0, _y0, x1, _y1 = poly.bounds
        near, far = _reach(poly)
        self.band = far - near
        return (x0 + x1) / 2.0, -self.down * (near + far) / 2.0

    def flat(self):
        """(n, 2) unit directions of the edges on the unrolled sector."""
        return np.column_stack([np.sin(self.angles), -self.down * np.cos(self.angles)])

    def ends(self):
        return [self.miters[0], self.miters[-1]]

    def apply(self, V, F):
        P = np.array(V, dtype=float)
        P[:, 0] += self.du
        P[:, 1] += self.dv
        flat = self.flat()
        around = np.arctan2(P[:, 0], -self.down * P[:, 1])
        P, F = slice_x(P, F, self.angles[1:-1], s=around,
                       normals=np.column_stack([-flat[1:-1, 1], flat[1:-1, 0]]))
        around = np.arctan2(P[:, 0], -self.down * P[:, 1])
        k = np.clip(np.searchsorted(self.angles, around, side="right") - 1, 0, len(self.angles) - 2)
        a, b = flat[k], flat[k + 1]
        det = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
        alpha = ((P[:, 0] * b[:, 1] - P[:, 1] * b[:, 0]) / det)[:, None]
        beta = ((a[:, 0] * P[:, 1] - a[:, 1] * P[:, 0]) / det)[:, None]
        miter = (alpha * self.miters[k] + beta * self.miters[k + 1]) / (alpha + beta)
        return self.apex + alpha * self.rays[k] + beta * self.rays[k + 1] + P[:, 2:3] * miter, F


def _reach(poly):
    """(nearest, farthest) distance of the sector from the apex."""
    return float(poly.distance(shapely.Point(0, 0))), float(np.linalg.norm(shapely.get_coordinates(poly), axis=1).max())


def slice_x(V, F, xs, s=None, normals=None):
    """
    The same mesh with no triangle crossing a plane x = xs[i] (xs increasing);
    or, given each vertex's angle `s` around the origin of the xy plane, a ray
    at angle xs[i] with normal normals[i].
    Each triangle is cut into one convex piece per strip it spans (cutting
    plane after plane would multiply the long ones), and triangles that share
    an edge share the points where it is cut: a closed mesh stays closed.
    shortcut: long cap triangles give more pieces than needed; triangulate strip
    by strip if big designs on very fine cylinders make projects too heavy.
    """
    V = np.array(V, dtype=float)
    F = np.asarray(F, dtype=np.int64)
    xs = np.asarray(xs, dtype=float)
    if not len(xs) or not len(F):
        return V, F
    s = np.array(V[:, 0] if s is None else s, dtype=float)
    near = np.clip(np.searchsorted(xs, s), 1, len(xs)) - 1
    for i in (near, np.minimum(near + 1, len(xs) - 1)):
        on = np.abs(s - xs[i]) < (1e-7 if normals is None else 1e-9)
        s[on] = xs[i][on]
        if normals is None:
            V[on, 0] = xs[i][on]
    x = s[F]
    first = np.searchsorted(xs, x.min(axis=1), side="right")      # planes strictly inside
    last = np.searchsorted(xs, x.max(axis=1), side="left")
    crossing = last > first
    new, cuts, tris = [], {}, []
    px, planes = s.tolist(), xs.tolist()

    def cut(a, b):
        """The points where the edge a-b is cut, from a to b."""
        i, j = (a, b) if a < b else (b, a)
        got = cuts.get((i, j))
        if got is None:
            lo, hi = sorted((px[i], px[j]))
            k = np.arange(np.searchsorted(xs, lo, side="right"), np.searchsorted(xs, hi, side="left"))
            if px[i] > px[j]:
                k = k[::-1]
            got = []
            for plane in k.tolist():
                if normals is None:
                    p = V[i] + (V[j] - V[i]) * ((planes[plane] - px[i]) / (px[j] - px[i]))
                    p[0] = planes[plane]
                else:
                    fi, fj = float(V[i, :2] @ normals[plane]), float(V[j, :2] @ normals[plane])
                    p = V[i] + (V[j] - V[i]) * (fi / (fi - fj))
                got.append((len(V) + len(new), planes[plane]))
                new.append(p)
            cuts[(i, j)] = got
        return got if a == i else got[::-1]

    for tri, k0, k1 in zip(F[crossing].tolist(), first[crossing].tolist(), last[crossing].tolist()):
        strips = [[] for _ in range(k1 - k0 + 1)]
        for a, b in zip(tri, tri[1:] + tri[:1]):
            for index, at in [(a, px[a])] + cut(a, b):
                s = int(np.searchsorted(xs, at, side="left")) - k0
                if 0 <= s < len(strips):
                    strips[s].append(index)
                if s + k0 < len(planes) and planes[s + k0] == at and 0 <= s + 1 < len(strips):
                    strips[s + 1].append(index)           # on a plane: in both its strips
        for ring in strips:
            tris.extend((ring[0], ring[i], ring[i + 1]) for i in range(1, len(ring) - 1))
    if not tris:
        return V, F
    V = np.concatenate([V, np.array(new).reshape(-1, 3)])
    return V, np.concatenate([F[~crossing], np.array(tris, dtype=np.int64)])


def _patches(t, n, side):
    """Smooth connected groups of the triangles `side` (indices into t)."""
    _, ids = np.unique(np.round(t[side].reshape(-1, 3), 4), axis=0, return_inverse=True)
    ids = ids.reshape(-1, 3)
    edges = np.sort(np.concatenate([ids[:, [0, 1]], ids[:, [1, 2]], ids[:, [2, 0]]]), axis=1)
    owner = np.tile(np.arange(len(side)), 3)
    _, edge = np.unique(edges, axis=0, return_inverse=True)
    order = np.argsort(edge.reshape(-1), kind="stable")
    edge, owner = edge.reshape(-1)[order], owner[order]
    pair = np.nonzero(edge[1:] == edge[:-1])[0]
    a, b = owner[pair], owner[pair + 1]
    smooth = np.einsum("ij,ij->i", n[side[a]], n[side[b]]) > SMOOTH
    parent = list(range(len(side)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, j in zip(a[smooth].tolist(), b[smooth].tolist()):
        parent[root(i)] = root(j)
    groups = {}
    for i in range(len(side)):
        groups.setdefault(root(i), []).append(i)
    return [side[g] for g in groups.values()]


def _unroll(t, n, area, idx, right, front, axis):
    """(Wrap, region, full turn) of one smooth patch, or None when it is not an outer cylinder."""
    normals = np.column_stack([n[idx] @ right, n[idx] @ front])
    phi = np.arctan2(normals[:, 0], normals[:, 1])
    order = np.argsort(phi)
    cut = np.nonzero(np.diff(phi[order]) > SAME_FACET)[0] + 1
    facets = np.split(order, cut)
    if len(facets) > 1 and phi[order[0]] + 2 * math.pi - phi[order[-1]] <= SAME_FACET:
        facets = [np.concatenate([facets[-1], facets[0]])] + facets[1:-1]
    count = len(facets)
    if count < MIN_FACETS:
        return None
    pts = [np.stack([t[idx[f]] @ right, t[idx[f]] @ front], axis=-1) for f in facets]   # (m, 3, 2)
    N = np.array([np.average(normals[f], axis=0, weights=area[idx[f]]) for f in facets])
    N /= np.linalg.norm(N, axis=1)[:, None]
    d = np.array([float(np.mean(p @ N[k])) for k, p in enumerate(pts)])
    if any(np.abs(p @ N[k] - d[k]).max() > FLATNESS for k, p in enumerate(pts)):
        return None
    angle = np.arctan2(N[:, 0], N[:, 1])
    sort = np.argsort(angle)
    angle = angle[sort]
    step = np.diff(np.append(angle, angle[0] + 2 * math.pi))       # step[i]: facet i to the next
    full = step.max() <= OPEN_GAP
    if full:
        # the seam at the edge nearest to the back
        mid = angle + step / 2.0
        first = (int(np.argmin(np.abs(np.angle(np.exp(1j * (mid - math.pi)))))) + 1) % count
    else:
        if (step > OPEN_GAP).sum() != 1:
            return None
        first = (int(np.argmax(step)) + 1) % count
        if 2 * math.pi - step.max() < MIN_ARC:
            return None
    seq = np.roll(sort, -first)
    N, d, pts, facets = N[seq], d[seq], [pts[k] for k in seq], [facets[k] for k in seq]

    def corner(i, j):
        return np.linalg.solve(np.array([N[i], N[j]]), np.array([d[i], d[j]]))

    def end(k, pick):
        along = np.array([N[k, 1], -N[k, 0]])
        return N[k] * d[k] + along * pick(pts[k] @ along)

    try:
        inner = [corner(k, k + 1) for k in range(count - 1)]
        if full:
            seam = corner(count - 1, 0)
            P = np.array([seam] + inner + [seam])
        else:
            P = np.array([end(0, np.min)] + inner + [end(count - 1, np.max)])
    except np.linalg.LinAlgError:
        return None
    # the facet edges of a cylinder lie on one circle
    A = np.column_stack([2 * P, np.ones(len(P))])
    cx, cy, c = np.linalg.lstsq(A, (P ** 2).sum(axis=1), rcond=None)[0]
    center = np.array([cx, cy])
    radius = math.sqrt(max(c + cx * cx + cy * cy, 0.0))
    if radius <= 0 or np.abs(np.linalg.norm(P - center, axis=1) - radius).max() > max(FLATNESS, 0.002 * radius):
        return None
    chord = np.diff(P, axis=0)
    length = np.linalg.norm(chord, axis=1)
    if length.min() < 1e-6:
        return None
    along = chord / length[:, None]
    if np.any(np.einsum("ij,ij->i", (P[:-1] + P[1:]) / 2.0 - center, N) <= 0):
        return None                                    # a hole: only the outside is offered
    if np.any(along[:, 0] * N[:, 1] - along[:, 1] * N[:, 0] <= 0):
        return None
    edges = np.concatenate([[0.0], np.cumsum(length)])
    edges -= edges[-1] / 2.0

    def miter(i, j):
        return (N[i] + N[j]) / (1.0 + float(N[i] @ N[j]))

    mid = [miter(k, k + 1) for k in range(count - 1)]
    ends = [miter(count - 1, 0)] * 2 if full else [N[0], N[-1]]
    M = np.array([ends[0]] + mid + [ends[1]])

    tris = []
    for k, f in enumerate(facets):
        u = edges[k] + (pts[k] - P[k]) @ along[k]
        v = t[idx[f]] @ axis
        uv = np.stack([np.clip(u, edges[k], edges[k + 1]), v], axis=-1)
        tris.extend(shapely.polygons(np.concatenate([uv, uv[:, :1]], axis=1)))
    tris = np.array(tris)
    region = shapely.union_all(tris[shapely.area(tris) > 1e-12], grid_size=GRID)
    region = region.buffer(FLATNESS / 5, join_style=2).buffer(-FLATNESS / 5, join_style=2)
    if full:
        y0, y1 = region.bounds[1], region.bounds[3]
        region = region.intersection(shapely.box(edges[0] + SEAM, y0 - 1, edges[-1] - SEAM, y1 + 1))
    region = shapely.set_precision(region, GRID)
    wrap = Wrap(None, right, front, axis, edges, P, M, radius)
    wrap.center = cx * right + cy * front
    wrap.points = P - center
    return wrap, region, full


def _upright(rot):
    """(axis, front, right) of the plate's vertical in object coordinates, or None."""
    try:
        inverse = np.linalg.inv(rot)
    except np.linalg.LinAlgError:
        return None
    axis = inverse @ np.array([0.0, 0.0, 1.0])
    axis /= np.linalg.norm(axis)
    front = inverse @ np.array([0.0, -1.0, 0.0])
    front -= axis * float(front @ axis)
    front /= np.linalg.norm(front)
    return axis, front, np.cross(axis, front)


def find(t, n, area, rot, min_area):
    """
    [(Wrap, Polygon, triangle indices)] of the outer cylinders whose axis
    stands upright on the plate. t: (m, 3, 3) triangles with their unit
    normals n and areas; rot: the object's 3x3 placement on the plate.
    """
    got = _upright(rot)
    if got is None:
        return []
    axis, front, right = got
    side = np.nonzero(np.abs(n @ axis) < 0.01)[0]
    if len(side) < MIN_FACETS:
        return []
    found = []
    for idx in _patches(t, n, side):
        if len(idx) < MIN_FACETS or area[idx].sum() < min_area:
            continue
        got = _unroll(t, n, area, idx, right, front, axis)
        if got is None:
            continue
        wrap, region, full = got
        wrap.full = full
        polys = [p for p in polygons_of(region) if p.area >= min_area]
        if polys:
            found.append((wrap, max(polys, key=lambda p: p.area), idx))
    return found


def _unroll_cone(t, n, area, idx, right, front, axis):
    """(Cone, region) of one smooth patch, or None when it is not an outer cone."""
    tilt = n[idx] @ axis
    if np.abs(tilt - np.average(tilt, weights=area[idx])).max() > 0.02:
        return None
    phi = np.arctan2(n[idx] @ right, n[idx] @ front)
    order = np.argsort(phi)
    cut = np.nonzero(np.diff(phi[order]) > SAME_FACET)[0] + 1
    facets = np.split(order, cut)
    if len(facets) > 1 and phi[order[0]] + 2 * math.pi - phi[order[-1]] <= SAME_FACET:
        facets = [np.concatenate([facets[-1], facets[0]])] + facets[1:-1]
    count = len(facets)
    if count < MIN_FACETS:
        return None
    pts = [t[idx[f]].reshape(-1, 3) for f in facets]
    N = np.array([np.average(n[idx[f]], axis=0, weights=area[idx[f]]) for f in facets])
    N /= np.linalg.norm(N, axis=1)[:, None]
    d = np.array([float(np.mean(p @ N[k])) for k, p in enumerate(pts)])
    if any(np.abs(p @ N[k] - d[k]).max() > FLATNESS for k, p in enumerate(pts)):
        return None
    # all the facet planes of a cone go through its apex
    apex = np.linalg.lstsq(N, d, rcond=None)[0]
    if np.abs(N @ apex - d).max() > 2 * FLATNESS:
        return None
    angle = np.arctan2(N @ right, N @ front)
    sort = np.argsort(angle)
    angle = angle[sort]
    step = np.diff(np.append(angle, angle[0] + 2 * math.pi))
    full = step.max() <= OPEN_GAP
    if full:
        mid = angle + step / 2.0
        first = (int(np.argmin(np.abs(np.angle(np.exp(1j * (mid - math.pi)))))) + 1) % count
    else:
        if (step > OPEN_GAP).sum() != 1:
            return None
        first = (int(np.argmax(step)) + 1) % count
        if 2 * math.pi - step.max() < MIN_ARC:
            return None
    seq = np.roll(sort, -first)
    N, pts, facets = N[seq], [pts[k] for k in seq], [facets[k] for k in seq]
    middle = np.array([p.mean(axis=0) for p in pts]) - apex
    radial = middle - np.outer(middle @ axis, axis)
    if np.any(np.einsum("ij,ij->i", radial, N) <= 0):
        return None                                    # a hole: only the outside is offered
    below = middle @ axis < 0
    if not (below.all() or not below.any()):
        return None
    down = 1.0 if below.all() else -1.0

    def corner(i, j):
        e = np.cross(N[i], N[j])
        e /= np.linalg.norm(e)
        return e if float(e @ (middle[i] + middle[j])) > 0 else -e

    def end(k, pick):
        """The ray through the outermost vertex of an end facet, left (argmin) or right (argmax)."""
        flat_n = np.array([float(N[k] @ right), float(N[k] @ front)])
        flat_n /= np.linalg.norm(flat_n)
        along = flat_n[1] * right - flat_n[0] * front
        ahead = middle[k] / np.linalg.norm(middle[k])
        q = pts[k] - apex
        q = q[np.linalg.norm(q, axis=1) > 1e-6]
        e = q[pick(np.arctan2(q @ along, q @ ahead))]
        return e / np.linalg.norm(e)

    inner = [corner(k, k + 1) for k in range(count - 1)]
    if full:
        seam = corner(count - 1, 0)
        E = np.array([seam] + inner + [seam])
    else:
        E = np.array([end(0, np.argmin)] + inner + [end(count - 1, np.argmax)])
    slant = E @ axis
    if np.ptp(slant) > 0.01:                           # the edges of a round cone lean alike
        return None
    turn = np.arccos(np.clip(np.einsum("ij,ij->i", E[:-1], E[1:]), -1.0, 1.0))
    if turn.min() < 1e-6:
        return None
    angles = np.concatenate([[0.0], np.cumsum(turn)])
    angles -= angles[-1] / 2.0

    def miter(i, j):
        return (N[i] + N[j]) / (1.0 + float(N[i] @ N[j]))

    mid = [miter(k, k + 1) for k in range(count - 1)]
    ends = [miter(count - 1, 0)] * 2 if full else [N[0], N[-1]]
    M = np.array([ends[0]] + mid + [ends[1]])
    cone = Cone(apex, right, front, axis, angles, E, M, down, 0.0)
    flat = cone.flat()
    tris = []
    for k, f in enumerate(facets):
        q = (t[idx[f]] - apex).reshape(-1, 3)
        ab = np.linalg.lstsq(np.column_stack([E[k], E[k + 1]]), q.T, rcond=None)[0]
        uv = (ab.T @ flat[k:k + 2]).reshape(-1, 3, 2)
        tris.extend(shapely.polygons(np.concatenate([uv, uv[:, :1]], axis=1)))
    tris = np.array(tris)
    region = shapely.union_all(tris[shapely.area(tris) > 1e-12], grid_size=GRID)
    region = region.buffer(FLATNESS / 5, join_style=2).buffer(-FLATNESS / 5, join_style=2)
    reach = float(np.linalg.norm(t[idx].reshape(-1, 3) - apex, axis=1).max())
    # parts of some height would run into each other at the apex
    region = region.difference(shapely.Point(0, 0).buffer(APEX))
    if full:
        for e in (flat[0], flat[-1]):
            region = region.difference(shapely.LineString([(0, 0), tuple(e * reach * 1.1)]).buffer(SEAM, cap_style=2))
    region = shapely.set_precision(region, GRID)
    cone.radius = float(np.mean([np.linalg.norm(r - (r @ axis) * axis) for r in middle]))
    return cone, region


def find_cones(t, n, area, rot, min_area):
    """find() for the outer cones whose axis stands upright on the plate."""
    got = _upright(rot)
    if got is None:
        return []
    axis, front, right = got
    tilt = np.abs(n @ axis)
    side = np.nonzero((tilt >= 0.01) & (tilt <= MAX_SLOPE))[0]
    if len(side) < MIN_FACETS:
        return []
    found = []
    for idx in _patches(t, n, side):
        if len(idx) < MIN_FACETS or area[idx].sum() < min_area:
            continue
        got = _unroll_cone(t, n, area, idx, right, front, axis)
        if got is None:
            continue
        cone, region = got
        polys = [p for p in polygons_of(region) if p.area >= min_area]
        if polys:
            found.append((cone, max(polys, key=lambda p: p.area), idx))
    return found
