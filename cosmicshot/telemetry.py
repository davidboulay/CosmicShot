"""Anonymous usage stats, sent to Google Analytics 4 (Measurement Protocol).

On by default; Settings has a switch ("Share anonymous usage stats"), so has
``cosmicshot stats off``, and ``COSMICSHOT_NO_TELEMETRY=1`` or
``DO_NOT_TRACK=1`` in the environment turns it off as well.

What is sent, by the tray and at most once a day (``cosmicshot stats show``
prints the exact report):

* a random install id, made here and used for nothing else;
* app version, OS version, desktop and how CosmicShot was installed;
* which features are on (recent screenshots, upload button, update check, ask
  where to save, copy on capture) and how many global shortcuts are set;
* how many captures, recordings, copies, saves, uploads and reopened
  screenshots there were since the last report.

Never sent: screenshots or recordings, text in them, file or folder names,
window titles, upload links or the upload host.

Nothing here may ever break or delay a capture: no function raises. While
MEASUREMENT_ID or API_SECRET is empty, nothing is collected or sent.
"""
import contextlib
import fcntl
import json
import os
import platform
import shutil
import ssl
import subprocess
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from . import config

# GA4 web data stream -> Measurement Protocol API secrets. Empty = disabled.
# Not confidential: it ships in every copy and can only add events.
MEASUREMENT_ID = "G-GNN7N5LV5M"
API_SECRET = "o7fHsnWBTVOHMz-HOM3T_A"

ENDPOINT = "https://www.google-analytics.com/mp/collect"
INTERVAL = 24 * 3600

# Shown by Settings when someone turns the stats off.
OFF_TITLE = "Turn off usage stats?"
OFF_MESSAGE = (
    "These stats are anonymous and only about usage: the app version, your "
    "desktop and which features are used. CosmicShot never sends your "
    "screenshots, file names or window titles.\n\n"
    "They help me, as the developer, see what people use and make CosmicShot "
    "better.\n\n"
    "If you'd still rather turn them off, that's fine. Feedback and ideas for "
    "new features on GitHub are always welcome.")
OFF_KEEP = "Keep sharing"
OFF_TURN_OFF = "Turn off"
OFF_FEEDBACK = "Turn off and give feedback"
FEEDBACK_URL = f"https://github.com/{config.GITHUB_REPO}/issues"

# The install id, the time of the last report and the counters. Not in
# config.json: every capture is its own process, and they would overwrite it.
PATH = (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        / "cosmicshot" / "usage.json")

COUNTERS = ("captures_region", "captures_screen", "captures_window",
            "captures_scroll", "recordings", "reopens", "copies", "saves",
            "uploads")


# -- on / off ----------------------------------------------------------------
def _credentials():
    return (os.environ.get("COSMICSHOT_GA_MEASUREMENT_ID", MEASUREMENT_ID).strip(),
            os.environ.get("COSMICSHOT_GA_API_SECRET", API_SECRET).strip())


def configured():
    return all(_credentials())


def env_opt_out():
    """True when the environment says not to collect anything."""
    return any(os.environ.get(var, "").strip().lower() in ("1", "true", "yes")
               for var in ("COSMICSHOT_NO_TELEMETRY", "DO_NOT_TRACK"))


def enabled():
    return (configured() and not env_opt_out()
            and bool(config.load().get("usage_stats")))


def set_enabled(on):
    """Store the choice. Off also forgets the install id and the counters, so
    turning the stats on again later starts as a new, unlinked install."""
    cfg = config.load()
    cfg["usage_stats"] = bool(on)
    config.save(cfg)
    if on:
        report_async()
    else:
        with contextlib.suppress(OSError):
            PATH.unlink()


# -- stored state ------------------------------------------------------------
def _read():
    try:
        data = json.loads(PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@contextlib.contextmanager
def _state():
    """The stored state, to change in place; safe across processes."""
    PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(PATH.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read()
        yield data
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(PATH)


def count(name):
    """Add one to a counter."""
    try:
        if name in COUNTERS and enabled():
            with _state() as st:
                st[name] = int(st.get(name, 0)) + 1
    except Exception:
        pass


# -- the report --------------------------------------------------------------
def _os_version():
    try:
        info = platform.freedesktop_os_release()
        return f"{info.get('ID', 'linux')} {info.get('VERSION_ID', '')}".strip()
    except (OSError, AttributeError):
        return "linux"


def _desktop():
    current = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    return next((d for d in ("cosmic", "kde", "gnome", "hyprland", "sway", "niri")
                 if d in current), "other")


def _install_source():
    """deb, rpm, pacman, or source when no package owns this file."""
    for name, query in (("pacman", ["pacman", "-Qo"]), ("deb", ["dpkg", "-S"]),
                        ("rpm", ["rpm", "-qf"])):
        try:
            if shutil.which(query[0]) and subprocess.run(
                    query + [os.path.abspath(__file__)], capture_output=True,
                    timeout=10).returncode == 0:
                return name
        except (OSError, subprocess.SubprocessError):
            pass
    return "source"


def build_payload(event="cosmicshot_active", state=None):
    """The exact request body."""
    cfg, st = config.load(), _read() if state is None else state

    def on(key):
        return str(bool(cfg.get(key))).lower()
    props = {
        "app_version": config.VERSION,
        "platform": "linux",
        "os_version": _os_version()[:36],
        "desktop": _desktop(),
        "install_source": _install_source(),
        "history_size": str(cfg.get("history_size"))[:36],
        "upload_enabled": on("upload_enabled"),
        "auto_update": on("auto_update"),
        "ask_save_location": on("ask_save_location"),
        "copy_on_capture": on("auto_copy_on_capture"),
    }
    params = {
        # GA4 counts a user as active only with engagement time and a session.
        "engagement_time_msec": 1,
        "session_id": str(int(time.time())),
        "shortcuts_set": sum(1 for v in (cfg.get("shortcuts") or {}).values() if v),
    }
    params.update({k: int(st.get(k, 0)) for k in COUNTERS})
    return {
        "client_id": st.get("install_id") or "<made on first report>",
        "user_properties": {k: {"value": v} for k, v in props.items()},
        "events": [{"name": event, "params": params}],
    }


def _post(payload):
    mid, secret = _credentials()
    req = urllib.request.Request(
        f"{ENDPOINT}?measurement_id={mid}&api_secret={secret}",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": f"CosmicShot/{config.VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=8,
                                    context=ssl.create_default_context()) as r:
            return 200 <= r.status < 300
    except (OSError, ValueError):
        return False


def report():
    """Send the daily report if it is due. Returns True if it was sent.

    The first one from an install is ``cosmicshot_install``, the first one after
    a version change ``cosmicshot_update``, the others ``cosmicshot_active``. A
    failed send is retried an hour later; counts made meanwhile are kept."""
    try:
        if not enabled():
            return False
        with _state() as st:
            if 0 <= time.time() - float(st.get("last_report", 0)) < INTERVAL:
                return False
            event = ("cosmicshot_install" if not st.get("last_version")
                     else "cosmicshot_update" if st["last_version"] != config.VERSION
                     else "cosmicshot_active")
            st.setdefault("install_id", str(uuid.uuid4()))
            sent = dict(st)
        if not _post(build_payload(event, sent)) or not enabled():
            return False
        with _state() as st:
            if st.get("install_id") != sent["install_id"]:
                return True   # turned off meanwhile: stay forgotten
            for k in COUNTERS:
                st[k] = max(0, int(st.get(k, 0)) - int(sent.get(k, 0)))
            st.update(last_report=time.time(), last_version=config.VERSION)
        return True
    except Exception:
        return False


def report_async():
    threading.Thread(target=report, daemon=True).start()


# -- `cosmicshot stats` ------------------------------------------------------
def cli(args):
    action = args[0] if args else "status"
    if action not in ("status", "show", "on", "off") or len(args) > 1:
        print("usage: cosmicshot stats [status|show|on|off]")
        return 2
    if action == "show":
        print(json.dumps(build_payload(), indent=2))
        return 0
    if action in ("on", "off"):
        set_enabled(action == "on")
    print("Anonymous usage stats:", "on" if config.load().get("usage_stats") else "off")
    if env_opt_out():
        print("  (off here: COSMICSHOT_NO_TELEMETRY or DO_NOT_TRACK is set)")
    elif not configured():
        print("  (this build has no analytics property, so nothing is sent)")
    print("  See exactly what is sent with:  cosmicshot stats show")
    return 0
