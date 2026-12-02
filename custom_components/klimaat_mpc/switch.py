"""Switches: active control (observe <-> act), vacation mode, per-room participation."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    ents: list[SwitchEntity] = [
        GlobalSwitch(mgr, "active_control", "Actief regelen", "mdi:robot"),
        GlobalSwitch(mgr, "vacation", "Vakantiemodus", "mdi:airplane"),
        GlobalSwitch(mgr, "solar_boost", "Zonne-buffer", "mdi:solar-power-variant"),
    ]
    for room in controlled_rooms(mgr):
        ents.append(RoomSwitch(mgr, room, "control", "Meeregelen", "mdi:thermostat-auto"))
    add(ents)


class GlobalSwitch(KlimaatEntity, SwitchEntity):
    def __init__(self, mgr: KlimaatManager, key: str, name: str, icon: str) -> None:
        super().__init__(mgr, None, key)
        self._attr_name = name
        self._attr_icon = icon

    @property
    def is_on(self) -> bool:
        return bool(self.mgr.settings.get(self._key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.mgr.set_global(self._key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.mgr.set_global(self._key, False)


class RoomSwitch(KlimaatEntity, SwitchEntity):
    def __init__(self, mgr: KlimaatManager, room: Room, key: str, name: str, icon: str) -> None:
        super().__init__(mgr, room, key)
        self._attr_name = name
        self._attr_icon = icon

    @property
    def is_on(self) -> bool:
        return bool(self.room.settings.get(self._key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.mgr.set_room(self.room.area_id, self._key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.mgr.set_room(self.room.area_id, self._key, False)
