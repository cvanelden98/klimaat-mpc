"""Generic parser for dynamic electricity price forecasts found in sensor attributes.

Supports the common shapes of Nord Pool, ENTSO-e, EasyEnergy/EnergyZero, Tibber, Zonneplan,
Frank Energie and template sensors:
  * list of dicts with a start time and a price field
  * 'today'/'tomorrow' lists of floats (24 or 96 entries)
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

TIME_KEYS = ("start", "start_time", "startsAt", "from", "time", "datetime", "date", "hour", "begin", "periodStart")
END_KEYS = ("end", "end_time", "endsAt", "till", "to", "periodEnd")
VALUE_KEYS = ("value", "price", "total", "price_ct", "electricity_price", "priceInclVat", "marketPrice",
              "all_in", "price_incl", "price_eur_kwh", "tariff")
LIST_ATTRS = ("raw_today", "raw_tomorrow", "prices_today", "prices_tomorrow", "prices", "forecast",
              "today_prices", "tomorrow_prices", "data", "price_forecast", "attributes", "upcoming_prices",
              "electricity_forecast", "hourly")
FLOAT_ATTRS = (("today", 0), ("tomorrow", 1))


def _parse_dt(v: Any, tz) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=tz)
    if isinstance(v, (int, float)) and v > 1e9:
        return datetime.fromtimestamp(v / 1000 if v > 1e12 else v, tz)
    if isinstance(v, str):
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=tz)
        except ValueError:
            return None
    return None


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def parse_prices(attrs: dict[str, Any], now: datetime) -> list[tuple[datetime, datetime, float]]:
    tz = now.tzinfo
    out: list[tuple[datetime, datetime, float]] = []
    for key in LIST_ATTRS:
        lst = attrs.get(key)
        if not isinstance(lst, list) or not lst or not isinstance(lst[0], dict):
            continue
        for item in lst:
            st = None
            for tk in TIME_KEYS:
                if tk in item:
                    st = _parse_dt(item[tk], tz)
                    if st:
                        break
            val = None
            for vk in VALUE_KEYS:
                if vk in item:
                    val = _num(item[vk])
                    if val is not None:
                        break
            if st is None or val is None:
                continue
            en = None
            for ek in END_KEYS:
                if ek in item:
                    en = _parse_dt(item[ek], tz)
                    if en:
                        break
            out.append((st, en, val))
    if not out:
        for key, day_off in FLOAT_ATTRS:
            lst = attrs.get(key)
            if not isinstance(lst, list) or not lst:
                continue
            vals = [_num(v) for v in lst]
            if any(v is None for v in vals):
                continue
            minutes = 24 * 60 // len(vals) if len(vals) in (24, 48, 96, 23, 25) else 60
            base = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day_off)
            for i, v in enumerate(vals):
                out.append((base + timedelta(minutes=i * minutes), None, v))
    if not out:
        return []
    out.sort(key=lambda x: x[0])
    res = []
    for i, (st, en, v) in enumerate(out):
        if en is None:
            if i + 1 < len(out) and out[i + 1][0] > st:
                en = out[i + 1][0]
            else:
                en = st + timedelta(hours=1)
        res.append((st, en, v))
    return res


def normalise(prices: list[tuple[datetime, datetime, float]], state_value: float | None, unit: str | None,
              now: datetime) -> list[tuple[datetime, datetime, float]]:
    """Scale forecast so it is in EUR/kWh, using the current state as reference."""
    if not prices:
        return prices
    scale = 1.0
    cur = next((v for st, en, v in prices if st <= now < en), None)
    if state_value is not None and cur not in (None, 0) and state_value != 0:
        ratio = cur / state_value
        for s in (100.0, 1000.0, 1e7, 0.01, 0.001):
            if 0.5 * s < ratio < 2 * s:
                scale = 1.0 / s
                break
    if unit and ("ct" in unit.lower() or "cent" in unit.lower()) and scale == 1.0:
        scale = 0.01
    if scale == 1.0 and abs(sum(v for _, _, v in prices) / len(prices)) > 5:
        scale = 0.01  # looks like cents
    return [(st, en, v * scale) for st, en, v in prices]


def price_at(prices: list[tuple[datetime, datetime, float]], when: datetime, fallback: float) -> float:
    for st, en, v in prices:
        if st <= when < en:
            return v
    return fallback
