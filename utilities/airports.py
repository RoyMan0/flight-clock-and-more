"""
airports.py — Local airport database backed by airports.json.
Provides reverse coordinate→IATA lookup for cases where an API returns
lat/lon for a non-standard airport with no IATA code.
"""

import json
import logging
import math
import os

log = logging.getLogger(__name__)

_BASE_DIR = os.path.dirname(os.path.dirname(__file__))
_DB_PATH  = os.path.join(_BASE_DIR, "airports.json")
_db: dict = {}
_loaded   = False


def _load():
    global _db, _loaded
    if _loaded:
        return
    try:
        with open(_DB_PATH, "r", encoding="utf-8") as f:
            _db = json.load(f)
        log.debug(f"[airports] Loaded {len(_db)} entries")
    except Exception as e:
        log.warning(f"[airports] Could not load airports.json: {e}")
    _loaded = True


def get_nearest_airport(lat: float, lon: float, max_dist_km: float = 15) -> str | None:
    """
    Find the nearest IATA airport code within max_dist_km of the given coordinates.
    Returns 3-letter IATA code or None if nothing close enough.
    Uses simple degree-distance (1 degree ≈ 111 km) — sufficient for this purpose.
    """
    _load()
    if lat is None or lon is None:
        return None

    best_code = None
    best_dist = float("inf")

    for code, entry in _db.items():
        if len(code) != 3:
            continue
        dlat = entry.get("lat", 0) - lat
        dlon = entry.get("lon", 0) - lon
        dist = (dlat ** 2 + dlon ** 2) ** 0.5
        if dist < best_dist:
            best_dist = dist
            best_code = code

    if best_dist * 111 <= max_dist_km:
        return best_code
    return None


def get_airport(code: str) -> dict | None:
    """{"code", "name", "lat", "lon"} for an IATA or ICAO code, or None. An ICAO code whose
    airport also has an IATA code comes back as that (KIAH -> IAH)."""
    _load()
    code = (code or "").strip().upper()
    a = _db.get(code)
    if not a or a.get("lat") is None or a.get("lon") is None:
        return None
    if len(code) == 4:
        for other, b in _db.items():
            if len(other) == 3 and b.get("lat") == a["lat"] and b.get("lon") == a["lon"]:
                code = other
                break
    return {"code": code, "name": a.get("name") or code, "lat": a["lat"], "lon": a["lon"]}


def _airport_rank(name: str):
    """Big airports first: airports.json has no traffic figures, but the names give it away."""
    low = name.lower()
    return (not ("international" in low or "intercontinental" in low), "airport" not in low, len(low))


def search_airports(q: str, limit: int = 10) -> list:
    """Airports for a code, part of a name, or a city, best match first. Only ones with an
    IATA code, unless the exact ICAO code is given. Looks a city up online (Open-Meteo), so
    call it when someone presses Find, not on every key."""
    _load()
    q = " ".join((q or "").split())
    if len(q) < 2:
        return []
    out = []
    exact = get_airport(q) if len(q) in (3, 4) else None
    if exact:
        out.append(exact)
        if len(q) == 4 or q.isupper():
            return out
    iata = [(c, a) for c, a in _db.items() if len(c) == 3 and c.isalpha() and a.get("lat") is not None]
    words = q.lower().split()
    hits = [(c, a) for c, a in iata if all(w in (a.get("name") or "").lower() for w in words)]
    hits.sort(key=lambda h: _airport_rank(h[1].get("name") or ""))
    near = []
    try:
        from utilities.geocode import _open_meteo
        place = (_open_meteo(q, 1) or [None])[0]
        if place:
            k = math.cos(math.radians(place["lat"]))
            near = [(c, a) for c, a in iata
                    if abs(a["lat"] - place["lat"]) < 0.6 and abs(a["lon"] - place["lon"]) * k < 0.6]
            near.sort(key=lambda h: _airport_rank(h[1].get("name") or ""))
    except Exception as e:
        log.debug(f"[airports] city lookup failed: {e}")
    # One name match ("Heathrow") is the answer; otherwise the city's own big airports, then
    # names that match, then the smaller ones nearby
    big = [h for h in near if not _airport_rank(h[1].get("name") or "")[0]]
    seen = {a["code"] for a in out}
    order = hits + near if len(hits) == 1 else big + hits[:limit // 2] + near
    for code, a in order:
        if code not in seen and len(out) < limit:
            seen.add(code)
            out.append({"code": code, "name": a.get("name") or code, "lat": a["lat"], "lon": a["lon"]})
    return out
