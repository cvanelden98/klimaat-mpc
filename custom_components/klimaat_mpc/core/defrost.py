"""Defrost cycles of the airco's outdoor unit: detect, learn and predict.

Ice forms on the outdoor coil when it is below 0 °C (roughly the outdoor temperature minus
6-8 K while heating) and the outdoor air carries enough moisture. A humid day around 0 °C
therefore needs far more defrosts than a dry day at -3 °C. During a defrost the unit stops
heating (it even takes some heat from the room) and afterwards it reheats its coil, so the
effective heat output and the COP drop.

Detection, only while the airco really has to heat (set point >= 1 K above the room) — an airco
that just idles at a low set point also lets its own sensor drop a few degrees, and the offset
between the indoor unit's sensor and the room easily differs 2-4 K by itself:
* the airco reports hvac_action "defrosting";
* the power (P1 estimate, every few seconds) collapses from > 0.5 kW to < 0.25 kW for 2-15 minutes
  and comes back, while the room is still far below the set point (the compressor would not stop
  there by itself). This also gives the duration of a defrost;
* the room itself falls >= 0.4 K within 25 minutes while the airco runs at full power (set point
  >= 2 K above the room, compressor drawing > 0.5 kW, outdoor < 6 °C) and the indoor humidity does
  not drop (an open door/window brings in dry outdoor air and lowers it). Some units keep the
  compressor running while defrosting (reverse cycle), so there is no power dip: seen twice at
  ~3 °C / 86-93 % RH, 0.7-1.1 K fall in 25-60 min at 1-1.5 kW, the airco's own sensor at room level;
* the airco's own sensor (updates only every ~30 min) falls >= 2.5 K below its own value of just
  before AND below the room temperature (while heating it normally reads warmer than the room),
  while the room sensor stays (almost) level.

Load matters too: at full power (warming up) the outdoor coil runs much colder, ices up faster and
every defrost costs more heat (the room dips clearly), while an airco that has been modulating at
20 °C for a while ices up slowly and a defrost is hardly noticed. So everything is learned
separately for "full power" (set point >= 2 K above the room) and "modulating".

Learning: per outdoor temperature band (2 K), relative humidity band and load, the number of
defrosts per heating hour and the time lost per defrost. Until there are enough heating hours in a band a
physical prior is used. `loss(To, RH)` = fraction of the heating capacity lost to defrosting.
"""
from __future__ import annotations

from collections import deque
from typing import Any

T_LO, T_HI, T_STEP = -14.0, 10.0, 2.0
RH_EDGES = (75.0, 88.0)  # <75 dry, 75-88 humid, >=88 very humid
DROP_K = 2.5
HARD_GAP = 1.0  # set point this far above the room = the airco must really heat
PW_RUN, PW_DIP = 0.5, 0.25  # kW
FULL_GAP = 2.0  # set point this far above the room = full power (warming up)
LO_PRIOR = 0.45  # modulating: fewer defrosts than at full power until learned
PRIOR_W_H = 4.0  # pseudo heating hours of the prior per band
DEF_MIN = 8.0  # minutes lost per defrost (stop + reheating the coil) until learned
MAX_LOSS = 0.45


def _tbin(to: float) -> int:
    n = int((T_HI - T_LO) / T_STEP)
    return max(0, min(n - 1, int((to - T_LO) // T_STEP)))


def _hbin(rh: float | None) -> int:
    if rh is None:
        return 1
    return 0 if rh < RH_EDGES[0] else (1 if rh < RH_EDGES[1] else 2)


def prior_rate(to: float, rh: float | None) -> float:
    """Defrosts per heating hour without measurements (physics-based guess)."""
    if to >= 7.0:
        return 0.0
    h = 0.6 if rh is None else max(0.0, min(1.0, (rh - 55.0) / 35.0))
    if to >= 2.0:
        t = (7.0 - to) / 5.0
    elif to >= -4.0:
        t = 1.0
    else:  # colder air holds less water: less ice per hour
        t = max(0.45, 1.0 - (-4.0 - to) * 0.07)
    return 1.3 * h * t


class DefrostLearner:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        d = data or {}
        nt = int((T_HI - T_LO) / T_STEP)
        self.hours = [[0.0] * 3 for _ in range(nt)]
        self.events = [[0.0] * 3 for _ in range(nt)]
        for i, row in enumerate((d.get("hours") or [])[:nt]):
            for j, v in enumerate(row[:3]):
                self.hours[i][j] = float(v)
        for i, row in enumerate((d.get("events") or [])[:nt]):
            for j, v in enumerate(row[:3]):
                self.events[i][j] = float(v)
        # modulating airco (steady at its target): separate counters
        self.hours_lo = [[0.0] * 3 for _ in range(nt)]
        self.events_lo = [[0.0] * 3 for _ in range(nt)]
        for i, row in enumerate((d.get("hours_lo") or [])[:nt]):
            for j, v in enumerate(row[:3]):
                self.hours_lo[i][j] = float(v)
        for i, row in enumerate((d.get("events_lo") or [])[:nt]):
            for j, v in enumerate(row[:3]):
                self.events_lo[i][j] = float(v)
        self.dur_min = float(d.get("dur_min") or DEF_MIN)
        self.n_total = int(d.get("n_total") or 0)
        self.last_ts = float(d.get("last_ts") or 0.0)
        self.recent: list[float] = [float(x) for x in (d.get("recent") or [])][-50:]
        self.buf: deque[tuple[float, float | None, float | None, bool]] = deque(maxlen=40)
        self.active_since: float | None = None
        self.pre_amb: float | None = None
        self.heat_since: float | None = None
        self.last_tick: float | None = None
        self.pw_buf: deque[tuple[float, float]] = deque(maxlen=30)
        self.dip_since: float | None = None
        self.hard_since: float | None = None
        self.dip_full = True
        self.rbuf: deque[tuple[float, float | None, float | None, float | None]] = deque(maxlen=40)
        self.full_now = True

    def to_dict(self) -> dict[str, Any]:
        return {"hours": [[round(v, 3) for v in r] for r in self.hours],
                "events": [[round(v, 3) for v in r] for r in self.events],
                "hours_lo": [[round(v, 3) for v in r] for r in self.hours_lo],
                "events_lo": [[round(v, 3) for v in r] for r in self.events_lo],
                "dur_min": round(self.dur_min, 2), "n_total": self.n_total, "last_ts": self.last_ts,
                "recent": self.recent[-50:]}

    # ------------------------------------------------------------ detection
    def _register(self, ts: float, to: float | None, rh: float | None, full: bool = True) -> bool:
        if self.last_ts and ts - self.last_ts <= 1200:
            return False
        self.last_ts = ts
        self.n_total += 1
        self.recent.append(ts)
        self.recent = self.recent[-50:]
        if to is not None:
            (self.events if full else self.events_lo)[_tbin(to)][_hbin(rh)] += 1.0
        return True

    def observe(self, ts: float, heating: bool, amb: float | None, room_T: float | None,
                to: float | None, rh: float | None, action: str | None = None,
                sp: float | None = None, pw: float | None = None, hum: float | None = None) -> bool:
        """Call every minute. Returns True when a new defrost was detected."""
        dt_h = 0.0 if self.last_tick is None else max(0.0, min(5.0, (ts - self.last_tick) / 60.0)) / 60.0
        self.last_tick = ts
        if heating:
            if self.heat_since is None:
                self.heat_since = ts
        else:
            self.heat_since = None
        self.buf.append((ts, amb, room_T, heating))
        self.rbuf.append((ts, room_T, hum, pw))
        # must the airco really heat? (set point well above the room)
        hard = heating and (sp is None or room_T is None or sp - room_T >= HARD_GAP)
        full = heating and (sp is None or room_T is None or sp - room_T >= FULL_GAP)
        self.full_now = full
        # heating time per weather band and load (the denominator of the rate)
        if heating and to is not None and dt_h > 0:
            i, j = _tbin(to), _hbin(rh)
            hrs, evs = (self.hours, self.events) if full else (self.hours_lo, self.events_lo)
            hrs[i][j] += dt_h
            if hrs[i][j] > 60.0:  # keep it current: halve old evidence
                hrs[i][j] *= 0.5
                evs[i][j] *= 0.5
        if hard:
            if self.hard_since is None:
                self.hard_since = ts
        else:
            self.hard_since = None
            self.dip_since = None
        new_pw = False
        if pw is not None:
            # power signature: running -> short collapse -> running again
            before = [p for t, p in self.pw_buf if ts - t <= 900]
            self.pw_buf.append((ts, pw))
            if self.dip_since is None:
                if (hard and self.hard_since is not None and ts - self.hard_since >= 900
                        and (to is None or to < 7.0) and len(before) >= 5
                        and sum(before) / len(before) > PW_RUN and pw < PW_DIP):
                    self.dip_since = ts
                    self.dip_full = full
            elif pw > PW_RUN:
                mins = (ts - self.dip_since) / 60.0
                self.dip_since = None
                if 2.0 <= mins <= 15.0:
                    self.dur_min += 0.25 * (mins + 2.0 - self.dur_min)  # + reheating the coil
                    new_pw = self._register(ts - mins * 60.0, to, rh, self.dip_full)
            elif ts - self.dip_since > 900:
                self.dip_since = None  # too long: the airco stopped, not a defrost
        if new_pw:
            return True
        new = False
        if self.active_since is None:
            started = False
            if action and "defrost" in str(action).lower():
                started = True
            elif self._room_fall(ts, full, to):
                started = True
                self.pre_amb = None
            elif (hard and amb is not None and room_T is not None and self.hard_since is not None
                  and ts - self.hard_since >= 600 and (to is None or to < 10.0)):
                win = [b for b in self.buf if ts - b[0] <= 900 and b[1] is not None and b[2] is not None]
                if len(win) >= 3:
                    amb_max = max(b[1] for b in win)
                    room_drop = max(b[2] for b in win) - room_T
                    # warming up at full power a defrost makes the room dip clearly; when the airco
                    # just keeps the room at temperature it hardly shows (and a larger drop there is
                    # more likely a door or window)
                    if amb <= amb_max - DROP_K and amb <= room_T - 1.0 and room_drop < (1.2 if full and sp is not None else 0.4):
                        started = True
                        self.pre_amb = amb_max
            if started and self._register(ts, to, rh, full):
                self.active_since = ts
                new = True
        else:
            ended = False
            if action and "defrost" in str(action).lower():
                ended = False
            elif self.pre_amb is not None and amb is not None and amb >= self.pre_amb - 0.7:
                ended = True
            elif self.pre_amb is None and not (action and "defrost" in str(action).lower()):
                ended = True
            if ts - self.active_since > 1800:
                ended = True
            if ended:
                mins = (ts - self.active_since) / 60.0
                # coarse cloud sensors report every ~30 min: only plausible durations teach
                if 2.0 <= mins <= 15.0 and not self.pw_buf:
                    self.dur_min += 0.2 * (max(4.0, mins + 2.0) - self.dur_min)
                self.active_since = None
                self.pre_amb = None
        return new

    def _room_fall(self, ts: float, full: bool, to: float | None) -> bool:
        """The room cools clearly while the airco runs flat out: no heat reaches the room."""
        if not full or self.hard_since is None or ts - self.hard_since < 900 or to is None or to >= 6.0:
            return False
        win = [b for b in self.rbuf if ts - b[0] <= 1500 and b[1] is not None]
        if len(win) < 10 or win[-1][0] - win[0][0] < 900:
            return False
        top = max(b[1] for b in win)
        if win[-1][1] > top - 0.4:
            return False
        pws = [b[3] for b in win if b[3] is not None]
        if len(pws) < 5 or min(pws[-5:]) < PW_RUN:
            # no power known, or the compressor stopped: not this pattern (without power we cannot
            # tell "running but no heat" from "stopped"; the power rule handles real dips)
            return False
        hs = [b[2] for b in win if b[2] is not None]
        if len(hs) >= 2 and hs[-1] < hs[0] - 0.3:
            return False  # humidity falling: fresh outdoor air (door/window), not a defrost
        return True

    def active(self, ts: float) -> bool:
        """In a defrost or just after it (the room may dip; not a reason for the CV)."""
        return (self.active_since is not None or self.dip_since is not None
                or (self.last_ts > 0 and ts - self.last_ts < 900))

    # ------------------------------------------------------------ prediction
    def rate(self, to: float, rh: float | None, load: float = 1.0) -> float:
        """Defrosts per heating hour; load 1 = full power (warming up), 0 = modulating."""
        i, j = _tbin(to), _hbin(rh)
        pr = prior_rate(to, rh)
        hi = (self.events[i][j] + pr * PRIOR_W_H) / (self.hours[i][j] + PRIOR_W_H)
        # modulating: the learned ratio where both are known, else the prior ratio
        lo = (self.events_lo[i][j] + pr * LO_PRIOR * PRIOR_W_H) / (self.hours_lo[i][j] + PRIOR_W_H)
        load = max(0.0, min(1.0, load))
        return lo + (hi - lo) * load

    def loss(self, to: float, rh: float | None, load: float = 1.0) -> float:
        """Fraction of the heating output lost to defrosting at this weather and load."""
        return min(MAX_LOSS, self.rate(to, rh, load) * self.dur_min / 60.0)

    def loss_ratio(self, to: float, rh: float | None) -> float:
        """Loss when modulating relative to full power (for the cost of a steady airco)."""
        hi = self.loss(to, rh, 1.0)
        return 1.0 if hi <= 0 else max(0.0, min(1.0, self.loss(to, rh, 0.0) / hi))

    def learned_bands(self) -> int:
        return sum(1 for r in self.hours + self.hours_lo for h in r if h >= 3.0)

    def summary(self, ts: float, to: float | None, rh: float | None) -> dict[str, Any]:
        day = [x for x in self.recent if ts - x < 86400]
        out: dict[str, Any] = {"last_24h": len(day), "total": self.n_total,
                               "minutes_per_defrost": round(self.dur_min, 1),
                               "learned_bands": self.learned_bands(),
                               "last": self.last_ts or None, "active": self.active_since is not None}
        if to is not None:
            out["rate_now"] = round(self.rate(to, rh), 2)
            out["rate_steady"] = round(self.rate(to, rh, 0.0), 2)
            out["loss_now"] = round(self.loss(to, rh), 3)
        return out
