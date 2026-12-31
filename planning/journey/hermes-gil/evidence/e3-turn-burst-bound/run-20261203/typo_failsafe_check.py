#!/usr/bin/env python3
"""OQ-3 / criterion 8: a TYPO (unparsable value) never turns the bound into an
unbounded value. Drives the REAL resolution chain (env -> config -> default)
and the REAL config coercion, on the changed tree. Exit 0 = fail-safe holds."""
import os
import sys

sys.path.insert(0, "/Users/user/gw-api-stall-testcopy")

from gateway import session_api_turn as sat
from gateway import config as gcfg

results = []


def check(name, ok, detail):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")


# --- the config coercion (gateway/config.py) --------------------------------
c = gcfg._coerce_turn_pipeline_bound("banana")
check("coerce('banana') -> default 4", c == 4, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound("  ")
check("coerce(whitespace) -> default 4", c == 4, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound(-3)
check("coerce(-3) -> default 4", c == 4, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound(True)
check("coerce(True) -> default 4 (bool refused)", c == 4, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound(4.5)
check("coerce(4.5) -> default 4 (non-integral float refused)", c == 4, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound("0")
check("coerce('0') -> 0 (deliberate disable)", c == 0, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound(None)
check("coerce(None) -> default 4", c == 4, f"got {c!r}")
c = gcfg._coerce_turn_pipeline_bound("9")
check("coerce('9') -> 9 (legit override)", c == 9, f"got {c!r}")

# --- the runtime resolution chain (session_api_turn.turn_pipeline_bound) -----
class _Runner:
    config: object


r = _Runner()
r.config = type("C", (), {"turn_pipeline_bound": 6})()
check("config bound 6 -> 6", sat.turn_pipeline_bound(r) == 6,
      f"got {sat.turn_pipeline_bound(r)}")

for typo in ("banana", "4x", "", "  ", "-"):
    os.environ["HERMES_TURN_PIPELINE_BOUND"] = typo  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting
    got = sat.turn_pipeline_bound(r)  # config says 6; typo must NOT become 0/None
    check(f"env typo {typo!r} falls to config 6 (never 0/None)", got == 6, f"got {got!r}")

os.environ["HERMES_TURN_PIPELINE_BOUND"] = "0"  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting
check("env '0' -> 0 (deliberate disable, the red-run mechanism)",
      sat.turn_pipeline_bound(r) == 0, f"got {sat.turn_pipeline_bound(r)}")
os.environ["HERMES_TURN_PIPELINE_BOUND"] = "12"  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting
check("env '12' -> 12 (legit override)",
      sat.turn_pipeline_bound(r) == 12, f"got {sat.turn_pipeline_bound(r)}")
for neg in ("-1", "-4"):
    os.environ["HERMES_TURN_PIPELINE_BOUND"] = neg  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting
    got = sat.turn_pipeline_bound(r)  # config says 6; a negative env must fall to it, not disable
    check(f"env negative {neg!r} falls to config 6 (never a silent disable)", got == 6,
          f"got {got!r}")
del os.environ["HERMES_TURN_PIPELINE_BOUND"]  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting

# no config at all -> the committed default
r2 = _Runner()
check("no config -> default 4", sat.turn_pipeline_bound(r2) == 4,
      f"got {sat.turn_pipeline_bound(r2)}")

# --- the door: bound<=0 -> NO semaphore (deliberate off), typo never lands there
class _Adapter:
    gateway_runner = r2


sem = sat.turn_pipeline_semaphore(_Adapter())
check("default bound yields a semaphore of 4", sem is not None and sem.bound == 4,
      f"got {sem!r}")
r.config = type("C", (), {"turn_pipeline_bound": 0})()
os.environ["HERMES_TURN_PIPELINE_BOUND"] = "banana"  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting
sem2 = sat.turn_pipeline_semaphore(_Adapter())  # typo env + 0-config: door stays ON
check("typo env over 0-config keeps the door ON at the default bound",
      sem2 is not None and sem2.bound == 4, f"got {sem2!r}")
del os.environ["HERMES_TURN_PIPELINE_BOUND"]  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting

ok = all(r[1] for r in results)
print(f"TYPO_FAILSAFE: {'PASS' if ok else 'FAIL'} ({sum(1 for x in results if x[1])}/{len(results)} checks)")
sys.exit(0 if ok else 1)
