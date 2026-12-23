"""Orchestration + CLI entry point.

Flow (region mode, the default):
    capture whole desktop -> dim overlay selector -> crop -> annotation editor
    -> copy / save / pin.
"""
import argparse
import os
import sys

from PIL import Image

from . import config, capture, export, telemetry


def _set_branding():
    """Set the Wayland app_id and default window icon so the dock/tray and
    notifications show the CosmicShot icon instead of a generic placeholder."""
    try:
        import gi
        gi.require_version("Gtk", "3.0")        # else the unversioned import
        gi.require_version("Gdk", "3.0")        # grabs GTK4 and clashes
        from gi.repository import GLib, Gtk
        GLib.set_prgname(config.APP_ID)         # Wayland app_id -> matches .desktop
        try:
            GLib.set_application_name(config.APP_NAME)
        except Exception:
            pass
        icon = config.icon_path()
        if icon:
            Gtk.Window.set_default_icon_from_file(icon)
        else:
            Gtk.Window.set_default_icon_name(config.APP_ID)
    except Exception:
        pass


# The capture lock of this process (see main). It guards the capture step only.
_capture_lock = None

# Usage counter for the editor this process opens, by CLI mode.
_COUNTERS = {"region": "captures_region", "full": "captures_screen",
             "screen": "captures_screen", "window": "captures_window",
             "scroll": "captures_scroll", "reopen": "reopens"}
_counter = None


def _maybe_auto_copy(pil_image, cfg):
    """Copy a fresh capture to the clipboard when auto_copy_on_capture is on."""
    if not cfg.get("auto_copy_on_capture"):
        return
    from .imaging import pil_to_surface
    surf, _buf = pil_to_surface(pil_image)
    ok = export.copy_to_clipboard(surf)
    if not ok:
        export.notify("Copy failed")
    elif cfg.get("notify_on_action"):
        export.notify("Copied to clipboard")


def _run_editor(pil_image, cfg, session=None, keep=True, auto_copy=False):
    """Edit an image. New captures go into the history (keep=False: they don't);
    `session` is the history entry when reopening one."""
    # The capture is done: release the lock before the editor opens, so the
    # next screenshot can start even while this editor is open — or minimized
    # and out of sight. (Raising a minimized window from another process isn't
    # possible on Wayland: KWin and COSMIC refuse activation without a user-
    # input token, so the old "bring it to the front" signal silently failed and
    # left the user stuck behind "a capture is already in progress".)
    if _capture_lock is not None:
        _capture_lock.release()
    capture.cleanup()  # pil_image is in memory
    telemetry.count(_counter)
    if auto_copy:
        _maybe_auto_copy(pil_image, cfg)
    from . import history
    from .editor import Editor
    if session is None and keep:
        session = history.start(pil_image, cfg)
    editor = Editor(pil_image, cfg, edits=session.edits if session else None,
                    entry_id=session.id if session else None)
    editor.run()
    if session is not None:
        session.finish(editor)


def _grab_while_importing():
    """Run the (subprocess) screenshot grab on a thread so the GTK/layer-shell
    import happens concurrently, shaving startup latency off every capture."""
    import threading
    monitors = capture.list_monitors()
    box = {}
    th = threading.Thread(target=lambda: box.__setitem__("p", capture.full()))
    th.start()
    from . import overlay  # heavy GTK import overlaps the grab
    th.join()
    return monitors, box["p"], overlay


def mode_region(cfg):
    monitors, shot_path, overlay = _grab_while_importing()
    rect = overlay.SelectionOverlay(shot_path, monitors).run()
    if not rect:
        return  # cancelled
    _edit_region(shot_path, rect, cfg)


def _edit_region(shot_path, rect, cfg):
    img = Image.open(shot_path).convert("RGBA")
    # The rect is logical desktop coords; the PNG is device pixels, so at a
    # fractional display scale the crop must be scaled into image space first.
    x, y, w, h = capture.ImageMap(img.width, img.height).rect(*rect)
    img = img.crop((max(0, x), max(0, y),
                    min(x + w, img.width), min(y + h, img.height)))
    _run_editor(img, cfg, auto_copy=True)


def mode_full(cfg):
    """Capture a whole screen. With multiple monitors (or always, per the
    picker), show a screen-wide overlay and let the user click the screen to
    capture; then open the editor with that monitor."""
    monitors, shot_path, overlay = _grab_while_importing()
    m = overlay.ScreenPicker(shot_path, monitors).run()
    if m is None:
        return  # cancelled
    img = Image.open(shot_path).convert("RGBA")
    x, y, w, h = capture.ImageMap(img.width, img.height, monitors).rect(
        m.x, m.y, m.width, m.height)
    img = img.crop((max(0, x), max(0, y),
                    min(x + w, img.width), min(y + h, img.height)))
    _run_editor(img, cfg, auto_copy=True)


def mode_window(cfg):
    """Pick a specific app window: hover to highlight, click to capture that
    whole window. Uses COSMIC's toplevel-info protocol for window geometry; if
    that's unavailable (no build tools / non-COSMIC), fall back to COSMIC's
    native interactive picker."""
    if capture.is_plasma():
        # Same as Spectacle's "window under cursor": no portal dialog,
        # native resolution.
        from . import lock
        lock.write_picking("window")
        shot_path = capture.window_under_cursor()
        if shot_path:
            lock.clear_picking()  # a window was taken: drop any waiting capture
            _run_editor(Image.open(shot_path).convert("RGBA"), cfg, auto_copy=True)
        return
    from . import windows
    wins = windows.list_windows()
    if not wins:
        shot_path = capture.portal_interactive()  # fallback
        if not shot_path or not os.path.exists(shot_path):
            return
        _run_editor(Image.open(shot_path).convert("RGBA"), cfg, auto_copy=True)
        return

    monitors = capture.list_monitors()
    shot_path = capture.full()
    from .overlay import WindowPicker
    rect = WindowPicker(shot_path, monitors, wins).run()
    if not rect:
        return  # cancelled
    full = Image.open(shot_path).convert("RGBA")
    x, y, w, h = capture.ImageMap(full.width, full.height, monitors).rect(*rect)
    img = full.crop((max(0, x), max(0, y),
                     min(x + w, full.width), min(y + h, full.height)))
    _run_editor(img, cfg, auto_copy=True)


def _pick_rect(target):
    """Return a global (x,y,w,h) rect for a scroll/record target, or None."""
    monitors = capture.list_monitors()
    shot_path = capture.full()
    from . import overlay
    if target == "screen":
        m = overlay.ScreenPicker(shot_path, monitors).run()
        if m is None:
            return None
        x0, y0, x1, y1 = m.bounds
        return (x0, y0, x1 - x0, y1 - y0)
    if target == "window":
        from . import windows
        wins = windows.list_windows()
        if not wins:
            return None
        return overlay.WindowPicker(shot_path, monitors, wins).run()
    # region (default): drag-select
    rect = overlay.SelectionOverlay(shot_path, monitors).run()
    return rect


def mode_scroll(cfg, target="region"):
    """Scrolling screenshot: pick a target, then capture frames while the user
    scrolls and stitch them into one tall image."""
    rect = _pick_rect(target)
    if not rect:
        return  # cancelled
    from . import overlay, scroll
    monitors = capture.list_monitors()
    # Manual scroll for all modes. Hands-free auto-scroll needs input injection,
    # which COSMIC (libseat) ignores for user-created uinput devices unless a
    # udev rule grants the device to the seat — so it isn't reliable here.
    sc = overlay.ScrollCapture(rect, monitors, capture)
    frames = sc.run()
    if getattr(sc, "too_fast", False):
        export.notify("CosmicShot", "Scrolled too fast — please retry, scrolling slowly.")
        return
    if not frames:
        return  # cancelled / nothing captured
    stitched = scroll.stitch(frames)
    if stitched is None:
        return
    _run_editor(stitched.convert("RGBA"), cfg, auto_copy=True)


def mode_record(cfg, target="region"):
    """Record video of a region / app window / whole screen to an mp4 via the
    ScreenCast portal. The portal natively picks the window or monitor; region
    additionally crops to the selected rectangle. After recording you preview
    the clip and choose Save or Discard."""
    region = None
    if target == "region":
        region = _pick_rect("region")
        capture.cleanup()
        if not region:
            return  # cancelled before recording
    save_dir = cfg.get("save_dir") or os.path.join(os.path.expanduser("~"), "Videos")
    monitors = capture.list_monitors()
    from .record import RecordingSession
    sess = RecordingSession(target, save_dir, region=region, monitors=monitors)
    saved = sess.run()
    if saved and os.path.exists(saved):
        telemetry.count("recordings")
        export.notify("Recording saved", sess.error or saved, saved)
    elif sess.error:
        export.notify("CosmicShot — recording failed", sess.error)


def mode_open(cfg, path):
    img = Image.open(path).convert("RGBA")
    _run_editor(img, cfg, keep=False)


def mode_reopen(cfg, entry_id=None):
    """Go on editing a recent screenshot (default: the last one)."""
    from . import history
    try:
        session = history.reopen(entry_id)
    except BlockingIOError:
        export.notify("CosmicShot", "That screenshot is already open in an editor.")
        return
    except LookupError:
        export.notify("CosmicShot", "That screenshot is no longer in the history.")
        return
    _run_editor(session.image, cfg, session)


def _wait_for_pick(capture_lock, mode):
    """The capture lock is taken. If that's KWin's window picker (pressed 6
    instead of 5), wait for it: once the user cancels it this capture starts by
    itself. Returns True when we hold the lock and should go ahead."""
    import time
    from . import lock
    holder = lock.picking_mode()
    if holder is None:
        export.notify("CosmicShot", "A capture is already in progress.")
        return False
    if holder == mode:
        return False  # the same picker is already on screen
    marker = lock.read_picking()
    while True:
        got = capture_lock.acquire()
        if lock.read_picking() != marker:
            # A window was picked, or another waiting capture went first.
            if got:
                capture_lock.release()
            return False
        if got:
            return True
        time.sleep(0.02)


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    if argv[:1] == ["stats"]:
        return telemetry.cli(argv[1:])
    from . import __version__
    p = argparse.ArgumentParser(
        prog="cosmicshot",
        description="CleanShot-style screenshot capture + annotation for COSMIC/Wayland.")
    p.add_argument("--version", action="version", version=f"CosmicShot {__version__}")
    p.add_argument("mode", nargs="?", default="region",
                   choices=["region", "full", "screen", "window", "scroll",
                            "record", "open", "reopen", "history", "tray",
                            "settings", "stats"],
                   help="region (default): drag-select then edit; "
                        "screen/full: pick a whole screen; window: pick an app "
                        "window; scroll: scrolling screenshot (--target); "
                        "record: record video (--target); "
                        "open: edit an existing image (give --file); "
                        "reopen: go on editing the last screenshot (or --id); "
                        "history: show the recent screenshots; "
                        "tray: run the panel tray icon; "
                        "stats [show|on|off]: anonymous usage stats.")
    p.add_argument("--target", default="region",
                   choices=["region", "screen", "window"],
                   help="what to capture in 'scroll'/'record' mode (default: region)")
    p.add_argument("--stop", action="store_true",
                   help="stop the recording in progress (e.g. bind a hotkey to "
                        "'cosmicshot record --stop' to stop a full-screen recording)")
    p.add_argument("--file", help="image path for 'open' mode")
    p.add_argument("--id", help="which recent screenshot to 'reopen'")
    args = p.parse_args(argv)

    _set_branding()
    cfg = config.load()
    global _counter
    _counter = _COUNTERS.get(args.mode)

    # Stop a recording in progress (works without a tray — bind a hotkey to it).
    if args.mode == "record" and args.stop:
        from . import lock
        import signal
        pid = lock.recording_pid()
        if pid:
            try:
                os.kill(pid, signal.SIGUSR1)
            except OSError:
                pass
        else:
            export.notify("CosmicShot", "No recording is in progress.")
        return 0

    if args.mode in ("tray", "settings"):
        from . import shortcuts
        try:
            shortcuts.migrate(cfg)  # Shift shortcuts saved by <= 1.8.0 (issue #7)
        except Exception:
            pass

    # 'tray' is the background app and must not take the capture lock.
    if args.mode == "tray":
        from . import kde, tray
        try:
            kde.refresh_launchers()  # does nothing where there are none
        except Exception:
            pass
        return tray.run_tray(cfg) or 0

    # Settings is a normal window, not a capture — no lock needed.
    if args.mode == "settings":
        from .settings import SettingsWindow
        SettingsWindow(cfg).run()
        return 0

    # The history isn't a capture either.
    if args.mode == "history":
        from . import gallery
        gallery.HistoryWindow().run()
        return 0
    if args.mode == "reopen":
        mode_reopen(cfg, args.id)
        return 0

    # Launched from the panel menu? The COSMIC panel keeps its tray menu open
    # after a click, so dismiss it before grabbing or it lands in the shot.
    if os.environ.get("COSMICSHOT_FROM_TRAY") and args.mode in (
            "region", "full", "screen", "window", "scroll", "record"):
        try:
            from . import overlay
            overlay.dismiss_popups()
        except Exception:
            pass

    # One capture at a time (a second overlay on top of the first would grab
    # it). The lock covers the capture step only — selection overlay, scroll
    # capture, recording — and is released as soon as an editor opens, so any
    # number of editors can be open while a new screenshot is taken.
    from . import lock
    global _capture_lock
    capture_lock = _capture_lock = lock.SingleInstance("capture")
    if not capture_lock.acquire() and not _wait_for_pick(capture_lock, args.mode):
        return 0
    lock.clear_picking()

    try:
        if args.mode == "region":
            mode_region(cfg)
        elif args.mode in ("full", "screen"):
            mode_full(cfg)
        elif args.mode == "window":
            mode_window(cfg)
        elif args.mode == "scroll":
            mode_scroll(cfg, args.target)
        elif args.mode == "record":
            mode_record(cfg, args.target)
        elif args.mode == "open":
            if not args.file:
                p.error("open mode requires --file PATH")
            mode_open(cfg, args.file)
    except FileNotFoundError as e:
        export.notify("CosmicShot error", str(e))
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # surface failures to the user
        import traceback
        traceback.print_exc()
        export.notify("CosmicShot error", str(e))
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        capture_lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
