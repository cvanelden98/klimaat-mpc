"""Virtual house: physics for rooms with a fake airco and fake CV. Nothing real is controlled."""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

LAT, LON = 52.1, 5.1


def _sun(when: datetime) -> float:
    """Very small clear-sky GHI model (W/m2)."""
    when = when.astimezone(timezone.utc)
    doy = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60
    decl = math.radians(23.44) * math.sin(2 * math.pi * (284 + doy) / 365)
    ha = math.radians((hour + LON / 15 - 12) * 15)
    lat = math.radians(LAT)
    s = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)
    if s <= 0.01:
        return 0.0
    return 1098 * s * math.exp(-0.057 / s)


def outdoor(ts: float) -> float:
    d = ts / 86400
    return 4.0 + 4.0 * math.sin(2 * math.pi * (d - 0.375)) + 3.0 * math.sin(d / 2.7)


def clouds(ts: float) -> float:
    d = ts / 86400
    return max(0.0, min(100.0, 55 + 40 * math.sin(d * 1.9) + 10 * math.sin(d * 9.1)))


def ghi(ts: float) -> float:
    n = clouds(ts) / 100
    return _sun(datetime.fromtimestamp(ts, timezone.utc)) * (1 - 0.75 * n**3.4)


def price(ts: float) -> float:
    h = datetime.fromtimestamp(ts).hour
    p = 0.21 + (0.11 if 17 <= h < 21 else 0) - (0.05 if 1 <= h < 6 else 0)
    p -= 0.06 * min(1.0, ghi(ts) / 600)  # cheap when sunny
    return round(p, 4)


@dataclass
class SimAirco:
    hvac_mode: str = "heat_cool"
    target: float = 20.0
    fan_mode: str = "auto"
    swing_mode: str = "off"
    action: str = "idle"
    state: str = "idle"
    power_kw: float = 0.0


@dataclass
class SimCV:
    hvac_mode: str = "heat"
    target: float = 15.0
    on: bool = False


@dataclass
class SimRoom:
    key: str
    name: str
    T: float
    a: float
    solar: float
    c0: float
    cap: float
    airco: SimAirco = field(default_factory=SimAirco)
    cv: SimCV | None = None
    humidity: float = 50.0


def achieved(sp: float, tout: float) -> float:
    """The fake airco reaches a different room temperature than it is set to (like a real one)."""
    return sp + 1.0 - 0.375 * (sp - 20.0) - 0.03 * (tout - 7.0)


class House:
    def __init__(self) -> None:
        self.rooms = {
            "woonkamer": SimRoom("woonkamer", "Sim Woonkamer", 20.0, 0.06, 1.4, 0.15, 2.4, cv=SimCV()),
            "slaapkamer": SimRoom("slaapkamer", "Sim Slaapkamer", 18.5, 0.08, 0.6, 0.05, 2.8),
        }
        self.last = time.time()
        self.listeners: list[Callable[[], None]] = []
        self.pv_kwp = 4.2
        self.base_load = 0.4

    def step(self) -> None:
        now = time.time()
        dt_h = min(0.25, (now - self.last) / 3600)
        self.last = now
        to = outdoor(now)
        g = ghi(now) / 1000
        for r in self.rooms.values():
            passive = r.a * (to - r.T) + r.solar * g + r.c0
            ac = r.airco
            act = 0.0
            teff = achieved(ac.target, to)
            mode = ac.hvac_mode
            if mode == "off":
                ac.state = "idle"
                ac.action = "off"
            else:
                heat_ok = mode in ("heat", "heat_cool")
                cool_ok = mode in ("cool", "heat_cool")
                dbc = 1.5 if mode == "heat_cool" else 0.3
                if ac.state == "idle":
                    if heat_ok and r.T < teff - 0.3:
                        ac.state = "heat"
                    elif cool_ok and r.T > teff + dbc:
                        ac.state = "cool"
                elif ac.state == "heat" and (not heat_ok or r.T > teff + 0.6):
                    ac.state = "idle"
                elif ac.state == "cool" and (not cool_ok or r.T < teff - 0.6):
                    ac.state = "idle"
                cap = max(0.3, r.cap + 0.05 * (to - 7))
                if ac.state == "heat":
                    act = max(0.0, min(cap, (teff - r.T) / 0.5 - passive))
                elif ac.state == "cool":
                    act = min(0.0, max(-cap, (teff - r.T) / 0.5 - passive))
                if mode in ("dry", "fan_only"):
                    act = 0.0
                ac.action = {"heat": "heating", "cool": "cooling"}.get(ac.state, "idle") if act else (
                    "idle" if mode not in ("dry", "fan_only") else ("drying" if mode == "dry" else "fan"))
            cop = max(1.6, 3.3 + 0.075 * (to - 7)) if act > 0 else 4.0
            ac.power_kw = round(abs(act) * 1.45 / cop + (0.03 if mode != "off" else 0.0), 3)
            cvr = 0.0
            if r.cv is not None:
                cv = r.cv
                if cv.hvac_mode == "heat":
                    if r.T < cv.target - 0.2:
                        cv.on = True
                    elif r.T > cv.target + 0.2:
                        cv.on = False
                else:
                    cv.on = False
                cvr = 3.0 if cv.on else 0.0
            r.T += dt_h * (passive + act + cvr) + random.gauss(0, 0.005)
            r.humidity = max(30.0, min(75.0, 52 + 8 * math.sin(now / 30000) - 2 * (r.T - 20)))

    def pv_kw(self) -> float:
        return round(self.pv_kwp * 0.85 * ghi(time.time()) / 1000, 3)

    def grid_kw(self) -> float:
        load = self.base_load + sum(r.airco.power_kw for r in self.rooms.values())
        return round(load - self.pv_kw(), 3)

    def price_forecast(self) -> tuple[list[dict], list[dict]]:
        today = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        out = []
        for d in range(2):
            day = []
            for h in range(24):
                st = today + timedelta(days=d, hours=h)
                day.append({"start": st.isoformat(), "end": (st + timedelta(hours=1)).isoformat(),
                            "value": price(st.timestamp() + 1800)})
            out.append(day)
        return out[0], out[1]

    def notify(self) -> None:
        for cb in list(self.listeners):
            cb()
