"""
open_meteo.py — weather without a key, for clocks that have no Tomorrow.io key.

Open-Meteo is free and keyless for personal use. The answers are shaped like Tomorrow.io's
(startTime + values, its weather codes), so everything that draws weather works unchanged.
"""

from datetime import datetime, timedelta, timezone

import requests

URL = "https://api.open-meteo.com/v1/forecast"
_HEADERS = {"User-Agent": "LEDMatrixClock/1.0"}

# WMO weather code → Tomorrow.io weather code (the icons' names)
_CODES = {0: 1000, 1: 1100, 2: 1101, 3: 1001, 45: 2000, 48: 2000, 51: 4000, 53: 4000, 55: 4000,
          56: 6000, 57: 6000, 61: 4200, 63: 4001, 65: 4201, 66: 6200, 67: 6201,
          71: 5100, 73: 5000, 75: 5101, 77: 5001, 80: 4200, 81: 4001, 82: 4201,
          85: 5100, 86: 5101, 95: 8000, 96: 8000, 99: 8000}


def _get(location: str, units: str, **params) -> dict:
    lat, lon = (float(v) for v in location.split(","))
    r = requests.get(URL, headers=_HEADERS, timeout=(5, 15), params={
        "latitude": lat, "longitude": lon, "timezone": "auto", "timeformat": "unixtime",
        "temperature_unit": "celsius" if units == "metric" else "fahrenheit", **params})
    r.raise_for_status()
    return r.json()


def _code(wmo) -> int:
    return _CODES.get(int(wmo or 0), 1001)


def _moon_phase(when: datetime) -> int:
    """0 new, 2 first quarter, 4 full, 6 last quarter."""
    new_moon = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    age = ((when - new_moon).total_seconds() / 86400) % 29.530588
    return int(age / 29.530588 * 8 + 0.5) % 8


def current(location: str, units: str) -> tuple:
    now = _get(location, units, current="temperature_2m,relative_humidity_2m")["current"]
    return now["temperature_2m"], now["relative_humidity_2m"]


def daily(location: str, units: str, days: int) -> list:
    data = _get(location, units, forecast_days=max(1, min(16, days)),
                daily="weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset")
    zone = timezone(timedelta(seconds=data["utc_offset_seconds"]))
    d = data["daily"]

    def utc(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    out = []
    for t, code, high, low, rise, sets in zip(d["time"], d["weather_code"], d["temperature_2m_max"],
                                              d["temperature_2m_min"], d["sunrise"], d["sunset"]):
        start = datetime.fromtimestamp(t, zone).replace(hour=6)     # Tomorrow.io's days start at 6
        out.append({"startTime": start.isoformat(), "values": {
            "temperatureMax": high, "temperatureMin": low, "weatherCodeFullDay": _code(code),
            "sunriseTime": utc(rise), "sunsetTime": utc(sets),
            "moonPhase": _moon_phase(start + timedelta(hours=12))}})
    return out


def hourly(location: str, units: str) -> list:
    h = _get(location, units, forecast_hours=36, hourly="temperature_2m,weather_code")["hourly"]
    return [{"startTime": datetime.fromtimestamp(t, timezone.utc).isoformat(),
             "values": {"temperature": temp, "weatherCode": _code(code)}}
            for t, temp, code in zip(h["time"], h["temperature_2m"], h["weather_code"])]
