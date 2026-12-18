"""Online learning from the 5-minute sample buffer of a room (pure python).

Sample format (dict):
    t   epoch seconds          T   room temp           H  humidity (optional)
    To  outdoor temp           g   (gE, gS, gW) kW/m2  ghi W/m2
    sp  airco setpoint or None mode 'auto'|'heat'|'cool'|'off'|other
    act 'heating'|'cooling'|'idle'|'off'|None (hvac_action)
    cv  1 if CV is heating     pw  airco electric power kW or None
    win 1 if a window is open
"""
from __future__ import annotations

from typing import Any, Sequence

from .thermal import RoomModel, cop_cool, cop_heat

SAMPLE_S = 300
WINDOW = 10  # samples -> 45 minutes


def _slope(ts: Sequence[float], ys: Sequence[float]) -> float:
    """Least-squares slope in K/h."""
    n = len(ts)
    mt = sum(ts) / n
    my = sum(ys) / n
    num = sum((t - mt) * (y - my) for t, y in zip(ts, ys))
    den = sum((t - mt) ** 2 for t in ts)
    if den <= 0:
        return 0.0
    return num / den * 3600.0


def _continuous(samples: Sequence[dict[str, Any]]) -> bool:
    for a, b in zip(samples, samples[1:]):
        if b["t"] - a["t"] > SAMPLE_S * 1.6:
            return False
    return all(s.get("T") is not None and s.get("To") is not None for s in samples)


def _act_info(s: dict[str, Any], rated_kw: float) -> tuple[float, float, bool]:
    """(heat, cool, known) activity in 0..1 of one sample."""
    act = s.get("act")
    mode = s.get("mode")
    if mode in (None, "off") or s.get("sp") is None:
        return 0.0, 0.0, True
    if act in ("heating", "preheating"):
        return 1.0, 0.0, True
    if act == "cooling":
        return 0.0, 1.0, True
    if act in ("idle", "off", "fan", "drying"):
        return 0.0, 0.0, True
    pw = s.get("pw")
    if pw is not None:
        frac = max(0.0, min(1.0, (pw - 0.04) / max(0.2, rated_kw)))
        if frac < 0.05:
            return 0.0, 0.0, True
        if mode == "heat":
            return frac, 0.0, True
        if mode == "cool":
            return 0.0, frac, True
        # auto without action info: direction from temperature vs setpoint
        return (frac, 0.0, True) if s["T"] < s["sp"] + 1.0 else (0.0, frac, True)
    return 0.0, 0.0, False


def _idle_by_offset(model: RoomModel, s: dict[str, Any]) -> tuple[float, float, bool]:
    """Activity of a sample without action/power info, judged from the learned setpoint offset:
    known idle if the room is clearly past the temperature the airco steers to."""
    sp, mode, T, To = s.get("sp"), s.get("mode"), s.get("T"), s.get("To")
    if sp is None or T is None or To is None or mode not in ("heat", "cool"):
        return 0.0, 0.0, False
    margin = 0.6 if model.offset.count(mode) >= 30 else 1.0
    teff = model.offset.achieved(sp, To, mode, bool(s.get("fq")))
    if mode == "heat" and T > teff + margin:
        return 0.0, 0.0, True
    if mode == "cool" and T < teff - margin:
        return 0.0, 0.0, True
    return 0.0, 0.0, False


def learn_step(model: RoomModel, samples: Sequence[dict[str, Any]], rated_kw: float = 1.0) -> dict[str, Any]:
    """Process the newest window of samples. Returns diagnostics."""
    info: dict[str, Any] = {"learned": []}
    if len(samples) < WINDOW:
        return info
    win = list(samples[-WINDOW:])
    if not _continuous(win):
        return info
    if any(s.get("win") for s in win):
        info["skip"] = "raam open"
        return info
    ts = [s["t"] for s in win]
    Ts = [s["T"] for s in win]
    slope = _slope(ts, Ts)
    n = len(win)
    Tm = sum(Ts) / n
    To = sum(s["To"] for s in win) / n
    g = [sum((s.get("g") or (0, 0, 0))[i] for s in win) / n for i in range(3)]
    acts = [_act_info(s, rated_kw) for s in win]
    known = all(a[2] for a in acts)
    heat = sum(a[0] for a in acts) / n
    cool = sum(a[1] for a in acts) / n
    cv = sum(1.0 if s.get("cv") else 0.0 for s in win) / n
    # radiators keep giving off heat for a while after the CV stopped: not "airco only" yet
    cv_tail = any(s.get("cvr") for s in win)
    # a defrost in the window: the airco gave less than it can (learned separately, see defrost.py)
    df = any(s.get("df") for s in win)
    info.update({"slope": slope, "heat": heat, "cool": cool})
    if df:
        info["skip_capacity"] = "ontdooien"

    # An inverter that holds the setpoint compensates exactly the losses, which makes the
    # passive physics unidentifiable.  Learn the passive model only from free-floating windows
    # (airco idle/off, CV off): night setback, solar heating, airco off periods.
    # Without a reliable hvac_action or a power reading the airco's activity is unknown, but a
    # room that is clearly above what the airco heats to (learned offset) means the unit idles:
    # "heat at a low setpoint" then counts as free-floating too.
    known_passive = known
    if not known:
        acts_p = [a if a[2] else _idle_by_offset(model, s) for a, s in zip(acts, win)]
        known_passive = all(a[2] for a in acts_p) and sum(a[0] + a[1] for a in acts_p) == 0
        if known_passive:
            info["idle_by"] = "offset"
    if known_passive and abs(slope) < 8 and heat + cool < 0.02 and cv == 0 and not cv_tail:
        err = model.learn_passive(slope, Tm, To, g, 0.0, 0.0, 0.0)
        info["learned"].append("passief")
        info["passive_err"] = err

    last = win[-1]
    sp = last.get("sp")
    mode = last.get("mode")
    same_sp = sp is not None and all(s.get("sp") == sp and s.get("mode") == mode for s in win)
    if same_sp and mode not in (None, "off") and known:
        regime = "heat" if heat >= cool else "cool"
        if heat == 0 and cool == 0:
            regime = "heat" if Tm < sp + 0.5 else "cool"
        teff = model.offset.achieved(sp, To, regime, bool(last.get("fq")))
        err = teff - Tm
        # three situations: airco only -> airco capacity; CV only -> CV; both -> the CV part on
        # top of what the airco model explains. Mixed / just-after-CV windows teach nothing.
        airco_only = cv == 0 and not cv_tail
        if heat >= 0.95 and err > 1.0 and airco_only and not df:
            model.learn_capacity("heat", slope, Tm, To, g)
            info["learned"].append("capaciteit-warm")
        elif cool >= 0.95 and err < -1.0:
            model.learn_capacity("cool", slope, Tm, To, g)
            info["learned"].append("capaciteit-koel")
        elif (heat >= 0.9 or cool >= 0.9) and airco_only and not df:
            model.learn_tau(err, slope)
        if cv >= 0.9:
            rate = 0.0
            if heat > 0.5:
                passive = model.passive_rate(Tm, To, g)
                rate = max(0.0, min(model.capacity("heat", To), err / model.tau.value - passive))
            model.learn_cv(slope, Tm, To, g, rate)
            info["learned"].append("cv" if heat <= 0.5 else "cv+airco")
        # deadbands at activity transitions
        prev, cur = win[-2], win[-1]
        if prev.get("act") == "idle" and cur.get("act") == "heating":
            model.db_heat.update(max(0.0, teff - cur["T"]))
        elif prev.get("act") == "idle" and cur.get("act") == "cooling":
            d = max(0.0, cur["T"] - teff)
            if mode == "auto":
                model.db_auto.update(d)
            else:
                model.db_cool.update(d)
        # electric power scale
        pw = last.get("pw")
        if pw is not None and (heat > 0.9 or cool > 0.9) and airco_only and not df:
            rate = abs(slope - model.passive_rate(Tm, To, g))
            th = rate * model.c_eff()
            cop = cop_heat(To) if heat > cool else cop_cool(To)
            model.learn_elec(pw, th / cop)

    # CV alone (airco off or idle): everything above the passive behaviour is the CV
    if cv >= 0.9 and not any(x.startswith("cv") for x in info["learned"]) and not df \
            and (mode in (None, "off") or (known and heat < 0.05)):
        model.learn_cv(slope, Tm, To, g, 0.0)
        info["learned"].append("cv")

    # COP: heat the airco delivered (room slope minus passive cooling) vs measured power, per fan
    # class; cooling the mirror image (heat removed = passive warming minus room slope).
    # Learned and shown always; the planner uses it only when the option is on.
    pws = [s.get("pw") for s in win]
    fq = [bool(s.get("fq")) for s in win]
    cmode = win[0].get("mode") if win else None
    if (cmode in ("heat", "cool") and all(p is not None for p in pws) and all(s.get("mode") == cmode for s in win)
            and cv == 0 and not cv_tail and not df
            and not any(s.get("win") for s in win) and all(x == fq[0] for x in fq)):
        pm = sum(pws) / n
        sgn = 1.0 if cmode == "heat" else -1.0
        th = sgn * (slope - model.passive_rate(Tm, To, g)) * model.c_eff()
        if pm >= 0.15 and th > 0.2 and 1.0 <= th / pm <= 7.0:
            model.cop.add(("laag" if fq[0] else "auto") + ("" if cmode == "heat" else "_koel"), To, th, pm)
            info["learned"].append("cop")
            info["cop"] = round(th / pm, 2)
    return info


def offset_step(model: RoomModel, samples: Sequence[dict[str, Any]], rated_kw: float = 1.0) -> dict[str, Any] | None:
    """Steady-state detection -> learn setpoint offset. Call every 15 minutes."""
    need = 19  # 90 minutes
    if len(samples) < need:
        return None
    win = list(samples[-need:])
    if not _continuous(win):
        return None
    sp = win[-1].get("sp")
    mode = win[-1].get("mode")
    if sp is None or mode in (None, "off"):
        return None
    if any(s.get("sp") != sp or s.get("mode") != mode or s.get("cv") or s.get("cvr") or s.get("df")
           or s.get("win") or s.get("st") for s in win):
        # "st": Constant draaien (high setpoint, fixed fan) says nothing about the normal offset
        return None
    # slope over the whole 90 min: an airco that cycles on/off makes the room swing ±0.4 K
    slope = _slope([s["t"] for s in win], [s["T"] for s in win])
    if abs(slope) > 0.15:
        return None
    acts = [_act_info(s, rated_kw) for s in win[-12:]]
    heat = sum(a[0] for a in acts) / len(acts)
    cool = sum(a[1] for a in acts) / len(acts)
    known = all(a[2] for a in acts)
    if known and heat + cool < 0.25:
        return None  # free floating inside the deadband: not a controlled steady state
    To = sum(s["To"] for s in win[-6:]) / 6
    Tm = sum(s["T"] for s in win[-12:]) / 12  # mean over an hour: averages the on/off cycling
    if heat or cool:
        regime = "heat" if heat >= cool else "cool"
    else:
        regime = "heat" if To < Tm else "cool"
    if mode == "heat":
        regime = "heat"
    elif mode == "cool":
        regime = "cool"
    quiet = bool(win[-1].get("fq"))
    if any(bool(s.get("fq")) != quiet for s in win):
        return None  # fan speed changed within the window
    err = model.offset.add_sample(sp, To, Tm, regime, quiet)
    return {"sp": sp, "achieved": Tm, "To": To, "regime": regime, "err": err, "quiet": quiet}


def score_predictions(model: RoomModel, pending: list[dict[str, Any]], now_ts: float, T_now: float | None) -> list[dict[str, Any]]:
    """Compare stored predictions whose time has come with the measured temperature."""
    keep = []
    for p in pending:
        if p["ts"] > now_ts:
            keep.append(p)
            continue
        if T_now is None or now_ts - p["ts"] > 900:
            continue
        e = T_now - p["T"]
        h = p["h"]
        if h in model.mae:
            model.mae[h].update(abs(e))
            model.bias[h].update(e)
    return keep
