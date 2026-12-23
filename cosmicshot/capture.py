"""Screen capture backend.

On COSMIC/Wayland we cannot freely read framebuffer pixels, so we delegate the
actual grab to `cosmic-screenshot` (which talks to the COSMIC screenshot portal).

Two strategies:
  * full(): silent grab of the entire desktop (all outputs) to a temp PNG. We then
    show our own overlay selector / editor on top of it -- the CleanShot feel.
  * portal_interactive(): use COSMIC's own interactive selection UI (fallback).

The full-desktop PNG is saved by cosmic-screenshot at device (physical)
resolution, while GTK reports monitor geometry in logical pixels. At a
fractional display scale the two differ — e.g. 150% on a 2560x1600 panel
gives a 2560x1600 PNG but a ~1707x1067 logical desktop — so logical
rectangles never go into the PNG directly: every crop goes through ImageMap.
"""
import atexit
import glob
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass

import gi
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk  # noqa: E402


@dataclass
class Monitor:
    index: int
    x: int
    y: int
    width: int
    height: int
    scale: int
    primary: bool
    model: str

    @property
    def bounds(self):
        return (self.x, self.y, self.x + self.width, self.y + self.height)


_temp_dirs = []


def _temp_dir():
    """A folder for one grab. cleanup() deletes them all."""
    _temp_dirs.append(tempfile.mkdtemp(prefix="cosmicshot-"))
    return _temp_dirs[-1]


def cleanup():
    """Delete the grabbed files: a discarded or canceled capture must not stay
    behind in /tmp. Call it once the images are loaded; also runs at exit."""
    while _temp_dirs:
        shutil.rmtree(_temp_dirs.pop(), ignore_errors=True)


atexit.register(cleanup)


def is_plasma():
    """KDE Plasma backend: grab through Spectacle's CLI, as Spectacle itself
    does (KWin ScreenShot2, native resolution per screen, no portal prompt).
    The portal path upscales the whole desktop to the highest scale on
    mixed-DPI setups, which made 100% screens look zoomed and soft."""
    if os.environ.get("COSMICSHOT_BACKEND") == "portal":
        return False
    return ("KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
            and shutil.which("spectacle") is not None)


def _kwin_active_output_pos():
    """Logical (x, y) of KWin's active output (the one Spectacle -m grabs)."""
    try:
        name = subprocess.run(
            ["busctl", "--user", "call", "org.kde.KWin", "/KWin",
             "org.kde.KWin", "activeOutputName"],
            capture_output=True, text=True, timeout=3).stdout.split('"')[1]
        outs = json.loads(subprocess.run(
            ["kscreen-doctor", "-j"], capture_output=True, text=True,
            timeout=5).stdout)["outputs"]
        o = next(o for o in outs if o["name"] == name)
        global _plasma_scale
        _plasma_scale = float(o.get("scale") or 1.0)
        return o["pos"]["x"], o["pos"]["y"]
    except Exception:
        return None


_plasma_scale = None


def display_scale():
    """Fractional scale of the screen being captured (Plasma), else None.
    GTK3 only reports an integer scale (2 at 150%), too coarse for 1:1."""
    if not is_plasma():
        return None
    _plasma_active_monitor()
    return _plasma_scale


_plasma_monitors = None


def _plasma_active_monitor():
    """On Plasma, work on the active screen only, in its own coordinates
    (origin 0,0) so its native Spectacle grab maps exactly; cached so every
    caller in this process agrees on the same screen."""
    global _plasma_monitors
    if _plasma_monitors is None:
        mons = _all_monitors()
        pos = _kwin_active_output_pos()
        m = next((m for m in mons if pos and (m.x, m.y) == tuple(pos)), None)
        m = m or next((m for m in mons if m.primary), mons[0])
        _plasma_monitors = [Monitor(index=m.index, x=0, y=0, width=m.width,
                                    height=m.height, scale=m.scale,
                                    primary=True, model=m.model)]
    return _plasma_monitors


def _spectacle(flags, timeout=15):
    """Run Spectacle in background mode; return the saved PNG path, or None if
    nothing was captured (the user canceled, or it failed).

    ``-i`` runs the grab in the process we start even while a Spectacle window
    is open; without it the job is handed to that instance over D-Bus. So once
    the process exits the answer is final: a file, or no file. (Polling for a
    late file here used to hold the capture lock for 5 s after every Esc.)"""
    tmp = _temp_dir()
    out = os.path.join(tmp, "shot.png")
    try:
        subprocess.run(["spectacle", "-i", "-b", "-n", *flags, "-o", out],
                       capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    return None


def window_under_cursor(timeout=120):
    """Plasma: click a window (KWin's own picker), captured at native
    resolution. None if canceled. The timeout covers the user's choosing."""
    return _spectacle(["-u"], timeout)


def list_monitors():
    if is_plasma():
        return list(_plasma_active_monitor())
    return _all_monitors()


def _all_monitors():
    display = Gdk.Display.get_default()
    mons = []
    for i in range(display.get_n_monitors()):
        m = display.get_monitor(i)
        g = m.get_geometry()
        mons.append(Monitor(
            index=i, x=g.x, y=g.y, width=g.width, height=g.height,
            scale=m.get_scale_factor(), primary=m.is_primary(),
            model=m.get_model() or f"monitor-{i}",
        ))
    return mons


def monitor_at_pointer(monitors=None):
    """Return the Monitor the mouse pointer is currently on (or primary)."""
    monitors = monitors or list_monitors()
    display = Gdk.Display.get_default()
    px = py = None
    try:
        ptr = display.get_default_seat().get_pointer()
        _scr, px, py = ptr.get_position()
    except Exception:
        pass
    if px is not None:
        for m in monitors:
            if m.x <= px < m.x + m.width and m.y <= py < m.y + m.height:
                return m
    return next((m for m in monitors if m.primary), monitors[0])


def desktop_bounds(monitors=None):
    """Union rectangle of all monitors, in logical pixels."""
    monitors = monitors or list_monitors()
    x0 = min(m.x for m in monitors)
    y0 = min(m.y for m in monitors)
    x1 = max(m.x + m.width for m in monitors)
    y1 = max(m.y + m.height for m in monitors)
    return (x0, y0, x1, y1)


class ImageMap:
    """Converts logical desktop rects to full-desktop PNG pixels.

    The ratio is derived from the actual PNG size (not from GTK's scale
    factor, which is integer-rounded — it reports 2 at a 150% scale), so it
    self-calibrates to whatever cosmic-screenshot actually saves. Uniform
    scaling is assumed: exact for one monitor or identical monitor scales;
    mixed-DPI layouts are approximated."""

    def __init__(self, image_width, image_height, monitors=None):
        x0, y0, x1, y1 = desktop_bounds(monitors)
        dw, dh = x1 - x0, y1 - y0
        self.rx = image_width / dw if dw > 0 else 1.0
        self.ry = image_height / dh if dh > 0 else 1.0

    def rect(self, x, y, w, h):
        """Logical (x, y, w, h) -> integer image-pixel (x, y, w, h)."""
        return (round(x * self.rx), round(y * self.ry),
                round(w * self.rx), round(h * self.ry))


def _newest_png(directory, since):
    files = [f for f in glob.glob(os.path.join(directory, "*.png"))
             if os.path.getmtime(f) >= since - 1]
    if not files:
        files = glob.glob(os.path.join(directory, "*.png"))
    if not files:
        return None
    return max(files, key=os.path.getmtime)


def full(timeout=15):
    """Silently capture the whole desktop. Returns path to a PNG in a temp dir.
    On Plasma: the active screen only, at its native resolution."""
    if is_plasma():
        path = _spectacle(["-m"], timeout)
        if not path:
            raise RuntimeError("spectacle produced no file")
        return path
    tmp = _temp_dir()
    start = time.time()
    proc = subprocess.run(
        ["cosmic-screenshot", "--interactive=false", "--notify=false",
         "--save-dir", tmp],
        capture_output=True, text=True, timeout=timeout,
    )
    # cosmic-screenshot prints the path on stdout.
    out = (proc.stdout or "").strip().splitlines()
    for line in reversed(out):
        line = line.strip()
        if line.endswith(".png") and os.path.exists(line):
            return line
    path = _newest_png(tmp, start)
    if not path:
        raise RuntimeError(
            "cosmic-screenshot produced no file. stderr:\n" + (proc.stderr or ""))
    return path


def portal_interactive(timeout=120):
    """Use COSMIC's native interactive selection. Returns PNG path or None if cancelled."""
    tmp = _temp_dir()
    start = time.time()
    proc = subprocess.run(
        ["cosmic-screenshot", "--interactive=true", "--notify=false",
         "--save-dir", tmp],
        capture_output=True, text=True, timeout=timeout,
    )
    out = (proc.stdout or "").strip().splitlines()
    for line in reversed(out):
        line = line.strip()
        if line.endswith(".png") and os.path.exists(line):
            return line
    return _newest_png(tmp, start)
