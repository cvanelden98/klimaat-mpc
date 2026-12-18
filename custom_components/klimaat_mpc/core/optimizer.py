"""Event-based model predictive controller.

The airco may only be changed at a handful of moments (no constant beeping), so instead of
optimising a setpoint per time step the MPC optimises *events*:

* every schedule segment (day / night / away / vacation / override) gets a level
  (temperature the airco should achieve, or airco off),
* future day segments may start earlier (pre-heat / pre-cool); night/away never starts early,
* optionally one "solar buffer" window per day, where surplus PV is used to store heat
  (or cold) in the building.

Each candidate plan is simulated with the learned closed-loop room model and scored on
energy cost (dynamic price, PV self-consumption, gas for the CV), comfort and the number of
setpoint changes.  Coordinate descent over the segments keeps it fast (pure python).
"""
from __future__ import annotations

from typing import Any

from .offset import setpoint_from_params
from .cop import cop_lookup
from .thermal import cop_cool, cop_heat, simulate

GAS_KWH_PER_M3 = 8.8
EXPECTED_W = 0.35  # comfort weight of the segment of an expected (learned) home-coming


def _regime(prob: dict[str, Any], seg: dict[str, Any]) -> str:
    rm = prob["room_mode"]
    if rm in ("heat", "cool"):
        return rm
    p = prob["params"]
    a = max(1e-3, p["a"])
    s = max(0, seg["start"])
    e = min(prob["n"], max(s + 1, seg["end"]))
    teq = 0.0
    cnt = 0
    for k in range(s, e):
        g = prob["g3"][k]
        teq += prob["tout"][k] + (p["sE"] * g[0] + p["sS"] * g[1] + p["sW"] * g[2] + p["c0"]) / a
        cnt += 1
    if cnt == 0:
        return "heat"
    teq /= cnt
    # "auto" room: the airco heats to the lower limit and only switches to cooling when the room
    # would drift above the upper limit by itself (sun, visitors, summer)
    return "cool" if teq > seg["high"] - 1.0 else "heat"


def _mean_tout(prob: dict[str, Any], seg: dict[str, Any]) -> float:
    s = max(0, seg["start"])
    e = min(prob["n"], max(s + 1, seg["end"]))
    vals = prob["tout"][s:e] or [prob["tout"][0]]
    return sum(vals) / len(vals)


def _segment_setup(prob: dict[str, Any], seg: dict[str, Any]) -> dict[str, Any]:
    """Options (teff, mode) + CV behaviour for one segment."""
    regime = _regime(prob, seg)
    rm = prob["room_mode"]
    # a heat-only / cool-only room never uses the opposite setback level
    # (cool room at night/away: may get warm up to cool_max, never "cool to the night temperature")
    sreg = rm if rm in ("heat", "cool") else regime
    has_airco = prob["has_airco"]
    has_cv = prob["has_cv"]
    strat = prob["cv_strategy"]
    kind = seg["kind"]
    cv_primary = (
        has_cv
        and regime == "heat"
        and rm != "cool"
        and (not has_airco or (strat == "assist_primary" and _mean_tout(prob, seg) < prob["cv_primary_below"]))
    )
    if rm == "off" or not has_airco or cv_primary:
        opts: list[tuple[float | None, str]] = [(None, "off")]
    elif kind == "occupied":
        # the airco always gets an explicit heat or cool mode, never its own "auto"
        if rm == "auto" and regime == "cool":
            t, amode = seg["high"], "cool"
        else:
            t, amode = seg["target"], (rm if rm in ("heat", "cool") else "heat")
        if rm == "auto" and amode == "cool":
            # the upper limit is a maximum: cool to it or a little below, never above
            opts = [(t, amode), (t - 0.5, amode)]
        else:
            opts = [(t, amode), (t - 0.5, amode), (t + 0.5, amode)]
        if seg.get("no_shift"):
            opts = [(t, amode)]
    elif kind == "setback":
        mode = rm if rm in ("heat", "cool") else regime
        # half steps: the airco swings a deadband below its level, so "night temperature + 0.5" is
        # often the cheapest level that keeps the room above the night minimum
        steps = (0.0, 0.5, 1.0, 1.5, 2.0)
        if sreg == "heat":
            base = seg["low"]
            lv = [base + i for i in steps if base + i <= seg.get("day", base + 3) - 0.5] or [base]
        else:
            base = seg["high"]
            lv = [base - i for i in steps if base - i >= seg.get("day", base - 3) + 0.5] or [base]
        opts = [(lvl, mode) for lvl in lv]
        if prob["setback_mode"] == "optimal":
            opts.append((None, "off"))
    else:  # vacation
        # explicit heat/cool mode: an "auto" airco at a low setpoint would start cooling in summer
        vmode = sreg if rm == "auto" else rm
        if sreg == "heat":
            opts = [(seg["low"], vmode), (None, "off")]
        elif seg["high"] < 50:
            opts = [(seg["high"], vmode), (None, "off")]
        else:  # no cooling during vacation
            opts = [(None, "off")]
    if rm == "cool" and kind != "vacation" and opts and opts[0][0] is not None:
        # cool-only room (e.g. bedroom): "off" first, so it stays off whenever no cooling is needed (winter)
        opts = [(None, "off")] + opts
    if not has_cv or rm in ("cool", "off") or (strat == "off" and has_airco):
        cvm = 0
    elif cv_primary:
        cvm = 2
    else:
        cvm = 1
    cvt = seg["target"] if kind == "occupied" else seg["low"]
    return {"opts": opts, "regime": regime, "cvm": cvm, "cvt": cvt, "cv_primary": cv_primary}


def _comfort_arrays(prob: dict[str, Any]) -> tuple[list[float], list[float], list[float]]:
    n = prob["n"]
    lo = [-99.0] * n
    hi = [99.0] * n
    w = [0.0] * n
    cw = prob["comfort_weight"]
    tol = prob["comfort_tol"]
    if prob["room_mode"] == "off":
        return lo, hi, w
    for seg in prob["segments"]:
        s = max(0, seg["start"])
        e = min(n, seg["end"])
        for k in range(s, e):
            if seg["kind"] == "occupied":
                lo[k] = seg["target"] - tol
                hi[k] = (seg["high"] if prob["room_mode"] == "auto" else seg["target"] + tol) + 0.5
                # expected home-coming (learned, not certain): counts less
                w[k] = cw * (EXPECTED_W if seg.get("expected") else 1.0)
            elif seg["kind"] == "setback":
                lo[k] = seg["low"]  # night/away temperature is a hard minimum
                hi[k] = seg["high"] + 0.5
                w[k] = cw  # going below the minimum counts as much as missing the day temperature
            else:
                lo[k] = seg["low"] - 0.5
                hi[k] = seg["high"] + 1.0
                w[k] = cw * 0.5
    if prob["room_mode"] == "heat":
        hi = [99.0] * n
    elif prob["room_mode"] == "cool":
        lo = [-99.0] * n
    return lo, hi, w


class _Planner:
    def __init__(self, prob: dict[str, Any]) -> None:
        self.p = prob
        self.n = prob["n"]
        self.dt = prob.get("dt", 0.25)
        segs = [dict(s) for s in prob["segments"] if s["start"] < self.n and s["end"] > 0]
        segs.sort(key=lambda s: s["start"])
        locked = prob.get("locked")
        # a future segment that was already started early (pre-heat / coasting) is current now
        # (never skip past a user override: that always comes first)
        if locked and segs and not str(segs[0]["key"]).startswith("ovr:"):
            for i in range(1, len(segs)):
                if segs[i]["key"] == locked["key"]:
                    segs = segs[i:]
                    break
        if segs:
            segs[0]["start"] = 0
        self.segs = segs
        self.setup = [_segment_setup(prob, s) for s in segs]
        self.locked_first = False
        if locked and segs and segs[0]["key"] == locked["key"]:
            self.setup[0]["opts"] = [(locked["teff"], locked["mode"])]
            self.locked_first = True
        self.lo, self.hi, self.w = _comfort_arrays(prob)
        # the segment levels are chosen without the expected (learned) home-coming: it must never
        # lead to heating/cooling on grid power while away; only the solar buffer may use it
        self.w_full = self.w
        exp = [False] * self.n
        for seg in prob["segments"]:
            if seg.get("expected"):
                for k in range(max(0, seg["start"]), min(self.n, seg["end"])):
                    exp[k] = True
        self.w_plan = [0.0 if exp[k] else self.w[k] for k in range(self.n)] if any(exp) else self.w
        self.evals = 0

    # ----------------------------------------------------------- assembly
    def assemble(self, choice: list[tuple[int, int]], boost: dict[str, Any] | None):
        n = self.n
        teff: list[float | None] = [None] * n
        modes = ["off"] * n
        cvm = [0] * n
        cvt: list[float | None] = [None] * n
        segidx = [0] * n
        starts = []
        prev = 0
        for i, seg in enumerate(self.segs):
            if i == 0:
                st = 0
            else:
                shift = choice[i][0]
                st = max(prev, seg["start"] - shift, 0)
            starts.append(st)
            prev = st
        for i, seg in enumerate(self.segs):
            st = starts[i]
            en = starts[i + 1] if i + 1 < len(self.segs) else n
            en = min(n, en)
            opt = self.setup[i]["opts"][choice[i][1]]
            for k in range(st, en):
                teff[k] = opt[0]
                # (None, heat) only comes from a lock taken during a solar buffer on an "off"
                # segment: outside the buffer that is simply off
                modes[k] = opt[1] if opt[0] is not None else "off"
                cvm[k] = self.setup[i]["cvm"]
                cvt[k] = self.setup[i]["cvt"]
                segidx[k] = i
        if boost:
            rm = self.p["room_mode"]
            for k in range(max(0, boost["start"]), min(n, boost["end"])):
                seg = self.segs[segidx[k]]
                su = self.setup[segidx[k]]
                if seg["kind"] == "vacation":
                    continue
                reg = su["regime"]
                if seg["kind"] == "setback":
                    if su["cv_primary"] or (rm in ("heat", "cool") and rm != reg):
                        continue  # e.g. a cool-only bedroom in winter: never switch on for a buffer
                    # away / night: store solar heat (cold) towards the day level, so the airco has
                    # little to do once someone is (expected) home. Airco off -> on for the buffer.
                    if reg == "heat":
                        lvl = seg["day"] - 1.0 + boost["delta"]
                        teff[k] = lvl if teff[k] is None else max(teff[k], lvl)
                    else:
                        lvl = seg.get("day_high", seg["day"] + 2.0) + 1.0 - boost["delta"]
                        teff[k] = lvl if teff[k] is None else min(teff[k], lvl)
                    modes[k] = reg
                elif teff[k] is not None:
                    if rm in ("heat", "cool"):
                        reg = rm
                    teff[k] = teff[k] + (boost["delta"] if reg == "heat" else -boost["delta"])
        return teff, modes, cvm, cvt, segidx, starts

    # ----------------------------------------------------------- scoring
    def evaluate(self, choice, boost, detail: bool = False):
        self.evals += 1
        p = self.p
        teff, modes, cvm, cvt, segidx, starts = self.assemble(choice, boost)
        sim = simulate(
            p["params"], p["T0"], p["tout"], p["g3"], teff, modes, cvm, cvt,
            dt=self.dt, init_state=p.get("init_state", "idle"), init_cv=p.get("init_cv", False),
            df_loss=p.get("df_loss"),
        )
        prm = p["params"]
        c_eff = prm["c_eff"]
        es = prm["elec_scale"]
        cop_tab = prm.get("cop_table") if p.get("use_cop") else None
        price = p["price"]
        surplus = p["surplus"]
        feed = p["feed_in"]
        dfl = p.get("df_loss")
        gas_f = c_eff * self.dt / (GAS_KWH_PER_M3 * max(0.3, p["cv_eff"])) * p["gas_price"]
        energy = 0.0
        gas = 0.0
        comfort = 0.0
        elec_out = [0.0] * self.n if detail else None
        kwh = 0.0
        self_kwh = 0.0
        gas_m3 = 0.0
        for k in range(self.n):
            act = sim["airco"][k]
            if act:
                to = p["tout"][k]
                th = abs(act) * c_eff
                lc = None
                if cop_tab:
                    night = self.segs[segidx[k]]["kind"] in ("setback", "vacation")
                    cls = "laag" if (night and p.get("night_quiet")) else "auto"
                    lc = cop_lookup(cop_tab, cls if act > 0 else cls + "_koel", to)
                if lc:
                    elec = th / lc  # learned from measured power: no extra scale
                else:
                    elec = th / (cop_heat(to) if act > 0 else cop_cool(to)) * es
                if act > 0 and dfl:
                    # defrosting: the compressor runs while no heat reaches the room. At full power
                    # (warming up) it ices up faster than when it just keeps the room at temperature
                    f = 1.0 if sim["sat"][k] else p.get("df_steady", 0.45)
                    elec /= max(0.5, 1.0 - dfl[k] * f)
                sp = surplus[k]
                grid = elec - sp if elec > sp else 0.0
                selfc = elec - grid
                energy += (grid * price[k] + selfc * feed) * self.dt
                kwh += elec * self.dt
                self_kwh += selfc * self.dt
                if detail:
                    elec_out[k] = elec
            cv = sim["cv"][k]
            if cv:
                gas += cv * gas_f
                gas_m3 += cv * c_eff * self.dt / (GAS_KWH_PER_M3 * max(0.3, p["cv_eff"]))
            w = self.w[k]
            if w:
                T = sim["T"][k + 1] if k + 1 < self.n else sim["T_end"]
                if T < self.lo[k]:
                    d = self.lo[k] - T
                    comfort += w * (d * d + 0.3 * d) * self.dt
                elif T > self.hi[k]:
                    d = T - self.hi[k]
                    comfort += w * (d * d + 0.3 * d) * self.dt
        # switching: changes of the airco state (CV may switch freely)
        changes = 0
        changes24 = 0
        lk = p.get("locked")
        prev = (round(lk["teff"] + (lk.get("boost_delta") or 0.0), 1) if lk and lk["teff"] is not None else None,
                lk["mode"] if lk else None) if lk else None
        for k in range(self.n):
            cur = (round(teff[k], 1) if teff[k] is not None else None, modes[k])
            if prev is not None and cur != prev:
                changes += 1
                if k < 96:
                    changes24 += 1
            prev = cur
        sw = changes * p["switch_penalty"] if p["has_airco"] else 0.0
        if p["has_airco"] and changes24 > p["max_changes"]:
            sw += 50.0 * (changes24 - p["max_changes"])
        total = energy + gas + comfort + sw
        if not detail:
            return total
        return {
            "total": total,
            "energy": energy,
            "gas": gas,
            "comfort": comfort,
            "switch": sw,
            "changes": changes,
            "kwh": kwh,
            "self_kwh": self_kwh,
            "gas_m3": gas_m3,
            "sim": sim,
            "teff": teff,
            "modes": modes,
            "cvm": cvm,
            "cvt": cvt,
            "segidx": segidx,
            "starts": starts,
            "elec": elec_out,
        }

    # ----------------------------------------------------------- search
    def shift_range(self, i: int) -> list[int]:
        seg = self.segs[i]
        if i == 0 or seg.get("no_shift") or seg["kind"] == "vacation":
            return [0]
        if self.segs[i - 1].get("no_shift"):
            return [0]  # never eat into a user override
        if seg["kind"] != "occupied":
            return [0]  # the day temperature holds until the schedule says night: no early wind-down
        mx = self.p["preheat_max_steps"]
        mx = min(mx, max(0, seg["start"]))
        return list(range(0, mx + 1))

    def optimise(self) -> tuple[list[tuple[int, int]], dict[str, Any] | None, float]:
        choice = [(0, 0) for _ in self.segs]
        self.w = self.w_plan
        best = self.evaluate(choice, None)
        for _ in range(2):
            improved = False
            for i in range(len(self.segs)):
                if i == 0 and self.locked_first:
                    continue
                # a lower night/away level only pays off together with an earlier pre-heat of the
                # next day segment: search those two jointly (one at a time gets stuck on a warm night)
                joint = (self.segs[i]["kind"] != "occupied" and i + 1 < len(self.segs)
                         and len(self.shift_range(i + 1)) > 1)
                nxt = self.shift_range(i + 1) if joint else [None]
                for sh in self.shift_range(i):
                    for oi in range(len(self.setup[i]["opts"])):
                        for sh2 in nxt:
                            c2 = list(choice)
                            c2[i] = (sh, oi)
                            if sh2 is not None:
                                c2[i + 1] = (sh2, choice[i + 1][1])
                            if c2 == choice:
                                continue
                            v = self.evaluate(c2, None)
                            if v < best - 1e-6:
                                best = v
                                choice = c2
                                improved = True
            if not improved:
                break
        if self.w is not self.w_full:
            self.w = self.w_full
            best = self.evaluate(choice, None)
        boost = None
        fixed_boost = self.p.get("fixed_boost")
        if fixed_boost:
            boost = fixed_boost
            best = self.evaluate(choice, boost)
        elif self.p.get("solar_boost") and self.p["has_airco"] and self.p["room_mode"] != "off":
            boost, best = self._search_boost(choice, best)
        return choice, boost, best

    def _search_boost(self, choice, best):
        surplus = self.p["surplus"]
        n = min(self.n, 96)
        windows = []
        k = 0
        while k < n:
            if surplus[k] > 0.3:
                s = k
                while k < n and surplus[k] > 0.3:
                    k += 1
                if k - s >= 4:
                    windows.append((s, k))
            k += 1
        best_boost = None
        mb = self.p.get("max_boost", 1.0)
        deltas = sorted({d for d in (0.5, 1.0, mb) if d <= mb} | {mb})
        for (ws, we) in windows[:2]:
            for st in range(ws, we - 3, 2):
                for dur in (4, 8, 12, 16, 24):
                    en = st + dur
                    if en > we + 2:
                        break
                    for d in deltas:
                        b = {"start": st, "end": en, "delta": d}
                        v = self.evaluate(choice, b)
                        if v < best - 0.01:
                            best = v
                            best_boost = b
        return best_boost, best


def optimise(prob: dict[str, Any]) -> dict[str, Any]:
    """Run the MPC. Returns plan, trajectories and diagnostics (all JSON-serialisable)."""
    pl = _Planner(prob)
    if not pl.segs:
        return {"ok": False, "reason": "geen schema-segmenten"}
    choice, boost, _ = pl.optimise()
    res = pl.evaluate(choice, boost, detail=True)
    # naive reference: follow the schedule literally (no pre-heat, no buffering)
    naive_choice = [(0, 0) for _ in pl.segs]
    if pl.locked_first:
        naive_choice[0] = (0, 0)
    naive = pl.evaluate(naive_choice, prob.get("fixed_boost"), detail=True)

    teff, modes, segidx = res["teff"], res["modes"], res["segidx"]
    offs = prob["params"]["offset"]
    tout = prob["tout"]
    t0 = prob["t0"]
    step_s = prob.get("step_s", 900)

    def sp_for(k: int) -> float | None:
        if teff[k] is None:
            return None
        reg = pl.setup[segidx[k]]["regime"]
        if modes[k] == "cool":
            reg = "cool"
        elif modes[k] == "heat":
            reg = "heat"
        # use the mean outdoor temperature of the coming 3 h (airco settles slowly)
        win = tout[k:k + 12] or [tout[k]]
        # night/away with a quiet fan: the airco reaches less than with its fan on auto
        qs = 0.0
        if prob.get("night_quiet") and pl.segs[segidx[k]]["kind"] in ("setback", "vacation"):
            qs = (prob["params"].get("offset_quiet") or {}).get(reg, 0.0)
        return setpoint_from_params(offs, teff[k], sum(win) / len(win), reg, qs)

    def reason(k: int) -> str:
        i = segidx[k]
        seg = pl.segs[i]
        reg = pl.setup[i]["regime"]
        if boost and boost["start"] <= k < boost["end"] and seg["kind"] != "vacation":
            return "zon-buffer" if reg == "heat" else "zon-voorkoelen"
        if seg.get("label"):
            return seg["label"]
        if seg["kind"] == "occupied":
            if k < seg["start"]:
                return "voorverwarmen" if reg == "heat" else "voorkoelen"
            return "comfort"
        if seg["kind"] == "setback":
            if k < seg["start"]:
                return "vroeg uitrollen"
            return "nacht/afwezig"
        return "vakantie"

    events = []
    prev = None
    for k in range(prob["n"]):
        cur = (round(teff[k], 1) if teff[k] is not None else None, modes[k])
        if k == 0 or cur != prev:
            seg = pl.segs[segidx[k]]
            in_boost = bool(boost and boost["start"] <= k < boost["end"] and teff[k] is not None
                            and seg["kind"] != "vacation")
            events.append({
                "boost": boost["delta"] if in_boost else 0.0,
                "boost_end": (t0 + boost["end"] * step_s) if in_boost else None,
                "base": pl.setup[segidx[k]]["opts"][choice[segidx[k]][1]][0],
                "idx": k,
                "ts": t0 + k * step_s,
                "teff": cur[0],
                "mode": modes[k],
                "sp": sp_for(k),
                "reason": reason(k),
                "key": seg["key"],
                "kind": seg["kind"],
                "cv": pl.setup[segidx[k]]["cvm"],
            })
        prev = cur

    # what should hold right now
    i0 = segidx[0]
    seg0 = pl.segs[i0]
    base_teff = pl.setup[i0]["opts"][choice[i0][1]][0]
    now_boost = boost if (boost and boost["start"] <= 0 < boost["end"]) else None
    now = {
        "key": seg0["key"],
        "kind": seg0["kind"],
        "teff": base_teff,
        "mode": modes[0],
        "boost_delta": now_boost["delta"] if now_boost else 0.0,
        "boost_end": now_boost["end"] if now_boost else None,
        "sp": sp_for(0),
        "reason": reason(0),
        "regime": pl.setup[i0]["regime"],
        "cv_mode": pl.setup[i0]["cvm"],
        "cv_target": pl.setup[i0]["cvt"],
        "cv_primary": pl.setup[i0]["cv_primary"],
        "sat": res["sim"]["sat"][0],
    }

    # baseline: current real airco settings kept constant (validates the model in observe mode)
    bl = prob.get("baseline") or {}
    bteff = bl.get("teff")
    bmode = bl.get("mode", "off")
    bsim = simulate(
        prob["params"], prob["T0"], tout, prob["g3"],
        [bteff] * prob["n"], [bmode if bteff is not None else "off"] * prob["n"],
        [0] * prob["n"], [None] * prob["n"], dt=pl.dt,
        init_state=prob.get("init_state", "idle"), df_loss=prob.get("df_loss"),
    )
    # free float: the room without airco and CV (outside temperature + sun only). The control loop
    # switches the airco off while this stays inside the comfort limits ("vrij zweven")
    fsim = simulate(
        prob["params"], prob["T0"], tout, prob["g3"],
        [None] * prob["n"], ["off"] * prob["n"], [0] * prob["n"], [None] * prob["n"], dt=pl.dt,
        init_state="idle",
    )
    return {
        "ok": True,
        "now": now,
        "free_T": [round(v, 3) for v in fsim["T"]],
        "events": events,
        "boost": boost,
        "T": [round(v, 3) for v in res["sim"]["T"]],
        "airco": [round(v, 3) for v in res["sim"]["airco"]],
        "cv": [round(v, 3) for v in res["sim"]["cv"]],
        "elec": [round(v, 3) for v in res["elec"]],
        "teff": [round(v, 2) if v is not None else None for v in teff],
        "modes": modes,
        "lo": pl.lo,
        "hi": pl.hi,
        "baseline_T": [round(v, 3) for v in bsim["T"]],
        "cost": {
            "total": round(res["total"], 3),
            "energy": round(res["energy"], 3),
            "gas": round(res["gas"], 3),
            "comfort": round(res["comfort"], 3),
            "switch": round(res["switch"], 3),
            "changes": res["changes"],
            "kwh": round(res["kwh"], 2),
            "self_kwh": round(res["self_kwh"], 2),
            "gas_m3": round(res["gas_m3"], 2),
        },
        "naive_cost": {
            "total": round(naive["total"], 3),
            "energy": round(naive["energy"] + naive["gas"], 3),
            "comfort": round(naive["comfort"], 3),
            "kwh": round(naive["kwh"], 2),
        },
        "evals": pl.evals,
    }
