# -*- coding: utf-8 -*-
"""Saved arts, the same design on identical objects, and the thin-detail warning."""
import base64
import os

import pytest
import shapely
from shapely.geometry.polygon import orient

from conftest import EXAMPLES
from orca_svg_multicor import engine
from orca_svg_multicor.host import BaseHost
from orca_svg_multicor.mesh import extrude
from orca_svg_multicor.project3mf import Project
from orca_svg_multicor.service import Service
from orca_svg_multicor.threemf import Part, write_3mf

SVG = os.path.join(EXAMPLES, "badge.svg")


def _service(monkeypatch, tmp_path):
    import orca_svg_multicor.service as S
    monkeypatch.setattr(S, "plugin_data_dir", lambda: str(tmp_path / "data"))
    out, cfg = [], {}
    return Service(BaseHost(), (lambda: cfg, cfg.update), out.append), out


def test_arts_are_kept(monkeypatch, tmp_path):
    service, out = _service(monkeypatch, tmp_path)
    service.handle({"action": "arts", "save": "vial", "art": {"svg": SVG}})
    service.handle({"action": "arts"})
    assert out[-1]["arts"] == {"vial": {"svg": SVG}}


def test_names_go_one_per_object(monkeypatch, tmp_path):
    V, F = extrude([orient(shapely.box(0, 0, 40, 40), 1.0)], 10.0, 0.0)
    path = str(tmp_path / "two.3mf")
    write_3mf(path, [Part("box", V, F, "#cccccc", 1)], "box", "orca")
    service, out = _service(monkeypatch, tmp_path)
    oid = Project(path).objects()[0].id
    top = next(f for f in engine.list_faces(path, oid)["faces"] if f["dir"] == "top")["id"]
    rgba = bytes([200, 0, 0, 255]) * 400
    picture = {"data": base64.b64encode(rgba).decode(), "width": 20, "height": 20, "colors": 1, "width_mm": 10}
    msg = {"action": "apply", "svg": SVG, "project": path, "object_id": oid, "object_ids": [oid],
           "face_id": top, "pictures": [picture], "options": {"apply_output": "project"}}
    service.handle(msg)
    assert [m["type"] for m in out if m["type"] in ("done", "error")] == ["done"]
    msg["pictures"] = [picture, picture]
    service.handle(msg)
    assert out[-1]["type"] == "error"


def test_thin_lines_are_reported():
    class Rep(engine.Reporter):
        seen = []

        def warn(self, key, **params):
            self.seen.append(key)

    from orca_svg_multicor import geometry as G
    assert G  # the warning comes from the share of area the opening moved
    engine._warn_thin(Rep(), 0.10, type("O", (), {"min_detail_mm": 0.4}))
    engine._warn_thin(Rep(), 0.01, type("O", (), {"min_detail_mm": 0.4}))
    assert Rep.seen == ["warn.thin"]


def test_qr_is_two_tiling_colors():
    svg = engine.qr_svg("https://example.com", 30)
    assert svg.count("<path") == 2 and 'width="30.000mm" height="30.000mm"' in svg
    with pytest.raises(engine.EngineError):
        engine.qr_svg("x" * 5000, 30)
