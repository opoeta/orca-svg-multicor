# -*- coding: utf-8 -*-
"""Replacing or removing a design applied before, and restoring a backup."""
import os
import re
import zipfile

import pytest

from conftest import EXAMPLES
from orca_svg_multicor import engine as E
from orca_svg_multicor.host import BaseHost
from orca_svg_multicor.options import Options
from orca_svg_multicor.project3mf import Project
from orca_svg_multicor.service import Service

BADGE = os.path.join(EXAMPLES, "badge.svg")


def _face(path, oid, direction):
    return next(f["id"] for f in E.list_faces(path, oid)["faces"] if f["dir"] == direction)


def _parts(path, oid):
    prj = Project(path)
    return len(prj._config_object(oid).findall("part")), len(prj.tagged(oid))


def test_parts_are_tagged_replaced_and_removed(bbs_project, tmp_path):
    oid = Project(bbs_project).objects()[0].id
    top = _face(bbs_project, oid, "top")
    one, two, bare = (str(tmp_path / n) for n in ("one.3mf", "two.3mf", "bare.3mf"))
    opts = Options(fit="raised", max_colors=2)
    E.apply_to_project(BADGE, bbs_project, oid, one, opts, face_id=top)
    total, mine = _parts(one, oid)
    assert mine == total - 1 > 0
    assert _face(one, oid, "top") == top              # the surfaces ignore the plugin's parts
    E.apply_to_project(BADGE, one, oid, two, opts, face_id=top, replace=True)
    assert _parts(two, oid) == (total, mine)          # replaced, not added
    E.remove_design(two, [oid], bare)
    assert _parts(bare, oid) == (1, 0)
    with zipfile.ZipFile(bare) as z:                  # no mesh left behind
        assert len(re.findall(r"<object\b", z.read("3D/Objects/object_1.model").decode())) == 1
    assert Project(bare).object_mesh(oid)[1].shape == Project(bbs_project).object_mesh(oid)[1].shape


def test_decal_paint_goes_back_but_paint_made_since_stays(bbs_project, tmp_path):
    oid = Project(bbs_project).objects()[0].id
    face = _face(bbs_project, oid, "decal_top")
    painted, bare = str(tmp_path / "p.3mf"), str(tmp_path / "b.3mf")
    undo = []
    E.apply_to_project(BADGE, bbs_project, oid, painted, Options(max_colors=2), face_id=face, undo=undo)
    log = undo[0]["changes"]
    assert log
    # someone paints one of those triangles again, in OrcaSlicer
    prj = Project(painted)
    prj.paint(oid, lambda V, F, old, m: {log[0][1]: "8"})
    prj.save(painted)
    E.remove_design(painted, [oid], bare, undo)
    codes = []
    Project(bare).paint(oid, lambda V, F, old, m: codes.extend(old) or {})
    assert codes[log[0][1]] == "8" and sum(1 for c in codes if c) == 1
    assert undo == []


def test_engrave_and_emboss_without_color(bbs_project, tmp_path):
    oid = Project(bbs_project).objects()[0].id
    top = _face(bbs_project, oid, "top")
    for fit, subtype, z in (("engrave", "negative_part", (9.4, 10.2)), ("emboss", "normal_part", (10.0, 10.6))):
        out = str(tmp_path / (fit + ".3mf"))
        _p, made = E.apply_to_project(BADGE, bbs_project, oid, out, Options(fit=fit, thickness_mm=0.6), face_id=top)
        assert len(made) == 1                          # every color as one shape
        part = Project(out)._config_object(oid).findall("part")[-1]
        assert part.get("subtype") == subtype
        assert {m.get("key"): m.get("value") for m in part.findall("metadata")}["extruder"] == "1"
        prj = Project(out)
        mesh = prj._object_el("3D/Objects/object_1.model", part.get("id")).find(
            "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}mesh")
        zs = [float(v.get("z")) for v in mesh.iter("{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}vertex")]
        assert (min(zs), max(zs)) == pytest.approx(z, abs=1e-3)


def test_one_nozzle_stacks_colors_by_layer(bbs_project, tmp_path):
    opts = Options(stack_colors=True, max_colors=3, thickness_mode="layers", thickness_layers=2,
                   layer_height_mm=0.2)
    _dest, rep = E.generate(BADGE, str(tmp_path), opts, heights={"lh": 0.2, "h1": 0.2})
    assert len(rep) == 3 and "swap_layer" not in rep[0]          # the first color starts the print
    assert [(r["swap_layer"], r["swap_z"]) for r in rep[1:]] == [(3, 0.4), (5, 0.8)]
    # on the top of a 20 mm cube: the first color starts above the object
    oid = Project(bbs_project).objects()[0].id
    _p, rep = E.apply_to_project(BADGE, bbs_project, oid, str(tmp_path / "s.3mf"), opts,
                                 face_id=_face(bbs_project, oid, "top"))
    assert [r["swap_z"] for r in rep] == [20.0, 20.4, 20.8]
    with pytest.raises(E.EngineError):
        E.apply_to_project(BADGE, bbs_project, oid, str(tmp_path / "f.3mf"), opts,
                           face_id=_face(bbs_project, oid, "front"))


def test_contrast_outline(bbs_project, tmp_path):
    opts = Options(outline_mm=1.0, outline_filament=3, max_colors=2, size_mode="width", size_mm=30)
    fils = [{"n": 3, "color": "#ff0000", "name": "red"}]
    parts = E.generate(BADGE, "", opts, filaments=fils, preview=True)
    _dest, rep = E.generate(BADGE, str(tmp_path), opts, filaments=fils)
    assert rep[-1]["filament"] == 3 and rep[-1]["color"] == "#ff0000" and rep[-1]["watertight"]
    assert len(parts) == len(rep)
    # on a face, the border stays on it
    oid = Project(bbs_project).objects()[0].id
    big = Options(outline_mm=5.0, outline_filament=2, apply_fraction=1.0, fit="raised")
    _p, rep = E.apply_to_project(BADGE, bbs_project, oid, str(tmp_path / "o.3mf"), big,
                                 face_id=_face(bbs_project, oid, "top"))
    prj = Project(str(tmp_path / "o.3mf"))
    V, _F = prj.object_mesh(oid)
    assert rep[-1]["filament"] == 2 and abs(V[:, :2]).max() <= 10.0 + 1e-3


def test_press_fit_pieces_and_pocket_plate(tmp_path):
    opts = Options(press_fit=True, clearance_mm=0.2, max_colors=2, thickness_mm=1.0, size_mode="width", size_mm=40)
    dest, rep = E.generate(BADGE, str(tmp_path), opts)
    assert dest.endswith("_inlay.3mf") and all(r["watertight"] for r in rep)
    prj = Project(dest)
    objs = prj.objects()
    assert len(objs) == 3                             # the plate and one piece per color
    plate = objs[0]
    assert plate.size[2] == pytest.approx(2.0)        # 1 mm floor and 1 mm deep pockets
    for piece in objs[1:]:
        assert piece.size[2] == pytest.approx(1.0)
        assert piece.world_bbox[0][0] > plate.world_bbox[1][0]      # beside the plate
    # each piece is smaller than its pocket by the clearance
    floor, rim, pieces = rep[0]["volume_mm3"], rep[1]["volume_mm3"], sum(r["volume_mm3"] for r in rep[2:])
    pockets = floor * 1.0 - rim                       # the plate's area x 1 mm, less the rim
    assert 0.7 * pockets < pieces < pockets


def test_decal_on_a_clone_paints_only_that_object(tmp_path):
    from conftest import cube
    from orca_svg_multicor.threemf import Part, write_orca_objects
    V, F = cube(20.0, 0.0)
    src, out = str(tmp_path / "clones.3mf"), str(tmp_path / "painted.3mf")
    write_orca_objects(src, [("a", [Part("a", V, F, "#808080")], (0, 0)), ("b", [Part("b", V, F, "#808080")], (40, 0))])
    with zipfile.ZipFile(src) as z:                   # b uses a's mesh, as OrcaSlicer's clones do
        files = {n: z.read(n) for n in z.namelist()}
    files["3D/3dmodel.model"] = files["3D/3dmodel.model"].replace(b"object_2.model\" objectid=\"3\"",
                                                                  b"object_1.model\" objectid=\"1\"")
    files["Metadata/model_settings.config"] = files["Metadata/model_settings.config"].replace(
        b'<part id="3"', b'<part id="1"')
    with zipfile.ZipFile(src, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    assert {m[:2] for m in Project(src)._unique_meshes("4")} == {("3D/Objects/object_1.model", "1")}
    E.apply_to_project(BADGE, src, "2", out, Options(max_colors=2), face_id=_face(src, "2", "decal_top"))
    prj = Project(out)
    painted = {}
    for oid in ("2", "4"):
        codes = []
        prj.paint(oid, lambda V, F, old, m: codes.extend(old) or {})
        painted[oid] = sum(1 for c in codes if c)
    assert painted["2"] > 0 and painted["4"] == 0
    assert len(prj._config_object("2").findall("part")) == 1
    assert prj.object_mesh("2")[1].shape == prj.object_mesh("4")[1].shape


def test_decal_painting_reports_progress_and_can_be_cancelled(bbs_project, tmp_path):
    class Stop(E.Reporter):
        def progress(self, fraction, key=None, **params):
            if key == "progress.mesh" and fraction > 0.7:     # in the painting itself
                raise E.Cancelled()

    oid = Project(bbs_project).objects()[0].id
    out = str(tmp_path / "never.3mf")
    with pytest.raises(E.Cancelled):
        E.apply_to_project(BADGE, bbs_project, oid, out, Options(max_colors=2),
                           face_id=_face(bbs_project, oid, "decal_top"), rep=Stop())
    assert not os.path.exists(out)


def _svc(tmp_path, monkeypatch):
    import orca_svg_multicor.service as S
    monkeypatch.setattr(S, "plugin_data_dir", lambda: str(tmp_path / "data"))
    out, cfg = [], {}
    return Service(BaseHost(), (lambda: cfg, cfg.update), out.append), out


def test_several_designs_in_one_apply(bbs_project, tmp_path, monkeypatch):
    svc, out = _svc(tmp_path, monkeypatch)
    oid = Project(bbs_project).objects()[0].id
    item = {"svg": BADGE, "object_id": oid, "options": {"fit": "raised", "max_colors": 2}}
    queue = [dict(item, face_id=_face(bbs_project, oid, d)) for d in ("top", "front")]
    msg = {"action": "apply", "project": bbs_project, "queue": queue, "options": {"apply_output": "project"},
           "mtime": os.path.getmtime(bbs_project) + 1}
    svc.handle(msg)
    assert out[-1]["type"] == "error"                 # the file changed since: the surfaces may differ
    msg["mtime"] -= 1
    svc.handle(msg)
    assert out[-1]["type"] == "done" and len(out[-1]["report"]) == 4
    assert len(os.listdir(tmp_path / "data" / "backups")) == 1          # one backup for all
    assert _parts(bbs_project, oid) == (5, 4)


def test_restore_a_backup(bbs_project, tmp_path, monkeypatch):
    svc, out = _svc(tmp_path, monkeypatch)
    oid = Project(bbs_project).objects()[0].id
    before = open(bbs_project, "rb").read()
    svc.handle({"action": "apply", "svg": BADGE, "project": bbs_project, "object_id": oid,
                "face_id": _face(bbs_project, oid, "top"), "options": {"apply_output": "project"}})
    assert open(bbs_project, "rb").read() != before
    svc.handle({"action": "backups", "project": bbs_project})
    items = out[-1]["items"]
    assert out[-1]["type"] == "backups" and len(items) == 1
    svc.handle({"action": "restore", "project": bbs_project, "name": items[0]["name"]})
    assert open(bbs_project, "rb").read() == before
    assert len(out[-1]["items"]) == 2                 # the applied version is kept too
    svc.handle({"action": "restore", "project": bbs_project, "name": "../x.3mf"})
    assert out[-1]["type"] == "error"
    svc.handle({"action": "remove", "project": bbs_project, "object_id": oid,
                "options": {"apply_output": "project"}})
    assert out[-1]["type"] == "error"                 # nothing of the plugin's left on it
