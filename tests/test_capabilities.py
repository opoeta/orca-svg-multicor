"""
The OrcaSlicer glue, against a stand-in `orca` module that mirrors the host API
(registration, pages, script capabilities, host.ui, presets).
"""
import importlib
import json
import os
import shutil
import sys
import types

import pytest

from conftest import EXAMPLES
from orca_stub import _Progress, make_orca


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    orca = make_orca(tmp_path)
    monkeypatch.setitem(sys.modules, "orca", orca)
    monkeypatch.setenv("APPDATA", str(tmp_path))          # data folder goes to tmp
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("orca_svg_multicor")]:
        monkeypatch.delitem(sys.modules, name)
    pkg = importlib.import_module("orca_svg_multicor")
    orca.plugin_class().register_capabilities()
    caps = {c.__name__: c for c in orca.registered}
    yield orca, caps, pkg
    for name in [m for m in sys.modules if m.startswith("orca_svg_multicor")]:
        sys.modules.pop(name, None)


def configure(cap, tmp_path):
    inp, out = tmp_path / "in", tmp_path / "out"
    inp.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    cap.save_config(json.dumps({"input_folder": str(inp), "output_folder": str(out)}))
    return inp, out


def test_registration(plugin):
    orca, caps, pkg = plugin
    # with plugin pages available, the window is not offered: one page, one script
    assert set(caps) == {"PanelPage", "BatchConvert"}
    names = {c().get_name() for c in caps.values()}
    assert names == {"SVG Multicolor", "SVG Multicolor - batch"}
    assert isinstance(caps["PanelPage"]().get_default_config(), dict)


def test_config_tab_pages(plugin):
    orca, caps, _ = plugin
    page = caps["PanelPage"]()
    assert page.has_config_ui() is True
    html = page.get_config_ui()
    assert "window.SVGM_CFG" in html and "/*BOOT*/" not in html
    assert '"lang": "pt_BR"' in html and "## " in html        # translated, with the changelog
    batch = caps["BatchConvert"]()
    assert batch.get_default_config() == {}
    assert "SVG Multicolor" in batch.get_config_ui()


def test_batch_uses_the_page_settings(plugin, tmp_path):
    orca, caps, _ = plugin
    page = caps["PanelPage"]()
    batch = caps["BatchConvert"]()
    page.save_config(json.dumps({"size_mm": 42}))
    assert batch._store()[0]()["size_mm"] == 42


def test_page_ui_icon_and_messages(plugin, tmp_path):
    orca, caps, _ = plugin
    page = caps["PanelPage"]()
    configure(page, tmp_path)
    html = page.get_ui()
    assert '"lang": "pt_BR"' in html                        # follows OrcaSlicer's language
    icon = page.get_icon()
    assert os.path.isfile(icon) and icon.endswith(".png")
    assert not os.path.isfile(icon[:-4] + ".svg")  # OrcaSlicer tries <name>.svg first: none, so the PNG
    with open(icon, "rb") as f:
        head = f.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(head[16:20], "big") == int.from_bytes(head[20:24], "big") == 40   # the tab is 20 px
    page.on_message({"action": "init"})
    init = next(m for m in page.posted if m["type"] == "init")
    assert [f["color"] for f in init["filaments"]] == ["#ffffff", "#101010"]
    badge = os.path.join(EXAMPLES, "badge.svg")
    page.on_message(json.dumps({"action": "analyze", "svg": badge}))   # JSON strings too
    assert any(m["type"] == "analysis" for m in page.posted)
    page.on_message({"action": "generate", "svg": badge, "options": {}, "colors": [],
                     "reopen": True})
    done = next(m for m in page.posted if m["type"] == "done")
    assert os.path.isfile(done["path"])
    assert done["open_after"] is True        # a new object goes back to OrcaSlicer
    dlg = orca.host.ui.dialogs[-1]                         # generate runs behind the native dialog
    assert dlg.values and dlg.closed


def test_page_generate_can_be_cancelled(plugin, tmp_path):
    orca, caps, _ = plugin
    page = caps["PanelPage"]()
    configure(page, tmp_path)
    orca.host.ui.create_progress_dialog = lambda *a, **k: _Progress(cancel_at=0)
    page.on_message({"action": "generate", "svg": os.path.join(EXAMPLES, "badge.svg"),
                     "options": {}, "colors": []})
    assert page.posted[-1]["type"] == "cancelled"


def test_window_runs_heavy_work_in_a_thread(plugin, tmp_path):
    orca, caps, pkg = plugin
    win_cap = pkg._capabilities.PanelWindow()        # only registered without plugin pages
    configure(win_cap, tmp_path)
    assert win_cap.execute().status == "success"
    win = orca.host.ui.windows[-1]
    assert "SVGM_BOOT" in win.html
    win_cap.on_message({"action": "init"})
    assert win.posted[0]["type"] == "init"
    win_cap.on_message({"action": "analyze", "svg": os.path.join(EXAMPLES, "badge.svg")})
    win_cap._worker.join(60)
    assert any(m["type"] == "analysis" for m in win.posted)
    assert win_cap.execute().message == "already open"


def test_batch_converts_the_input_folder(plugin, tmp_path):
    orca, caps, _ = plugin
    page = caps["PanelPage"]()
    batch = caps["BatchConvert"]()
    inp, out = configure(page, tmp_path)
    shutil.copy(os.path.join(EXAMPLES, "badge.svg"), inp / "a.svg")
    (inp / "broken.svg").write_text("<svg", encoding="utf-8")
    result = batch.execute()
    assert result.status == "success"
    assert (out / "a_multicolor.3mf").is_file() and (out / "batch_report.txt").is_file()
    assert len(orca.host.ui.messages) == 1                   # one summary, not one box per file
    assert "1" in orca.host.ui.messages[0][1]


def test_batch_with_empty_folder_is_skipped(plugin, tmp_path):
    orca, caps, _ = plugin
    page = caps["PanelPage"]()
    batch = caps["BatchConvert"]()
    configure(page, tmp_path)
    assert batch.execute().status == "skipped"


def test_light_modules_do_not_import_numpy_or_shapely():
    import subprocess
    code = ("import sys; sys.path.insert(0, 'src');"
            "import orca_svg_multicor.service, orca_svg_multicor.panel, orca_svg_multicor.host;"
            "heavy = [m for m in ('numpy', 'shapely', 'svgelements') if m in sys.modules];"
            "print(heavy); sys.exit(1 if heavy else 0)")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_run_captured_opens_no_file_descriptor(tmp_path):
    """Pipes are opened by descriptor, which OrcaSlicer asks about without a target."""
    from orca_svg_multicor.host import run_captured
    seen = []

    def hook(event, args):
        if event == "open" and args and not isinstance(args[0], str):
            seen.append(args[0])

    sys.addaudithook(hook)       # stays installed; it only records
    out = run_captured([sys.executable, "-c", "print('picked')"], folder=str(tmp_path))
    before = len(seen)
    assert out.strip() == "picked"
    assert before == 0, seen
    assert not list(tmp_path.iterdir())      # temporary files removed


# ---------------------------------------------------------------- OrcaSlicer's audit rules
def test_nothing_shipped_or_written_trips_the_denied_names(tmp_path):
    """OrcaSlicer refuses plugins any path with a folder named "conf", "cert", "secret"..."""
    from orca_svg_multicor.host import Log, default_folders, denied_name
    data = str(tmp_path)
    pkg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "src", "orca_svg_multicor")
    for root, dirs, files in os.walk(pkg):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in dirs + files:
            assert not denied_name(os.path.join(root, name), pkg), name
    for path in default_folders(data) + (Log(data).path,):
        assert not denied_name(path, data), path
    linux = "/home/me/.config/OrcaSlicer"
    assert denied_name(linux + "/svg_multicor/3mf_output", linux) is None
    assert denied_name("/home/me/.config/logo.svg", linux) is None
    flatpak = "/home/me/.var/app/orca/config/OrcaSlicer"
    assert denied_name(flatpak + "/svg_multicor/3mf_output", flatpak) is None
    assert denied_name(flatpak + "/certs/a.svg", flatpak) == "certs"
    assert denied_name("/home/me/config/logo.svg", linux) == "config"
    assert denied_name("/home/me/OrcaSlicer.conf", linux) == "OrcaSlicer.conf"
    assert denied_name("/home/me/Conferencia/badge.svg", linux) is None


def test_service_explains_blocked_paths(tmp_path):
    from orca_svg_multicor.host import BaseHost
    from orca_svg_multicor.service import Service
    out = []
    svc = Service(BaseHost(), (lambda: {"language": "pt_BR"}, lambda c: True), out.append)
    folder = tmp_path / "certificates"
    folder.mkdir()
    svg = folder / "a.svg"
    shutil.copy(os.path.join(EXAMPLES, "badge.svg"), svg)
    svc.handle({"action": "analyze", "svg": str(svg)})
    err = out[-1]
    assert err["type"] == "error" and "certificates" in err["text"]
    assert err["text"] == svc.tr("error.denied_name", path=str(svg))


def test_permission_errors_get_a_clear_message(monkeypatch):
    from orca_svg_multicor import engine
    from orca_svg_multicor.host import BaseHost
    from orca_svg_multicor.service import Service
    out = []
    svc = Service(BaseHost(), (lambda: {}, lambda c: True), out.append)

    def blocked(*a, **k):
        raise PermissionError("Plugin attempted an audited operation without permission")

    monkeypatch.setattr(engine, "analyze", blocked)
    svc.handle({"action": "analyze", "svg": os.path.join(EXAMPLES, "badge.svg")})
    assert out[-1]["type"] == "error"
    assert out[-1]["text"].startswith("OrcaSlicer blocked the plugin")


def test_open_path_hands_3mf_to_orca_window_or_falls_back(monkeypatch, tmp_path):
    from orca_svg_multicor import host as H
    f = tmp_path / "result.3mf"
    f.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(H, "open_in_orca", lambda p: calls.append(("exe", p)))
    monkeypatch.setattr(H, "send_to_window", lambda hwnd, p: calls.append(("ipc", hwnd, p)))
    h = H.OrcaHost(types.SimpleNamespace(host=None))
    # outside OrcaSlicer there is no OrcaSlicer window in this process
    assert H.find_orca_window() is None
    h.open_path(str(f))
    assert calls == [("exe", str(f))]
    # inside OrcaSlicer: the window gets the file right away, without a new
    # process and without a thread (recent builds ask before a plugin starts one)
    calls.clear()
    monkeypatch.setattr(H, "find_orca_window", lambda: 1234)
    threads = __import__("threading").active_count()
    h.open_path(str(f))
    assert calls == [("ipc", 1234, str(f))]
    assert __import__("threading").active_count() == threads

    # if the window refuses it, the launcher still opens it
    def refuse(hwnd, p):
        raise OSError("gone")
    calls.clear()
    monkeypatch.setattr(H, "send_to_window", refuse)
    h.open_path(str(f))
    assert calls == [("exe", str(f))]


def test_restore_defaults_is_not_undone_by_the_settings_copy(plugin):
    orca, caps, pkg = plugin
    page = caps["PanelPage"]()
    default = page.get_default_config()["thickness_mm"]
    page.on_message({"action": "save_settings", "settings": {"thickness_mm": 1.2}, "quiet": True})
    # Config tab > Restore defaults: OrcaSlicer stores get_default_config()
    page.save_config(json.dumps(page.get_default_config()))
    again = caps["PanelPage"]()                     # OrcaSlicer started again
    again._config = page._config
    again.on_message({"action": "init"})
    assert json.loads(again.get_config())["thickness_mm"] == default
    # a new install (an empty config) takes the settings of the last start
    fresh = caps["PanelPage"]()
    fresh.on_message({"action": "init"})
    assert json.loads(fresh.get_config())["thickness_mm"] == default
    page.on_message({"action": "save_settings", "settings": {"thickness_mm": 0.8}, "quiet": True})
    newer = caps["PanelPage"]()
    newer.on_message({"action": "init"})
    assert json.loads(newer.get_config())["thickness_mm"] == 0.8


def test_folders_are_listed_without_glob(tmp_path):
    """OrcaSlicer on Windows asks permission for glob's wildcard pattern even inside its own data folder."""
    from orca_svg_multicor.host import files_with
    for name in ("b.SVG", "a.svg", ".hidden.svg", "c.3mf"):
        (tmp_path / name).write_text("")
    assert [os.path.basename(p) for p in files_with(str(tmp_path), ".svg")] == ["a.svg", "b.SVG"]
    assert files_with(str(tmp_path / "missing"), ".svg") == []
    pkg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "src", "orca_svg_multicor")
    for root, _dirs, files in os.walk(pkg):
        for name in files:
            if name.endswith(".py"):
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    assert "glob(" not in f.read(), name
