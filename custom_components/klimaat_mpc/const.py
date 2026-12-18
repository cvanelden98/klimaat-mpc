"""Constants for Klimaat MPC."""
from __future__ import annotations

DOMAIN = "klimaat_mpc"
NAME = "Klimaat MPC"
VERSION = "0.9.33"

PLATFORMS = ["climate", "sensor", "switch", "number", "time", "select"]

SIGNAL_UPDATE = f"{DOMAIN}_update"

PANEL_URL = "klimaat-mpc"
PANEL_STATIC = "/klimaat_mpc_static"
PANEL_COMPONENT = "klimaat-mpc-panel"

# global config (config entry data/options)
CONF_WEATHER = "weather_entity"
CONF_OUTDOOR = "outdoor_sensor"
CONF_PRESENCE = "presence_entity"
CONF_PRICE = "price_sensor"
CONF_PV = "pv_power_sensor"
CONF_GRID = "grid_power_sensor"
CONF_GRID_INVERT = "grid_invert"
CONF_PV_KWP = "pv_kwp"
# big consumers (status or power entities, e.g. the dishwasher): while they run, the airco power is
# not estimated from the whole-house (P1) meter
CONF_BUSY = "busy_entities"
CONF_ROOMS = "rooms"

# room config
CONF_AREA = "area_id"
CONF_AIRCO = "airco_entity"
CONF_CV = "cv_entity"
CONF_TEMP = "temperature_sensor"
CONF_HUM = "humidity_sensor"
CONF_POWER = "airco_power_sensor"
CONF_WINDOW = "window_sensor"
CONF_NOMINAL = "nominal_kw"
CONF_RATED_ELEC = "rated_elec_kw"

STEP_S = 900
HORIZON = 120  # 30 h of 15 minutes
SAMPLE_S = 300
HISTORY_DAYS = 7

DEFAULT_GLOBAL = {
    "active_control": False,
    "vacation": False,
    "vacation_since": None,
    # local "YYYY-MM-DDTHH:MM"; "" = open end. MPC plans the home-coming (pre-heat/-cool) and ends vacation itself
    "vacation_until": "",
    "vacation_temp": 15.0,
    "vacation_cool": False,  # summer: no cooling at all while away on vacation (unless enabled)
    "vacation_cool_max": 30.0,
    "override_minutes": 60,
    "fixed_price": 0.25,
    "feed_in_price": 0.05,
    # net value of feeding back from a date on (e.g. end of net metering 1-1-2027): vergoeding − terugleverkosten
    "feed_in_price_next": 0.05,
    "feed_in_next_date": "2027-01-01",
    "gas_price": 1.40,
    "cv_efficiency": 0.95,
    "switch_penalty": 0.10,
    "comfort_weight": 2.0,
    "base_load_kw": 0.4,
    "solar_boost": True,
    "max_boost": 1.0,
    # while away: learn when someone usually comes home and buffer solar heat/cold before that
    "expect_return": True,
}

DEFAULT_ROOM = {
    "hidden": False,
    "control": True,
    "day_temp": 21.0,
    "night_temp": 18.0,
    # upper limit during the day: above this an "auto" room switches the airco to cooling
    "day_cool": 23.0,
    "cool_max": 26.0,
    "comfort_tol": 0.3,
    "weekday_start": "07:00",
    "weekday_end": "22:30",
    "weekend_start": "08:00",
    "weekend_end": "23:00",
    # Friday evening = weekend end time, Sunday evening = weekday end time
    "evening_weekend": True,
    "room_mode": "auto",
    "setback_mode": "auto",
    "cv_strategy": "assist",
    "cv_primary_below": -10.0,
    "cv_assist_delay": 30,
    # CV assists only when the airco alone would need longer than this to reach the target
    "cv_max_eta": 120,
    "cv_off_temp": 15.0,
    "preheat_max": 180,
    "coast_max": 60,
    "max_changes": 8,
    "emergency_hyst": 1.5,
    "emergency_interval": 120,
    # does the airco report hvac_action (heating/idle) truthfully? Off = ignore it
    "action_reliable": True,
    # "Constant draaien": during the day, once the room is stable, run the airco continuously on a
    # high setpoint with a fixed low fan instead of letting it cycle (off = normal behaviour)
    # hot day: the cooling limit rises 0.5 K per K that it is warmer than 26 °C outside, max 26 °C
    "cool_adaptive": True,
    "cool_adapt_start": 26.0,
    "cool_adapt_slope": 0.5,
    "cool_adapt_max": 26.0,
    # fan speed while the airco heats/cools at night or when away (auto = the airco decides)
    "night_fan": "low",
    "steady_mode": False,
    # plan with the learned COP (from the P1 power) instead of the standard formula
    "use_cop": False,
    # airco off while outside temperature + sun keep the room within the comfort limits by themselves
    "free_float": True,
    "steady_fan": "low",
    "steady_sp": 23.0,
    # Constant draaien / pre-cooling while cooling: the lowest airco setting (mirror of steady_sp)
    "steady_sp_cool": 20.0,
}

ROOM_MODES = ["auto", "heat", "cool", "off"]
SETBACK_MODES = ["auto", "optimal", "regime"]
STEADY_FANS = ["silent", "low", "medium"]
NIGHT_FANS = ["auto", "silent", "low"]
FAN_ORDER = ["silent", "low", "medium", "high", "turbo"]
CV_STRATEGIES = ["off", "assist", "assist_primary"]
