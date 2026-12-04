# Run: python3 tests/sim_steady.py .   (stubs Home Assistant; exercises "Constant draaien")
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
mgr.global_now = {"To": 5.0}
async def noswitch(*a, **k): return False
mgr._regime_switch = noswitch
async def nosleep(*a): pass
M.asyncio.sleep = nosleep

room = types.SimpleNamespace()
room.settings = dict(M.DEFAULT_ROOM, steady_mode=True, steady_fan="low", steady_sp=23.0, day_temp=20.0)
room.airco = "climate.x"; room.steady = {}; room.steady_ok_since = None; room.samples = []
room.changes = []; room.logs = []; room.replan = False; room.locked = {"key": "occ:1", "kind": "occupied", "mode": "heat", "sp": 19.5}
room.override = None; room.manual_until = 0; room.fan_until = 0; room.last_cmd = {}; room.now = {"T": 20.0}
room.add_log = lambda t, a, k="info": room.logs.append(t)
room.override_active = lambda: False
room.target_now = lambda: 20.0
room.high_now = lambda: 23.0
room.round_sp = lambda v: round(v * 2) / 2
room.changes_24h = lambda: len(room.changes)
room.airco_step = lambda: 0.5

# simple room: heat from airco depends on mode/setpoint/fan; losses to 5 °C outside
def airco_kw(T):
    a = hass.airco.attributes
    if hass.airco.state != "heat": return 0.0
    fan = {"auto": 2.5, "silent": 0.8, "low": 1.15, "medium": 1.7}.get(a["fan_mode"], 2.0)
    err = a["temperature"] - (T + 0.5)   # airco's own sensor reads a bit warm
    if err <= 0: return 0.0
    return min(fan, 2.0 * err + 0.3)
T, t = 20.0, 0.0
UA = 0.075  # kW/K -> 1.125 kW loss at 20 vs 5
C = 1.2     # kWh/K
log = []
async def run(hours, To=5.0, extra=0.0, stop_at=None):
    global T, t
    for k in range(int(hours * 60)):
        q = airco_kw(T)
        T += (q + extra - UA * (T - To)) / C / 60
        t += 60
        if k % 5 == 0:
            room.samples.append({"t": t, "T": T}); room.samples[:] = room.samples[-48:]
        r = {"T": T, "available": True, "mode": hass.airco.state, "sp": hass.airco.attributes["temperature"], "act": None}
        if stop_at and k == stop_at:
            room.settings["steady_mode"] = False
        await mgr._steady(room, r, t, True, room.locked, False)
        if k % 30 == 0:
            log.append((round(t/3600, 1), round(T, 2), hass.airco.attributes["temperature"], hass.airco.attributes["fan_mode"], bool(room.steady.get("active"))))
async def main():
    await run(3)
    print("na 3 uur (stabiel 5 °C buiten):"); [print("  ", x) for x in log[::2]]
    print("logboek:", room.logs)
    n = len(hass.calls)
    log.clear(); await run(4, extra=0.6)   # visitors: +0.6 kW
    print("bezoek +0.6 kW, 4 uur:", [x[1:4] for x in log[::2]]); print("logboek:", room.logs[-3:])
    log.clear(); await run(4, To=-3.0)     # frost
    print("vorst -3 °C, 4 uur:", [x[1:4] for x in log[::2]]); print("logboek:", room.logs[-3:])
    log.clear(); await run(0.2, stop_at=2)
    print("uitgezet:", room.logs[-1], "| fan:", hass.airco.attributes["fan_mode"], "| locked:", room.locked)
    print("airco-commando's totaal:", len(hass.calls), [c[0] for c in hass.calls])
asyncio.run(main())
