from datetime import datetime, timedelta
import time
import logging
import socket
import json
import os
from typing import Optional

from requests import Session
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException
from urllib3.util.retry import Retry

from utilities.paths import DATA_ROOT

_CACHE_DIR = os.path.join(DATA_ROOT, ".cache")
_TEMP_CACHE_FILE = os.path.join(_CACHE_DIR, "temperature.json")
_FORECAST_CACHE_FILE = os.path.join(_CACHE_DIR, "forecast.json")
_FILE_CACHE_TTL = 7200  # 2-hour file cache TTL (fallback on reboot/API failure)


def _write_file_cache(path: str, data) -> None:
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        logging.warning(f"Could not write cache file {path}: {e}")


def _read_file_cache(path: str):
    try:
        if time.time() - os.path.getmtime(path) > _FILE_CACHE_TTL:
            return None
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


# After a 429 response, block all API calls for this many minutes
_RATE_LIMIT_BACKOFF_MINUTES = 10
_rate_limited_until: Optional[datetime] = None
_rate_limit_logged_until: Optional[datetime] = None  # suppress repeated warnings

# Module-level cache — survives plugin mode switches for the process lifetime
_TEMP_TTL = 300       # 5 min between successful fetches
_FORECAST_TTL = 3600  # 1 hr between successful fetches

_temp_data: Optional[tuple] = None
_temp_next_fetch: Optional[datetime] = None

_forecast_data: Optional[list] = None
_forecast_next_fetch: Optional[datetime] = None

# Attempt to load config data
try:
    from config import FORECAST_DAYS

except (ModuleNotFoundError, NameError, ImportError):
    # If there's no config data
    FORECAST_DAYS = 3

_last_units: Optional[str] = None


def _get_units() -> str:
    try:
        from core.config_manager import get_config as _get_config
        u = _get_config().get("location", "units", default="imperial")
        return u if u in ("metric", "imperial") else "imperial"
    except Exception:
        return "imperial"


def _flush_if_units_changed() -> None:
    global _last_units, _temp_data, _temp_next_fetch, _forecast_data, _forecast_next_fetch
    current = _get_units()
    if _last_units is not None and _last_units != current:
        _temp_data = None
        _temp_next_fetch = None
        _forecast_data = None
        _forecast_next_fetch = None
        try:
            os.remove(_TEMP_CACHE_FILE)
        except OSError:
            pass
        try:
            os.remove(_FORECAST_CACHE_FILE)
        except OSError:
            pass
        logging.info(f"[Temp] Units changed {_last_units}→{current}, cache flushed")
    _last_units = current


def _api_key() -> str:
    """Read when needed, so a key added on the config page works without a restart."""
    from core.config_manager import get_config
    return str(get_config().get_secret("tomorrow_api_key") or "").strip()


def _without_key(what: str, fetch, empty):
    """No Tomorrow.io key: Open-Meteo instead, which needs none."""
    try:
        return fetch()
    except Exception as e:
        logging.error(f"[Weather] Open-Meteo {what} failed: {e}")
        return empty


from config import TEMPERATURE_LOCATION
from utilities import open_meteo
from utilities.background import run_once

def is_dns_error(exc: Exception) -> bool:
    cause = exc
    while cause:
        if isinstance(cause, socket.gaierror):
            return True
        cause = cause.__cause__
    return False
    
_session = None

def get_session() -> Session:
    global _session
    if _session is None:
        _session = Session()

        retries = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=2,
            allowed_methods=["GET", "POST"],
            # 429 intentionally excluded — we handle rate limits ourselves with backoff
            status_forcelist=[500, 502, 503, 504],
            raise_on_status=False,
        )

        adapter = HTTPAdapter(
            max_retries=retries,
            pool_connections=2,
            pool_maxsize=2,
        )

        _session.mount("https://", adapter)
        _session.mount("http://", adapter)

    return _session
    
# Weather API
TOMORROW_API_URL = "https://api.tomorrow.io/v4"

def _is_rate_limited() -> bool:
    global _rate_limited_until, _rate_limit_logged_until
    if _rate_limited_until and datetime.now() < _rate_limited_until:
        # Log at most once per minute to avoid flooding the log
        if _rate_limit_logged_until is None or datetime.now() >= _rate_limit_logged_until:
            remaining = int((_rate_limited_until - datetime.now()).total_seconds() // 60)
            logging.warning(f"Tomorrow.io rate-limited; skipping requests for {remaining}m more")
            _rate_limit_logged_until = datetime.now() + timedelta(minutes=1)
        return True
    return False


def _set_rate_limited():
    global _rate_limited_until
    until = datetime.now() + timedelta(minutes=_RATE_LIMIT_BACKOFF_MINUTES)
    _rate_limited_until = until
    logging.error(f"Tomorrow.io 429 — backing off until {until.strftime('%H:%M')}")


def grab_temperature_and_humidity():
    _flush_if_units_changed()
    if not _api_key():
        return _without_key("temperature", lambda: open_meteo.current(TEMPERATURE_LOCATION, _get_units()), (None, None))
    if _is_rate_limited():
        return None, None

    try:
        s = get_session()
        request = s.get(
            f"{TOMORROW_API_URL}/weather/realtime",
            params={
                "location": TEMPERATURE_LOCATION,
                "units": _get_units(),
                "apikey": _api_key()
            },
            timeout=(5, 20)
        )

        if request.status_code == 429:
            _set_rate_limited()
            return None, None

        request.raise_for_status()

        data = request.json().get("data", {}).get("values", {})
        temperature = data.get("temperature")
        humidity = data.get("humidity")

        if temperature is None or humidity is None:
            logging.error("Incomplete data from API")
            return None, None

        return temperature, humidity

    except (RequestException, ValueError) as e:
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")

        if is_dns_error(e):
            logging.error(
                f"[{timestamp}] DNS failure resolving api.tomorrow.io - will retry"
            )
        else:
            logging.error(
                f"[{timestamp}] Temperature request failed: {e}"
            )

        return None, None
        
        
def grab_forecast(tag="unknown"):
    _flush_if_units_changed()
    if not _api_key():
        return _without_key("forecast", lambda: open_meteo.daily(TEMPERATURE_LOCATION, _get_units(), int(FORECAST_DAYS)), [])
    if _is_rate_limited():
        return []

    dt = datetime.now() - timedelta(days=1)

    try:
        s = get_session()
        resp = s.post(
            f"{TOMORROW_API_URL}/timelines",
            headers={
                "Accept-Encoding": "gzip",
                "accept": "application/json",
                "content-type": "application/json"
            },
            params={"apikey": _api_key()},
            json={
                "location": TEMPERATURE_LOCATION,
                "units": _get_units(),
                "timezone": "auto",
                "dailyStartHour": 6,
                "fields": [
                    "temperatureMin",
                    "temperatureMax",
                    "weatherCodeFullDay",
                    "sunriseTime",
                    "sunsetTime",
                    "moonPhase"
                ],
                "timesteps": ["1d"],
                "endTime": (dt + timedelta(days=int(FORECAST_DAYS))).isoformat(), 
            },
            timeout=(5, 20)
        )

        if resp.status_code == 429:
            _set_rate_limited()
            return []

        resp.raise_for_status()

        data = resp.json().get("data", {})
        timelines = data.get("timelines", [])
        if not timelines:
            logging.error(f"[Forecast:{tag}] No timelines returned from API")
            return []

        intervals = timelines[0].get("intervals", [])
        if not intervals:
            logging.error(f"[Forecast:{tag}] Timelines returned but no intervals")
            return []
        # Commented out debug prints to keep the console clean
        #for i, day in enumerate(intervals):
        #    print(f"Day {i}:")
        #    print(json.dumps(day, indent=4)) 
        
        return intervals

    except RequestException as e:
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")

        if is_dns_error(e):
            logging.error(
                f"[{timestamp}] [Forecast:{tag}] DNS failure resolving api.tomorrow.io - will retry"
            )
        else:
            logging.error(
                f"[{timestamp}] [Forecast:{tag}] API request failed: {e}"
            )
        return []
        
    except KeyError as e:
        logging.error(f"[Forecast:{tag}] Unexpected data format: {e}")
        return []


def _refresh_temperature():
    """Fetch now (blocking) and update the cache. Run on a background thread."""
    global _temp_data, _temp_next_fetch
    result = grab_temperature_and_humidity()
    now = datetime.now()
    if result[0] is not None:
        _temp_data = result
        _temp_next_fetch = now + timedelta(seconds=_TEMP_TTL)
        _write_file_cache(_TEMP_CACHE_FILE, list(result))
    else:
        _temp_next_fetch = now + timedelta(seconds=60)


def _refresh_forecast():
    """Fetch now (blocking) and update the cache. Run on a background thread."""
    global _forecast_data, _forecast_next_fetch
    result = grab_forecast()
    now = datetime.now()
    if result:
        _forecast_data = result
        _forecast_next_fetch = now + timedelta(seconds=_FORECAST_TTL)
        _write_file_cache(_FORECAST_CACHE_FILE, result)
    else:
        _forecast_next_fetch = now + timedelta(seconds=300)


def get_temperature_cached() -> tuple:
    """(temperature, humidity) from the cache, never blocking: scenes call this from
    the display loop, where an offline fetch could freeze the panel for a minute.
    An expired cache starts one background refresh; until it lands the last
    value (or the disk copy from before a restart) is returned."""
    global _temp_data
    if _temp_data is None:
        cached = _read_file_cache(_TEMP_CACHE_FILE)
        if cached:
            _temp_data = tuple(cached)
    if _temp_next_fetch is None or datetime.now() >= _temp_next_fetch:
        run_once("weather-temperature", _refresh_temperature)
    return _temp_data if _temp_data is not None else (None, None)


def get_forecast_cached() -> list:
    """Forecast intervals from the cache, never blocking (see get_temperature_cached)."""
    global _forecast_data
    if _forecast_data is None:
        cached = _read_file_cache(_FORECAST_CACHE_FILE)
        if cached:
            _forecast_data = cached
    if _forecast_next_fetch is None or datetime.now() >= _forecast_next_fetch:
        run_once("weather-forecast", _refresh_forecast)
    return _forecast_data or []


# ── Forecast by time of day (clock_weather forecast_mode "periods" / "scheduled") ──
# One extra Tomorrow.io call an hour, and only while that mode is in use.
_HOURLY_CACHE_FILE = os.path.join(_CACHE_DIR, "hourly_forecast.json")
_hourly_data: Optional[list] = None
_hourly_next_fetch: Optional[datetime] = None

# (label, first hour, last hour) — the four parts of a day
PERIODS = (("Nite", 0, 5), ("Morn", 6, 11), ("Aft", 12, 17), ("Eve", 18, 23))


def grab_hourly_forecast(tag="unknown") -> list:
    """About 36 hours of hourly temperature + weather code."""
    _flush_if_units_changed()
    if not _api_key():
        return _without_key("hourly forecast", lambda: open_meteo.hourly(TEMPERATURE_LOCATION, _get_units()), [])
    if _is_rate_limited():
        return []
    try:
        resp = get_session().post(
            f"{TOMORROW_API_URL}/timelines",
            headers={"Accept-Encoding": "gzip", "accept": "application/json", "content-type": "application/json"},
            params={"apikey": _api_key()},
            json={
                "location": TEMPERATURE_LOCATION,
                "units": _get_units(),
                "timezone": "auto",
                "fields": ["temperature", "weatherCode"],
                "timesteps": ["1h"],
                "startTime": datetime.utcnow().replace(minute=0, second=0, microsecond=0).isoformat() + "Z",
                "endTime": (datetime.utcnow() + timedelta(hours=36)).replace(microsecond=0).isoformat() + "Z",
            },
            timeout=(5, 20),
        )
        if resp.status_code == 429:
            _set_rate_limited()
            return []
        resp.raise_for_status()
        timelines = (resp.json().get("data") or {}).get("timelines") or []
        return (timelines[0].get("intervals") or []) if timelines else []
    except RequestException as e:
        logging.error(f"[HourlyForecast:{tag}] API request failed: {e}")
        return []
    except (KeyError, ValueError) as e:
        logging.error(f"[HourlyForecast:{tag}] Unexpected data format: {e}")
        return []


def _refresh_hourly():
    global _hourly_data, _hourly_next_fetch
    result = grab_hourly_forecast()
    now = datetime.now()
    if result:
        _hourly_data = result
        _hourly_next_fetch = now + timedelta(seconds=_FORECAST_TTL)
        _write_file_cache(_HOURLY_CACHE_FILE, result)
    else:
        _hourly_next_fetch = now + timedelta(seconds=300)


def get_hourly_cached() -> list:
    """Hourly intervals from the cache, never blocking (see get_temperature_cached)."""
    global _hourly_data
    if _hourly_data is None:
        cached = _read_file_cache(_HOURLY_CACHE_FILE)
        if cached:
            _hourly_data = cached
    if _hourly_next_fetch is None or datetime.now() >= _hourly_next_fetch:
        run_once("weather-hourly", _refresh_hourly)
    return _hourly_data or []


def build_periods(hourly: list, now: Optional[datetime] = None, count: int = 3) -> list:
    """The next `count` parts of the day from hourly intervals, shaped like the daily
    forecast entries (startTime + values{temperatureMin, temperatureMax, weatherCodeFullDay})
    plus a "label" and "night". The current part is included while at least 3 of its hours
    are still ahead; otherwise the list starts with the next one. Each part's weather is
    its most frequent code, ties going to the wetter/stormier (higher) code."""
    now = now or datetime.now().astimezone()
    hours = []
    for iv in hourly or []:
        try:
            t = datetime.fromisoformat(str(iv["startTime"]).replace("Z", "+00:00")).astimezone(now.tzinfo)
            v = iv.get("values") or {}
            if v.get("temperature") is None:
                continue
            hours.append((t, float(v["temperature"]), int(v.get("weatherCode") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
    if not hours:
        return []

    def period_of(t):
        for i, (_, a, b) in enumerate(PERIODS):
            if a <= t.hour <= b:
                return i
        return 0

    groups = {}                     # (date, period index) → [(t, temp, code)]
    order = []
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    for t, temp, code in hours:
        if t < this_hour:
            continue
        key = (t.date(), period_of(t))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((t, temp, code))

    if order:                        # a nearly-over current part is skipped
        first = groups[order[0]]
        if order[0] == (now.date(), period_of(now)) and len(first) < 3 and len(order) > count:
            order = order[1:]

    out = []
    for key in order[:count]:
        rows = groups[key]
        temps = [r[1] for r in rows]
        codes = {}
        for r in rows:
            codes[r[2]] = codes.get(r[2], 0) + 1
        code = max(codes, key=lambda c: (codes[c], c))
        label = PERIODS[key[1]][0]
        out.append({
            "startTime": rows[0][0].isoformat(),
            "label": label,
            "night": label == "Nite",
            "values": {"temperatureMin": min(temps), "temperatureMax": max(temps), "weatherCodeFullDay": code},
        })
    return out


def get_period_forecast_cached(count: int = 3) -> list:
    return build_periods(get_hourly_cached(), count=count)
