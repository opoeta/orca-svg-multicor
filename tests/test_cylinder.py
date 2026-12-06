# -*- coding: utf-8 -*-
import math
import os

import numpy as np
import pytest
import shapely
from shapely.geometry.polygon import orient

from conftest import EXAMPLES
from orca_svg_multicor.faces import onto, planar_faces
from orca_svg_multicor.mesh import extrude, is_watertight, signed_volume

R, H = 10.0, 20.0


def prism(ring, z0=0.0, z1=H):
    """A closed prism standing on a convex ring (counterclockwise)."""
    return extrude([orient(shapely.Polygon(ring), 1.0)], z1 - z0, z0)


def circle(n, r=R, a0=0.0, a1=2 * math.pi, closed=True):
    a = np.linspace(a0, a1, n, endpoint=not closed)
    return np.column_stack([r * np.cos(a), r * np.sin(a)])


def side(V, F):
    return [f for f in planar_faces(V, F) if f.direction == "cylinder"]


@pytest.mark.parametrize("n", [20, 64, 200])
def test_cylinder_is_offered_unrolled_and_its_facets_are_not(n):
    V, F = prism(circle(n))
    faces = planar_faces(V, F)
    assert sorted(f.direction for f in faces) == ["bottom", "cylinder", "top"]
    f = side(V, F)[0]
    around = n * 2 * R * math.sin(math.pi / n)
    assert f.size == pytest.approx((around, H), abs=0.05)
    assert f.wrap.radius == pytest.approx(R, abs=1e-3)
    assert f.normal == pytest.approx([0, -1, 0])                # centred on the front


@pytest.mark.parametrize("z0,t", [(-0.6, 0.6), (0.0, 0.8)])
def test_wrapped_part_is_closed_and_sits_on_the_facets(z0, t):
    n = 24
    V, F = prism(circle(n))
    f = side(V, F)[0]
    hole = shapely.box(-18, -6, 18, 6).difference(shapely.box(-3, -2, 3, 2))
    P, Q = onto(*extrude([orient(hole, 1.0)], t, z0), f)
    assert is_watertight(Q)
    apothem = R * math.cos(math.pi / n)
    angle = np.arctan2(P[:, 1], P[:, 0])
    local = np.mod(angle, 2 * math.pi / n) - math.pi / n
    height = np.hypot(P[:, 0], P[:, 1]) * np.cos(local) - apothem     # above the facet
    assert height.min() >= z0 - 1e-6 and height.max() <= z0 + t + 1e-6
    assert signed_volume(P, Q) == pytest.approx(hole.area * t * (R + z0 + t / 2) / R, rel=0.03)


def test_a_design_all_around_does_not_meet_itself_at_the_seam():
    V, F = prism(circle(32))
    f = side(V, F)[0]
    P, Q = onto(*extrude([orient(f.polygon, 1.0)], 0.6, -0.6), f)
    assert is_watertight(Q)
    assert len(np.unique(np.round(P, 4), axis=0)) == len(P)


def test_half_cylinder_is_offered_and_flat_walls_stay_flat():
    ring = circle(17, a0=math.pi, a1=2 * math.pi, closed=False)           # the front half
    V, F = prism(ring)
    f = side(V, F)[0]
    assert f.size[0] == pytest.approx(16 * 2 * R * math.sin(math.pi / 32), abs=0.05)
    assert any(g.direction == "back" for g in planar_faces(V, F))
    P, Q = onto(*extrude([orient(f.polygon, 1.0)], 0.5), f)
    assert is_watertight(Q) and P[:, 1].min() < -R - 0.4


def test_holes_boxes_and_rounded_boxes_are_not_cylinders():
    ring = shapely.box(-20, -20, 20, 20).difference(shapely.Polygon(circle(48)))
    assert not side(*extrude([orient(ring, 1.0)], H))
    assert not side(*prism(circle(4)))
    rounded = shapely.box(-10, -5, 10, 5).buffer(4, quad_segs=8)
    assert not side(*prism(np.asarray(rounded.exterior.coords)[:-1]))


@pytest.mark.parametrize("fit", ["inlay", "raised"])
def test_apply_on_a_cylinder_of_a_project(tmp_path, fit):
    from orca_svg_multicor import engine as E
    from orca_svg_multicor.project3mf import Project
    from orca_svg_multicor.options import Options
    from orca_svg_multicor.threemf import Part, write_orca_project

    V, F = prism(circle(72, 20.0), -15.0, 15.0)
    src, out = str(tmp_path / "cup.3mf"), str(tmp_path / "out.3mf")
    write_orca_project(src, [Part("cup", V, F, "#808080", 1)], "cup")
    listing = E.list_faces(src, Project(src).objects()[0].id)
    face = next(f for f in listing["faces"] if f["dir"] == "cylinder")
    oid = Project(src).objects()[0].id
    _path, report = E.apply_to_project(os.path.join(EXAMPLES, "badge.svg"), src, oid, out,
                                       Options(fit=fit, thickness_mm=0.6), face_id=face["id"])
    assert all(r["watertight"] for r in report)
    new = Project(out).object_mesh(oid)[0][len(V):]
    radius = np.hypot(new[:, 0], new[:, 1])
    lo, hi = (19.4, 20.0) if fit == "inlay" else (20.0, 20.6)
    assert radius.min() >= lo - 0.03 and radius.max() <= hi + 0.01


def test_a_long_design_on_a_fine_cylinder_stays_small():
    f = side(*prism(circle(360)))[0]
    plate = shapely.box(-25, -8, 25, 8)
    for x in range(-20, 21, 8):
        plate = plate.difference(shapely.Point(x, 0).buffer(2.0))
    V, F = extrude([orient(plate, 1.0)], 0.6, -0.6)
    P, Q = onto(V, F, f)
    assert is_watertight(Q)
    x = V[:, 0][F] + f.wrap.du
    spans = 1 + np.searchsorted(f.wrap.edges, x.max(1)) - np.searchsorted(f.wrap.edges, x.min(1))
    assert len(Q) <= 3 * spans.sum()          # one piece per facet spanned, not squared


def test_all_around_a_design_crosses_the_seam_and_repeats():
    import shapely
    from orca_svg_multicor import faces as Fm

    class W:
        full, edges = True, [-50.0, 50.0]

    face = Fm.Face()
    face.wrap, face.polygon = W(), shapely.box(-49.995, -10, 49.995, 10)
    design = {"#000000": [shapely.box(-5, -5, 5, 5)]}
    crossing = Fm.place(design, face, offset=(50.0, 0.0))["#000000"]
    assert len(crossing) == 2 and abs(sum(p.area for p in crossing) - 100) < 0.2
    four = Fm.place(design, face, repeat=4)["#000000"]
    assert abs(sum(p.area for p in four) - 400) < 0.2
    crowded = Fm.place(design, face, repeat=24)["#000000"]      # copies wider than their share
    assert shapely.union_all(crowded).area <= 99.99 * 10 + 0.2
    assert abs(sum(p.area for p in crowded) - shapely.union_all(crowded).area) < 0.5
    face.wrap.full = False
    assert len(Fm.place(design, face, offset=(50.0, 0.0), repeat=4)["#000000"]) == 1
