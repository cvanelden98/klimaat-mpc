"""Klimaat Sim: virtual airco/CV/sensors/weather/price to test Klimaat MPC without real devices."""
from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from .sim import House

DOMAIN = "klimaat_sim"
PLATFORMS = ["climate", "sensor", "weather"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    house = House()
    entry.runtime_data = house

    async def _tick(_now) -> None:
        house.step()
        house.notify()

    entry.async_on_unload(async_track_time_interval(hass, _tick, timedelta(seconds=30)))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
