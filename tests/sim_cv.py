# Run: python3 tests/sim_cv.py   (stubs Home Assistant; CV assist only when the airco alone takes too long)
import sys, types, asyncio, importlib.abc, importlib.machinery
from unittest.mock import MagicMock
class F(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, n, p, t=None):
        if n=="homeassistant" or n.startswith("homeassistant.") or n=="voluptuous":
            return importlib.machinery.ModuleSpec(n,self,is_package=True)
    def create_module(self, spec):
        m=MagicMock(name=spec.name); m.__path__=[]; m.__spec__=spec; m.callback=lambda f:f
        m.STATE_UNAVAILABLE="unavailable"; m.STATE_UNKNOWN="unknown"; m.ATTR_TEMPERATURE="temperature"; return m
    def exec_module(self, m): pass
sys.meta_path.insert(0,F()); sys.path.insert(0,'.')
import custom_components.klimaat_mpc.manager as M
from custom_components.klimaat_mpc.core.defrost import DefrostLearner
mgr=M.KlimaatManager.__new__(M.KlimaatManager)
def mk():
    room=types.SimpleNamespace(settings=dict(M.DEFAULT_ROOM, day_temp=20.0), plan={"now":{}}, override=None,
        locked={"kind":"occupied","target":20.0}, samples=[], defrost=DefrostLearner(), cv_on=False, cv_assist_since=None,
        airco="climate.x", cv="climate.cv", cv_eta=None, logs=[])
    room.target_now=lambda:20.0
    room.add_log=lambda t,a,k="": room.logs.append(t)
    return room
async def scen(name, rise_kh, T0, defrost_every=None, minutes=150, profile=None):
    room=mk(); T=T0; first=None
    for m in range(minutes):
        ts=m*60.0
        if defrost_every and m % defrost_every == 0 and m>0:
            room.defrost.last_ts=ts  # defrost happening now
        T += (profile(m) if profile else rise_kh)/60
        if m%5==0: room.samples.append({"t":ts,"T":T})
        r={"T":T,"act":"heating","mode":"heat","sp":23.0,"pw":1.3}
        await mgr._control_cv(room, r, ts, False)
        if room.cv_on and first is None: first=m
    print(f"{name}: CV aan na {first} min; eta {room.cv_eta}; log {room.logs[:2]}")
    return first
async def main():
    a=await scen("normaal opwarmen 1,5 K/u vanaf 17,5", 1.5, 17.5)
    assert a is None
    b=await scen("langzaam 0,5 K/u (ontdooien) vanaf 17,5", 0.5, 17.5, defrost_every=40)
    assert b is not None and b >= 30
    c=await scen("stijgt niet vanaf 18", 0.0, 18.0)
    assert c is not None
    d=await scen("bijna op doel 19,6 en traag", 0.2, 19.6)
    assert d is None
    # real case 11 Dec: room falls 19.8 -> 18.7 in an hour, then the airco catches up at ~1.5 K/h:
    # once it is rising clearly the CV is not needed (it called the CV at 09:46 before)
    e=await scen("eerst dalen, dan weer stijgen", 0, 19.8, profile=lambda m: -1.1 if m < 60 else 1.5, minutes=110)
    assert e is None or e < 60
    print("CV OK")
asyncio.run(main())
