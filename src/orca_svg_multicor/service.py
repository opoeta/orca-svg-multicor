# -*- coding: utf-8 -*-
"""
The bridge between the web page and the engine.

The page sends {"action": ..., ...}; the service answers with one or more
{"type": ..., ...} messages through `respond`. All user-facing text is
translated here, in the language chosen in the page (or OrcaSlicer's).

Actions are split in two groups:
  QUICK  - touch the host (plate, filaments, dialogs) and must run on
           OrcaSlicer's UI thread;
  HEAVY  - geometry work, may run on a worker thread (window mode) or on the UI
           thread behind a native progress dialog (page mode).
"""

import base64
import itertools
import json
import os
import re
import time
import traceback
import zlib

from . import i18n
from ._version import __version__
from .deps import load_engine
from .errors import Cancelled, EngineError, UserError
from .host import (Log, default_folders, denied_name, files_with, plugin_data_dir,
                   read_for_update, read_settings_copy, user_folders, write_settings_copy)
from .options import Options

def pack_preview(groups):
    """
    The triangles for the page, small: a high-poly object is hundreds of
    thousands of them, and the message reaches the window as one piece of text.
    Corners on a 16-bit grid over the whole scene, deflated.
    """
    groups = [g for g in groups if len(g[1])]
    if not groups:
        raise EngineError("error.nothing_on_face")
    low = [min(t[..., d].min() for _c, t, _o in groups) for d in range(3)]
    size = max(t[..., d].max() - low[d] for _c, t, _o in groups for d in range(3))
    step = float(size) / 32767 or 1.0
    return {"low": [float(v) for v in low], "step": step, "groups": [
        {"color": c, "over": over, "data": base64.b64encode(zlib.compress(
            ((t - low) / step).round().astype("<i2").tobytes(), 6)).decode("ascii")}
        for c, t, over in groups]}


QUICK = {"init", "set_language", "filaments", "plate", "pick", "upload", "inputs",
         "save_settings", "arts", "open_path", "reset_settings", "changelog", "describe_colors",
         "backups", "restore"}
HEAVY = {"analyze", "generate", "apply", "objects", "faces", "face_context", "paint_fill", "trace", "qr", "preview3d",
         "remove"}
BACKUP_NAME = re.compile(r"-(\d{8}-\d{6})(?:_\d+)?\.3mf", re.IGNORECASE)   # after the project's name
QUEUE_MAX = 50
_NAMES = itertools.count()      # lettering files of one apply: each its own
UNDO_FILE = "decal_undo.json"
UNDO_PROJECTS = 20
UPLOAD_LIMIT = 64 * 1024 * 1024
ORIGINAL_PREVIEW_LIMIT = 4 * 1024 * 1024


SETTINGS_REV = 3
BACKUPS_KEPT = 20          # copies of projects replaced by "apply" (apply_output "project")


def settings_defaults():
    inp, out = default_folders()
    d = {"language": "auto", "input_folder": inp, "output_folder": out,
         "target": "plate", "open_after": False, "icon_mode": "path",
         "ask_colors": True,
         "apply_output": "project"}   # project (replaced, after a backup) | copy (<name>_svg.3mf)
    d.update(Options.DEFAULTS)
    return d


def copy_file(src, dst, chunk=1 << 20):
    """
    Copies with one open() per file instead of shutil.copyfile. OrcaSlicer
    judges shutil.copyfile's source and destination together: a backup with
    a new name each time made it ask permission at every apply. Each open()
    is judged alone, and the plugin's data folder needs no permission.
    """
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            block = fi.read(chunk)
            if not block:
                break
            fo.write(block)


def _paint_ops(msg):
    """The page's paint operations (brush strokes, filled areas), as a list of dicts."""
    ops = msg.get("paint")
    if not isinstance(ops, list):
        return []
    return [op for op in ops[:2000] if isinstance(op, dict)]


def _safe_name(name):
    base = os.path.basename(str(name or "")).strip()
    bad = '<>:"/\\|?*' + "".join(chr(i) for i in range(32))
    base = "".join("_" if c in bad else c for c in base).strip(" .")
    return base[:120]


class ServiceReporter:
    """Translates engine messages, feeds the page and the native dialog."""

    def __init__(self, service, progress_dialog=None):
        self.s = service
        self.dialog = progress_dialog
        self._last = (-1, None, 0.0)

    def progress(self, fraction, key=None, **params):
        pct = int(max(0, min(100, round(100 * fraction))))
        text = self.s.tr(key, **params) if key else ""
        last_pct, last_text, last_t = self._last
        now = time.monotonic()
        if pct == last_pct and text == last_text:
            return
        if text == last_text and pct - last_pct < 2 and now - last_t < 0.25 and pct < 100:
            return
        self._last = (pct, text, now)
        self.s.send({"type": "progress", "pct": pct, "text": text})
        if self.dialog is not None and not self.dialog.update(pct, text):
            raise Cancelled()

    def log(self, key, **params):
        self.s.info(self.s.tr(key, **params))

    def warn(self, key, **params):
        self.s.warn(self.s.tr(key, **params))


class Service:
    """
    host:    host.OrcaHost or host.BaseHost
    config:  (get, save) callables for the persistent settings
    respond: callable(dict) delivering a message to the page
    mode:    "page", "window" or "dev" (informational, for the page)
    """

    def __init__(self, host, config, respond, mode="page"):
        self.host = host
        self.get_config, save = config

        def save_config(cfg):
            ok = save(cfg)
            if ok:
                write_settings_copy(cfg)
            return ok

        self.save_config = save_config
        self.respond = respond
        self.mode = mode
        self.log_file = Log()
        self._listing_cache = {}
        self._faces_cache = {}
        self._migrate()
        self.tr = i18n.Translator(self._language_setting())

    # ------------------------------------------------------------ helpers
    def _migrate(self):
        """One-time updates of saved settings, marked by settings_rev."""
        try:
            cfg = self.get_config()
            if "settings_rev" not in cfg:
                # a fresh config: the plugin was (re)installed, maybe from
                # OrcaCloud after a file. The copy in the data folder has the
                # settings the person had.
                copy = read_settings_copy()
                if copy.get("settings_rev"):
                    cfg.update(copy)
                    self.save_config(cfg)
            if int(cfg.get("settings_rev") or 1) >= SETTINGS_REV:
                if read_settings_copy() != cfg:
                    write_settings_copy(cfg)     # the copy follows "Restore defaults" too
                return
            # rev 2: the size became the file's own size by default. Every page
            # saved the old default (width, 100 mm) without anyone choosing it.
            rev = int(cfg.get("settings_rev") or 1)
            if rev < 2 and cfg.get("size_mode") == "width" and float(cfg.get("size_mm") or 0) == 100.0:
                cfg["size_mode"] = "original"
            # rev 3: thin details and sharp tips are cleaned by default (0.4 mm,
            # a common nozzle); the old default, off, was saved by every page
            if rev < 3 and "min_detail_mm" in cfg and float(cfg.get("min_detail_mm") or 0) == 0.0:
                cfg["min_detail_mm"] = 0.4
            cfg["settings_rev"] = SETTINGS_REV
            self.save_config(cfg)
        except Exception:  # noqa: BLE001 - settings must never stop the plugin
            traceback.print_exc()

    def _language_setting(self):
        cfg = self.get_config()
        lang = cfg.get("language") or "auto"
        if lang == "auto":
            return self.host.language() or "en"
        return lang

    def settings(self):
        d = settings_defaults()
        d.update({k: v for k, v in self.get_config().items() if k in d})
        return d

    def send(self, msg):
        try:
            self.respond(msg)
        except Exception:
            traceback.print_exc()

    def info(self, text):
        self.log_file.write("INFO", text)
        self.send({"type": "log", "level": "info", "text": text})

    def warn(self, text):
        self.log_file.write("WARN", text)
        self.send({"type": "log", "level": "warn", "text": text})

    def error(self, action, text):
        self.log_file.write("ERROR", f"{action}: {text}")
        self.send({"type": "error", "action": action, "text": text})

    def folders(self):
        s = self.settings()
        inp = s.get("input_folder") or default_folders()[0]
        out = s.get("output_folder") or default_folders()[1]
        for f in (inp, out):
            try:
                os.makedirs(f, exist_ok=True)
            except Exception:
                pass
        return inp, out

    @staticmethod
    def is_heavy(msg):
        return (msg or {}).get("action") in HEAVY

    # ------------------------------------------------------------ dispatch
    def handle(self, msg, progress_dialog=None):
        if not isinstance(msg, dict):
            return
        action = msg.get("action")
        fn = getattr(self, "do_" + str(action), None) if action in QUICK | HEAVY else None
        if fn is None:
            self.error(action, self.tr("error.unknown_action", action=action))
            return
        try:
            if action in HEAVY:
                return fn(msg, ServiceReporter(self, progress_dialog))
            return fn(msg)
        except Exception as e:  # noqa: BLE001 - everything must reach the page
            if isinstance(e, Cancelled):
                self.send({"type": "cancelled", "action": action,
                           "text": self.tr("status.cancelled")})
                return
            if isinstance(e, PermissionError):
                self.log_file.write("ERROR", traceback.format_exc())
                self.error(action, self.tr("error.permission", detail=str(e)[:160]))
                return
            if isinstance(e, UserError):
                self.error(action, self.tr(e.key, **e.params))
                return
            self.log_file.write("ERROR", traceback.format_exc())
            traceback.print_exc()
            self.error(action, self.tr("error.unexpected",
                                       detail=f"{type(e).__name__}: {e}"))

    def preflight(self, msg):
        """
        Reads the files a heavy action will use, on the calling (UI) thread,
        so OrcaSlicer's permission prompt, if any, shows up where it can (off
        the UI thread it refuses first and asks afterwards). Nothing is
        written: OrcaSlicer asks per exact file, so a test file would only add
        prompts of its own.
        """
        queued = [q.get("svg") for q in msg.get("queue") or [] if isinstance(q, dict)]
        for key, p in [("svg", msg.get("svg")), ("project", msg.get("project"))] + [("svg", q) for q in queued]:
            if isinstance(p, str) and p and not denied_name(p) and os.path.isfile(p):
                try:
                    if key == "project":
                        read_for_update(p, 1)
                    else:
                        with open(p, "rb") as f:
                            f.read(1)
                except Exception:
                    pass

    # ------------------------------------------------------------ quick
    def _inputs(self):
        inp, _ = self.folders()
        svgs = files_with(inp, ".svg")
        prjs = files_with(inp, ".3mf")
        return {"type": "inputs", "folder": inp, "svgs": svgs, "projects": prjs}

    def _filaments(self):
        try:
            return self.host.filaments()
        except Exception as e:
            return {"filaments": [], "source": f"error: {e}"}

    def _layer_heights(self):
        try:
            return self.host.layer_heights()
        except Exception:  # noqa: BLE001 - optional information
            return None

    def do_init(self, msg):
        s = self.settings()
        fil = self._filaments()
        self.send({
            "type": "init", "version": __version__, "mode": self.mode,
            "lang": self.tr.lang, "lang_setting": s.get("language", "auto"),
            "host_lang": self.host.language(), "languages": i18n.available(),
            "catalog": self.tr.catalog(), "settings": s, "layers": self._layer_heights(),
            "filaments": fil["filaments"], "filament_source": fil["source"],
            "data_dir": plugin_data_dir(),
        })
        self.send(self._inputs())

    def do_set_language(self, msg):
        lang = str(msg.get("lang") or "auto")
        cfg = self.get_config()
        cfg["language"] = lang
        self.save_config(cfg)
        self.tr = i18n.Translator(self._language_setting())
        self.send({"type": "i18n", "lang": self.tr.lang, "lang_setting": lang,
                   "catalog": self.tr.catalog()})

    def do_describe_colors(self, msg):
        """Name and suggested filament of colors the page picked for its parts."""
        from . import colors as C
        fil = msg.get("filaments")
        if fil is None:
            fil = self._filaments()["filaments"]
        wanted = [c for c in (C.normalize_hex(x) for x in msg.get("colors") or []) if c]
        match = C.match_filaments(wanted, fil or [])
        self.send({"type": "colors_info", "items": {
            c: {"name": self.tr.color_name(C.color_name_key(c)),
                "filament": match[c][0] if c in match else None}
            for c in wanted}})

    def do_filaments(self, msg):
        fil = self._filaments()
        self.send({"type": "filaments", "filaments": fil["filaments"],
                   "source": fil["source"], "silent": bool(msg.get("silent"))})

    def do_plate(self, msg):
        try:
            d = self.host.plate()
        except Exception as e:
            self.error("plate", self.tr("error.plate", detail=str(e)))
            return
        d["type"] = "plate"
        # which object of the saved project each plate object is
        if d.get("project"):
            try:
                engine = load_engine()
                key = (d["project"], os.path.getmtime(d["project"]))
                d["project_mtime"] = key[1]
                listing = self._listing_cache.get(key)
                if listing is None:
                    listing = engine.list_objects(d["project"])
                    self._listing_cache = {key: listing}
                d["layers"] = listing.get("layers")
                ids = engine.match_plate_objects(d["objects"], listing["objects"])
                for item, oid in zip(d["objects"], ids):
                    item["object_id"] = oid
                d["plate_saved"] = engine.plate_matches_file(d["objects"], listing["objects"], ids)
            except UserError as e:
                d["project_error"] = self.tr(e.key, **e.params)
            except Exception as e:  # noqa: BLE001 - a broken file must not break the page
                d["project_error"] = self.tr("error.project_read", detail=str(e)[:200])
        self.send(d)

    def do_changelog(self, msg):
        from .panel import read_changelog
        self.send({"type": "changelog", "text": read_changelog(self.tr.lang), "version": __version__})

    def do_inputs(self, msg):
        self.send(self._inputs())

    def do_pick(self, msg):
        kind = msg.get("kind")
        s = self.settings()
        if kind == "svg":
            args = ("file", self.tr("pick.svg"), self._pick_start("svg", msg), ("*.svg",), "SVG")
        elif kind == "project":
            args = ("file", self.tr("pick.project"), self._pick_start("project", msg),
                    ("*.3mf",), "3MF")
        elif kind in ("output", "input"):
            args = ("folder", self.tr("pick.folder"),
                    msg.get("initial") or s[kind + "_folder"], (), "")
        else:
            return
        try:
            path = self.host.pick(*args)
        except Exception as e:
            self.send({"type": "picked", "kind": kind, "path": "", "failed": True,
                       "text": self.tr("error.picker", detail=str(e)[:200])})
            return
        if path and denied_name(path):
            self.send({"type": "picked", "kind": kind, "path": "", "failed": True,
                       "text": self.tr("error.denied_name", path=path)})
            return
        if path and kind in ("svg", "project"):
            self._remember_folder(kind, os.path.dirname(path))
        self.send({"type": "picked", "kind": kind, "path": path,
                   "cancelled": not path})

    def _pick_start(self, kind, msg):
        """
        The folder the picker opens in: the current file's, the one chosen
        last time, then Downloads, Documents, home.
        """
        cfg = self.get_config()
        for folder in [msg.get("initial"), cfg.get(f"last_{kind}_folder")] + user_folders():
            if folder and os.path.isdir(folder) and not denied_name(folder):
                return folder
        return ""

    def _remember_folder(self, kind, folder):
        cfg = self.get_config()
        if folder and cfg.get(f"last_{kind}_folder") != folder:
            cfg[f"last_{kind}_folder"] = folder
            self.save_config(cfg)

    def do_upload(self, msg):
        kind = msg.get("kind")
        name = _safe_name(msg.get("name"))
        data = msg.get("data") or ""
        if kind not in ("svg", "project") or not name:
            return
        ext = ".svg" if kind == "svg" else ".3mf"
        if not name.lower().endswith(ext):
            name += ext
        inp, _ = self.folders()
        dest, k = os.path.join(inp, name), 2
        if msg.get("binary"):
            if "," in data:
                data = data.split(",", 1)[1]
            raw = base64.b64decode(data)
        else:
            raw = data.encode("utf-8")
        if len(raw) > UPLOAD_LIMIT:
            self.error("upload", self.tr("error.too_big"))
            return
        while os.path.exists(dest):              # never over a file of the user's
            dest, k = os.path.join(inp, "%s_%d%s" % (name[:-len(ext)], k, ext)), k + 1
        with open(dest, "wb") as f:
            f.write(raw)
        self.info(self.tr("log.uploaded", name=os.path.basename(dest)))
        self.send({"type": "picked", "kind": kind, "path": dest})
        self.send(self._inputs())

    @staticmethod
    def _traced(engine, msg):
        """The SVG of a picture the page drew: {data (base64 RGBA), width, height, colors, width_mm}."""
        data = str(msg.get("data") or "")
        if len(data) > UPLOAD_LIMIT:
            raise EngineError("error.too_big")
        try:
            raw = base64.b64decode(data, validate=True)
            size = int(msg.get("width")), int(msg.get("height"))
            colors, width_mm = int(msg.get("colors") or 1), float(msg.get("width_mm") or 100)
        except (TypeError, ValueError) as e:
            raise EngineError("error.picture") from e
        return engine.trace_svg(raw, size[0], size[1], colors, width_mm)

    def do_trace(self, msg, rep):
        """The page's picture (image or text) saved as a new SVG in the input folder, and chosen."""
        engine = load_engine()
        name = os.path.splitext(_safe_name(msg.get("name")) or "")[0] or "picture"
        self._keep_drawing(self._traced(engine, msg), name)

    def do_qr(self, msg, rep):
        engine = load_engine()
        try:
            width = float(msg.get("width_mm") or 30)
        except (TypeError, ValueError):
            width = 30.0
        self._keep_drawing(engine.qr_svg(str(msg.get("text") or "").strip(), width), "qrcode")

    def _keep_drawing(self, svg, name):
        """A drawing made here, saved in the input folder and chosen."""
        inp = self._allowed(self.folders()[0])
        dest, k = os.path.join(inp, name + ".svg"), 2
        while os.path.exists(dest):                  # never over a drawing of the user's
            dest, k = os.path.join(inp, "%s_%d.svg" % (name, k)), k + 1
        os.makedirs(inp, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(svg)
        self.info(self.tr("log.uploaded", name=os.path.basename(dest)))
        self.send({"type": "picked", "kind": "svg", "path": dest, "traced": True})
        self.send(self._inputs())

    def do_save_settings(self, msg):
        allowed = settings_defaults()
        cfg = self.get_config()
        for k, v in (msg.get("settings") or {}).items():
            if k in allowed and k != "language":
                cfg[k] = v
        ok = self.save_config(cfg)
        self.send({"type": "saved", "ok": bool(ok),
                   "text": self.tr("status.saved" if ok else "error.save_settings")})
        if not msg.get("quiet"):
            self.info(self.tr("status.saved" if ok else "error.save_settings"))

    def do_reset_settings(self, msg):
        lang = self.get_config().get("language", "auto")
        self.save_config({"language": lang})
        self.do_init(msg)

    def do_arts(self, msg):
        """Saved arts (drawing, options, colors, position) to apply again; `save` adds or replaces one."""
        path = os.path.join(plugin_data_dir(), "arts.json")
        try:
            with open(path, encoding="utf-8") as f:
                arts = json.load(f)
        except FileNotFoundError:
            arts = {}
        name = str(msg.get("save") or "").strip()[:60]
        if name and isinstance(msg.get("art"), dict):
            arts[name] = msg["art"]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(arts, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        self.send({"type": "arts", "arts": arts, "saved": name})

    def do_open_path(self, msg):
        path = msg.get("path") or ""
        if not path or not os.path.exists(path):
            self.error("open_path", self.tr("error.not_found", path=path))
            return
        try:
            self.host.open_path(path)
        except Exception as e:
            self.error("open_path", self.tr("error.open", detail=str(e)))

    # ------------------------------------------------------------ heavy
    def _options(self, msg):
        merged = self.settings()
        merged.update(msg.get("options") or {})
        return Options.from_dict(merged)

    def _out_dir(self, msg):
        out = (msg.get("output_folder") or "").strip()
        if not out:
            out = self.folders()[1]
        return self._allowed(out)

    def _choices(self, msg):
        out = {}
        for c in msg.get("colors") or []:
            if isinstance(c, dict) and c.get("color"):
                out[str(c["color"]).lower()] = c
        return out

    @staticmethod
    def _allowed(path):
        """Refuses early, and clearly, a path OrcaSlicer would block anyway."""
        if path and denied_name(path):
            raise EngineError("error.denied_name", path=path)
        return path

    def _svg(self, msg):
        p = (msg.get("svg") or "").strip()
        self._allowed(p)
        if not p or not os.path.isfile(p):
            raise EngineError("error.no_svg")
        return p

    def do_analyze(self, msg, rep):
        engine = load_engine()
        svg = self._svg(msg)
        opts = self._options(msg)
        fil = msg.get("filaments")
        if fil is None:
            fil = self._filaments()["filaments"]
        rep.progress(0.0, "progress.reading")
        res = engine.analyze(svg, opts, filaments=fil, tr=self.tr, rep=rep,
                             levels=bool(msg.get("levels")))
        warnings = [self.tr(k, **p) for k, p in res.pop("warnings")]
        for w in warnings:
            self.warn(w)
        res["warnings"] = warnings
        res["type"] = "analysis"
        res["original"] = None
        try:
            if os.path.getsize(svg) <= ORIGINAL_PREVIEW_LIMIT:
                with open(svg, "rb") as f:
                    res["original"] = base64.b64encode(f.read()).decode("ascii")
        except OSError:
            pass
        self.send(res)
        n, raw = len(res["colors"]), res["raw_count"]
        self.info(self.tr("log.analyzed", name=os.path.basename(svg), count=n, raw=raw))

    def do_objects(self, msg, rep):
        engine = load_engine()
        path = (msg.get("project") or "").strip()
        rep.progress(0.1, "progress.reading_project")
        listing = engine.list_objects(path)
        objs = listing["objects"]
        rep.progress(1.0, "progress.done")
        out = []
        for o in objs:
            size = o.get("size")
            dims = "x".join(f"{v:.1f}" for v in size) + " mm" if size else "?"
            out.append({"id": o["id"], "size": size, "kind": o["kind"],
                        "parts": o["parts"],
                        "label": self.tr("objects.label", name=o["name"], size=dims,
                                         parts=o["parts"])})
        self.send({"type": "objects", "project": path, "objects": out,
                   "filaments": listing["filaments"]})
        self.info(self.tr("log.objects", count=len(out), name=os.path.basename(path)))

    def do_faces(self, msg, rep):
        engine = load_engine()
        project = self._allowed((msg.get("project") or "").strip())
        oid = str(msg.get("object_id") or "").strip()
        if not project or not os.path.isfile(project):
            raise EngineError("error.no_project")
        key, loaded, listing = self._faces(engine, project, oid)
        self.send({"type": "faces", "project": project, "object_id": oid, "mtime": key[1],
                   "faces": listing["faces"], "default": listing["default"]})

    def _faces(self, engine, project, oid):
        """(key, loaded, listing) of an object's faces, kept until the project changes."""
        key = (project, os.path.getmtime(project), oid)
        cached = self._faces_cache.get(key)
        if cached is None:
            loaded = engine.load_faces(project, oid)
            cached = (loaded, engine.list_faces(project, oid, loaded))
            self._faces_cache = {key: cached}
        return (key,) + cached

    def do_paint_fill(self, msg, rep):
        """The bucket: the bare part of the face where the page was clicked, and the color next to it."""
        engine = load_engine()
        svg = self._svg(msg)
        project = self._allowed((msg.get("project") or "").strip())
        oid = str(msg.get("object_id") or "").strip()
        if not project or not os.path.isfile(project):
            raise EngineError("error.no_project")
        key, (faces, _silhouette), _listing = self._faces(engine, project, oid)
        face = next((f for f in faces if str(f.id) == str(msg.get("face_id"))), None)
        if face is None:
            raise EngineError("error.no_faces")
        point = msg.get("point") or []
        if len(point) != 2:
            return
        color = msg.get("color") if isinstance(msg.get("color"), str) else None
        found = engine.paint_fill(svg, face, self._options(msg), _paint_ops(msg), point, color, rep,
                                  extra=self._choices(msg))
        d = {"type": "paint_fill", "project": project, "object_id": oid, "mtime": key[1],
             "face_id": msg.get("face_id")}
        if found is None:
            d.update(ok=False, text=self.tr("paint.nothing"))
        else:
            rings, color = found
            d.update(ok=True, op={"kind": "area", "color": color, "rings": rings})
        self.send(d)

    def do_face_context(self, msg, rep):
        """The whole object seen from outside one face, for the page to draw around it."""
        engine = load_engine()
        project = self._allowed((msg.get("project") or "").strip())
        oid = str(msg.get("object_id") or "").strip()
        if not project or not os.path.isfile(project):
            raise EngineError("error.no_project")
        key, loaded, _listing = self._faces(engine, project, oid)
        d = engine.face_context(loaded, msg.get("face_id"))
        d.update({"type": "face_context", "project": project, "object_id": oid, "mtime": key[1],
                  "face_id": msg.get("face_id")})
        self.send(d)

    def _finish(self, action, dest, report, reopen=False, text=None):
        bad = [r["name"] for r in report if not r["watertight"]]
        for r in report:
            self.info(self.tr("log.painted" if r.get("paint") else "log.part", name=r["name"], color=r["color"],
                              filament=r["filament"], faces=r["faces"],
                              volume=f"{r['volume_mm3']:.1f}"))
        if bad:
            self.warn(self.tr("warn.not_watertight", names=", ".join(bad)))
        # one nozzle: where to change the filament (engine.layer_swaps)
        notes = [self.tr("status.swap", layer=r["swap_layer"], z="%g" % r["swap_z"], name=r["name"])
                 for r in report if r.get("swap_layer")]
        for n in notes:
            self.info(n)
        s = self.settings()
        self.send({"type": "done", "action": action, "path": dest, "notes": notes,
                   "folder": os.path.dirname(dest), "report": report,
                   "open_after": reopen or bool(s.get("open_after")),
                   "reopen": reopen,
                   "text": text or self.tr("status.saved_to", path=dest)})

    def do_generate(self, msg, rep):
        engine = load_engine()
        svg = self._svg(msg)
        opts = self._options(msg)
        out = self._out_dir(msg)
        dest, report = engine.generate(svg, out, opts, self._choices(msg),
                                       filaments=msg.get("filaments"), tr=self.tr, rep=rep,
                                       heights=self._layer_heights())
        self._finish("generate", dest, report, reopen=bool(msg.get("reopen")))

    def do_preview3d(self, msg, rep):
        """What generating or applying would make, as triangles for the page to turn around."""
        engine = load_engine()
        svg = self._svg(msg)
        opts = self._options(msg)
        if msg.get("target") == "plate":
            project = self._allowed((msg.get("project") or "").strip())
            obj = str(msg.get("object_id") or "").strip()
            if not obj:
                raise EngineError("error.no_object")
            groups = engine.apply_to_project(svg, project, obj, project + ".preview", opts, self._choices(msg),
                                             filaments=msg.get("filaments"), tr=self.tr, rep=rep,
                                             face_id=msg.get("face_id"), paint_ops=_paint_ops(msg),
                                             preview=True)
        else:
            groups = engine.generate(svg, "", opts, self._choices(msg), filaments=msg.get("filaments"),
                                     tr=self.tr, rep=rep, heights=self._layer_heights(), preview=True)
        self.send(dict(pack_preview(groups), type="preview3d"))

    def _twin_faces(self, engine, project, ids, face_id):
        """The same face on each object, by direction and size; refuses objects that differ."""
        shapes, out, want = [], [], None
        for oid in ids:
            loaded = engine.load_faces(project, oid)
            V, F = loaded[1].mesh
            shapes.append((len(V), len(F), tuple((V.max(axis=0) - V.min(axis=0)).round(2))))
            if want is None:
                want = next((f for f in loaded[0] if str(f.id) == str(face_id)), None)
                if want is None or want.direction.startswith("decal_"):
                    raise EngineError("error.batch_decal")
            near = [f for f in loaded[0] if f.direction == want.direction
                    and max(abs(a - b) for a, b in zip(f.size, want.size)) < 0.6
                    and abs(f.height - want.height) < 0.6]
            if shapes[-1] != shapes[0] or not near:
                raise EngineError("error.not_identical")
            out.append(near[0].id)
        return out

    def _jobs(self, engine, msg, project):
        """[(object id, drawing, choices, paint, options, face id)] of an apply; `queue`: several designs."""
        tmp = os.path.join(plugin_data_dir(), "tmp")
        queue = msg.get("queue")
        if isinstance(queue, list) and queue:
            # placed on the surfaces of the file as it was when they were queued
            if msg.get("mtime") is not None and float(msg["mtime"]) != os.path.getmtime(project):
                raise EngineError("error.queue_stale")
            return [job for item in queue[:QUEUE_MAX] if isinstance(item, dict)
                    for job in self._jobs(engine, item, project)]
        obj = str(msg.get("object_id") or "").strip()
        if not obj:
            raise EngineError("error.no_object")
        svg, opts = self._svg(msg), self._options(msg)
        # one object, or several identical ones; with `pictures`, each gets its own lettering
        ids = [str(i) for i in msg.get("object_ids") or []] or [obj]
        jobs = [(i, svg, self._choices(msg), _paint_ops(msg)) for i in ids]
        if msg.get("pictures"):
            if len(msg["pictures"]) > len(ids):
                raise EngineError("error.too_many_names", names=len(msg["pictures"]), objects=len(ids))
            os.makedirs(tmp, exist_ok=True)
            jobs = []
            for oid, picture in zip(ids, msg["pictures"]):
                name_svg = os.path.join(tmp, "name_%d.svg" % next(_NAMES))
                with open(name_svg, "w", encoding="utf-8") as f:
                    f.write(self._traced(engine, picture))
                jobs.append((oid, name_svg, {}, None))
        faces = [msg.get("face_id")] * len(jobs)
        if len(jobs) > 1:
            faces = self._twin_faces(engine, project, [j[0] for j in jobs], msg.get("face_id"))
        return [job + (opts, face) for job, face in zip(jobs, faces)]

    def _write(self, msg, project, build):
        """
        build(dest) writes the changed project to dest and returns its report.
        To a copy, or to the project itself: written aside, the original kept
        in backups, then replaced. Returns (path written, report, text).
        """
        mode = (msg.get("options") or {}).get("apply_output") or self.settings().get("apply_output")
        if mode == "copy":
            dest = load_engine().project_output_path(project, self._out_dir(msg))
            return dest, build(dest), None
        work = os.path.join(plugin_data_dir(), "tmp", os.path.basename(project))
        os.makedirs(os.path.dirname(work), exist_ok=True)
        report = build(work)
        backup = self._backup(project)
        try:
            copy_file(work, project)
        except OSError as e:
            raise EngineError("error.replace_failed", backup=backup, work=work) from e
        try:
            os.remove(work)
        except OSError:
            pass
        text = self.tr("status.saved_project", path=project, backup=backup)
        self.info(text)
        return project, report, text

    # what a decal painted, to take it back (engine.take_back): {project: [records]}
    @staticmethod
    def _undo_all():
        try:
            with open(os.path.join(plugin_data_dir(), UNDO_FILE), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _undo_load(self, project):
        return list(self._undo_all().get(os.path.normcase(os.path.abspath(project))) or [])

    def _undo_save(self, project, records):
        data = self._undo_all()
        key = os.path.normcase(os.path.abspath(project))
        data.pop(key, None)
        if records:
            data[key] = records
        data = dict(list(data.items())[-UNDO_PROJECTS:])
        path = os.path.join(plugin_data_dir(), UNDO_FILE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(path + ".tmp", path)

    def do_apply(self, msg, rep):
        engine = load_engine()
        project = self._allowed((msg.get("project") or "").strip())
        jobs = self._jobs(engine, msg, project)
        undo, replace = self._undo_load(project), bool(msg.get("replace"))
        tmp = os.path.join(plugin_data_dir(), "tmp")

        def build(dest):
            source, report, steps, seen = project, [], [], set()
            try:
                for k, (oid, drawing, choices, paint, opts, face) in enumerate(jobs):
                    step = dest if k == len(jobs) - 1 else os.path.join(tmp, "step_%d.3mf" % k)
                    os.makedirs(tmp, exist_ok=True)
                    _path, made = engine.apply_to_project(drawing, source, oid, step, opts, choices,
                                                          filaments=msg.get("filaments"), tr=self.tr, rep=rep,
                                                          face_id=face, paint_ops=paint,
                                                          replace=replace and oid not in seen, undo=undo)
                    seen.add(oid)
                    report += made
                    source = step
                    steps.append(step)
            finally:
                for step in steps:
                    if step != dest and os.path.isfile(step):
                        os.remove(step)
            return report

        dest, report, text = self._write(msg, project, build)
        self._undo_save(dest, undo)
        self._finish("apply", dest, report, reopen=bool(msg.get("reopen")), text=text)

    def do_remove(self, msg, rep):
        """Takes away what the plugin applied to the object (its parts, its painting)."""
        engine = load_engine()
        project = self._allowed((msg.get("project") or "").strip())
        ids = [str(i) for i in msg.get("object_ids") or []] or [str(msg.get("object_id") or "").strip()]
        if not ids[0]:
            raise EngineError("error.no_object")
        undo, counts = self._undo_load(project), []

        def build(dest):
            counts.extend(engine.remove_design(project, ids, dest, undo, rep)[1:])
            return []

        dest, _report, text = self._write(msg, project, build)
        self._undo_save(dest, undo)
        done = self.tr("status.removed", parts=counts[0], triangles=counts[1])
        self.info(done)
        self._finish("remove", dest, [], reopen=True, text=done + (" " + text if text else ""))

    # ------------------------------------------------------------ backups
    def _backups_of(self, project):
        """Names of the backups of `project`, the newest first."""
        folder = os.path.join(plugin_data_dir(), "backups")
        stem = os.path.splitext(os.path.basename(project))[0]
        try:
            names = [n for n in os.listdir(folder) if BACKUP_NAME.fullmatch(n[len(stem):]) and
                     n[:len(stem)].lower() == stem.lower()]
        except OSError:
            return folder, []
        return folder, sorted(names, key=lambda n: os.path.getmtime(os.path.join(folder, n)), reverse=True)

    def do_backups(self, msg):
        project = (msg.get("project") or "").strip()
        _folder, names = self._backups_of(project) if project else ("", [])
        items = []
        for n in names:
            d = BACKUP_NAME.fullmatch(n[len(os.path.splitext(os.path.basename(project))[0]):]).group(1)
            items.append({"name": n, "time": "%s-%s-%s %s:%s:%s" % (d[0:4], d[4:6], d[6:8], d[9:11], d[11:13], d[13:15])})
        self.send({"type": "backups", "project": project, "items": items})

    def do_restore(self, msg):
        """A backup back in place of the project; the project as it is goes to the backups first."""
        project = self._allowed((msg.get("project") or "").strip())
        folder, names = self._backups_of(project)
        name = str(msg.get("name") or "")
        if not os.path.isfile(project) or name not in names:
            raise EngineError("error.no_backup")
        with open(os.path.join(folder, name), "rb") as f:
            data = f.read()                     # before _backup(), which may prune this very file
        backup = self._backup(project)
        with open(project, "wb") as f:
            f.write(data)
        text = self.tr("status.restored", name=name, backup=backup)
        self.info(text)
        self._finish("restore", project, [], reopen=True, text=text)
        self.do_backups({"project": project})

    @staticmethod
    def _backup(project):
        """A copy of `project` in <data>/backups before it is replaced; the last BACKUPS_KEPT stay."""
        folder = os.path.join(plugin_data_dir(), "backups")
        os.makedirs(folder, exist_ok=True)
        stem = os.path.splitext(os.path.basename(project))[0]
        base = os.path.join(folder, f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}")
        dest, k = base + ".3mf", 2
        while os.path.exists(dest):              # two in the same second: both kept
            dest, k = "%s_%d.3mf" % (base, k), k + 1
        with open(dest, "wb") as f:
            f.write(read_for_update(project))
        kept = sorted((os.path.join(folder, n) for n in os.listdir(folder) if n.lower().endswith(".3mf")),
                      key=os.path.getmtime)
        for old in kept[:-BACKUPS_KEPT]:
            try:
                os.remove(old)
            except OSError:
                pass
        return dest
