# -*- coding: utf-8 -*-
"""
A picture turned into a flat-color SVG: how images (PNG, JPG) and typed text
come in. The page draws them on a canvas and sends the pixels, so nothing here
decodes files or fonts.
"""

import numpy as np
import shapely

MAX_SIDE = 1600            # px
MAX_COLORS = 16
SMOOTH_PX = 1.2            # the pixel staircase is straightened up to this far
CLOSE = 24.0               # RGB distance under which two colors are one
MIN_SHARE = 0.01           # of the solid pixels: less is not a color of its own


def _clusters(rgb, n):
    """(centers, label of each pixel) of the pixels rgb (m, 3), at most n colors."""
    key = ((rgb[:, 0] >> 3).astype(np.int32) << 10) | ((rgb[:, 1] >> 3).astype(np.int32) << 5) | (rgb[:, 2] >> 3)
    _keys, bucket, count = np.unique(key, return_inverse=True, return_counts=True)
    bucket = bucket.reshape(-1)
    mean = np.stack([np.bincount(bucket, weights=rgb[:, i]) for i in range(3)], axis=1) / count[:, None]
    centers = mean[[int(np.argmax(count))]]
    while len(centers) < n:                          # the next: common, and far from those taken
        far = np.min(np.linalg.norm(mean[:, None] - centers[None], axis=2), axis=1)
        best = int(np.argmax(np.where(far > CLOSE, far * np.sqrt(count), -1.0)))
        if far[best] <= CLOSE:
            break
        centers = np.vstack([centers, mean[best]])
    for _ in range(12):
        near = np.argmin(np.linalg.norm(mean[:, None] - centers[None], axis=2), axis=1)
        for k in range(len(centers)):
            mine = near == k
            if mine.any():
                centers[k] = np.average(mean[mine], axis=0, weights=count[mine])
    near = np.argmin(np.linalg.norm(mean[:, None] - centers[None], axis=2), axis=1)
    # a color of almost no pixels (edge blends, JPEG noise) goes to the nearest real one
    share = np.bincount(near, weights=count, minlength=len(centers)) / count.sum()
    centers = centers[share >= MIN_SHARE]
    near = np.argmin(np.linalg.norm(mean[:, None] - centers[None], axis=2), axis=1)
    return centers, near[bucket]


def _majority(labels, n):
    """Each pixel takes the label most of its 3x3 neighborhood has: no stray pixels."""
    pad = np.pad(labels, 1, mode="edge")
    votes = np.zeros((n + 1,) + labels.shape, dtype=np.uint8)
    for k in range(n + 1):
        mine = (pad == k - 1).astype(np.uint8)       # k 0: transparent
        for dy in range(3):
            for dx in range(3):
                votes[k] += mine[dy:dy + labels.shape[0], dx:dx + labels.shape[1]]
        votes[k] += mine[1:-1, 1:-1]                 # a tie keeps the pixel's own
    return votes.argmax(axis=0) - 1


def _area(mask):
    """The pixels of mask as one geometry, with a vertex at every pixel corner of its boundary."""
    edge = np.diff(np.pad(mask.astype(np.int8), ((0, 0), (1, 1))), axis=1)
    y, x0 = np.nonzero(edge == 1)
    x1 = np.nonzero(edge == -1)[1]                   # both in row order: they pair up
    return shapely.segmentize(shapely.union_all(shapely.box(x0, y, x1, y + 1)), 1.0)


def trace(rgba, width, height, colors):
    """[("#rrggbb", geometry in pixels, y down)] of a picture's raw RGBA bytes."""
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE) or len(rgba) != width * height * 4:
        raise ValueError("bad picture")
    n = max(1, min(MAX_COLORS, int(colors)))
    px = np.frombuffer(rgba, np.uint8).reshape(height, width, 4)
    solid = px[:, :, 3] >= 128
    if not solid.any():
        return []
    centers, which = _clusters(px[solid][:, :3], n)
    labels = np.full(solid.shape, -1)
    labels[solid] = which
    if len(centers) > 1:                             # one color (text): strokes as drawn
        labels = _majority(labels, len(centers))
    used = [k for k in range(len(centers)) if (labels == k).any()]
    shapes = [_area(labels == k) for k in used]
    if hasattr(shapely, "coverage_simplify"):        # shapely 2.1: neighbors keep sharing edges
        shapes = shapely.coverage_simplify(shapes, SMOOTH_PX)
    return [("#%02x%02x%02x" % tuple(int(round(v)) for v in centers[k]), g)
            for k, g in zip(used, shapes) if not g.is_empty]


def to_svg(shapes, width, height, width_mm):
    """The SVG document of trace()'s result, `width_mm` wide."""
    def ring(r):
        pts = shapely.get_coordinates(r)[:-1]
        return "M" + "L".join("%g %g" % (round(x, 2), round(y, 2)) for x, y in pts) + "Z"

    paths = []
    for color, g in shapes:
        d = "".join(ring(r) for p in shapely.get_parts(g) for r in [p.exterior, *p.interiors])
        paths.append('<path fill="%s" fill-rule="evenodd" d="%s"/>' % (color, d))
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%.3fmm" height="%.3fmm" viewBox="0 0 %d %d">%s</svg>\n'
            % (width_mm, width_mm * height / width, width, height, "".join(paths)))
