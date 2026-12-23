"""Self-test for cosmicshot/updates.py. No network, nothing is installed.
Run: PYTHONPATH=. python3 tests/updates_test.py"""
import io
import json
import os
import subprocess
import sys

from cosmicshot import config, updates as u

failed = 0


def check(ok, what):
    global failed
    failed += not ok
    print("ok  " if ok else "FAIL", what)


FILES = ["cosmicshot-9.0.0-1-any.pkg.tar.zst", "cosmicshot-9.0.0-1.noarch.rpm",
         "cosmicshot_9.0.0_all.deb"]


def system(tools, owner=None, ostree=False, files=FILES):
    """Pretend to run where `tools` exist and `owner` has our files."""
    ran = []

    def run(cmd, **_kw):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0 if cmd[0] in (owner, "pkexec") else 1, "", "")

    u.shutil.which = lambda t: f"/usr/bin/{t}" if t in tools else None
    u.subprocess.run = run
    u.os.path.exists = lambda p: ostree if p == "/run/ostree-booted" else real_exists(p)
    u.urllib.request.urlopen = lambda *_a, **_k: io.BytesIO(json.dumps({
        "tag_name": "v9.0.0", "html_url": "page", "assets": [
            {"name": f, "browser_download_url": f"https://x/{f}"} for f in files]}).encode())
    return ran


real_exists = os.path.exists
for name, tools, owner, want in (
        ("Debian", ["apt-get"], "dpkg", FILES[2]),
        ("Fedora", ["dnf"], "rpm", FILES[1]),
        ("Arch", ["pacman"], "pacman", FILES[0]),
        ("Arch with apt installed", ["apt-get", "pacman"], "pacman", FILES[0]),
        ("per-user install on Fedora", ["dnf"], None, FILES[1])):
    system(tools, owner)
    info = u.available()
    check(info["supported"] and info["asset_url"] == f"https://x/{want}", f"{name}: {want}")
for name, args in (("unknown system", ([],)), ("Fedora Atomic", (["dnf"], "rpm", True))):
    system(*args)
    info = u.available()
    check(not info["supported"] and not info["asset_url"] and info["url"] == "page",
          f"{name}: download page only")
system(["pacman"], "pacman", files=FILES[1:])
info = u.available()
check(info["supported"] and not info["asset_url"], "package not attached yet: supported, no file")
check(u.download(None) is None and u.download("https://x/notes.txt") is None,
      "nothing else is downloaded")

for tool, name in (("apt-get", FILES[2]), ("dnf", FILES[1]), ("pacman", FILES[0])):
    ran = system([tool])
    u.os.path.exists = lambda _p: True
    ok = u.install(f"/tmp/{name}")
    check(ok == (True, None) and ran[-1][:2] == ["pkexec", tool] and ran[-1][-1] == f"/tmp/{name}",
          f"installs with {tool}")
ran = system(["dnf"])
u.os.path.exists = lambda _p: True
check(not u.install(f"/tmp/{FILES[2]}")[0] and not ran, "a package for another system is refused")
check(config.VERSION != "9.0.0", "nothing installed")
sys.exit(f"{failed} FAILED" if failed else 0)
