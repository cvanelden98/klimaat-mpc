"""Solar buffer while away: with an expected home-coming the planner stores surplus PV as heat
(spring) or cold (summer) before it, instead of feeding it back for a few cents.

Run from the repo root:  python tests/test_away_buffer.py
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components" / "klimaat_mpc"))

from core.optimizer import optimise  # noqa: E402
from core.presence import ArrivalLearner  # noqa: E402
from core.schedule import build_segments  # noqa: E402
from core.thermal import RoomModel  # noqa: E402

TZ = timezone(timedelta(hours=1))


def plan(now, home_ret, tout_f, pv_kw, feed, rs, mode="auto", solar=True, mb=1.0):
    n = 120
    away_since = (now - timedelta(hours=1)).timestamp()
    segs = build_segments(now, n, 900, rs, {}, False, away_since, None, None, None, home_ret)
    m = RoomModel(nominal_kw=3.5)
    p = m.params()
    p.update({"a": 0.06, "sE": 0.2, "sS": 0.4, "sW": 0.3, "c0": 0.15})
    tout, g3, surplus, price = [], [], [], []
    for k in range(n):
        t = now + timedelta(minutes=15 * k)
        h = t.hour + t.minute / 60
        tout.append(tout_f(h))
        sun = max(0.0, 1 - abs(h - 13) / 5)
        g3.append((0.1 * sun, 0.4 * sun, 0.2 * sun))
        surplus.append(pv_kw * sun)
        price.append(0.31)
    prob = {
        "n": n, "dt": 0.25, "t0": now.timestamp(), "step_s": 900, "T0": rs["night_temp"] + 0.3,
        "tout": tout, "g3": g3, "surplus": surplus, "price": price,
        "feed_in": feed, "gas_price": 1.66, "cv_eff": 0.95,
        "segments": segs, "locked": None, "room_mode": mode, "setback_mode": "optimal",
        "has_airco": True, "has_cv": False, "cv_strategy": "off", "cv_primary_below": -10.0,
        "preheat_max_steps": 12, "coast_max_steps": 4, "max_changes": 3,
        "switch_penalty": 0.10, "comfort_weight": 2.0, "comfort_tol": 0.3,
        "solar_boost": solar, "max_boost": mb, "params": p, "init_state": "idle",
        "baseline": {"teff": None, "mode": "off"},
    }
    return segs, optimise(prob)


def show(title, segs, res, now):
    print("--", title)
    print("   segments:", [(s["key"].split(":")[0], s["kind"], s["start"], s["end"], s.get("label", "")) for s in segs[:4]])
    for e in res["events"][:6]:
        ts = datetime.fromtimestamp(e["ts"], TZ).strftime("%H:%M")
        print(f"   {ts} room->{e['teff']} {e['mode']} sp={None if e['sp'] is None else round(e['sp'], 1)} ({e['reason']})")
    print("   boost:", res["boost"], " cost:", res["cost"]["total"])


def main() -> None:
    rs = {"day_temp": 20.0, "night_temp": 18.0, "cool_max": 26.0, "day_cool": 23.0, "room_mode": "auto",
          "weekday_start": "07:00", "weekday_end": "22:30", "weekend_start": "07:00", "weekend_end": "22:30"}
    now = datetime(2027, 4, 14, 9, 0, tzinfo=TZ)  # Wednesday, away since 08:00
    ret = (now.replace(hour=17, minute=30)).timestamp()
    spring = lambda h: 8 + 5 * max(0.0, 1 - abs(h - 15) / 7)  # noqa: E731

    segs, res = plan(now, ret, spring, 2.0, 0.025, rs)
    show("voorjaar, afwezig, thuis verwacht 17:30, terugleveren 2,5 ct", segs, res, now)
    assert any(s.get("label") == "verwachte thuiskomst" for s in segs)
    k_ret = int((ret - now.timestamp()) / 900)
    assert res["boost"] is not None and res["boost"]["start"] < k_ret, "solar buffer expected while away"
    assert res["T"][k_ret] >= 19.8, f"house should be (almost) warm at the home-coming: {res['T'][k_ret]}"
    buffered = res["T"][k_ret]

    # no sun: no heating on grid power for an expected home-coming (stays on the away level)
    segs, res0 = plan(now, ret, spring, 0.0, 0.025, rs)
    show("zelfde dag zonder zon", segs, res0, now)
    assert res0["boost"] is None
    assert max(res0["T"][:k_ret]) <= 18.7, max(res0["T"][:k_ret])

    # saldering (feed-in = buy price): buffering only costs extra -> none
    segs, res2 = plan(now, ret, spring, 2.0, 0.31, rs)
    show("zelfde dag met saldering (31 ct)", segs, res2, now)
    # feeding back is worth as much as using it: at most a short top-up just before coming home
    b1, b2 = res["boost"], res2["boost"]
    assert b2 is None or (b2["end"] - b2["start"]) < (b1["end"] - b1["start"]), (b1, b2)
    print(f"   kamer bij thuiskomst: {res2['T'][k_ret]:.1f} (met 2,5 ct: {buffered:.1f})")

    # no learned home-coming: as before, away until the horizon, no buffer
    segs, res3 = plan(now, None, spring, 2.0, 0.025, rs)
    show("geen verwachte thuiskomst", segs, res3, now)
    assert res3["boost"] is None
    assert all(e["teff"] is None or e["teff"] <= 18.5 for e in res3["events"]), res3["events"][:3]

    # summer: pre-cool with the sun before coming home
    summer = lambda h: 22 + 10 * max(0.0, 1 - abs(h - 15) / 6)  # noqa: E731
    now_s = datetime(2027, 7, 14, 9, 0, tzinfo=TZ)
    ret_s = now_s.replace(hour=17, minute=30).timestamp()
    rs_s = dict(rs, night_temp=18.0)
    segs, res4 = plan(now_s, ret_s, summer, 3.0, 0.025, rs_s)
    show("zomer, afwezig, thuis verwacht 17:30", segs, res4, now_s)
    ev_c = [e for e in res4["events"] if e["reason"] == "zon-voorkoelen"]
    print("   voorkoelen:", [(datetime.fromtimestamp(e["ts"], TZ).strftime("%H:%M"), e["teff"]) for e in ev_c])

    # bedroom, heat-only room never cools; cool-only never heats for a buffer
    segs, res5 = plan(now, ret, spring, 2.0, 0.025, dict(rs, room_mode="cool"), mode="cool")
    assert all(e["mode"] in ("off", "cool") for e in res5["events"]), res5["events"]
    assert not any(e["mode"] == "cool" for e in res5["events"][:6]), "cool-only room cooled in spring"

    # arrivals learner
    al = ArrivalLearner()
    for wk in range(4):
        d = datetime(2027, 3, 17, tzinfo=TZ) + timedelta(weeks=wk)  # Wednesdays
        dep = d.replace(hour=8, minute=0)
        arr = d.replace(hour=17, minute=20 + wk * 5)
        al.add(arr.timestamp(), arr.timestamp() - dep.timestamp())
    exp = al.expect(now, (now - timedelta(hours=1)).timestamp())
    print("-- verwachte thuiskomst woensdag:", exp)
    assert exp is not None and exp.hour == 17 and 25 <= exp.minute <= 35
    assert al.expect(now.replace(hour=18), now.timestamp() - 3600) is None  # later than usual: no guess
    al2 = ArrivalLearner(al.to_list())
    assert len(al2.arrivals) == 4
    print("AWAY BUFFER OK")


if __name__ == "__main__":
    main()
