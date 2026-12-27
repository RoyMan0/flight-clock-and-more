"""
Find upcoming flights by flight number, for adding legs to a trip.

    lookup("UA 1134", secrets) -> {"flights": [...], "source": "FlightAware" | …}

Lists the flight if it's in the air now, plus its departures over the next two days (as far
ahead as any of the sources go). Sources, first one with an answer wins:
  FlightAware   one call (~half a cent of the monthly budget); knows the callsign the plane
                really broadcasts, also for codeshares and regional partners
  FlightStats   free, no key; the callsign is worked out from the airline
  AirLabs       one call; only the current or next departure

Each flight: callsign, ident (as typed), fa_id, origin, destination, sched_dep, est_dep,
sched_arr, est_arr (unix), dep_date (local date at the departure airport), dep_text, airborne.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

from utilities.overhead import (
    AIRLABS_URL, FLIGHTAWARE_URL, _al_get_active_key, _al_record_call, _fa_get_active_key,
    _fa_record_call, _get_keys, _get_reset_days, iso_to_unix,
)

log = logging.getLogger(__name__)

DAYS_AHEAD = 2
TAXI_SECS = 45 * 60
STILL_WAITING_SECS = 3 * 3600        # a departure this late may still be at the gate
ADSBDB_AIRLINE_URL = "https://api.adsbdb.com/v0/airline/{code}"
_HEADERS = {"User-Agent": "LEDMatrix/1.0"}
_IDENT_RE = re.compile(r"^([A-Z]{3}|[A-Z][A-Z0-9]|[0-9][A-Z])0*(\d{1,4}[A-Z]?)$")

# FlightStats only names the regional airline flying a partner's flight
_OPERATORS = {
    "SKYWEST": "SKW", "REPUBLIC": "RPA", "ENVOY": "ENY", "ENDEAVOR": "EDV", "PSA AIR": "JIA",
    "PIEDMONT": "PDT", "MESA": "ASH", "GOJET": "GJS", "COMMUTEAIR": "UCA", "COMMUTAIR": "UCA",
    "AIR WISCONSIN": "AWI", "HORIZON": "QXE", "JAZZ": "JZA",
}
_airlines: dict = {}        # code -> (iata, icao)


class LookupProblem(Exception):
    """Something to tell the user (a flight number that can't be right)."""


def clean_ident(text) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


def split_ident(text) -> tuple:
    """("UA", "1134") from "ua 1134", "UAL1134", "UA01134"…"""
    m = _IDENT_RE.match(clean_ident(text))
    if not m:
        raise LookupProblem("That doesn't look like a flight number. Try something like UA1134.")
    return m.group(1), m.group(2)


def airline_codes(code: str) -> tuple:
    """(IATA, ICAO) for either kind of airline code; blanks for what isn't known."""
    if code in _airlines:
        return _airlines[code]
    iata, icao = (code, "") if len(code) == 2 else ("", code)
    try:
        resp = requests.get(ADSBDB_AIRLINE_URL.format(code=code), timeout=8, headers=_HEADERS)
        if resp.status_code == 200:
            found = resp.json().get("response")
            if isinstance(found, list) and found:
                iata, icao = found[0].get("iata") or iata, found[0].get("icao") or icao
        if resp.status_code in (200, 404):
            _airlines[code] = (iata, icao)
    except Exception as e:
        log.debug(f"[flight_search] airline {code}: {e}")
    return iata, icao


def _local(ts, tz_name):
    """Local time at the departure airport (this machine's time if its zone isn't known)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(ts, ZoneInfo(tz_name))
    except Exception:
        return datetime.fromtimestamp(ts).astimezone()


def _flight(ident, callsign, origin, destination, sched_dep, est_dep, sched_arr, est_arr, airborne,
            tz_name=None, fa_id="") -> dict:
    dep = _local(sched_dep, tz_name)
    hour = dep.hour % 12 or 12
    return {
        "ident": ident, "callsign": callsign, "fa_id": fa_id or "", "origin": origin, "destination": destination,
        "sched_dep": sched_dep, "est_dep": est_dep or sched_dep, "sched_arr": sched_arr,
        "est_arr": est_arr or sched_arr, "airborne": bool(airborne),
        "dep_date": dep.date().isoformat(),
        "dep_text": f"{dep.strftime('%a %b')} {dep.day}, {hour}:{dep.minute:02d} {dep.strftime('%p')}",
    }


def _wanted(f: dict, now: float) -> bool:
    return f["airborne"] or max(f["sched_dep"], f["est_dep"]) >= now - STILL_WAITING_SECS


# ── FlightAware ──────────────────────────────────────────────────────────────

def _airport(a) -> str:
    a = a or {}
    return (a.get("code_iata") or a.get("code_lid") or a.get("code_icao") or a.get("code") or "").strip().upper()


def _parse_flightaware(flights, ident: str) -> list:
    out = []
    for f in flights or []:
        dep = iso_to_unix(f.get("scheduled_out") or f.get("scheduled_off"))
        if not dep or f.get("cancelled") or f.get("actual_on") or f.get("actual_in"):
            continue
        out.append(_flight(
            ident, (f.get("atc_ident") or f.get("ident_icao") or f.get("ident") or ident).upper(),
            _airport(f.get("origin")), _airport(f.get("destination")),
            dep, iso_to_unix(f.get("actual_out") or f.get("estimated_out") or f.get("estimated_off")),
            iso_to_unix(f.get("scheduled_in") or f.get("scheduled_on")),
            iso_to_unix(f.get("estimated_in") or f.get("estimated_on")),
            bool(f.get("actual_off")), (f.get("origin") or {}).get("timezone"), f.get("fa_flight_id")))
    return out


def _from_flightaware(ident: str, secrets: dict) -> list:
    keys = _get_keys(secrets, "flightaware_api_keys", "flightaware_api_key")
    key = _fa_get_active_key(keys, float(secrets.get("flightaware_monthly_budget", 4.50) or 0))
    if not key:
        return []
    fmt, now = "%Y-%m-%dT%H:%M:%SZ", datetime.now(timezone.utc)
    try:
        resp = requests.get(
            FLIGHTAWARE_URL.format(ident=ident), headers={**_HEADERS, "x-apikey": key}, timeout=15,
            params={"start": (now - timedelta(days=1)).strftime(fmt),
                    "end": (now + timedelta(days=DAYS_AHEAD) - timedelta(minutes=5)).strftime(fmt), "max_pages": 1})
        if resp.status_code != 200:
            log.warning(f"[flight_search] FlightAware answered {resp.status_code} for {ident}")
            return []
        _fa_record_call(key)
        return _parse_flightaware(resp.json().get("flights"), ident)
    except Exception as e:
        log.warning(f"[flight_search] FlightAware failed for {ident}: {type(e).__name__}")
        return []


# ── FlightStats ──────────────────────────────────────────────────────────────

def _parse_flightstats(data: dict, ident: str, icao: str, number: str):
    from utilities.flightstats import _iso_utc_to_unix as ts
    sched, note = data.get("schedule") or {}, data.get("flightNote") or {}
    dep, arr = data.get("departureAirport") or {}, data.get("arrivalAirport") or {}
    dep_ts = ts(sched.get("scheduledDepartureUTC"))
    if not dep_ts or not dep.get("iata") or not arr.get("iata") or note.get("canceled") or note.get("landed") \
            or data.get("isLanded"):
        return None
    # "Departed" is from the gate, and hasDepartedRunway is already true while taxiing;
    # without a runway time, assume it took off TAXI_SECS later
    left_gate = ts(sched.get("estimatedActualDepartureUTC")) or dep_ts
    airborne = note.get("hasActualRunwayDepartureTime") or (
        (data.get("status") or {}).get("status") == "Departed" and time.time() - left_gate > TAXI_SECS)
    operator = str(data.get("operatedBy") or "").upper().split(" ON BEHALF ")[0]
    by = next((code for name, code in _OPERATORS.items() if name in operator), icao)
    return _flight(ident, f"{by}{number}", dep["iata"], arr["iata"],
                   dep_ts, ts(sched.get("estimatedActualDepartureUTC")),
                   ts(sched.get("scheduledArrivalUTC")), ts(sched.get("estimatedActualArrivalUTC")),
                   airborne,
                   dep.get("timeZoneRegionName"))


def _from_flightstats(ident: str) -> list:
    from utilities.flightstats import _fetch_for_date
    code, number = split_ident(ident)
    iata, icao = airline_codes(code)
    digits = re.sub(r"\D", "", number)
    if not iata or not icao:
        return []
    days = [datetime.now() + timedelta(days=d) for d in range(-1, DAYS_AHEAD + 1)]
    with ThreadPoolExecutor(max_workers=len(days)) as pool:
        replies = list(pool.map(lambda d: _fetch_for_date(iata, digits, d), days))
    return [f for f in (_parse_flightstats(r, ident, icao, number) for r in replies if r) if f]


# ── AirLabs ──────────────────────────────────────────────────────────────────

def _from_airlabs(ident: str, secrets: dict) -> list:
    keys = _get_keys(secrets, "airlabs_api_keys", "airlabs_api_key")
    days = _get_reset_days(secrets, "airlabs_reset_days", len(keys))
    key = _al_get_active_key(keys, days) if keys else None
    if not key:
        return []
    code, _number = split_ident(ident)
    try:
        resp = requests.get(AIRLABS_URL, timeout=10, headers=_HEADERS, params={
            ("flight_icao" if len(code) == 3 else "flight_iata"): ident, "api_key": key})
        if resp.status_code != 200:
            return []
        _al_record_call(key, days[keys.index(key)])
        r = resp.json().get("response") or {}
        if not r.get("dep_time_ts") or r.get("status") in ("landed", "cancelled"):
            return []
        return [_flight(ident, (r.get("flight_icao") or ident).upper(), r.get("dep_iata") or "", r.get("arr_iata") or "",
                        r["dep_time_ts"], r.get("dep_actual_ts") or r.get("dep_estimated_ts"),
                        r.get("arr_time_ts"), r.get("arr_estimated_ts"), r.get("status") == "en-route")]
    except Exception as e:
        # not the exception text: it can contain the address with the key in it
        log.warning(f"[flight_search] AirLabs failed for {ident}: {type(e).__name__}")
        return []


# ── Public ───────────────────────────────────────────────────────────────────

def lookup(text, secrets: dict) -> dict:
    split_ident(text)                        # raises LookupProblem
    ident, now = clean_ident(text), time.time()
    for source, fetch in (("FlightAware", lambda: _from_flightaware(ident, secrets)),
                          ("FlightStats", lambda: _from_flightstats(ident)),
                          ("AirLabs", lambda: _from_airlabs(ident, secrets))):
        found = {(f["sched_dep"], f["origin"]): f for f in fetch() if _wanted(f, now)}
        if found:
            flights = [found[k] for k in sorted(found)]
            log.info(f"[flight_search] {ident}: {len(flights)} from {source}")
            return {"flights": flights, "source": source}
    return {"flights": [], "source": ""}


def live_times(leg: dict) -> dict:
    """Actual departure and estimated arrival of a trip leg, from FlightStats (free)."""
    from utilities.flightstats import _fetch_for_date
    code, number = split_ident(leg["ident"])
    iata, icao = airline_codes(code)
    data = _fetch_for_date(iata, re.sub(r"\D", "", number), datetime.fromisoformat(leg["dep_date"])) if iata else {}
    sched = data.get("schedule") or {}
    from utilities.flightstats import _iso_utc_to_unix as ts
    if (data.get("departureAirport") or {}).get("iata") != leg["origin"] or \
            ts(sched.get("scheduledDepartureUTC")) != leg["sched_dep"]:
        return {}                            # another stop of the same flight number
    gone = (data.get("flightNote") or {}).get("hasDepartedGate")
    return {"actual_dep": ts(sched.get("estimatedActualDepartureUTC")) if gone else None,
            "est_arr": ts(sched.get("estimatedActualArrivalUTC"))}


def find_on(text, date_iso: str, secrets: dict, taken=()):
    """The flight leaving on a given local date, or None. `taken`: sched_dep values already used
    by other legs (a flight number can have several stops in one day)."""
    try:
        flights = lookup(text, secrets)["flights"]
    except LookupProblem:
        return None
    return next((f for f in flights if f["dep_date"] == date_iso and f["sched_dep"] not in taken), None)
