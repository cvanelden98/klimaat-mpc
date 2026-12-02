"""Closed-loop test: MPC re-plans every 15 min, controller locks segments like manager.py does.

Checks: number of airco changes per day stays low, comfort is met at the start of the day,
and the model keeps learning while it controls.
"""
from __future__ import annotations

import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components" / "klimaat_mpc"))

from core.learner import learn_step, offset_step  # noqa: E402
from core.optimizer import optimise  # noqa: E402
from core.schedule import build_segments  # noqa: E402
from core.solar import irradiance  # noqa: E402
from core.thermal import RoomModel, simulate  # noqa: E402

random.seed(7)
LAT, LON = 52.1, 5.1
TZ = timezone(timedelta(hours=1))
TRUE = {"a": 0.06, "sE": 0.2, "sS": 1.6, "sW": 0.9, "c0": 0.15, "qh": [2.4, 0.05], "qc": [2.2, -0.03],
        "tau": 0.5, "db_h": 0.3, "db_c": 0.3, "db_auto": 1.5, "q_cv": 3.0}


def true_achieved(sp, tout):
    return sp + 1.0 - 0.375 * (sp - 20.0) - 0.03 * (tout - 7.0)


def weather(t):
    d = (t - datetime(2026, 1, 1, tzinfo=TZ)).total_seconds() / 86400
    return 1.0 + 4.0 * math.sin(2 * math.pi * (d - 0.375)) + 3.0 * math.sin(d / 3.0), 50 + 45 * math.sin(d * 1.7)


def run(days_learn=10, days_ctrl=4):
    model = RoomModel(3.5)
    samples = []
    T = 19.0
    st = "idle"
    start = datetime(2026, 1, 5, tzinfo=TZ)
    # phase 1: learn from the user's own habit (observe mode)
    for i in range(days_learn * 288):
        now = start + timedelta(minutes=5 * i)
        to, cl = weather(now)
        _, g3 = irradiance(LAT, LON, now, cl)
        h = now.hour + now.minute / 60
        sp = 20.0 if 7 <= h < 22.5 else 16.0
        sim = simulate(TRUE, T, [to], [g3], [true_achieved(sp, to)], ["auto"], [0], [None], dt=5 / 60, init_state=st)
        a = sim["airco"][0]
        st = "heat" if a > 0 else ("cool" if a < 0 else "idle")
        T = sim["T_end"]
        samples.append({"t": now.timestamp(), "T": round(T, 1), "To": round(to, 1), "g": g3, "sp": sp,
                        "mode": "auto", "act": {"heat": "heating", "cool": "cooling"}.get(st, "idle"), "cv": 0})
        samples = samples[-60:]
        learn_step(model, samples)
        if i % 3 == 0:
            offset_step(model, samples)

    # phase 2: MPC in control
    rs = {"day_temp": 21.0, "night_temp": 18.0, "cool_max": 26.0, "weekday_start": "07:00", "weekday_end": "22:30",
          "weekend_start": "08:00", "weekend_end": "23:00"}
    locked = None
    airco_sp, airco_mode = 16.0, "auto"
    changes = []
    plan = None
    cold_minutes_day = 0
    day_minutes = 0
    t_begin = start + timedelta(days=days_learn)
    worst_morning = 99.0
    for i in range(days_ctrl * 288):
        now = t_begin + timedelta(minutes=5 * i)
        ts = now.timestamp()
        if i % 3 == 0:
            tout, g3 = [], []
            for k in range(120):
                tk = now + timedelta(minutes=15 * k)
                to_k, cl_k = weather(tk)
                tout.append(to_k + random.gauss(0, 0.3))
                g3.append(irradiance(LAT, LON, tk, cl_k)[1])
            segs = build_segments(now, 120, 900, rs, {}, True, 0, None, None)
            prob = {"n": 120, "dt": 0.25, "t0": ts, "step_s": 900, "T0": T, "tout": tout, "g3": g3,
                    "surplus": [0.0] * 120, "price": [0.25] * 120, "feed_in": 0.05, "gas_price": 1.4, "cv_eff": 0.95,
                    "segments": segs,
                    "locked": ({"key": locked["key"], "teff": locked["teff"], "mode": locked["mode"], "boost_delta": 0.0}
                               if locked else None),
                    "room_mode": "auto", "setback_mode": "auto", "has_airco": True, "has_cv": False,
                    "cv_strategy": "off", "cv_primary_below": -10, "preheat_max_steps": 12, "coast_max_steps": 4,
                    "max_changes": 8, "switch_penalty": 0.1, "comfort_weight": 2.0, "comfort_tol": 0.3,
                    "solar_boost": False, "max_boost": 1.0, "params": model.params(), "init_state": st,
                    "baseline": {"teff": None, "mode": "off"}}
            plan = optimise(prob)
        due = [e for e in plan["events"] if e["ts"] <= ts + 30][-1]
        if locked is None or due["key"] != locked["key"]:
            locked = {"key": due["key"], "teff": due["base"], "mode": due["mode"]}
            new_sp = round(due["sp"] * 2) / 2 if due["sp"] is not None else None
            if new_sp != airco_sp or due["mode"] != airco_mode:
                changes.append((now.strftime("%a %H:%M"), new_sp, due["reason"]))
            airco_sp, airco_mode = new_sp, due["mode"]
            assert airco_mode != "auto", "airco set to its own auto mode"
        to, cl = weather(now)
        _, g3n = irradiance(LAT, LON, now, cl)
        te = None if airco_sp is None else true_achieved(airco_sp, to)
        sim = simulate(TRUE, T, [to], [g3n], [te], [airco_mode], [0], [None], dt=5 / 60, init_state=st)
        a = sim["airco"][0]
        st = "heat" if a > 0 else ("cool" if a < 0 else "idle")
        T = sim["T_end"]
        h = now.hour + now.minute / 60
        weekend = now.weekday() >= 5
        d_start, d_end = (8.0, 23.0) if weekend else (7.0, 22.5)
        if d_start <= h < d_end:
            day_minutes += 5
            if T < 20.6:
                cold_minutes_day += 5
        if abs(h - d_start) < 0.01:
            worst_morning = min(worst_morning, T)
            print("   start of day %s: %.2f" % (now.strftime("%a %H:%M"), T))
        samples.append({"t": ts, "T": round(T, 1), "To": round(to, 1), "g": g3n, "sp": airco_sp,
                        "mode": airco_mode, "act": {"heat": "heating", "cool": "cooling"}.get(st, "idle"), "cv": 0})
        samples = samples[-60:]
        learn_step(model, samples)
        if i % 3 == 0:
            offset_step(model, samples)
    print("airco changes during %d days: %d (%.1f per day)" % (days_ctrl, len(changes), len(changes) / days_ctrl))
    for c in changes:
        print("   ", c)
    print("coldest at 07:00: %.2f (target 21, must stay above 20.3)" % worst_morning)
    print("time below 20.6 during day: %.1f%%" % (100 * cold_minutes_day / max(1, day_minutes)))
    assert len(changes) / days_ctrl <= 4, "too many airco changes"
    assert worst_morning > 20.3, "pre-heat too late"
    print("CLOSED LOOP OK")


if __name__ == "__main__":
    run()
