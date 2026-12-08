# -*- coding: utf-8 -*-
"""
High level pipeline, independent of OrcaSlicer (tests and the dev server use
it directly):

    analyze(svg, options)                      -> colors, preview, warnings
    generate(svg, out_dir, options, choices)   -> new 3MF (+ STL per color)
    apply_to_project(svg, project, object_id, out, options, choices)

`choices` is what the user decided per color:
    {"#rrggbb": {"name": str, "filament": int, "enabled": bool}}

Messages go through a Reporter as (i18n key, params), so the caller decides
the language.
"""

import copy
import math
import os
import threading

import numpy as np
import segno

from . import colors as C
from . import geometry as G
from . import mesh as M
from .errors import Cancelled, EngineError, ProjectError, SvgError
from .geometry import Frame
from .i18n import Translator
from .options import Options, _i
import shapely

from . import decal
from . import raster
from .faces import (area_at, context_dict, default_face, onto, paint, place, planar_faces, silhouettes)
from .project3mf import Project
from .svgread import read_svg
from .threemf import Part, write_3mf, write_orca_objects

__all__ = ["Options", "Reporter", "analyze", "generate", "apply_to_project",
           "Cancelled", "SvgError", "ProjectError", "EngineError"]


class Reporter:
    """Default reporter: collects messages, never cancels."""

    def __init__(self):
        self.messages = []

    def progress(self, fraction, key=None, **params):
        pass

    def log(self, key, **params):
        self.messages.append(("info", key, params))

    def warn(self, key, **params):
        self.messages.append(("warn", key, params))


# ----------------------------------------------------------------------------
# cache: analyzing and then generating the same file must not redo the work
# ----------------------------------------------------------------------------
_cache_lock = threading.Lock()
_doc_cache = {}
_region_cache = {}
_result_cache = {}       # merged, reduced and cleaned colors
_CACHE_MAX = 4


def _file_key(path):
    st = os.stat(path)
    return (os.path.abspath(path), st.st_mtime_ns, st.st_size)


def _remember(store, key, value):
    with _cache_lock:
        store[key] = value
        while len(store) > _CACHE_MAX:
            store.pop(next(iter(store)))


def load_document(path, include_strokes=True, hidden_layers=()):
    """The SVG at `path`, read once; without the paint of `hidden_layers`."""
    if not path or not os.path.isfile(path):
        raise EngineError("error.no_svg")
    key = (_file_key(path), bool(include_strokes))
    with _cache_lock:
        doc = _doc_cache.get(key)
    if doc is None:
        doc = read_svg(path, include_strokes=include_strokes)
        doc.cache_key = key
        _remember(_doc_cache, key, doc)
    return doc.without_layers(hidden_layers)


def scale_for(doc, opts):
    """mm per SVG pixel for the chosen size."""
    w, h = doc.size_px
    if opts.size_mode == "original":
        return doc.unit_mm
    if opts.size_mode == "height":
        return opts.size_mm / h
    return opts.size_mm / w


def _geometry_key(doc, scale, opts):
    return (getattr(doc, "cache_key", None) or ("doc", id(doc)), round(scale, 9),
            opts.include_strokes, opts.step_mm, opts.precision_mm, opts.min_area_mm2)


def _raw_regions(doc, scale, opts, rep):
    """Every color of the drawing as visible regions, in mm centered on 0 (cached)."""
    key = _geometry_key(doc, scale, opts)
    with _cache_lock:
        cached = _region_cache.get(key)
    if cached is None:
        frame = Frame.for_bbox(doc.bbox, scale)
        rep.progress(0.02, "progress.reading")

        def geo_progress(f):
            rep.progress(0.05 + 0.75 * f, "progress.geometry")

        regions = G.color_regions(doc, frame, step_mm=opts.step_mm,
                                  tolerance=opts.precision_mm,
                                  min_area=opts.min_area_mm2,
                                  progress=geo_progress)
        _remember(_region_cache, key, regions)
        cached = regions
    regions = dict(cached)
    if not regions:
        raise EngineError("error.no_regions")
    return regions


def process(doc, scale, opts, rep=None):
    """
    Runs the geometry for `doc` at `scale` and merges/reduces the colors.
    Returns (regions, mapping, raw_count) with regions in mm centered on 0.
    """
    rep = rep or Reporter()
    regions = _raw_regions(doc, scale, opts, rep)
    raw = len(regions)
    rep.progress(0.82, "progress.colors")
    key = (_geometry_key(doc, scale, opts), opts.merge_tolerance, opts.max_colors,
           opts.min_detail_mm)
    with _cache_lock:
        done = _result_cache.get(key)
    if done is not None:
        _warn_thin(rep, done[2], opts)
        return _mirrored(done[0], opts), done[1], raw
    regions, map1 = C.merge_similar(regions, opts.merge_tolerance)
    regions, map2 = C.reduce_colors(regions, opts.max_colors)
    mapping = C.chain_mappings(map1, map2)
    moved = 0.0
    if opts.min_detail_mm > 0:
        rep.progress(0.84, "progress.details")
        before = {c: sum(p.area for p in ps) for c, ps in regions.items()}
        regions = G.absorb_thin(regions, opts.min_detail_mm, opts.min_area_mm2)
        lost = sum(max(0.0, a - sum(p.area for p in regions.get(c, ()))) for c, a in before.items())
        moved = lost / (sum(before.values()) or 1.0)
        if not regions:
            raise EngineError("error.no_regions")
    _remember(_result_cache, key, (regions, mapping, moved))
    _warn_thin(rep, moved, opts)
    return _mirrored(regions, opts), mapping, raw


def _warn_thin(rep, moved, opts):
    """Says so when a good part of the drawing is too fine for the nozzle."""
    if moved >= 0.03:
        rep.warn("warn.thin", percent=round(100 * moved), width="%g" % opts.min_detail_mm)


def _mirrored(regions, opts):
    """The regions, mirrored left to right when the page asks for it."""
    if not opts.mirror:
        return dict(regions)
    from shapely.affinity import scale as _scale
    from shapely.geometry.polygon import orient
    return {c: [orient(_scale(p, -1.0, 1.0, origin=(0, 0)), 1.0) for p in polys]
            for c, polys in regions.items()}


def ordered(regions):
    """Colors by decreasing area: the dominant color usually is the base."""
    return sorted(regions, key=lambda c: -G.total_area(regions[c]))


def default_name(tr, index, color):
    return f"{index}-{tr.color_name(C.color_name_key(color))}"


def _default_filaments(order, filaments):
    """Suggested filament per color: closest known color, else 1, 2, 3..."""
    suggestion = C.match_filaments(order, filaments or [])
    count = len(filaments or [])
    out = {}
    for i, c in enumerate(order, start=1):
        if c in suggestion:
            out[c] = suggestion[c]
        else:
            n = ((i - 1) % count) + 1 if count else i
            out[c] = (n, None)
    return out


LEVELS_UPTO = 12


def color_choices(doc, scale, opts, rep=None, upto=LEVELS_UPTO):
    """
    The drawing with 2, 3 ... `upto` colors, for choosing how many: one
    preview with a path per color, and for each count the color each one
    becomes and the share of every part. None when there is nothing to choose.
    """
    rep = rep or Reporter()
    regions = _raw_regions(doc, scale, opts, rep)
    regions, _ = C.merge_similar(regions, opts.merge_tolerance)
    regions, _ = C.merge_similar(regions, 4.0)     # identical tones, as reduce_colors() does
    levels = C.color_levels(regions, upto)
    if not levels:
        return None
    areas = {c: G.total_area(regions[c]) for c in regions}
    total = sum(areas.values()) or 1.0
    counts = {}
    for k, mapping in sorted(levels.items()):
        share = {}
        for c, r in mapping.items():
            share[r] = share.get(r, 0.0) + areas[c]
        counts[str(k)] = {"map": mapping,
                          "colors": [[r, round(100.0 * a / total, 1)]
                                     for r, a in sorted(share.items(), key=lambda x: -x[1])]}
    shown = _mirrored(regions, opts)
    preview = G.preview_svg([(c, c, shown[c]) for c in reversed(ordered(regions))])
    return {"preview": preview, "counts": counts}


def analyze(svg_path, opts, filaments=None, tr=None, rep=None, levels=False):
    """
    Everything the page needs to show the colors and the preview; with
    `levels`, also color_choices() for the "how many colors?" step.
    """
    tr = tr or Translator()
    rep = rep or Reporter()
    doc = load_document(svg_path, opts.include_strokes, opts.hidden_layers)
    scale = scale_for(doc, opts)
    regions, mapping, raw = process(doc, scale, opts, rep)
    order = ordered(regions)
    areas = {c: G.total_area(regions[c]) for c in order}
    total = sum(areas.values()) or 1.0
    bounds = G.bounds_of(regions)
    fils = _default_filaments(order, filaments)

    colors_out = []
    for i, c in enumerate(order, start=1):
        share = areas[c] / total
        n, de = fils[c]
        colors_out.append({
            "color": c,
            "name": default_name(tr, i, c),
            "area_pct": round(100.0 * share, 2),
            "area_mm2": round(areas[c], 2),
            "shapes": len(regions[c]),
            "merged": [x for x in mapping.get(c, [c]) if x != c],
            "filament": n,
            "delta_e": de,
            "background": G.looks_like_background(regions[c], bounds, share),
        })

    layers = [(c, c, regions[c]) for c in reversed(order)]
    # shortcut: rings every color, unticked ones included; pass the choices here if that matters
    ring = outline(regions, order, opts)
    if ring:
        layers = [("outline", _filament_color(filaments, opts.outline_filament), ring)] + layers
    base = []
    if opts.base_thickness_mm > 0:
        base = G.base_plate([p for c in order for p in regions[c]] + ring,
                            opts.base_margin_mm, opts.base_shape, opts.base_corner_mm)
        layers = [("base", "#8a8f94", base)] + layers
    allb = G.bounds_of({"x": base or [p for c in order for p in regions[c]] + ring})
    size = (allb[2] - allb[0], allb[3] - allb[1]) if allb else (0.0, 0.0)
    rep.progress(1.0, "progress.done")
    return {
        "svg": os.path.abspath(svg_path),
        "colors": colors_out,
        "raw_count": raw,
        "size_mm": [round(size[0], 2), round(size[1], 2)],
        "design_mm": [round(bounds[2] - bounds[0], 2), round(bounds[3] - bounds[1], 2)] if bounds else [0, 0],
        "original_mm": [round(x, 2) for x in doc.size_mm],
        "box_mm": [round(doc.size_px[0] * scale, 3), round(doc.size_px[1] * scale, 3)],
        "physical": doc.physical,
        "preview": G.preview_svg(layers),
        "warnings": [(k, p) for k, p in doc.warnings],
        "levels": color_choices(doc, scale, opts, rep) if levels else None,
        "layers": doc.layers,
    }


# ----------------------------------------------------------------------------
# parts
# ----------------------------------------------------------------------------
def _choice(choices, color, index, tr, fils, filaments=None):
    """
    (name, filament, enabled, part color) of one color of the SVG. The page
    may give the part another color ("recolor"): the part is then named and,
    unless a filament was chosen, matched by that color.
    """
    ch = (choices or {}).get(color) or {}
    shown = C.normalize_hex(ch.get("recolor")) or color
    name = str(ch.get("name") or "").strip() or default_name(tr, index, shown)
    suggested = fils[color][0]
    if shown != color:
        suggested = C.match_filaments([shown], filaments or []).get(shown, (suggested,))[0]
    fil = _i(ch.get("filament"), suggested, 1, 64)
    enabled = ch.get("enabled", True) is not False
    return name, fil, enabled, shown


def _filament_color(filaments, n):
    color = next((f.get("color") for f in filaments or [] if str(f.get("n")) == str(n)), "")
    return C.normalize_hex(color) or "#202020"


def outline(regions, colors, opts, clip=None):
    """[Polygon] of a border opts.outline_mm wide around `colors` of the design, within `clip`."""
    if opts.outline_mm <= 0 or not colors:
        return []
    from shapely.geometry.polygon import orient
    design = shapely.union_all([p for c in colors for p in regions[c]], grid_size=G.GRID)
    ring = design.buffer(opts.outline_mm, quad_segs=8).difference(design, grid_size=G.GRID)
    if clip is not None:
        ring = ring.intersection(clip, grid_size=G.GRID)
    return [orient(p, 1.0) for p in G.polygons_of(ring) if p.area > 1e-6]


def build_parts(regions, opts, choices, tr, rep, z0=0.0, dx=0.0, dy=0.0,
                filaments=None, with_base=False, transform=None, thickness=None,
                thickness_of=None, sink=False, stack=False, clip=None):
    """
    Extrudes every enabled color (and the base plate) into Parts.
    `transform(V, F)` puts the extruded mesh on the object, when the parts go
    on a face of an existing object. `stack` (mm, the height of a band): for
    one nozzle, each color is a band taller than the one before, so each band
    of layers shows one color from above; part.band_z is where its band
    starts (layer_swaps()). `clip`: where an outline (outline()) may go.
    """
    order = ordered(regions)
    fils = _default_filaments(order, filaments)
    known = set((choices or {}).keys())
    if choices and not (known & set(order)):
        raise EngineError("error.stale_colors")

    selected = []
    for i, c in enumerate(order, start=1):
        name, fil, enabled, shown = _choice(choices, c, i, tr, fils, filaments)
        if enabled:
            selected.append((i, c, name, fil, shown))
    if not selected:
        raise EngineError("error.nothing_selected")

    ring = outline(regions, [c for _i, c, _n, _f, _s in selected], opts, clip)
    parts = []
    color_z = z0
    if with_base and opts.base_thickness_mm > 0:
        polys = [p for _, c, _, _, _ in selected for p in regions[c]] + ring
        base = G.base_plate(polys, opts.base_margin_mm, opts.base_shape,
                            opts.base_corner_mm)
        V, F = M.extrude(base, opts.base_thickness_mm, z0)
        if len(F):
            V[:, 0] += dx
            V[:, 1] += dy
            parts.append(Part(tr("part.base"), V, F, "#8a8f94", opts.base_filament))
        color_z = z0 + opts.base_thickness_mm

    total = len(selected)
    for k, (_index, c, name, fil, shown) in enumerate(selected):
        rep.progress(0.85 + 0.1 * k / max(total, 1), "progress.mesh", name=name)
        usual = thickness or opts.thickness_mm
        own = usual + k * stack if stack else thickness_of(c) if thickness_of else None
        # sunk into a face, every color ends flush with it; otherwise they all start together
        z = color_z + usual - own if own and sink else color_z
        V, F = M.extrude(regions[c], own or usual, z)
        if not len(F):
            rep.warn("warn.empty_part", name=name)
            continue
        V[:, 0] += dx
        V[:, 1] += dy
        if transform is not None:
            V, F = transform(V, F)
        parts.append(Part(name, V, F, shown, fil))
        if stack:
            parts[-1].band_z = color_z + (usual + (k - 1) * stack if k else 0.0)
    if ring:                                 # the outline: as thick as the colors (the top band, stacked)
        usual = thickness or opts.thickness_mm
        V, F = M.extrude(ring, usual + total * stack if stack else usual, color_z)
        V[:, 0] += dx
        V[:, 1] += dy
        if transform is not None:
            V, F = transform(V, F)
        parts.append(Part(tr("part.outline"), V, F, _filament_color(filaments, opts.outline_filament),
                          opts.outline_filament))
        if stack:
            parts[-1].band_z = color_z + usual + (total - 1) * stack
    if not parts:
        raise EngineError("error.nothing_selected")
    return parts


def report(parts):
    out = []
    for p in parts:
        out.append({"name": p.name, "color": p.color, "filament": p.extruder,
                    "faces": int(len(p.F)),
                    "volume_mm3": round(abs(M.signed_volume(p.V, p.F)), 2),
                    "watertight": M.is_watertight(p.F)})
        if getattr(p, "swap", None):
            out[-1]["swap_layer"], out[-1]["swap_z"] = p.swap
    return out


def layer_swaps(parts, z_offset, opts, heights=None, rep=None):
    """
    part.swap = (layer, height): where the filament changes to a stacked
    color (build_parts(stack=True)), counted from the bed, layer 1 first.
    Warns when a band does not start on a layer.
    """
    heights = heights or {}
    lh = opts.layer_height_mm or heights.get("lh") or DEFAULT_LAYER
    h1 = heights.get("h1") or lh
    off = False
    for p in parts:
        z = getattr(p, "band_z", None)
        if z is None or z + z_offset < 1e-6:            # on the bed: the filament the print starts with
            continue
        z += z_offset
        n = (z - h1) / lh + 2
        off = off or abs(n - round(n)) > 0.05
        p.swap = (max(1, int(round(n))), round(z, 3))
    if off and rep is not None:
        rep.warn("warn.stack_align", lh="%g" % lh)


def _safe_filename(name, fallback="part"):
    bad = '<>:"/\\|?*' + "".join(chr(i) for i in range(32))
    clean = "".join("-" if ch in bad else ch for ch in str(name)).strip(" .")
    while "--" in clean:
        clean = clean.replace("--", "-")
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT")
                                               for i in range(1, 10)}
    if not clean or clean.split(".")[0].upper() in reserved:
        clean = fallback
    return clean[:80]


DEFAULT_LAYER = 0.2


def layer_plan(opts, heights=None, on_bed=False):
    """
    (thickness, start) of the colors, in mm. With thickness_mode "layers"
    the thickness is a number of print layers: the layer height is the
    page's, else the project's (or printer profile's), else 0.2 mm. On the
    bed the first of them is the first layer, often thicker. `start` is how
    far inside the face the colors begin: the first layer when it stays the
    object's color (first_layer "above").
    """
    heights = heights or {}
    lh = opts.layer_height_mm or heights.get("lh") or DEFAULT_LAYER
    h1 = heights.get("h1") or lh
    above = on_bed and opts.first_layer == "above"
    if opts.thickness_mode == "layers":
        n = opts.thickness_layers
        thickness = h1 + (n - 1) * lh if on_bed and not above else n * lh
    else:
        thickness = opts.thickness_mm
    return round(thickness, 6), (round(h1, 6) if above else 0.0)


def own_thickness(opts, choices, color, heights=None, on_bed=False):
    """The thickness (mm) of a color given a height of its own, in the unit of thickness_mode; or None."""
    try:
        value = float(((choices or {}).get(color) or {}).get("height") or 0)
    except (TypeError, ValueError):
        return None
    if not 0 < value <= 500:
        return None
    mine = copy.copy(opts)
    if opts.thickness_mode == "layers":
        mine.thickness_layers = max(1, int(round(value)))
    else:
        mine.thickness_mm = max(0.01, value)
    return layer_plan(mine, heights, on_bed)[0]


def generate(svg_path, out_dir, opts, choices=None, filaments=None, tr=None, rep=None,
             heights=None, preview=False):
    """
    With `preview`, writes nothing and returns preview_groups() of the parts.

    Writes <svg name>_multicolor.3mf in out_dir. Returns (path, report).
    `heights`: the printer profile's layer heights, for a thickness in layers.
    """
    tr = tr or Translator()
    rep = rep or Reporter()
    doc = load_document(svg_path, opts.include_strokes, opts.hidden_layers)
    scale = scale_for(doc, opts)
    regions, _mapping, _raw = process(doc, scale, opts, rep)
    if opts.press_fit:
        return press_fit(svg_path, regions, out_dir, opts, choices, filaments, tr, rep, heights, preview)
    # without a base plate the colors are the first layers of the new object
    on_bed = opts.base_thickness_mm <= 0
    thickness, _start = layer_plan(opts, heights, on_bed=on_bed)
    stack = layer_plan(opts, heights)[0] if opts.stack_colors else 0.0
    parts = build_parts(regions, opts, choices, tr, rep, filaments=filaments,
                        with_base=True, thickness=thickness,
                        thickness_of=lambda c: own_thickness(opts, choices, c, heights, on_bed), stack=stack)
    if stack:
        layer_swaps(parts, 0.0, opts, heights, rep)
    if preview:
        return preview_groups(parts)

    os.makedirs(out_dir, exist_ok=True)
    stem = _safe_filename(os.path.splitext(os.path.basename(svg_path))[0], "design")
    dest = os.path.join(out_dir, stem + "_multicolor.3mf")
    rep.progress(0.96, "progress.writing")
    write_3mf(dest, parts, stem, opts.output_format)
    if opts.export_stl:
        for k, p in enumerate(parts, start=1):
            M.write_stl(os.path.join(out_dir, f"{stem}_{k:02d}_{_safe_filename(p.name)}.stl"),
                        p.V, p.F)
    rep.progress(1.0, "progress.done")
    return dest, report(parts)


PIECES_GAP = 10.0        # mm between the plate and the pieces beside it


def press_fit(svg_path, regions, out_dir, opts, choices, filaments, tr, rep, heights=None, preview=False):
    """
    Press-fit inlay: a plate (the base outline, in the base filament) with a
    pocket for each enabled color, and each color as a piece of its own,
    opts.clearance_mm smaller on every side, printed beside it and pressed
    in. Writes <svg name>_inlay.3mf; returns (path, report), or with
    `preview` the preview groups.
    """
    from shapely.geometry.polygon import orient
    order = ordered(regions)
    if choices and not (set(choices) & set(order)):
        raise EngineError("error.stale_colors")
    fils = _default_filaments(order, filaments)
    selected = []
    for i, c in enumerate(order, start=1):
        name, fil, enabled, shown = _choice(choices, c, i, tr, fils, filaments)
        if enabled:
            selected.append((c, name, fil, shown))
    if not selected:
        raise EngineError("error.nothing_selected")
    depth = layer_plan(opts, heights)[0]
    floor = opts.base_thickness_mm or 1.0
    pockets = shapely.union_all([p for c, *_ in selected for p in regions[c]], grid_size=G.GRID)
    plate = shapely.union_all(G.base_plate([p for c in order for p in regions[c]], opts.base_margin_mm,
                                           opts.base_shape, opts.base_corner_mm), grid_size=G.GRID)
    rim = [orient(p, 1.0) for p in G.polygons_of(plate.difference(pockets, grid_size=G.GRID)) if p.area > 1e-6]
    base = [Part(tr("part.base"), *M.extrude([orient(p, 1.0) for p in G.polygons_of(plate)], floor, 0.0),
                 "#8a8f94", opts.base_filament)]
    if rim:
        base.append(Part(tr("part.base"), *M.extrude(rim, depth, floor), "#8a8f94", opts.base_filament))
    x0, _y0, x1, _y1 = plate.bounds
    beside = (x1 - x0) + PIECES_GAP
    objects = [(tr("part.base"), base, (0.0, 0.0))]
    for k, (c, name, fil, shown) in enumerate(selected):
        rep.progress(0.85 + 0.1 * k / len(selected), "progress.mesh", name=name)
        piece = shapely.union_all(regions[c], grid_size=G.GRID).buffer(-opts.clearance_mm, quad_segs=4)
        V, F = M.extrude([orient(p, 1.0) for p in G.polygons_of(piece) if p.area > 1e-6], depth, 0.0)
        if not len(F):
            rep.warn("warn.empty_part", name=name)
            continue
        objects.append((name, [Part(name, V, F, shown, fil)], (beside, 0.0)))   # as in the design, beside the plate
    if preview:
        moved = []
        for _name, parts, (x, y) in objects:
            for p in parts:
                moved.append(Part(p.name, p.V + [x, y, 0.0], p.F, p.color, p.extruder))
        return preview_groups(moved)
    os.makedirs(out_dir, exist_ok=True)
    stem = _safe_filename(os.path.splitext(os.path.basename(svg_path))[0], "design")
    dest = os.path.join(out_dir, stem + "_inlay.3mf")
    rep.progress(0.96, "progress.writing")
    write_orca_objects(dest, objects)
    rep.progress(1.0, "progress.done")
    return dest, report([p for _n, parts, _xy in objects for p in parts])


def list_objects(project_path):
    """{"objects": [...], "filaments": [...]} of a saved project."""
    if not project_path or not os.path.isfile(project_path):
        raise EngineError("error.no_project")
    prj = Project(project_path)
    return {"objects": [o.as_dict() for o in prj.objects()], "filaments": prj.filaments(),
            "layers": prj.layer_heights()}


def match_plate_objects(plate_items, file_objects):
    """
    For each object on the plate, the id of the same object in the saved
    project, or None. A saved project lists its objects in the plate's order,
    so the position decides; the name confirms it (and rescues the match when
    the order differs). Objects not saved yet get None.
    """
    def norm(s):
        return str(s or "").strip().lower()

    used, out = set(), []
    for i, item in enumerate(plate_items):
        oid = None
        if i < len(file_objects) and norm(file_objects[i]["name"]) == norm(item.get("name")):
            oid = file_objects[i]["id"]
        else:
            same = [f["id"] for f in file_objects
                    if norm(f["name"]) == norm(item.get("name")) and f["id"] not in used]
            if len(same) == 1:
                oid = same[0]
        if oid is not None:
            used.add(oid)
        out.append(oid)
    if len(plate_items) == len(file_objects) and all(o is None for o in out):
        # names differ (renamed without saving the name?) but the counts agree
        out = [f["id"] for f in file_objects]
    return out


def plate_matches_file(plate_items, file_objects, ids, tol=0.05):
    """
    True when every object on the plate is in the saved project, with the
    same number of parts and instances and at the same place (its box on the
    plate within `tol` mm): a project reopened from the file loses nothing of
    the plate. False when something differs; None when the plate cannot tell
    (no positions from OrcaSlicer).
    """
    by_id = {f["id"]: f for f in file_objects}
    if len(plate_items) != len(file_objects):
        return False
    for item, oid in zip(plate_items, ids):
        f = by_id.get(oid)
        if f is None:
            return False
        live, saved = item.get("bbox"), f.get("world_bbox")
        if not live:
            return None
        if not saved:
            return False
        if any(abs(a - b) > tol for pl, ps in zip(live, saved) for a, b in zip(pl, ps)):
            return False
        for key in ("parts", "instances"):
            if item.get(key) and f.get(key) and item[key] != f[key]:
                return False
    return True


def object_faces(project, obj, mesh=None):
    V, F = mesh if mesh is not None else project.object_mesh(obj.id)
    faces = planar_faces(V, F, world=obj.item_matrix)
    return faces + decal.views(V, obj.item_matrix, len(faces))


def face_name(tr, face):
    """"Front", or "Front (inner)" for the inside of the front wall."""
    name = tr("face." + face.direction)
    return tr("face.inner", dir=name) if face.inner else name


def _plate_mesh(project, obj):
    """
    (V, F, scale) of an object at its size on the plate: OrcaSlicer keeps the
    Scale tool's factor in the build item. obj.item_matrix loses that factor, so
    V under it lands where the object is.
    """
    V, F = project.object_mesh(obj.id, own=True)
    m = np.array(obj.item_matrix, dtype=float)
    scales = np.linalg.norm(m[:3, :3], axis=0)
    scale = float(scales.mean())
    if np.ptp(scales) > 0.005 * scale:
        raise EngineError("error.nonuniform_scale")
    m[:3, :3] /= scale
    obj.item_matrix = m
    return V * scale, F, scale


def load_faces(project_path, object_id):
    """
    (faces, silhouette) of an object of a saved project: its flat faces, and
    silhouette(face), the whole object seen from outside one of them.
    """
    if not project_path or not os.path.isfile(project_path):
        raise EngineError("error.no_project")
    prj = Project(project_path)
    obj = prj.object(object_id)
    V, F, _scale = _plate_mesh(prj, obj)
    silhouette = silhouettes(V, F)
    silhouette.mesh = (V, F)               # a decal face also shows the object's relief
    return object_faces(prj, obj, (V, F)), silhouette


def _context(face, silhouette):
    if decal.is_decal(face):
        # the relief shows the object; its outline is the face's box (no union of every triangle)
        return dict(context_dict(face.polygon), **decal.relief(face, *silhouette.mesh))
    return context_dict(silhouette(face))


def list_faces(project_path, object_id, loaded=None):
    """
    {"faces": [...], "default": id} of an object of a saved project; the
    default face comes with the object's silhouette (face_context() gives it
    for the others, when they are chosen: an object full of holes has many).
    """
    faces, silhouette = loaded or load_faces(project_path, object_id)
    best = default_face(faces)
    out = [f.as_dict() for f in faces]
    if best is not None:
        out[best.id].update(_context(best, silhouette))
    return {"faces": out, "default": best.id if best else None}


def face_context(loaded, face_id):
    """{"context": path, "context_bounds": [...]} of one face, from load_faces()."""
    faces, silhouette = loaded
    face = next((f for f in faces if str(f.id) == str(face_id)), None)
    if face is None:
        raise EngineError("error.no_faces")
    return _context(face, silhouette)


# How far past the face a design may go: covering it, and this much more.
# What goes past the face's edge is cut off; moving it chooses what shows.
OVERSIZE = 1.25


def qr_svg(text, width_mm):
    """A QR code as a two-color SVG: dark modules on a light plate with its quiet margin."""
    try:
        rows = segno.make(text, error="m", micro=False).matrix
    except ValueError as e:                     # empty, or more than a QR code holds
        raise EngineError("error.qr") from e
    margin, n = 2, len(rows)
    side = n + 2 * margin
    dark = shapely.union_all([shapely.box(x + margin, y + margin, x + margin + 1, y + margin + 1)
                              for y, row in enumerate(rows) for x, on in enumerate(row) if on])
    light = shapely.box(0, 0, side, side).difference(dark)
    return raster.to_svg([("#ffffff", light), ("#000000", dark)], side, side, max(10.0, min(500.0, width_mm)))


def trace_svg(rgba, width, height, colors, width_mm):
    """The SVG of a picture the page drew (an image, or typed text)."""
    try:
        shapes = raster.trace(rgba, width, height, colors)
    except ValueError as e:
        raise EngineError("error.picture") from e
    if not shapes:
        raise EngineError("error.picture")
    return raster.to_svg(shapes, width, height, max(1.0, min(5000.0, width_mm)))


def design_size(w, h, face_w, face_h, rotation, width_mm=0.0, height_mm=0.0, fraction=0.85, band=None):
    """
    (sx, sy, rw, rh, room_x, room_y, clamped) of a design w x h (any unit) on
    a face_w x face_h mm face: its scale along its width and height (mm per
    unit), its size on the face once turned, how far its center may move
    from the face's center, and whether it had to be reduced. The page does
    the same (panel.js, placement()).

    width_mm 0: `fraction` of the face, in proportion; height_mm 0: in
    proportion to the width. It may cover the face and go OVERSIZE past
    that; smaller, it moves within the face, larger, it moves while it still
    covers it.
    """
    rw1, rh1 = _rotated_size(w, h, rotation)
    sx = width_mm / w if width_mm > 0 else fraction * min(face_w / rw1, (band or face_h) / rh1)
    sy = height_mm / h if height_mm > 0 else sx
    rw, rh = _rotated_size(w * sx, h * sy, rotation)
    cover = max(face_w / rw, face_h / rh)
    clamped = cover * OVERSIZE < 1.0 - 1e-9
    if clamped:
        f = cover * OVERSIZE
        sx, sy, rw, rh = sx * f, sy * f, rw * f, rh * f
    return sx, sy, rw, rh, abs(face_w - rw) / 2.0, abs(face_h - rh) / 2.0, clamped


def _rotated_size(w, h, degrees):
    a = math.radians(degrees)
    c, s_ = abs(math.cos(a)), abs(math.sin(a))
    return w * c + h * s_, w * s_ + h * c


def place_design(doc, face, opts, rep=None):
    """
    The design on `face` as the apply makes it: sized (design_size), cut at
    the face's edge and moved (offset). Returns (placed, colors, size):
    {color: [Polygon]} in the face's frame, every color of the design, and
    design_size()'s result.
    """
    rep = rep or Reporter()
    w_px, h_px = doc.size_px
    face_w, face_h = face.size
    size = design_size(w_px, h_px, face_w, face_h, opts.rotation, opts.apply_width_mm,
                       opts.apply_height_mm, opts.apply_fraction,
                       band=face.wrap.band if face.wrap is not None else None)
    scale, scale_y, _rw, _rh, room_x, room_y, _clamped = size
    if face.wrap is not None and face.wrap.full:
        room_x = face_w / 2.0                          # anywhere around
    offset = (max(-room_x, min(room_x, opts.offset_x_mm)), max(-room_y, min(room_y, opts.offset_y_mm)))
    regions, _mapping, _raw = process(doc, scale, opts, rep)
    if abs(scale_y - scale) > 1e-9 * scale:
        # a height of its own: stretched along the design's height
        from shapely.affinity import scale as _scale
        from shapely.geometry.polygon import orient
        regions = {c: [orient(_scale(p, xfact=1.0, yfact=scale_y / scale, origin=(0, 0)), 1.0) for p in ps]
                   for c, ps in regions.items()}
    return place(regions, face, opts.rotation, offset=offset, repeat=opts.repeat_around), set(regions), size


def paint_fill(svg_path, face, opts, ops, point, color=None, rep=None, extra=()):
    """
    The bucket: (rings, color) of the piece of `face` at `point` (of one
    color, or bare) once the design is placed and painted with `ops`, and
    the color it takes: `color` if one was picked, else the one next to it.
    None when there is nothing to change.
    """
    doc = load_document(svg_path, opts.include_strokes, opts.hidden_layers)
    placed, colors, _size = place_design(doc, face, opts, rep)
    colors = set(colors) | set(extra)            # extra: colors added on the page, not in the SVG
    if color is not None and color not in colors:
        color = None
    return area_at(paint(placed, face, ops, colors), face, point, color)


def take_back(project, obj, undo=None):
    """
    Removes what the plugin put on `obj` before: its parts, and its painting
    (records of `undo`, taken out of it) where nobody painted over it since.
    Returns (parts, triangles).
    """
    parts, tris = project.remove_tagged(obj.id), 0
    for record in [r for r in (undo or []) if r.get("name") == obj.name][::-1]:
        tris += project.unpaint(obj.id, record.get("changes") or [])
        undo.remove(record)
    return parts, tris


def remove_design(project_path, object_ids, out_path, undo=None, rep=None):
    """
    The project without what the plugin applied to `object_ids` (take_back),
    written to out_path. Returns (path, parts removed, triangles unpainted).
    """
    rep = rep or Reporter()
    if not project_path or not os.path.isfile(project_path):
        raise EngineError("error.no_project")
    rep.progress(0.2, "progress.reading_project")
    project, parts, tris = Project(project_path), 0, 0
    for oid in object_ids:
        p, t = take_back(project, project.object(oid), undo)
        parts, tris = parts + p, tris + t
    if not parts and not tris:
        raise EngineError("error.nothing_to_remove")
    rep.progress(0.9, "progress.writing")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    project.save(out_path)
    rep.progress(1.0, "progress.done")
    return out_path, parts, tris


def apply_to_project(svg_path, project_path, object_id, out_path, opts,
                     choices=None, filaments=None, tr=None, rep=None, face_id=None, paint_ops=None,
                     preview=False, replace=False, undo=None):
    """
    Adds the colors as new parts of object `object_id`, on one of its flat
    faces (`face_id` from list_faces(); the largest face looking up when
    omitted): inlaid into the object or raised from the face, along its
    normal, clipped to the face outline. The source project is never
    overwritten. Returns (path, report); with `preview`, writes nothing and
    returns preview_groups() of the object and what would be added.
    `replace`: what the plugin applied to the object before goes first
    (take_back, with the painting records of `undo`); a decal adds its record
    to `undo`.
    """
    tr = tr or Translator()
    rep = rep or Reporter()
    if not project_path or not os.path.isfile(project_path):
        raise EngineError("error.no_project")
    if os.path.abspath(project_path) == os.path.abspath(out_path):
        raise EngineError("error.same_output")
    doc = load_document(svg_path, opts.include_strokes, opts.hidden_layers)
    project = Project(project_path)
    obj = project.object(object_id)
    if replace and not preview:
        parts, tris = take_back(project, obj, undo)
        if parts or tris:
            rep.log("log.replaced", parts=parts, triangles=tris)
    V_obj, F_obj, scale = _plate_mesh(project, obj)
    faces = object_faces(project, obj, (V_obj, F_obj))
    face = None
    if face_id not in (None, ""):
        face = next((f for f in faces if str(f.id) == str(face_id)), None)
    face = face or default_face(faces)
    if face is None:
        raise EngineError("error.no_faces")

    face_w, face_h = face.size
    rep.log("log.face", name=obj.name, face=face_name(tr, face),
            w=f"{face_w:.2f}", h=f"{face_h:.2f}")
    # a face lying on the bed is printed first: its first layer is the first layer
    world = np.c_[V_obj, np.ones(len(V_obj))] @ np.asarray(obj.item_matrix, dtype=float).T
    on_bed = (face.direction == "bottom" and not face.inner
              and face.height <= float(world[:, 2].min()) + 0.05)
    thickness, start = layer_plan(opts, project.layer_heights(obj.id), on_bed)
    if opts.fit != "inlay":
        start = 0.0
    depth = (face.wrap.radius if face.wrap else
             float((V_obj @ face.normal).max() - (V_obj @ face.normal).min()))
    layer_heights = project.layer_heights(obj.id)

    def thickness_of(c):
        return own_thickness(opts, choices, c, layer_heights, on_bed)

    deepest = max([thickness] + [thickness_of(c) or 0 for c in choices or {}])
    if opts.fit in ("inlay", "engrave") and not opts.stack_colors and deepest + start > depth:
        rep.warn("warn.too_thick")

    # the design never leaves the face: it is cut at the face's edge, may
    # cover it and go a little past, and moves only as far as it still fits
    # (or still covers it); the page does the same while you drag it
    placed, colors, (_sx, _sy, rw_mm, rh_mm, _rx, _ry, clamped) = place_design(doc, face, opts, rep)
    if clamped:
        rep.warn("warn.exceeds_face", w=f"{face_w:.2f}", h=f"{face_h:.2f}")
    if paint_ops:
        # painted on the page: part of their colors, in the same layers
        placed = paint(placed, face, paint_ops, set(colors) | set(choices or {}))
        rep.log("log.paint", n=len(paint_ops))
    if not placed:
        raise EngineError("error.nothing_on_face")
    if decal.is_decal(face):
        return _paint_decal(project, obj, face, (V_obj, F_obj), placed, opts, choices,
                            filaments, tr, rep, out_path, preview, scale, undo)
    z0 = -(thickness + start) if opts.fit == "inlay" else 0.0
    project_fils = project.filaments()
    if opts.stack_colors:
        # one nozzle: raised in bands of layers, which only a face looking up can have
        if face.direction != "top" or face.inner or face.wrap is not None:
            raise EngineError("error.stack_face")
        parts = build_parts(placed, opts, choices, tr, rep, filaments=filaments or project_fils,
                            transform=lambda V, F: onto(V, F, face), thickness=thickness,
                            stack=layer_plan(opts, layer_heights)[0], clip=face.polygon)
        layer_swaps(parts, face.height - float(world[:, 2].min()), opts, layer_heights, rep)
    elif opts.fit in ("engrave", "emboss"):
        parts = [_one_shape(placed, opts, choices, tr, filaments or project_fils, face, thickness,
                            project.object_extruder(obj.id))]
    else:
        parts = build_parts(placed, opts, choices, tr, rep, z0=z0,
                            filaments=filaments or project_fils, with_base=False,
                            transform=lambda V, F: onto(V, F, face), thickness=thickness,
                            thickness_of=thickness_of, sink=opts.fit == "inlay", clip=face.polygon)
    if preview:
        return preview_groups(parts, (V_obj, F_obj), obj.item_matrix)
    if project_fils:
        beyond = [p.name for p in parts if p.extruder > len(project_fils)]
        if beyond:
            rep.warn("warn.project_filaments", n=len(project_fils), names=", ".join(beyond))
        if opts.project_colors and opts.fit not in ("engrave", "emboss"):
            # the project's filaments take the colors of the parts printed with
            # them (the largest part decides when several share one)
            chosen = {}
            for p in parts:
                if p.extruder <= len(project_fils):
                    chosen.setdefault(p.extruder, p.color)
            if project.set_filament_colors(chosen):
                rep.log("log.project_colors", n=len(chosen))
    rep.log("log.placed_face", w=f"{rw_mm:.2f}", h=f"{rh_mm:.2f}",
            t=f"{thickness:.2f}")
    rep.progress(0.96, "progress.writing")
    for p in parts:                      # back to the mesh's own units
        p.V = p.V / scale
    project.add_parts(obj.id, parts)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    project.save(out_path)
    rep.progress(1.0, "progress.done")
    return out_path, report(parts)


ENGRAVE_ABOVE = 0.2      # mm: an engraving starts above the surface, so it cuts it cleanly


def _one_shape(placed, opts, choices, tr, filaments, face, thickness, extruder):
    """
    The enabled colors as one shape without color: engraved (a negative part
    `thickness` deep) or embossed (raised, in the object's filament).
    """
    order = ordered(placed)
    if choices and not (set(choices) & set(order)):
        raise EngineError("error.stale_colors")
    fils = _default_filaments(order, filaments)
    keep = [c for i, c in enumerate(order, start=1) if _choice(choices, c, i, tr, fils, filaments)[2]]
    if not keep:
        raise EngineError("error.nothing_selected")
    from shapely.geometry.polygon import orient
    shape = shapely.union_all([p for c in keep for p in placed[c]], grid_size=G.GRID)
    engrave = opts.fit == "engrave"
    V, F = M.extrude([orient(p, 1.0) for p in G.polygons_of(shape)],
                     thickness + (ENGRAVE_ABOVE if engrave else 0.0), -thickness if engrave else 0.0)
    if not len(F):
        raise EngineError("error.nothing_on_face")
    V, F = onto(V, F, face)
    return Part(tr("part.engrave" if engrave else "part.emboss"), V, F, OBJECT_GRAY, extruder,
                "negative_part" if engrave else "normal_part")


def _paint_decal(project, obj, face, mesh, placed, opts, choices, filaments, tr, rep, out_path,
                 preview=False, scale=1.0, undo=None):
    """The design projected onto the object from the face's side, written as color painting."""
    project_fils = project.filaments()
    filaments = filaments or project_fils
    order = ordered(placed)
    if choices and not (set(choices) & set(order)):
        raise EngineError("error.stale_colors")
    fils = _default_filaments(order, filaments)
    selected = []
    for i, c in enumerate(order, start=1):
        name, fil, enabled, shown = _choice(choices, c, i, tr, fils, filaments)
        if enabled:
            selected.append((c, name, fil, shown))
    if not selected:
        raise EngineError("error.nothing_selected")
    regions = {}
    for c, _name, fil, _shown in selected:
        regions[fil] = shapely.union_all(list(placed[c]) + ([regions[fil]] if fil in regions else []))
    ring = outline(placed, [s[0] for s in selected], opts, face.polygon)
    if ring:
        fil = opts.outline_filament
        regions[fil] = shapely.union_all(ring + ([regions[fil]] if fil in regions else []))
        color = next((f.get("color") for f in filaments or [] if str(f.get("n")) == str(fil)), "")
        selected.append((None, tr("part.outline"), fil, C.normalize_hex(color) or "#202020"))
    where = face_name(tr, face)
    painter = decal.Painter(face, regions, *mesh,
                            progress=lambda f: rep.progress(0.6 + 0.35 * f, "progress.mesh", name=where))
    if preview:
        shown = {fil: color for _c, _name, fil, color in reversed(selected)}
        V, F = mesh
        codes = painter.codes(V, F, [""] * len(F))
        plain = np.ones(len(F), dtype=bool)
        plain[list(codes)] = False
        soup = {OBJECT_GRAY: [V[F[plain]]]}
        for i, code in codes.items():
            for tri, fil in decal.leaves(tuple(V[F[i]]), decal.decode(code)):
                soup.setdefault(shown.get(fil, OBJECT_GRAY), []).append(np.array(tri)[None])
        return _in_world([(c, np.concatenate(t), False) for c, t in soup.items()], obj.item_matrix)
    if project.unshare(obj.id):          # a clone's mesh: painted, it would paint the others too
        rep.log("log.unshared")
    changed = project.paint(obj.id, lambda V, F, old, mirrored: painter.codes(V * scale, F, old, mirrored))
    if not changed:
        raise EngineError("error.nothing_on_face")
    if undo is not None:
        undo.append({"name": obj.name, "changes": project.paint_log})
    rep.warn("warn.decal")
    if project_fils:
        beyond = [name for _c, name, fil, _s in selected if fil > len(project_fils)]
        if beyond:
            rep.warn("warn.project_filaments", n=len(project_fils), names=", ".join(beyond))
        if opts.project_colors:
            chosen = {}
            for _c, _name, fil, shown in selected:
                if fil <= len(project_fils):
                    chosen.setdefault(fil, shown)
            if project.set_filament_colors(chosen):
                rep.log("log.project_colors", n=len(chosen))
    rep.progress(0.96, "progress.writing")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    project.save(out_path)
    rep.progress(1.0, "progress.done")
    return out_path, [{"name": name, "color": shown, "filament": fil, "faces": painter.painted.get(fil, 0),
                       "volume_mm3": 0.0, "watertight": True, "paint": True}
                      for _c, name, fil, shown in selected]


# ----------------------------------------------------------------------------
# what the 3D preview shows: [(color, triangles (n, 3, 3), laid over the object)]
# ----------------------------------------------------------------------------
OBJECT_GRAY = "#9aa0a6"
PREVIEW_TRIANGLES = 1500000


def _in_world(groups, matrix):
    if sum(len(t) for _c, t, _o in groups) > PREVIEW_TRIANGLES:
        raise EngineError("error.preview_heavy")
    if matrix is None:
        return groups
    m = np.asarray(matrix, dtype=float)
    return [(c, t @ m[:3, :3].T + m[:3, 3], over) for c, t, over in groups]


def preview_groups(parts, mesh=None, matrix=None):
    groups = [(OBJECT_GRAY, np.asarray(mesh[0])[mesh[1]], False)] if mesh else []
    groups += [(p.color, p.V[p.F], mesh is not None) for p in parts]
    return _in_world(groups, matrix)


def project_output_path(project_path, out_dir):
    stem = os.path.splitext(os.path.basename(project_path))[0]
    dest = os.path.join(out_dir, stem + "_svg.3mf")
    if os.path.abspath(dest) == os.path.abspath(project_path):
        dest = os.path.join(out_dir, stem + "_svg_2.3mf")
    return dest
