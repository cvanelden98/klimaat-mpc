"""Defrost: detection from the airco's own sensor, learning per weather band, prediction with
humidity, and its effect on the plan (capacity / electricity / CV).

Run from the repo root:  python tests/test_defrost.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components" / "klimaat_mpc"))

from core.defrost import DEF_MIN, DefrostLearner, prior_rate  # noqa: E402
from core.thermal import RoomModel, simulate  # noqa: E402


def main() -> None:
    # --- prior: humid around 0 °C is worse than dry frost
    wet0, dry3 = prior_rate(0.0, 95), prior_rate(-3.0, 60)
    print(f"prior: 0 °C/95% {wet0:.2f}/u, -3 °C/60% {dry3:.2f}/u, 10 °C {prior_rate(10, 95):.2f}/u")
    assert wet0 > 3 * dry3 and prior_rate(10.0, 95) == 0.0

    # --- detection: airco sensor drops 3 K while the room stays level, after 20 min heating
    d = DefrostLearner()
    t = 0.0
    events = 0
    for minute in range(240):
        t = minute * 60.0
        amb = 23.0
        ph = minute % 50
        if 30 <= ph < 36:
            amb = 12.0 + (ph - 30) * 1.5  # sudden drop below the room, slowly back up
        room = 19.8 + 0.001 * minute
        if d.observe(t, True, amb, room, 0.5, 94):
            events += 1
    print(f"herkend: {events} ontdooicycli in 4 uur (verwacht 4-5), duur ±{d.dur_min:.1f} min")
    assert 4 <= events <= 5

    # not while the room itself cools down (door open) and not at the start of heating
    d2 = DefrostLearner()
    for minute in range(60):
        heating = minute >= 25
        amb = 22.0 if minute < 30 else 18.0
        room = 20.0 - (0.0 if minute < 30 else 0.8)
        assert not d2.observe(minute * 60.0, heating, amb, room, 0.5, 94)
    # real case 10 Dec 14:10 / 11 Dec 03:35: airco idles at set point 16 (room 17.6), its own sensor
    # jumps 19.1 -> 15.7 while the compressor makes a short run: NOT a defrost
    d5 = DefrostLearner()
    for minute in range(90):
        amb = 19.1 if minute < 40 else 15.7
        pw = 1.1 if 35 <= minute < 50 else 0.03
        assert not d5.observe(minute * 60.0, True, amb, 17.6, 1.0, 96, "heating", 16.0, pw)
    # the offset between airco sensor and room differs a lot by itself (+4 K while heating):
    # a fall from 25.5 to 22.1 with the room at 20.5 stays above the room -> no defrost
    d6 = DefrostLearner()
    for minute in range(90):
        amb = 25.5 if minute < 40 else 22.1
        assert not d6.observe(minute * 60.0, True, amb, 20.5, 1.0, 92, "heating", 23.0, None)
    # power signature: heating hard at 1.2 kW, 6 minutes collapse to 0.1 kW, back -> defrost
    d7 = DefrostLearner()
    hits = []
    for minute in range(120):
        pw = 0.1 if minute % 45 in range(30, 36) else 1.2
        if d7.observe(minute * 60.0, True, 22.0, 19.0, 0.5, 95, "heating", 23.0, pw):
            hits.append(minute)
    print(f"vermogenspatroon: ontdooien herkend op minuut {hits}, duur ±{d7.dur_min:.1f} min")
    assert len(hits) == 2 and d7.dur_min > DEF_MIN - 0.1
    # the compressor stops for 40 min (set point reached / airco off): not a defrost
    d8 = DefrostLearner()
    for minute in range(120):
        pw = 1.2 if minute < 30 else 0.05
        assert not d8.observe(minute * 60.0, True, 22.0, 19.0, 0.5, 95, "heating", 23.0, pw)
    # real case 11 Dec 09:20: airco at 22.5 (room 18.8), its sensor 19.7 -> 16.8: a defrost
    d9 = DefrostLearner()
    hit = False
    for minute in range(60):
        amb = 19.7 if minute < 40 else 16.8
        hit = d9.observe(minute * 60.0, True, amb, 18.77, 2.5, 93, "heating", 22.5, None) or hit
    assert hit
    # warming up at full power a defrost makes the room dip 0.7 K: still a defrost; the same dip
    # while the airco just keeps the room at 20 (set point 21) is more likely a door -> not counted
    def dip_case(sp, room0):
        dd = DefrostLearner()
        got = False
        for minute in range(60):
            room = room0 - (0.7 if minute >= 40 else 0.0)
            amb = 22.5 if minute < 40 else 15.0
            got = dd.observe(minute * 60.0, True, amb, room, 2.5, 93, "heating", sp, None) or got
        return got
    assert dip_case(23.0, 19.0) and not dip_case(21.0, 20.0)
    # modulating ices up slower than full power (prior), and both are learned separately
    dl = DefrostLearner()
    print(f"0 °C/95%: vol vermogen {dl.rate(0, 95, 1.0):.2f}/u, rustig op temperatuur {dl.rate(0, 95, 0.0):.2f}/u")
    assert dl.rate(0, 95, 0.0) < dl.rate(0, 95, 1.0) and 0 < dl.loss_ratio(0, 95) < 1
    for h in range(20):  # steady at 20 °C (set point 21), humid around 0: hardly any defrost
        for m in range(60):
            dl.observe(500000 + h * 3600 + m * 60, True, 22.0, 20.0, 0.5, 95, "heating", 21.0, None)
    assert dl.rate(0.5, 95, 0.0) < 0.5 and abs(dl.rate(0.5, 95, 1.0) - prior_rate(0.5, 95)) < 1e-9
    assert abs(DefrostLearner(dl.to_dict()).rate(0.5, 95, 0.0) - dl.rate(0.5, 95, 0.0)) < 1e-3
    # real cases 11 Dec 08:35 and 12 Dec 17:25: airco flat out (23 vs room 19.8, 1.2 kW, compressor
    # keeps running), room falls 0.7 K in 25 min, indoor humidity rises a little -> defrost/icing
    def fall_case(hum_step, pw_fall=0.9):
        dd = DefrostLearner()
        got = []
        for minute in range(90):
            room = 19.8 if minute < 50 else 19.8 - (minute - 50) * 0.028
            hum = 51.0 + (minute - 50) * hum_step if minute >= 50 else 51.0
            pw = 1.3 if minute < 50 else pw_fall
            if dd.observe(minute * 60.0, True, 19.8, room, 3.5, 88, "heating", 23.0, pw, hum):
                got.append(minute)
        return got
    a, b, c = fall_case(0.05), fall_case(-0.06), fall_case(0.05, pw_fall=0.1)
    print(f"kamer zakt bij vol vermogen: herkend op minuut {a}; met dalende luchtvochtigheid (raam) {b}")
    assert a and not b
    assert all(m < 50 or m > 55 for m in c)  # compressor stopped: left to the power rule
    # hvac_action "defrosting" counts directly
    d3 = DefrostLearner()
    assert d3.observe(600.0, True, None, None, 1.0, 90, "defrosting")

    # --- learning moves the band away from the prior
    before = d.rate(0.5, 94)
    for h in range(30):  # 30 humid heating hours with 2 defrosts each
        for m in range(60):
            ts = 100000 + h * 3600 + m * 60
            d.observe(ts, True, 23.0, 20.0, 0.5, 94, "defrosting" if m in (5, 6, 35, 36) else None)
    after = d.rate(0.5, 94)
    print(f"geleerd 0,5 °C/94%: {before:.2f} → {after:.2f}/u; droog -3 °C blijft {d.rate(-3, 60):.2f}/u")
    assert after > before and abs(after - 2.0) < 0.6
    assert d.rate(-3, 60) == prior_rate(-3, 60)
    assert 0 < d.loss(0.5, 94) <= 0.45
    d4 = DefrostLearner(d.to_dict())
    assert abs(d4.rate(0.5, 94) - after) < 1e-6

    # --- plan: same weather, humid vs dry: less heat reaches the room
    p = RoomModel().params()
    n = 16
    tout, g3 = [0.5] * n, [(0, 0, 0)] * n
    teff, modes = [22.0] * n, ["heat"] * n
    dry = simulate(p, 17.5, tout, g3, teff, modes, [0] * n, [None] * n)
    wet = simulate(p, 17.5, tout, g3, teff, modes, [0] * n, [None] * n, df_loss=[d.loss(0.5, 94)] * n)
    print(f"opwarmen 4 uur bij 0,5 °C: droog → {dry['T_end']:.2f}, vochtig (ontdooien) → {wet['T_end']:.2f}")
    assert wet["T_end"] < dry["T_end"]
    # with the CV allowed to assist, the humid day gets help when the airco saturates
    cvw = simulate(p, 17.5, tout, g3, teff, modes, [1] * n, [20.0] * n, df_loss=[0.45] * n)
    print(f"met CV-hulp (veel ontdooien): {cvw['T_end']:.2f}, CV actief {sum(1 for v in cvw['cv'] if v) / 4:.1f} uur")
    print("DEFROST OK")


if __name__ == "__main__":
    main()
