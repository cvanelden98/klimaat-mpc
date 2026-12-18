# Run: python3 tests/sim_steady.py .   (stubs Home Assistant; cooling: afkoelen + Constant draaien (mirror of heating))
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
mgr.global_now = {"To": 30.0}
async def noswitch(*a, **k): return False
mgr._regime_switch = noswitch
async def nosleep(*a): pass
M.asyncio.sleep = nosleep

HIGH = 23.0  # auto room: cooling holds the upper limit (default day_cool)
room = types.SimpleNamespace()
room.settings = dict(M.DEFAULT_ROOM, steady_mode=True, steady_fan="low", steady_sp=23.0, steady_sp_cool=20.0,
                     day_temp=20.0, day_cool=HIGH, room_mode="auto")
room.airco = "climate.x"; room.steady_wait = None; room.steady = {}; room.steady_mem = M.SteadyMemory()
room.steady_mem_cool = M.SteadyMemory(sign=-1); room.steady_ok_since = None; room.samples = []
room.changes = []; room.logs = []; room.replan = False
room.override = None; room.manual_until = 0; room.fan_until = 0; room.last_cmd = {}
room.add_log = lambda t, a, k="info": room.logs.append(t)
room.override_active = lambda: False
room.target_now = lambda: 20.0
room.high_now = lambda: HIGH
room.round_sp = lambda v: round(v * 2) / 2
room.changes_24h = lambda: sum(1 for c in room.changes if c > t - 86400)
room.airco_step = lambda: 0.5

def airco_kw(T):
    """Heat removed (kW): fan limits capacity; the airco's own sensor (high on the wall) reads warm."""
    a = hass.airco.attributes
    if hass.airco.state != "cool": return 0.0
    fan = {"auto": 3.0, "silent": 0.9, "low": 1.3, "medium": 2.1}.get(a["fan_mode"], 2.0)
    err = (T + 0.5) - a["temperature"]
    if err <= 0: return 0.0
    return min(fan, 2.0 * err + 0.3)
T, t = 27.0, 0.0
CUR_KEY = None
UA, C = 0.075, 1.2
import math
log = []
async def tick(To, sun):
    global T, t
    q = airco_kw(T)
    T += (sun - q + UA * (To - T)) / C / 60
    t += 60
    if int(t) % 300 == 0:
        room.samples.append({"t": t, "T": T}); room.samples[:] = room.samples[-48:]
    mgr.global_now = {"To": To, "ghi": 400.0}
    r = {"T": T, "available": True, "mode": hass.airco.state, "sp": hass.airco.attributes["temperature"], "act": None}
    lk = room.locked
    if lk is None:
        # Constant draaien stopped and asked for the plan to be re-applied (done by _control_room)
        room.locked = lk = {"key": CUR_KEY, "kind": "occupied", "mode": "cool", "sp": 23.0}
        hass.airco.state = "cool"; hass.airco.attributes.update({"temperature": 23.0, "fan_mode": "auto"})
    if not room.steady.get("active"):
        await mgr._warmup(room, r, t, True, lk, False)
    await mgr._steady(room, r, t, True, room.locked, False)

days = []
async def day(To, sun=0.5, T0=26.0, hours=10):
    """Hot day: the room starts warm, the planned cooling setting is 24; afkoelen then Constant draaien."""
    global T, t, CUR_KEY
    T = T0
    CUR_KEY = f"occ:{To}:{len(days)}"
    room.locked = {"key": CUR_KEY, "kind": "occupied", "mode": "cool", "sp": 23.0}
    hass.airco.state = "cool"; hass.airco.attributes.update({"temperature": 23.0, "fan_mode": "auto"})
    room.logs.clear(); log.clear(); n0 = len(hass.calls); room.samples.clear()
    fans = {}
    for k in range(hours * 60):
        await tick(To, sun)
        if k % 30 == 0:
            log.append((round(T, 2), hass.airco.attributes["temperature"], hass.airco.attributes["fan_mode"], bool(room.steady.get("active"))))
        if room.steady.get("active"):
            f = hass.airco.attributes["fan_mode"]; fans[f] = fans.get(f, 0) + 1
    days.append(To)
    later = [x[0] for x in log[6:]]
    rms = (sum((v - HIGH) ** 2 for v in later) / len(later)) ** 0.5
    print(f"buiten {To} °C zon {sun} kW | kamer na 3 u {min(later):.2f}–{max(later):.2f} (rms {rms:.2f}) | "
          f"commando's {len(hass.calls)-n0} | ventilator tijdens constant: {fans}")
    if "-v" in sys.argv:
        for l in room.logs: print("     ", l)
    # end of day
    room.locked = {"key": "night", "kind": "setback", "mode": "cool", "sp": 26.0}
    await mgr._steady(room, {"T": T, "available": True, "mode": "cool", "sp": 20.0, "act": None}, t, True, room.locked, False)
    t += 14 * 3600
    return rms, fans, list(room.logs)

async def main():
    rms, fans, logs = await day(30)
    assert any("afkoelen: eerst airco 20.0" in l or "afkoelen: airco cool 20.0" in l for l in logs), logs
    assert any(l.startswith("Constant draaien: kamer stabiel") and "airco cool" in l for l in logs), logs
    assert rms < 0.45, rms
    assert fans.get("low", 0) >= 0.6 * sum(fans.values()), fans  # mostly on the low fan
    for To, sun in [(30, 0.5), (33, 0.8), (27, 0.3), (33, 0.8), (35, 1.0)]:
        rms, fans, logs = await day(To, sun)
        assert rms < 0.6, (To, rms)
    print("geleerd (koelen):", [(r["To"], r["fan"], r["dsp"], round(r["n"], 1)) for r in room.steady_mem_cool.records])
    assert room.steady_mem_cool.records and not room.steady_mem.records
    print("KOELEN OK")

asyncio.run(main())
