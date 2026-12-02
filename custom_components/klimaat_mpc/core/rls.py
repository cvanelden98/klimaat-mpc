"""Recursive least squares with forgetting, bounds and anti-windup.

Pure python (no Home Assistant imports) so the model core can be tested standalone.
"""
from __future__ import annotations

import math
from typing import Any, Sequence


class RLS:
    """Bounded RLS estimator for y = theta . x."""

    def __init__(
        self,
        theta0: Sequence[float],
        p0: float | Sequence[float] = 1.0,
        lam: float = 0.998,
        lower: Sequence[float] | None = None,
        upper: Sequence[float] | None = None,
        max_err: float | None = None,
    ) -> None:
        self.n = len(theta0)
        self.theta = [float(t) for t in theta0]
        p0s = list(p0) if isinstance(p0, (list, tuple)) else [float(p0)] * self.n
        self.p0 = p0s
        self.P = [[p0s[i] if i == j else 0.0 for j in range(self.n)] for i in range(self.n)]
        self.lam = lam
        self.lower = list(lower) if lower else [-math.inf] * self.n
        self.upper = list(upper) if upper else [math.inf] * self.n
        self.max_err = max_err
        self.count = 0
        # running statistics of the (a-priori) prediction error
        self.err_ema = 0.0
        self.abs_err_ema = 0.0

    # ------------------------------------------------------------------ core
    def predict(self, x: Sequence[float]) -> float:
        return sum(t * xi for t, xi in zip(self.theta, x))

    def update(self, x: Sequence[float], y: float, weight: float = 1.0) -> float:
        """Update with one sample. Returns the a-priori error."""
        if any(not math.isfinite(v) for v in x) or not math.isfinite(y):
            return 0.0
        n = self.n
        err = y - self.predict(x)
        self.err_ema = 0.98 * self.err_ema + 0.02 * err
        self.abs_err_ema = 0.98 * self.abs_err_ema + 0.02 * abs(err)
        if self.max_err is not None:
            err = max(-self.max_err, min(self.max_err, err))
        P = self.P
        Px = [sum(P[i][j] * x[j] for j in range(n)) for i in range(n)]
        denom = self.lam / max(weight, 1e-6) + sum(x[i] * Px[i] for i in range(n))
        if denom <= 1e-12:
            return err
        K = [Px[i] / denom for i in range(n)]
        for i in range(n):
            self.theta[i] += K[i] * err
            if self.theta[i] < self.lower[i]:
                self.theta[i] = self.lower[i]
            elif self.theta[i] > self.upper[i]:
                self.theta[i] = self.upper[i]
        for i in range(n):
            for j in range(n):
                P[i][j] = (P[i][j] - K[i] * Px[j]) / self.lam
        # symmetrise + anti-windup: no diagonal element may exceed its prior
        for i in range(n):
            for j in range(i + 1, n):
                v = 0.5 * (P[i][j] + P[j][i])
                P[i][j] = P[j][i] = v
        for i in range(n):
            if P[i][i] > self.p0[i]:
                s = math.sqrt(self.p0[i] / P[i][i])
                for j in range(n):
                    P[i][j] *= s
                    P[j][i] *= s
            if P[i][i] < 1e-9:
                P[i][i] = 1e-9
        self.count += 1
        return err

    def confidence(self) -> float:
        """0..1, how far the covariance shrunk relative to the prior."""
        if self.count == 0:
            return 0.0
        rel = sum(self.P[i][i] / self.p0[i] for i in range(self.n)) / self.n
        return max(0.0, min(1.0, 1.0 - rel))

    # ------------------------------------------------------------ persistence
    def to_dict(self) -> dict[str, Any]:
        return {
            "theta": self.theta,
            "P": self.P,
            "count": self.count,
            "err_ema": self.err_ema,
            "abs_err_ema": self.abs_err_ema,
        }

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        try:
            theta = [float(v) for v in data["theta"]]
            P = [[float(v) for v in row] for row in data["P"]]
            if len(theta) != self.n or len(P) != self.n:
                return
            self.theta = [min(self.upper[i], max(self.lower[i], theta[i])) for i in range(self.n)]
            self.P = P
            self.count = int(data.get("count", 0))
            self.err_ema = float(data.get("err_ema", 0.0))
            self.abs_err_ema = float(data.get("abs_err_ema", 0.0))
        except (KeyError, TypeError, ValueError):
            pass


class EMA:
    """Exponential moving average with count-adaptive gain (fast start)."""

    def __init__(self, value: float, alpha: float = 0.05, lo: float = -math.inf, hi: float = math.inf):
        self.value = float(value)
        self.alpha = alpha
        self.count = 0
        self.lo = lo
        self.hi = hi

    def update(self, x: float) -> float:
        if not math.isfinite(x):
            return self.value
        self.count += 1
        a = max(self.alpha, 1.0 / (self.count + 1))
        self.value = min(self.hi, max(self.lo, self.value + a * (x - self.value)))
        return self.value

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "count": self.count}

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        try:
            self.value = min(self.hi, max(self.lo, float(data["value"])))
            self.count = int(data.get("count", 0))
        except (KeyError, TypeError, ValueError):
            pass
