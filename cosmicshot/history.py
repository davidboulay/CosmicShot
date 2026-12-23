"""Recent screenshots: the last few captures, kept so they can be reopened.

Each entry is a few files in one private folder, named after the capture time:

    <id>.png        the image, without annotations
    <id>.json       the annotations (still editable when reopened) and settings
    <id>.thumb.png  a small preview, with annotations
    <id>.lock       held (flock) by the editor that has the entry open

The image is stored as soon as the editor opens, so a screenshot survives a
crash or a wrong click on Discard; the annotations are stored when it closes.
Nothing here may ever break a capture: failures are printed and ignored.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

from . import config

DIR = (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
       / "cosmicshot" / "history")
THUMB_SIZE = (640, 400)     # twice the largest preview, for HiDPI
_ID_FORMAT = "%Y%m%d-%H%M%S-%f"
_ID_RE = re.compile(r"\d{8}-\d{6}-\d{6}")


def _path(entry_id, kind):
    return DIR / f"{entry_id}.{kind}"


def _warn(what, exc):
    print(f"cosmicshot: history: {what}: {exc}", file=sys.stderr)


def limit(cfg):
    """How many screenshots to keep; 0 = history off."""
    try:
        return max(0, int(cfg.get("history_size", 10)))
    except (TypeError, ValueError):
        return 10


# ------------------------------------------------------------------- reading
@dataclass
class Entry:
    id: str
    width: int
    height: int

    @property
    def thumb(self):
        return str(_path(self.id, "thumb.png"))

    def label(self):
        """'12:41  ·  1280 × 720', with the day in front when it isn't today."""
        when = datetime.strptime(self.id, _ID_FORMAT)
        today = datetime.now().date()
        text = when.strftime("%H:%M")
        if when.date() == today - timedelta(days=1):
            text = "Yesterday " + text
        elif when.date() != today:
            text = when.strftime("%b %-d, ") + text
        return f"{text}  ·  {self.width} × {self.height}"


def entries():
    """Stored screenshots, newest first."""
    out = []
    try:
        files = sorted(DIR.glob("*.json"), reverse=True)
    except OSError:
        return out
    for f in files:
        if not _ID_RE.fullmatch(f.stem) or not _path(f.stem, "png").exists():
            continue
        try:
            w, h = json.loads(f.read_text())["size"]
            out.append(Entry(f.stem, int(w), int(h)))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def in_use(entry_id):
    """Is this entry open in an editor?"""
    try:
        with open(_path(entry_id, "lock")) as fh:  # read-only: leaves no trace
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def watch(refresh):
    """Call refresh() on the GLib main loop shortly after the stored screenshots
    change. Returns the monitor (keep a reference), or None."""
    from gi.repository import Gio, GLib
    pending = []

    def fire():
        pending.clear()
        refresh()
        return False

    def changed(*_):
        if pending:
            GLib.source_remove(pending.pop())
        pending.append(GLib.timeout_add(300, fire))

    try:
        _make_dir()
        monitor = Gio.File.new_for_path(str(DIR)).monitor_directory(
            Gio.FileMonitorFlags.WATCH_MOVES, None)
    except (OSError, GLib.Error) as exc:
        _warn("not watched", exc)
        return None
    monitor.connect("changed", changed)
    return monitor


# ------------------------------------------------------------------- writing
def _make_dir():
    DIR.mkdir(parents=True, exist_ok=True)
    DIR.chmod(0o700)  # screenshots can hold anything: owner only


def _write(path, write):
    """Write through a temporary file, so readers never see half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            write(fh)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_png(path, image):
    # Level 1: several times faster than the default, slightly larger files.
    _write(path, lambda fh: image.save(fh, "PNG", compress_level=1))


def _write_thumb(entry_id, image):
    w, h = image.size
    # Scrolling screenshots: show the top rather than an unreadable sliver.
    image = image.crop((0, 0, w, min(h, max(1, round(w * 1.25)))))
    image = image.convert("RGBA")
    image.thumbnail(THUMB_SIZE, Image.LANCZOS)
    _write_png(_path(entry_id, "thumb.png"), image)


def _write_edits(entry_id, image, edits):
    data = {"version": 1, "size": list(image.size), **edits}
    _write(_path(entry_id, "json"), lambda fh: fh.write(json.dumps(data).encode()))


def _remove(entry_id):
    for kind in ("json", "png", "thumb.png", "lock"):  # json first: hides it
        try:
            _path(entry_id, kind).unlink(missing_ok=True)
        except OSError as exc:
            _warn("could not delete", exc)


def prune(keep):
    """Drop the oldest entries beyond `keep`, except ones open in an editor."""
    for e in entries()[keep:]:
        if not in_use(e.id):
            _remove(e.id)


def clear():
    prune(0)


def remove(entry_id):
    """Delete one screenshot, unless an editor has it open."""
    if _ID_RE.fullmatch(entry_id) and not in_use(entry_id):
        _remove(entry_id)


def render(entry_id):
    """A stored screenshot with its annotations drawn in, as (cairo surface,
    buffers to keep alive)."""
    from . import export, tools
    from .imaging import make_pixelated, pil_to_surface
    edits = json.loads(_path(entry_id, "json").read_text())
    with Image.open(_path(entry_id, "png")) as im:
        image = im.convert("RGBA")
    anns = [a for a in map(tools.from_dict, edits.get("annotations", [])) if a is not None]
    base, base_buf = pil_to_surface(image)
    blur, blur_buf = pil_to_surface(
        make_pixelated(image, int(edits.get("blur_block", 12)))) if anns else (None, None)
    return export.render(base, blur, anns), (base_buf, blur_buf)


# ------------------------------------------------------------------ sessions
class Session:
    """The entry behind one open editor. Holds its lock until finish()."""

    def __init__(self, entry_id, image=None, edits=None):
        self.id = entry_id
        self.image = image
        self.edits = edits      # as stored; None for a new capture
        self._thread = None
        self._lock = open(_path(entry_id, "lock"), "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock.close()
            raise

    def _store_new(self, keep):
        try:
            _write_png(_path(self.id, "png"), self.image)
            _write_thumb(self.id, self.image)
            _write_edits(self.id, self.image, {})
            prune(keep)
        except Exception as exc:
            _warn("could not store the screenshot", exc)

    def finish(self, editor):
        """The editor closed: store its annotations, and the image if cropped."""
        try:
            if self._thread is not None:
                self._thread.join()
            image, edits = editor.base_image, editor.edits()
            cropped = image is not self.image
            if cropped:
                _write_png(_path(self.id, "png"), image)
            if cropped or edits["annotations"] or self.edits is not None:
                _write_thumb(self.id, editor.flattened())
                _write_edits(self.id, image, edits)
        except Exception as exc:
            _warn("could not store the edits", exc)
        finally:
            _path(self.id, "lock").unlink(missing_ok=True)
            self._lock.close()
        prune(limit(config.load()))  # it was exempt while open


def start(image, cfg):
    """Store a new capture in the background. Returns its Session, or None when
    the history is off or unavailable."""
    keep = limit(cfg)
    if not keep:
        return None
    try:
        _make_dir()
        sess = Session(datetime.now().strftime(_ID_FORMAT), image)
    except OSError as exc:
        _warn("unavailable", exc)
        return None
    sess._thread = threading.Thread(target=sess._store_new, args=(keep,))
    sess._thread.start()
    return sess


def reopen(entry_id=None):
    """Session for a stored entry (default: the newest).
    Raises LookupError if it's gone, BlockingIOError if it's open already."""
    if entry_id is None:
        entry_id = next((e.id for e in entries()), None)
    if not entry_id or not _ID_RE.fullmatch(entry_id) or not _path(entry_id, "json").exists():
        raise LookupError(entry_id)
    sess = Session(entry_id)
    try:
        sess.edits = json.loads(_path(entry_id, "json").read_text())
        with Image.open(_path(entry_id, "png")) as im:
            sess.image = im.convert("RGBA")
    except (OSError, ValueError) as exc:
        sess._lock.close()
        raise LookupError(entry_id) from exc
    return sess


def open_editor(entry_id):
    """Reopen an entry in an editor of its own (a separate process)."""
    subprocess.Popen(config.command() + ["reopen", "--id", entry_id])
