"""Klimaat MPC: self-learning model predictive control for airco + CV."""
from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, PANEL_COMPONENT, PANEL_STATIC, PANEL_URL, PLATFORMS, VERSION
from .manager import KlimaatManager
from .websocket import async_register_websocket

_LOGGER = logging.getLogger(__name__)


async def _register_panel(hass: HomeAssistant) -> None:
    data = hass.data.setdefault(DOMAIN, {})
    if not data.get("static"):
        path = str(Path(__file__).parent / "frontend")
        try:
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths([StaticPathConfig(PANEL_STATIC, path, False)])
        except ImportError:  # older HA
            hass.http.register_static_path(PANEL_STATIC, path, cache_headers=False)
        data["static"] = True
    if not data.get("panel"):
        from homeassistant.components import panel_custom

        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_URL,
            webcomponent_name=PANEL_COMPONENT,
            sidebar_title="Klimaat",
            sidebar_icon="mdi:home-thermometer",
            module_url=f"{PANEL_STATIC}/klimaat-mpc-panel.js?v={VERSION}",
            require_admin=False,
            config={},
        )
        data["panel"] = True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    mgr = KlimaatManager(hass, entry)
    await mgr.async_setup()
    hass.data.setdefault(DOMAIN, {})["manager"] = mgr
    entry.runtime_data = mgr
    if not hass.data[DOMAIN].get("ws"):
        async_register_websocket(hass)
        hass.data[DOMAIN]["ws"] = True
    await _register_panel(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    mgr: KlimaatManager = entry.runtime_data
    await mgr.async_unload()
    if ok:
        data = hass.data.get(DOMAIN, {})
        data.pop("manager", None)
        if data.get("panel"):
            from homeassistant.components import frontend

            frontend.async_remove_panel(hass, PANEL_URL)
            data["panel"] = False
    return ok
