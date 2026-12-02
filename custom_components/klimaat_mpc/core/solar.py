"""Solar geometry and irradiance helpers (pure python)."""
from __future__ import annotations

import math
from datetime import datetime, timezone

CONDITION_CLOUDS = {
    "sunny": 5,
    "clear-night": 5,
    "partlycloudy": 45,
    "cloudy": 90,
    "fog": 95,
    "rainy": 90,
    "pouring": 100,
    "snowy": 95,
    "snowy-rainy": 95,
    "hail": 95,
    "lightning": 90,
    "lightning-rainy": 95,
    "windy": 40,
    "windy-variant": 60,
    "exceptional": 70,
}


def solar_position(lat: float, lon: float, when: datetime) -> tuple[float, float]:
    """Return (elevation_deg, azimuth_deg [0=N, 90=E, 180=S]) using NOAA approximations."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(timezone.utc)
    doy = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60 + when.second / 3600
    gamma = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    time_offset = eqtime + 4 * lon
    tst = hour * 60 + time_offset
    ha = math.radians(tst / 4 - 180)
    latr = math.radians(lat)
    cos_zen = math.sin(latr) * math.sin(decl) + math.cos(latr) * math.cos(decl) * math.cos(ha)
    cos_zen = max(-1.0, min(1.0, cos_zen))
    zen = math.acos(cos_zen)
    elevation = 90 - math.degrees(zen)
    sin_zen = math.sin(zen)
    if sin_zen < 1e-6:
        azimuth = 180.0
    else:
        cos_az = (math.sin(decl) - math.sin(latr) * cos_zen) / (math.cos(latr) * sin_zen)
        cos_az = max(-1.0, min(1.0, cos_az))
        az = math.degrees(math.acos(cos_az))
        azimuth = az if ha < 0 else 360 - az
    return elevation, azimuth


def clear_sky_ghi(elevation_deg: float) -> float:
    """Haurwitz clear-sky global horizontal irradiance in W/m2."""
    if elevation_deg <= 0.5:
        return 0.0
    cz = math.sin(math.radians(elevation_deg))
    return 1098.0 * cz * math.exp(-0.057 / cz)


def cloudy_ghi(ghi_cs: float, cloud_pct: float | None) -> float:
    """Kasten-Czeplak cloud attenuation."""
    if cloud_pct is None:
        cloud_pct = 50.0
    n = max(0.0, min(1.0, cloud_pct / 100.0))
    return ghi_cs * (1.0 - 0.75 * n**3.4)


def orientation_basis(azimuth: float, elevation: float) -> tuple[float, float, float]:
    """Triangular basis over the sun azimuth: (east, south, west) weights summing to 1.

    Lets each room learn how strongly sun from a given direction heats it.
    """
    if elevation <= 0:
        return (0.0, 0.0, 0.0)
    az = max(90.0, min(270.0, azimuth))
    if az <= 180:
        s = (az - 90) / 90.0
        return (1.0 - s, s, 0.0)
    w = (az - 180) / 90.0
    return (0.0, 1.0 - w, w)


def irradiance(lat: float, lon: float, when: datetime, cloud_pct: float | None) -> tuple[float, tuple[float, float, float]]:
    """Return (ghi_W_m2, (gE, gS, gW) in kW/m2)."""
    el, az = solar_position(lat, lon, when)
    ghi = cloudy_ghi(clear_sky_ghi(el), cloud_pct)
    b = orientation_basis(az, el)
    g = ghi / 1000.0
    return ghi, (g * b[0], g * b[1], g * b[2])
