"""
Live aircraft positions from the free community ADS-B services (ADSBexchange v2 dicts).

  adsb.fi    asked first: no key, 1 request/s per internet address. Personal, non-commercial
             use only, and it must be credited with a link (README, About page).
  adsb.lol   the backup: no key, 500 requests a day per address, starting over at midnight UTC.
             One clock asking every minute would use that up in about 8 hours.

A service that fails is left alone for a while (one that says its daily allowance is gone,
until that starts over), so a clock never keeps knocking on a closed door.
"""

import logging
import random
import threading
import time

import requests

log = logging.getLogger(__name__)

FI_BASE  = "https://opendata.adsb.fi/api"
LOL_BASE = "https://api.adsb.lol"
HEADERS  = {"User-Agent": "FlightClock/1.0"}

FI_SPACING    = 1.2            # seconds between two requests to adsb.fi from this process
RETRY_SECS    = 25             # after a timeout or server error; doubles each time in a row...
RETRY_MAX     = 300            # ...up to this
REFUSED_SECS  = 600            # after a refusal (403, or a 429 that doesn't say for how long)

_fi_lock = threading.Lock()
_fi_last = 0.0

_lock = threading.Lock()
_closed_until = {}             # service name -> time (monotonic) before which it isn't asked
_fails = {}                    # service name -> failures in a row


def fi_get(path: str, timeout: float = 8) -> list:
    """Aircraft from one adsb.fi request. Raises requests exceptions. The Airport Heatmap and
    Overhead Flights share this, so together they stay within 1 request/s."""
    r = _fi_request(path, timeout)
    if r.status_code == 429:
        # Another clock in the house asked in the same second (the limit is per address):
        # step out of its rhythm and ask again
        time.sleep(random.uniform(1.5, 4.5))
        r = _fi_request(path, timeout)
    r.raise_for_status()
    return _aircraft(r)


def _fi_request(path, timeout):
    global _fi_last
    with _fi_lock:                                  # only the start is spaced, not the whole request
        wait = _fi_last + FI_SPACING - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _fi_last = time.monotonic()
    return requests.get(FI_BASE + path, headers=HEADERS, timeout=timeout)


def _lol_get(path, timeout):
    r = requests.get(LOL_BASE + path, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return _aircraft(r)


def _aircraft(r) -> list:
    d = r.json()
    return d.get("ac") or d.get("aircraft") or []


def _pause_for(e, fails: int) -> float:
    """How long to leave a service alone after this error."""
    r = getattr(e, "response", None)
    if r is None or r.status_code not in (403, 429):
        return min(RETRY_MAX, RETRY_SECS * 2 ** min(fails - 1, 6))
    try:
        if int(r.headers["x-ratelimit-remaining"]) <= 0:
            return min(86400, max(60, int(r.headers["x-ratelimit-reset"]) + 5))
    except (KeyError, ValueError):
        pass
    return REFUSED_SECS


def _ask(fi_path, lol_path, timeout):
    for name, get, path in (("adsb.fi", fi_get, fi_path), ("adsb.lol", _lol_get, lol_path)):
        with _lock:
            if time.monotonic() < _closed_until.get(name, 0):
                continue
        try:
            aircraft = get(path, timeout)
        except Exception as e:
            with _lock:
                _fails[name] = _fails.get(name, 0) + 1
                pause = _pause_for(e, _fails[name])
                _closed_until[name] = time.monotonic() + pause
            status = getattr(getattr(e, "response", None), "status_code", None)
            log.warning(f"[adsb] {name} {status or type(e).__name__}: not asking it for {round(pause)} s")
            continue
        with _lock:
            _closed_until.pop(name, None)
            was_down = _fails.pop(name, 0)
        if was_down:
            log.info(f"[adsb] {name} is answering again")
        return aircraft
    return None


def aircraft_in_area(lat: float, lon: float, radius_nm: float, timeout: float = 10) -> list | None:
    """Aircraft within radius_nm (at most 250), or None when neither service answered."""
    dist = max(1, min(250, int(radius_nm)))
    return _ask(f"/v3/lat/{lat}/lon/{lon}/dist/{dist}", f"/v2/lat/{lat}/lon/{lon}/dist/{dist}", timeout)


def aircraft_by_callsign(callsign: str, timeout: float = 8) -> list | None:
    """Aircraft broadcasting this callsign ([] when none is), or None when neither service answered."""
    return _ask(f"/v2/callsign/{callsign}", f"/v2/callsign/{callsign}", timeout)
