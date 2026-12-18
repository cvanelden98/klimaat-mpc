"""Learned COP of the airco, per fan class and outdoor temperature band (pure python).

Heating classes "laag"/"auto", cooling classes "laag_koel"/"auto_koel" (for cooling the "heat" is
the heat removed from the room, so the value is the EER).

Heat delivered comes from the room model (room slope minus passive cooling, times the room's heat
capacity c_eff); electricity from the measured airco power (P1 estimate). The absolute value
therefore inherits the uncertainty of c_eff (derived from the nominal airco capacity), but the
comparison between fan classes / temperatures is meaningful. Planning uses it only when the room
option "Geleerde COP gebruiken" is on.
"""
from __future__ import annotations

import math
from typing import Any

BAND_K = 4.0  # outdoor temperature band width
DECAY = 0.99  # per update of a band: effective memory ±100 windows (8 h of running)
MIN_N = 6.0  # windows before a band is trusted
CLASSES = ("laag", "auto", "laag_koel", "auto_koel")


def _shift(cls: str) -> float:
    """Usual change of the COP per K outdoor: heating +0.075 (milder = better), cooling -0.12."""
    return -0.12 if cls.endswith("_koel") else 0.075


def _band(To: float) -> int:
    return int(math.floor(To / BAND_K))


class CopLearner:
    def __init__(self) -> None:
        # (class, band) -> [sum heat kWh-rate, sum electric kW, weight]
        self.d: dict[str, list[float]] = {}

    @staticmethod
    def _key(cls: str, band: int) -> str:
        return f"{cls}:{band}"

    def add(self, cls: str, To: float, heat_kw: float, elec_kw: float) -> None:
        k = self._key(cls, _band(To))
        cur = self.d.setdefault(k, [0.0, 0.0, 0.0])
        # forget per update of this band only (a band not visited for weeks keeps its value)
        cur[0] *= DECAY
        cur[1] *= DECAY
        cur[2] *= DECAY
        cur[0] += heat_kw
        cur[1] += elec_kw
        cur[2] += 1.0

    def cop(self, cls: str, To: float) -> float | None:
        """Learned COP for this class at To: own band, else the nearest trusted band within 8 K
        (shifted with the usual 0.075 per K), else None."""
        b = _band(To)
        best = None
        for off in (0, -1, 1, -2, 2):
            v = self.d.get(self._key(cls, b + off))
            if v and v[2] >= MIN_N and v[1] > 0:
                c = v[0] / v[1]
                mid = (b + off + 0.5) * BAND_K
                best = c + _shift(cls) * (To - mid)
                break
        if best is None:
            return None
        return max(1.2, min(7.0, best))

    def table(self) -> dict[str, dict[str, float]]:
        """Trusted bands per class: {"laag": {"0": 3.6, ...}} (band key = lower edge °C)."""
        out: dict[str, dict[str, float]] = {c: {} for c in CLASSES}
        for k, v in self.d.items():
            cls, b = k.split(":")
            if cls in out and v[2] >= MIN_N and v[1] > 0:
                out[cls][str(int(b) * int(BAND_K))] = round(v[0] / v[1], 2)
        return out

    def summary(self) -> list[tuple[str, int, float, float]]:
        """(class, band lower edge, cop, weight) for all bands with data, sorted."""
        rows = []
        for k, v in self.d.items():
            cls, b = k.split(":")
            if v[1] > 0 and v[2] >= 1.0:
                rows.append((cls, int(b) * int(BAND_K), v[0] / v[1], v[2]))
        return sorted(rows, key=lambda r: (r[0], r[1]))

    def to_dict(self) -> dict[str, Any]:
        return {k: [round(x, 4) for x in v] for k, v in self.d.items()}

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        self.d = {str(k): [float(x) for x in v][:3] for k, v in data.items() if isinstance(v, list) and len(v) >= 3}


def cop_lookup(table: dict[str, dict[str, float]] | None, cls: str, To: float) -> float | None:
    """Same as CopLearner.cop but on the serialised table (for the optimizer)."""
    if not table:
        return None
    t = table.get(cls) or {}
    if not t:
        return None
    b = _band(To)
    for off in (0, -1, 1, -2, 2):
        c = t.get(str((b + off) * int(BAND_K)))
        if c is not None:
            mid = (b + off + 0.5) * BAND_K
            return max(1.2, min(7.0, c + _shift(cls) * (To - mid)))
    return None
