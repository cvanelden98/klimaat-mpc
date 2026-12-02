"""Virtual weather with an hourly forecast that matches the simulated outdoor conditions."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from homeassistant.components.weather import Forecast, WeatherEntity, WeatherEntityFeature
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.device_registry import DeviceInfo

from .sim import House, clouds, ghi, outdoor

DOMAIN = "klimaat_sim"


def _cond(ts: float) -> str:
    c = clouds(ts)
    if ghi(ts) <= 0 and c < 30:
        return "clear-night"
    return "sunny" if c < 25 else "partlycloudy" if c < 70 else "cloudy"


async def async_setup_entry(hass, entry, add) -> None:
    add([SimWeather(entry.runtime_data)])


class SimWeather(WeatherEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Weer"
    _attr_unique_id = "sim_weather"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = WeatherEntityFeature.FORECAST_HOURLY

    def __init__(self, house: House) -> None:
        self.house = house
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, "house")}, name="Sim Huis",
                                            manufacturer="Klimaat Sim", model="huis")

    async def async_added_to_hass(self) -> None:
        self.house.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.house.listeners.remove(self.async_write_ha_state))

    @property
    def native_temperature(self) -> float:
        return round(outdoor(time.time()), 1)

    @property
    def cloud_coverage(self) -> float:
        return round(clouds(time.time()))

    @property
    def humidity(self) -> float:
        return 80.0

    @property
    def condition(self) -> str:
        return _cond(time.time())

    async def async_forecast_hourly(self) -> list[Forecast]:
        start = int(time.time() // 3600 + 1) * 3600
        out: list[Forecast] = []
        for h in range(48):
            ts = start + h * 3600
            out.append(Forecast(
                datetime=datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                native_temperature=round(outdoor(ts), 1),
                cloud_coverage=round(clouds(ts)),
                condition=_cond(ts),
            ))
        return out
