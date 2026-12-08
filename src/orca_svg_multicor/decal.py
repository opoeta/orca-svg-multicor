# -*- coding: utf-8 -*-
"""
A design projected on any shape from one side, like a decal, as paint.

The "surface" offered is the object seen from the front, the back, a side or
the top: a flat sheet in front of it, where the design is placed as on a face.
Applying writes OrcaSlicer's color painting: each triangle of the object that
the design touches, and that is the first thing seen from that side, gets a
paint code, subdividing it (as Orca's brush does) along the color borders.
The mesh itself is not changed.

The code of a triangle is OrcaSlicer's TriangleSelector serialization: a tree,
one hex digit per node, written last digit first. A leaf is a filament number
(0: not painted); a node splits 1, 2 or 3 sides at their middles.
"""

import base64
import struct
import zlib

import numpy as np
import shapely

from .faces import Face, _frame, _screen, _turn, _view_turn

VIEWS = (("front", (0, -1, 0)), ("back", (0, 1, 0)), ("left", (-1, 0, 0)),
         ("right", (1, 0, 0)), ("top", (0, 0, 1)))
MIN_FACING = 0.15             # cosine: triangles seen nearly edge-on are left alone
RESOLUTION = 0.25             # mm: color borders are split down to edges this short
MAX_DEPTH = 10
STRETCHED = 0.5               # cosine: here the design comes out twice as long, or more
PICTURE = 600                 # px: the longer side of the relief picture
PROGRESS_EVERY = 4000         # triangles between progress reports (a chance to cancel)


def is_decal(face):
    return face.direction.startswith("decal_")


def views(V, world, first_id):
    """The decal surfaces of the mesh V: the box of the object seen from each side."""
    V = np.asarray(V, dtype=float)
    matrix = np.asarray(world, dtype=float) if world is not None else np.eye(4)
    rot = matrix[:3, :3]
    try:
        inverse = np.linalg.inv(rot)
    except np.linalg.LinAlgError:
        return []
    out = []
    for name, side in VIEWS:
        normal = inverse @ np.array(side, dtype=float)
        u, v, normal = _frame(normal)
        x, y, depth = V @ u, V @ v, V @ normal
        w, h = x.max() - x.min(), y.max() - y.min()
        if w <= 0 or h <= 0:
            continue
        f = Face()
        f.normal, f.u, f.v, f.wrap = normal, u, v, None
        f.origin = (x.max() + x.min()) / 2 * u + (y.max() + y.min()) / 2 * v + depth.max() * normal
        f.polygon = shapely.geometry.polygon.orient(shapely.box(-w / 2, -h / 2, w / 2, h / 2), 1.0)
        f.area, f.size = float(w * h), (float(w), float(h))
        f.id = first_id + len(out)
        f.inner, f.direction = False, "decal_" + name
        f.height = float((matrix @ np.append(f.origin, 1.0))[2])
        k, f.view = _view_turn(rot, f.u, f.v)
        _turn(f, k)
        f.seen, f.sides = _screen(rot, f.normal)
        out.append(f)
    return out


# ----------------------------------------------------------------------------
# what the page shows under the design
# ----------------------------------------------------------------------------
def _png(rgba):
    h, w = rgba.shape[:2]
    raw = b"".join(b"\0" + rgba[j].tobytes() for j in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def relief(face, V, F):
    """
    {"relief": data URI} of a decal face: the object (V, F) seen from that
    side, shaded; orange where the design stretches, red where it is not
    painted (seen nearly edge-on). It covers the face's rectangle.
    """
    basis = np.stack([face.u, face.v, face.normal], axis=1)
    pts = ((np.asarray(V, dtype=float) - face.origin) @ basis)[np.asarray(F)]
    normal = np.cross(pts[:, 1] - pts[:, 0], pts[:, 2] - pts[:, 0])
    length = np.linalg.norm(normal, axis=1)
    front = (length > 1e-12) & (normal[:, 2] > 0)
    pts, facing = pts[front], normal[front, 2] / length[front]
    if not len(pts):
        return {}
    depth = _Depth(pts, face.polygon.bounds, finest=0.02, cells=float(PICTURE))
    who = depth.who[::-1]                                   # the picture's first row is the top
    shown = who >= 0
    c = facing[who[shown]]
    gray = 70 + 160 * c
    color = np.stack([gray, gray, gray], axis=1)
    for limit, tint in ((STRETCHED, (255, 150, 30)), (MIN_FACING, (220, 50, 50))):
        color[c < limit] = color[c < limit] * 0.35 + np.array(tint) * 0.65
    rgba = np.zeros(who.shape + (4,), dtype=np.uint8)
    rgba[shown, :3] = color.astype(np.uint8)
    rgba[shown, 3] = 255
    return {"relief": "data:image/png;base64," + base64.b64encode(_png(rgba)).decode("ascii")}


# ----------------------------------------------------------------------------
# the paint code
# ----------------------------------------------------------------------------
def decode(code):
    """Tree of a paint string: a filament number, or (sides, special, [children])."""
    digits = iter(int(c, 16) for c in reversed(code))

    def node():
        d = next(digits)
        sides, high = d & 3, d >> 2
        if sides:
            children = [None] * (sides + 1)
            for i in range(sides, -1, -1):
                children[i] = node()
            return sides, high, children
        if high < 3:
            return high
        more = next(digits)
        return more + 3 if more < 15 else 18 + next(digits)

    return node()


def encode(tree):
    """The paint string of a tree; "" when nothing is painted."""
    if tree == 0:
        return ""
    out = []

    def node(t):
        if isinstance(t, tuple):
            sides, special, children = t
            out.append(sides | special << 2)
            for child in reversed(children):
                node(child)
        elif t < 3:
            out.append(t << 2)
        else:
            out.append(12)
            out.extend([t - 3] if t < 18 else [15, t - 18])

    node(tree)
    return "".join("%X" % d for d in reversed(out))


def children(tri, sides, special):
    """The corners of the children of a split triangle, as OrcaSlicer builds them."""
    a, b, c = (tri[(special + i) % 3] for i in range(3))
    if sides == 1:
        m = (b + c) / 2
        return [(a, b, m), (m, c, a)]
    if sides == 2:
        ab, ac = (a + b) / 2, (a + c) / 2
        return [(a, ab, ac), (ab, b, ac), (b, c, ac)]
    ab, bc, ca = (a + b) / 2, (b + c) / 2, (c + a) / 2
    return [(a, ab, ca), (ab, b, bc), (bc, c, ca), (ab, bc, ca)]


def leaves(tri, tree):
    """[(corners, filament)] of the pieces a paint tree splits the triangle into."""
    if not isinstance(tree, tuple):
        return [(tri, tree)]
    sides, special, kids = tree
    return [leaf for c, k in zip(children(tri, sides, special), kids) for leaf in leaves(c, k)]


# ----------------------------------------------------------------------------
# projecting
# ----------------------------------------------------------------------------
class _Depth:
    """What is seen first from the face's side, on a grid over the design."""

    def __init__(self, pts, box, finest=RESOLUTION, cells=1200.0, progress=None):
        """pts: (n, 3, 3) triangles as (x, y, depth) in the face's frame; progress(fraction) now and then."""
        x0, y0, x1, y1 = box
        self.step = max(finest, max(x1 - x0, y1 - y0) / cells)
        self.x0, self.y0 = x0, y0
        nx = int((x1 - x0) / self.step) + 1
        ny = int((y1 - y0) / self.step) + 1
        self.z = np.full((ny, nx), -np.inf)
        self.who = np.full((ny, nx), -1)
        self.pts = pts
        lo, hi = pts[:, :, :2].min(axis=1), pts[:, :, :2].max(axis=1)
        near = np.nonzero((hi[:, 0] >= x0) & (lo[:, 0] <= x1) & (hi[:, 1] >= y0) & (lo[:, 1] <= y1))[0]
        for k, i in enumerate(near.tolist()):
            if progress is not None and not k % PROGRESS_EVERY:
                progress(k / len(near))
            i0 = max(int(np.ceil((lo[i, 0] - x0) / self.step - 0.5)), 0)
            i1 = min(int((hi[i, 0] - x0) / self.step - 0.5), nx - 1)
            j0 = max(int(np.ceil((lo[i, 1] - y0) / self.step - 0.5)), 0)
            j1 = min(int((hi[i, 1] - y0) / self.step - 0.5), ny - 1)
            if i1 < i0 or j1 < j0:
                continue
            gx = x0 + (np.arange(i0, i1 + 1) + 0.5) * self.step
            gy = y0 + (np.arange(j0, j1 + 1) + 0.5) * self.step
            w = self._weights(pts[i], gx[None, :], gy[:, None])
            if w is None:
                continue
            z = sum(wk * pts[i, k, 2] for k, wk in enumerate(w))
            inside = (w[0] >= -1e-9) & (w[1] >= -1e-9) & (w[2] >= -1e-9)
            window = self.z[j0:j1 + 1, i0:i1 + 1]
            wins = inside & (z > window)
            window[wins] = z[wins]
            self.who[j0:j1 + 1, i0:i1 + 1][wins] = i

    @staticmethod
    def _weights(tri, x, y):
        (ax, ay), (bx, by), (cx, cy) = tri[:, :2]
        area = (bx - ax) * (cy - ay) - (cx - ax) * (by - ay)
        if abs(area) < 1e-12:
            return None
        wb = ((x - ax) * (cy - ay) - (cx - ax) * (y - ay)) / area
        wc = ((bx - ax) * (y - ay) - (x - ax) * (by - ay)) / area
        return 1.0 - wb - wc, wb, wc

    def hidden(self, tri):
        """
        (some, all) of the triangle (3 corners x, y, depth) behind something,
        on the grid points it covers: an occluder in the middle of a large
        triangle counts. Smaller than the grid: what its middle says.
        """
        t = np.array(tri)
        x0, y0, step = self.x0, self.y0, self.step
        lo, hi = t[:, :2].min(axis=0), t[:, :2].max(axis=0)
        i0 = max(int(np.ceil((lo[0] - x0) / step - 0.5)), 0)
        i1 = min(int(np.floor((hi[0] - x0) / step - 0.5)), self.z.shape[1] - 1)
        j0 = max(int(np.ceil((lo[1] - y0) / step - 0.5)), 0)
        j1 = min(int(np.floor((hi[1] - y0) / step - 0.5)), self.z.shape[0] - 1)
        if i1 >= i0 and j1 >= j0:
            gx = x0 + (np.arange(i0, i1 + 1) + 0.5) * step
            gy = y0 + (np.arange(j0, j1 + 1) + 0.5) * step
            w = self._weights(t, gx[None, :], gy[:, None])
            inside = None if w is None else (w[0] >= 0) & (w[1] >= 0) & (w[2] >= 0)
            if inside is not None and inside.any():
                z = w[0] * t[0, 2] + w[1] * t[1, 2] + w[2] * t[2, 2]
                behind = self.z[j0:j1 + 1, i0:i1 + 1][inside] > z[inside] + 0.05
                return bool(behind.any()), bool(behind.all())
        gone = not self.seen(t.mean(axis=0))
        return gone, gone

    def seen(self, p):
        """Is the point (x, y, depth) the first surface there?"""
        i = int((p[0] - self.x0) / self.step)
        j = int((p[1] - self.y0) / self.step)
        if not (0 <= j < self.who.shape[0] and 0 <= i < self.who.shape[1]):
            return True
        other = self.who[j, i]
        if other < 0:
            return True
        w = self._weights(self.pts[other], p[0], p[1])
        if w is None or min(w) < -1e-6:                      # the one in front there does not reach the point
            return True
        return float(np.dot(w, self.pts[other, :, 2])) <= p[2] + 0.05


class Painter:
    """
    The paint codes of an object's triangles for one design on a decal face.
    regions: {filament: shapely geometry in the face's frame}; V, F: the whole
    object, which hides what is behind it.
    """

    def __init__(self, face, regions, V, F, progress=None):
        """progress(fraction): reported while seeing what hides what (first half) and painting (second)."""
        self.progress = progress or (lambda f: None)
        self.basis = np.stack([face.u, face.v, face.normal], axis=1)
        self.origin = face.origin
        self.regions = [(n, g) for n, g in regions.items() if not g.is_empty]
        self.design = shapely.union_all([g for _n, g in self.regions])
        shapely.prepare(self.design)
        for _n, g in self.regions:
            shapely.prepare(g)
        self.box = self.design.bounds
        pts = ((np.asarray(V, dtype=float) - self.origin) @ self.basis)[np.asarray(F)]
        self.depth = _Depth(pts, self.box, progress=lambda f: self.progress(0.5 * f))
        self.painted = {n: 0 for n, _g in self.regions}      # leaves per filament

    def codes(self, V, F, old, mirrored=False):
        """
        New paint strings of the triangles (V, F), F with its corners in the
        file's order (the codes depend on it; `mirrored`: seen from inside that
        way); old: their present strings. Returns {index: string} of those that
        change.
        """
        pts = (np.asarray(V, dtype=float) - self.origin) @ self.basis
        tris = pts[F]
        normal = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        if mirrored:
            normal = -normal
        length = np.linalg.norm(normal, axis=1)
        x0, y0, x1, y1 = self.box
        lo, hi = tris[:, :, :2].min(axis=1), tris[:, :, :2].max(axis=1)
        near = np.nonzero((normal[:, 2] > MIN_FACING * length) & (length > 1e-12) &
                          (hi[:, 0] >= x0) & (lo[:, 0] <= x1) & (hi[:, 1] >= y0) & (lo[:, 1] <= y1))[0]
        out = {}
        for k, i in enumerate(near.tolist()):
            if not k % (PROGRESS_EVERY // 4):
                self.progress(0.5 + 0.5 * k / len(near))
            tree = decode(old[i]) if old[i] else 0
            new = self._paint((tris[i, 0], tris[i, 1], tris[i, 2]), tree, 0)
            if new != tree:
                out[i] = encode(new)
        return out

    def _paint(self, tri, tree, depth):
        if isinstance(tree, tuple):                          # painted before: keep its splits
            sides, special, kids = tree
            return sides, special, [self._paint(c, k, depth + 1)
                                    for c, k in zip(children(tri, sides, special), kids)]
        a, b, c = tri
        shape = shapely.Polygon([a[:2], b[:2], c[:2]])
        if not self.design.intersects(shape):
            return tree
        split = (depth < MAX_DEPTH and
                 max(np.linalg.norm(a - b), np.linalg.norm(b - c), np.linalg.norm(c - a)) > RESOLUTION)
        some, all_of_it = self.depth.hidden(tri)
        if all_of_it:
            return tree
        if not some:
            for n, g in self.regions:
                if g.contains(shape):
                    self.painted[n] += 1
                    return n
        if split:
            kids = [self._paint(k, tree, depth + 1) for k in children(tri, 3, 0)]
            if all(not isinstance(k, tuple) and k == kids[0] for k in kids):
                return kids[0]
            return 3, 0, kids
        middle = (a + b + c) / 3
        if self.depth.seen(middle):
            point = shapely.Point(middle[0], middle[1])
            for n, g in self.regions:
                if g.intersects(point):
                    self.painted[n] += 1
                    return n
        return tree
