"""Base entities."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, NAME, SIGNAL_UPDATE, VERSION
from .manager import KlimaatManager, Room


class KlimaatEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, mgr: KlimaatManager, room: Room | None, key: str) -> None:
        self.mgr = mgr
        self.room = room
        self._key = key
        if room is None:
            self._attr_unique_id = f"{mgr.entry.entry_id}_global_{key}"
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{mgr.entry.entry_id}_global")},
                name=NAME, manufacturer="Klimaat MPC", model="Regelaar", sw_version=VERSION,
            )
        else:
            self._attr_unique_id = f"{mgr.entry.entry_id}_{room.area_id}_{key}"
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{mgr.entry.entry_id}_{room.area_id}")},
                name=f"Klimaat {room.name}", manufacturer="Klimaat MPC", model="Kamer-MPC",
                sw_version=VERSION, suggested_area=room.name,
            )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


def controlled_rooms(mgr: KlimaatManager) -> list[Room]:
    return [r for r in mgr.sorted_rooms() if r.controllable]
