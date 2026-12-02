"""Virtual airco + virtual CV thermostat."""
from __future__ import annotations

from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.helpers.device_registry import DeviceInfo

from .sim import House, SimRoom

DOMAIN = "klimaat_sim"


async def async_setup_entry(hass, entry, add) -> None:
    house: House = entry.runtime_data
    ents: list[ClimateEntity] = []
    for r in house.rooms.values():
        ents.append(SimAirco(house, r))
        if r.cv is not None:
            ents.append(SimCVEntity(house, r))
    add(ents)


def _dev(r: SimRoom, what: str) -> DeviceInfo:
    return DeviceInfo(identifiers={(DOMAIN, f"{r.key}_{what}")}, name=f"{r.name} {what}",
                      manufacturer="Klimaat Sim", model=what, suggested_area=r.name)


class _Base(ClimateEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, house: House, room: SimRoom) -> None:
        self.house = house
        self.r = room

    async def async_added_to_hass(self) -> None:
        self.house.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.house.listeners.remove(self.async_write_ha_state))

    @property
    def native_current_temperature(self) -> float:
        return round(self.r.T, 1)


class SimAirco(_Base):
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL, HVACMode.DRY, HVACMode.FAN_ONLY]
    _attr_fan_modes = ["auto", "low", "medium", "high"]
    _attr_swing_modes = ["off", "vertical", "horizontal", "both"]
    _attr_supported_features = (ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.FAN_MODE
                                | ClimateEntityFeature.SWING_MODE | ClimateEntityFeature.TURN_ON
                                | ClimateEntityFeature.TURN_OFF)
    _attr_min_temp = 16
    _attr_max_temp = 30

    def __init__(self, house: House, room: SimRoom) -> None:
        super().__init__(house, room)
        self._attr_unique_id = f"sim_airco_{room.key}"
        self._attr_device_info = _dev(room, "airco")

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode(self.r.airco.hvac_mode)

    @property
    def hvac_action(self) -> HVACAction:
        return HVACAction(self.r.airco.action)

    @property
    def native_target_temperature(self) -> float:
        return self.r.airco.target

    @property
    def fan_mode(self) -> str:
        return self.r.airco.fan_mode

    @property
    def swing_mode(self) -> str:
        return self.r.airco.swing_mode

    @property
    def current_humidity(self) -> float:
        return round(self.r.humidity)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if kwargs.get("hvac_mode"):
            self.r.airco.hvac_mode = str(kwargs["hvac_mode"])
        if kwargs.get(ATTR_TEMPERATURE) is not None:
            self.r.airco.target = float(kwargs[ATTR_TEMPERATURE])
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self.r.airco.hvac_mode = str(hvac_mode)
        self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        self.r.airco.fan_mode = fan_mode
        self.async_write_ha_state()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        self.r.airco.swing_mode = swing_mode
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT_COOL)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)


class SimCVEntity(_Base):
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]
    _attr_supported_features = (ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON
                                | ClimateEntityFeature.TURN_OFF)
    _attr_min_temp = 5
    _attr_max_temp = 28

    def __init__(self, house: House, room: SimRoom) -> None:
        super().__init__(house, room)
        self._attr_unique_id = f"sim_cv_{room.key}"
        self._attr_device_info = _dev(room, "cv")

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode(self.r.cv.hvac_mode)

    @property
    def hvac_action(self) -> HVACAction:
        if self.r.cv.hvac_mode == "off":
            return HVACAction.OFF
        return HVACAction.HEATING if self.r.cv.on else HVACAction.IDLE

    @property
    def native_target_temperature(self) -> float:
        return self.r.cv.target

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if kwargs.get("hvac_mode"):
            self.r.cv.hvac_mode = str(kwargs["hvac_mode"])
        if kwargs.get(ATTR_TEMPERATURE) is not None:
            self.r.cv.target = float(kwargs[ATTR_TEMPERATURE])
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self.r.cv.hvac_mode = str(hvac_mode)
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)
