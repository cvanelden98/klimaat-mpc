"""Config + options flow.

Global entities (weather, outdoor sensor, presence, price, PV, grid) and per-room entities
(airco, CV, temperature, humidity, power, window) are all chosen/changed here.
Schedules, temperatures and modes live in the dashboard / entities (no reload needed).
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import selector as sel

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
    DOMAIN,
    NAME,
)

GLOBAL_KEYS = [CONF_WEATHER, CONF_OUTDOOR, CONF_PRESENCE, CONF_PRICE, CONF_PV, CONF_GRID, CONF_GRID_INVERT, CONF_PV_KWP,
               CONF_BUSY]
ROOM_KEYS = [CONF_AIRCO, CONF_CV, CONF_TEMP, CONF_HUM, CONF_POWER, CONF_WINDOW, CONF_NOMINAL, CONF_RATED_ELEC]


def _opt(key: str, cur: dict[str, Any], default: Any = None):
    v = cur.get(key, default)
    if v is None:
        return vol.Optional(key)
    return vol.Optional(key, description={"suggested_value": v})


def _global_schema(cur: dict[str, Any]) -> vol.Schema:
    ent = sel.EntitySelector
    cfg = sel.EntitySelectorConfig
    return vol.Schema({
        _opt(CONF_WEATHER, cur): ent(cfg(domain="weather")),
        _opt(CONF_OUTDOOR, cur): ent(cfg(domain="sensor", device_class="temperature")),
        _opt(CONF_PRESENCE, cur): ent(cfg(domain=["zone", "person", "group", "binary_sensor",
                                                  "input_boolean", "device_tracker"])),
        _opt(CONF_PRICE, cur): ent(cfg(domain="sensor")),
        _opt(CONF_PV, cur): ent(cfg(domain="sensor", device_class="power")),
        _opt(CONF_GRID, cur): ent(cfg(domain="sensor", device_class="power")),
        vol.Optional(CONF_GRID_INVERT, default=bool(cur.get(CONF_GRID_INVERT, False))): sel.BooleanSelector(),
        vol.Optional(CONF_PV_KWP, default=float(cur.get(CONF_PV_KWP) or 0)): sel.NumberSelector(
            sel.NumberSelectorConfig(min=0, max=50, step=0.1, unit_of_measurement="kWp",
                                     mode=sel.NumberSelectorMode.BOX)),
        _opt(CONF_BUSY, cur): ent(cfg(domain=["sensor", "binary_sensor", "switch", "input_boolean"],
                                      multiple=True)),
    })


def _areas(hass: HomeAssistant, rooms: dict[str, Any]) -> list[sel.SelectOptionDict]:
    areg = ar.async_get(hass)
    floors: dict[str, tuple[int, str]] = {}
    try:
        from homeassistant.helpers import floor_registry as fr

        for fl in fr.async_get(hass).async_list_floors():
            floors[fl.floor_id] = (fl.level if fl.level is not None else 500, fl.name)
    except Exception:  # noqa: BLE001
        pass
    items = []
    for a in areg.async_list_areas():
        lvl, fname = floors.get(getattr(a, "floor_id", None) or "", (999, "Zonder verdieping"))
        mark = " ✓" if a.id in rooms and (rooms[a.id].get(CONF_AIRCO) or rooms[a.id].get(CONF_CV)) else ""
        items.append((lvl, fname, a.name, a.id, f"{fname} · {a.name}{mark}"))
    items.sort()
    return [sel.SelectOptionDict(value=i[3], label=i[4]) for i in items]


class KlimaatConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title=NAME, data={}, options={**user_input, CONF_ROOMS: {}})
        return self.async_show_form(step_id="user", data_schema=_global_schema({}))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "KlimaatOptionsFlow":
        return KlimaatOptionsFlow()


class KlimaatOptionsFlow(config_entries.OptionsFlow):
    def __init__(self) -> None:
        self._area: str | None = None

    @property
    def _cur(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        return self.async_show_menu(step_id="init", menu_options=["global", "room_pick"])

    async def async_step_global(self, user_input: dict[str, Any] | None = None):
        cur = self._cur
        if user_input is not None:
            new = {k: v for k, v in cur.items() if k not in GLOBAL_KEYS}
            new.update(user_input)
            new.setdefault(CONF_ROOMS, cur.get(CONF_ROOMS) or {})
            return self.async_create_entry(title="", data=new)
        return self.async_show_form(step_id="global", data_schema=_global_schema(cur))

    async def async_step_room_pick(self, user_input: dict[str, Any] | None = None):
        rooms = self._cur.get(CONF_ROOMS) or {}
        if user_input is not None:
            self._area = user_input["area"]
            return await self.async_step_room()
        opts = _areas(self.hass, rooms)
        if not opts:
            return self.async_abort(reason="no_areas")
        return self.async_show_form(step_id="room_pick", data_schema=vol.Schema({
            vol.Required("area"): sel.SelectSelector(sel.SelectSelectorConfig(
                options=opts, mode=sel.SelectSelectorMode.DROPDOWN)),
        }))

    async def async_step_room(self, user_input: dict[str, Any] | None = None):
        cur = self._cur
        rooms: dict[str, Any] = dict(cur.get(CONF_ROOMS) or {})
        area = self._area
        rc = dict(rooms.get(area) or {})
        if user_input is not None:
            if user_input.pop("remove", False):
                rooms.pop(area, None)
            else:
                rooms[area] = {k: v for k, v in user_input.items() if v not in (None, "")}
            new = dict(cur)
            new[CONF_ROOMS] = rooms
            return self.async_create_entry(title="", data=new)
        # suggest auto-discovered entities for a new room
        mgr = self.hass.data.get(DOMAIN, {}).get("manager")
        if mgr is not None and area in mgr.rooms and not rc:
            auto = mgr.rooms[area].auto
            rc = {CONF_TEMP: auto.get(CONF_TEMP), CONF_HUM: auto.get(CONF_HUM), CONF_AIRCO: auto.get("climate")}
        ent = sel.EntitySelector
        cfg = sel.EntitySelectorConfig
        schema = vol.Schema({
            _opt(CONF_AIRCO, rc): ent(cfg(domain="climate")),
            _opt(CONF_CV, rc): ent(cfg(domain=["climate", "switch", "input_boolean"])),
            _opt(CONF_TEMP, rc): ent(cfg(domain="sensor", device_class="temperature")),
            _opt(CONF_HUM, rc): ent(cfg(domain="sensor", device_class="humidity")),
            _opt(CONF_POWER, rc): ent(cfg(domain="sensor", device_class="power")),
            _opt(CONF_WINDOW, rc): ent(cfg(domain="binary_sensor")),
            vol.Optional(CONF_NOMINAL, default=float(rc.get(CONF_NOMINAL) or 3.5)): sel.NumberSelector(
                sel.NumberSelectorConfig(min=0.5, max=20, step=0.1, unit_of_measurement="kW",
                                         mode=sel.NumberSelectorMode.BOX)),
            vol.Optional(CONF_RATED_ELEC, default=float(rc.get(CONF_RATED_ELEC) or 1.0)): sel.NumberSelector(
                sel.NumberSelectorConfig(min=0.1, max=10, step=0.05, unit_of_measurement="kW",
                                         mode=sel.NumberSelectorMode.BOX)),
            vol.Optional("remove", default=False): sel.BooleanSelector(),
        })
        name = area
        areg = ar.async_get(self.hass)
        a = areg.async_get_area(area)
        if a is not None:
            name = a.name
        return self.async_show_form(step_id="room", data_schema=schema, description_placeholders={"room": name})
