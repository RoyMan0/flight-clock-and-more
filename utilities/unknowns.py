"""
unknowns.py — codes the clock saw but doesn't know, listed at /flights/unknowns: airlines without
a logo, airports without coordinates, and aircraft types that aren't in aircraft_types.json.

Airline flights only (three letters + a flight number), so tail numbers and military callsigns
don't fill the list. A code counts once per flight, not once per poll. Stored in
data/unknowns.json, written at most every few minutes.

Ported from c0wsaysmoo/plane-tracker-rgb-pi (utilities/unknowns.py; aircraft_types.json is theirs).
"""

import json
import logging
import os
import re
import threading
import time

from utilities.paths import APP_ROOT, DATA_ROOT

log = logging.getLogger(__name__)

UNKNOWN_FILE = os.path.join(DATA_ROOT, "data", "unknowns.json")
TYPES_FILE = os.path.join(APP_ROOT, "aircraft_types.json")
KINDS = ("airlines", "airports", "aircraft")
MAX_ENTRIES = 500
SAVE_SECS = 300
SAME_FLIGHT_SECS = 6 * 3600

_AIRLINE_FLIGHT = re.compile(r"^([A-Z]{3})[0-9][A-Z0-9]{0,3}$")
_lock = threading.Lock()
_data = None                    # {kind: {code: {count, first_seen, last_seen, example}}}
_types = None                   # known aircraft types
_recent: dict = {}              # (kind, code, callsign) -> when it was last counted
_dirty, _saved_at = False, 0.0


def _load():
    global _data
    if _data is None:
        _data = {k: {} for k in KINDS}
        try:
            with open(UNKNOWN_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            for k in KINDS:
                _data[k] = dict(raw.get(k) or {})
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"[unknowns] couldn't read the list: {e}")
    return _data


def _save(force=False):
    global _dirty, _saved_at
    now = time.time()
    if not _dirty or (not force and now - _saved_at < SAVE_SECS):
        return
    try:
        os.makedirs(os.path.dirname(UNKNOWN_FILE), exist_ok=True)
        with open(UNKNOWN_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(_data, f)
        os.replace(UNKNOWN_FILE + ".tmp", UNKNOWN_FILE)
        _dirty = False
    except OSError as e:
        log.warning(f"[unknowns] couldn't save the list: {e}")
    _saved_at = now


def _count(kind, code, callsign, now):
    global _dirty
    seen = (kind, code, callsign)
    last, _recent[seen] = _recent.get(seen, 0), now
    entries = _load()[kind]
    if now - last < SAME_FLIGHT_SECS:
        return
    e = entries.setdefault(code, {"count": 0, "first_seen": int(now)})
    e.update(count=e["count"] + 1, last_seen=int(now), example=callsign)
    _dirty = True
    total = sum(len(v) for v in _data.values())
    if total > MAX_ENTRIES:                     # drop the one seen longest ago
        k, c = min(((k, c) for k in KINDS for c in _data[k]), key=lambda kc: _data[kc[0]][kc[1]]["last_seen"])
        del _data[k][c]


def _known_type(code) -> bool:
    global _types
    if _types is None:
        try:
            with open(TYPES_FILE, encoding="utf-8") as f:
                _types = set(json.load(f))
        except Exception as e:
            log.debug(f"[unknowns] {e}")
            _types = set()
    return not _types or code in _types         # no list to compare with: report nothing


def note(callsign, owner_icao="", plane_type="", airports=()):
    """Record what isn't known about a flight. airports: codes without coordinates."""
    try:
        cs = str(callsign or "").strip().upper()
        m = _AIRLINE_FLIGHT.match(cs)
        if not m:
            return
        airline = str(owner_icao or m.group(1)).strip().upper()
        ptype = str(plane_type or "").strip().upper()
        now = time.time()
        with _lock:
            for k in [k for k, t in _recent.items() if now - t > SAME_FLIGHT_SECS]:
                del _recent[k]
            if re.fullmatch(r"[A-Z]{3}", airline) and not os.path.exists(os.path.join(APP_ROOT, "logos", f"{airline}.png")):
                _count("airlines", airline, cs, now)
            if re.fullmatch(r"[A-Z0-9]{2,4}", ptype) and not _known_type(ptype):
                _count("aircraft", ptype, cs, now)
            for code in airports:
                code = str(code or "").strip().upper()
                if re.fullmatch(r"[A-Z0-9]{3,4}", code) and code not in ("N/A", "UNK", "UNKN", "ZZZZ"):
                    _count("airports", code, cs, now)
            _save()
    except Exception:
        log.exception("[unknowns] note failed")       # never get in the way of the flights


def get_unknowns() -> dict:
    """{kind: [{code, count, first_seen, last_seen, example}, …]}, most seen first."""
    with _lock:
        data = _load()
        return {k: sorted(({"code": c, **e} for c, e in data[k].items()), key=lambda e: (-e["count"], e["code"]))
                for k in KINDS}


def clear():
    global _data, _dirty
    with _lock:
        _data, _dirty = {k: {} for k in KINDS}, True
        _recent.clear()
        _save(force=True)
