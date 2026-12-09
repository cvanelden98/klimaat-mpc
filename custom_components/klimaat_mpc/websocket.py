"""Websocket API used by the dashboard panel."""
from __future__ import annotations

import time
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import CONF_GRID, CONF_PRICE, CONF_PV, CONF_WEATHER, DEFAULT_GLOBAL, DEFAULT_ROOM, DOMAIN, VERSION


def _mgr(hass: HomeAssistant):
    return hass.data.get(DOMAIN, {}).get("manager")


def _base_load(mgr) -> dict[str, Any]:
    """Household load without airco: value used now, where it comes from, learned hours."""
    from homeassistant.util import dt as dt_util

    h = dt_util.now().hour
    val, src = mgr.base_load_info(h)
    rest = mgr.airco_pw.base_h
    return {
        "now_kw": round(val, 3), "source": src,
        "learned_hours": sum(1 for e in mgr.pv.base if e.count >= 36),
        "standby_hours": mgr.airco_pw.learned_hours(),
        "standby_min_kw": round(min(v for v in rest if v is not None), 3) if any(v is not None for v in rest) else None,
    }


def _state(mgr) -> dict[str, Any]:
    rooms = [mgr.room_summary(r) for r in mgr.sorted_rooms()]
    g = mgr.global_now or {}
    pv_today = None
    if mgr.rooms:
        any_room = next((r for r in mgr.rooms.values() if r.plan_inputs), None)
        if any_room:
            inp = any_room.plan_inputs
            pv_today = round(sum(inp["pv"][:96]) * 0.25, 2)
    return {
        "version": VERSION,
        "ts": time.time(),
        "status": mgr.status,
        "settings": mgr.settings,
        "home": mgr.home,
        "expected_return": mgr.expected_return(),
        "arrivals_learned": len(mgr.arrivals.arrivals),
        "base_load": _base_load(mgr),
        "outdoor": g.get("To"),
        "cloud": g.get("cloud"),
        "ghi": round(g.get("ghi") or 0, 0),
        "pv_now": g.get("pv"),
        "grid_now": g.get("grid"),
        "price_now": g.get("price"),
        "price_live": g.get("price_live"),
        "pv_forecast_24h": pv_today,
        "has": {
            "pv": bool(mgr.conf.get(CONF_PV)),
            "price": bool(mgr.conf.get(CONF_PRICE)),
            "weather": bool(mgr.conf.get(CONF_WEATHER)),
            "grid": bool(mgr.conf.get(CONF_GRID)),
            "forecast": len(mgr.forecast),
            "price_forecast": len(mgr.prices),
        },
        "rooms": rooms,
    }


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_detail)
    websocket_api.async_register_command(hass, ws_forecast)
    websocket_api.async_register_command(hass, ws_set_global)
    websocket_api.async_register_command(hass, ws_set_room)
    websocket_api.async_register_command(hass, ws_reset)
    websocket_api.async_register_command(hass, ws_cancel_override)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    if mgr is None:
        connection.send_error(msg["id"], "not_ready", "Klimaat MPC is niet geladen")
        return
    last = {"ts": 0.0}

    @callback
    def push() -> None:
        now = time.time()
        if now - last["ts"] < 1.0:
            return
        last["ts"] = now
        connection.send_message(websocket_api.event_message(msg["id"], _state(mgr)))

    connection.subscriptions[msg["id"]] = mgr.add_listener(push)
    connection.send_result(msg["id"])
    connection.send_message(websocket_api.event_message(msg["id"], _state(mgr)))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/detail",
    vol.Required("area_id"): str,
    vol.Optional("hours", default=48): vol.Coerce(float),
})
@callback
def ws_detail(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    room = mgr.rooms.get(msg["area_id"]) if mgr else None
    if room is None:
        connection.send_error(msg["id"], "not_found", "Kamer niet gevonden")
        return
    connection.send_result(msg["id"], mgr.room_detail(room, min(168.0, msg["hours"])))


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/forecast"})
@callback
def ws_forecast(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    if mgr is None:
        connection.send_error(msg["id"], "not_ready", "Klimaat MPC is niet geladen")
        return
    connection.send_result(msg["id"], mgr.forecast_detail())


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/set_global",
    vol.Required("key"): vol.In(list(DEFAULT_GLOBAL)),
    vol.Required("value"): vol.Any(bool, int, float, str, None),
})
@websocket_api.require_admin
@callback
def ws_set_global(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    try:
        mgr.set_global(msg["key"], _coerce(DEFAULT_GLOBAL[msg["key"]], msg["value"]))
    except (ValueError, TypeError) as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/set_room",
    vol.Required("area_id"): str,
    vol.Required("key"): vol.In(list(DEFAULT_ROOM)),
    vol.Required("value"): vol.Any(bool, int, float, str, None),
})
@callback
def ws_set_room(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    if mgr is None or msg["area_id"] not in mgr.rooms:
        connection.send_error(msg["id"], "not_found", "Kamer niet gevonden")
        return
    try:
        mgr.set_room(msg["area_id"], msg["key"], _coerce(DEFAULT_ROOM[msg["key"]], msg["value"]))
    except (ValueError, TypeError) as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/reset_model", vol.Required("area_id"): str})
@websocket_api.require_admin
@callback
def ws_reset(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    if mgr is None or msg["area_id"] not in mgr.rooms:
        connection.send_error(msg["id"], "not_found", "Kamer niet gevonden")
        return
    mgr.reset_model(msg["area_id"])
    connection.send_result(msg["id"])


def _coerce(default: Any, value: Any) -> Any:
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        return int(float(value))
    if isinstance(default, float):
        return float(value)
    if isinstance(default, str):
        return str(value)
    return value


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/cancel_override", vol.Required("area_id"): str})
@websocket_api.async_response
async def ws_cancel_override(hass: HomeAssistant, connection: websocket_api.ActiveConnection,
                             msg: dict[str, Any]) -> None:
    mgr = _mgr(hass)
    room = mgr.rooms.get(msg["area_id"]) if mgr else None
    if room is None:
        connection.send_error(msg["id"], "not_found", "onbekende kamer")
        return
    await mgr.async_cancel_override(room)
    connection.send_result(msg["id"], {})
