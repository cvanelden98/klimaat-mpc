"""Expected home-coming while everyone is away.

Learned from earlier arrivals (presence going from away to home after at least an hour away):
the median arrival time on the same weekday (or the same kind of day: workday / weekend) that
lies after the current time. Used to plan a solar buffer during the absence, so the airco needs
little or no grid power once someone is back.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Any

KEEP_DAYS = 56
MIN_AWAY_S = 3600


class ArrivalLearner:
    def __init__(self, data: list[Any] | None = None) -> None:
        # [(arrival ts, seconds away)]
        self.arrivals: list[tuple[float, float]] = []
        for x in data or []:
            try:
                self.arrivals.append((float(x[0]), float(x[1])))
            except (TypeError, ValueError, IndexError):
                continue
        self.arrivals.sort()

    def to_list(self) -> list[list[float]]:
        return [[round(t), round(a)] for t, a in self.arrivals]

    def add(self, ts: float, away_s: float) -> None:
        if away_s < MIN_AWAY_S:
            return
        if any(abs(ts - t) < 600 for t, _ in self.arrivals):
            return
        self.arrivals.append((ts, away_s))
        self.arrivals.sort()
        cut = ts - KEEP_DAYS * 86400
        self.arrivals = [x for x in self.arrivals if x[0] >= cut]

    def expect(self, now: datetime, away_since: float, tz: Any = None) -> datetime | None:
        """Expected arrival today (local `now`), or None when nothing sensible can be said."""
        now_ts = now.timestamp()
        cut = now_ts - KEEP_DAYS * 86400
        now_min = now.hour * 60 + now.minute
        dep = datetime.fromtimestamp(away_since, now.tzinfo) if away_since else now
        dep_min = dep.hour * 60 + dep.minute if dep.date() == now.date() else 0

        def tod(t: float) -> tuple[datetime, int]:
            d = datetime.fromtimestamp(t, now.tzinfo)
            return d, d.hour * 60 + d.minute

        same_day: list[int] = []
        same_kind: list[int] = []
        weekend = now.weekday() >= 5
        for t, away in self.arrivals:
            if t < cut or t > now_ts - 3600:
                continue
            d, m = tod(t)
            # an arrival on that day after having left at about the same time of day
            left = m - away / 60.0
            if left > dep_min + 120 or m <= now_min:
                continue
            if d.weekday() == now.weekday():
                same_day.append(m)
            if (d.weekday() >= 5) == weekend:
                same_kind.append(m)
        vals = same_day if len(same_day) >= 2 else (same_kind if len(same_kind) >= 3 else [])
        if not vals:
            return None
        m = int(median(vals))
        exp = now.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)
        if exp <= now or exp - now > timedelta(hours=14):
            return None
        return exp

    def summary(self) -> dict[str, Any]:
        return {"n": len(self.arrivals)}
