"""Estimate the airco's electric power from a whole-house meter (P1), pure python.

A P1 meter sees the whole house: airco + everything else. The airco part is
    airco = house - rest
where "rest" (standby, fridge, router ...) is learned:
  * per hour of the day, from minutes in which no airco is on and no known big consumer
    (dishwasher ...) runs;
  * at night also from the quiet moments in between: an airco that cycles drops back to
    (almost) nothing, so the lowest level of the last hour is the rest of the house.
Minutes with a known big consumer running are skipped. A jump far above what the airco can
draw (kettle, oven) is not counted as airco.

Quality of the estimate:
  "uit"     no airco on: 0 kW (and the rest of the house is learned)
  "goed"    night (23-07 h) with a learned rest level: used to learn the airco
  "redelijk" rest level measured within the last hour: used to learn the airco
  "grof"    daytime guess (other consumers unknown, or the typical rest level of the known hours
            for an hour never seen with the airco off): shown, not learned from
  None      no estimate (no meter, big consumer running, spike)
"""
from __future__ import annotations

from collections import deque
from typing import Any

NIGHT_HOURS = {23, 0, 1, 2, 3, 4, 5, 6}


def _median(v: list[float]) -> float:
    s = sorted(v)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class AircoPowerEstimator:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        d = data or {}
        self.base_h: list[float | None] = list(d.get("base_h") or [None] * 24)
        self.base_n: list[int] = list(d.get("base_n") or [0] * 24)
        self.recent: deque[tuple[float, float, bool, bool]] = deque(maxlen=75)  # 1-min readings
        self.last_off: tuple[float, float] | None = None  # (ts, rest kW) of the latest airco-off minutes
        self.est: float | None = None
        self.quality: str | None = None
        self.ref: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"base_h": [None if b is None else round(b, 4) for b in self.base_h], "base_n": self.base_n}

    def learned_hours(self) -> int:
        return sum(1 for n in self.base_n if n >= 3)

    def _learn_base(self, hour: int, value: float, alpha: float) -> None:
        b = self.base_h[hour]
        n = self.base_n[hour]
        if b is None:
            self.base_h[hour] = value
        else:
            a = max(alpha, 1.0 / (n + 1))
            self.base_h[hour] = b + a * (value - b)
        self.base_n[hour] = min(1000, n + 1)

    def update(self, ts: float, hour: int, house_kw: float | None, airco_on: bool, busy: bool,
               rated_kw: float) -> tuple[float | None, str | None]:
        """One reading per minute. Returns (airco kW, quality)."""
        if house_kw is None:
            self.est, self.quality, self.ref = None, None, None
            return None, None
        self.recent.append((ts, house_kw, airco_on, busy))
        pts = [p for p in self.recent if p[0] >= ts - 300]

        if busy:
            self.est, self.quality = None, None
            return None, None

        if not airco_on:
            quiet = [p[1] for p in pts if not p[2] and not p[3]]
            if len(quiet) >= 4:
                rest = _median(quiet)
                self._learn_base(hour, rest, 0.1)
                self.last_off = (ts, rest)
            self.est, self.quality, self.ref = 0.0, "uit", self.base_h[hour]
            return 0.0, "uit"

        # rest of the house: learned level for this hour, the latest off-period, and at night the
        # quiet moments of the last hour (3-min medians, so one odd reading does not count)
        cands: list[float] = []
        fresh = False
        if self.base_n[hour] >= 3 and self.base_h[hour] is not None:
            cands.append(self.base_h[hour])
        if self.last_off and ts - self.last_off[0] < 3600:
            cands.append(self.last_off[1])
            fresh = True
        hour_pts = [p for p in self.recent if p[0] >= ts - 3600 and not p[3]]
        night = hour in NIGHT_HOURS
        floor = None
        if len(hour_pts) >= 30:
            meds = [_median([q[1] for q in hour_pts[i:i + 3]]) for i in range(0, len(hour_pts) - 2)]
            # only when the airco clearly paused (cycled) in that hour; a continuously running
            # airco would make its own power look like the rest of the house
            if max(meds) - min(meds) > 0.2:
                floor = min(meds)
            if night and floor is not None:
                cands.append(floor)
        night_ref = False
        if night and self.base_n[hour] < 3 and not fresh:
            # nothing learned for this very hour yet: at night the rest of the house hardly
            # changes, so the other learned night hours are a good stand-in
            other = [b for h, b in enumerate(self.base_h)
                     if h in NIGHT_HOURS and b is not None and self.base_n[h] >= 3]
            if other:
                cands.append(_median(other))
                night_ref = True
        day_guess = False
        if not cands:
            # daytime hour never seen with the airco off (it runs all day): use the typical rest
            # level of the hours that are known. Shown as a rough estimate ("grof"), never learned
            # from, so a wrong guess cannot spoil the model.
            known = [b for h, b in enumerate(self.base_h) if b is not None and self.base_n[h] >= 3]
            if known:
                cands.append(_median(known))
                day_guess = True
        if not cands:
            self.est, self.quality, self.ref = None, None, None
            return None, None
        ref = min(cands)
        if night and floor is not None and floor <= ref + 0.01:
            # the airco paused in the last hour: that low level is the rest of the house
            self._learn_base(hour, floor, 0.05)
        # mean over the last 5 minutes (like the learner's samples); minutes far above what the
        # airco can draw are something else (kettle, oven) and are left out
        cap = 1.3 * max(0.3, rated_kw) + 0.2
        vals = [p[1] - ref for p in pts if p[1] - ref <= cap]
        if not vals or house_kw - ref > cap:
            self.est, self.quality, self.ref = None, None, ref
            return None, None
        raw = sum(vals) / len(vals)
        if raw < 0:
            # the house uses less than the assumed rest level: that level was too high
            if self.base_h[hour] is not None:
                self._learn_base(hour, house_kw, 0.2)
            raw = 0.0
        if night and (self.base_n[hour] >= 3 or fresh):
            q = "goed"
        elif fresh or night_ref:
            q = "redelijk"
        else:
            q = "grof"
        self.est, self.quality, self.ref = round(raw, 3), q, ref
        return self.est, q
