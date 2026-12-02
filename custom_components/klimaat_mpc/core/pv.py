"""Self-learning PV yield + household base-load forecaster (pure python)."""
from __future__ import annotations

from typing import Any

from .rls import EMA


class PVForecaster:
    """PV_kW = k[hour] * GHI_kW_m2 * nowcast.

    k per local hour of day absorbs panel orientation, tilt, shading and inverter limits.
    """

    def __init__(self, kwp: float = 0.0, base_load_kw: float = 0.4) -> None:
        prior = kwp * 0.85 if kwp > 0 else 2.0
        hi = max(kwp * 1.6, 3.0) if kwp > 0 else 30.0
        self.k = [EMA(prior, alpha=0.03, lo=0.0, hi=hi) for _ in range(24)]
        self.base = [EMA(base_load_kw, alpha=0.02, lo=0.0, hi=20.0) for _ in range(24)]
        self.nowcast = 1.0
        self.abs_err = EMA(0.0, alpha=0.02)
        self.samples = 0

    def learn(self, hour: int, ghi_w: float, pv_kw: float) -> None:
        if ghi_w < 60:
            return
        g = ghi_w / 1000.0
        ratio = pv_kw / g
        pred = self.k[hour].value * g
        self.abs_err.update(abs(pred - pv_kw))
        self.k[hour].update(ratio)
        self.samples += 1
        # nowcast: short-term correction of the cloud forecast
        if pred > 0.05:
            r = max(0.2, min(2.5, pv_kw / pred))
            self.nowcast = 0.7 * self.nowcast + 0.3 * r

    def learn_base(self, hour: int, load_kw: float) -> None:
        if load_kw >= 0:
            self.base[hour].update(load_kw)

    def forecast(self, hour: int, ghi_w: float, hours_ahead: float) -> float:
        g = ghi_w / 1000.0
        w = max(0.0, 1.0 - hours_ahead / 3.0)
        corr = 1.0 + (self.nowcast - 1.0) * w
        return max(0.0, self.k[hour].value * g * corr)

    def base_load(self, hour: int) -> float:
        return self.base[hour].value

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": [e.to_dict() for e in self.k],
            "base": [e.to_dict() for e in self.base],
            "nowcast": self.nowcast,
            "abs_err": self.abs_err.to_dict(),
            "samples": self.samples,
        }

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        for e, d in zip(self.k, data.get("k") or []):
            e.load(d)
        for e, d in zip(self.base, data.get("base") or []):
            e.load(d)
        self.nowcast = float(data.get("nowcast", 1.0))
        self.abs_err.load(data.get("abs_err"))
        self.samples = int(data.get("samples", 0))
