# Run: python3 tests/test_aircopower.py   (pure python, no Home Assistant needed)
"""Airco power estimated from a simulated P1 meter: standby + fridge + airco + dishwasher + kettle."""
from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "klimaat_mpc"))
from core.aircopower import AircoPowerEstimator  # noqa: E402


def run() -> None:
    rnd = random.Random(3)
    est = AircoPowerEstimator()
    errs_good, n_good, n_used_wrong = [], 0, 0
    nights = 3
    t = 0.0
    hist: list[float] = []
    for night in range(nights):
        # 21:00 .. 09:00, one reading per minute
        for m in range(12 * 60):
            hour = (21 + m // 60) % 24
            t += 60
            standby = 0.18 + 0.01 * rnd.random()
            fridge = 0.09 if (m // 20) % 3 == 0 else 0.0           # fridge cycles
            # airco: off 21:00-02:00 (night off), then heat on the night level (cycles 25 on / 15 off),
            # 07:30 pre-heat continuously
            if m < 5 * 60:
                airco_on, airco = False, 0.0
            elif m < 10 * 60 + 30:
                airco_on = True
                airco = (0.55 + 0.1 * rnd.random()) if (m % 40) < 25 else 0.02
            else:
                airco_on, airco = True, 1.1 + 0.1 * rnd.random()
            dish = 1.8 if night == 1 and 2 * 60 <= m < 3 * 60 + 30 else 0.0  # dishwasher 23:00-00:30
            busy = dish > 0
            kettle = 2.0 if night == 2 and m in range(9 * 60, 9 * 60 + 3) else 0.0  # 06:00 kettle
            house = standby + fridge + airco + dish + kettle
            e, q = est.update(t, hour, house, airco_on, busy, 1.5)
            hist.append(airco)
            truth = sum(hist[-5:]) / len(hist[-5:])  # 5-minute mean, like the learner's samples
            if q in ("goed", "redelijk") and airco_on:
                n_good += 1
                errs_good.append(abs(e - truth))
                if kettle and e > 1.6:
                    n_used_wrong += 1
            if busy:
                assert e is None, "no estimate while the dishwasher runs"
    mae = sum(errs_good) / max(1, len(errs_good))
    big = sum(1 for x in errs_good if x > 0.25) / max(1, len(errs_good))
    print(f"bruikbare schattingen: {n_good}, gemiddelde fout {mae:.3f} kW, >0,25 kW fout: {big * 100:.1f}%")
    print("rustverbruik per uur:", [None if b is None else round(b, 2) for b in est.base_h])
    assert n_good > 600, "too few usable estimates"
    assert mae < 0.12, mae
    assert big < 0.08, big
    assert n_used_wrong == 0, "kettle counted as airco"
    # no meter -> nothing
    assert AircoPowerEstimator().update(0, 3, None, True, False, 1.5) == (None, None)
    print("AIRCOPOWER OK")


if __name__ == "__main__":
    run()
