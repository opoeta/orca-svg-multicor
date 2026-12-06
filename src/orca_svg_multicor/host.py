# -*- coding: utf-8 -*-
"""
Everything that talks to the outside world: OrcaSlicer's host API, native file
pickers, the data folder and the log file.

`OrcaHost` wraps `orca.host`; `BaseHost` holds what does not depend on
OrcaSlicer, and is what the tests and the dev server use.
"""

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import threading

from .colors import normalize_hex

APP_DIR_NAME = "OrcaSlicer"
# OrcaSlicer's audit hook refuses plugins any path with a file or folder named
# like this, or a .conf/.ini file (it guards OrcaSlicer.conf, certificates and
# credentials), before it even looks at the allowed folders.
DENIED_NAMES = ("secret", "secrets", "cert", "certs", "certificate", "certificates", "conf", "config")
PLUGIN_DIR_NAME = "svg_multicor"
LOG_MAX_BYTES = 1024 * 1024
PICKER_TIMEOUT = 600


def files_with(folder, ext):
    """
    The `ext` files in `folder`, sorted. Not glob: OrcaSlicer on Windows asks
    permission for its wildcard pattern, even inside OrcaSlicer's own data folder.
    """
    try:
        names = os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(os.path.join(folder, n) for n in names
                  if n.lower().endswith(ext) and not n.startswith("."))


def denied_name(path, data_dir=None):
    """The file or folder name in `path` OrcaSlicer will refuse to a plugin, or None."""
    if not path:
        return None
    full = os.path.realpath(str(path))
    root = os.path.join(os.path.realpath(data_dir or orca_data_dir()), "")
    # inside OrcaSlicer's data folder only what is below it counts: the folder itself
    # may sit under a "config" folder (Flatpak)
    if os.path.normcase(full).startswith(os.path.normcase(root)):
        full = full[len(root):]
    for part in re.split(r"[\\/]+", full):
        low = part.lower()
        if low in DENIED_NAMES or low.endswith((".conf", ".ini")):
            return part
    return None


def _installed_at(path=None):
    """
    (path parts, index of "orca_plugins") when `path` is inside a wheel
    OrcaSlicer installed, <data>/orca_plugins/.../__whl_extracted__/...;
    None otherwise (a checkout, the tests).
    """
    parts = re.split(r"[\\/]+", os.path.abspath(path or __file__))
    lowered = [p.lower() for p in parts]
    if "__whl_extracted__" not in lowered:
        return None
    wheel = len(lowered) - 1 - lowered[::-1].index("__whl_extracted__")
    roots = [i for i in range(1, wheel) if lowered[i] == "orca_plugins"]
    return (parts, roots[-1]) if roots else None


def orca_data_dir(package=None):
    """
    OrcaSlicer's data folder (plugins may write there without a prompt).
    Installed, this package lives in <data folder>/orca_plugins/..., which
    also finds a portable OrcaSlicer or one started with --datadir; else the
    platform's usual place.
    """
    found = _installed_at(package)
    if found:
        parts, cut = found
        base = os.sep.join(parts[:cut])
        if os.path.isdir(base + os.sep):
            return base
    try:
        if sys.platform == "win32":
            root = os.environ.get("APPDATA") or os.path.expanduser("~")
            base = os.path.join(root, APP_DIR_NAME)
        elif sys.platform == "darwin":
            base = os.path.expanduser("~/Library/Application Support/" + APP_DIR_NAME)
        else:
            base = os.path.join(os.environ.get("XDG_CONFIG_HOME")
                                or os.path.expanduser("~/.config"), APP_DIR_NAME)
        if os.path.isdir(base):
            return base
    except Exception:
        pass
    return os.path.expanduser("~")


def plugin_data_dir():
    """<OrcaSlicer data>/svg_multicor, or $SVGM_DATA_DIR (tests, dev server)."""
    override = os.environ.get("SVGM_DATA_DIR")
    if override:
        return override
    return os.path.join(orca_data_dir(), PLUGIN_DIR_NAME)


def read_for_update(path, size=-1):
    """
    The bytes of a project the plugin may write back. Opened for reading and
    writing although it is only read here: OrcaSlicer asks the user per file
    and per kind of access, so this is one question ("read/write") instead of
    "read" now and "read/write" again when applying. A file that cannot be
    opened for writing (read-only, in use) is read as usual; a "No" to
    OrcaSlicer's question stays a "No".
    """
    try:
        with open(path, "r+b") as f:
            return f.read(size)
    except PermissionError as e:
        if "audited operation" in str(e):
            raise
    with open(path, "rb") as f:
        return f.read(size)


def user_folders():
    """Where a person keeps the files they choose: Downloads, Documents, home."""
    home = os.path.expanduser("~")
    return [os.path.join(home, "Downloads"), os.path.join(home, "Documents"), home]


def is_cloud_install(path=None):
    """
    True when this package was installed from OrcaCloud: OrcaSlicer keeps
    those under <data>/orca_plugins/_subscribed/<user>/<plugin id>/.
    """
    found = _installed_at(path)
    return bool(found) and "_subscribed" in [p.lower() for p in found[0][found[1]:]]


def settings_copy_path():
    """A copy of the settings in the data folder, outside OrcaSlicer's per-install config."""
    return os.path.join(plugin_data_dir(), "settings.json")


def read_settings_copy():
    try:
        with open(settings_copy_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_settings_copy(cfg):
    try:
        os.makedirs(plugin_data_dir(), exist_ok=True)
        with open(settings_copy_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
    except (OSError, TypeError, ValueError):
        pass


def default_folders(base=None):
    """
    (input, output) folders. Version 2 used Portuguese names; if they exist
    they are kept so nobody loses track of their files.
    """
    base = base or plugin_data_dir()
    old_in, old_out = os.path.join(base, "svg_entrada"), os.path.join(base, "3mf_saida")
    if os.path.isdir(old_in) or os.path.isdir(old_out):
        return old_in, old_out
    return os.path.join(base, "svg_input"), os.path.join(base, "3mf_output")


class Log:
    """Appends to <data>/svg_multicor/plugin.log, rotating at 1 MB."""

    def __init__(self, folder=None, echo=True):
        self.path = os.path.join(folder or plugin_data_dir(), "plugin.log")
        self.echo = echo and not os.environ.get("SVGM_DATA_DIR")
        self._lock = threading.Lock()

    def write(self, level, text):
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} [{level}] {text}\n"
        if self.echo:
            try:
                print(f"[svg multicolor] {level}: {text}")
            except Exception:
                pass
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                if os.path.isfile(self.path) and os.path.getsize(self.path) > LOG_MAX_BYTES:
                    old = self.path + ".1"
                    if os.path.exists(old):
                        os.remove(old)
                    os.replace(self.path, old)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line)
            except Exception:
                pass


# ----------------------------------------------------------------------------
# native pickers, run as separate processes: OrcaSlicer forbids GUI toolkits
# inside its own process, but asking the system is fine (the audit hook asks
# the user once, then remembers the answer)
# ----------------------------------------------------------------------------
_PS_PICK = r"""
$ErrorActionPreference = 'Stop'
$result = ''
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form -Property @{TopMost = $true; ShowInTaskbar = $false; Width = 1; Height = 1; StartPosition = 'CenterScreen'}
$owner.Show(); $owner.Hide()
try {
  if ($env:SVGM_KIND -eq 'folder') {
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = $env:SVGM_TITLE
    $d.ShowNewFolderButton = $true
    if ($env:SVGM_INITIAL -and (Test-Path -LiteralPath $env:SVGM_INITIAL)) { $d.SelectedPath = $env:SVGM_INITIAL }
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $result = $d.SelectedPath }
  } else {
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.Title = $env:SVGM_TITLE
    $d.Filter = $env:SVGM_FILTER
    $d.CheckFileExists = $true
    if ($env:SVGM_INITIAL -and (Test-Path -LiteralPath $env:SVGM_INITIAL -PathType Container)) { $d.InitialDirectory = $env:SVGM_INITIAL }
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $result = $d.FileName }
  }
} finally { $owner.Dispose() }
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::Out.Write($result)
"""


def _picker_command(kind, title, initial, patterns, label):
    """Command line for the platform's picker, or None."""
    if sys.platform == "win32":
        return ["powershell", "-NoProfile", "-NonInteractive", "-STA",
                "-ExecutionPolicy", "Bypass", "-Command", _PS_PICK]
    if sys.platform == "darwin":
        if kind == "folder":
            script = f'POSIX path of (choose folder with prompt "{title}")'
        else:
            types = ", ".join(f'"{p.lstrip("*.")}"' for p in patterns)
            script = f'POSIX path of (choose file with prompt "{title}" of type {{{types}}})'
        return ["osascript", "-e", "try", "-e", script, "-e", "on error",
                "-e", 'return ""', "-e", "end try"]
    if shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", f"--title={title}"]
        if kind == "folder":
            cmd.append("--directory")
        else:
            cmd.append(f"--file-filter={label} | {' '.join(patterns)}")
        if initial:
            cmd.append(f"--filename={initial.rstrip('/')}/")
        return cmd
    if shutil.which("kdialog"):
        if kind == "folder":
            return ["kdialog", "--getexistingdirectory", initial or os.path.expanduser("~")]
        return ["kdialog", "--getopenfilename", initial or os.path.expanduser("~"),
                " ".join(patterns)]
    return None


def run_captured(cmd, env=None, timeout=PICKER_TIMEOUT, folder=None):
    """
    Runs `cmd` and returns its standard output as text.

    The output goes to a file in the plugin's data folder instead of a pipe:
    Python opens pipes by file descriptor, and OrcaSlicer's audit hook then
    asks the user about an "open" event it cannot even name. Files in the
    data folder are allowed without a prompt.
    """
    folder = folder or plugin_data_dir()
    os.makedirs(folder, exist_ok=True)
    out_path = os.path.join(folder, f".run_{os.getpid()}_{threading.get_ident()}.out")
    err_path = out_path[:-4] + ".err"
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            subprocess.run(cmd, stdout=out, stderr=err, env=env, timeout=timeout, **kw)
        with open(out_path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    finally:
        for p in (out_path, err_path):
            try:
                os.remove(p)
            except OSError:
                pass


def native_pick(kind, title, initial="", patterns=(), label=""):
    """
    Opens the system picker. Returns the chosen path, "" when cancelled.
    Raises RuntimeError when no picker is available.
    """
    cmd = _picker_command(kind, title, initial, patterns, label)
    if cmd is None:
        raise RuntimeError("no native picker (install zenity or kdialog)")
    env = dict(os.environ)
    env["SVGM_KIND"] = kind
    env["SVGM_TITLE"] = title
    env["SVGM_INITIAL"] = initial or ""
    env["SVGM_FILTER"] = f"{label} ({';'.join(patterns)})|{';'.join(patterns)}"
    out = run_captured(cmd, env).strip().strip('"')
    if not out:
        return ""
    if kind == "folder" and not os.path.isdir(out):
        raise RuntimeError(f"not a folder: {out[:200]}")
    if kind != "folder" and not os.path.isfile(out):
        raise RuntimeError(f"not a file: {out[:200]}")
    return out


def open_with_system(path):
    """Opens a file or a folder with the system's default application."""
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])


def find_orca_executable():
    """
    OrcaSlicer's executable, found from the embedded interpreter: the process
    itself, or next to the bundled Python home. None when not found.
    """
    names = ("orca-slicer.exe", "OrcaSlicer.exe", "orca-slicer", "OrcaSlicer")
    candidates = []
    for p in (getattr(sys, "executable", ""), sys.argv[0] if sys.argv else ""):
        if p and os.path.basename(p).lower().startswith("orca"):
            candidates.append(p)
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        candidates.append(appimage)
    for home in {getattr(sys, "base_prefix", ""), getattr(sys, "prefix", "")}:
        if not home:
            continue
        for root in (home, os.path.dirname(home), os.path.dirname(os.path.dirname(home))):
            candidates.extend(os.path.join(root, n) for n in names)
            candidates.extend(os.path.join(root, "MacOS", n) for n in names)
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return None


def _app_bundle(exe):
    """/Applications/OrcaSlicer.app for an executable inside it, else None."""
    p = exe
    while p and p != os.path.dirname(p):
        if p.endswith(".app"):
            return p
        p = os.path.dirname(p)
    return None


# ----------------------------------------------------------------------------
# handing a file to the OrcaSlicer window we live in
#
# The plugin API cannot add objects to the plate, so the file goes through the
# channel OrcaSlicer's own launcher uses when it runs as a single instance: on
# Windows, WM_COPYDATA to the main window, with an argv-style payload
# ("exe;file") whose first element is ignored. No process is started, so
# OrcaSlicer does not ask for a permission (ctypes is not an audited event).
# ----------------------------------------------------------------------------
WM_COPYDATA = 0x004A


def find_orca_window():
    """OrcaSlicer's main window in this process (Windows), or None."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.GetPropW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    user32.GetPropW.restype = wintypes.HANDLE
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = (enum_proc, wintypes.LPARAM)
    me, found = os.getpid(), []

    def visit(hwnd, _lparam):
        name = ctypes.create_unicode_buffer(64)
        if not user32.GetClassNameW(hwnd, name, 64) or name.value != "wxWindowNR":
            return True
        # only OrcaSlicer's main frame carries the single-instance properties
        if not (user32.GetPropW(hwnd, "Instance_Hash_Minor")
                and user32.GetPropW(hwnd, "Instance_Hash_Major")):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != me:
            return True
        found.append(hwnd)
        return False

    callback = enum_proc(visit)       # kept alive for the duration of the call
    user32.EnumWindows(callback, 0)
    return found[0] if found else None


def send_to_window(hwnd, path):
    """Delivers `path` to OrcaSlicer's window, as a second instance would."""
    import ctypes
    from ctypes import wintypes

    class COPYDATASTRUCT(ctypes.Structure):
        _fields_ = [("dwData", ctypes.c_size_t), ("cbData", wintypes.DWORD),
                    ("lpData", ctypes.c_void_p)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.SendMessageW.restype = ctypes.c_ssize_t
    text = ctypes.create_unicode_buffer("orca-slicer;" + path)
    data = COPYDATASTRUCT(1, ctypes.sizeof(text), ctypes.cast(text, ctypes.c_void_p))
    user32.SendMessageW(hwnd, WM_COPYDATA, 0, ctypes.addressof(data))


def open_in_orca(path):
    """
    Opens a 3MF in OrcaSlicer. Starting the executable with the file hands it
    to the window already open when OrcaSlicer runs as a single instance (its
    default); the file association may point to another program.
    Returns True when OrcaSlicer itself was asked to open it.
    """
    exe = find_orca_executable()
    if not exe:
        open_with_system(path)
        return False
    if sys.platform == "darwin" and _app_bundle(exe):
        subprocess.Popen(["open", "-a", _app_bundle(exe), path])
        return True
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x08)
    subprocess.Popen([exe, path], close_fds=True, **kw)
    return True


# ----------------------------------------------------------------------------
# hosts
# ----------------------------------------------------------------------------
class BaseHost:
    """Host without OrcaSlicer: no filaments, no plate, pickers still work."""

    name = "base"
    native_ui = False

    def language(self):
        return None

    def filaments(self):
        return {"filaments": [], "source": "none"}

    def layer_heights(self):
        """{"lh", "h1"} of the printer profile in use, or None."""
        return None

    def plate(self):
        return {"objects": [], "dirty": None, "project": ""}

    def pick(self, kind, title, initial="", patterns=(), label=""):
        return native_pick(kind, title, initial, patterns, label)

    def open_path(self, path):
        open_with_system(path)

    def message(self, text, title, icon="info"):
        print(f"[svg multicolor] {title}: {text}")

    def progress(self, title, message=""):
        return NullProgress()


class NullProgress:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def update(self, value, text=""):
        return True

    def close(self):
        pass


def _member(obj, name, default=None):
    """Reads a host member that may be a property or a method."""
    try:
        v = getattr(obj, name)
    except Exception:
        return default
    if callable(v):
        try:
            v = v()
        except Exception:
            return default
    return v


_RE_HEX = re.compile(r"#[0-9a-fA-F]{6}")


def _hexes(value):
    """#rrggbb values inside a config value that may be a str or a list."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            out.extend(_hexes(v))
        return out
    return [normalize_hex(h) for h in _RE_HEX.findall(str(value))]


def _try_calls(fn, attempts):
    """Calls fn with several argument sets until one is accepted."""
    err = None
    for args, kwargs in attempts:
        try:
            return fn(*args, **kwargs), None
        except TypeError as e:
            err = e
        except Exception as e:
            return None, e
    return None, err


class OrcaHost(BaseHost):
    """The real thing, inside OrcaSlicer."""

    name = "orca"

    def __init__(self, orca, native_ui=True):
        self.orca = orca
        self.native_ui = native_ui
        self.ui = getattr(getattr(orca, "host", None), "ui", None)

    def language(self):
        fn = getattr(getattr(self.orca, "host", None), "app_language", None)
        if fn is None:
            return None
        try:
            return str(fn() if callable(fn) else fn) or None
        except Exception:
            return None

    def filaments(self):
        """Filaments loaded now: number, preset name and color. Read only."""
        pb = self.orca.host.preset_bundle()
        names = [str(x) for x in (_member(pb, "current_filament_preset_names") or [])]
        presets = list(_member(pb, "current_filament_presets") or [])
        if not names and presets:
            names = [str(_member(p, "name", "")) for p in presets]
        colors, source = [], "none"
        for key in ("filament_colour", "filament_color", "default_filament_colour"):
            try:
                colors = _hexes(pb.full_config_value(key))
            except Exception:
                colors = []
            if colors:
                source = f"bundle:{key}"
                break
        if not colors and presets:
            per = []
            for pr in presets:
                found = ""
                for key in ("filament_colour", "filament_color", "default_filament_colour"):
                    try:
                        h = _hexes(pr.config_value(key))
                    except Exception:
                        h = []
                    if h:
                        found = h[0]
                        break
                per.append(found)
            if any(per):
                colors, source = per, "preset"
        total = max(len(names), len(colors))
        out = [{"n": i + 1,
                "name": names[i] if i < len(names) else f"#{i + 1}",
                "color": colors[i] if i < len(colors) and colors[i] else ""}
               for i in range(total)]
        return {"filaments": out, "source": source}

    def layer_heights(self):
        """Layer and first layer heights of the profile in use. Read only."""
        pb = self.orca.host.preset_bundle()

        def value(key):
            try:
                v = pb.full_config_value(key)
                v = v[0] if isinstance(v, (list, tuple)) else v
                x = float(str(v).split(";")[0].strip())
                return x if 0 < x < 5 else None
            except Exception:
                return None

        lh = value("layer_height")
        if not lh:
            return None
        return {"lh": lh, "h1": value("initial_layer_print_height") or lh}

    def plate(self):
        """Objects on the plate now and the project they came from. Read only."""
        model = self.orca.host.model()
        items = []
        for i, obj in enumerate(_member(model, "objects", []) or []):
            bb = _member(obj, "bounding_box")
            size = box = None
            if bb is not None and _member(bb, "defined", True):
                s = _member(bb, "size")
                if s:
                    size = [float(s[0]), float(s[1]), float(s[2])]
                lo, hi = _member(bb, "min"), _member(bb, "max")
                if lo and hi:
                    box = [[float(x) for x in lo], [float(x) for x in hi]]
            items.append({
                "index": i,
                "name": str(_member(obj, "name", f"#{i}")),
                "size": size,
                "bbox": box,
                "instances": int(_member(obj, "instance_count", 0) or 0),
                "parts": int(_member(obj, "volume_count", 0) or 0),
                "file": str(_member(obj, "input_file", "") or ""),
                "painted": bool(_member(obj, "is_mm_painted", False)),
            })
        dirty = presets_dirty = None
        try:
            plater = self.orca.host.plater()
            dirty = bool(_member(plater, "is_project_dirty"))
            # OrcaSlicer counts presets edited but not saved as presets as
            # unsaved project changes, and Ctrl+S does not clear that
            flag = _member(plater, "is_presets_dirty")
            presets_dirty = None if flag is None else bool(flag)
        except Exception:
            pass
        project = ""
        for it in items:
            f = it["file"]
            if f.lower().endswith(".3mf") and os.path.isfile(f):
                project = f
                break
        return {"objects": items, "dirty": dirty, "presets_dirty": presets_dirty, "project": project}

    def open_path(self, path):
        if not (os.path.isfile(path) and path.lower().endswith(".3mf")):
            open_with_system(path)
            return
        hwnd = None
        if ";" not in path:                   # ";" separates the payload's arguments
            try:
                hwnd = find_orca_window()
            except Exception:
                hwnd = None
        if hwnd is None:
            open_in_orca(path)                # the launcher: hands it to the open window
            return
        # Sent right here, on the UI thread: OrcaSlicer's handler only posts an
        # event (OtherInstanceMessageHandler::handle_message), so the file opens
        # from its event loop after on_message returns. No thread: recent
        # OrcaSlicer builds ask the user before a plugin starts one.
        try:
            send_to_window(hwnd, path)
        except Exception as e:
            print(f"[svg multicolor] could not hand {path} to OrcaSlicer: {e}")
            open_in_orca(path)

    def message(self, text, title, icon="info"):
        fn = getattr(self.ui, "message", None)
        if fn is None or not self.native_ui:
            return super().message(text, title, icon)
        _try_calls(fn, [((), {"text": text, "title": title, "buttons": "ok", "icon": icon}),
                        ((text,), {"title": title}), ((text,), {})])

    def progress(self, title, message=""):
        fn = getattr(self.ui, "create_progress_dialog", None)
        if fn is None or not self.native_ui:
            return NullProgress()
        style = (getattr(self.ui, "PD_APP_MODAL", 2) | getattr(self.ui, "PD_AUTO_HIDE", 4)
                 | getattr(self.ui, "PD_CAN_ABORT", 1))
        dlg, _err = _try_calls(fn, [((title, message or title), {"maximum": 100, "style": style}),
                                    ((title, message or title), {"maximum": 100}),
                                    ((title, message or title), {})])
        if dlg is None or not hasattr(dlg, "update"):
            return NullProgress()
        return _ProgressWrap(dlg)


class _ProgressWrap:
    def __init__(self, dlg):
        self.dlg = dlg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False

    def update(self, value, text=""):
        try:
            return self.dlg.update(int(value), str(text)[:120]) is not False
        except Exception:
            return True

    def close(self):
        try:
            self.dlg.close()
        except Exception:
            pass


def config_store_for(capability, defaults):
    """get/save helpers around a capability's JSON config."""

    def get():
        cfg = dict(defaults)
        try:
            stored = json.loads(capability.get_config() or "{}")
            if isinstance(stored, dict):
                cfg.update(stored)
        except Exception:
            pass
        return cfg

    def save(cfg):
        try:
            return bool(capability.save_config(json.dumps(cfg)))
        except Exception:
            return False

    return get, save
