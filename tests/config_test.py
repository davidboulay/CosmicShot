"""Self-test for cosmicshot/config.py: settings saved by several processes.
Run: PYTHONPATH=. python3 tests/config_test.py"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="cosmicshot-config-")
os.environ.update(HOME=TMP, XDG_CONFIG_HOME=f"{TMP}/config")

from cosmicshot import config  # noqa: E402

failed = 0


def check(ok, what):
    global failed
    failed += not ok
    print("ok  " if ok else "FAIL", what)


config.update({"default_color": "#af52de"})
config.update({"angle_snap_lock": False})   # another window, loaded earlier
cfg = config.load()
check(cfg["default_color"] == "#af52de" and cfg["angle_snap_lock"] is False,
      "one window's save keeps what another one saved")

# A reader must never see a half-written file (it would fall back to defaults).
writer = subprocess.Popen([sys.executable, "-c", """
from cosmicshot import config
for i in range(400):
    config.update({"default_width": i})
"""])
bad = 0
while writer.poll() is None:
    try:
        json.loads(config.CONFIG_FILE.read_text())
    except ValueError:
        bad += 1
check(not bad, "the file is never seen half-written")
check(config.load()["default_color"] == "#af52de", "nothing was reset meanwhile")
check([p.name for p in config.CONFIG_DIR.iterdir()] == ["config.json"], "no temporary file left")

real = Path(TMP) / "dotfiles.json"
os.replace(config.CONFIG_FILE, real)
real.chmod(0o600)
config.CONFIG_FILE.symlink_to(real)
config.update({"default_width": 7})
check(config.CONFIG_FILE.is_symlink() and json.loads(real.read_text())["default_width"] == 7,
      "a symlinked config stays a symlink")
check(real.stat().st_mode & 0o777 == 0o600, "its permissions are kept")
sys.exit(f"{failed} FAILED" if failed else 0)
