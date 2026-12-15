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
room.airco = "climate.x"; room.steady_wait = None; room.steady = {}; room.steady_mem = M.SteadyMemory(); room.steady_ok_since = None; room.samples = []
room.changes = []; room.logs = []; room.replan = False; room.locked = {"key": "occ:1", "kind": "occupied", "mode": "heat", "sp": 19.5}
room.override = None; room.manual_until = 0; room.fan_until = 0; room.last_cmd = {}; room.now = {"T": 20.0}
room.add_log = lambda t, a, k="info": room.logs.append(t)
room.override_active = lambda: False
room.target_now = lambda: 20.0
room.high_now = lambda: 23.0
room.round_sp = lambda v: round(v * 2) / 2
room.changes_24h = lambda: sum(1 for c in room.changes if c > t - 86400)
room.airco_step = lambda: 0.5

# simple room: heat from airco depends on mode/setpoint/fan; losses to 5 °C outside
def airco_kw(T):
    a = hass.airco.attributes
    if hass.airco.state != "heat": return 0.0
    fan = {"auto": 2.5, "silent": 0.8, "low": 1.15, "medium": 1.9}.get(a["fan_mode"], 2.0)
    err = a["temperature"] - (T + 0.5)   # airco's own sensor reads a bit warm
    if err <= 0: return 0.0
    return min(fan, 2.0 * err + 0.3)
T, t = 20.0, 0.0
UA = 0.075  # kW/K -> 1.125 kW loss at 20 vs 5
C = 1.2     # kWh/K
log = []
import math
async def run(hours, To=5.0, extra=0.0, stop_at=None, swing=0.0, visit=None):
    global T, t
    for k in range(int(hours * 60)):
        q = airco_kw(T)
        # outdoor temperature rises towards the afternoon and drops again (±swing)
        to = To + swing * math.sin(math.pi * k / (hours * 60))
        mgr.global_now = {"To": to, "ghi": 0.0}
        ex = extra + (0.6 if visit and visit[0] * 60 <= k < visit[1] * 60 else 0.0)
        T += (q + ex - UA * (T - to)) / C / 60
        t += 60
        if k % 5 == 0:
            room.samples.append({"t": t, "T": T}); room.samples[:] = room.samples[-48:]
        r = {"T": T, "available": True, "mode": hass.airco.state, "sp": hass.airco.attributes["temperature"], "act": None}
        if stop_at and k == stop_at:
            room.settings["steady_mode"] = False
        await mgr._steady(room, r, t, True, room.locked, False)
        if k % 30 == 0:
            log.append((round(t/3600, 1), round(T, 2), hass.airco.attributes["temperature"], hass.airco.attributes["fan_mode"], bool(room.steady.get("active"))))
async def day(To, hours=10, swing=0.0, visit=None):
    """One day segment: start from the normal setting, run, end of day."""
    global T, t
    room.locked = {"key": f"occ:{To}:{len(days)}", "kind": "occupied", "mode": "heat", "sp": 21.0}
    hass.airco.state = "heat"; hass.airco.attributes.update({"temperature": 21.0, "fan_mode": "auto"})
    mgr.global_now = {"To": To, "ghi": 0.0}
    room.logs.clear(); log.clear(); n0 = len(hass.calls)
    await run(hours, To=To, swing=swing, visit=visit)
    days.append(To)
    temps = [x[1] for x in log[2:]]
    rms = (sum((v - 20.0) ** 2 for v in temps) / len(temps)) ** 0.5
    start = next((l for l in room.logs if l.startswith("Constant draaien:")), "-")
    adj = sum(1 for l in room.logs if "bijgestuurd" in l or "gestopt" in l)
    extra = f" swing ±{swing}" if swing else ""
    extra += f" bezoek {visit[0]}-{visit[1]}u" if visit else ""
    print(f"buiten {To:>4} °C{extra} | kamer {min(temps):.2f}–{max(temps):.2f} (rms {rms:.2f}) | bijsturingen {adj} | "
          f"airco-commando's {len(hass.calls)-n0} | start: {start.split('→')[-1].strip() if start != '-' else '-'}")
    if "-v" in sys.argv:
        for l in room.logs: print("     ", l)
    room.locked = {"key": "night", "kind": "setback", "mode": "heat", "sp": 19.0}
    await mgr._steady(room, {"T": T, "available": True, "mode": "heat", "sp": 23.0, "act": None}, t, True, room.locked, False)
    T = 20.0
    t += 14 * 3600  # night: the next day starts with a fresh 24 h change budget
    room.samples.clear()
days = []
async def main():
    for To in [5, 5, 0, 0, 5, -4, -4, 10, 10, 0, -6, 2, 8]:
        await day(To)
    print("-- wisselend weer / bezoek")
    await day(3, swing=4.0)
    await day(3, swing=4.0)
    await day(5, visit=(4, 6))
    print("geleerd:", [(r["To"], r["fan"], r["dsp"], round(r["n"],1)) for r in room.steady_mem.records])
    # summary for the test runner
    tot = len(hass.calls)
    print(f"totaal airco-commando's: {tot}")
    await handover_full_budget()
    await warm_cloud_lag()

async def handover_full_budget():
    """10-12: warm-up done (room 20.0, still rising ~1.5 K/h) while the 24 h change budget is full:
    Constant draaien must take over anyway instead of the planned setting (18.5) coming back."""
    global T, t
    t += 86400
    room.steady = {}; room.steady_retry = 0
    room.changes[:] = [t - 1200 * i for i in range(1, 20)]  # 19 changes in the last 24 h (budget full)
    room.locked = {"key": "occ:hand", "kind": "occupied", "mode": "heat", "sp": 18.5, "warm_done": t}
    hass.airco.state = "heat"; hass.airco.attributes.update({"temperature": 23.0, "fan_mode": "auto"})
    room.samples[:] = [{"t": t - 300 * (6 - i), "T": 19.75 + 0.04 * i} for i in range(7)]
    T = 20.0
    r = {"T": T, "available": True, "mode": "heat", "sp": 23.0, "act": None}
    started = await mgr._steady(room, r, t, True, room.locked, False)
    print(f"overdracht na opwarmen met vol budget: {'Constant draaien gestart' if started else room.steady_wait}"
          f" → airco {hass.airco.attributes['temperature']} °C, ventilator {hass.airco.attributes['fan_mode']}")
    assert started, room.steady_wait
    # without the warm-up hand-over the budget still applies
    room.steady = {}
    room.locked = {"key": "occ:hand2", "kind": "occupied", "mode": "heat", "sp": 18.5}
    assert not await mgr._steady(room, r, t, True, room.locked, False)
    assert "maximum" in (room.steady_wait or ""), room.steady_wait
    print("OVERDRACHT OK")
async def warm_cloud_lag():
    """15 Dec 07:50: airco switched on for the warm-up (23 °C), the cloud still reports "off" for
    3 minutes: the warm-up must not be forgotten. And 12 Dec 17:25: just after the warm-up the room
    dips (defrost) before Constant draaien could take over: keep warming instead of giving up."""
    global t
    t += 86400
    room.steady = {}; room.changes[:] = []
    room.locked = lk = {"key": "occ:lag", "kind": "occupied", "mode": "heat", "sp": 18.0, "warm": True, "warm_sp": 23.0}
    for k in range(4):
        r = {"T": 17.6, "available": True, "mode": "off" if k < 3 else "heat", "sp": 23.0, "act": None}
        await mgr._warmup(room, r, t + 60 * k, True, lk, False)
    assert lk.get("warm"), lk
    assert M.Room.airco_sp_now(room) == 23.0
    # really switched off for 20 minutes: then the warm-up ends
    for k in range(21):
        await mgr._warmup(room, {"T": 17.6, "available": True, "mode": "off", "sp": 23.0, "act": None}, t + 600 + 60 * k, True, lk, False)
    assert not lk.get("warm")
    # hand-over pending, room falls back 0.6 K: warm-up resumes (airco still on 23)
    lk.update({"warm": False, "warm_done": t, "warm_sp": 23.0})
    await mgr._warmup(room, {"T": 19.3, "available": True, "mode": "heat", "sp": 23.0, "act": None}, t + 900, True, lk, False)
    assert lk.get("warm") and lk.get("warm_done") is None, lk
    print("WARM-LAG OK")
asyncio.run(main())
