# -*- coding: utf-8 -*-
"""Upright cones (cups, vases): unrolled into a sector, parts wrapped back on the facets."""
import math
import os

import numpy as np
import pytest
import shapely
from shapely.geometry.polygon import orient

from conftest import EXAMPLES
from orca_svg_multicor import engine
from orca_svg_multicor.faces import onto, planar_faces
from orca_svg_multicor.mesh import extrude, is_watertight, signed_volume
from orca_svg_multicor.options import Options
from orca_svg_multicor.project3mf import Project
from orca_svg_multicor.threemf import Part, write_3mf

H = 40.0


def frustum(n, r0, r1, a0=0.0, a1=2 * math.pi, closed=True):
    """A closed frustum: radius r0 at the bed, r1 at the top."""
    a = np.linspace(a0, a1, n, endpoint=not closed)
    ring = np.column_stack([np.cos(a), np.sin(a)])
    V, F = extrude([orient(shapely.Polygon(ring * r0), 1.0)], H, 0.0)
    V = np.array(V)
    top = V[:, 2] > H / 2
    V[top, :2] *= r1 / r0
    return V, F


def cone_of(V, F):
    return [f for f in planar_faces(V, F) if f.direction == "cone"]


@pytest.mark.parametrize("r0,r1", [(20.0, 28.0), (28.0, 20.0)])
@pytest.mark.parametrize("n", [24, 90])
def test_cone_is_offered_unrolled_with_its_true_area(n, r0, r1):
    V, F = frustum(n, r0, r1)
    faces = planar_faces(V, F)
    assert sorted(f.direction for f in faces) == ["bottom", "cone", "top"]
    f = cone_of(V, F)[0]
    side = 0.0
    for i in range(len(F)):
        a, b, c = V[F[i]]
        cross = np.cross(b - a, c - a)
        if abs(cross[2]) < 0.9 * np.linalg.norm(cross):
            side += np.linalg.norm(cross) / 2
    assert f.area == pytest.approx(side, rel=0.01)          # unrolling keeps lengths
    assert not f.as_dict()["full"]
    assert f.normal == pytest.approx([0, -1, 0])


@pytest.mark.parametrize("r0,r1", [(20.0, 28.0), (28.0, 20.0)])
@pytest.mark.parametrize("z0,t", [(-0.6, 0.6), (0.0, 0.8)])
def test_wrapped_part_is_closed_outward_and_on_the_facets(r0, r1, z0, t):
    n = 24
    V, F = frustum(n, r0, r1)
    f = cone_of(V, F)[0]
    design = shapely.box(-14, -8, 14, 8).difference(shapely.box(-3, -2, 3, 2)).intersection(f.polygon)
    P, Q = onto(*extrude([orient(design, 1.0)], t, z0), f)
    assert is_watertight(Q)
    assert signed_volume(P, Q) == pytest.approx(design.area * t, rel=0.08)
    # height above the facet under each point: between z0 and z0 + t
    slope = math.atan2((r0 - r1) * math.cos(math.pi / n), H)
    angle = np.arctan2(P[:, 1], P[:, 0])
    local = np.mod(angle, 2 * math.pi / n) - math.pi / n
    reach = np.hypot(P[:, 0], P[:, 1]) * np.cos(local)
    apothem = (r0 + (r1 - r0) * P[:, 2] / H) * math.cos(math.pi / n)
    above = (reach - apothem) * math.cos(slope)
    assert above.min() >= z0 - 1e-3 and above.max() <= z0 + t + 1e-3


def test_pointed_and_half_cones_and_what_is_not_a_cone():
    V, F = frustum(48, 20.0, 0.5)
    f = cone_of(V, F)[0]
    P, Q = onto(*extrude([orient(f.polygon, 1.0)], 0.5, -0.5), f)
    assert is_watertight(Q) and np.isfinite(P).all()
    V, F = frustum(25, 20.0, 26.0, a0=math.pi, a1=2 * math.pi, closed=False)
    assert len(cone_of(V, F)) == 1
    assert not cone_of(*frustum(48, 20.0, 20.0))            # a cylinder
    assert not cone_of(*frustum(48, 10.0, 45.0))            # too flat
    assert not cone_of(*frustum(4, 20.0, 26.0))             # a box with sloped walls


@pytest.mark.parametrize("fit", ["inlay", "raised"])
def test_apply_on_a_cup_of_a_project(tmp_path, fit):
    V, F = frustum(64, 22.0, 30.0)
    path = str(tmp_path / "cup.3mf")
    write_3mf(path, [Part("cup", V, F, "#cccccc", 1)], "cup", "orca")
    oid = Project(path).objects()[0].id
    face = next(x for x in engine.list_faces(path, oid)["faces"] if x["dir"] == "cone")
    out = str(tmp_path / "out.3mf")
    _dest, report = engine.apply_to_project(os.path.join(EXAMPLES, "badge.svg"), path, oid, out,
                                            Options(fit=fit), face_id=face["id"])
    assert len(report) >= 3 and all(r["watertight"] for r in report)


@pytest.mark.parametrize("r0,r1", [(22.0, 32.0), (32.0, 22.0)])
def test_the_default_design_lands_whole_on_the_band(r0, r1):
    f = cone_of(*frustum(64, r0, r1))[0]
    sx, sy, rw, rh, _x, _y, _c = engine.design_size(100, 100, *f.size, 0.0, band=f.wrap.band)
    assert shapely.box(-rw / 2, -rh / 2, rw / 2, rh / 2).within(f.polygon)
