# -*- coding: utf-8 -*-
"""Pictures (images and typed text) turned into flat-color SVGs."""
import base64

import numpy as np
import pytest

from orca_svg_multicor import engine, raster
from orca_svg_multicor.errors import EngineError
from orca_svg_multicor.options import Options


def _picture():
    px = np.zeros((60, 80, 4), np.uint8)
    px[10:50, 10:70] = (200, 20, 20, 255)
    yy, xx = np.mgrid[0:60, 0:80]
    px[(xx - 40) ** 2 + (yy - 30) ** 2 < 15 ** 2] = (20, 20, 220, 255)
    px[20, 15] = (20, 20, 220, 255)                  # a stray pixel
    return px


def test_picture_becomes_one_shape_per_color():
    shapes = dict(raster.trace(_picture().tobytes(), 80, 60, 4))
    assert sorted(shapes) == ["#1414dc", "#c81414"]
    red, blue = shapes["#c81414"], shapes["#1414dc"]
    assert abs(blue.area - np.pi * 225) < 40
    assert abs(red.area + blue.area - 40 * 60) < 30
    assert red.intersection(blue).area < 1e-6        # neighbors share their edge: no overlap
    assert blue.geom_type == "Polygon"               # the stray pixel is gone


def test_traced_svg_is_read_back_at_its_size(tmp_path):
    svg = engine.trace_svg(_picture().tobytes(), 80, 60, 2, 40.0)
    path = tmp_path / "p.svg"
    path.write_text(svg, encoding="utf-8")
    res = engine.analyze(str(path), Options())
    assert len(res["colors"]) == 2
    assert res["original_mm"] == [30.0, 20.0]         # the drawing: 60 x 40 px at 0.5 mm
    assert abs(res["design_mm"][0] - 30.0) < 0.6


def test_bad_pictures_are_refused():
    for data, w, h in ((b"", 0, 0), (b"1234", 2, 2), (bytes(16), 2, 2), (bytes(4), 5000, 1)):
        with pytest.raises(EngineError):
            engine.trace_svg(data, w, h, 2, 10.0)


def test_service_saves_a_new_svg_without_overwriting(tmp_path):
    from orca_svg_multicor.service import Service
    sent = []
    svc = Service.__new__(Service)
    svc.tr = lambda key, **kw: key
    svc.send, svc.info = sent.append, lambda text: None
    svc.folders = lambda: (str(tmp_path), str(tmp_path))
    svc._inputs = lambda: {"type": "inputs"}
    msg = {"name": "a/b: name.png", "width": 80, "height": 60, "colors": 2,
           "data": base64.b64encode(_picture().tobytes()).decode()}
    svc.do_trace(msg, None)
    svc.do_trace(msg, None)
    paths = [m["path"] for m in sent if m["type"] == "picked"]
    assert len(set(paths)) == 2 and all(p.startswith(str(tmp_path)) for p in paths)
