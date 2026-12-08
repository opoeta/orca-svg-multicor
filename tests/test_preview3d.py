# -*- coding: utf-8 -*-
"""The 3D preview: the same geometry as applying, nothing written."""
import os

import numpy as np
import pytest

from conftest import EXAMPLES
from orca_svg_multicor import engine
from orca_svg_multicor.mesh import extrude
from orca_svg_multicor.options import Options
from orca_svg_multicor.project3mf import Project
from orca_svg_multicor.threemf import Part, write_3mf

import shapely
from shapely.geometry.polygon import orient

SVG = os.path.join(EXAMPLES, "badge.svg")


def _box(tmp_path):
    V, F = extrude([orient(shapely.box(0, 0, 40, 40), 1.0)], 20.0, 0.0)
    path = str(tmp_path / "box.3mf")
    write_3mf(path, [Part("box", V, F, "#cccccc", 1)], "box", "orca")
    return path, Project(path).objects()[0].id


@pytest.mark.parametrize("surface", ["top", "decal_top"])
def test_preview_shows_object_and_colors_and_writes_nothing(tmp_path, surface):
    path, oid = _box(tmp_path)
    face = next(f for f in engine.list_faces(path, oid)["faces"] if f["dir"] == surface)
    before = sorted(os.listdir(tmp_path))
    groups = engine.apply_to_project(SVG, path, oid, str(tmp_path / "out.3mf"), Options(),
                                     face_id=face["id"], preview=True)
    assert sorted(os.listdir(tmp_path)) == before
    assert len(groups) >= 4 and groups[0][0] == engine.OBJECT_GRAY
    points = np.concatenate([t.reshape(-1, 3) for _c, t, _o in groups])
    assert np.ptp(points, axis=0) == pytest.approx([40, 40, 20], abs=0.01)


def test_preview_of_a_new_object(tmp_path):
    groups = engine.generate(SVG, str(tmp_path / "none"), Options(), preview=True)
    assert len(groups) >= 3 and not os.path.exists(tmp_path / "none")


def test_packed_preview_keeps_the_corners():
    import base64
    import zlib
    from orca_svg_multicor.service import pack_preview
    tris = np.random.default_rng(0).uniform(-80, 220, (50, 3, 3))
    m = pack_preview([("#ff0000", tris, False)])
    q = np.frombuffer(zlib.decompress(base64.b64decode(m["groups"][0]["data"])), "<i2")
    assert np.allclose(q.reshape(-1, 3, 3) * m["step"] + m["low"], tris, atol=m["step"])
