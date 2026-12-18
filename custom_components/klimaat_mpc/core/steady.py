"""Memory for "Constant draaien": which airco setting kept the room on target, and when.

A setting is a step (0.5 K, or 1 K for airco's without half degrees) on a ladder from little
heat to much heat:
    (silent, target+1), (base fan, target+1) ... (base fan, target+D), then (next fan, target+D-2) ... (next fan, target+D),
    up to medium
where D = steady setpoint - target (e.g. 23 - 20 = 3). Every hour the room stays on target with a
setting, that setting is recorded together with the outdoor temperature and the sun. Next time the
memory proposes the step that worked in similar weather (nearest neighbours), or, for weather it
has not seen yet, interpolates/extrapolates with a straight line through what it knows.
"""
from __future__ import annotations

import math
import time
from typing import Any

FAN_ORDER = ["silent", "low", "medium", "high", "turbo"]
MIN_DSP = 1.0  # Constant draaien: setpoint at least this much above the target (airco keeps running)
# cooling: the airco's own sensor (high on the wall) reads warmer than the room, so it keeps cooling
# with its setting at the target itself: the gentlest cooling step may lie on the target
MIN_DSP_COOL = 0.0
MAX_FAN = "medium"  # Constant draaien never goes above medium (noise)
MAX_RECORDS = 300


def build_ladder(base_fan: str, available: list[str], d_max: float, step: float = 0.5,
                 min_dsp: float = None) -> list[tuple[str, float]]:
    """Steps (fan, setpoint offset vs target), from least to most heat, in airco steps (0.5 K)."""
    avail = [f for f in FAN_ORDER if f in [a.lower() for a in available]]
    if not avail:
        # airco not loaded yet (fan modes unknown, e.g. right after a restart): assume the usual set
        avail = ["silent", "low", "medium"]
    base = base_fan.lower() if base_fan.lower() in avail else ("low" if "low" in avail else avail[0])
    step = 1.0 if step >= 0.99 else 0.5
    d_max = max(1.0, round(float(d_max) / step) * step)

    def rng(a: float, b: float) -> list[float]:
        n = int(round((b - a) / step))
        return [round(a + i * step, 1) for i in range(n + 1)]

    # never below target + MIN_DSP: lower and an airco that already heats warmer than its setting
    # (common: +1..1.5 K) simply switches off, and the room then drops >1 K/h. Less heat comes from
    # a quieter fan instead.
    lo = min(MIN_DSP if min_dsp is None else min_dsp, d_max)
    ladder = []
    for f in avail[:avail.index(base)]:
        if f == "silent":
            ladder.append((f, lo))
    ladder += [(base, d) for d in rng(lo, d_max)]
    for f in avail[avail.index(base) + 1:]:
        if FAN_ORDER.index(f) > FAN_ORDER.index(MAX_FAN):
            break
        # a stronger fan with a somewhat lower setpoint still gives more heat than the base fan
        # flat out; the lower setpoint lets it hold the room without overshooting
        for d in rng(max(lo, d_max - 2.0), d_max):
            ladder.append((f, d))
    return ladder


# ---------------------------------------------------------------------------
# Fine control while "Constant draaien" runs
# ---------------------------------------------------------------------------
SETTLE_S = 2400      # after an adjustment the room needs ~40 min to show the effect
BAND = 0.25          # |expected deviation| within this: leave the airco alone
LOOKAHEAD_H = 0.75   # judge where the room will be in 45 min (deviation + trend)


def room_trend(samples: list[dict[str, Any]], now_ts: float) -> tuple[float, float, int] | None:
    """(mean of the last 15 min, slope K/h over the last 45 min, number of points)."""
    pts = [(x["t"], x["T"]) for x in samples if x.get("T") is not None and x["t"] >= now_ts - 2700]
    if len(pts) < 5:
        return None
    recent = [v for t, v in pts if t >= now_ts - 900] or [pts[-1][1]]
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    mv = sum(v for _, v in pts) / n
    sxx = sum((t - mt) ** 2 for t, _ in pts)
    slope = 0.0 if sxx <= 0 else 3600.0 * sum((t - mt) * (v - mv) for t, v in pts) / sxx
    return sum(recent) / len(recent), slope, n


def steady_decide(samples: list[dict[str, Any]], now_ts: float, target: float, st: dict[str, Any],
                  i: int, n_steps: int) -> tuple[str, int, float, float]:
    """Decide the next move of Constant draaien.

    Returns (action, new_index, deviation, expected deviation) with action
    "hold" | "adjust" | "stop_warm" | "stop_cold" | "stop_big".
    The setting is changed only when the room is expected to leave a ±0.25 K band within 45 min
    (deviation now + trend), for at least 10 minutes in a row, and never within 40 min of the
    previous change, so the airco beeps as little as possible. The size of the step follows the
    expected deviation (0.5 K per 0.25 K, at most 1.5 K at once), so a clearly wrong setting is
    fixed in one go instead of one small step per hour. Turning back after a step means the right
    setting lies between two airco steps: then the band widens a little to avoid hopping.
    """
    tr = room_trend(samples, now_ts)
    if tr is None:
        return "hold", i, 0.0, 0.0
    mean, slope, _ = tr
    dev = mean - target
    exp = dev + LOOKAHEAD_H * max(-2.0, min(2.0, slope))
    # a big disturbance (door open, frost, visitors, CV): normal control recovers faster
    if abs(dev) > 1.0:
        st.setdefault("big_since", now_ts)
        if now_ts - st["big_since"] >= 1200:
            return "stop_big", i, dev, exp
        return "hold", i, dev, exp
    st.pop("big_since", None)
    band = float(st.get("band") or BAND)
    # inside the band: nothing to do
    if abs(exp) <= band:
        st["out_since"] = None
        return "hold", i, dev, exp
    if st.get("out_since") is None:
        st["out_since"] = now_ts
    if now_ts - st["out_since"] < 600:
        return "hold", i, dev, exp
    if now_ts - st.get("last_adj", 0) < (1200 if abs(dev) > 0.6 else SETTLE_S):
        return "hold", i, dev, exp
    # one airco step (0.5 K) at a time; two only when the room itself is clearly off (not just its
    # trend: right after pre-heating the room still rises for a while and then levels out)
    steps = 2 if abs(dev) > 0.6 else 1
    direction = -1 if exp > 0 else 1
    if st.get("last_dir") == -direction:
        # turning back after the previous step: the right setting lies in between. Step back
        # gently and accept a slightly wider band from now on, otherwise the airco would keep
        # hopping between two settings (it only has 0.5 K steps)
        steps = 1
        st["band"] = min(0.4, band + 0.05)
    st["last_dir"] = direction
    new_i = i + direction * steps
    if new_i < 0:
        if i == 0:
            # least heat already: only give up when it is clearly too warm
            return ("stop_warm" if dev > 0.4 else "hold"), i, dev, exp
        new_i = 0
    if new_i >= n_steps:
        if i == n_steps - 1:
            return ("stop_cold" if dev < -0.4 else "hold"), i, dev, exp
        new_i = n_steps - 1
    return "adjust", new_i, dev, exp


def ladder_index(ladder: list[tuple[str, int]], fan: str, dsp: float) -> int:
    """Position of a (possibly old) setting on the current ladder; nearest step if not exact."""
    fan = fan.lower()
    for i, (f, d) in enumerate(ladder):
        if f == fan and abs(d - dsp) < 0.26:
            return i
    rank = FAN_ORDER.index(fan) if fan in FAN_ORDER else 1
    base_rank = FAN_ORDER.index(ladder[0][0])
    if rank > base_rank:
        # a higher fan than the base fan: above the base-fan part of the ladder
        higher = [i for i, (f, _) in enumerate(ladder) if FAN_ORDER.index(f) >= rank]
        return higher[0] if higher else len(ladder) - 1
    if rank < base_rank:
        return 0
    base_part = [i for i, (f, _) in enumerate(ladder) if f == ladder[0][0]]
    return min(base_part, key=lambda i: abs(ladder[i][1] - dsp))


class SteadyMemory:
    """sign +1 for heating, -1 for cooling (warmer outside never needs less cooling)."""

    def __init__(self, records: list[dict[str, Any]] | None = None, sign: int = 1) -> None:
        self.records: list[dict[str, Any]] = [dict(r) for r in (records or [])]
        self.sign = sign

    def to_list(self) -> list[dict[str, Any]]:
        return self.records

    def __len__(self) -> int:
        return len(self.records)

    @staticmethod
    def _key(To: float, ghi: float, fan: str, dsp: float) -> tuple:
        return (round(To), round(max(0.0, ghi) / 100), fan.lower(), round(dsp * 2) / 2)

    def _find(self, To: float, ghi: float, fan: str, dsp: float) -> dict[str, Any] | None:
        k = self._key(To, ghi, fan, dsp)
        for r in self.records:
            if self._key(r["To"], r["ghi"], r["fan"], r["dsp"]) == k:
                return r
        return None

    def record(self, To: float, ghi: float, fan: str, dsp: float, ts: float | None = None) -> None:
        """This setting kept the room on target for an hour in this weather."""
        ts = ts or time.time()
        r = self._find(To, ghi, fan, dsp)
        if r is None:
            self.records.append({"To": round(To, 1), "ghi": round(max(0.0, ghi)), "fan": fan.lower(),
                                 "dsp": round(dsp * 2) / 2, "n": 1.0, "ts": ts})
        else:
            # running mean of the exact weather inside the bin
            n = r["n"]
            r["To"] = round((r["To"] * n + To) / (n + 1), 1)
            r["ghi"] = round((r["ghi"] * n + max(0.0, ghi)) / (n + 1))
            r["n"] = min(50.0, n + 1)
            r["ts"] = ts
        self._prune()

    def penalize(self, To: float, ghi: float, fan: str, dsp: float) -> None:
        """This setting did NOT hold the room in this weather: trust that memory less."""
        r = self._find(To, ghi, fan, dsp)
        if r is not None:
            r["n"] *= 0.5
            if r["n"] < 0.3:
                self.records.remove(r)

    def _prune(self) -> None:
        if len(self.records) > MAX_RECORDS:
            self.records.sort(key=lambda r: (r["n"], r["ts"]))
            del self.records[: len(self.records) - MAX_RECORDS]

    def predict(self, To: float, ghi: float, ladder: list[tuple[str, int]]) -> tuple[int, str] | None:
        """Best ladder step for this weather, with how it was found; None when nothing is known."""
        if not self.records:
            return None
        pts = [(r["To"], r["ghi"], ladder_index(ladder, r["fan"], r["dsp"]), r["n"]) for r in self.records]
        # 1) similar weather: weighted mean of what worked
        wsum = isum = 0.0
        for pTo, pghi, idx, n in pts:
            w = n * math.exp(-((pTo - To) / 2.5) ** 2 - ((pghi - ghi) / 250.0) ** 2)
            wsum += w
            isum += w * idx
        if wsum >= 0.5:
            return self._clamp(isum / wsum, ladder), "geleerd"
        # 2) weather not seen yet: straight line through what is known (needs a spread in To)
        tos = {round(p[0]) for p in pts}
        if len(tos) >= 2 and sum(p[3] for p in pts) >= 3:
            sw = sum(p[3] for p in pts)
            mx = sum(p[3] * p[0] for p in pts) / sw
            my = sum(p[3] * p[2] for p in pts) / sw
            sxx = sum(p[3] * (p[0] - mx) ** 2 for p in pts)
            if sxx > 1e-6:
                b = sum(p[3] * (p[0] - mx) * (p[2] - my) for p in pts) / sxx
                # colder outside never needs less heat; warmer outside never needs less cooling
                b = min(0.0, b) if self.sign > 0 else max(0.0, b)
                return self._clamp(my + b * (To - mx), ladder), "afgeleid"
        return None

    @staticmethod
    def _clamp(x: float, ladder: list[tuple[str, int]]) -> int:
        return int(max(0, min(len(ladder) - 1, round(x))))
