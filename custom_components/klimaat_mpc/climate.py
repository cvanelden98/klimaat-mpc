"""Climate entity per room — the one to expose to HomeKit.

Modes: Uit / Verwarmen / Koelen / Automatisch (+ fan speed, swing and fan mode mirrored from
the airco, so HomeKit shows the same controls as the airco itself).
Automatisch = HA heat_cool: HomeKit shows "houd tussen <laag> en <hoog>". The airco itself only
ever gets heat (to the lower limit) or cool (when the room gets warmer than the upper limit).
A temperature or range set here acts as an override for `override_minutes` (default 60);
the switch "Override" (switch.klimaat_<kamer>_override) cancels it.
"""
from __future__ import annotations

import time
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.components.climate import ATTR_TARGET_TEMP_HIGH, ATTR_TARGET_TEMP_LOW
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room, _airco_mode

MODE_TO_HA = {"auto": HVACMode.HEAT_COOL, "heat": HVACMode.HEAT, "cool": HVACMode.COOL, "off": HVACMode.OFF}
HA_TO_MODE = {HVACMode.AUTO: "auto", HVACMode.HEAT_COOL: "auto", HVACMode.HEAT: "heat",
              HVACMode.COOL: "cool", HVACMode.OFF: "off"}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    add([KlimaatClimate(mgr, r) for r in controlled_rooms(mgr)])


class KlimaatClimate(KlimaatEntity, ClimateEntity):
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _enable_turn_on_off_backwards_compatibility = False
    _attr_translation_key = "room"

    def __init__(self, mgr: KlimaatManager, room: Room) -> None:
        super().__init__(mgr, room, "climate")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.room.airco:
            # mirror fan/swing/setpoint changes of the airco right away (HomeKit stays in sync)
            self.async_on_remove(async_track_state_change_event(
                self.hass, [self.room.airco], self._airco_changed))

    @callback
    def _airco_changed(self, _event: Any) -> None:
        self.async_write_ha_state()

    # ------------------------------------------------------------ helpers
    @property
    def _airco(self):
        return self.hass.states.get(self.room.airco) if self.room.airco else None

    @property
    def _active(self) -> bool:
        return bool(self.mgr.settings["active_control"])

    # ------------------------------------------------------------ features
    @property
    def supported_features(self) -> ClimateEntityFeature:
        f = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
        if self.room.airco:
            f |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        a = self._airco
        if a is not None:
            if a.attributes.get("fan_modes"):
                f |= ClimateEntityFeature.FAN_MODE
            if a.attributes.get("swing_modes"):
                f |= ClimateEntityFeature.SWING_MODE
            if a.attributes.get("swing_horizontal_modes") and hasattr(ClimateEntityFeature, "SWING_HORIZONTAL_MODE"):
                f |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
        return f

    @property
    def hvac_modes(self) -> list[HVACMode]:
        if not self.room.airco:
            return [HVACMode.OFF, HVACMode.HEAT]
        modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL]
        a = self._airco
        if a is not None:
            avail = a.attributes.get("hvac_modes") or []
            for extra in (HVACMode.DRY, HVACMode.FAN_ONLY):
                if extra in avail:
                    modes.append(extra)
        return modes

    @property
    def hvac_mode(self) -> HVACMode | None:
        if not self._active and self.room.airco:
            a = self._airco
            if a is None:
                return None
            m = _airco_mode(a.state)
            if m == "other":
                try:
                    return HVACMode(a.state)
                except ValueError:
                    return None
            return MODE_TO_HA.get(m or "off", HVACMode.OFF)
        mode = self.room.settings.get("room_mode", "auto")
        if not self.room.airco and mode == "auto":
            return HVACMode.HEAT
        return MODE_TO_HA.get(mode, HVACMode.HEAT_COOL)

    @property
    def hvac_action(self) -> HVACAction | None:
        if self.room.cv_on or (self.room.now or {}).get("cv"):
            return HVACAction.HEATING
        act = (self.room.now or {}).get("act")
        if act:
            try:
                return HVACAction(act)
            except ValueError:
                return None
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        return None

    @property
    def native_current_temperature(self) -> float | None:
        return (self.room.now or {}).get("T")

    @property
    def current_humidity(self) -> float | None:
        h = (self.room.now or {}).get("H")
        return round(h) if h is not None else None

    @property
    def native_target_temperature(self) -> float | None:
        if not self._active and self.room.airco:
            a = self._airco
            t = a.attributes.get("temperature") if a is not None else None
            return float(t) if t is not None else (self.room.now or {}).get("sp")
        return self.room.target_now()

    @property
    def native_target_temperature_low(self) -> float | None:
        if not self._active or not self.room.airco:
            return None
        return self.room.target_now()

    @property
    def native_target_temperature_high(self) -> float | None:
        if not self._active or not self.room.airco:
            return None
        hi = self.room.high_now()
        return hi if hi is not None else self.max_temp

    @property
    def min_temp(self) -> float:
        return 10.0

    @property
    def max_temp(self) -> float:
        return 30.0

    @property
    def fan_modes(self) -> list[str] | None:
        a = self._airco
        return list(a.attributes.get("fan_modes") or []) if a else None

    @property
    def fan_mode(self) -> str | None:
        a = self._airco
        return a.attributes.get("fan_mode") if a else None

    @property
    def swing_modes(self) -> list[str] | None:
        a = self._airco
        return list(a.attributes.get("swing_modes") or []) if a else None

    @property
    def swing_mode(self) -> str | None:
        a = self._airco
        return a.attributes.get("swing_mode") if a else None

    @property
    def swing_horizontal_modes(self) -> list[str] | None:
        a = self._airco
        return list(a.attributes.get("swing_horizontal_modes") or []) if a else None

    @property
    def swing_horizontal_mode(self) -> str | None:
        a = self._airco
        return a.attributes.get("swing_horizontal_mode") if a else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        r = self.room
        plan = r.plan or {}
        now = plan.get("now") or {}
        return {
            "regelmodus": "actief" if self._active else "observeren",
            "airco_setpoint_advies": r.airco_sp_now(),
            "reden": now.get("reason"),
            "override_tot": r.override["until"] if r.override else None,
            "bovengrens": r.high_now(),
            "handmatige_pauze_tot": r.manual_until or None,
            "cv_aan": r.cv_on,
            "cv_verwachte_opwarmtijd_min": r.cv_eta if r.cv_eta is None or r.cv_eta >= 0 else "stijgt niet",
            # the last decisions of the MPC, so they can be looked back on in the HA history
            "logboek": [time.strftime("%d-%m %H:%M ", time.localtime(e["ts"])) + ("✓ " if e.get("applied") else "")
                        + str(e["text"])[:160] for e in r.log[-8:]][::-1],
            "ontdooien": r.defrost.summary(time.time(), (r.mgr.global_now or {}).get("To"),
                                           (r.mgr.global_now or {}).get("RH")) if r.airco else None,
            "constant_draaien": (f"{r.steady.get('mode') or 'heat'} {r.steady['sp']:.1f} °C, ventilator {r.steady.get('fan')}"
                                 + (f"; kamer {r.steady['dev']:+.2f} K, verwacht {r.steady['exp']:+.2f} K"
                                    if r.steady.get("dev") is not None else "")
                                 if r.steady.get("active") else None),
            "nacht_uit_tot_nachttemp": bool(r.locked and r.locked.get("floor")),
            "vrij_zweven": bool(r.locked and r.locked.get("float")),
            "airco_vermogen_geschat": (r.now or {}).get("pw_est"),
            "airco_vermogen_kwaliteit": (r.now or {}).get("pw_q"),
            "constant_geleerd": len(r.steady_mem),
            "constant_status": r.steady_wait,
            # learned heating COP per fan class and outdoor band ("0" = 0..4 °C): [COP, measurements]
            "cop_geleerd": ({c: {str(b): [round(v, 2), round(w)] for cc, b, v, w in r.model.cop.summary() if cc == c}
                             for c in ("laag", "auto", "laag_koel", "auto_koel")} if r.airco else None),
            "leervoortgang": round(100 * r.model.passive.confidence()),
            "leermetingen": r.model.passive.count,
            "offset_metingen": r.model.offset.count("heat") + r.model.offset.count("cool"),
            "buitentemperatuur": (self.mgr.global_now or {}).get("To"),
            "laatste_leerstap": (getattr(r, "last_learn", None) or {}).get("learned")
            or (getattr(r, "last_learn", None) or {}).get("skip"),
        }

    @property
    def available(self) -> bool:
        return self.room.now.get("T") is not None if self.room.now else True

    # ------------------------------------------------------------ commands
    async def async_set_temperature(self, **kwargs: Any) -> None:
        mode = kwargs.get("hvac_mode")
        if mode is not None:
            await self.async_set_hvac_mode(mode)
        lo, hi = kwargs.get(ATTR_TARGET_TEMP_LOW), kwargs.get(ATTR_TARGET_TEMP_HIGH)
        t = kwargs.get(ATTR_TEMPERATURE)
        if lo is not None or hi is not None:
            await self.mgr.async_user_set_range(self.room, float(lo) if lo is not None else None,
                                                float(hi) if hi is not None else None)
        elif t is not None:
            await self.mgr.async_user_set_temperature(self.room, float(t))
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        mode = HA_TO_MODE.get(hvac_mode)
        if mode is None:
            # dry / fan_only: pass straight to the airco
            import time as _t

            await self.mgr.async_passthrough(self.room, "set_hvac_mode", {"hvac_mode": str(hvac_mode)})
            self.room.manual_until = _t.time() + 60 * float(self.mgr.settings["override_minutes"])
            self.room.last_cmd = {}
            self.room.add_log(f"Airco op {hvac_mode} gezet: MPC pauzeert "
                              f"{int(self.mgr.settings['override_minutes'])} min", True, "user")
            return
        await self.mgr.async_user_set_mode(self.room, mode)
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT_COOL if self.room.airco else HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self.mgr.async_user_set_fan(self.room, fan_mode)
        self.async_write_ha_state()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.mgr.async_passthrough(self.room, "set_swing_mode", {"swing_mode": swing_mode})

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        await self.mgr.async_passthrough(self.room, "set_swing_horizontal_mode",
                                         {"swing_horizontal_mode": swing_horizontal_mode})
