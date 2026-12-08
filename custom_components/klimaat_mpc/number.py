"""Number entities for temperatures and thresholds."""
from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room

C = UnitOfTemperature.CELSIUS

ROOM_NUMBERS = [
    # key, name, min, max, step, unit, icon, config?, airco_only, cv_only
    ("day_temp", "Dagtemperatuur", 12, 28, 0.5, C, "mdi:white-balance-sunny", False, False, False),
    ("night_temp", "Nacht-/afwezigtemperatuur", 10, 24, 0.5, C, "mdi:weather-night", False, False, False),
    ("day_cool", "Bovengrens overdag (koelen vanaf)", 20, 30, 0.5, C, "mdi:thermometer-chevron-up",
     False, True, False),
    ("cool_adapt_start", "Koelgrens stijgt vanaf buitentemperatuur", 20, 35, 0.5, C, "mdi:sun-thermometer", True, True, False),
    ("cool_adapt_max", "Hoogste koelgrens op hete dagen", 22, 30, 0.5, C, "mdi:thermometer-high", True, True, False),
    ("steady_sp", "Airco-stand bij constant draaien", 18, 30, 0.5, C, "mdi:fan-clock", True, True, False),
    ("cool_max", "Max. temperatuur nacht/afwezig (koelen)", 22, 32, 0.5, C, "mdi:snowflake-thermometer",
     False, True, False),
    ("cv_primary_below", "CV primair onder buitentemperatuur", -25, 10, 0.5, C, "mdi:radiator", True, False, True),
    ("emergency_hyst", "Correctie-hysterese", 0.5, 4, 0.1, C, "mdi:arrow-expand-vertical", True, True, False),
    ("preheat_max", "Max. voorverwarmtijd", 0, 360, 15, UnitOfTime.MINUTES, "mdi:clock-start", True, False, False),
]

GLOBAL_NUMBERS = [
    ("vacation_temp", "Vakantie: min. temperatuur", 5, 20, 0.5, C, "mdi:airplane-takeoff", False),
    ("vacation_cool_max", "Vakantie: max. temperatuur", 24, 35, 0.5, C, "mdi:airplane-landing", True),
    ("override_minutes", "Override-duur", 15, 480, 15, UnitOfTime.MINUTES, "mdi:timer-outline", True),
    # prices (also in the panel); as entities so an automation can keep them up to date
    ("fixed_price", "Stroomprijs (als er geen prijssensor is)", 0, 2, 0.0001, "€/kWh", "mdi:cash", True),
    ("feed_in_price", "Waarde teruglevering nu", -1, 2, 0.0001, "€/kWh", "mdi:transmission-tower-export", True),
    ("feed_in_price_next", "Waarde teruglevering na einde saldering", -1, 2, 0.0001, "€/kWh",
     "mdi:transmission-tower-export", True),
    ("gas_price", "Gasprijs", 0, 5, 0.001, "€/m³", "mdi:fire", True),
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    ents: list[NumberEntity] = [GlobalNumber(mgr, *d) for d in GLOBAL_NUMBERS]
    for room in controlled_rooms(mgr):
        for d in ROOM_NUMBERS:
            if d[8] and not room.airco:
                continue
            if d[9] and not (room.cv and room.airco):
                continue
            ents.append(RoomNumber(mgr, room, *d[:8]))
    add(ents)


class _Num(KlimaatEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def _setup(self, name, mn, mx, step, unit, icon, cfg) -> None:
        self._attr_name = name
        self._attr_native_min_value = mn
        self._attr_native_max_value = mx
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        if cfg:
            self._attr_entity_category = EntityCategory.CONFIG


class RoomNumber(_Num):
    def __init__(self, mgr: KlimaatManager, room: Room, key, name, mn, mx, step, unit, icon, cfg) -> None:
        super().__init__(mgr, room, key)
        self._setup(name, mn, mx, step, unit, icon, cfg)

    @property
    def native_value(self) -> float:
        return float(self.room.settings.get(self._key))

    async def async_set_native_value(self, value: float) -> None:
        v: Any = int(value) if self._key == "preheat_max" else float(value)
        self.mgr.set_room(self.room.area_id, self._key, v)


class GlobalNumber(_Num):
    def __init__(self, mgr: KlimaatManager, key, name, mn, mx, step, unit, icon, cfg) -> None:
        super().__init__(mgr, None, key)
        self._setup(name, mn, mx, step, unit, icon, cfg)
        if str(unit).startswith("€"):
            self._attr_mode = NumberMode.BOX

    @property
    def native_value(self) -> float:
        return float(self.mgr.settings.get(self._key))

    async def async_set_native_value(self, value: float) -> None:
        v: Any = int(value) if self._key == "override_minutes" else float(value)
        self.mgr.set_global(self._key, v)
