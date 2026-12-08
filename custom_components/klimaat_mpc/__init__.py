"""Klimaat MPC: self-learning model predictive control for airco + CV."""
from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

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
    _register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    _remove_stale_devices(hass, entry, mgr)
    return True


def _wanted_ids(entry: ConfigEntry, mgr: KlimaatManager) -> set[str]:
    return {f"{entry.entry_id}_global"} | {
        f"{entry.entry_id}_{r.area_id}" for r in mgr.rooms.values() if r.controllable
    }


def _remove_stale_devices(hass: HomeAssistant, entry: ConfigEntry, mgr: KlimaatManager) -> None:
    """Drop devices (and their entities) of rooms that are no longer linked to an airco/CV."""
    reg = dr.async_get(hass)
    keep = _wanted_ids(entry, mgr)
    for dev in dr.async_entries_for_config_entry(reg, entry.entry_id):
        ids = {i[1] for i in dev.identifiers if i[0] == DOMAIN}
        if ids and not ids & keep:
            _LOGGER.info("Removing stale device %s", dev.name)
            reg.async_remove_device(dev.id)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry) -> bool:
    """Allow deleting a room device in the UI once the room is no longer linked."""
    mgr: KlimaatManager = entry.runtime_data
    ids = {i[1] for i in device.identifiers if i[0] == DOMAIN}
    return not ids & _wanted_ids(entry, mgr)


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


def _register_services(hass: HomeAssistant) -> None:
    """klimaat_mpc.geschiedenis: the recorded room history (what the panel graph shows) as data,
    averaged per interval, so it can be read by scripts, assistants and the like."""
    import time as _time

    import voluptuous as vol
    from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse
    from homeassistant.helpers import config_validation as cv
    from homeassistant.util import dt as _dt

    if hass.services.has_service(DOMAIN, "geschiedenis"):
        return

    async def _history(call: ServiceCall) -> ServiceResponse:
        mgr = hass.data.get(DOMAIN, {}).get("manager")
        if mgr is None:
            return {"kamers": {}}
        hours = float(call.data.get("uren", 24))
        step = max(5, int(call.data.get("interval_minuten", 15))) * 60
        want = call.data.get("kamer")
        since = _time.time() - hours * 3600
        out: dict = {}
        for aid, room in mgr.rooms.items():
            if want and want not in (aid, room.name):
                continue
            buckets: dict[int, list] = {}
            for h in room.history:
                if h[0] < since:
                    continue
                buckets.setdefault(int(h[0] // step) * step, []).append(h)
            rows = []
            for b in sorted(buckets):
                hs = buckets[b]

                def avg(i: int, hs=hs):
                    v = [x[i] for x in hs if len(x) > i and x[i] is not None]
                    return round(sum(v) / len(v), 2) if v else None

                rows.append({
                    "tijd": _dt.as_local(_dt.utc_from_timestamp(b)).strftime("%d-%m %H:%M"),
                    "kamer": avg(1), "buiten": avg(3), "airco_stand": avg(4), "doel": avg(5),
                    "plan": avg(6), "airco_kw": avg(11), "cv": round(sum(1 for x in hs if x[8]) / len(hs), 2),
                })
            out[room.name] = rows
        return {"kamers": out}

    hass.services.async_register(
        DOMAIN, "geschiedenis", _history,
        schema=vol.Schema({
            vol.Optional("kamer"): cv.string,
            vol.Optional("uren", default=24): vol.All(vol.Coerce(float), vol.Range(min=1, max=168)),
            vol.Optional("interval_minuten", default=15): vol.All(vol.Coerce(int), vol.Range(min=5, max=240)),
        }),
        supports_response=SupportsResponse.ONLY,
    )
