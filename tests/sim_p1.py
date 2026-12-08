# Run in tests/run_sim.html?t=sim_p1.py  (Home Assistant stubbed)
"""KlimaatManager._estimate_airco_power: P1 + PV + dishwasher -> pw for the room whose airco is on."""
import sys, types, importlib.abc, importlib.machinery
from datetime import datetime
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
    def __init__(self, state, attrs=None): self.state, self.attributes = state, attrs or {}
states = {"sensor.vaatwasser_status": St("ready")}
mgr = M.KlimaatManager.__new__(M.KlimaatManager)
mgr.hass = types.SimpleNamespace(states=types.SimpleNamespace(get=lambda e: states.get(e)))
mgr.conf = {"grid_power_sensor": "sensor.p1", "pv_power_sensor": "sensor.pv",
            "busy_entities": ["sensor.vaatwasser_status"]}
mgr.airco_pw = M.AircoPowerEstimator()
def room(aid, airco, power=None):
    return types.SimpleNamespace(airco=airco, conf={"rated_elec_kw": 1.5, **({"airco_power_sensor": power} if power else {})})
mgr.rooms = {"woonkamer": room("woonkamer", "climate.wk"), "slaapkamer": room("slaapkamer", "climate.sk")}

def tick(t, hour, grid, pv, wk_mode, sk_mode="off"):
    g = {"grid": grid, "pv": pv, "ghi": 0}
    reads = {"woonkamer": {"mode": wk_mode, "pw": None}, "slaapkamer": {"mode": sk_mode, "pw": None}}
    mgr._estimate_airco_power(datetime(2026, 12, 9, hour, 0), t, g, reads)
    return g, reads

t = 0
# 21:00-23:00 airco off -> rest of the house is learned
for m in range(120):
    t += 60; tick(t, 21 + m // 60, 0.2, None, "off")
# 23:00-01:00 airco heat, 0.6 kW
for m in range(120):
    t += 60; g, r = tick(t, (23 + m // 60) % 24, 0.8, None, "heat")
print("airco aan:", g["airco_pw"], g["airco_pw_q"], "| woonkamer pw:", r["woonkamer"]["pw"], "| slaapkamer:", r["slaapkamer"].get("pw_est"))
assert abs(g["airco_pw"] - 0.6) < 0.05 and r["woonkamer"]["pw"] == g["airco_pw"] and r["slaapkamer"]["pw"] is None
# dishwasher runs -> no estimate
states["sensor.vaatwasser_status"] = St("run")
t += 60; g, r = tick(t, 1, 2.6, None, "heat")
print("vaatwasser:", g["airco_pw"], g["airco_pw_q"], r["woonkamer"]["pw"])
assert g["airco_pw"] is None and r["woonkamer"]["pw"] is None
states["sensor.vaatwasser_status"] = St("finished")
# both airco's on: total known, not given to a room
for m in range(6):
    t += 60; g, r = tick(t, 2, 1.1, None, "heat", "cool")
print("beide aan:", g["airco_pw"], r["woonkamer"]["pw"], r["slaapkamer"]["pw"])
assert r["woonkamer"]["pw"] is None and r["slaapkamer"]["pw"] is None
# no grid sensor value -> nothing, no crash
t += 60; g, r = tick(t, 2, None, None, "heat")
assert g.get("airco_pw") is None
print("SIM P1 OK")
