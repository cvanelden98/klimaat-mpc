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

    @staticmethod
    def _x(sp: float, tout: float) -> list[float]:
        return [1.0, sp - SP_REF, tout - TOUT_REF]

    def offset(self, sp: float, tout: float, regime: str) -> float:
        return self.models[regime if regime in self.models else "heat"].predict(self._x(sp, tout))

    def achieved(self, sp: float, tout: float, regime: str) -> float:
        return sp + self.offset(sp, tout, regime)

    def setpoint_for(self, target: float, tout: float, regime: str) -> float:
        """Inverse: which airco setpoint gives the requested room temperature."""
        th = self.models[regime if regime in self.models else "heat"].theta
        c0, c1, c2 = th
        denom = 1.0 + c1
        if denom < 0.3:
            denom = 0.3
        return (target - c0 + SP_REF * c1 - c2 * (tout - TOUT_REF)) / denom

    def add_sample(self, sp: float, tout: float, achieved: float, regime: str) -> float:
        m = self.models[regime if regime in self.models else "heat"]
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
        return {k: m.to_dict() for k, m in self.models.items()}

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        for k, m in self.models.items():
            m.load(data.get(k))

    def params(self) -> dict[str, list[float]]:
        return {k: list(m.theta) for k, m in self.models.items()}


def setpoint_from_params(params: dict[str, list[float]], target: float, tout: float, regime: str) -> float:
    c0, c1, c2 = params.get(regime) or params["heat"]
    denom = max(0.3, 1.0 + c1)
    return (target - c0 + SP_REF * c1 - c2 * (tout - TOUT_REF)) / denom


def achieved_from_params(params: dict[str, list[float]], sp: float, tout: float, regime: str) -> float:
    c0, c1, c2 = params.get(regime) or params["heat"]
    return sp + c0 + c1 * (sp - SP_REF) + c2 * (tout - TOUT_REF)
