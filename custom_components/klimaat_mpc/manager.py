"""Runtime manager: reads Home Assistant, learns, plans (MPC) and controls every room."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AIRCO,
    CONF_BUSY,
    CONF_CV,
    CONF_GRID,
    CONF_GRID_INVERT,
    CONF_HUM,
    CONF_NOMINAL,
    CONF_OUTDOOR,
    CONF_POWER,
    CONF_PRESENCE,
    CONF_PRICE,
    CONF_PV,
    CONF_PV_KWP,
    CONF_RATED_ELEC,
    CONF_ROOMS,
    CONF_TEMP,
    CONF_WEATHER,
    CONF_WINDOW,
    CV_STRATEGIES,
    DEFAULT_GLOBAL,
    DEFAULT_ROOM,
    DOMAIN,
    HISTORY_DAYS,
    HORIZON,
    ROOM_MODES,
    SAMPLE_S,
    SETBACK_MODES,
    STEADY_FANS,
    NIGHT_FANS,
    SIGNAL_UPDATE,
    STEP_S,
)
from .core.learner import learn_step, offset_step, score_predictions
from .core.aircopower import AircoPowerEstimator
from .core.steady import MIN_DSP_COOL, SteadyMemory, build_ladder, ladder_index, room_trend, steady_decide
from .core.optimizer import optimise
from .core.presence import ArrivalLearner
from .core.defrost import DefrostLearner
from .core.price import normalise, parse_prices, price_at
from .core.pv import PVForecaster
from .core.schedule import build_segments, parse_time, adapt_cooling
from .core.solar import CONDITION_CLOUDS, irradiance
from .core.thermal import RoomModel, cop_heat

_LOGGER = logging.getLogger(__name__)

BAD = (None, "", STATE_UNAVAILABLE, STATE_UNKNOWN)
ACT_CODE = {"heating": 1, "cooling": -1, "idle": 0, "off": 0, None: 0}


def _f(v: Any) -> float | None:
    if v in BAD:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _kw(state: State | None) -> float | None:
    if state is None:
        return None
    v = _f(state.state)
    if v is None:
        return None
    unit = (state.attributes.get("unit_of_measurement") or "").lower()
    if unit == "w":
        return v / 1000.0
    if unit == "kw":
        return v
    return v / 1000.0 if abs(v) > 50 else v


QUIET_FANS = ("low", "silent", "quiet", "mute", "sleep", "lowest")
# warm-up: start when the room is this far below the day temperature, stop this close to it
WARM_START = 0.6
WARM_END = 0.2


def _sgn(lk: dict[str, Any] | None) -> int:
    """+1 heating, -1 cooling: cooling is the mirror image of heating (warm-up, Constant draaien)."""
    return -1 if (lk or {}).get("mode") == "cool" else 1


def _warm_word(sg: int) -> str:
    return "afkoelen" if sg < 0 else "opwarmen"


def _cool_target(room: "Room") -> float | None:
    """What cooling holds the room at: the day temperature of a cooling-only room, else the upper
    limit (an auto room switches to cooling above it, see _regime_switch)."""
    if room.settings.get("room_mode") == "cool":
        return room.target_now()
    return room.high_now()


def _mirror(samples: list[dict[str, Any]], target: float) -> list[dict[str, Any]]:
    """Room temperatures mirrored around the target: cooling 'too warm' becomes heating 'too cold',
    so the Constant draaien logic (written for heating) works unchanged for cooling."""
    return [dict(x, T=2 * target - x["T"]) if x.get("T") is not None else x for x in samples]


def _is_quiet(fan: Any) -> bool:
    return str(fan or "").lower() in QUIET_FANS


def _airco_mode(state: str | None) -> str | None:
    if state in BAD:
        return None
    if state in ("heat_cool", "auto"):
        return "auto"
    if state in ("heat", "cool", "off"):
        return state
    return "other"


def _slope_kh(ts: list[float], vs: list[float]) -> float:
    """Least-squares slope in K per hour."""
    n = len(ts)
    if n < 2:
        return 0.0
    mt, mv = sum(ts) / n, sum(vs) / n
    sxx = sum((t - mt) ** 2 for t in ts)
    return 0.0 if sxx <= 0 else 3600.0 * sum((t - mt) * (v - mv) for t, v in zip(ts, vs)) / sxx


BASE_MIN_N = 36  # 5-min samples in an hour of the day (3 days) before the learned household load is used


class Room:
    """One area of the house."""

    def __init__(self, mgr: "KlimaatManager", area_id: str, name: str, floor: dict[str, Any] | None) -> None:
        self.mgr = mgr
        self.area_id = area_id
        self.name = name
        self.floor = floor or {"id": None, "name": "Zonder verdieping", "level": 999}
        self.conf: dict[str, Any] = {}
        self.auto: dict[str, str | None] = {}
        self.settings: dict[str, Any] = dict(DEFAULT_ROOM)
        self.model = RoomModel()
        self.samples: deque[dict[str, Any]] = deque(maxlen=48)
        self.history: list[list[Any]] = []
        self.plan: dict[str, Any] | None = None
        self.plan_ts = 0.0
        self.plan_inputs: dict[str, Any] = {}
        self.locked: dict[str, Any] | None = None
        self.override: dict[str, Any] | None = None
        self.pending: list[dict[str, Any]] = []
        self.log: list[dict[str, Any]] = []
        self.changes: list[float] = []
        self.last_cmd: dict[str, Any] = {}
        self.manual_until = 0.0
        self.emerg_since: float | None = None
        self.switch_since: float | None = None
        self.cmd_retries = 0
        self.steady: dict[str, Any] = {}  # "Constant draaien" state (active, key, sp, fan, ...)
        self.steady_ok_since: float | None = None
        self.steady_retry: float = 0.0  # Constant draaien stopped itself: not before this time again
        self.steady_wait: str | None = None
        self.fan_policy_last: tuple | None = None
        self.fan_policy_ts = 0.0  # why Constant draaien has not started (shown in HA/panel)
        self.steady_mem = SteadyMemory()  # which steady setting held the room, in which weather
        self.steady_mem_cool = SteadyMemory(sign=-1)  # the same for cooling
        self.defrost = DefrostLearner()  # defrost cycles of the outdoor unit (detected + predicted)
        self.cv_last_on = 0.0  # last moment the CV was heating (radiators keep giving heat after)
        self.cv_eta = None  # expected minutes to the target at the current rise (CV assist)
        self.synced = False  # airco compared with the restored lock after a (re)start
        self.fan_until = 0.0  # fan speed changed via HomeKit: back to auto after the override time
        self.last_emergency = 0.0
        self.cv_on = False
        self.cv_assist_since: float | None = None
        self.replan = True
        self.now: dict[str, Any] = {}
        self.last_learn: dict[str, Any] = {}
        self.planning = False

    # ------------------------------------------------------------------ config
    @property
    def airco(self) -> str | None:
        return self.conf.get(CONF_AIRCO)

    @property
    def cv(self) -> str | None:
        return self.conf.get(CONF_CV)

    @property
    def controllable(self) -> bool:
        return bool(self.airco or self.cv)

    def ent(self, key: str) -> str | None:
        return self.conf.get(key) or self.auto.get(key)

    def apply_conf(self, conf: dict[str, Any]) -> None:
        self.conf = dict(conf or {})
        self.model.nominal_kw = float(self.conf.get(CONF_NOMINAL) or 3.5)

    # ------------------------------------------------------------------ reading
    def read(self) -> dict[str, Any]:
        hass = self.mgr.hass
        st = hass.states.get
        out: dict[str, Any] = {}
        a = st(self.airco) if self.airco else None
        t_ent = self.ent(CONF_TEMP)
        T = _f(st(t_ent).state) if t_ent and st(t_ent) else None
        if T is None and a is not None:
            T = _f(a.attributes.get("current_temperature"))
        h_ent = self.ent(CONF_HUM)
        H = _f(st(h_ent).state) if h_ent and st(h_ent) else None
        if H is None and a is not None:
            H = _f(a.attributes.get("current_humidity"))
        out["T"] = T
        out["H"] = H
        if a is not None and a.state not in BAD:
            out["mode"] = _airco_mode(a.state)
            out["raw_mode"] = a.state
            out["sp"] = _f(a.attributes.get(ATTR_TEMPERATURE))
            if out["sp"] is None:
                lo = _f(a.attributes.get("target_temp_low"))
                hi = _f(a.attributes.get("target_temp_high"))
                if lo is not None and hi is not None:
                    out["sp"] = (lo + hi) / 2
            act = a.attributes.get("hvac_action")
            out["act"] = str(act) if act not in BAD else None
            if not self.settings.get("action_reliable", True):
                # some cloud integrations (AC Freedom / AUX) report "heating" for the whole heat
                # mode: ignore it. The setpoint offset is then learned from the room temperature
                # alone (stable periods at a fixed setting).
                out["act"] = None
            out["attrs"] = a.attributes
        else:
            out["mode"] = None
            out["sp"] = None
            out["act"] = None
            out["attrs"] = {}
        out["available"] = a is not None and a.state not in BAD
        p_ent = self.conf.get(CONF_POWER)
        out["pw"] = _kw(st(p_ent)) if p_ent else None
        if out["act"] is None and out["pw"] is not None and out["mode"] not in (None, "off", "other"):
            pass  # learner derives activity from power
        w_ent = self.conf.get(CONF_WINDOW)
        ws = st(w_ent) if w_ent else None
        out["win"] = 1 if ws is not None and ws.state in ("on", "open") else 0
        cv_on = False
        if self.cv:
            c = st(self.cv)
            if c is not None:
                if self.cv.startswith("climate."):
                    cact = c.attributes.get("hvac_action")
                    if cact is not None:
                        cv_on = cact == "heating"
                    else:
                        ct = _f(c.attributes.get(ATTR_TEMPERATURE))
                        cc = _f(c.attributes.get("current_temperature"))
                        cv_on = c.state == "heat" and ct is not None and cc is not None and cc < ct - 0.2
                else:
                    cv_on = c.state == "on"
        out["cv"] = 1 if cv_on else 0
        return out

    # ------------------------------------------------------------------ helpers
    def is_hidden(self) -> bool:
        """Hidden by user choice; otherwise hidden when no climate entity (airco/CV) is linked."""
        if self.settings.get("hidden_set"):
            return bool(self.settings.get("hidden"))
        return not (self.airco or self.cv)

    def airco_sp_now(self) -> float | None:
        """The airco setting the integration is holding right now: Constant draaien or warm-up
        (high setting) when active, otherwise the planned setting of the current segment."""
        if self.steady.get("active") and self.steady.get("sp") is not None:
            return float(self.steady["sp"])
        lk = self.locked
        if not lk:
            return None
        if lk.get("warm") and lk.get("warm_sp") is not None:
            return float(lk["warm_sp"])
        return lk.get("sp")

    def target_now(self) -> float | None:
        if self.mgr.vacation_active() and (self.locked or {}).get("kind") in (None, "vacation"):
            return float(self.mgr.settings["vacation_temp"])
        if self.override and self.override["until"] > time.time():
            return float(self.override["target"])
        if self.locked:
            kind = self.locked.get("kind")
            if kind == "occupied":
                return float(self.locked.get("target", self.settings["day_temp"]))
            if kind == "vacation":
                return float(self.mgr.settings["vacation_temp"])
            return float(self.settings["night_temp"])
        return float(self.settings["day_temp"])

    def high_now(self) -> float | None:
        """Upper comfort limit right now ("houd tussen target_now en high_now")."""
        rs = self.settings
        day_cool = max(float(rs["day_temp"]) + 0.5, float(rs.get("day_cool", 23.0)))
        if self.mgr.vacation_active() and (self.locked or {}).get("kind") in (None, "vacation"):
            gs = self.mgr.settings
            return float(gs["vacation_cool_max"]) if gs.get("vacation_cool") else None
        if self.override and self.override["until"] > time.time():
            hi = self.override.get("high")
            return float(hi) if hi is not None else max(float(self.override["target"]) + 0.5, day_cool)
        if self.locked:
            kind = self.locked.get("kind")
            if kind == "occupied":
                return float(self.locked.get("high") or day_cool)
            if kind == "vacation":
                return None
            return float(rs["cool_max"])
        return day_cool

    def override_active(self) -> bool:
        now = time.time()
        return bool((self.override and self.override["until"] > now) or self.manual_until > now
                    or self.fan_until > now)

    def add_log(self, text: str, applied: bool, kind: str = "info") -> None:
        self.log.append({"ts": time.time(), "text": text, "applied": applied, "kind": kind})
        self.log = self.log[-150:]
        _LOGGER.debug("[%s] %s", self.name, text)

    def changes_24h(self) -> int:
        now = time.time()
        self.changes = [c for c in self.changes if now - c < 86400]
        return len(self.changes)

    def airco_step(self) -> float:
        a = self.mgr.hass.states.get(self.airco) if self.airco else None
        step = _f(a.attributes.get("target_temp_step")) if a else None
        return step if step and step > 0 else 0.5

    def round_sp(self, sp: float) -> float:
        a = self.mgr.hass.states.get(self.airco) if self.airco else None
        step = self.airco_step()
        v = round(sp / step) * step
        if a is not None:
            lo = _f(a.attributes.get("min_temp"))
            hi = _f(a.attributes.get("max_temp"))
            if lo is not None:
                v = max(lo, v)
            if hi is not None:
                v = min(hi, v)
        return round(v, 1)

    # ------------------------------------------------------------------ persistence
    def state_dict(self) -> dict[str, Any]:
        return {
            "locked": self.locked,
            "override": self.override,
            "pending": self.pending[-60:],
            "log": self.log[-150:],
            "changes": self.changes,
            "last_emergency": self.last_emergency,
            "fan_until": self.fan_until,
            # the learning window (45 min) survives a restart instead of starting over
            "samples": list(self.samples),
            "steady": self.steady,
            "steady_mem": self.steady_mem.to_list(),
            "steady_mem_cool": self.steady_mem_cool.to_list(),
            "defrost": self.defrost.to_dict(),
            "cv_last_on": self.cv_last_on,
        }

    def load_state(self, d: dict[str, Any] | None) -> None:
        if not d:
            return
        self.locked = d.get("locked")
        self.override = d.get("override")
        self.pending = d.get("pending") or []
        self.log = d.get("log") or []
        self.changes = d.get("changes") or []
        self.last_emergency = float(d.get("last_emergency") or 0)
        self.fan_until = float(d.get("fan_until") or 0)
        self.samples = deque(d.get("samples") or [], maxlen=self.samples.maxlen)
        self.steady = dict(d.get("steady") or {})
        self.steady_mem = SteadyMemory(d.get("steady_mem"))
        self.steady_mem_cool = SteadyMemory(d.get("steady_mem_cool"), sign=-1)
        self.defrost = DefrostLearner(d.get("defrost"))
        self.cv_last_on = float(d.get("cv_last_on") or 0.0)


class KlimaatManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.conf: dict[str, Any] = {**entry.data, **entry.options}
        self.settings: dict[str, Any] = dict(DEFAULT_GLOBAL)
        self.rooms: dict[str, Room] = {}
        self.pv = PVForecaster(kwp=float(self.conf.get(CONF_PV_KWP) or 0), base_load_kw=0.4)
        self.airco_pw = AircoPowerEstimator()  # airco power from the whole-house (P1) meter
        self._store_settings = Store(hass, 1, f"{DOMAIN}.settings")
        self._store_state = Store(hass, 1, f"{DOMAIN}.state")
        self._store_hist = Store(hass, 1, f"{DOMAIN}.history")
        self._unsubs: list[Callable[[], None]] = []
        self._listeners: list[Callable[[], None]] = []
        self.forecast: list[dict[str, Any]] = []
        self.forecast_ts = 0.0
        self.prices: list[tuple[datetime, datetime, float]] = []
        self.home = True
        self.away_since = time.time()
        self.arrivals = ArrivalLearner()
        self.last_sample_bucket = 0
        self.last_save_state = time.time()
        self.last_save_hist = time.time()
        self.status = "opstarten"
        self.global_now: dict[str, Any] = {}
        self._tick_lock = asyncio.Lock()

    # ================================================================ setup
    async def async_setup(self) -> None:
        sdata = await self._store_settings.async_load() or {}
        self.settings.update(sdata.get("global") or {})
        room_settings = sdata.get("rooms") or {}
        state = await self._store_state.async_load() or {}
        hist = await self._store_hist.async_load() or {}
        self.pv.load(state.get("pv"))
        self.airco_pw = AircoPowerEstimator(state.get("airco_pw"))
        self.home = state.get("home", True)
        self.away_since = state.get("away_since", time.time())
        self.arrivals = ArrivalLearner(state.get("arrivals"))
        if not self.arrivals.arrivals:
            self.hass.async_create_task(self._bootstrap_arrivals())

        self.discover_rooms()
        rooms_conf = self.conf.get(CONF_ROOMS) or {}
        for area_id, room in self.rooms.items():
            room.apply_conf(rooms_conf.get(area_id) or {})
            room.settings.update(room_settings.get(area_id) or {})
            room.model.load((state.get("models") or {}).get(area_id))
            room.load_state((state.get("rooms") or {}).get(area_id))
            room.history = hist.get(area_id) or []

        self._unsubs.append(async_track_time_interval(self.hass, self._tick, timedelta(seconds=60)))

        async def _on_stop(_event: Any) -> None:
            # HA does not unload integrations on shutdown: save what was learned since the last save
            await self.async_save(all_=True)

        self._unsubs.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _on_stop))
        self.hass.async_create_task(self._tick(None))

    async def async_unload(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        await self.async_save(all_=True)

    def discover_rooms(self) -> None:
        areg = ar.async_get(self.hass)
        floors: dict[str, dict[str, Any]] = {}
        try:
            from homeassistant.helpers import floor_registry as fr

            freg = fr.async_get(self.hass)
            for fl in freg.async_list_floors():
                floors[fl.floor_id] = {"id": fl.floor_id, "name": fl.name,
                                       "level": fl.level if fl.level is not None else 500}
        except Exception:  # noqa: BLE001 - older HA without floors
            pass
        ereg = er.async_get(self.hass)
        dreg = dr.async_get(self.hass)
        seen = set()
        for area in areg.async_list_areas():
            seen.add(area.id)
            floor = floors.get(getattr(area, "floor_id", None) or "")
            room = self.rooms.get(area.id)
            if room is None:
                room = Room(self, area.id, area.name, floor)
                self.rooms[area.id] = room
            else:
                room.name = area.name
                room.floor = floor or room.floor
            room.auto = self._auto_entities(area.id, ereg, dreg)
        for aid in list(self.rooms):
            if aid not in seen:
                self.rooms.pop(aid)

    def _auto_entities(self, area_id: str, ereg, dreg) -> dict[str, str | None]:
        ents: list[str] = [e.entity_id for e in er.async_entries_for_area(ereg, area_id)]
        for dev in dr.async_entries_for_area(dreg, area_id):
            for e in er.async_entries_for_device(ereg, dev.id):
                if e.area_id in (None, area_id):
                    ents.append(e.entity_id)
        res: dict[str, str | None] = {CONF_TEMP: None, CONF_HUM: None, "climate": None}
        for eid in sorted(set(ents)):
            st = self.hass.states.get(eid)
            if st is None or eid.startswith(f"climate.{DOMAIN}") :
                continue
            dc = st.attributes.get("device_class")
            if eid.startswith("sensor.") and dc == "temperature" and res[CONF_TEMP] is None:
                res[CONF_TEMP] = eid
            elif eid.startswith("sensor.") and dc == "humidity" and res[CONF_HUM] is None:
                res[CONF_HUM] = eid
            elif eid.startswith("climate.") and res["climate"] is None:
                reg = ereg.async_get(eid)
                if reg is None or reg.platform != DOMAIN:
                    res["climate"] = eid
        return res

    # ================================================================ persistence
    async def async_save(self, all_: bool = False) -> None:
        await self._store_settings.async_save({
            "global": self.settings,
            "rooms": {aid: r.settings for aid, r in self.rooms.items()},
        })
        await self._store_state.async_save({
            "pv": self.pv.to_dict(),
            "airco_pw": self.airco_pw.to_dict(),
            "home": self.home,
            "away_since": self.away_since,
            "arrivals": self.arrivals.to_list(),
            "models": {aid: r.model.to_dict() for aid, r in self.rooms.items()},
            "rooms": {aid: r.state_dict() for aid, r in self.rooms.items()},
        })
        self.last_save_state = time.time()
        if all_ or time.time() - self.last_save_hist > 1800:
            await self._store_hist.async_save({aid: r.history for aid, r in self.rooms.items() if r.history})
            self.last_save_hist = time.time()

    def save_settings_soon(self) -> None:
        self._store_settings.async_delay_save(lambda: {
            "global": self.settings,
            "rooms": {aid: r.settings for aid, r in self.rooms.items()},
        }, 2)

    # ================================================================ listeners
    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)

        def remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return remove

    @callback
    def notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("listener failed")

    # ================================================================ settings API
    def set_global(self, key: str, value: Any) -> None:
        if key not in DEFAULT_GLOBAL:
            raise ValueError(f"onbekende instelling {key}")
        old = self.settings.get(key)
        self.settings[key] = value
        if key == "vacation_until" and value and self.vacation_until_ts() is None:
            self.settings[key] = old
            raise ValueError("ongeldige datum/tijd")
        if key == "vacation":
            self.settings["vacation_since"] = time.time() if value else None
            if not value:
                self.settings["vacation_until"] = ""
            for r in self.rooms.values():
                r.replan = True
        if key == "active_control" and value and not old:
            # take over: apply the current plan once
            for r in self.rooms.values():
                r.locked = None
                r.manual_until = 0
                r.replan = True
                if r.controllable:
                    r.add_log("Actief regelen ingeschakeld: plan wordt toegepast", True, "mode")
        if key == "active_control" and not value and old:
            for r in self.rooms.values():
                if r.controllable:
                    r.add_log("Actief regelen uitgeschakeld: alleen observeren", False, "mode")
        for r in self.rooms.values():
            r.replan = True
        self.save_settings_soon()
        self.notify()
        self.hass.async_create_task(self._tick(None))

    def set_room(self, area_id: str, key: str, value: Any) -> None:
        room = self.rooms[area_id]
        if key not in DEFAULT_ROOM:
            raise ValueError(f"onbekende instelling {key}")
        allowed = {"room_mode": ROOM_MODES, "setback_mode": SETBACK_MODES, "cv_strategy": CV_STRATEGIES,
                   "steady_fan": STEADY_FANS, "night_fan": NIGHT_FANS}
        if key in allowed and value not in allowed[key]:
            raise ValueError(f"ongeldige waarde {value} voor {key}")
        if key in ("weekday_start", "weekday_end", "weekend_start", "weekend_end"):
            value = parse_time(value, DEFAULT_ROOM[key]).strftime("%H:%M")
        room.settings[key] = value
        if key == "hidden":
            room.settings["hidden_set"] = True  # explicit choice beats the automatic default
        if key in ("steady_mode", "steady_fan", "steady_sp", "steady_sp_cool") and room.steady.get("active"):
            # stop "Constant draaien" now (it restarts with the new fan / setpoint once stable)
            room.steady["stop"] = "instelling gewijzigd"
        if key in ("day_temp", "night_temp", "day_cool", "cool_max", "room_mode", "setback_mode", "cv_strategy",
                   "cool_adaptive", "cool_adapt_start", "cool_adapt_max"):
            # user changed what the current segment means: re-apply once
            room.locked = None
        room.replan = True
        self.save_settings_soon()
        self.notify()
        self.hass.async_create_task(self._tick(None))

    def reset_model(self, area_id: str) -> None:
        room = self.rooms[area_id]
        nominal = room.model.nominal_kw
        room.model = RoomModel(nominal)
        room.pending = []
        room.add_log("Model gereset", False, "info")
        room.replan = True
        self.notify()

    # ================================================================ HomeKit entity hooks
    async def async_user_set_temperature(self, room: Room, temp: float) -> None:
        if not self.settings["active_control"]:
            # observe mode: behave like the airco itself
            await self._airco_call(room, sp=temp, mode=None, force=True)
            room.add_log(f"Doorgegeven aan airco: {temp:.1f} °C (observeermodus)", True, "user")
            return
        await self._start_override(room, float(temp), None)

    async def async_user_set_range(self, room: Room, low: float | None, high: float | None) -> None:
        """HomeKit "houd tussen low en high" (auto room)."""
        if low is None:
            low = room.target_now() or float(room.settings["day_temp"])
        if high is not None and high < low + 0.5:
            high = low + 0.5
        if not self.settings["active_control"]:
            await self._airco_call(room, sp=low, mode=None, force=True)
            room.add_log(f"Doorgegeven aan airco: {low:.1f} °C (observeermodus)", True, "user")
            return
        await self._start_override(room, float(low), float(high) if high is not None else None)

    async def _start_override(self, room: Room, target: float, high: float | None) -> None:
        now = time.time()
        room.override = {"target": target, "high": high, "start": now,
                         "until": now + 60 * float(self.settings["override_minutes"])}
        room.manual_until = 0
        if room.fan_until:
            room.fan_until = max(room.fan_until, room.override["until"])
        room.replan = True
        rng = f"{target:.1f}–{high:.1f}" if high is not None else f"{target:.1f}"
        room.add_log(f"Override {rng} °C tot "
                     f"{dt_util.as_local(dt_util.utc_from_timestamp(room.override['until'])).strftime('%H:%M')}",
                     True, "user")
        self.notify()
        await self._tick(None)

    async def async_cancel_override(self, room: Room) -> None:
        """Stop a HomeKit override or a manual pause now: back to the schedule."""
        had = room.override_active() or room.fan_until > 0
        room.override = None
        room.manual_until = 0
        room.fan_until = 0
        room.locked = None  # re-apply the current schedule setting to the airco
        room.replan = True
        if had:
            room.add_log("Override geannuleerd: terug naar schema", True, "user")
            await self._reset_fan(room)
        self.notify()
        await self._tick(None)

    async def _reset_fan(self, room: Room) -> None:
        """After an override the fan speed goes back to the airco's automatic setting."""
        if not room.airco or not self.settings["active_control"] or not room.settings.get("control", True):
            return
        a = self.hass.states.get(room.airco)
        if a is None or a.state in BAD:
            return
        modes = list(a.attributes.get("fan_modes") or [])
        auto = next((m for m in modes if str(m).lower() in ("auto", "automatic", "automatisch")), None)
        lk = room.locked or {}
        if lk.get("kind") in ("setback", "vacation") and not lk.get("fan_boost"):
            # at night "back to normal" means the chosen night fan
            auto = self._fan_name(room, str(room.settings.get("night_fan") or "low")) or auto
        if auto is None or a.attributes.get("fan_mode") == auto:
            return
        try:
            await self.hass.services.async_call("climate", "set_fan_mode",
                                                {"entity_id": room.airco, "fan_mode": auto}, blocking=True)
            room.add_log("Ventilator terug op automatisch", True, "info")
        except Exception as err:  # noqa: BLE001
            room.add_log(f"Ventilator terugzetten mislukt: {err}", False, "error")

    async def async_user_set_mode(self, room: Room, mode: str) -> None:
        if not self.settings["active_control"]:
            await self._airco_call(room, sp=None, mode=mode, force=True)
            room.add_log(f"Modus doorgegeven aan airco: {mode} (observeermodus)", True, "user")
            return
        room.settings["room_mode"] = mode
        room.locked = None
        room.replan = True
        self.save_settings_soon()
        room.add_log(f"Modus gewijzigd naar {mode}", True, "user")
        await self._tick(None)

    async def async_user_set_fan(self, room: Room, fan_mode: str) -> None:
        """Fan speed from HomeKit: passed on; MPC never touches the fan itself, but puts it back
        on auto after the override time (or when the override is cancelled)."""
        await self.async_passthrough(room, "set_fan_mode", {"fan_mode": fan_mode})
        if not self.settings["active_control"]:
            return
        if str(fan_mode).lower() in ("auto", "automatic", "automatisch"):
            room.fan_until = 0
            return
        minutes = float(self.settings["override_minutes"])
        until = room.override["until"] if room.override and room.override["until"] > time.time() else \
            time.time() + 60 * minutes
        room.fan_until = until
        room.add_log(f"Ventilator op {fan_mode} tot "
                     f"{dt_util.as_local(dt_util.utc_from_timestamp(until)).strftime('%H:%M')}, daarna weer automatisch",
                     True, "user")
        self.notify()

    async def async_passthrough(self, room: Room, service: str, data: dict[str, Any]) -> None:
        if not room.airco:
            return
        await self.hass.services.async_call("climate", service, {"entity_id": room.airco, **data}, blocking=True)

    # ================================================================ main loop
    async def _tick(self, _now: Any) -> None:
        if self._tick_lock.locked():
            return
        async with self._tick_lock:
            try:
                await self._tick_inner()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Klimaat MPC tick failed")
                self.status = "fout (zie log)"
            self.notify()

    async def _tick_inner(self) -> None:
        now_ts = time.time()
        now = dt_util.now()
        g = self.read_global(now)
        self.global_now = g
        self._presence_update(g)
        if self.settings.get("vacation") and not self.vacation_active(now_ts):
            # return date reached: vacation ends by itself
            self.settings["vacation"] = False
            self.settings["vacation_since"] = None
            self.settings["vacation_until"] = ""
            for r in self.rooms.values():
                r.replan = True
                if r.controllable:
                    r.add_log("Vakantie voorbij: terug naar schema", False, "mode")
            self.save_settings_soon()
            async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        if now_ts - self.forecast_ts > 1800 or not self.forecast:
            await self._fetch_forecast()
        self._update_prices(now)

        reads = {aid: room.read() for aid, room in self.rooms.items()}
        self._estimate_airco_power(now, now_ts, g, reads)

        bucket = int(now_ts // SAMPLE_S)
        do_sample = bucket != self.last_sample_bucket
        if do_sample:
            self.last_sample_bucket = bucket
            self._learn_global(now, g, reads)

        for aid, room in self.rooms.items():
            r = reads[aid]
            room.now = r
            if r.get("cv"):
                room.cv_last_on = now_ts
            if room.airco and r.get("available"):
                self._observe_defrost(room, r, g, now_ts)
            if do_sample:
                self._sample_room(room, r, g, now, bucket)
            if not room.controllable:
                continue
            if room.override and room.override["until"] <= now_ts:
                room.override = None
                room.replan = True
                room.add_log("Override verlopen, terug naar schema", False, "info")
                room.fan_until = 0
                await self._reset_fan(room)
            if room.fan_until and room.fan_until <= now_ts:
                room.fan_until = 0
                await self._reset_fan(room)
            if room.replan or now_ts - room.plan_ts > STEP_S:
                await self._plan_room(room, now, g, r)
            await self._control_room(room, r, now_ts)

        active = sum(1 for r in self.rooms.values() if r.controllable)
        self.status = (("actief" if self.settings["active_control"] else "observeren")
                       + (" · vakantie" if self.settings["vacation"] else "")
                       + ("" if self.home else " · afwezig")
                       + f" · {active} kamer(s)")
        if now_ts - self.last_save_state > 600:
            await self.async_save()

    def _observe_defrost(self, room: Room, r: dict[str, Any], g: dict[str, Any], now_ts: float) -> None:
        attrs = r.get("attrs") or {}
        act = attrs.get("hvac_action")
        pw = r.get("pw") if r.get("pw") is not None else r.get("pw_est")
        if r.get("mode") != "heat":
            heating = False
        elif r.get("act") is not None:
            heating = r["act"] == "heating"
        elif pw is not None and r.get("pw_q") in ("goed", "redelijk", "grof", "uit"):
            heating = pw > 0.25
        else:
            heating = r.get("sp") is not None and r.get("T") is not None and r["sp"] > r["T"] + 0.5
        amb = _f(attrs.get("current_temperature"))
        pw_ok = pw if (r.get("pw") is not None or r.get("pw_q") in ("goed", "redelijk")) else None
        if room.defrost.observe(now_ts, heating, amb, r.get("T"), g.get("To"), g.get("RH"),
                                str(act) if act not in BAD else None, r.get("sp"), pw_ok, r.get("H")):
            to, rh = g.get("To"), g.get("RH")
            room.add_log("Ontdooicyclus buitenunit herkend"
                         + (f" (buiten {to:.1f} °C" if to is not None else "")
                         + (f", {rh:.0f}% luchtvochtigheid)" if rh is not None else (")" if to is not None else "")),
                         False, "info")

    # ---------------------------------------------------------------- airco power from P1
    _BUSY_STATES = {"on", "run", "running", "active", "busy", "washing", "drying", "rinsing", "heating",
                    "program_running", "programrunning", "cooking", "baking"}

    def _busy_load(self) -> tuple[bool, float]:
        """(a big consumer without power meter runs, kW of big consumers that do have one)."""
        busy, kw = False, 0.0
        ents = self.conf.get(CONF_BUSY) or []
        if isinstance(ents, str):
            ents = [ents]
        for eid in ents:
            s = self.hass.states.get(eid)
            if s is None or s.state in BAD:
                continue
            unit = str(s.attributes.get("unit_of_measurement") or "")
            v = _f(s.state)
            if v is not None and unit in ("W", "kW"):
                kw += max(0.0, v / 1000.0 if unit == "W" else v)
            elif v is not None:
                busy = busy or v > 0  # e.g. programme progress %
            elif str(s.state).lower() in self._BUSY_STATES:
                busy = True
        return busy, kw

    def _estimate_airco_power(self, now: datetime, now_ts: float, g: dict[str, Any],
                              reads: dict[str, dict[str, Any]]) -> None:
        """Airco power from the whole-house meter (P1) for rooms without their own power sensor.

        All airco's of the house are assumed on the meter; a multi-split outdoor unit shows up as
        one load. The estimate goes to the one room whose airco is on (with two on at the same
        time it is not split). Only "goed"/"redelijk" estimates are given to the learner.
        """
        if not self.conf.get(CONF_GRID) or g.get("grid") is None:
            self.airco_pw.update(now_ts, now.hour, None, False, False, 1.0)
            return
        pv = g.get("pv")
        if pv is None:
            if (g.get("ghi") or 0) > 5 and self.conf.get(CONF_PV):
                self.airco_pw.update(now_ts, now.hour, None, False, False, 1.0)
                return
            pv = 0.0  # night: many inverters go unavailable
        house = g["grid"] + max(0.0, pv)
        busy, other_kw = self._busy_load()
        house -= other_kw
        on_rooms = []
        rated = 0.0
        for aid, room in self.rooms.items():
            r = reads[aid]
            if not room.airco:
                continue
            if room.conf.get(CONF_POWER):
                house -= r.get("pw") or 0.0  # has its own meter: not part of the estimate
                continue
            if r.get("mode") not in (None, "off"):
                on_rooms.append(aid)
                rated += float(room.conf.get(CONF_RATED_ELEC) or 1.0)
        est, q = self.airco_pw.update(now_ts, now.hour, max(0.0, house), bool(on_rooms), busy, rated or 1.0)
        g["airco_pw"], g["airco_pw_q"] = est, q
        for aid, room in self.rooms.items():
            if not room.airco or room.conf.get(CONF_POWER):
                continue
            r = reads[aid]
            r["pw_est"] = est if aid in on_rooms or q == "uit" else 0.0
            r["pw_q"] = q
            if len(on_rooms) == 1 and aid in on_rooms and q in ("goed", "redelijk"):
                r["pw"] = est  # the learner derives airco activity from this

    # ---------------------------------------------------------------- global inputs
    def read_global(self, now: datetime) -> dict[str, Any]:
        st = self.hass.states.get
        g: dict[str, Any] = {}
        w = st(self.conf.get(CONF_WEATHER)) if self.conf.get(CONF_WEATHER) else None
        o = st(self.conf.get(CONF_OUTDOOR)) if self.conf.get(CONF_OUTDOOR) else None
        To = _f(o.state) if o else None
        if To is None and w is not None:
            To = _f(w.attributes.get("temperature"))
        g["To"] = To
        cloud = None
        if w is not None:
            cloud = _f(w.attributes.get("cloud_coverage"))
            if cloud is None:
                cloud = CONDITION_CLOUDS.get(w.state)
        g["cloud"] = cloud
        # outdoor relative humidity: how fast ice forms on the airco's outdoor unit
        g["RH"] = _f(w.attributes.get("humidity")) if w is not None else None
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        ghi, g3 = irradiance(lat, lon, now, cloud)
        g["ghi"] = ghi
        g["g3"] = g3
        pv_s = st(self.conf.get(CONF_PV)) if self.conf.get(CONF_PV) else None
        g["pv"] = _kw(pv_s)
        grid_s = st(self.conf.get(CONF_GRID)) if self.conf.get(CONF_GRID) else None
        grid = _kw(grid_s)
        if grid is not None and self.conf.get(CONF_GRID_INVERT):
            grid = -grid
        g["grid"] = grid
        pr = st(self.conf.get(CONF_PRICE)) if self.conf.get(CONF_PRICE) else None
        price = _f(pr.state) if pr else None
        if price is not None and pr is not None:
            unit = (pr.attributes.get("unit_of_measurement") or "").lower()
            if "ct" in unit or "cent" in unit or price > 5:
                price /= 100.0
        g["price"] = price if price is not None else float(self.settings["fixed_price"])
        g["price_live"] = price is not None
        pres = self.conf.get(CONF_PRESENCE)
        home = True
        if pres:
            ps = st(pres)
            if ps is not None and ps.state not in BAD:
                if pres.startswith("zone."):
                    home = (_f(ps.state) or 0) > 0
                else:
                    home = ps.state in ("home", "on", "true", "Thuis", "thuis")
        g["home"] = home
        return g

    async def _bootstrap_arrivals(self) -> None:
        """First start: learn earlier home-comings from the recorder history of the presence entity."""
        pres = self.conf.get(CONF_PRESENCE)
        if not pres:
            return
        try:
            from homeassistant.components.recorder import get_instance, history

            start = dt_util.utcnow() - timedelta(days=42)
            states = await get_instance(self.hass).async_add_executor_job(
                history.state_changes_during_period, self.hass, start, None, pres)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("No presence history: %s", err)
            return
        away_ts = None
        for stt in states.get(pres, []):
            if stt.state in BAD:
                continue
            if pres.startswith("zone."):
                home = (_f(stt.state) or 0) > 0
            else:
                home = stt.state in ("home", "on", "true", "Thuis", "thuis")
            ts = stt.last_changed.timestamp()
            if not home and away_ts is None:
                away_ts = ts
            elif home and away_ts is not None:
                self.arrivals.add(ts, ts - away_ts)
                away_ts = None
        if self.arrivals.arrivals:
            _LOGGER.info("Klimaat MPC: %d thuiskomsten uit de geschiedenis geleerd", len(self.arrivals.arrivals))

    def expected_return(self) -> float | None:
        """Learned expected home-coming while everyone is away (None when home / unknown / off)."""
        if self.home or not self.settings.get("expect_return", True):
            return None
        exp = self.arrivals.expect(dt_util.now(), self.away_since)
        return exp.timestamp() if exp else None

    def _presence_update(self, g: dict[str, Any]) -> None:
        if g["home"] != self.home:
            self.home = g["home"]
            if not self.home:
                self.away_since = time.time()
            else:
                self.arrivals.add(time.time(), time.time() - self.away_since)
            for r in self.rooms.values():
                if r.controllable:
                    r.replan = True
                    r.add_log("Iedereen weg: afwezig-temperatuur" if not self.home else "Iemand thuis: terug naar schema",
                              False, "presence")

    async def _fetch_forecast(self) -> None:
        self.forecast_ts = time.time()
        w = self.conf.get(CONF_WEATHER)
        if not w:
            return
        for ftype in ("hourly", "twice_daily", "daily"):
            try:
                resp = await self.hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": w, "type": ftype},
                    blocking=True, return_response=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("forecast %s failed: %s", ftype, err)
                continue
            fc = ((resp or {}).get(w) or {}).get("forecast") or []
            if fc:
                out = []
                for item in fc:
                    dtv = dt_util.parse_datetime(str(item.get("datetime")))
                    if dtv is None:
                        continue
                    cloud = _f(item.get("cloud_coverage"))
                    if cloud is None:
                        cloud = CONDITION_CLOUDS.get(item.get("condition"), 50)
                    out.append({"ts": dtv.timestamp(), "T": _f(item.get("temperature")),
                                "cloud": cloud, "H": _f(item.get("humidity"))})
                out.sort(key=lambda x: x["ts"])
                self.forecast = out
                return

    def _update_prices(self, now: datetime) -> None:
        sens = self.conf.get(CONF_PRICE)
        if not sens:
            self.prices = []
            return
        s = self.hass.states.get(sens)
        if s is None:
            return
        try:
            raw = parse_prices(dict(s.attributes), now)
            self.prices = normalise(raw, _f(s.state), s.attributes.get("unit_of_measurement"), now)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("price parse failed", exc_info=True)
            self.prices = []

    def vacation_until_ts(self) -> float | None:
        """End of the vacation (local "YYYY-MM-DDTHH:MM" or a date) as a timestamp, None = open end."""
        v = str(self.settings.get("vacation_until") or "").strip()
        if not v:
            return None
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                d = datetime.strptime(v, fmt)
            except ValueError:
                continue
            return d.replace(tzinfo=dt_util.get_default_time_zone()).timestamp()
        return None

    def vacation_active(self, ts: float | None = None) -> bool:
        if not self.settings.get("vacation"):
            return False
        until = self.vacation_until_ts()
        return until is None or (ts if ts is not None else time.time()) < until

    def feed_in_now(self) -> float:
        """Value of 1 kWh fed back; switches to `feed_in_price_next` from `feed_in_next_date` on."""
        s = self.settings
        d = str(s.get("feed_in_next_date") or "").strip()
        if d:
            try:
                if dt_util.now().date() >= datetime.strptime(d, "%Y-%m-%d").date():
                    return float(s.get("feed_in_price_next", s["feed_in_price"]))
            except ValueError:
                pass
        return float(s["feed_in_price"])

    def forecast_at(self, ts: float, key: str, fallback: float | None) -> float | None:
        fc = self.forecast
        if not fc:
            return fallback
        if ts <= fc[0]["ts"]:
            return fc[0][key] if fc[0][key] is not None else fallback
        for a, b in zip(fc, fc[1:]):
            if a["ts"] <= ts < b["ts"]:
                if a[key] is None or b[key] is None:
                    return a[key] if a[key] is not None else fallback
                w = (ts - a["ts"]) / max(1.0, b["ts"] - a["ts"])
                return a[key] + w * (b[key] - a[key])
        return fc[-1][key] if fc[-1][key] is not None else fallback

    def build_inputs(self, now: datetime, g: dict[str, Any]) -> dict[str, Any]:
        """Per-step forecasts shared by all rooms."""
        t0 = now.timestamp()
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        To_now = g["To"] if g["To"] is not None else 10.0
        tout, g3, ghi_l, pv_l, price, base, rh = [], [], [], [], [], [], []
        fixed = float(self.settings["fixed_price"])
        cur_price = g["price"]
        for k in range(HORIZON):
            ts = t0 + k * STEP_S
            when = dt_util.as_local(dt_util.utc_from_timestamp(ts))
            fT = self.forecast_at(ts, "T", To_now)
            # blend the first hours from the measured value towards the forecast
            if k < 12 and fT is not None:
                fc0 = self.forecast_at(t0, "T", To_now)
                fT = fT + (To_now - (fc0 if fc0 is not None else To_now)) * (1 - k / 12)
            tout.append(fT if fT is not None else To_now)
            h = g.get("RH") if k == 0 else self.forecast_at(ts, "H", g.get("RH"))
            rh.append(h)
            cloud = self.forecast_at(ts, "cloud", g["cloud"] if g["cloud"] is not None else 50)
            if k == 0 and g["cloud"] is not None:
                cloud = g["cloud"]
            ghi, gg = irradiance(lat, lon, when, cloud)
            g3.append(gg)
            ghi_l.append(ghi)
            pv_l.append(self.pv.forecast(when.hour, ghi, k * STEP_S / 3600))
            base.append(self.base_load_at(when.hour))
            if self.prices:
                price.append(price_at(self.prices, when, cur_price if k == 0 else fixed))
            else:
                price.append(cur_price)
        return {"t0": t0, "tout": tout, "g3": g3, "ghi": ghi_l, "pv": pv_l, "price": price, "base": base,
                "rh": rh}

    def base_load_at(self, hour: int) -> float:
        """Household load without the airco for an hour of the day (for the PV surplus).
        Learned average (P1 + PV - airco) once there are enough measurements in that hour; until
        then the learned standby of the house (minutes with the airco off), else the setting."""
        return self.base_load_info(hour)[0]

    def base_load_info(self, hour: int) -> tuple[float, str]:
        if self.conf.get(CONF_GRID):
            e = self.pv.base[hour]
            if e.count >= BASE_MIN_N:
                return e.value, "geleerd"
            b = self.airco_pw.base_h[hour] if self.airco_pw.base_n[hour] >= 3 else None
            if b is not None:
                return b, "rust"
        return float(self.settings["base_load_kw"]), "instelling"

    # ---------------------------------------------------------------- learning
    def _learn_global(self, now: datetime, g: dict[str, Any], reads: dict[str, dict[str, Any]]) -> None:
        pv = g["pv"]
        if pv is not None:
            self.pv.learn(now.hour, g["ghi"], max(0.0, pv))
        elif (g.get("ghi") or 0) <= 5 or not self.conf.get(CONF_PV):
            pv = 0.0  # night (many inverters go unavailable) or no panels
        if pv is None or g.get("grid") is None:
            return
        # the rest of the house = P1 + PV - airco. Only learn it when the airco part is known: an
        # airco that runs with unknown power would be counted as household load (and make the PV
        # surplus look much smaller than it is). Aircos without their own meter: the P1 estimate,
        # which is the total of all running ones (count it once).
        airco_kw = 0.0
        est_used = False
        for aid, room in self.rooms.items():
            r = reads.get(aid)
            if not room.airco or not r:
                continue
            if room.conf.get(CONF_POWER) and r.get("pw") is not None:
                airco_kw += r["pw"]
                continue
            if r.get("mode") in (None, "off") or r.get("pw_q") == "uit":
                continue
            if r.get("pw_q") in ("goed", "redelijk", "grof") and g.get("airco_pw") is not None:
                if not est_used:
                    airco_kw += g["airco_pw"]
                    est_used = True
                continue
            return
        self.pv.learn_base(now.hour, max(0.0, pv + g["grid"] - airco_kw))

    def _sample_room(self, room: Room, r: dict[str, Any], g: dict[str, Any], now: datetime, bucket: int) -> None:
        if r["T"] is None:
            return
        t = bucket * SAMPLE_S
        s = {
            "t": t, "T": r["T"], "H": r["H"], "To": g["To"], "g": g["g3"], "ghi": g["ghi"],
            "sp": r["sp"] if room.airco else None, "mode": r["mode"] if room.airco else "off",
            "act": r["act"], "cv": r["cv"], "pw": r["pw"], "win": r["win"],
            "st": 1 if room.steady.get("active") or (room.locked or {}).get("warm") else 0,
            "fq": 1 if room.airco and _is_quiet((r.get("attrs") or {}).get("fan_mode")) else 0,
            "df": 1 if room.airco and room.defrost.active(t) else 0,
            "cvr": 1 if not r["cv"] and room.cv_last_on and t - room.cv_last_on < 2700 else 0,
        }
        prev = room.samples[-1] if room.samples else None
        room.samples.append(s)
        rated = float(room.conf.get(CONF_RATED_ELEC) or 1.0)
        if g["To"] is not None:
            try:
                room.last_learn = learn_step(room.model, list(room.samples), rated)
                if bucket % 3 == 0 and room.airco:
                    res = offset_step(room.model, list(room.samples), rated)
                    if res:
                        room.last_learn["offset"] = res
            except Exception:  # noqa: BLE001
                _LOGGER.exception("learning failed for %s", room.name)
        # predictions made with constant airco settings are void once someone changes them
        if prev is not None and (prev.get("sp") != s["sp"] or prev.get("mode") != s["mode"]):
            room.pending = [p for p in room.pending if p.get("src") != "baseline"]
        room.pending = score_predictions(room.model, room.pending, t, r["T"])
        target = room.target_now() if room.controllable else None
        planned = None
        if room.plan and room.plan.get("ok"):
            planned = room.plan["teff"][0]
        room.history.append([
            int(t), r["T"], r["H"], g["To"], s["sp"], target, planned,
            ACT_CODE.get(r["act"], 0) if r["act"] in ACT_CODE else 0, r["cv"],
            None if g["pv"] is None else round(g["pv"], 3), round(g["price"], 4),
            None if r["pw"] is None else round(r["pw"], 3),
        ])
        cutoff = t - HISTORY_DAYS * 86400
        if room.history and room.history[0][0] < cutoff:
            room.history = [h for h in room.history if h[0] >= cutoff]

    # ---------------------------------------------------------------- planning
    async def _plan_room(self, room: Room, now: datetime, g: dict[str, Any], r: dict[str, Any]) -> None:
        if r["T"] is None:
            room.plan = {"ok": False, "reason": "geen temperatuur"}
            return
        inputs = self.build_inputs(now, g)
        rs = room.settings
        gs = self.settings
        vac_since = gs.get("vacation_since") if gs.get("vacation") else None
        if gs.get("vacation") and vac_since is None:
            vac_since = time.time()
        segs = build_segments(now, HORIZON, STEP_S, rs, gs, self.home, self.away_since, vac_since, room.override,
                              self.vacation_until_ts() if vac_since is not None else None,
                              self.expected_return())
        adapt_cooling(segs, inputs["tout"], rs)
        n_air = max(1, sum(1 for x in self.rooms.values() if x.airco))
        surplus = [max(0.0, p - b) / n_air for p, b in zip(inputs["pv"], inputs["base"])]
        if self.conf.get(CONF_PV) is None:
            surplus = [0.0] * HORIZON
        params = room.model.params()
        To0 = inputs["tout"][0]
        if room.airco and r["sp"] is not None and r["mode"] in ("auto", "heat", "cool"):
            reg = "cool" if r["mode"] == "cool" else ("heat" if r["mode"] == "heat" else
                                                     ("heat" if r["T"] < r["sp"] + 0.5 else "cool"))
            baseline = {"teff": room.model.offset.achieved(r["sp"], To0, reg,
                                                           _is_quiet((r.get("attrs") or {}).get("fan_mode"))),
                        "mode": r["mode"]}
        else:
            baseline = {"teff": None, "mode": "off"}
        fixed_boost = None
        if room.locked and room.locked.get("mode") == "auto":
            # locked before v0.4 on the airco's own auto mode: plan again and re-apply as heat/cool
            room.locked = None
        lk = room.locked
        if lk and lk.get("boost") and lk.get("boost_end") and lk["boost_end"] > time.time():
            fixed_boost = {"start": 0, "end": int(math.ceil((lk["boost_end"] - time.time()) / STEP_S)),
                           "delta": lk["boost"]}
        lk_teff = lk.get("teff") if lk else None
        st = room.steady
        if lk and st.get("active") and st.get("key") == lk.get("key") and lk.get("mode") == "heat":
            # Constant draaien holds the room on the target with its own (higher) setting: predict
            # with that, not with the planned setting it replaced (seen: 18.5 planned, airco on 23,
            # room steady on 20.15, prediction 19.4)
            tgt = room.target_now()
            if tgt is not None:
                lk_teff = tgt
        init_state = {"heating": "heat", "cooling": "cool"}.get(r["act"] or "", "idle")
        prob = {
            "n": HORIZON, "dt": STEP_S / 3600, "t0": inputs["t0"], "step_s": STEP_S, "T0": r["T"],
            "tout": inputs["tout"], "g3": inputs["g3"], "surplus": surplus, "price": inputs["price"],
            "feed_in": self.feed_in_now(), "gas_price": float(gs["gas_price"]),
            "cv_eff": float(gs["cv_efficiency"]),
            "segments": segs,
            "locked": ({"key": lk["key"], "teff": lk_teff, "mode": lk.get("mode"),
                        "boost_delta": lk.get("boost") or 0.0} if lk else None),
            "fixed_boost": fixed_boost,
            "room_mode": rs["room_mode"], "setback_mode": rs["setback_mode"],
            "has_airco": bool(room.airco), "has_cv": bool(room.cv),
            "cv_strategy": rs["cv_strategy"], "cv_primary_below": float(rs["cv_primary_below"]),
            "preheat_max_steps": int(float(rs["preheat_max"]) // 15),
            "coast_max_steps": int(float(rs["coast_max"]) // 15),
            "max_changes": int(rs["max_changes"]),
            "switch_penalty": float(gs["switch_penalty"]),
            "comfort_weight": float(gs["comfort_weight"]), "comfort_tol": float(rs["comfort_tol"]),
            "solar_boost": bool(gs["solar_boost"]) and self.conf.get(CONF_PV) is not None,
            "max_boost": float(gs["max_boost"]),
            "params": params, "init_state": init_state, "init_cv": bool(r["cv"]),
            "night_quiet": bool(room.airco) and _is_quiet(rs.get("night_fan") or "low"),
            "use_cop": bool(rs.get("use_cop")),
            # expected capacity lost to defrosting, from outdoor temperature + humidity
            # (at full power, as when warming up; the capacity only matters there)
            "df_loss": ([room.defrost.loss(to, h) for to, h in zip(inputs["tout"], inputs["rh"])]
                        if room.airco else None),
            # an airco that keeps the room at temperature ices up slower
            "df_steady": (room.defrost.loss_ratio(inputs["tout"][0], inputs["rh"][0])
                          if room.airco and inputs["tout"] else 0.45),
            "baseline": baseline,
        }
        room.planning = True
        try:
            plan = await self.hass.async_add_executor_job(optimise, prob)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("MPC failed for %s", room.name)
            plan = {"ok": False, "reason": "optimalisatie mislukt"}
        finally:
            room.planning = False
        plan["segments"] = segs
        room.plan = plan
        room.plan_inputs = inputs
        room.plan_ts = time.time()
        room.replan = False
        if plan.get("ok"):
            src = "plan" if self.settings["active_control"] else "baseline"
            traj = plan["T"] if src == "plan" else plan["baseline_T"]
            if src == "baseline" and baseline["teff"] is None and room.airco:
                traj = plan["baseline_T"]
            for h, k in (("1h", 4), ("3h", 12), ("6h", 24)):
                if k < len(traj):
                    room.pending.append({"ts": inputs["t0"] + k * STEP_S, "T": traj[k], "h": h, "src": src})
            room.pending = room.pending[-80:]

    # ---------------------------------------------------------------- control
    def _due_event(self, room: Room, now_ts: float) -> dict[str, Any] | None:
        plan = room.plan
        if not plan or not plan.get("ok"):
            return None
        due = None
        for ev in plan["events"]:
            if ev["ts"] <= now_ts + 30:
                due = ev
            else:
                break
        return due

    async def _control_room(self, room: Room, r: dict[str, Any], now_ts: float) -> None:
        active = bool(self.settings["active_control"]) and bool(room.settings.get("control", True))
        ev = self._due_event(room, now_ts)
        if ev is None:
            return
        lk = room.locked
        # --- manual change on the airco itself (remote / app) -> pause
        if active and room.airco and room.last_cmd and r["available"]:
            lc = room.last_cmd
            sp_changed = lc.get("sp") is not None and r["sp"] is not None and abs(r["sp"] - lc["sp"]) > 0.05
            mode_changed = lc.get("mode") is not None and r["mode"] is not None and r["mode"] != lc["mode"]
            waiting = False
            if not (sp_changed or mode_changed):
                lc["acked"] = True
                room.cmd_retries = 0
            elif not lc.get("acked", True):
                # cloud integrations (AUX) can take 10+ minutes to show a new setting: while the
                # airco still shows the setting from before our command, keep waiting
                pre = lc.get("pre") or {}
                still_pre = (r["mode"] == pre.get("mode") and (
                    pre.get("sp") is None or r["sp"] is None or abs(r["sp"] - pre["sp"]) <= 0.05))
                if still_pre:
                    waiting = True
                    if now_ts - lc.get("ts", 0) > 1200:
                        if room.cmd_retries < 1:
                            room.cmd_retries += 1
                            room.add_log("Airco heeft de instelling na 20 min nog niet overgenomen: opnieuw sturen",
                                         False, "info")
                            room.locked = lk = None
                        else:
                            room.add_log("Airco neemt de instelling niet over (cloud?)", False, "error")
                            lc["acked"] = True  # stop waiting; do not resend forever
            if not waiting and now_ts - lc.get("ts", 0) > 120:
                if (sp_changed or mode_changed) and room.manual_until < now_ts:
                    room.manual_until = now_ts + 60 * float(self.settings["override_minutes"])
                    room.last_cmd = {}
                    room.add_log("Airco handmatig gewijzigd: MPC pauzeert "
                                 f"{int(self.settings['override_minutes'])} min", False, "user")
        if room.manual_until and room.manual_until <= now_ts:
            room.manual_until = 0
            room.locked = None
            lk = None
            room.add_log("Handmatige pauze voorbij: plan wordt weer gevolgd", False, "info")
            await self._reset_fan(room)
        paused = room.manual_until > now_ts

        # --- after a restart: the restored lock may not match the airco (changed while HA was down,
        # or a command that never arrived). Re-apply once instead of waiting for the next segment.
        if active and not room.synced and room.airco and r["available"] and lk and not paused \
                and not room.steady.get("active"):
            room.synced = True
            lsp, lmode = lk.get("sp"), lk.get("mode")
            if lk.get("warm") or lk.get("warm_done") is not None:
                lsp = lk.get("warm_sp", lsp)
            if lk.get("floor") or lk.get("float"):
                lmode = "off"  # deliberately off (night floor / free float)
            if lmode == "off" and r["mode"] not in ("off", None):
                room.add_log("Airco wijkt na herstart af van het plan: opnieuw instellen", False, "info")
                room.locked = lk = None
            elif lmode not in (None, "off") and (
                    r["mode"] != _airco_mode(self._mode_for(room, lmode))
                    or (lsp is not None and (r["sp"] is None or abs(r["sp"] - lsp) > 0.05))):
                room.add_log("Airco wijkt na herstart af van het plan: opnieuw instellen", False, "info")
                room.locked = lk = None
        elif r["available"]:
            room.synced = True

        # --- segment transitions (the only planned moments the airco is touched)
        ev_state = (ev["key"], bool(ev.get("boost")))
        lk_state = (lk["key"], bool(lk.get("boost"))) if lk else None
        if ev_state != lk_state and not paused and room.steady.get("active") \
                and ev["key"] == room.steady.get("key") and lk is not None:
            # replanned boost inside the same day segment: "Constant draaien" keeps the airco as is
            lk.update({"boost": ev.get("boost") or 0.0, "boost_end": ev.get("boost_end")})
            lk_state = ev_state
        if ev_state != lk_state and not paused:
            seg = next((s for s in room.plan.get("segments", []) if s["key"] == ev["key"]), None)
            # same segment, only the plan detail changed (boost replanned, e.g. after a restart):
            # a warm-up that was running keeps running until its normal end
            prev_warm = bool(lk and lk.get("key") == ev["key"] and lk.get("warm"))
            prev_float = bool(lk and lk.get("float"))
            room.locked = {
                "key": ev["key"], "kind": ev["kind"], "teff": ev.get("base", ev["teff"]), "mode": ev["mode"],
                "boost": ev.get("boost") or 0.0, "boost_end": ev.get("boost_end"),
                "target": seg["target"] if seg else None,
                "high": seg.get("high") if seg else None, "ts": now_ts,
            }
            sp = room.round_sp(ev["sp"]) if ev.get("sp") is not None else None
            room.locked["sp"] = sp
            txt = self._describe(room, ev, sp)
            # night/away with "MPC mag airco uitzetten": while the room is warmer than the planned
            # night level the airco would only idle on its setpoint, so switch it off (it really
            # saves energy, and free cooling is what the model learns the house from); it comes
            # back on at the night level (see _floor_watch)
            floor = (ev["kind"] == "setback" and ev["mode"] == "heat" and sp is not None
                     and room.settings.get("setback_mode") == "optimal" and ev.get("teff") is not None
                     and r["T"] is not None and r["T"] > float(ev["teff"]) + 0.3)
            if floor:
                room.locked["floor"] = True
                room.locked["floor_used"] = True
                txt = self._describe(room, dict(ev, mode="off"), None) + \
                    f" (weer aan op heat {sp:.1f} °C zodra de kamer {float(ev['teff']):.1f} °C is)"
            send_sp = sp
            keep_float = (prev_float and active and not floor and room.airco and r["T"] is not None
                          and self._float_ok(room, room.locked, r, now_ts, margin=0.15))
            if keep_float:
                # the house still holds itself in the new period: no beep, the airco simply stays off
                room.locked["float"] = True
                txt += " — airco blijft uit: het huis blijft vanzelf op temperatuur"
            wt = None if keep_float else self._warm_target(room, room.locked)
            sg = _sgn(room.locked)
            if (active and not floor and wt is not None and r["T"] is not None and room.airco
                    and (sg * (wt - r["T"]) >= WARM_START or (prev_warm and sg * (wt - r["T"]) > WARM_END))):
                # day segment / pre-heat (pre-cool) while the room is still far from the day temperature:
                # run on a high (low) setting first (the planned one is a steady-state setting)
                send_sp = self._warm_sp(room, room.locked)
                room.locked.update({"warm": True, "warm_sp": send_sp})
                txt += (f" — {_warm_word(sg)}: eerst airco {send_sp:.1f} °C tot de kamer "
                        f"{wt - sg * WARM_END:.1f} °C is")
            if room.airco:
                if active and keep_float:
                    room.add_log(txt, True, "plan")
                elif active:
                    changed = await self._airco_call(room, sp=None if floor else send_sp,
                                                     mode="off" if floor else ev["mode"])
                    if changed:
                        room.changes.append(now_ts)
                    room.add_log(txt, True, "plan")
                else:
                    differs = (sp is not None and (r["sp"] is None or abs(r["sp"] - sp) > 0.05)) or \
                              (_airco_mode(self._mode_for(room, ev["mode"])) != r["mode"])
                    room.add_log(("Zou instellen: " if differs else "Komt overeen met huidige instelling: ") + txt,
                                 False, "advice")
            room.emerg_since = None
            room.replan = True
            lk = room.locked

        # --- late night-off: the transition did not switch off (room was not yet clearly warmer,
        # restart, "Constant draaien" handing over), but the room is well above the night level:
        # the airco only idles/pulses on its setpoint, so switch it off once per segment
        if (lk and not lk.get("floor") and not lk.get("floor_used") and not paused and room.airco
                and lk.get("kind") == "setback" and lk.get("mode") == "heat" and lk.get("sp") is not None
                and lk.get("teff") is not None and room.settings.get("setback_mode") == "optimal"
                and r["T"] is not None and r["mode"] == "heat" and now_ts - float(lk.get("ts") or 0) > 600):
            if r["T"] > float(lk["teff"]) + 0.6:
                lk.setdefault("warm_since", now_ts)
                if now_ts - lk["warm_since"] >= 1200:
                    lk["floor"] = True
                    lk["floor_used"] = True
                    txt = (f"Kamer {r['T']:.1f} °C is ruim boven het nachtniveau → airco uit "
                           f"(weer aan op heat {lk['sp']:.1f} °C zodra de kamer {float(lk['teff']):.1f} °C is)")
                    if active:
                        if await self._airco_call(room, sp=None, mode="off"):
                            room.changes.append(now_ts)
                        room.add_log(txt, True, "plan")
                    else:
                        room.add_log("Zou instellen: " + txt, False, "advice")
                    room.replan = True
            else:
                lk.pop("warm_since", None)

        # --- night off until the night level is reached, then heat on that level (one more beep)
        if lk and lk.get("floor") and not paused and r["T"] is not None and room.airco:
            if r["T"] <= float(lk["teff"]) + 0.1:
                lk["floor"] = False
                txt = (f"Kamer {r['T']:.1f} °C heeft de nachttemperatuur bereikt → airco heat "
                       f"{lk['sp']:.1f} °C")
                if active:
                    if await self._airco_call(room, sp=lk["sp"], mode="heat"):
                        room.changes.append(now_ts)
                    room.add_log(txt, True, "plan")
                else:
                    room.add_log("Zou instellen: " + txt, False, "advice")
                room.replan = True

        # --- free float: outside temperature + sun keep the room within the limits by themselves
        # -> airco off (not counted as a change), back on when the room nears a limit
        floating = False
        if room.airco and lk:
            floating = await self._free_float(room, r, now_ts, active, lk, paused)
            lk = room.locked

        # --- warm-up: well below the day temperature -> high setting until (almost) there
        if room.airco and lk and not room.steady.get("active") and not floating:
            await self._warmup(room, r, now_ts, active, lk, paused)

        # --- "Constant draaien" (optional): owns the airco while it is active
        steady = False
        if room.airco and not floating:
            steady = await self._steady(room, r, now_ts, active, room.locked, paused)
        elif floating:
            room.steady_wait = "wacht: airco uit, het huis blijft vanzelf op temperatuur"

        # --- fan speed outside Constant draaien: quiet at night, auto during the day / pre-heat
        if room.airco and not steady and not floating and active and not paused and lk:
            await self._fan_policy(room, r, now_ts, lk)

        # --- emergency correction with wide hysteresis (not while warming up: that is the correction)
        if not steady and not floating and lk and r["T"] is not None and not paused and room.airco \
                and lk.get("teff") is not None and not lk.get("warm") and lk.get("warm_done") is None:
            await self._emergency(room, r, now_ts, active)

        # --- CV (may switch freely, it does not beep)
        if room.cv:
            await self._control_cv(room, r, now_ts, active)

    # ================================================================ free float
    @staticmethod
    def _float_bounds(room: Room) -> tuple[float | None, float | None]:
        """Comfort limits the room may float between without airco (None = no limit that side)."""
        rm = room.settings.get("room_mode")
        if rm == "cool":
            return None, _cool_target(room)
        lo = room.target_now()
        hi = room.high_now() if rm == "auto" else None
        return lo, hi

    def _float_ok(self, room: Room, lk: dict[str, Any], r: dict[str, Any], now_ts: float,
                  margin: float = 0.3) -> bool:
        """The room is inside the limits now and the forecast without airco stays inside them for the
        rest of this period (at most 3 h, at least 30 min ahead)."""
        if lk.get("mode") not in ("heat", "cool") or lk.get("warm") or lk.get("boost") or r.get("cv"):
            return False
        kind = lk.get("kind")
        if kind != "occupied" and not (kind == "setback" and lk.get("mode") == "cool"
                                       and room.settings.get("setback_mode") == "optimal"):
            return False
        T = r.get("T")
        lo, hi = self._float_bounds(room)
        if T is None or (lo is None and hi is None):
            return False
        if (lo is not None and T < lo + margin) or (hi is not None and T > hi - margin):
            return False
        plan, inp = room.plan or {}, room.plan_inputs or {}
        ft, t0 = plan.get("free_T"), inp.get("t0")
        if not plan.get("ok") or not ft or t0 is None or not 0 <= now_ts - t0 <= 1800:
            return False
        k0 = int((now_ts - t0) // STEP_S)
        seg = next((x for x in plan.get("segments") or [] if x["key"] == lk.get("key")), None)
        end = min(k0 + 12, seg["end"] if seg else k0 + 12)
        if end - k0 < 2:
            return False
        # the forecast starts at the planned temperature: shift it to the measured one
        shift = T - ft[k0]
        fc = [v + shift for v in ft[k0:end + 1]]
        return all((lo is None or v >= lo + 0.15) and (hi is None or v <= hi - 0.15) for v in fc)

    async def _free_float(self, room: Room, r: dict[str, Any], now_ts: float, active: bool,
                          lk: dict[str, Any], paused: bool) -> bool:
        """'Vrij zweven': the airco is off while the house holds itself between the comfort limits
        (spring/autumn, a sunny winter day, a mild summer evening). Switching off and back on is not
        counted as a change. Returns True while floating."""
        rs = room.settings
        T = r.get("T")
        lo, hi = self._float_bounds(room)
        if lk.get("float"):
            if paused or not active:
                lk["float"] = False  # the user (or observe mode) has the airco now
                return False
            need = None
            if not rs.get("free_float", True):
                need = lk.get("mode")
            elif T is not None and lo is not None and T <= lo + 0.1:
                need = "heat"
            elif T is not None and hi is not None and T >= hi - 0.1:
                need = "cool"
            if need is None:
                return True
            lk["float"] = False
            lk["float_block"] = now_ts + 3600  # do not hop on/off: try again after an hour at the earliest
            To = r.get("To") or (self.global_now.get("To") or 10.0)
            if need == lk.get("mode") and lk.get("sp") is not None:
                sp = lk["sp"]
            else:
                # e.g. an auto room that floated from heating up to the upper limit: cool now
                lim = hi if need == "cool" else lo
                sp = room.round_sp(room.model.offset.setpoint_for(lim, To, need))
                lk.update({"mode": need, "teff": lim, "sp": sp})
            why = ("instelling uitgezet" if not rs.get("free_float", True)
                   else f"kamer {T:.1f} °C nadert de {'ondergrens' if need == 'heat' else 'bovengrens'}")
            await self._airco_call(room, sp=sp, mode=need)
            room.add_log(f"Vrij zweven klaar ({why}) → airco {need} {sp:.1f} °C (telt niet als wijziging)",
                         True, "plan")
            room.replan = True
            return False
        if paused or not active or not rs.get("free_float", True) or now_ts < float(lk.get("float_block") or 0) \
                or r.get("mode") in ("off", None) or lk.get("floor"):
            lk.pop("float_since", None)
            return False
        if not self._float_ok(room, lk, r, now_ts):
            lk.pop("float_since", None)
            return False
        lk.setdefault("float_since", now_ts)
        if now_ts - float(lk["float_since"]) < 900:
            return False  # must hold for 15 min (not on one lucky forecast)
        lk.pop("float_since", None)
        if room.steady.get("active"):
            await self._steady_stop(room, "het huis blijft vanzelf op temperatuur", active, False, False)
        lk["float"] = True
        await self._airco_call(room, sp=None, mode="off")
        To = (self.global_now or {}).get("To")
        lim = " en ".join(x for x in (f"boven {lo:.1f}" if lo is not None else "",
                                      f"onder {hi:.1f}" if hi is not None else "") if x)
        room.add_log(f"Het huis blijft vanzelf {lim} °C"
                     + (f" (buiten {To:.0f} °C)" if To is not None else "")
                     + " → airco uit (vrij zweven, telt niet als wijziging)", True, "plan")
        room.replan = True
        self.notify()
        return True

    # ================================================================ warm-up
    @staticmethod
    def _warm_target(room: Room, lk: dict[str, Any] | None) -> float | None:
        """Day temperature to warm up (cool down) to, or None when it does not apply (night, off)."""
        if not lk or lk.get("kind") != "occupied" or lk.get("mode") not in ("heat", "cool") or lk.get("sp") is None:
            return None
        if lk.get("mode") == "cool":
            return _cool_target(room)
        return room.target_now()

    @staticmethod
    def _warm_sp(room: Room, lk: dict[str, Any]) -> float:
        """High setting while warming up: the airco runs flat out instead of throttling on its own
        (warmer) sensor long before the room is warm. The Constant draaien setting (default 23 °C),
        at least 2 K above the planned setting."""
        rs = room.settings
        if lk.get("mode") == "cool":
            # mirror image: a low setting (Constant draaien cooling setting, default 20 °C), at least
            # 2 K below the planned one
            return room.round_sp(min(float(rs.get("steady_sp_cool") or 20.0), float(lk["sp"]) - 2.0))
        return room.round_sp(max(float(rs.get("steady_sp") or 23.0), float(lk["sp"]) + 2.0))

    async def _warm_restore(self, room: Room, lk: dict[str, Any], now_ts: float, active: bool, why: str) -> None:
        lk["warm"] = False
        lk["warm_done"] = None
        mode = "cool" if lk.get("mode") == "cool" else "heat"
        txt = f"{why} → airco terug naar {mode} {lk['sp']:.1f} °C"
        if active:
            if await self._airco_call(room, sp=lk["sp"], mode=mode):
                room.changes.append(now_ts)
            room.add_log(txt, True, "plan")
        room.replan = True

    async def _warmup(self, room: Room, r: dict[str, Any], now_ts: float, active: bool,
                      lk: dict[str, Any], paused: bool) -> None:
        """Warm-up. The planned day setting is a steady-state one: during warm-up the airco's own
        sensor (high on the wall) is already well above the room temperature, so on that setting it
        throttles long before the room is warm (seen: setting 18.5 -> room stuck at 19.5 instead of
        20). So while the room is clearly below the day temperature (pre-heat, after a defrost, door
        open) the airco runs on a high setting with the fan on auto until the room is almost warm;
        then Constant draaien takes over (when on), or the planned setting comes back.
        Started by the segment transition or after 10 min well below the day temperature."""
        T = r.get("T")
        if paused or T is None or not active:
            return
        wt = self._warm_target(room, lk)
        sg = _sgn(lk)
        mode = "cool" if sg < 0 else "heat"
        word = _warm_word(sg)
        gap = None if wt is None else sg * (wt - T)  # > 0: still to warm up (cool down)
        if lk.get("warm"):
            if wt is None:
                lk["warm"] = False
                return
            if r.get("mode") not in (mode, None):
                # cloud airco's (AUX) still report "off" for minutes after being switched on: only a
                # mode that stays different (someone switched it off / to cool) ends the warm-up
                lk.setdefault("warm_off_since", now_ts)
                if now_ts - float(lk["warm_off_since"]) > 900:
                    lk["warm"] = False
                    lk.pop("warm_off_since", None)
                return
            lk.pop("warm_off_since", None)
            if gap <= WARM_END:
                if room.settings.get("steady_mode"):
                    # leave the high setting: Constant draaien starts from here (one beep less)
                    lk["warm"] = False
                    lk["warm_done"] = now_ts
                    room.add_log(f"{word.capitalize()} klaar: kamer {T:.1f} °C → Constant draaien neemt het over",
                                 False, "info")
                else:
                    await self._warm_restore(room, lk, now_ts, active, f"{word.capitalize()} klaar: kamer {T:.1f} °C")
            return
        if lk.get("warm_done") is not None:
            if wt is not None and gap >= 0.5 and r.get("mode") == mode and \
                    (r.get("sp") is None or sg * (r["sp"] - float(lk.get("warm_sp") or 0)) >= -0.05):
                # the room fell back right after the warm-up (a defrost, a door): the airco is still on
                # the high setting, so simply keep warming instead of giving up on the hand-over
                lk["warm"] = True
                lk["warm_done"] = None
                room.add_log(f"Kamer {'zakt' if sg > 0 else 'stijgt'} terug naar {T:.1f} °C"
                             f"{' (ontdooien?)' if sg > 0 else ''} → blijft {word}", False, "info")
                return
            # Constant draaien did not take over (yet): do not keep blowing on the high setting
            if wt is None or gap < -0.3 or now_ts - float(lk["warm_done"]) > 1200:
                await self._warm_restore(room, lk, now_ts, active, f"{word.capitalize()} klaar: kamer {T:.1f} °C")
            return
        # well below the day temperature (10 min), or stuck a little below it: the planned setting
        # does not get the room there (20 min without rising)
        far = wt is not None and gap >= WARM_START
        stuck = False
        if wt is not None and not far and gap >= 0.3:
            old = [s["T"] for s in room.samples if s.get("T") is not None and now_ts - 1500 <= s["t"] <= now_ts - 1100]
            stuck = bool(old) and sg * (T - old[0]) < 0.1
        if wt is None or r.get("mode") != mode or not (far or stuck):
            lk.pop("wcold_since", None)
            return
        lk.setdefault("wcold_since", now_ts)
        if now_ts - float(lk["wcold_since"]) < (600 if far else 1200):
            return
        # warm-up / Constant draaien replace a day of cycling: a looser limit than corrections
        if room.changes_24h() >= int(room.settings["max_changes"]) + 6:
            return
        wsp = self._warm_sp(room, lk)
        lk.update({"warm": True, "warm_sp": wsp})
        lk.pop("wcold_since", None)
        if await self._airco_call(room, sp=wsp, mode=mode):
            room.changes.append(now_ts)
        side = ("onder" if sg > 0 else "boven")
        room.add_log(f"Kamer {T:.1f} °C {'ligt ruim ' + side if far else 'blijft hangen ' + side} {wt:.1f} °C "
                     f"→ {word}: airco {mode} {wsp:.1f} °C "
                     f"tot de kamer {wt - sg * WARM_END:.1f} °C is", True, "plan")
        room.replan = True

    async def _fan_policy(self, room: Room, r: dict[str, Any], now_ts: float, lk: dict[str, Any]) -> None:
        """Night/away: the chosen quiet fan (default low). Day and pre-heat: auto (full power when
        needed). When the room drops 0.3 K below the night temperature (the real minimum), first the
        setting goes up with the quiet fan; still too cold 45 min later, no correction possible
        right now, or the room far too cold -> fan on auto
        for the rest of that night segment. A fan speed the
        user chose in HomeKit (fan_until) is left alone. Retried at most every 15 min, because a
        cloud airco that was (just) off ignores a fan command."""
        if room.fan_until > now_ts or r.get("mode") not in ("heat", "cool"):
            return
        night = lk.get("kind") in ("setback", "vacation")
        want = "auto"
        if night:
            want = str(room.settings.get("night_fan") or "low")
            # the night/away temperature is the real minimum (the planned level may lie higher)
            lim = float(self.settings["vacation_temp"]) if lk.get("kind") == "vacation" \
                else float(room.settings["night_temp"])
            if r.get("T") is not None and lk.get("mode") == "heat" and r["T"] < lim - 0.3:
                lk.setdefault("cold_since", now_ts)
                # first a higher setting with the quiet fan (correction in _emergency); the fan goes
                # harder when the room is still too cold 45 min after that correction, when no
                # correction is possible now (just had one / too many changes today) or when the
                # room is far too cold
                fix = lk.get("cold_fix_ts")
                cold_for = now_ts - lk["cold_since"]
                rs = room.settings
                blocked = (now_ts - room.last_emergency < 60 * float(rs["emergency_interval"])
                           or room.changes_24h() >= int(rs["max_changes"]) + 2)
                if fix is not None and fix >= lk["cold_since"]:
                    tried = now_ts - fix >= 2700
                else:
                    tried = cold_for >= 1200 and blocked
                tried = tried or r["T"] < lim - 1.0 or cold_for >= 5400
                if tried and not lk.get("fan_boost"):
                    lk["fan_boost"] = True
                    room.add_log(f"Kamer {r['T']:.1f} °C zakt onder de nachttemperatuur ({lim:.1f} °C) "
                                 "→ ventilator op automatisch (meer vermogen)", True, "plan")
            else:
                lk.pop("cold_since", None)
            if lk.get("fan_boost"):
                want = "auto"
        fan = self._fan_name(room, want)
        cur = (r.get("attrs") or {}).get("fan_mode")
        if fan is None or cur is None or cur == fan:
            return
        key = (lk.get("key"), fan)
        if room.fan_policy_last == key and now_ts - room.fan_policy_ts < 900:
            return
        room.fan_policy_last, room.fan_policy_ts = key, now_ts
        if await self._set_fan(room, fan):
            room.changes.append(now_ts)
            room.add_log(f"Ventilator {fan}" + (" (nacht, stiller)" if night and want != "auto" else ""), True, "plan")

    # ================================================================ "Constant draaien"
    def _fan_modes(self, room: Room) -> list[str]:
        a = self.hass.states.get(room.airco) if room.airco else None
        return [str(m) for m in (a.attributes.get("fan_modes") or [])] if a else []

    def _fan_name(self, room: Room, want: str) -> str | None:
        """The airco's own name for a fan speed (case-insensitive), or None."""
        for m in self._fan_modes(room):
            if m.lower() == want.lower():
                return m
        return None

    async def _set_fan(self, room: Room, fan: str | None) -> bool:
        if not fan or not room.airco:
            return False
        a = self.hass.states.get(room.airco)
        if a is None or a.state in BAD or a.attributes.get("fan_mode") == fan:
            return False
        try:
            await self.hass.services.async_call("climate", "set_fan_mode",
                                                {"entity_id": room.airco, "fan_mode": fan}, blocking=True)
            return True
        except Exception as err:  # noqa: BLE001
            room.add_log(f"Ventilator instellen mislukt: {err}", False, "error")
            return False

    def _recent_T(self, room: Room, r: dict[str, Any], n: int = 6) -> list[float]:
        vals = [x["T"] for x in list(room.samples)[-n:] if x.get("T") is not None]
        if r.get("T") is not None:
            vals.append(r["T"])
        return vals

    async def _steady_stop(self, room: Room, why: str, active: bool, fan_auto: bool, reapply: bool) -> None:
        room.steady = {}
        room.steady_ok_since = None
        room.add_log(f"Constant draaien gestopt ({why})", False, "info")
        if active and fan_auto:
            await self._reset_fan(room)
        if reapply:
            room.locked = None  # back to the normal plan setting
        room.replan = True
        self.notify()

    def _steady_ladder(self, room: Room, target: float, sg: int = 1) -> list[tuple[str, int]]:
        """Steps from little to much heat (cooling: little to much cooling); offsets count away from
        the target (cooling: setpoint = target - offset)."""
        rs = room.settings
        if sg < 0:
            d_max = target - float(rs.get("steady_sp_cool") or 20.0)
        else:
            d_max = float(rs.get("steady_sp") or 23.0) - target
        return build_ladder(str(rs.get("steady_fan") or "low"), self._fan_modes(room), d_max, room.airco_step(),
                            MIN_DSP_COOL if sg < 0 else None)

    def _steady_weather(self) -> tuple[float, float]:
        g = self.global_now or {}
        return float(g.get("To") if g.get("To") is not None else 10.0), float(g.get("ghi") or 0.0)

    async def _steady_apply(self, room: Room, ladder: list[tuple[str, int]], i: int, target: float,
                            now_ts: float) -> tuple[float, str | None, bool]:
        fan_key, d = ladder[i]
        fan = self._fan_name(room, fan_key)
        mode = room.steady.get("mode") or "heat"
        sp = room.round_sp(target + (-d if mode == "cool" else d))
        changed = False
        if sp != room.steady.get("sp") or not room.steady.get("active"):
            changed = await self._airco_call(room, sp=sp, mode=mode) or changed
        if fan != room.steady.get("fan"):
            changed = await self._set_fan(room, fan) or changed
        if changed:
            room.changes.append(now_ts)
        return sp, fan, changed

    async def _steady(self, room: Room, r: dict[str, Any], now_ts: float, active: bool,
                      lk: dict[str, Any] | None, paused: bool) -> bool:
        """Optional "Constant draaien": True while it controls the airco (no other corrections).

        Day segment, airco heating, room stable near the target for 30 min -> airco heat on a fixed
        setting (setpoint + fan) so it runs continuously instead of cycling. Which setting: what
        held the room in similar weather before (SteadyMemory), else the configured default (e.g.
        23 °C / low). Every hour on target is remembered. A slow outer loop (after 30 min of
        deviation, at most once per hour) moves to the remembered setting for the current weather
        or one step on the ladder. Big deviation, evening, override, manual use, cooling or the
        option off -> back to the normal behaviour with the fan on auto.
        """
        rs = room.settings
        st = room.steady
        hand = paused or room.override_active()
        want = bool(rs.get("steady_mode")) and active and r["available"] and lk is not None \
            and lk.get("kind") == "occupied" and lk.get("mode") in ("heat", "cool") and not hand \
            and r["T"] is not None
        # cooling is the mirror image of heating: the same logic on mirrored temperatures
        mode = st.get("mode") if st.get("active") else (lk or {}).get("mode")
        mode = "cool" if mode == "cool" else "heat"
        sg = -1 if mode == "cool" else 1
        target = _cool_target(room) if sg < 0 else room.target_now()
        mem = room.steady_mem_cool if sg < 0 else room.steady_mem
        To, ghi = self._steady_weather()

        if st.get("active"):
            if st.get("stop"):
                await self._steady_stop(room, st["stop"], active, True, True)
                return False
            if hand:
                # the user took over: leave the airco alone (the fan is reset when the override ends)
                await self._steady_stop(room, "handmatig/override", active, False, False)
                return False
            if not rs.get("steady_mode") or not active:
                await self._steady_stop(room, "uitgezet", active, True, True)
                return False
            if lk is None or lk.get("key") != st.get("key") or lk.get("kind") != "occupied":
                # the fan follows the night/day fan choice of _fan_policy (one command, not two)
                await self._steady_stop(room, "einde dagdeel", active, False, False)
                return False
            if r["mode"] not in (mode, None):
                await self._steady_stop(room, f"airco staat op {r['mode']}", active, True, True)
                return False
            if room.settings.get("room_mode") == "auto" and await self._regime_switch(room, r, now_ts, active):
                if (room.locked or {}).get("mode") not in (mode, None):
                    await self._steady_stop(room, "koelen nodig" if mode == "heat" else "verwarmen nodig",
                                            active, True, False)
                return True
            if target is None:
                return True
            ladder = self._steady_ladder(room, target, sg)
            fan_key = str(st.get("fan") or "low").lower()
            i = ladder_index(ladder, fan_key, sg * (float(st["sp"]) - target))
            dsp = sg * (float(st["sp"]) - target)
            # an hour on target with this setting: remember it for this weather
            hs = [x for x in list(room.samples)[-12:] if x.get("T") is not None]
            hour = [x["T"] for x in hs]
            if len(hs) >= 10 and abs(_slope_kh([x["t"] for x in hs], hour)) < 0.15 \
                    and abs(sum(hour) / len(hour) - target) <= 0.25 and max(abs(v - target) for v in hour) <= 0.5 \
                    and now_ts - st.get("last_adj", 0) >= 3600 and now_ts - st.get("last_rec", 0) >= 3600:
                mem.record(To, ghi, fan_key, dsp, now_ts)
                st["last_rec"] = now_ts
            smp = list(room.samples) if sg > 0 else _mirror(list(room.samples), target)
            action, new_i, dev, exp = steady_decide(smp, now_ts, target, st, i, len(ladder))
            dev, exp = sg * dev, sg * exp  # shown/logged as real deviations
            st["dev"], st["exp"] = round(dev, 2), round(exp, 2)
            if action == "hold":
                return True
            # this setting does not hold the room in this weather
            mem.penalize(To, ghi, fan_key, dsp)
            if action != "adjust":
                # (mirrored for cooling: "least cooling and still too cold" = stop_warm)
                too_much = "blijft te warm" if sg > 0 else "blijft te koud"
                too_little = "blijft te koud" if sg > 0 else "blijft te warm"
                why = {"stop_big": f"afwijking {dev:+.1f} K", "stop_warm": too_much,
                       "stop_cold": too_little}[action]
                # do not start again right away when it was too warm; when the room got too cold the
                # normal control takes over at once and Constant draaien may start again as soon as
                # the room is back on temperature
                room.steady_retry = now_ts + (2700 if action == "stop_warm" else 0)
                await self._steady_stop(room, why, active, True, True)
                return False
            sp, fan, _ = await self._steady_apply(room, ladder, new_i, target, now_ts)
            st.update({"sp": sp, "fan": fan, "last_adj": now_ts, "out_since": None})
            room.add_log(f"Constant draaien bijgestuurd: kamer {dev:+.2f} K, verwacht {exp:+.2f} K over 45 min "
                         f"→ airco {mode} {sp:.1f} °C, ventilator {fan}", True, "plan")
            self.notify()
            return True

        # --- not active: start once the room has been stable (roughly on target) for 30 min;
        # the fine tuning is done by Constant draaien itself
        if not rs.get("steady_mode"):
            room.steady_wait = None
            room.steady_ok_since = None
            return False
        if not want or target is None:
            room.steady_ok_since = None
            if hand:
                room.steady_wait = "wacht: override/handmatige bediening loopt"
            elif lk is None or lk.get("kind") != "occupied":
                room.steady_wait = "wacht: alleen overdag (tijdens het schema)"
            elif lk.get("mode") not in ("heat", "cool"):
                room.steady_wait = f"wacht: airco staat niet op verwarmen of koelen ({lk.get('mode')})"
            else:
                room.steady_wait = "wacht: geen kamertemperatuur/airco"
            return False
        # start as soon as the room is on temperature (e.g. right after pre-heating reached it):
        # the fine control below finds the exact setting that keeps it there
        retry = getattr(room, "steady_retry", 0) or 0
        if retry > now_ts:
            hhmm = dt_util.as_local(dt_util.utc_from_timestamp(retry)).strftime("%H:%M")
            room.steady_wait = f"wacht: net gestopt, opnieuw proberen na {hhmm}"
            return False
        tr = room_trend(list(room.samples) if sg > 0 else _mirror(list(room.samples), target), now_ts)
        if tr is None:
            room.steady_wait = "wacht: nog te weinig metingen (5 min)"
            return False
        mean, slope, _ = tr  # mirrored for cooling (mean below target = too warm)
        real = target + sg * (mean - target)
        if lk.get("warm"):
            room.steady_wait = f"wacht: eerst {_warm_word(sg)} (kamer {real:.1f} °C)"
            return False
        # right after warm-up: hand over directly. The airco is changed anyway (otherwise back to the
        # planned setting, which is what leaves the room just below the target), so the change budget
        # does not apply, and the room is still rising from the warm-up (seen 10-12: budget full ->
        # back to 18.5 -> room sank from 20.2 to 19.4)
        handover = lk.get("warm_done") is not None
        max_slope = 3.0 if handover else 1.5
        # start as soon as the room is within reach of the target (further below: warm-up first);
        # Constant draaien itself steps up when the room stays below the target
        if not (-WARM_START < mean - target <= 0.4) or slope > max_slope or slope < -1.0:
            lo_, hi_ = sorted((target - sg * WARM_START, target + sg * 0.4))
            room.steady_wait = (f"wacht: kamer {real:.1f} °C (trend {sg * slope:+.1f} K/u); start zodra hij "
                                f"tussen {lo_:.1f} en {hi_:.1f} °C is en niet snel verandert")
            return False
        if not handover and room.changes_24h() >= int(rs["max_changes"]) + 6:  # see _warmup: looser limit
            room.steady_wait = "wacht: maximum aantal airco-wijzigingen voor vandaag bereikt"
            return False
        room.steady_wait = None
        if self._fan_name(room, str(rs.get("steady_fan") or "low")) is None:
            room.add_log("Constant draaien: de airco kent ventilatorstand "
                         f"'{rs.get('steady_fan')}' niet", False, "error")
            room.steady_ok_since = None
            return False
        ladder = self._steady_ladder(room, target, sg)
        pred = mem.predict(To, ghi, ladder)
        # default: the configured fan at the configured setpoint (the ladder may start with "silent")
        bf = str(rs.get("steady_fan") or "low").lower()
        base_top = max((i for i, (f, _) in enumerate(ladder) if f == bf),
                       default=max(i for i, (f, _) in enumerate(ladder) if f == ladder[0][0]))
        i = pred[0] if pred else base_top  # default: the configured setpoint with the chosen fan
        if slope > 0.5 and mean >= target - 0.2 and i > 0:
            i -= 1  # still warming up (pre-heat momentum): start a little lower
        lk.pop("warm_done", None)
        lk.pop("wcold_since", None)
        room.steady = {"active": True, "key": lk["key"], "sp": None, "fan": None, "mode": mode}
        sp, fan, _ = await self._steady_apply(room, ladder, i, target, now_ts)
        room.steady.update({"sp": sp, "fan": fan, "since": now_ts, "last_adj": now_ts, "dev_since": None,
                            "last_rec": now_ts})
        how = f" ({pred[1]} bij {To:.0f} °C buiten)" if pred else " (standaard, nog niets geleerd)"
        room.add_log(f"Constant draaien: kamer stabiel op {real:.1f} °C → airco {mode} {sp:.1f} °C, "
                     f"ventilator {fan}{how}", True, "plan")
        self.notify()
        return True

    def _describe(self, room: Room, ev: dict[str, Any], sp: float | None) -> str:
        when = dt_util.as_local(dt_util.utc_from_timestamp(ev["ts"])).strftime("%H:%M")
        if ev["mode"] == "off" or sp is None:
            core = "airco uit"
        else:
            core = f"airco {ev['mode']} {sp:.1f} °C (doel kamer {ev['teff']:.1f} °C)"
        return f"{when} {core} — {ev['reason']}"

    async def _emergency(self, room: Room, r: dict[str, Any], now_ts: float, active: bool) -> None:
        if await self._regime_switch(room, r, now_ts, active):
            return
        lk = room.locked
        if lk is None:
            # cleared earlier in this tick (Constant draaien stopped, re-apply pending)
            return
        rs = room.settings
        hyst = float(rs["emergency_hyst"])
        kind = lk.get("kind")
        T = r["T"]
        if kind == "occupied":
            target = float(lk.get("target") or rs["day_temp"])
            if room.override and room.override["until"] > now_ts:
                target = float(room.override["target"])
            lo, hi = target - hyst, target + hyst + 0.5
        elif kind == "vacation":
            target = float(self.settings["vacation_temp"])
            vmax = float(self.settings["vacation_cool_max"]) if self.settings.get("vacation_cool") else 99.0
            lo, hi = target - hyst, vmax + hyst
        else:
            target = float(rs["night_temp"])
            # the night/away temperature is a minimum: correct soon after it is crossed
            lo, hi = target - min(hyst, 0.3), float(rs["cool_max"]) + hyst
        cold, hot = T < lo, T > hi
        if cold and r["act"] == "heating":
            cold = False  # airco is trying; the CV assist handles a lack of capacity
        if hot and r["act"] == "cooling":
            hot = False
        if not (cold or hot) or r["mode"] in ("off", None) or lk.get("mode") == "off":
            room.emerg_since = None
            return
        if room.emerg_since is None:
            room.emerg_since = now_ts
            return
        if now_ts - room.emerg_since < 1200:
            return
        if now_ts - room.last_emergency < 60 * float(rs["emergency_interval"]):
            return
        if room.changes_24h() >= int(rs["max_changes"]) + 2:
            return
        if lk.get("teff") is None:
            return  # solar buffer on a segment that is otherwise off: nothing to correct against
        corr = max(-2.0, min(2.0, (target - T) if cold else (hi - 0.5 - T)))
        new_teff = float(lk["teff"]) + corr
        To = r.get("To") or (self.global_now.get("To") or 10.0)
        regime = "heat" if cold else "cool"
        if cold and kind in ("setback", "vacation"):
            self._learn_shortfall(room, To)  # learn first, so this correction already uses it
        quiet = (kind in ("setback", "vacation") and not lk.get("fan_boost")
                 and _is_quiet(rs.get("night_fan") or "low"))
        sp = room.round_sp(room.model.offset.setpoint_for(new_teff + (lk.get("boost") or 0), To, regime, quiet)
                           + corr * 0.5)
        if lk.get("sp") is not None and abs(sp - lk["sp"]) < 0.25:
            sp = room.round_sp(lk["sp"] + (room.airco_step() if cold else -room.airco_step()))
        lk["teff"] = new_teff
        lk["sp"] = sp
        if cold and kind in ("setback", "vacation"):
            lk["cold_fix_ts"] = now_ts  # the quiet fan gets this correction first (see _fan_policy)
        room.last_emergency = now_ts
        room.emerg_since = None
        txt = (f"Correctie: kamer {T:.1f} °C is {'te koud' if cold else 'te warm'} "
               f"(grens {lo if cold else hi:.1f} °C) → airco {sp:.1f} °C")
        if active:
            if await self._airco_call(room, sp=sp, mode=None):
                room.changes.append(now_ts)
            room.add_log(txt, True, "emergency")
        else:
            room.add_log("Zou corrigeren: " + txt, False, "emergency")
        room.replan = True

    def _learn_shortfall(self, room: Room, To: float) -> None:
        """Night correction: the airco has run at one setting for 90+ min and the room still ended
        below the night temperature. That is a learning moment even though the room was not yet
        stable (it is still sinking): the achieved temperature is at most the current one. So the
        next night with a similar outdoor temperature starts with a higher setting right away."""
        win = list(room.samples)[-18:]
        if len(win) < 18 or not room.airco:
            return
        sp, mode, q = win[-1].get("sp"), win[-1].get("mode"), win[-1].get("fq")
        if sp is None or mode != "heat":
            return
        if any(s.get("sp") != sp or s.get("mode") != mode or s.get("fq") != q or s.get("cv")
               or s.get("win") or s.get("st") or s.get("T") is None for s in win):
            return
        if win[-1]["t"] - win[0]["t"] > 18 * 300 + 600:
            return  # gap (restart): not one continuous run
        Tm = sum(s["T"] for s in win[-6:]) / 6
        pred = room.model.offset.achieved(sp, To, "heat", bool(q))
        if Tm >= pred - 0.2:
            return  # the model already expected this
        err = room.model.offset.add_sample(sp, To, Tm, "heat", bool(q))
        room.add_log(f"Geleerd: airco heat {sp:.1f} °C haalt 's nachts maar ±{Tm:.1f} °C "
                     f"(verwacht {pred:.1f} °C) → volgende keer hoger", False, "info")
        room.last_learn = dict(room.last_learn or {}, offset={"sp": sp, "achieved": Tm, "To": To,
                                                               "regime": "heat", "err": err, "quiet": bool(q)})

    async def _regime_switch(self, room: Room, r: dict[str, Any], now_ts: float, active: bool) -> bool:
        """Auto room ("houd tussen low en high"): the airco is on heat OR cool, never on its own auto.

        Heating and the room gets warmer than the upper limit (visitors, sun) -> cool to the upper
        limit. Cooling and the room drops below the lower limit -> back to heating.
        """
        lk = room.locked
        if room.settings.get("room_mode") != "auto" or not lk or lk.get("mode") == "off":
            room.switch_since = None
            return False
        cur = r["mode"] if r["mode"] in ("heat", "cool") else lk.get("mode")
        T = r["T"]
        low = room.target_now()
        high = room.high_now()
        want = None
        if cur == "heat" and high is not None and T > high + 0.5:
            want, teff = "cool", high
        elif cur == "cool" and low is not None and T < low - 0.3:
            want, teff = "heat", low
        if want is None:
            room.switch_since = None
            return False
        if room.switch_since is None:
            room.switch_since = now_ts
            return True
        if now_ts - room.switch_since < 1200:
            return True  # must persist 20 min (door open, cooking ...)
        if now_ts - room.last_emergency < 60 * min(60.0, float(room.settings["emergency_interval"])):
            return True
        To = r.get("To") or (self.global_now.get("To") or 10.0)
        sp = room.round_sp(room.model.offset.setpoint_for(teff, To, want))
        lk.update({"mode": want, "teff": teff, "sp": sp, "boost": 0.0, "boost_end": None})
        room.last_emergency = now_ts
        room.switch_since = None
        room.emerg_since = None
        txt = (f"Kamer {T:.1f} °C is {'warmer dan ' + format(high, '.1f') if want == 'cool' else 'kouder dan ' + format(low, '.1f')}"
               f" °C → airco {'koelen' if want == 'cool' else 'verwarmen'} {sp:.1f} °C")
        if active:
            if await self._airco_call(room, sp=sp, mode=want):
                room.changes.append(now_ts)
            room.add_log(txt, True, "emergency")
        else:
            room.add_log("Zou wisselen: " + txt, False, "emergency")
        room.replan = True
        return True

    async def _control_cv(self, room: Room, r: dict[str, Any], now_ts: float, active: bool) -> None:
        rs = room.settings
        plan_now = (room.plan or {}).get("now") or {}
        T = r["T"]
        want = False
        target = room.target_now() or float(rs["day_temp"])
        if room.override and room.override["until"] > now_ts:
            target = float(room.override["target"])
        elif room.locked and room.locked.get("kind") == "occupied" and room.locked.get("target"):
            target = float(room.locked["target"])
        mode = rs["room_mode"]
        strat = rs["cv_strategy"]
        if T is None or mode in ("cool", "off") or (strat == "off" and room.airco):
            want = False
            room.cv_assist_since = None
        elif not room.airco or plan_now.get("cv_primary"):
            want = T < target - 0.2 if not room.cv_on else T < target + 0.2
        else:
            # The airco is the main heater. The CV only helps when the room would take too long to
            # reach the target with the airco alone (also when defrost cycles keep eating the heat),
            # never because of the short dip of a single defrost.
            pw = r.get("pw") if r.get("pw") is not None else r.get("pw_est")
            heating_hard = (r["act"] == "heating" or (r["act"] is None and (pw or 0) > 0.3)
                            or (r["act"] is None and pw is None and r.get("mode") == "heat"
                                and (r.get("sp") or 0) >= T + 2.0))
            # rise over the last hour (defrosts included: that is what the airco really achieves)
            sm = [x for x in list(room.samples)[-13:] if x.get("T") is not None]
            slope = _slope_kh([x["t"] for x in sm], [x["T"] for x in sm]) if len(sm) >= 6 else None
            # ...but when the room is clearly rising again now (e.g. after a dip), judge on that:
            # an hour that started with a fall must not call the CV while the airco is catching up
            ss = sm[-5:]
            if slope is not None and len(ss) >= 4:
                short = _slope_kh([x["t"] for x in ss], [x["T"] for x in ss])
                if short is not None and short > slope:
                    slope = short
            gap = target - T
            eta = None if slope is None else (0.0 if gap <= 0 else (gap / slope * 60.0 if slope > 0.05 else float("inf")))
            room.cv_eta = None if eta is None else (round(eta) if eta != float("inf") else -1)
            max_eta = float(rs.get("cv_max_eta") or 120)
            defrosting = room.defrost.active(now_ts)
            # and only when MPC really pushes the airco: if it holds it back (set point close to the
            # room) the answer is a higher airco setting, not gas
            pushed = r.get("sp") is None or r["sp"] >= T + 2.5
            struggling = heating_hard and pushed and gap > 0.5 and eta is not None and eta > max_eta
            if struggling and not defrosting:
                if room.cv_assist_since is None:
                    room.cv_assist_since = now_ts
            elif not struggling and not room.cv_on:
                room.cv_assist_since = None  # (during a defrost the clock just keeps running)
            delay_ok = room.cv_assist_since is not None and \
                now_ts - room.cv_assist_since >= 60 * float(rs["cv_assist_delay"])
            if room.cv_on:
                # the CV brings it close, the airco does the last part itself
                want = T < target - 0.3 and mode != "cool"
                if not want:
                    room.cv_assist_since = None
            else:
                want = delay_ok
        if want == room.cv_on:
            return
        room.cv_on = want
        if want:
            eta = room.cv_eta
            reason = ("CV aan (bijspringen: kamer stijgt niet)" if eta == -1 else
                      f"CV aan (bijspringen: airco alleen zou nog ±{eta} min nodig hebben)") if eta is not None \
                else "CV aan (bijspringen: airco haalt het niet)"
        else:
            reason = "CV uit (airco doet de rest)" if room.airco else "CV uit"
        if plan_now.get("cv_primary") and want:
            reason = "CV aan (CV primair: buiten te koud voor airco)"
        if not room.airco and want:
            reason = "CV aan (verwarmen)"
        if active:
            await self._cv_call(room, want, target)
            room.add_log(reason, True, "cv")
        else:
            room.add_log("Zou zetten: " + reason, False, "cv")

    # ---------------------------------------------------------------- actuators
    def _mode_for(self, room: Room, mode: str | None) -> str | None:
        """Map our mode to the airco's own hvac mode."""
        if mode is None:
            return None
        a = self.hass.states.get(room.airco) if room.airco else None
        modes = list(a.attributes.get("hvac_modes") or []) if a else []
        if mode == "auto":
            for m in ("heat_cool", "auto"):
                if m in modes:
                    return m
            return "heat_cool"
        return mode

    async def _airco_call(self, room: Room, sp: float | None, mode: str | None, force: bool = False) -> bool:
        """Set airco in ONE call (one beep). Returns True if something was sent."""
        if not room.airco:
            return False
        a = self.hass.states.get(room.airco)
        if a is None or a.state in BAD:
            room.add_log("Airco niet beschikbaar", False, "error")
            return False
        if mode == "auto" and not force:
            # the airco itself only ever gets heat or cool (its own auto mode is unpredictable)
            T = (room.now or {}).get("T")
            high = room.high_now()
            mode = "cool" if (T is not None and high is not None and T > high) else "heat"
        hmode = self._mode_for(room, mode) if mode else None
        if mode and mode not in ("auto", "heat", "cool", "off") and not force:
            hmode = None
        cur_sp = _f(a.attributes.get(ATTR_TEMPERATURE))
        need_mode = hmode is not None and a.state != hmode
        need_sp = sp is not None and hmode != "off" and (cur_sp is None or abs(cur_sp - sp) > 0.05)
        if not (need_mode or need_sp):
            room.last_cmd = {"sp": cur_sp, "mode": _airco_mode(a.state), "ts": time.time(), "acked": True}
            return False
        try:
            if hmode == "off":
                await self.hass.services.async_call("climate", "set_hvac_mode",
                                                    {"entity_id": room.airco, "hvac_mode": "off"}, blocking=True)
            else:
                # mode and temperature as two separate calls: some cloud integrations (AC Freedom /
                # AUX) mishandle hvac_mode inside set_temperature and switch the unit off
                if need_mode:
                    await self.hass.services.async_call("climate", "set_hvac_mode",
                                                        {"entity_id": room.airco, "hvac_mode": hmode},
                                                        blocking=True)
                if need_sp:
                    if need_mode:
                        await asyncio.sleep(2)
                    feats = int(a.attributes.get("supported_features") or 0)
                    data: dict[str, Any] = {"entity_id": room.airco}
                    if feats & 1 or not feats & 2:
                        data[ATTR_TEMPERATURE] = sp
                    else:
                        data["target_temp_low"] = sp - 1.0
                        data["target_temp_high"] = sp + 1.0
                    await self.hass.services.async_call("climate", "set_temperature", data, blocking=True)
        except Exception as err:  # noqa: BLE001
            room.add_log(f"Airco aansturen mislukt: {err}", False, "error")
            return False
        room.last_cmd = {"sp": sp if sp is not None else cur_sp,
                         "mode": _airco_mode(hmode) if hmode else _airco_mode(a.state), "ts": time.time(),
                         "acked": False, "pre": {"sp": cur_sp, "mode": _airco_mode(a.state)}}
        return True

    async def _cv_call(self, room: Room, on: bool, target: float) -> None:
        eid = room.cv
        if not eid:
            return
        try:
            if eid.startswith("climate."):
                s = self.hass.states.get(eid)
                modes = list(s.attributes.get("hvac_modes") or []) if s else []
                t = target if on else float(room.settings["cv_off_temp"])
                data: dict[str, Any] = {"entity_id": eid, ATTR_TEMPERATURE: t}
                if s is not None and s.state != "heat" and "heat" in modes:
                    data["hvac_mode"] = "heat"
                await self.hass.services.async_call("climate", "set_temperature", data, blocking=True)
            else:
                domain = eid.split(".")[0]
                await self.hass.services.async_call(domain, "turn_on" if on else "turn_off",
                                                    {"entity_id": eid}, blocking=True)
        except Exception as err:  # noqa: BLE001
            room.add_log(f"CV aansturen mislukt: {err}", False, "error")

    # ================================================================ reporting
    def sorted_rooms(self) -> list[Room]:
        return sorted(self.rooms.values(), key=lambda r: (r.floor.get("level", 999), r.floor.get("name") or "", r.name))

    def room_summary(self, room: Room) -> dict[str, Any]:
        r = room.now or {}
        plan = room.plan or {}
        nxt = None
        if plan.get("ok"):
            now_ts = time.time()
            for ev in plan["events"]:
                if ev["ts"] > now_ts + 30:
                    nxt = {"ts": ev["ts"], "teff": ev["teff"], "mode": ev["mode"],
                           "sp": room.round_sp(ev["sp"]) if ev.get("sp") is not None else None,
                           "reason": ev["reason"]}
                    break
        m = room.model
        return {
            "area_id": room.area_id,
            "name": room.name,
            "floor": room.floor,
            "controllable": room.controllable,
            "hidden": room.is_hidden(),
            "settings": room.settings,
            "conf": {k: v for k, v in room.conf.items()},
            "auto": room.auto,
            "T": r.get("T"),
            "H": r.get("H"),
            "airco": {
                "entity": room.airco,
                "mode": r.get("raw_mode"),
                "sp": r.get("sp"),
                "action": r.get("act"),
                "power": r.get("pw"),
                "available": r.get("available"),
            } if room.airco else None,
            "cv": {"entity": room.cv, "on": bool(r.get("cv")), "commanded": room.cv_on} if room.cv else None,
            "target": room.target_now() if room.controllable else None,
            "high": room.high_now() if room.controllable and room.airco else None,
            "locked": room.locked,
            "override": room.override if room.override and room.override["until"] > time.time() else None,
            "manual_until": room.manual_until or None,
            "fan_until": room.fan_until or None,
            "steady_learned": len(room.steady_mem) + len(room.steady_mem_cool),
            "steady_wait": room.steady_wait,
            "steady": ({"sp": room.steady.get("sp"), "fan": room.steady.get("fan"), "since": room.steady.get("since")}
                       if room.steady.get("active") else None),
            "now": plan.get("now"),
            "next": nxt,
            "pred_1h": plan["T"][4] if plan.get("ok") else None,
            "accuracy": {k: round(v.value, 3) for k, v in m.mae.items()},
            "samples": m.passive.count,
            "confidence": round(m.passive.confidence(), 3),
            "offset_samples": m.offset.count("heat") + m.offset.count("cool"),
            "window": bool(r.get("win")),
            "planning_ok": bool(plan.get("ok")),
            "plan_reason": plan.get("reason"),
        }

    def findings(self, room: Room) -> list[dict[str, str]]:
        m = room.model
        p = m.params()
        To = self.global_now.get("To")
        To = 7.0 if To is None else To
        out: list[dict[str, str]] = []
        a = p["a"]
        conf = m.passive.confidence()
        n = m.passive.count
        out.append({"title": "Warmteverlies",
                    "text": f"Bij 10 °C verschil met buiten koelt de kamer ±{a * 10:.2f} °C/uur af "
                            f"(tijdconstante ±{1 / a:.0f} uur). {n} leermomenten, zekerheid {conf * 100:.0f}%."})
        sun = {"oost": p["sE"], "zuid": p["sS"], "west": p["sW"]}
        best = max(sun, key=sun.get)
        out.append({"title": "Zonnewarmte",
                    "text": f"Bij volle zon ({1000} W/m²) warmt de kamer ±{sun[best]:.1f} °C/uur op door zon uit het "
                            f"{best} (oost {sun['oost']:.1f} · zuid {sun['zuid']:.1f} · west {sun['west']:.1f})."})
        if room.airco:
            for reg, label in (("heat", "verwarmen"), ("cool", "koelen")):
                cnt = m.offset.count(reg)
                if cnt == 0 and reg == "cool":
                    continue
                tbl = m.offset.table(To, reg, 16, 26)
                parts = ", ".join(f"{t['setpoint']:.0f}→{t['achieved']:.1f}" for t in tbl[::2])
                out.append({"title": f"Airco-offset ({label})",
                            "text": f"Ingesteld → werkelijk bij {To:.0f} °C buiten: {parts}. "
                                    f"Gebaseerd op {cnt} stabiele periodes."
                                    + (f" Met de ventilator stil/laag ({int(m.offset.quiet[reg][1])} periodes): "
                                       f"{m.offset.quiet_shift(reg):+.1f} °C."
                                       if m.offset.quiet[reg][1] >= 1 else "")})
            out.append({"title": "Airco-capaciteit",
                        "text": "Max. opwarmsnelheid: " + ", ".join(
                            f"{t} °C buiten {m.capacity('heat', t):.1f} °C/u" for t in (-10, -5, 0, 7)) +
                        f". Max. koelsnelheid bij 30 °C: {m.capacity('cool', 30):.1f} °C/u."})
            rows = m.cop.summary()
            if rows:
                names = {"laag": "verwarmen, ventilator laag", "auto": "verwarmen, ventilator auto",
                         "laag_koel": "koelen, ventilator laag", "auto_koel": "koelen, ventilator auto"}
                parts = [f"{names.get(c, c)} {b}…{b + 4} °C buiten: {v:.1f} ({w:.0f}×)"
                         for c, b, v, w in rows]
                use = "gebruikt in het plan" if room.settings.get("use_cop") else \
                    "alleen geleerd, het plan rekent nog met de standaardformule"
                out.append({"title": "COP (geschat)",
                            "text": "Geleverde warmte (model) ÷ gemeten airco-stroom: " + "; ".join(parts) +
                                    f". Standaardformule: {cop_heat(0):.1f} bij 0 °C, {cop_heat(7):.1f} bij 7 °C. "
                                    "Absoluut ±25% onzeker (warmte via het nominale vermogen), onderling goed "
                                    f"vergelijkbaar. Vanaf 6× per band betrouwbaar; {use}."})
            ds = room.defrost.summary(time.time(), self.global_now.get("To"), self.global_now.get("RH"))
            ex = []
            for to, rh in ((0, 95), (-3, 65), (3, 85), (-8, 80)):
                ex.append(f"{to} °C/{rh}%: {room.defrost.rate(to, rh):.1f}/u (−{room.defrost.loss(to, rh) * 100:.0f}%)")
            out.append({"title": "Ontdooien buitenunit",
                        "text": (f"Laatste 24 uur {ds['last_24h']}× herkend (totaal {ds['total']}), "
                                 f"±{ds['minutes_per_defrost']:.0f} min verlies per keer. "
                                 + (f"Nu (buiten {self.global_now.get('To'):.1f} °C, "
                                    f"{self.global_now.get('RH') or 0:.0f}%): verwacht {ds['rate_now']:.1f}× per uur, "
                                    f"−{ds['loss_now'] * 100:.0f}% warmte. " if ds.get("rate_now") is not None else "")
                                 + "Verwachting per uur stoken (minder warmte): " + "; ".join(ex) + ". "
                                 + f"Geleerd voor {ds['learned_bands']} weersklassen, de rest is een natuurkundige "
                                   "schatting: vochtige lucht rond 0 °C geeft meer ijs dan droge vrieskou. "
                                   "Het plan, de capaciteit en de COP rekenen hiermee; leermomenten met ontdooien "
                                   "of nawarmte van de CV tellen niet mee voor de airco-capaciteit.")})
            bp = m.balance_point(float(room.settings["day_temp"]))
            if bp is None:
                out.append({"title": "CV-advies",
                            "text": "Volgens het model houdt de airco de dagtemperatuur ook bij -30 °C nog vol."})
            else:
                out.append({"title": "CV-advies",
                            "text": f"Onder ±{bp:.0f} °C buiten haalt de airco alleen de dagtemperatuur "
                                    f"({room.settings['day_temp']} °C) niet meer zonder zon; "
                                    f"daaronder springt de CV bij (als die ingesteld is)."})
            out.append({"title": "Regelgedrag",
                        "text": f"Airco-regeltijd ±{p['tau'] * 60:.0f} min, start verwarmen {p['db_h']:.1f} °C onder doel, "
                                f"koelen in auto {p['db_auto']:.1f} °C boven doel."})
        acc = m.mae
        out.append({"title": "Voorspelnauwkeurigheid",
                    "text": "Gemiddelde afwijking: " + ", ".join(
                        f"{k}: {v.value:.2f} °C" + (f" (n={v.count})" if v.count else "") for k, v in acc.items())})
        plan = room.plan or {}
        if plan.get("ok"):
            c, nc = plan["cost"], plan["naive_cost"]
            saving = nc["energy"] - c["energy"] - c["gas"]
            out.append({"title": "Komende 30 uur",
                        "text": f"Plan: {c['kwh']:.1f} kWh airco ({c['self_kwh']:.1f} kWh eigen zonnestroom), "
                                f"{c['gas_m3']:.2f} m³ gas, {c['changes']} instelwijzigingen, energiekosten "
                                f"€{c['energy'] + c['gas']:.2f}. Letterlijk schema volgen: €{nc['energy']:.2f} "
                                f"met comfortstraf {nc['comfort']:.1f} (plan: {c['comfort']:.1f})."
                                + (f" Besparing ±€{saving:.2f}." if saving > 0.01 else "")})
        if self.conf.get(CONF_PV):
            out.append({"title": "Zonnepanelen",
                        "text": f"Opbrengstmodel: {self.pv.k[12].value:.1f} kW bij 1000 W/m² rond 12:00, "
                                f"gemiddelde afwijking {self.pv.abs_err.value:.2f} kW ({self.pv.samples} metingen)."})
        return out

    def forecast_detail(self) -> dict[str, Any]:
        """Outdoor / PV / price: last 24 h measured + what the planner expects (for the dashboard tiles)."""
        room = next((r for r in self.sorted_rooms() if r.plan_inputs), None)
        src = next((r for r in self.sorted_rooms() if r.history), None)
        cutoff = time.time() - 24 * 3600
        hist = [[h[0], h[3], h[9], h[10]] for h in (src.history if src else []) if h[0] >= cutoff]
        out: dict[str, Any] = {"history": hist, "plan": None,
                               "weather": [[f["ts"], f["T"], f["cloud"]] for f in self.forecast]}
        if room:
            inp = room.plan_inputs
            out["plan"] = {
                "t": [int(inp["t0"] + k * STEP_S) for k in range(HORIZON)],
                "tout": [round(v, 2) for v in inp["tout"]],
                "pv": [round(v, 3) for v in inp["pv"]],
                "price": [round(v, 4) for v in inp["price"]],
            }
        return out

    def room_detail(self, room: Room, hours: float) -> dict[str, Any]:
        cutoff = time.time() - hours * 3600
        hist = [h for h in room.history if h[0] >= cutoff]
        plan = room.plan or {}
        inputs = room.plan_inputs or {}
        fut = None
        if plan.get("ok") and inputs:
            t0 = inputs["t0"]
            fut = {
                "t": [int(t0 + k * STEP_S) for k in range(HORIZON)],
                "T": plan["T"],
                "baseline": plan["baseline_T"],
                "teff": plan["teff"],
                "lo": [None if v < -50 else v for v in plan["lo"]],
                "hi": [None if v > 50 else v for v in plan["hi"]],
                "tout": [round(v, 2) for v in inputs["tout"]],
                "pv": [round(v, 3) for v in inputs["pv"]],
                "price": [round(v, 4) for v in inputs["price"]],
                "elec": plan["elec"],
                "cv": plan["cv"],
                "events": plan["events"],
                "cost": plan["cost"],
                "naive": plan["naive_cost"],
            }
        return {
            "area_id": room.area_id,
            "history": hist,
            "plan": fut,
            "findings": self.findings(room),
            "log": room.log[-80:][::-1],
            "params": room.model.params(),
            "last_learn": room.last_learn,
        }
