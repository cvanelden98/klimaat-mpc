"""Sensors: what the MPC thinks and predicts."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CONF_GRID
from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room


def _plan(room: Room) -> dict[str, Any]:
    p = room.plan or {}
    return p if p.get("ok") else {}


def _next_event(room: Room) -> dict[str, Any] | None:
    import time

    for ev in _plan(room).get("events", []):
        if ev["ts"] > time.time() + 30:
            return ev
    return None


ROOM_SENSORS: list[dict[str, Any]] = [
    {"key": "target", "name": "Doeltemperatuur", "unit": UnitOfTemperature.CELSIUS,
     "dc": SensorDeviceClass.TEMPERATURE, "value": lambda m, r: r.target_now()},
    {"key": "airco_setpoint", "name": "Airco-instelling (MPC)", "unit": UnitOfTemperature.CELSIUS,
     "dc": SensorDeviceClass.TEMPERATURE, "airco": True,
     "value": lambda m, r: r.locked.get("sp") if r.locked else None},
    {"key": "predicted_1h", "name": "Voorspelling over 1 uur", "unit": UnitOfTemperature.CELSIUS,
     "dc": SensorDeviceClass.TEMPERATURE,
     "value": lambda m, r: round(_plan(r)["T"][4], 2) if _plan(r) else None},
    {"key": "predicted_3h", "name": "Voorspelling over 3 uur", "unit": UnitOfTemperature.CELSIUS,
     "dc": SensorDeviceClass.TEMPERATURE,
     "value": lambda m, r: round(_plan(r)["T"][12], 2) if _plan(r) else None},
    {"key": "next_action", "name": "Volgende actie",
     "value": lambda m, r: (lambda e: None if e is None else (
         f"{dt_util.as_local(dt_util.utc_from_timestamp(e['ts'])).strftime('%H:%M')} "
         + ("uit" if e['sp'] is None else f"{r.round_sp(e['sp']):.1f} °C") + f" ({e['reason']})"))(_next_event(r))},
    {"key": "next_action_time", "name": "Volgende actie tijd", "dc": SensorDeviceClass.TIMESTAMP,
     "value": lambda m, r: (lambda e: None if e is None else dt_util.utc_from_timestamp(e["ts"]))(_next_event(r))},
    {"key": "reason", "name": "MPC-reden", "value": lambda m, r: (_plan(r).get("now") or {}).get("reason")},
    {"key": "accuracy", "name": "Voorspelfout 1 uur", "unit": UnitOfTemperature.CELSIUS,
     "cat": EntityCategory.DIAGNOSTIC, "value": lambda m, r: round(r.model.mae["1h"].value, 3)},
    {"key": "offset", "name": "Geleerde airco-offset", "unit": UnitOfTemperature.CELSIUS,
     "cat": EntityCategory.DIAGNOSTIC, "airco": True,
     "value": lambda m, r: round(r.model.offset.offset(r.locked.get("sp") or 21.0, m.global_now.get("To") or 7.0,
                                                       (_plan(r).get("now") or {}).get("regime", "heat")), 2)
     if r.locked and r.locked.get("sp") else round(r.model.offset.offset(21.0, 7.0, "heat"), 2)},
    {"key": "heat_loss", "name": "Afkoeling per 10 °C verschil", "unit": "°C/h",
     "cat": EntityCategory.DIAGNOSTIC, "value": lambda m, r: round(r.model.passive.theta[0] * 10, 3)},
    {"key": "planned_kwh", "name": "Gepland verbruik 24 uur", "unit": UnitOfEnergy.KILO_WATT_HOUR,
     "dc": SensorDeviceClass.ENERGY, "airco": True,
     "value": lambda m, r: round(sum(_plan(r)["elec"][:96]) * 0.25, 2) if _plan(r) else None},
]

GLOBAL_SENSORS: list[dict[str, Any]] = [
    {"key": "status", "name": "Status", "value": lambda m: m.status},
    {"key": "pv_next_hour", "name": "PV-voorspelling komend uur", "unit": UnitOfPower.KILO_WATT,
     "dc": SensorDeviceClass.POWER,
     "value": lambda m: (lambda r: round(sum(r.plan_inputs["pv"][:4]) / 4, 2) if r else None)(
         next((x for x in m.rooms.values() if x.plan_inputs), None))},
    {"key": "pv_24h", "name": "PV-voorspelling 24 uur", "unit": UnitOfEnergy.KILO_WATT_HOUR,
     "dc": SensorDeviceClass.ENERGY,
     "value": lambda m: (lambda r: round(sum(r.plan_inputs["pv"][:96]) * 0.25, 1) if r else None)(
         next((x for x in m.rooms.values() if x.plan_inputs), None))},
    {"key": "irradiance", "name": "Geschatte zoninstraling", "unit": "W/m²",
     "dc": SensorDeviceClass.IRRADIANCE, "value": lambda m: round((m.global_now or {}).get("ghi") or 0)},
    {"key": "airco_power_est", "name": "Airco-vermogen (geschat uit P1)", "unit": UnitOfPower.KILO_WATT,
     "dc": SensorDeviceClass.POWER, "p1": True,
     "value": lambda m: m.airco_pw.est,
     "attrs": lambda m: {
         "kwaliteit": m.airco_pw.quality,
         "rest_van_huis_kw": None if m.airco_pw.ref is None else round(m.airco_pw.ref, 3),
         "uren_rustverbruik_geleerd": m.airco_pw.learned_hours(),
     }},
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    ents: list[SensorEntity] = [GlobalSensor(mgr, d) for d in GLOBAL_SENSORS
                                if not d.get("p1") or mgr.conf.get(CONF_GRID)]
    for room in controlled_rooms(mgr):
        for d in ROOM_SENSORS:
            if d.get("airco") and not room.airco:
                continue
            ents.append(RoomSensor(mgr, room, d))
    add(ents)


class _Base(KlimaatEntity, SensorEntity):
    def _setup(self, d: dict[str, Any]) -> None:
        self._d = d
        self._attr_name = d["name"]
        self._attr_native_unit_of_measurement = d.get("unit")
        self._attr_device_class = d.get("dc")
        self._attr_entity_category = d.get("cat")
        if d.get("unit") and d.get("dc") not in (SensorDeviceClass.TIMESTAMP, SensorDeviceClass.ENERGY):
            self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_translation_key = d["key"]


class RoomSensor(_Base):
    def __init__(self, mgr: KlimaatManager, room: Room, d: dict[str, Any]) -> None:
        super().__init__(mgr, room, d["key"])
        self._setup(d)

    @property
    def native_value(self) -> Any:
        try:
            return self._d["value"](self.mgr, self.room)
        except Exception:  # noqa: BLE001 - a diagnostic sensor must never break the update
            return None


class GlobalSensor(_Base):
    def __init__(self, mgr: KlimaatManager, d: dict[str, Any]) -> None:
        super().__init__(mgr, None, d["key"])
        self._setup(d)

    @property
    def native_value(self) -> Any:
        try:
            return self._d["value"](self.mgr)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        f = self._d.get("attrs")
        if f is None:
            return None
        try:
            return f(self.mgr)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return None
