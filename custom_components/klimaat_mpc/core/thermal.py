"""Self-learning grey-box thermal model of one room + closed-loop airco/CV simulation.

Passive dynamics (K/h):
    dT/dt = a*(Tout - T) + sE*gE + sS*gS + sW*gW + c0 + h*heat + k*cool + v*cv
  a      heat loss rate (1/h)            -> time constant 1/a
  sE..sW solar gain per sun direction    (K/h per kW/m2)
  c0     internal gains / neighbour rooms
  heat/cool/cv indicator of active conditioning (absorbs their effect while learning)

Airco (auto/heat/cool) is simulated as an inverter closed loop that drives the room to
an *effective* temperature (setpoint + learned offset) with time constant tau, limited by a
learned, outdoor-temperature dependent capacity.  CV assists when the airco saturates.
"""
from __future__ import annotations

import math
from typing import Any, Sequence

from .cop import CopLearner
from .offset import OffsetLearner
from .rls import EMA, RLS

PASSIVE_THETA0 = [0.05, 0.4, 0.8, 0.4, 0.05, 1.0, 1.0, 1.5]
PASSIVE_P0 = [0.01, 1.0, 1.0, 1.0, 0.05, 1.0, 1.0, 1.0]
PASSIVE_LO = [0.004, 0.0, 0.0, 0.0, -1.0, 0.0, 0.0, 0.0]
PASSIVE_HI = [0.6, 6.0, 6.0, 6.0, 1.0, 8.0, 8.0, 10.0]


def cop_heat(tout: float) -> float:
    return max(1.6, min(5.5, 3.3 + 0.075 * (tout - 7.0)))


def cop_cool(tout: float) -> float:
    return max(2.0, min(6.5, 4.2 - 0.12 * (tout - 25.0)))


class RoomModel:
    def __init__(self, nominal_kw: float = 3.5) -> None:
        self.nominal_kw = nominal_kw
        self.passive = RLS(PASSIVE_THETA0, p0=PASSIVE_P0, lam=0.999, lower=PASSIVE_LO, upper=PASSIVE_HI, max_err=1.5)
        # capacity (max K/h) as function of outdoor temperature
        self.cap_heat = RLS([2.0, 0.04], p0=[1.0, 0.002], lam=0.999, lower=[0.2, -0.02], upper=[8.0, 0.25], max_err=2.0)
        self.cap_cool = RLS([2.0, -0.03], p0=[1.0, 0.002], lam=0.999, lower=[0.2, -0.25], upper=[8.0, 0.02], max_err=2.0)
        self.tau = EMA(0.6, alpha=0.02, lo=0.1, hi=3.0)
        self.db_heat = EMA(0.4, alpha=0.05, lo=0.0, hi=3.0)
        self.db_cool = EMA(0.4, alpha=0.05, lo=0.0, hi=3.0)
        self.db_auto = EMA(1.2, alpha=0.05, lo=0.2, hi=4.0)
        self.cv_rate = EMA(2.5, alpha=0.03, lo=0.2, hi=10.0)
        self.elec_scale = EMA(1.0, alpha=0.02, lo=0.2, hi=5.0)
        self.cop = CopLearner()  # learned COP (shown; used for planning only when the option is on)
        self.offset = OffsetLearner()
        # prediction accuracy bookkeeping
        self.mae = {"1h": EMA(0.0, alpha=0.02), "3h": EMA(0.0, alpha=0.02), "6h": EMA(0.0, alpha=0.02)}
        self.bias = {"1h": EMA(0.0, alpha=0.02), "3h": EMA(0.0, alpha=0.02), "6h": EMA(0.0, alpha=0.02)}

    # ------------------------------------------------------------ learning
    @staticmethod
    def features(T: float, tout: float, g3: Sequence[float], heat: float, cool: float, cv: float) -> list[float]:
        return [tout - T, g3[0], g3[1], g3[2], 1.0, heat, -cool, cv]

    def learn_passive(self, slope: float, T: float, tout: float, g3, heat: float, cool: float, cv: float) -> float:
        return self.passive.update(self.features(T, tout, g3, heat, cool, cv), slope)

    def passive_rate(self, T: float, tout: float, g3) -> float:
        th = self.passive.theta
        return th[0] * (tout - T) + th[1] * g3[0] + th[2] * g3[1] + th[3] * g3[2] + th[4]

    def learn_capacity(self, regime: str, slope: float, T: float, tout: float, g3) -> None:
        residual = slope - self.passive_rate(T, tout, g3)
        if regime == "heat" and residual > 0:
            self.cap_heat.update([1.0, tout - 7.0], residual)
        elif regime == "cool" and residual < 0:
            self.cap_cool.update([1.0, tout - 25.0], -residual)

    def learn_tau(self, err: float, slope: float) -> None:
        # in the modulating band the loop gives slope ~= err / tau
        if abs(err) < 0.3 or abs(slope) < 0.05 or err * slope <= 0:
            return
        self.tau.update(max(0.1, min(3.0, err / slope)))

    def learn_cv(self, slope: float, T: float, tout: float, g3, airco_rate: float) -> None:
        residual = slope - self.passive_rate(T, tout, g3) - airco_rate
        if residual > 0.1:
            self.cv_rate.update(residual)

    def learn_elec(self, measured_kw: float, modelled_kw: float) -> None:
        if modelled_kw > 0.15 and measured_kw > 0.05:
            self.elec_scale.update(measured_kw / modelled_kw)

    def capacity(self, regime: str, tout: float) -> float:
        if regime == "heat":
            return max(0.1, self.cap_heat.predict([1.0, tout - 7.0]))
        return max(0.1, self.cap_cool.predict([1.0, tout - 25.0]))

    def c_eff(self) -> float:
        """kWh per K for this room, derived from the airco's nominal capacity."""
        return self.nominal_kw / max(0.2, self.capacity("heat", 7.0))

    # ------------------------------------------------------------ insights
    def balance_point(self, target: float) -> float | None:
        """Outdoor temperature below which the airco alone can't hold `target` (no sun)."""
        a, c0 = self.passive.theta[0], self.passive.theta[4]
        lo, hi = -30.0, 20.0
        f = lambda to: self.capacity("heat", to) + a * (to - target) + c0  # noqa: E731
        if f(lo) >= 0:
            return None
        if f(hi) < 0:
            return hi
        for _ in range(40):
            mid = 0.5 * (lo + hi)
            if f(mid) >= 0:
                hi = mid
            else:
                lo = mid
        return round(hi, 1)

    def params(self) -> dict[str, Any]:
        th = self.passive.theta
        return {
            "a": th[0],
            "sE": th[1],
            "sS": th[2],
            "sW": th[3],
            "c0": th[4],
            "qh": list(self.cap_heat.theta),
            "qc": list(self.cap_cool.theta),
            "tau": self.tau.value,
            "db_h": self.db_heat.value,
            "db_c": self.db_cool.value,
            "db_auto": self.db_auto.value,
            "q_cv": self.cv_rate.value,
            "c_eff": self.c_eff(),
            "elec_scale": self.elec_scale.value,
            "offset": self.offset.params(),
            "offset_quiet": self.offset.quiet_params(),
            "cop_table": self.cop.table(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "passive": self.passive.to_dict(),
            "cap_heat": self.cap_heat.to_dict(),
            "cap_cool": self.cap_cool.to_dict(),
            "tau": self.tau.to_dict(),
            "db_heat": self.db_heat.to_dict(),
            "db_cool": self.db_cool.to_dict(),
            "db_auto": self.db_auto.to_dict(),
            "cv_rate": self.cv_rate.to_dict(),
            "elec_scale": self.elec_scale.to_dict(),
            "offset": self.offset.to_dict(),
            "cop": self.cop.to_dict(),
            "mae": {k: v.to_dict() for k, v in self.mae.items()},
            "bias": {k: v.to_dict() for k, v in self.bias.items()},
        }

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        self.passive.load(data.get("passive"))
        self.cap_heat.load(data.get("cap_heat"))
        self.cap_cool.load(data.get("cap_cool"))
        self.tau.load(data.get("tau"))
        self.db_heat.load(data.get("db_heat"))
        self.db_cool.load(data.get("db_cool"))
        self.db_auto.load(data.get("db_auto"))
        self.cv_rate.load(data.get("cv_rate"))
        self.elec_scale.load(data.get("elec_scale"))
        self.offset.load(data.get("offset"))
        self.cop.load(data.get("cop"))
        for k, v in (data.get("mae") or {}).items():
            if k in self.mae:
                self.mae[k].load(v)
        for k, v in (data.get("bias") or {}).items():
            if k in self.bias:
                self.bias[k].load(v)


# ---------------------------------------------------------------------------
# Closed-loop simulation (pure function, used by the optimizer in an executor)
# ---------------------------------------------------------------------------
def simulate(
    p: dict[str, Any],
    T0: float,
    tout: Sequence[float],
    g3: Sequence[Sequence[float]],
    teff: Sequence[float | None],
    modes: Sequence[str],
    cv_mode: Sequence[int],
    cv_target: Sequence[float | None],
    dt: float = 0.25,
    init_state: str = "idle",
    init_cv: bool = False,
    df_loss: Sequence[float] | None = None,
) -> dict[str, list[float]]:
    """Simulate the room.

    teff:   temperature the airco drives the room to (None = airco off)
    modes:  'auto' | 'heat' | 'cool' | 'off'
    cv_mode: 0 = no CV, 1 = assist when airco saturates, 2 = CV primary
    df_loss: per step the fraction of the heating capacity lost to defrosting (humid, ~0 °C)
    Returns T (start of each step), airco rate (K/h, +heat/-cool), cv rate (K/h), sat flags.
    """
    a, sE, sS, sW, c0 = p["a"], p["sE"], p["sS"], p["sW"], p["c0"]
    qh0, qh1 = p["qh"]
    qc0, qc1 = p["qc"]
    tau = max(0.1, p["tau"])
    db_h, db_c, db_auto = p["db_h"], p["db_c"], p["db_auto"]
    q_cv = p["q_cv"]
    n = len(tout)
    T = T0
    st = init_state if init_state in ("idle", "heat", "cool") else "idle"
    cvst = init_cv
    out_T: list[float] = [0.0] * n
    out_a: list[float] = [0.0] * n
    out_cv: list[float] = [0.0] * n
    out_sat: list[float] = [0.0] * n
    for k in range(n):
        to = tout[k]
        g = g3[k]
        passive = a * (to - T) + sE * g[0] + sS * g[1] + sW * g[2] + c0
        mode = modes[k]
        te = teff[k]
        act = 0.0
        qh = qh0 + qh1 * (to - 7.0)
        if df_loss is not None:
            qh *= 1.0 - df_loss[k]
        if qh < 0.1:
            qh = 0.1
        sat = 0.0
        if mode == "off" or te is None:
            st = "idle"
        else:
            heat_ok = mode in ("heat", "auto")
            cool_ok = mode in ("cool", "auto")
            dbc = db_auto if mode == "auto" else db_c
            if st == "idle":
                if heat_ok and T < te - db_h:
                    st = "heat"
                elif cool_ok and T > te + dbc:
                    st = "cool"
            elif st == "heat":
                if not heat_ok or T > te + 0.6:
                    st = "idle"
            elif st == "cool":
                if not cool_ok or T < te - 0.6:
                    st = "idle"
            if st == "heat":
                want = (te - T) / tau - passive
                if want > 0:
                    if want >= qh:
                        act = qh
                        sat = 1.0
                    else:
                        act = want
            elif st == "cool":
                qc = qc0 + qc1 * (to - 25.0)
                if qc < 0.1:
                    qc = 0.1
                want = (te - T) / tau - passive
                if want < 0:
                    if want <= -qc:
                        act = -qc
                        sat = 1.0
                    else:
                        act = want
        cvr = 0.0
        cm = cv_mode[k]
        ct = cv_target[k]
        if cm and ct is not None:
            if cm == 2:
                if T < ct - 0.2:
                    cvst = True
            elif sat and act > 0 and T < ct - 0.3 and passive + act < 0.15:
                # airco at full power and the room still does not warm up
                cvst = True
            if T > ct + 0.2 or (cm == 1 and not sat and T > ct - 0.1):
                cvst = False
            if cvst:
                need = (ct - T) / 0.5 - passive - act
                if need > 0:
                    cvr = need if need < q_cv else q_cv
        else:
            cvst = False
        out_T[k] = T
        out_a[k] = act
        out_cv[k] = cvr
        out_sat[k] = sat
        T = T + dt * (passive + act + cvr)
        if not math.isfinite(T):
            T = out_T[k]
    return {"T": out_T, "airco": out_a, "cv": out_cv, "sat": out_sat, "T_end": T}
