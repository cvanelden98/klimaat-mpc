"""Standalone test of the model core against a synthetic 'true' house.

Run from the repo root:  python tests/test_core.py
"""
from __future__ import annotations

import math
import random
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# appended (not prepended): the package has time.py/select.py platforms that must not shadow stdlib
sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components" / "klimaat_mpc"))

from core.learner import learn_step, offset_step, score_predictions  # noqa: E402
from core.optimizer import optimise  # noqa: E402
from core.pv import PVForecaster  # noqa: E402
from core.schedule import build_segments  # noqa: E402
from core.solar import irradiance  # noqa: E402
from core.thermal import RoomModel, simulate  # noqa: E402

random.seed(4)
LAT, LON = 52.1, 5.1
TZ = timezone(timedelta(hours=1))

TRUE = {
    "a": 0.06, "sE": 0.2, "sS": 1.6, "sW": 0.9, "c0": 0.15,
    "qh": [2.4, 0.05], "qc": [2.2, -0.03], "tau": 0.5,
    "db_h": 0.3, "db_c": 0.3, "db_auto": 1.5, "q_cv": 3.0,
}


def true_achieved(sp: float, tout: float) -> float:
    # setting 20 -> 21, setting 16 -> 18.5
    return sp + 1.0 - 0.375 * (sp - 20.0) - 0.03 * (tout - 7.0)


def weather(t: datetime) -> tuple[float, float]:
    d = (t - datetime(2026, 1, 1, tzinfo=TZ)).total_seconds() / 86400
    tout = 3.0 + 4.0 * math.sin(2 * math.pi * (d - 0.375)) + 3.0 * math.sin(d / 3.0)
    cloud = 50 + 45 * math.sin(d * 1.7)
    return tout, max(0.0, min(100.0, cloud))


def run() -> None:
    t_start = _time.time()
    model = RoomModel(nominal_kw=3.5)
    pv = PVForecaster(kwp=0.0)
    samples = []
    start = datetime(2026, 1, 5, 0, 0, tzinfo=TZ)
    T = 19.0
    st = "idle"
    days = 14
    steps = days * 288
    for i in range(steps):
        now = start + timedelta(minutes=5 * i)
        tout, cloud = weather(now)
        ghi, g3 = irradiance(LAT, LON, now, cloud)
        h = now.hour + now.minute / 60
        day = 7 <= h < 22.5
        # the user's current habit: 20 by day, 16 at night, auto mode
        sp = 20.0 if day else 16.0
        if i // 288 in (3, 8):
            sp = 22.0 if day else 18.0
        teff = true_achieved(sp, tout)
        sim = simulate(TRUE, T, [tout], [g3], [teff], ["auto"], [0], [None], dt=5 / 60, init_state=st)
        act = sim["airco"][0]
        if act > 0:
            st, action = "heat", "heating"
        elif act < 0:
            st, action = "cool", "cooling"
        else:
            st, action = "idle", "idle"
        T = sim["T_end"] + random.gauss(0, 0.01)
        meas = round(T + random.gauss(0, 0.03), 1)
        pv_kw = max(0.0, 4.2 * ghi / 1000 * (0.9 if h < 12 else 0.75) + random.gauss(0, 0.05))
        samples.append({"t": now.timestamp(), "T": meas, "To": round(tout, 1), "g": g3, "ghi": ghi,
                        "sp": sp, "mode": "auto", "act": action, "cv": 0, "pw": None, "win": 0})
        samples = samples[-400:]
        learn_step(model, samples)
        if i % 3 == 0:
            offset_step(model, samples)
        pv.learn(now.hour, ghi, pv_kw)

    p = model.params()
    print("learned passive a=%.3f (true 0.06) sE=%.2f sS=%.2f sW=%.2f c0=%.2f" % (p["a"], p["sE"], p["sS"], p["sW"], p["c0"]))
    print("capacity heat q0=%.2f q1=%.3f (true 2.4, 0.05)  tau=%.2f (true 0.5)" % (p["qh"][0], p["qh"][1], p["tau"]))
    print("offset heat:", [round(v, 3) for v in p["offset"]["heat"]], "samples", model.offset.count("heat"))
    for spx in (16, 18, 20, 22):
        print("   set %d -> learned %.2f true %.2f" % (spx, model.offset.achieved(spx, 5.0, "heat"), true_achieved(spx, 5.0)))
    sp_for_21 = model.offset.setpoint_for(21.0, 5.0, "heat")
    print("   setpoint for 21.0 room: %.2f (true achieved %.2f)" % (sp_for_21, true_achieved(sp_for_21, 5.0)))
    print("balance point for 21C:", model.balance_point(21.0))
    print("pv k noon:", round(pv.k[12].value, 2), "samples", pv.samples)

    # ---------------------------------------------------------------- MPC
    now = start + timedelta(days=days, hours=4)  # 04:00 -> next day period starts 07:00
    n = 120
    rs = {"day_temp": 21.0, "night_temp": 18.0, "cool_max": 26.0}
    gs = {}
    segs = build_segments(now, n, 900, rs, gs, True, 0, None, None)
    print("segments:", [(s["key"], s["kind"], s["start"], s["end"]) for s in segs])
    tout, g3, surplus, price = [], [], [], []
    for k in range(n):
        tk = now + timedelta(minutes=15 * k)
        to, cl = weather(tk)
        ghi, g = irradiance(LAT, LON, tk, cl)
        tout.append(to)
        g3.append(g)
        surplus.append(max(0.0, pv.forecast(tk.hour, ghi, k / 4) - 0.4))
        price.append(0.22 + 0.10 * (1 if 17 <= tk.hour < 21 else 0) - 0.05 * (1 if 1 <= tk.hour < 6 else 0))
    prob = {
        "n": n, "dt": 0.25, "t0": now.timestamp(), "step_s": 900, "T0": T,
        "tout": tout, "g3": g3, "surplus": surplus, "price": price,
        "feed_in": 0.05, "gas_price": 1.4, "cv_eff": 0.95,
        "segments": segs, "locked": None, "room_mode": "auto", "setback_mode": "auto",
        "has_airco": True, "has_cv": True, "cv_strategy": "assist", "cv_primary_below": -10.0,
        "preheat_max_steps": 12, "coast_max_steps": 4, "max_changes": 8,
        "switch_penalty": 0.10, "comfort_weight": 2.0, "comfort_tol": 0.3,
        "solar_boost": True, "max_boost": 1.0, "params": model.params(),
        "init_state": "idle", "baseline": {"teff": model.offset.achieved(16.0, tout[0], "heat"), "mode": "auto"},
    }
    t1 = _time.time()
    res = optimise(prob)
    print("optimiser: %d evaluations in %.2fs" % (res["evals"], _time.time() - t1))
    for e in res["events"][:10]:
        ts = datetime.fromtimestamp(e["ts"], TZ).strftime("%a %H:%M")
        print("  %s  room->%s mode=%s airco_sp=%s  (%s)" % (
            ts, e["teff"], e["mode"], None if e["sp"] is None else round(e["sp"] * 2) / 2, e["reason"]))
    print("cost plan:", res["cost"])
    print("cost naive:", res["naive_cost"])
    # predicted temperature at 07:00
    k7 = 12
    print("predicted T at 07:00: %.2f (target 21)" % res["T"][k7])
    # true house response to the plan's setpoints (closed loop with the true model)
    Ttrue = T
    st = "idle"
    worst = 0.0
    for k in range(96):
        ev = [e for e in res["events"] if e["idx"] <= k][-1]
        sp = None if ev["sp"] is None else round(ev["sp"] * 2) / 2
        te = None if sp is None else true_achieved(sp, tout[k])
        sim = simulate(TRUE, Ttrue, [tout[k]], [g3[k]], [te], [ev["mode"]], [0], [None], dt=0.25, init_state=st)
        a = sim["airco"][0]
        st = "heat" if a > 0 else ("cool" if a < 0 else "idle")
        worst = max(worst, abs(sim["T_end"] - res["T"][k + 1]))
        Ttrue = sim["T_end"]
        if k in (12, 24, 48):
            print("  +%2dh true %.2f predicted %.2f" % (k // 4, Ttrue, res["T"][k + 1]))
    print("max |true - predicted| over 24h: %.2f K" % worst)
    pend = [{"ts": now.timestamp() - 10, "T": 20.0, "h": "1h"}]
    score_predictions(model, pend, now.timestamp(), 20.3)
    print("total runtime %.1fs" % (_time.time() - t_start))
    assert abs(p["a"] - 0.06) < 0.03, "heat loss not learned"
    assert abs(model.offset.achieved(16, 5.0, "heat") - true_achieved(16, 5.0)) < 0.6, "offset 16 not learned"
    assert abs(model.offset.achieved(20, 5.0, "heat") - true_achieved(20, 5.0)) < 0.6, "offset 20 not learned"
    assert worst < 1.5, "prediction too far off"

    # regression: an override must win over a locked (already running) day segment
    noon = now + timedelta(hours=10)  # 14:00, inside the day period
    ovr = {"target": 23.0, "start": noon.timestamp(), "until": noon.timestamp() + 3600}
    segs_o = build_segments(noon, n, 900, rs, gs, True, 0, None, ovr)
    occ_key = next(s["key"] for s in segs_o if s["key"].startswith("occ:"))
    prob_o = dict(prob, t0=noon.timestamp(), segments=segs_o,
                  locked={"key": occ_key, "teff": 21.0, "mode": "auto", "boost_delta": 0.0})
    res_o = optimise(prob_o)
    first = res_o["events"][0]
    print("override first event:", first["key"], first["teff"])
    assert first["key"].startswith("ovr:") and abs(first["teff"] - 23.0) < 0.01, "override ignored when locked"

    # regression: a cool-only room never "cools to the night temperature" (winter night/away -> up to cool_max)
    res_c = optimise(dict(prob, room_mode="cool", has_cv=False))
    sb_ev = [e for e in res_c["events"] if e["key"].startswith("sb:") and e["sp"] is not None]
    print("cool room setback events:", [(e["key"], e["teff"], e["mode"]) for e in sb_ev])
    assert all(e["teff"] >= 21.5 and e["mode"] == "cool" for e in sb_ev), "cool room cools to night temp"
    # winter: a cool-only room keeps the airco off
    print("cool room winter events:", [(e["key"].split(":")[0], e["mode"]) for e in res_c["events"]])
    assert all(e["mode"] == "off" for e in res_c["events"]), "cool room runs the airco in winter"
    # summer: it does cool during the comfort period
    res_s = optimise(dict(prob, room_mode="cool", has_cv=False, tout=[27.0] * n, T0=26.0))
    print("cool room summer events:", [(e["key"].split(":")[0], e["teff"], e["mode"]) for e in res_s["events"]])
    assert any(e["mode"] == "cool" and e["teff"] <= 21.5 for e in res_s["events"]), "cool room never cools in summer"

    # vacation with a return date: vacation segment, then the normal schedule; warm up in time
    ret = now + timedelta(hours=10)  # 04:00 + 10 h = 14:00, inside the day period
    vgs = {"vacation_temp": 15.0}
    segs_v = build_segments(now, n, 900, rs, vgs, False, 0, now.timestamp() - 86400, None, ret.timestamp())
    print("vacation segments:", [(s["key"].split(":")[0], s["kind"], s["start"], s["end"]) for s in segs_v])
    assert segs_v[0]["kind"] == "vacation" and segs_v[0]["end"] == 40 and segs_v[1]["kind"] == "occupied"
    res_v = optimise(dict(prob, segments=segs_v, T0=15.5))
    pre = [e for e in res_v["events"] if e["idx"] < 40 and e["teff"] is not None and e["teff"] >= 20]
    print("vacation home-coming:", [(e["idx"], e["teff"], e["mode"], e["reason"]) for e in res_v["events"]])
    assert pre, "no pre-heat before returning from vacation"
    # summer vacation: never cool (unless enabled)
    hot = dict(prob, tout=[30.0] * n, T0=27.0, segments=build_segments(now, n, 900, rs, vgs, False, 0, now.timestamp(), None))
    res_h = optimise(hot)
    print("summer vacation events:", [(e["idx"], e["teff"], e["mode"]) for e in res_h["events"]])
    assert all(e["mode"] != "cool" and e["mode"] != "auto" for e in res_h["events"]), "cools during vacation"
    # auto room: the airco only ever gets heat or cool, never its own "auto"
    assert all(e["mode"] in ("heat", "cool", "off") for e in res["events"]), "airco set to auto"
    rs_a = dict(rs, day_cool=23.0)
    segs_a = build_segments(now, n, 900, rs_a, gs, True, 0, None, None)
    occ_a = [s for s in segs_a if s["kind"] == "occupied"]
    assert occ_a and all(s["low"] == 21.0 and s["high"] == 23.0 for s in occ_a), "day range not 21-23"
    # winter: heat to the lower limit
    res_w = optimise(dict(prob, segments=segs_a, tout=[3.0] * n, T0=20.5))
    print("auto room winter events:", [(e["key"].split(":")[0], e["teff"], e["mode"]) for e in res_w["events"]])
    assert all(e["mode"] in ("heat", "off") for e in res_w["events"]), "auto room cools in winter"
    # hot day: cool, but only to the upper limit (not to the day temperature)
    res_hs = optimise(dict(prob, segments=segs_a, tout=[30.0] * n, T0=25.0, has_cv=False))
    print("auto room summer events:", [(e["key"].split(":")[0], e["teff"], e["mode"]) for e in res_hs["events"]])
    occ_ev = [e for e in res_hs["events"] if e["key"].startswith("occ")]
    assert occ_ev and all(e["mode"] == "cool" and 22.5 <= e["teff"] <= 23.0 for e in occ_ev), "auto room must cool to the upper limit"
    # override with a range ("houd tussen 20 en 24")
    ovr = {"target": 20.0, "high": 24.0, "start": now.timestamp(), "until": now.timestamp() + 3600}
    so = build_segments(now, n, 900, rs_a, gs, True, 0, None, ovr)
    assert so[0]["key"].startswith("ovr") and so[0]["low"] == 20.0 and so[0]["high"] == 24.0, "override range"
    # hot day: the cooling limit follows the outdoor temperature (max 26), mild day unchanged
    from core.schedule import adapt_cooling
    for tmax, want in ((22.0, 23.0), (27.0, 23.5), (30.0, 25.0), (36.0, 26.0)):
        sg = build_segments(now, n, 900, rs_a, gs, True, 0, None, None)
        adapt_cooling(sg, [tmax] * n, rs_a)
        hs = {x["high"] for x in sg if x["kind"] == "occupied"}
        print(f"buiten max {tmax}: koelgrens {sorted(hs)}")
        assert hs == {want}, (tmax, hs)
    sg = build_segments(now, n, 900, rs_a, gs, True, 0, None, ovr)
    adapt_cooling(sg, [36.0] * n, rs_a)
    assert sg[0]["high"] == 24.0, "override range must not be changed"
    res_hot = optimise(dict(prob, segments=sg, tout=[33.0] * n, T0=27.0, has_cv=False))
    print("auto room 33 °C events:", [(e["key"].split(":")[0], e["teff"], e["mode"]) for e in res_hot["events"]][:4])

    # Constant draaien: 0.5 K ladder and the fine control decision
    from core.steady import build_ladder, steady_decide
    lad = build_ladder("low", ["auto", "low", "medium", "high"], 3.0, 0.5)
    assert lad[0] == ("low", 1.0) and ("low", 2.5) in lad and lad[-1] == ("medium", 3.0), lad
    assert all(d >= 1.0 for _, d in lad), "setpoint never below target+1 (airco would switch off)"
    assert len(build_ladder("low", ["low", "medium"], 3.0, 1.0)) < len(lad), "1 K airco: coarser ladder"
    t0 = 1_000_000.0

    def smp(T0, slope_kh, n=10):
        return [{"t": t0 - (n - 1 - j) * 300, "T": T0 + slope_kh * (j - (n - 1)) * 300 / 3600} for j in range(n)]

    st = {"last_adj": t0 - 7200, "out_since": t0 - 900}
    assert steady_decide(smp(20.05, 0.0), t0, 20.0, dict(st), 5, 12)[0] == "hold", "on target -> hold"
    a, ni, dev, exp = steady_decide(smp(20.3, 0.4), t0, 20.0, dict(st), 5, 12)
    assert a == "adjust" and ni < 5, (a, ni, dev, exp)
    a, ni, _, _ = steady_decide(smp(19.7, -0.3), t0, 20.0, dict(st), 5, 12)
    assert a == "adjust" and ni > 5, (a, ni)
    # too soon after the previous change: wait (fewer beeps)
    assert steady_decide(smp(20.3, 0.4), t0, 20.0, dict(st, last_adj=t0 - 900), 5, 12)[0] == "hold"
    # just outside the band for a moment: wait 10 min first
    assert steady_decide(smp(20.3, 0.4), t0, 20.0, dict(st, out_since=None), 5, 12)[0] == "hold"
    # turning back: one small step only
    a, ni, _, _ = steady_decide(smp(19.6, -0.4), t0, 20.0, dict(st, last_dir=-1), 5, 12)
    assert a == "adjust" and ni == 6, (a, ni)

    # airco without action/power info on heat at a low setpoint, room clearly warmer: free-floating
    m2 = RoomModel()
    base = 1_700_000_000
    def night(T0, sp):
        return [{"t": base + k * 300, "T": T0 - 0.05 * k, "To": 3.0, "g": (0, 0, 0), "sp": sp, "mode": "heat",
                 "act": None, "cv": 0, "pw": None, "win": 0} for k in range(12)]
    off = m2.offset.achieved(17.5, 3.0, "heat")
    info = learn_step(m2, night(off + 2.0, 17.5))
    assert "passief" in info["learned"] and info.get("idle_by") == "offset", info
    n_before = m2.passive.count
    info = learn_step(m2, night(off + 0.3, 17.5))
    assert "passief" not in info["learned"] and m2.passive.count == n_before, info

    # quiet night fan: learned as a separate shift, the auto-fan model stays as it was
    from core.offset import OffsetLearner, setpoint_from_params
    ol = OffsetLearner()
    for _ in range(60):
        ol.add_sample(20.0, 7.0, 21.0, "heat")
    th = list(ol.models["heat"].theta)
    for _ in range(20):
        ol.add_sample(17.5, 7.0, ol.achieved(17.5, 7.0, "heat") - 0.8, "heat", quiet=True)
    assert ol.models["heat"].theta == th, "quiet samples must not touch the auto-fan model"
    assert -0.8 < ol.quiet_shift("heat") < -0.6, ol.quiet_shift("heat")
    sp_q = ol.setpoint_for(18.0, 7.0, "heat", quiet=True)
    assert abs(ol.achieved(sp_q, 7.0, "heat", quiet=True) - 18.0) < 0.05
    assert abs(setpoint_from_params(ol.params(), 18.0, 7.0, "heat", ol.quiet_shift("heat")) - sp_q) < 1e-6
    ol2 = OffsetLearner()
    ol2.load(ol.to_dict())
    assert abs(ol2.quiet_shift("heat") - ol.quiet_shift("heat")) < 1e-9

    # night level and pre-heat are searched together: with a cold night the plan must not get
    # stuck on a warm night level (seen 2026-12-08: 19 °C held while the night temperature was 17)
    prm = {"a": 0.0798, "sE": 0.4, "sS": 0.769, "sW": 0.387, "c0": 0.043, "qh": [2, 0.04], "qc": [2, -0.03],
           "tau": 0.6, "db_h": 0.4, "db_c": 0.4, "db_auto": 1.2, "q_cv": 2.5, "c_eff": 1.75, "elec_scale": 1,
           "offset": {"heat": [0.9, -0.2, 0.1], "cool": [0, 0, 0]}, "offset_quiet": {"heat": 0.0, "cool": 0.0}}
    def sg(key, kind, s, e):
        if kind == "occupied":
            return {"key": key, "kind": kind, "start": s, "end": e, "target": 20.0, "low": 20.0, "high": 23.0, "day": 20.0}
        return {"key": key, "kind": kind, "start": s, "end": e, "target": 17.0, "low": 17.0, "high": 26.0, "day": 20.0}
    nn = 120
    pb = {"n": nn, "dt": 0.25, "t0": 0, "step_s": 900, "T0": 20.0, "tout": [6.0] * nn, "g3": [[0, 0, 0]] * nn,
          "surplus": [0.0] * nn, "price": [0.31] * nn, "feed_in": 0.31, "gas_price": 1.66, "cv_eff": 0.95,
          "segments": [sg("sb", "setback", 0, 48), sg("occ", "occupied", 48, 96), sg("sb2", "setback", 96, 120)],
          "locked": None, "fixed_boost": None, "room_mode": "auto", "setback_mode": "optimal",
          "has_airco": True, "has_cv": False, "cv_strategy": "assist", "cv_primary_below": -10,
          "preheat_max_steps": 12, "coast_max_steps": 4, "max_changes": 8, "switch_penalty": 0.1,
          "comfort_weight": 2.0, "comfort_tol": 0.3, "solar_boost": False, "max_boost": 1.0,
          "params": prm, "init_state": "idle", "init_cv": False, "baseline": None}
    res = optimise(pb)
    night_lvl = res["events"][0]["teff"]
    assert night_lvl <= 18.0, res["events"]
    assert any(e["reason"] == "voorverwarmen" for e in res["events"]), res["events"]
    # quiet night fan: a higher airco setting for the same night level, day setting unchanged
    pb_q = dict(pb, night_quiet=True, params=dict(prm, offset_quiet={"heat": -0.8, "cool": 0.0}))
    res_q = optimise(pb_q)
    e0, eq = res["events"][0], res_q["events"][0]
    assert eq["teff"] == e0["teff"] and abs(eq["sp"] - e0["sp"] - 0.8 / 0.8) < 0.05, (e0, eq)
    day0 = next(e for e in res["events"] if e["kind"] == "occupied")
    dayq = next(e for e in res_q["events"] if e["kind"] == "occupied")
    assert abs(day0["sp"] - dayq["sp"]) < 1e-6
    # learned COP: learned per fan class/band, used by the planner only with use_cop
    from core.cop import CopLearner, cop_lookup
    cl = CopLearner()
    for _ in range(10):
        cl.add("laag", 3.0, 2.0, 0.5)
        cl.add("auto", 3.0, 2.0, 0.8)
    assert abs(cl.cop("laag", 2.0) - 4.0) < 1e-9 and abs(cl.cop("auto", 2.0) - 2.5) < 1e-9
    assert cl.cop("laag", 20.0) is None
    cl2 = CopLearner()
    cl2.load(cl.to_dict())
    assert cl2.table() == cl.table() and cop_lookup(cl.table(), "laag", 5.0) is not None
    tab = {"laag": {"0": 8.0}, "auto": {"0": 8.0}}

    r_on = optimise(dict(pb, use_cop=True, params=dict(prm, cop_table=tab)))
    r_off = optimise(dict(pb, use_cop=False, params=dict(prm, cop_table=tab)))
    k_on, k_off = r_on["cost"]["kwh"], r_off["cost"]["kwh"]
    print("cop kwh on/off:", k_on, k_off)
    assert k_off > 0 and k_on < k_off * 0.6, (k_on, k_off)  # COP 8 instead of ±3: far less electricity
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    run()
