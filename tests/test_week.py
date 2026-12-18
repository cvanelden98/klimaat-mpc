# Run: python3 tests/test_week.py   — Friday evening = weekend, Sunday evening = weekday
import sys, os
from datetime import datetime, timezone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "klimaat_mpc"))
from core.schedule import occupied_intervals

rs = {"weekday_start": "07:00", "weekday_end": "22:30", "weekend_start": "08:00", "weekend_end": "23:30"}
now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)  # Monday


def week(r):
    out = {}
    for s, e in occupied_intervals(now, 24 * 7, r):
        out.setdefault(s.strftime("%a"), (s.strftime("%H:%M"), e.strftime("%H:%M")))
    return out


w = week(rs)
assert w["Mon"] == ("07:00", "22:30"), w
assert w["Thu"] == ("07:00", "22:30"), w
assert w["Fri"] == ("07:00", "23:30"), w   # Friday: work morning, weekend evening
assert w["Sat"] == ("08:00", "23:30"), w
assert w["Sun"] == ("08:00", "22:30"), w   # Sunday: weekend morning, weekday evening
w0 = week(dict(rs, evening_weekend=False))
assert w0["Fri"] == ("07:00", "22:30") and w0["Sun"] == ("08:00", "23:30"), w0

# cooled bedroom: comfort period over midnight belongs to its evening
bed = {"weekday_start": "22:30", "weekday_end": "07:00", "weekend_start": "23:30", "weekend_end": "08:30"}
w = week(bed)
assert w["Thu"] == ("22:30", "07:00"), w
assert w["Fri"] == ("23:30", "08:30"), w   # Friday night: weekend
assert w["Sat"] == ("23:30", "08:30"), w
assert w["Sun"] == ("22:30", "07:00"), w   # Sunday night: weekday (work on Monday)
print("WEEK OK")
