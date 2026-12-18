"""Turns schedule settings + presence/vacation/override into MPC segments (pure python)."""
from __future__ import annotations

import math
from datetime import datetime, time, timedelta
from typing import Any


def parse_time(v: Any, default: str) -> time:
    if isinstance(v, time):
        return v
    s = str(v or default)
    try:
        parts = [int(x) for x in s.split(":")[:2]]
        return time(parts[0] % 24, parts[1] % 60)
    except (ValueError, IndexError):
        h, m = default.split(":")
        return time(int(h), int(m))


def occupied_intervals(now: datetime, hours: float, rs: dict[str, Any]) -> list[tuple[datetime, datetime]]:
    """Day-periods (local time) overlapping [now - 1 day, now + hours].

    With `evening_weekend` (default on) the evening follows the next day: Friday evening uses the
    weekend end time (later to bed), Sunday evening the weekday one (work on Monday). Mornings
    follow the day itself. A period that runs over midnight (e.g. a cooled bedroom 22:30-07:00)
    belongs to its evening.
    """
    out = []
    start_date = (now - timedelta(days=1)).date()
    days = int(hours // 24) + 3
    shift = rs.get("evening_weekend", True)

    def times(weekend: bool) -> tuple[time, time]:
        return (parse_time(rs.get("weekend_start" if weekend else "weekday_start"), "08:00" if weekend else "07:00"),
                parse_time(rs.get("weekend_end" if weekend else "weekday_end"), "23:00" if weekend else "22:30"))

    for d in range(days):
        date = start_date + timedelta(days=d)
        wd = date.weekday()
        morning = wd >= 5
        evening = wd in (4, 5) if shift else morning
        s, _ = times(morning)
        _, e = times(evening)
        if e <= s:
            # over midnight: the whole period follows the evening it starts in
            s, e = times(evening)
        sd = datetime.combine(date, s, tzinfo=now.tzinfo)
        ed = datetime.combine(date, e, tzinfo=now.tzinfo)
        if ed <= sd:
            ed += timedelta(days=1)
        out.append((sd, ed))
    return out


def adapt_cooling(segs: list[dict[str, Any]], tout: list[float], rs: dict[str, Any]) -> None:
    """Hot day -> warmer cooling limit (cooling to 23 °C when it is 34 °C outside is not pleasant).

    The upper limit of a day segment rises `cool_adapt_slope` K per K that the warmest outdoor
    temperature during that segment exceeds `cool_adapt_start`, up to `cool_adapt_max`. A room on
    "Koelen" (cooling only) gets the same rise on its target. Overrides are left alone.
    """
    if not rs.get("cool_adaptive", True) or not tout:
        return
    start = float(rs.get("cool_adapt_start", 26.0))
    slope = float(rs.get("cool_adapt_slope", 0.5))
    cap = float(rs.get("cool_adapt_max", 26.0))
    for sg in segs:
        if sg["kind"] != "occupied" or str(sg["key"]).startswith("ovr"):
            continue
        w = [t for t in tout[sg["start"]:max(sg["start"] + 1, sg["end"])] if t is not None]
        if not w:
            continue
        rise = max(0.0, slope * (max(w) - start))
        if rise <= 0:
            continue
        rise = round(rise * 2) / 2
        sg["high"] = max(sg["high"], min(sg["high"] + rise, cap))
        if rs.get("room_mode") == "cool":
            sg["target"] = max(sg["target"], min(sg["target"] + rise, cap))
            sg["low"] = sg["target"]
        sg["cool_adapt"] = rise


def build_segments(
    now: datetime,
    n: int,
    step_s: int,
    rs: dict[str, Any],
    gs: dict[str, Any],
    home: bool,
    away_since: float,
    vacation_since: float | None,
    override: dict[str, Any] | None,
    vacation_until: float | None = None,
    away_return: float | None = None,
) -> list[dict[str, Any]]:
    """Return reference segments (index based, relative to now).

    With `vacation_until` inside the horizon the vacation segment ends there and the normal
    schedule follows (as if home), so the planner can pre-heat/pre-cool for the home-coming.
    """
    t0 = now.timestamp()
    horizon_s = n * step_s

    def idx(ts: float) -> int:
        return int(math.ceil((ts - t0) / step_s - 1e-9))

    day = float(rs.get("day_temp", 21.0))
    night = float(rs.get("night_temp", 18.0))
    cool_max = float(rs.get("cool_max", 26.0))
    day_cool = max(day + 0.5, float(rs.get("day_cool", 23.0)))

    def occ(key: str, s: int, e: int, target: float, high: float | None = None, **extra) -> dict[str, Any]:
        # high = upper comfort limit ("houd tussen target en high"); an auto room only cools above it
        hi = max(target + 0.5, float(high if high is not None else day_cool))
        d = {"key": key, "kind": "occupied", "start": s, "end": e, "target": target,
             "low": target, "high": hi, "day": target}
        d.update(extra)
        return d

    def sb(key: str, s: int, e: int, **extra) -> dict[str, Any]:
        d = {"key": key, "kind": "setback", "start": s, "end": e, "target": night,
             "low": night, "high": cool_max, "day": day, "day_high": day_cool}
        d.update(extra)
        return d

    segs: list[dict[str, Any]] = []
    sched_from = 0
    if vacation_since is not None:
        vt = float(gs.get("vacation_temp", 15.0))
        # no cooling during vacation unless explicitly enabled (99 = never)
        vc = float(gs.get("vacation_cool_max", 30.0)) if gs.get("vacation_cool") else 99.0
        end = n if not vacation_until else min(n, max(0, idx(vacation_until)))
        if end > 0:
            segs.append({"key": f"vac:{int(vacation_since)}", "kind": "vacation", "start": 0, "end": end,
                         "target": vt, "low": vt, "high": vc, "day": vt, "label": "vakantie"})
        if end >= n:
            return segs
        sched_from = end
        home = True  # coming back: plan the normal schedule from the return moment
        override = None
    if override and override.get("until", 0) > t0:
        end = min(n, max(1, idx(override["until"])))
        segs.append(occ(f"ovr:{int(override['start'])}", 0, end, float(override["target"]),
                        override.get("high"), no_shift=True, label="handmatige override"))
        sched_from = end
        if sched_from >= n:
            return segs

    expected = False
    if not home:
        ret = min(n, max(sched_from, idx(away_return))) if away_return else n
        if ret > sched_from:
            segs.append(sb(f"away:{int(away_since)}", sched_from, ret, label="afwezig"))
        if ret >= n:
            return segs
        # expected home-coming (learned): plan the normal schedule from then on, but only as an
        # expectation (no early start on grid power, lower comfort weight) -> solar buffer
        sched_from = ret
        expected = True

    # schedule: alternate setback / occupied
    ivs = occupied_intervals(now, horizon_s / 3600.0, rs)
    bounds: list[tuple[float, str]] = []  # (ts, kind starting at ts)
    for sd, ed in ivs:
        bounds.append((sd.timestamp(), "occupied"))
        bounds.append((ed.timestamp(), "setback"))
    bounds.sort()
    # current kind = last boundary <= now (of the sched_from moment)
    ref_ts = t0 + sched_from * step_s
    cur_kind = "setback"
    cur_start = ref_ts - 86400
    for ts, kind in bounds:
        if ts <= ref_ts:
            cur_kind, cur_start = kind, ts
    pieces: list[tuple[float, str]] = [(cur_start, cur_kind)]
    for ts, kind in bounds:
        if ref_ts < ts < t0 + horizon_s + 6 * 3600:
            if kind != pieces[-1][1]:
                pieces.append((ts, kind))
    for i, (ts, kind) in enumerate(pieces):
        s = max(sched_from, idx(ts)) if i else sched_from
        e = idx(pieces[i + 1][0]) if i + 1 < len(pieces) else n + 24
        if e <= s and i + 1 < len(pieces):
            continue
        key = f"{'occ' if kind == 'occupied' else 'sb'}:{int(ts)}"
        # the segment the expected home-coming falls in: no early start on grid power and a lower
        # comfort weight (it is only an expectation); later segments are planned as usual
        extra = {}
        if expected and i == 0:
            extra = {"expected": True, "label": "verwachte thuiskomst"}
            if kind == "occupied":
                extra["no_shift"] = True
        if kind == "occupied":
            segs.append(occ(key, s, e, day, **extra))
        else:
            segs.append(sb(key, s, e, **extra))
    # segments starting beyond the horizon (but within pre-heat reach) are dropped by the planner
    return [s for s in segs if s["start"] < n]
