# -*- coding: utf-8 -*-
import math
import os
import re
import zipfile

import numpy as np
import pytest
import shapely

from conftest import EXAMPLES, cube
from orca_svg_multicor import decal
from orca_svg_multicor import engine as E
from orca_svg_multicor.mesh import extrude
from orca_svg_multicor.options import Options
from orca_svg_multicor.project3mf import Project
from orca_svg_multicor.threemf import Part, write_orca_project

BADGE = os.path.join(EXAMPLES, "badge.svg")


def leaves(tri, tree):
    """(state, area, corners) of every leaf."""
    if isinstance(tree, tuple):
        sides, special, kids = tree
        for c, k in zip(decal.children(tri, sides, special), kids):
            yield from leaves(c, k)
    else:
        a, b, c = tri
        yield tree, np.linalg.norm(np.cross(b - a, c - a)) / 2, tri


def test_paint_codes_match_orca():
    # whole triangles, as OrcaSlicer writes filaments 1..4 and 19
    assert [decal.encode(n) for n in (0, 1, 2, 3, 4, 19)] == ["", "4", "8", "0C", "1C", "1FC"]
    for code in ("4", "0C", "1C0C2C0C1C13", "1FC", "841", "0842", "08483"):
        assert decal.encode(decal.decode(code)) == code


@pytest.mark.parametrize("sides", [1, 2, 3])
def test_children_cover_their_triangle(sides):
    tri = tuple(np.array(p, float) for p in ((0, 0, 0), (8, 0, 0), (1, 6, 0)))
    for special in (0, 1, 2):
        tree = (sides, special, [1] * (sides + 1))
        assert sum(a for _s, a, _t in leaves(tri, tree)) == pytest.approx(24)


def painted_area(path, oid, face):
    """{filament: painted area seen from the face}, read back from the project."""
    areas, where = {}, []

    def read(V, F, old, mirrored):
        for f, code in zip(F, old):
            if code:
                for state, area, tri in leaves(tuple(V[f]), decal.decode(code)):
                    if state:
                        areas[state] = areas.get(state, 0.0) + area
                        where.append(np.mean(tri, axis=0))
        return {}

    Project(path).paint(oid, read)
    return areas, np.array(where)


def project(tmp_path, parts):
    src = str(tmp_path / "src.3mf")
    write_orca_project(src, [Part(f"p{i}", V, F, "#808080", 1) for i, (V, F) in enumerate(parts)], "thing")
    return src, Project(src).objects()[0].id


def test_decal_faces_are_listed_after_the_flat_ones(tmp_path):
    src, oid = project(tmp_path, [cube(20.0, -10.0)])
    faces = E.list_faces(src, oid)["faces"]
    assert [f["dir"] for f in faces][6:] == ["decal_" + n for n in ("front", "back", "left", "right", "top")]
    assert all((f["w"], f["h"]) == (20, 20) for f in faces[6:])


def test_decal_paints_the_design_on_what_is_seen_first(tmp_path):
    # a box in front of a wider wall: the wall behind the box stays unpainted
    box = extrude([shapely.geometry.polygon.orient(shapely.box(-5, -10, 5, -6), 1.0)], 10.0, -5.0)
    wall = extrude([shapely.geometry.polygon.orient(shapely.box(-20, 0, 20, 4), 1.0)], 30.0, -15.0)
    src, oid = project(tmp_path, [box, wall])
    face = next(f for f in E.list_faces(src, oid)["faces"] if f["dir"] == "decal_front")
    out = str(tmp_path / "out.3mf")
    opts = Options(apply_width_mm=24.0)
    _path, report = E.apply_to_project(BADGE, src, oid, out, opts, face_id=face["id"])
    assert all(r["paint"] for r in report)
    areas, where = painted_area(out, oid, face)
    assert where[:, 1].max() <= 0.2 and where[:, 1].min() >= -10.2           # only front surfaces
    on_wall = where[where[:, 1] > -1]
    assert not len(on_wall[(np.abs(on_wall[:, 0]) < 4.4) & (np.abs(on_wall[:, 2]) < 4.4)])
    # the round badge, 24 mm across: its disc is covered once, box and wall together
    total = sum(areas.values())
    assert 0.55 * math.pi * 12 ** 2 < total < 1.08 * math.pi * 12 ** 2
    with zipfile.ZipFile(out) as z, zipfile.ZipFile(src) as a:
        strip = lambda b: re.sub(rb' paint_color="[0-9A-F]+"', b"", b)
        for name in a.namelist():
            if name.endswith(".model"):
                assert strip(z.read(name)) == a.read(name)                    # only paint was added


def test_painting_again_keeps_the_paint_outside_the_design(tmp_path):
    src, oid = project(tmp_path, [cube(30.0, -15.0)])
    face = next(f for f in E.list_faces(src, oid)["faces"] if f["dir"] == "decal_front")
    first, second = str(tmp_path / "1.3mf"), str(tmp_path / "2.3mf")
    E.apply_to_project(BADGE, src, oid, first, Options(apply_width_mm=10.0, offset_x_mm=-8.0), face_id=face["id"])
    left, _w = painted_area(first, oid, face)
    E.apply_to_project(BADGE, first, oid, second, Options(apply_width_mm=10.0, offset_x_mm=8.0), face_id=face["id"])
    both, where = painted_area(second, oid, face)
    assert sum(both.values()) == pytest.approx(2 * sum(left.values()), rel=0.03)
    assert where[:, 0].min() < -8 and where[:, 0].max() > 8


def test_relief_shades_and_marks_stretched_areas():
    import base64, struct, zlib
    import numpy as np
    from orca_svg_multicor import decal
    # seen from above: a flat square and, beside it, a steep one
    V = np.array([[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0],
                  [20, 0, 25], [20, 10, 25]], dtype=float)
    F = np.array([[0, 1, 2], [0, 2, 3], [1, 4, 5], [1, 5, 2]])
    top = next(f for f in decal.views(V, None, 0) if f.direction == "decal_top")
    png = base64.b64decode(decal.relief(top, V, F)["relief"].split(",", 1)[1])
    w, h = struct.unpack(">II", png[16:24])
    n = struct.unpack(">I", png[33:37])[0]
    rows = np.frombuffer(zlib.decompress(png[41:41 + n]), np.uint8).reshape(h, 1 + 4 * w)
    flat, steep = (rows[h // 2, 1 + 4 * x: 5 + 4 * x] for x in (w // 4, 3 * w // 4))
    assert flat[3] == steep[3] == 255
    assert flat[0] == flat[2]                       # gray
    assert int(steep[0]) > int(steep[2]) + 50       # tinted
