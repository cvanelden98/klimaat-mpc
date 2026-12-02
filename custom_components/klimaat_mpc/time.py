"""Time entities for the day schedule (weekdays / weekend)."""
from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .core.schedule import parse_time
from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room

TIMES = [
    ("weekday_start", "Dag begint (werkdag)", "07:00", "mdi:weather-sunset-up"),
    ("weekday_end", "Dag eindigt (werkdag)", "22:30", "mdi:weather-sunset-down"),
    ("weekend_start", "Dag begint (weekend)", "08:00", "mdi:weather-sunset-up"),
    ("weekend_end", "Dag eindigt (weekend)", "23:00", "mdi:weather-sunset-down"),
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    add([RoomTime(mgr, room, *t) for room in controlled_rooms(mgr) for t in TIMES])


class RoomTime(KlimaatEntity, TimeEntity):
    def __init__(self, mgr: KlimaatManager, room: Room, key: str, name: str, default: str, icon: str) -> None:
        super().__init__(mgr, room, key)
        self._attr_name = name
        self._attr_icon = icon
        self._default = default

    @property
    def native_value(self) -> time:
        return parse_time(self.room.settings.get(self._key), self._default)

    async def async_set_value(self, value: time) -> None:
        self.mgr.set_room(self.room.area_id, self._key, value.strftime("%H:%M"))
