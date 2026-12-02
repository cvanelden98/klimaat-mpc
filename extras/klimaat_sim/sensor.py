"""Virtual sensors: room temp/humidity, airco power, outdoor temp, PV, grid, price (with forecast)."""
from __future__ import annotations

import time
from typing import Any, Callable

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfPower, UnitOfTemperature
from homeassistant.helpers.device_registry import DeviceInfo

from .sim import House, outdoor, price

DOMAIN = "klimaat_sim"


async def async_setup_entry(hass, entry, add) -> None:
    house: House = entry.runtime_data
    ents: list[SensorEntity] = []
    for r in house.rooms.values():
        dev = DeviceInfo(identifiers={(DOMAIN, f"{r.key}_sensor")}, name=f"{r.name} sensor",
                         manufacturer="Klimaat Sim", model="sensor", suggested_area=r.name)
        ents.append(SimSensor(house, f"{r.key}_temp", "Temperatuur", dev, SensorDeviceClass.TEMPERATURE,
                              UnitOfTemperature.CELSIUS, lambda r=r: round(r.T, 1)))
        ents.append(SimSensor(house, f"{r.key}_hum", "Luchtvochtigheid", dev, SensorDeviceClass.HUMIDITY,
                              PERCENTAGE, lambda r=r: round(r.humidity)))
        adev = DeviceInfo(identifiers={(DOMAIN, f"{r.key}_airco")}, name=f"{r.name} airco",
                          manufacturer="Klimaat Sim", model="airco", suggested_area=r.name)
        ents.append(SimSensor(house, f"{r.key}_power", "Vermogen", adev, SensorDeviceClass.POWER,
                              UnitOfPower.WATT, lambda r=r: round(r.airco.power_kw * 1000)))
    gdev = DeviceInfo(identifiers={(DOMAIN, "house")}, name="Sim Huis", manufacturer="Klimaat Sim", model="huis")
    ents += [
        SimSensor(house, "outdoor", "Buitentemperatuur", gdev, SensorDeviceClass.TEMPERATURE,
                  UnitOfTemperature.CELSIUS, lambda: round(outdoor(time.time()), 1)),
        SimSensor(house, "pv", "Zonnepanelen", gdev, SensorDeviceClass.POWER, UnitOfPower.WATT,
                  lambda: round(house.pv_kw() * 1000)),
        SimSensor(house, "grid", "Net", gdev, SensorDeviceClass.POWER, UnitOfPower.WATT,
                  lambda: round(house.grid_kw() * 1000)),
        SimPrice(house, gdev),
    ]
    add(ents)


class SimSensor(SensorEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, house: House, key: str, name: str, dev: DeviceInfo, dc, unit, fn: Callable[[], Any]):
        self.house = house
        self._fn = fn
        self._attr_unique_id = f"sim_{key}"
        self._attr_name = name
        self._attr_device_info = dev
        self._attr_device_class = dc
        self._attr_native_unit_of_measurement = unit

    async def async_added_to_hass(self) -> None:
        self.house.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.house.listeners.remove(self.async_write_ha_state))

    @property
    def native_value(self) -> Any:
        return self._fn()


class SimPrice(SimSensor):
    _attr_state_class = None

    def __init__(self, house: House, dev: DeviceInfo) -> None:
        super().__init__(house, "price", "Stroomprijs", dev, None, "€/kWh", lambda: price(time.time()))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        today, tomorrow = self.house.price_forecast()
        return {"raw_today": today, "raw_tomorrow": tomorrow}
