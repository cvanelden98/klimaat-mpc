"""Memory for "Constant draaien": which airco setting kept the room on target, and when.

A setting is a step on a ladder from little heat to much heat:
    (base fan, target-1) ... (base fan, target+D), then (next fan, target+D-2) ... (next fan, target+D),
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
MAX_FAN = "medium"  # Constant draaien never goes above medium (noise)
MAX_RECORDS = 300


def build_ladder(base_fan: str, available: list[str], d_max: int) -> list[tuple[str, int]]:
    """Steps (fan, setpoint offset vs target), from least to most heat."""
    avail = [f for f in FAN_ORDER if f in [a.lower() for a in available]]
    base = base_fan.lower() if base_fan.lower() in avail else ("low" if "low" in avail else avail[0])
    d_max = max(1, int(d_max))
    ladder = [(base, d) for d in range(-1, d_max + 1)]
    for f in avail[avail.index(base) + 1:]:
        if FAN_ORDER.index(f) > FAN_ORDER.index(MAX_FAN):
            break
        # a stronger fan with a somewhat lower setpoint still gives more heat than the base fan
        # flat out; the lower setpoint lets it hold the room without overshooting
        for d in range(max(0, d_max - 2), d_max + 1):
            ladder.append((f, d))
    return ladder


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
    def __init__(self, records: list[dict[str, Any]] | None = None) -> None:
        self.records: list[dict[str, Any]] = [dict(r) for r in (records or [])]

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
                b = min(0.0, b)  # colder outside never needs less heat
                return self._clamp(my + b * (To - mx), ladder), "afgeleid"
        return None

    @staticmethod
    def _clamp(x: float, ladder: list[tuple[str, int]]) -> int:
        return int(max(0, min(len(ladder) - 1, round(x))))
