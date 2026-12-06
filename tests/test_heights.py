# -*- coding: utf-8 -*-
"""A height of its own per color: stepped relief."""
from orca_svg_multicor import engine
from orca_svg_multicor.i18n import Translator
from orca_svg_multicor.options import Options

import shapely


def _build(sink, choices, **kw):
    regions = {"#ff0000": [shapely.box(0, 0, 10, 10)], "#0000ff": [shapely.box(20, 0, 25, 5)]}
    opts = Options(thickness_mm=0.6, **kw)
    parts = engine.build_parts(regions, opts, choices, Translator(), engine.Reporter(),
                               z0=-0.6 if sink else 0.0, thickness=0.6, sink=sink,
                               thickness_of=lambda c: engine.own_thickness(opts, choices, c))
    return {p.color: (round(float(p.V[:, 2].min()), 3), round(float(p.V[:, 2].max()), 3)) for p in parts}


def test_raised_colors_start_together_and_end_at_their_own_height():
    z = _build(False, {"#ff0000": {"height": 2}, "#0000ff": {"height": 0}})
    assert z == {"#ff0000": (0.0, 2.0), "#0000ff": (0.0, 0.6)}


def test_inlaid_colors_end_flush_with_the_face():
    z = _build(True, {"#ff0000": {"height": 2}})
    assert z == {"#ff0000": (-2.0, 0.0), "#0000ff": (-0.6, 0.0)}


def test_own_height_in_layers_and_bad_values():
    opts = Options(thickness_mode="layers")
    assert engine.own_thickness(opts, {"a": {"height": 5}}, "a", {"lh": 0.2, "h1": 0.3}, True) == 1.1
    for bad in ("x", -1, 0, None, 1e9):
        assert engine.own_thickness(opts, {"a": {"height": bad}}, "a") is None
