# -*- coding: utf-8 -*-
"""Objects scaled on the plate, and the 3D preview with nothing in a group."""
import re
import zipfile

import numpy as np
import pytest
import shapely
from shapely.geometry.polygon import orient

from orca_svg_multicor import engine
from orca_svg_multicor.mesh import extrude
from orca_svg_multicor.project3mf import Project
from orca_svg_multicor.service import pack_preview
from orca_svg_multicor.threemf import Part, write_3mf


def _scaled_cube(tmp_path, sx, sy, sz):
    V, F = extrude([orient(shapely.box(0, 0, 20, 20), 1.0)], 20.0, 0.0)
    path, out = str(tmp_path / "a.3mf"), str(tmp_path / "b.3mf")
    write_3mf(path, [Part("cube", V, F, "#cccccc", 1)], "cube", "orca")
    with zipfile.ZipFile(path) as z, zipfile.ZipFile(out, "w") as w:
        for name in z.namelist():
            data = z.read(name)
            if name == "3D/3dmodel.model":
                data = re.sub(rb"<item [^>]*?/>", lambda m: re.sub(rb' transform="[^"]*"', b"", m.group(0)).replace(
                    b"<item ", b'<item transform="%d 0 0 0 %d 0 0 0 %d 0 0 0" ' % (sx, sy, sz)), data)
            w.writestr(name, data)
    return out, Project(out).objects()[0].id


def test_scaled_object_is_measured_as_on_the_plate(tmp_path):
    path, oid = _scaled_cube(tmp_path, 2, 2, 2)
    top = next(f for f in engine.list_faces(path, oid)["faces"] if f["dir"] == "top")
    assert (top["w"], top["h"]) == pytest.approx((40, 40), abs=0.1)


def test_uneven_scale_is_refused(tmp_path):
    path, oid = _scaled_cube(tmp_path, 2, 1, 1)
    with pytest.raises(engine.EngineError):
        engine.list_faces(path, oid)


def test_empty_group_in_the_preview():
    m = pack_preview([("#000000", np.empty((0, 3, 3)), False), ("#ffffff", np.eye(3)[None], False)])
    assert len(m["groups"]) == 1
