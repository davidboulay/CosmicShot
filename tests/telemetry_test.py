"""Self-test for cosmicshot/telemetry.py. No network, throwaway home.
Run: PYTHONPATH=. python3 tests/telemetry_test.py"""
import json
import os
import subprocess
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="cosmicshot-telemetry-")
os.environ.update(HOME=TMP, XDG_CONFIG_HOME=f"{TMP}/config", XDG_STATE_HOME=f"{TMP}/state",
                  COSMICSHOT_GA_MEASUREMENT_ID="", COSMICSHOT_GA_API_SECRET="")
for var in ("COSMICSHOT_NO_TELEMETRY", "DO_NOT_TRACK"):
    os.environ.pop(var, None)

from cosmicshot import config, telemetry as t  # noqa: E402

failed = 0


def check(ok, what):
    global failed
    failed += not ok
    print("ok  " if ok else "FAIL", what)


def state(**changes):
    with t._state() as st:
        st.update(changes)
        return dict(st)


sent = []
t._post = lambda p: sent.append(p) or True

t.count("copies")
check(not t.report() and not t.PATH.exists() and not sent, "nothing happens without a property")
os.environ.update(COSMICSHOT_GA_MEASUREMENT_ID="G-TEST", COSMICSHOT_GA_API_SECRET="x")
check(t.enabled(), "on by default")

# every capture is its own process: counts made at the same time must add up
procs = [subprocess.Popen([sys.executable, "-c",
         "from cosmicshot import telemetry as t\nfor _ in range(20): t.count('copies')"])
         for _ in range(8)]
[p.wait() for p in procs]
t.count("nonsense"); t.count(None)
check(state().get("copies") == 160 and "nonsense" not in state(), "counters are safe across processes")

cfg = config.load()
cfg.update(save_dir="/SECRET/dir", upload_service="https://SECRET.example", shortcuts={"region": "Super+SECRET", "x": ""})
config.save(cfg)
shown = t.build_payload()
check(shown["client_id"].startswith("<") and "install_id" not in state(), "show makes no install id")
check(t.report() and sent[-1]["events"][0]["name"] == "cosmicshot_install", "first report: install")
p = sent[-1]; ev = p["events"][0]["params"]
check(ev["copies"] == 160 and state()["copies"] == 0, "counts are sent, then reset")
check(ev["shortcuts_set"] == 1 and "SECRET" not in json.dumps(p), "no folder, host or key in the report")
props = p["user_properties"]
check(len(props) <= 25 and len(ev) <= 25 and all(
    len(k) <= 24 and len(v["value"]) <= 36 for k, v in props.items()), "within the GA4 limits")
check(not t.report() and len(sent) == 1, "once a day")
state(last_report=0); t.report()
check(sent[-1]["events"][0]["name"] == "cosmicshot_active" and
      sent[-1]["client_id"] == p["client_id"], "next day: active, same id")
state(last_report=0, last_version="0.1"); t.report()
check(sent[-1]["events"][0]["name"] == "cosmicshot_update", "after an update: update")

t.count("saves"); state(last_report=0)
t._post = lambda p: False
check(not t.report() and state()["saves"] == 1, "a failed send keeps the counts and retries")
t._post = lambda p: (t.count("saves"), sent.append(p), True)[-1]
t.report()
check(state()["saves"] == 1, "a count made during the send is kept")

state(last_report=0)
t._post = lambda p: (t.set_enabled(False), True)[-1]
t.report()
check(not t.PATH.exists(), "turned off during a send: stays forgotten")
t._post = lambda p: sent.append(p) or True
n = len(sent); t.count("saves")
check(not t.report() and len(sent) == n and not t.PATH.exists(), "off: nothing counted or sent")
cfg = config.load(); cfg["usage_stats"] = True; config.save(cfg)
t.report()
check(sent[-1]["client_id"] != p["client_id"], "on again: a new id")
for var in ("COSMICSHOT_NO_TELEMETRY", "DO_NOT_TRACK"):
    os.environ[var] = "1"
    check(not t.enabled(), f"{var}=1 turns it off")
    del os.environ[var]
sys.exit(f"{failed} FAILED" if failed else 0)
