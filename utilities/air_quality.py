"""
air_quality.py — the current US air quality index (AQI) at home, for the clock's alert line.

  AirNow (airnowapi.org) with a free key: the official US reading from monitors nearby
  Open-Meteo without one: a model (CAMS), works worldwide

Polled every 15 minutes. get_aqi_alert() returns {"text": "AQI 163", "color": "red"} from 151
("unhealthy") up, else None. The idea is from c0wsaysmoo/plane-tracker-rgb-pi.
"""

import json
import logging
import os
import time

import requests

from utilities.paths import DATA_ROOT

logger = logging.getLogger(__name__)

AIRNOW_URL = "https://www.airnowapi.org/aq/observation/current/ziplatlong/"
OPEN_METEO_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
SHOW_FROM = 151
_AIRNOW_MILES = 50
_POLL_INTERVAL = 900
_FAIL_RETRY = 300
_MAX_AGE = 2 * 3600           # an older reading isn't "current" any more
_CACHE_FILE = os.path.join(DATA_ROOT, ".cache", "air_quality.json")
_HEADERS = {"User-Agent": "LEDMatrixClock/1.0"}

_reading = None               # {"aqi": int | None, "source", "place", "ts"}
_retry_after = 0.0


def _parse_airnow(rows):
    """Highest AQI of the pollutants reported, or None. −999 means "no reading"."""
    if not isinstance(rows, list):              # errors come back as an object, with status 200
        return None
    values = []
    for row in rows:
        v = row.get("nowcastAQI", row.get("AQI")) if isinstance(row, dict) else None
        try:
            if v is not None and float(v) >= 0:
                values.append(round(float(v)))
        except (TypeError, ValueError):
            pass
    return max(values) if values else None


def _fetch_airnow(lat, lon, key):
    r = requests.get(AIRNOW_URL, headers=_HEADERS, timeout=(5, 15), params={
        "format": "application/json", "latitude": lat, "longitude": lon, "distance": _AIRNOW_MILES, "API_KEY": key})
    r.raise_for_status()
    return _parse_airnow(r.json())


def _fetch_open_meteo(lat, lon):
    r = requests.get(OPEN_METEO_URL, headers=_HEADERS, timeout=(5, 15),
                     params={"latitude": lat, "longitude": lon, "current": "us_aqi"})
    r.raise_for_status()
    v = (r.json().get("current") or {}).get("us_aqi")
    return None if v is None else round(float(v))


def _fetch(lat, lon, key):
    """(aqi, source), or None if nothing answered. AirNow without a monitor nearby → Open-Meteo."""
    for source, fetch in ((("AirNow", lambda: _fetch_airnow(lat, lon, key)),) if key else ()) + (
            ("Open-Meteo", lambda: _fetch_open_meteo(lat, lon)),):
        try:
            aqi = fetch()
            if aqi is not None:
                logger.info(f"[AQI] {aqi} ({source})")
                return aqi, source
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", "")
            logger.warning(f"[AQI] {source} failed: {type(e).__name__} {status}")   # never {e}: it has the key in it
    return None


def _refresh():
    global _reading, _retry_after
    import config as cfg
    from core.config_manager import get_config
    lat, lon = cfg.LOCATION_HOME
    if [lat, lon] == [0.0, 0.0]:
        return None
    key = str(get_config().get_secret("airnow_api_key") or "").strip()
    place = f"{lat},{lon},{'key' if key else ''}"          # a new home or key: don't use the old reading
    now = time.time()

    if _reading is None:
        try:
            with open(_CACHE_FILE, encoding="utf-8") as f:
                _reading = json.load(f)
        except (OSError, ValueError):
            pass
    if _reading is not None and _reading.get("place") != place:
        _reading, _retry_after = None, 0.0

    if (_reading is None or now - _reading["ts"] >= _POLL_INTERVAL) and now >= _retry_after:
        got = _fetch(lat, lon, key)
        if got is None:
            _retry_after = now + _FAIL_RETRY
        else:
            _reading = {"aqi": got[0], "source": got[1], "place": place, "ts": now}
            try:
                os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
                with open(_CACHE_FILE + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(_reading, f)
                os.replace(_CACHE_FILE + ".tmp", _CACHE_FILE)
            except OSError as e:
                logger.debug(f"[AQI] cache: {e}")
    if _reading is None or now - _reading["ts"] > _MAX_AGE:
        return None
    return _reading


def enabled(alerts_cfg: dict) -> bool:
    """The Air Quality switch; until it's been set it follows the NWS Alerts one."""
    v = alerts_cfg.get("air_quality")
    return bool(alerts_cfg.get("nws_alerts") if v is None else v)


def get_aqi_alert():
    r = _refresh()
    aqi = (r or {}).get("aqi")
    if aqi is None or aqi < SHOW_FROM:
        return None
    return {"text": f"AQI {aqi}", "color": "red" if aqi <= 200 else "purple" if aqi <= 300 else "darkpurple"}
