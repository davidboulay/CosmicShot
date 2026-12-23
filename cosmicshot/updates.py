"""Update checks against GitHub Releases + one-click install via pkexec.

Every release carries a ``.deb``, an ``.rpm`` and an Arch package. We query the
GitHub API for the latest release, compare its tag to ``config.VERSION``, and —
if newer — can download the package this system uses and install it with its
package manager through pkexec (which prompts for the password).
Network/JSON failures degrade silently.
"""
import contextlib
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import urllib.request

from . import config

_API = f"https://api.github.com/repos/{config.GITHUB_REPO}/releases/latest"
_TIMEOUT = 8

# Package file suffix -> (which package owns this file?, install a local file).
_PACKAGES = {
    # --allow-downgrades/--reinstall keep it working across re-installs.
    ".deb": (["dpkg", "-S"], ["apt-get", "install", "-y", "--reinstall",
                              "--allow-downgrades"]),
    ".rpm": (["rpm", "-qf"], ["dnf", "install", "-y"]),
    ".pkg.tar.zst": (["pacman", "-Qo"], ["pacman", "-U", "--noconfirm"]),
}


def package_type():
    """Suffix of the package that can update this install, or None.

    Asks who owns our own files, as a system can have several of these tools
    (Arch packages both dpkg and apt). A per-user install is owned by none:
    then the first installer found is the system's own."""
    if os.path.exists("/run/ostree-booted"):
        return None  # Fedora Atomic: dnf can't install there
    env = dict(os.environ, LC_ALL="C")
    usable = [(suffix, owner) for suffix, (owner, install) in _PACKAGES.items()
              if shutil.which(install[0])]
    for suffix, owner in usable:
        try:
            if subprocess.run([*owner, os.path.abspath(config.__file__)], env=env,
                              capture_output=True, timeout=10).returncode == 0:
                return suffix
        except (OSError, subprocess.SubprocessError):
            continue
    return usable[0][0] if usable else None


def _parse_version(tag):
    """'v1.2.3' / '1.2.3' -> (1, 2, 3) for comparison; non-numeric parts -> 0."""
    nums = re.findall(r"\d+", tag or "")
    return tuple(int(n) for n in nums[:3]) + (0,) * (3 - len(nums[:3]))


def is_newer(latest_tag, current=config.VERSION):
    return _parse_version(latest_tag) > _parse_version(current)


def check_latest():
    """Return a dict {version, tag, url, asset_url, supported, notes} for the
    latest release, or None on any failure. asset_url is None when the release
    has no package for this system (or not yet); supported is False when none
    could be installed from here anyway."""
    try:
        req = urllib.request.Request(_API, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"CosmicShot/{config.VERSION}",
        })
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=ctx) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    tag = data.get("tag_name") or ""
    suffix = package_type()
    asset_url = next((a.get("browser_download_url") for a in data.get("assets", [])
                      if suffix and a.get("name", "").endswith(suffix)), None)
    return {
        "tag": tag,
        "version": tag.lstrip("v"),
        "url": data.get("html_url"),
        "asset_url": asset_url,
        "supported": suffix is not None,
        "notes": data.get("body") or "",
    }


def available():
    """Return the release info dict if a newer version is published, else None."""
    info = check_latest()
    if info and info["tag"] and is_newer(info["tag"]):
        return info
    return None


def download(asset_url):
    """Download the package to a temp file; return its path or None."""
    suffix = next((x for x in _PACKAGES if (asset_url or "").endswith(x)), None)
    if not suffix:
        return None
    try:
        fd, path = tempfile.mkstemp(prefix="cosmicshot-", suffix=suffix)
        os.close(fd)
        req = urllib.request.Request(asset_url, headers={
            "User-Agent": f"CosmicShot/{config.VERSION}"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=60, context=ctx) as r, open(path, "wb") as f:
            f.write(r.read())
        return path
    except Exception:
        return None


def install(path):
    """Install the downloaded package with pkexec (prompts for the password),
    then delete the file.

    Returns (ok, message). Runs in the foreground; call from a worker thread for
    the UI. The package manager pulls in dependencies; the absolute path makes
    it a local install.
    """
    if not path or not os.path.exists(path):
        return False, "Update package not found."
    cmd = next((c for x, (_owner, c) in _PACKAGES.items() if path.endswith(x)), None)
    if not cmd or not shutil.which(cmd[0]):
        return False, "This package can't be installed on this system."
    try:
        res = subprocess.run(["pkexec", *cmd, path], capture_output=True, text=True)
    except FileNotFoundError:
        return False, "pkexec (PolicyKit) is not available on this system."
    except Exception as e:
        return False, str(e)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
    if res.returncode == 0:
        return True, None
    # pkexec uses 126/127 when the password dialog is dismissed/denied.
    if res.returncode in (126, 127):
        return False, "Authentication canceled."
    last = (res.stderr or "").strip().splitlines()
    return False, (last[-1] if last else f"{cmd[0]} failed.")


def relaunch():
    """Re-exec into the freshly installed version (briefing §8). Also restarts
    the long-lived panel tray so it picks up the new code."""
    import sys
    args = sys.argv[1:]
    if "tray" not in args:  # don't restart the tray if we ARE the tray
        try:
            # Detached session so it survives our os.execv below. The kill
            # pattern uses a [-]m regex so pkill matches the real tray
            # ("python3 -m cosmicshot tray") but NOT this restarter's own
            # command line — otherwise pkill kills the restarter before it can
            # spawn the new tray (the bug that left the tray on the old code).
            subprocess.Popen(
                ["sh", "-c",
                 "sleep 0.8; pkill -f '[-]m cosmicshot tray' 2>/dev/null; "
                 "exec cosmicshot tray"],
                start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
        except Exception:
            pass
    # current_exe equivalent: re-run this module with the same args + env
    # (PYTHONPATH from the launcher still points at the installed package).
    os.execv(sys.executable, [sys.executable, "-m", "cosmicshot"] + args)
