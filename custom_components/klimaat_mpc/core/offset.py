"""Learns the relation between the airco setpoint and the room temperature it really achieves.

achieved - setpoint = c0 + c1 * (setpoint - 21) + c2 * (T_out - 7)

Learned separately for heating and cooling.  Example from practice: setting 20
gives 21 (+1.0) and setting 16 gives 18.5 (+2.5) -> c1 ~ -0.375.
"""
from __future__ import annotations

from typing import Any

from .rls import RLS

SP_REF = 21.0
TOUT_REF = 7.0


class OffsetLearner:
    def __init__(self) -> None:
        self.models = {
            "heat": RLS(
                [0.0, 0.0, 0.0],
                p0=[2.0, 0.05, 0.005],
                lam=0.9995,
                lower=[-5.0, -0.8, -0.2],
                upper=[5.0, 0.8, 0.2],
                max_err=2.0,
            ),
            "cool": RLS(
                [0.0, 0.0, 0.0],
                p0=[2.0, 0.05, 0.005],
                lam=0.9995,
                lower=[-5.0, -0.8, -0.2],
                upper=[5.0, 0.8, 0.2],
                max_err=2.0,
            ),
        }
        # quiet fan (night "low"/"silent"): the airco moves less air past its own sensor and the
        # room ends lower than with the fan on auto. Learned as one extra shift per regime on top
        # of the auto-fan model: [mean shift, number of samples]
        self.quiet: dict[str, list[float]] = {"heat": [0.0, 0.0], "cool": [0.0, 0.0]}

    @staticmethod
    def _x(sp: float, tout: float) -> list[float]:
        return [1.0, sp - SP_REF, tout - TOUT_REF]

    def quiet_shift(self, regime: str) -> float:
        q, n = self.quiet.get(regime if regime in self.quiet else "heat", [0.0, 0.0])
        return q * n / (n + 4.0)  # shrunk towards 0 while there are few samples

    def offset(self, sp: float, tout: float, regime: str, quiet: bool = False) -> float:
        base = self.models[regime if regime in self.models else "heat"].predict(self._x(sp, tout))
        return base + (self.quiet_shift(regime) if quiet else 0.0)

    def achieved(self, sp: float, tout: float, regime: str, quiet: bool = False) -> float:
        return sp + self.offset(sp, tout, regime, quiet)

    def setpoint_for(self, target: float, tout: float, regime: str, quiet: bool = False) -> float:
        """Inverse: which airco setpoint gives the requested room temperature."""
        th = self.models[regime if regime in self.models else "heat"].theta
        c0, c1, c2 = th
        denom = 1.0 + c1
        if denom < 0.3:
            denom = 0.3
        if quiet:
            target -= self.quiet_shift(regime)
        return (target - c0 + SP_REF * c1 - c2 * (tout - TOUT_REF)) / denom

    def add_sample(self, sp: float, tout: float, achieved: float, regime: str, quiet: bool = False) -> float:
        reg = regime if regime in self.models else "heat"
        m = self.models[reg]
        if quiet:
            # only the shift relative to the auto-fan model; the auto-fan model itself is kept clean
            err = achieved - sp - m.predict(self._x(sp, tout))
            err = max(-3.0, min(3.0, err))
            q = self.quiet[reg]
            q[1] = min(q[1] + 1.0, 40.0)
            q[0] += (err - q[0]) / q[1]
            return err
        return m.update(self._x(sp, tout), achieved - sp)

    def table(self, tout: float, regime: str, lo: float = 16.0, hi: float = 26.0) -> list[dict[str, float]]:
        out = []
        sp = lo
        while sp <= hi + 1e-6:
            out.append({"setpoint": round(sp, 1), "achieved": round(self.achieved(sp, tout, regime), 2)})
            sp += 1.0
        return out

    def count(self, regime: str) -> int:
        return self.models[regime].count

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {k: m.to_dict() for k, m in self.models.items()}
        d["quiet"] = {k: list(v) for k, v in self.quiet.items()}
        return d

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        for k, m in self.models.items():
            m.load(data.get(k))
        for k, v in (data.get("quiet") or {}).items():
            if k in self.quiet and isinstance(v, (list, tuple)) and len(v) == 2:
                self.quiet[k] = [float(v[0]), float(v[1])]

    def params(self) -> dict[str, list[float]]:
        return {k: list(m.theta) for k, m in self.models.items()}

    def quiet_params(self) -> dict[str, float]:
        return {k: self.quiet_shift(k) for k in self.quiet}


def setpoint_from_params(params: dict[str, list[float]], target: float, tout: float, regime: str,
                         quiet_shift: float = 0.0) -> float:
    c0, c1, c2 = params.get(regime) or params["heat"]
    denom = max(0.3, 1.0 + c1)
    return (target - quiet_shift - c0 + SP_REF * c1 - c2 * (tout - TOUT_REF)) / denom


def achieved_from_params(params: dict[str, list[float]], sp: float, tout: float, regime: str) -> float:
    c0, c1, c2 = params.get(regime) or params["heat"]
    return sp + c0 + c1 * (sp - SP_REF) + c2 * (tout - TOUT_REF)
