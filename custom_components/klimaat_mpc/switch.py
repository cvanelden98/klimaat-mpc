"""Switches: active control (observe <-> act), vacation mode, per-room participation and override."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    ents: list[SwitchEntity] = [
        GlobalSwitch(mgr, "active_control", "Actief regelen", "mdi:robot"),
        GlobalSwitch(mgr, "vacation", "Vakantiemodus", "mdi:airplane"),
        GlobalSwitch(mgr, "solar_boost", "Zonne-buffer", "mdi:solar-power-variant"),
        GlobalSwitch(mgr, "expect_return", "Thuiskomst verwachten", "mdi:home-clock"),
    ]
    for room in controlled_rooms(mgr):
        ents.append(RoomSwitch(mgr, room, "control", "Meeregelen", "mdi:thermostat-auto"))
        ents.append(OverrideSwitch(mgr, room))
        if room.airco:
            ents.append(RoomSwitch(mgr, room, "steady_mode", "Constant draaien", "mdi:fan-clock"))
            ents.append(RoomSwitch(mgr, room, "use_cop", "Geleerde COP gebruiken", "mdi:flash-outline"))
            ents.append(RoomSwitch(mgr, room, "cool_adaptive", "Koelgrens volgt buitentemperatuur",
                                   "mdi:sun-thermometer"))
            sw = RoomSwitch(mgr, room, "action_reliable", "Airco-status betrouwbaar", "mdi:check-network")
            sw._attr_entity_category = EntityCategory.CONFIG
            ents.append(sw)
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


class OverrideSwitch(KlimaatEntity, SwitchEntity):
    """On while a HomeKit override or manual pause runs; turning it off cancels it.

    Turning it on starts an override at the current temperature (so HomeKit can also use it
    as "keep it like this for a while").
    """

    _attr_name = "Override"
    _attr_icon = "mdi:hand-back-right"

    def __init__(self, mgr: KlimaatManager, room: Room) -> None:
        super().__init__(mgr, room, "override")

    @property
    def is_on(self) -> bool:
        return self.room.override_active()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        r = self.room
        until = None
        if r.override:
            until = r.override["until"]
        elif r.manual_until:
            until = r.manual_until
        return {"tot": until, "doel": r.override["target"] if r.override else None,
                "bovengrens": r.override.get("high") if r.override else None}

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self.room.override_active():
            return
        t = self.room.target_now()
        if t is not None:
            await self.mgr.async_user_set_temperature(self.room, t)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.mgr.async_cancel_override(self.room)
