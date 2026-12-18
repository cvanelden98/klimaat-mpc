# Run: python3 tests/sim_steady.py .   (stubs Home Assistant; vrij zweven: airco uit als het huis vanzelf stabiel blijft)
"""Exercise KlimaatManager._steady with Home Assistant stubbed out."""
import sys, types, asyncio, importlib.abc, importlib.machinery
from unittest.mock import MagicMock

class _Fake(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name == "homeassistant" or name.startswith("homeassistant.") or name == "voluptuous":
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
    def create_module(self, spec):
        m = MagicMock(name=spec.name); m.__path__ = []; m.__spec__ = spec
        m.callback = lambda f: f
        m.STATE_UNAVAILABLE = "unavailable"; m.STATE_UNKNOWN = "unknown"; m.ATTR_TEMPERATURE = "temperature"
        m.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
        return m
    def exec_module(self, module): pass
sys.meta_path.insert(0, _Fake())
sys.path.insert(0, sys.argv[1])
import custom_components.klimaat_mpc.manager as M

class St:
    def __init__(self, state, attrs): self.state, self.attributes = state, attrs
class Hass:
    def __init__(self): self.airco = St("heat", {"temperature": 21.0, "fan_mode": "auto", "fan_modes": ["auto","low","medium","high","turbo","silent"]}); self.calls = []
    class _S:
        pass
hass = Hass()
async def call(domain, service, data, blocking=True):
    hass.calls.append((service, {k: v for k, v in data.items() if k != "entity_id"}))
    a = hass.airco.attributes
    if service == "set_temperature": a["temperature"] = data["temperature"]
    if service == "set_hvac_mode": hass.airco.state = data["hvac_mode"]
    if service == "set_fan_mode": a["fan_mode"] = data["fan_mode"]
hass.services = types.SimpleNamespace(async_call=call)
hass.states = types.SimpleNamespace(get=lambda e: hass.airco)


mgr = M.KlimaatManager.__new__(M.KlimaatManager)
mgr.hass = hass; mgr.settings = {"active_control": True, "override_minutes": 60}
mgr.notify = lambda: None
mgr.global_now = {"To": 14.0}
async def nosleep(*a): pass
M.asyncio.sleep = nosleep
STEP = M.STEP_S

def make_room(mode="auto"):
    room = types.SimpleNamespace()
    room.settings = dict(M.DEFAULT_ROOM, room_mode=mode, day_temp=20.0, day_cool=23.0)
    room.airco = "climate.x"; room.steady = {}; room.changes = []; room.logs = []; room.replan = False
    room.add_log = lambda t, a, k="info": room.logs.append(t)
    room.target_now = lambda: 20.0
    room.high_now = lambda: 23.0
    room.round_sp = lambda v: round(v * 2) / 2
    room.model = types.SimpleNamespace(offset=types.SimpleNamespace(setpoint_for=lambda t, To, reg, q=False: t - 1 if reg == "heat" else t + 1))
    room.last_cmd = {}; room.now = {}
    return room

def plan(room, t0, free, seg_end=40):
    room.plan = {"ok": True, "free_T": free, "segments": [{"key": "occ:1", "start": 0, "end": seg_end}]}
    room.plan_inputs = {"t0": t0}

async def run():
    t = 1_000_000.0
    # 1) spring: room 21, without airco it stays 20.6..21.8 for the coming hours -> off after 15 min
    room = make_room()
    lk = room.locked = {"key": "occ:1", "kind": "occupied", "mode": "heat", "sp": 19.0, "teff": 20.0}
    hass.airco.state = "heat"; hass.airco.attributes["temperature"] = 19.0
    plan(room, t, [21.0 + 0.05 * k for k in range(16)] + [21.8] * 40)
    r = {"T": 21.0, "mode": "heat", "To": 14.0}
    for k in range(4):
        fl = await mgr._free_float(room, r, t + 300 * k, True, lk, False)
    assert fl and lk.get("float") and hass.airco.state == "off", (fl, lk, hass.airco.state)
    assert room.changes == [], room.changes
    print("1", room.logs[-1])
    # evening: the room sinks towards 20 -> heat on with the planned setting
    r = {"T": 20.08, "mode": "off", "To": 12.0}
    fl = await mgr._free_float(room, r, t + 3600, True, lk, False)
    assert not fl and hass.airco.state == "heat" and hass.airco.attributes["temperature"] == 19.0
    assert lk.get("float_block") and room.changes == []
    print("1b", room.logs[-1])
    # within the hour: no new float even with a good forecast
    plan(room, t + 3700, [21.0] * 50)
    r = {"T": 21.0, "mode": "heat", "To": 14.0}
    for k in range(5):
        assert not await mgr._free_float(room, r, t + 3700 + 300 * k, True, lk, False)

    # 2) sunny spring afternoon in an auto room: floats up to the upper limit -> cooling
    room = make_room()
    lk = room.locked = {"key": "occ:1", "kind": "occupied", "mode": "heat", "sp": 19.0, "teff": 20.0}
    hass.airco.state = "heat"
    plan(room, t, [21.5] * 50)
    r = {"T": 21.5, "mode": "heat", "To": 16.0}
    for k in range(4):
        await mgr._free_float(room, r, t + 300 * k, True, lk, False)
    assert lk.get("float")
    r = {"T": 22.95, "mode": "off", "To": 18.0}
    await mgr._free_float(room, r, t + 5000, True, lk, False)
    assert hass.airco.state == "cool" and lk["mode"] == "cool" and hass.airco.attributes["temperature"] == 24.0, (hass.airco.state, lk)
    print("2", room.logs[-1])

    # 3) cold evening coming: forecast drops below 20.15 within 3 h -> stays on
    room = make_room()
    lk = room.locked = {"key": "occ:1", "kind": "occupied", "mode": "heat", "sp": 19.0, "teff": 20.0}
    hass.airco.state = "heat"
    plan(room, t, [21.0 - 0.1 * k for k in range(50)])
    r = {"T": 21.0, "mode": "heat", "To": 6.0}
    for k in range(6):
        assert not await mgr._free_float(room, r, t + 300 * k, True, lk, False)
    # ...but only the rest of the period counts: the day ends in 45 min -> float until then is fine
    plan(room, t + 1800, [21.0 - 0.1 * k for k in range(50)], seg_end=3)
    for k in range(4):
        fl = await mgr._free_float(room, r, t + 1800 + 300 * k, True, lk, False)
    assert fl, lk

    # 4) cooling-only bedroom in summer: night cool enough by itself -> off
    room = make_room("cool")
    room.target_now = lambda: 22.0
    lk = room.locked = {"key": "occ:1", "kind": "occupied", "mode": "cool", "sp": 23.0, "teff": 22.0}
    hass.airco.state = "cool"
    plan(room, t, [21.0 - 0.05 * k for k in range(50)])
    r = {"T": 21.0, "mode": "cool", "To": 15.0}
    for k in range(4):
        fl = await mgr._free_float(room, r, t + 300 * k, True, lk, False)
    assert fl and hass.airco.state == "off"
    # observe mode / manual pause ends the float without touching the airco
    assert not await mgr._free_float(room, r, t + 2000, True, lk, True) and not lk.get("float")
    # option off: never floats
    room = make_room(); room.settings["free_float"] = False
    lk = room.locked = {"key": "occ:1", "kind": "occupied", "mode": "heat", "sp": 19.0, "teff": 20.0}
    hass.airco.state = "heat"; plan(room, t, [21.0] * 50)
    for k in range(6):
        assert not await mgr._free_float(room, {"T": 21.0, "mode": "heat", "To": 14.0}, t + 300 * k, True, lk, False)
    print("VRIJ ZWEVEN OK")

asyncio.run(run())
