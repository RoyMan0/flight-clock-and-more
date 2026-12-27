"""
Records the arrivals and departures of one airport from live ADS-B positions.

Every poll gives the position of each plane around the airport. Those are strung together
into tracks, and a track counts only once it's certain what it was:
  arrival    came in from at least MIN_OUT_NM away and ended low over the field
             (on the ground, or lost from view there)
  departure  started low over the field and climbed at least MIN_OUT_NM away
Everything else (planes passing over, traffic for a neighbouring airport) is forgotten.

Finished tracks are thinned out and appended to DATA_ROOT/data/airport_heatmap/<CODE>.jsonl,
one JSON line each: [start, end, "a"|"d", [lat, lon, alt, ...]] with lat/lon in 1/10000 degree
and altitude in hundreds of feet. No callsigns or registrations are kept.
"""

import json
import logging
import math
import os
import random
import re
import threading
import time

import requests

from utilities.paths import DATA_ROOT

log = logging.getLogger(__name__)

# adsb.fi open data: no key, 1 request/s, personal use, must be credited (About page).
# (adsb.lol allows only 500 requests a day, too few for a poll every few seconds.)
ADSB_FI_URL = "https://opendata.adsb.fi/api/v3/lat/{lat:.4f}/lon/{lon:.4f}/dist/{dist}"
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
HEADERS = {"User-Agent": "FlightClock/1.0"}

DATA_DIR = os.path.join(DATA_ROOT, "data", "airport_heatmap")

LOW_NM, LOW_FT = 4.5, 2200        # "low over the field": this close, this far above the runway
MIN_OUT_NM = 8.0                  # a real arrival/departure was at least this far out
LOST_SECS = 75                    # no position for this long: the plane landed or left our view
MAX_TRACKS = 8000                 # per airport, whatever the days setting (about 4 MB on disk)
MAX_POINTS = 1500                 # a plane circling for hours


def clean_code(code) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())[:4]


def simplify(pts, tol=0.05):
    """Ramer-Douglas-Peucker on (x nm, y nm, alt ft), 1000 ft counting as 0.3 nm.
    Returns the indexes to keep."""
    if len(pts) < 3:
        return list(range(len(pts)))
    P = [(x, y, a * 0.0003) for x, y, a in pts]
    keep = {0, len(P) - 1}
    stack = [(0, len(P) - 1)]
    while stack:
        i, j = stack.pop()
        ax, ay, az = P[i]
        dx, dy, dz = P[j][0] - ax, P[j][1] - ay, P[j][2] - az
        length2 = dx * dx + dy * dy + dz * dz
        worst, at = tol * tol, -1
        for k in range(i + 1, j):
            px, py, pz = P[k][0] - ax, P[k][1] - ay, P[k][2] - az
            t = max(0.0, min(1.0, (px * dx + py * dy + pz * dz) / length2)) if length2 else 0.0
            d2 = (px - t * dx) ** 2 + (py - t * dy) ** 2 + (pz - t * dz) ** 2
            if d2 > worst:
                worst, at = d2, k
        if at > 0:
            keep.add(at)
            stack += [(i, at), (at, j)]
    return sorted(keep)


class _Plane:
    __slots__ = ("pts", "kind", "far")

    def __init__(self):
        self.pts = []            # (t, lat, lon, alt ft, distance nm)
        self.kind = None         # "d": seen leaving the field; "a": looks like it's coming in
        self.far = 0.0           # furthest out so far


class Recorder:
    """One airport's tracks: finished ones (saved) and the planes in the air now."""

    def __init__(self, code, lat, lon, range_nm, keep_days, elev=None):
        self.code, self.lat, self.lon = clean_code(code), lat, lon
        self.range_nm, self.keep_days = range_nm, keep_days
        self.elev = elev                   # field elevation, ft (looked up on the first poll)
        self.lock = threading.RLock()
        self.planes = {}
        self.tracks = []                   # (id, start, end, kind, flat ints)
        self.next_id = 1
        self.epoch = f"{random.getrandbits(32):08x}"    # changes whenever ids start over
        self.tick = 0
        self.last_poll = 0.0               # last good answer (time.time())
        self.error = ""
        self._cos = max(0.05, math.cos(math.radians(lat)))
        self._retry_at = 0.0
        self._fails = 0
        self._dropped = 0
        self.path = os.path.join(DATA_DIR, f"{self.code}.jsonl")
        self._load()

    # ---- geometry ----------------------------------------------------------------------
    def xy(self, lat, lon):
        """nm east / north of the airport."""
        dlon = (lon - self.lon + 540) % 360 - 180
        return dlon * 60 * self._cos, (lat - self.lat) * 60

    def _low(self, p):
        return p[4] <= LOW_NM and p[3] - self.elev <= LOW_FT

    # ---- files -------------------------------------------------------------------------
    def _load(self):
        read = 0
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    read += 1
                    try:
                        start, end, kind, flat = json.loads(line)
                        if kind in ("a", "d") and len(flat) >= 6 and len(flat) % 3 == 0:
                            self._append(start, end, kind, flat)
                    except (ValueError, TypeError):
                        continue            # a half-written last line after a power cut
        except FileNotFoundError:
            return
        except OSError as e:
            log.warning(f"[airport_heatmap] couldn't read {self.path}: {e}")
            return
        self._trim()
        if len(self.tracks) != read:
            self._rewrite()
        log.info(f"[airport_heatmap] {self.code}: {len(self.tracks)} saved flights")

    def _append(self, start, end, kind, flat):
        self.tracks.append((self.next_id, int(start), int(end), kind, flat))
        self.next_id += 1

    def _trim(self):
        cutoff = time.time() - self.keep_days * 86400
        n = len(self.tracks)
        first = max(0, n - MAX_TRACKS)
        while first < n and self.tracks[first][2] < cutoff:
            first += 1
        if first:
            del self.tracks[:first]
            self._dropped += first

    def _rewrite(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                for _id, start, end, kind, flat in self.tracks:
                    f.write(json.dumps([start, end, kind, flat], separators=(",", ":")) + "\n")
            os.replace(self.path + ".tmp", self.path)
            self._dropped = 0
        except OSError as e:
            log.warning(f"[airport_heatmap] couldn't write {self.path}: {e}")

    def clear(self):
        with self.lock:
            self.tracks, self.planes = [], {}
            self.next_id = 1
            self.epoch = f"{random.getrandbits(32):08x}"
            self.tick += 1
            self._rewrite()

    # ---- polling -----------------------------------------------------------------------
    def poll(self):
        now = time.time()
        if now < self._retry_at:
            return
        try:
            if self.elev is None:
                self.elev = self._fetch_elevation()
            url = ADSB_FI_URL.format(lat=self.lat, lon=self.lon, dist=math.ceil(self.range_nm))
            r = requests.get(url, headers=HEADERS, timeout=8)
            if r.status_code == 429:
                # Another clock in the house asked in the same second (the limit is per address):
                # step out of its rhythm and ask again
                time.sleep(random.uniform(1.5, 4.5))
                r = requests.get(url, headers=HEADERS, timeout=8)
            r.raise_for_status()
            d = r.json()
            aircraft = d.get("ac") or d.get("aircraft") or []
        except Exception as e:
            self._fails += 1
            wait = 0 if self._fails == 1 else min(300, 15 * 2 ** min(self._fails - 2, 5))
            self._retry_at = now + wait
            if self._fails > 1:                 # a single miss isn't worth telling anyone
                self.error = f"{type(e).__name__}: {e}"[:160]
            log.log(logging.WARNING if self._fails == 3 else logging.DEBUG,
                    f"[airport_heatmap] no positions ({e}); next try in {wait} s")
            return
        self._fails, self.error, self.last_poll = 0, "", now
        self.ingest(aircraft, now)

    def _fetch_elevation(self):
        r = requests.get(ELEVATION_URL, params={"latitude": self.lat, "longitude": self.lon},
                         headers=HEADERS, timeout=8)
        r.raise_for_status()
        return round(float(r.json()["elevation"][0]) * 3.28084)

    def ingest(self, aircraft, now):
        """One poll's planes (ADSBexchange v2 dicts)."""
        done = []
        with self.lock:
            for ac in aircraft:
                try:
                    key, lat, lon = ac["hex"], float(ac["lat"]), float(ac["lon"])
                    t = now - float(ac.get("seen_pos") or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                if now - t > 30:
                    continue
                alt = ac.get("alt_baro", ac.get("alt_geom"))
                ground = alt == "ground"
                if ground:
                    alt = self.elev
                elif not isinstance(alt, (int, float)):
                    continue
                dist = math.hypot(*self.xy(lat, lon))
                known = self.planes.get(key)
                if known and t - known.pts[-1][0] > LOST_SECS:      # e.g. the computer slept
                    done.append(self._finish(self.planes.pop(key)))
                if dist > self.range_nm:
                    if key in self.planes:                          # out of the picture
                        done.append(self._finish(self.planes.pop(key)))
                    continue
                self._add(key, (t, lat, lon, max(alt, self.elev), dist), ground, done)
            for key in [k for k, pl in self.planes.items() if now - pl.pts[-1][0] > LOST_SECS]:
                done.append(self._finish(self.planes.pop(key)))
            for tr in done:
                if tr:
                    self._save(tr)
            self._trim()
            if self._dropped > 500:
                self._rewrite()
            self.tick += 1

    def _add(self, key, pt, ground, done):
        pl = self.planes.get(key)
        if pl is None:
            if ground and pt[4] > LOW_NM:
                return                                  # parked at another airfield
            pl = self.planes[key] = _Plane()
        elif pt[0] - pl.pts[-1][0] < 2:
            return                                      # the same position again
        if ground:
            if pl.kind == "d":
                done.append(self._finish(pl))
            elif pt[4] <= LOW_NM and pl.far >= MIN_OUT_NM:
                done.append(self._track("a", pl.pts + [pt]))
            # On the ground: whatever it does next starts here
            pl.pts, pl.kind, pl.far = [pt], None, 0.0
            return
        pl.pts.append(pt)
        pl.far = max(pl.far, pt[4])
        if len(pl.pts) > MAX_POINTS:
            del pl.pts[1]
        if pl.kind != "d":
            first = pl.pts[0]
            if self._low(first) and pt[3] - first[3] > 400 and pt[4] > first[4]:
                pl.kind = "d"
            else:
                pl.kind = "a" if self._inbound(pl.pts, pl.kind == "a") else None
                self._turned_round(pl, done)

    def _turned_round(self, pl, done):
        """Came in, was right down at the runway between two polls (or went around), and is
        climbing away again: the arrival is finished and a departure starts."""
        if pl.far < MIN_OUT_NM or pl.pts[-1][3] - self.elev > 6000:
            return
        i = min(range(len(pl.pts)), key=lambda k: pl.pts[k][3])
        low, last = pl.pts[i], pl.pts[-1]
        if low[4] <= 3 and low[3] - self.elev <= 1200 and last[3] - low[3] > 1000 and last[4] > low[4]:
            done.append(self._track("a", pl.pts[:i + 1]))
            pl.pts, pl.kind = pl.pts[i:], "d"
            pl.far = max(p[4] for p in pl.pts)

    def _inbound(self, pts, already):
        """Probably on its way in (only for drawing it live; it's saved once it has landed).
        It has to be heading more or less for the airport at a height that fits an approach;
        after that it stays "inbound" through the turns of the approach while the height fits."""
        last = pts[-1]
        agl, dist = last[3] - self.elev, last[4]
        if not 130 * (dist - 5) <= agl <= 3000 + 450 * dist:    # small planes far out and low; overflights
            return False
        if already:
            return True
        ref = next((p for p in reversed(pts) if last[0] - p[0] >= 60), None)
        if ref is None:
            return False
        (x0, y0), (x1, y1) = self.xy(ref[1], ref[2]), self.xy(last[1], last[2])
        flown = math.hypot(x1 - x0, y1 - y0)
        return flown > 2 and ref[4] - dist > 0.6 * flown and ref[3] - last[3] > -200

    def _finish(self, pl):
        """A plane that left our view: its track if it was one of ours, else None."""
        if pl.kind == "d":
            return self._track("d", pl.pts) if pl.far >= MIN_OUT_NM else None
        if pl.far >= MIN_OUT_NM and self._low(pl.pts[-1]):
            return self._track("a", pl.pts)
        return None

    def _track(self, kind, pts):
        """(start, end, kind, flat ints), thinned out."""
        idx = simplify([(*self.xy(p[1], p[2]), p[3]) for p in pts])
        if len(idx) < 2:
            return None
        flat = []
        for i in idx:
            flat += [round(pts[i][1] * 1e4), round(pts[i][2] * 1e4), round(pts[i][3] / 100)]
        return int(pts[0][0]), int(pts[-1][0]), kind, flat

    def _save(self, tr):
        self._append(*tr)
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(list(tr), separators=(",", ":")) + "\n")
        except OSError as e:
            log.warning(f"[airport_heatmap] couldn't save a flight: {e}")

    # ---- reading -----------------------------------------------------------------------
    def summary(self):
        with self.lock:
            arr = sum(1 for t in self.tracks if t[3] == "a")
            return {"arrivals": arr, "departures": len(self.tracks) - arr,
                    "since": min((t[1] for t in self.tracks), default=None),
                    "live": sum(1 for p in self.planes.values() if p.kind),
                    "epoch": self.epoch, "last_id": self.next_id - 1, "tick": self.tick}

    def tracks_since(self, after=0):
        with self.lock:
            i = len(self.tracks)
            while i and self.tracks[i - 1][0] > after:
                i -= 1
            return self.tracks[i:]

    def live(self):
        """Planes in the air for this airport: [key, kind, [t, lat, lon, alt ft, ...]]."""
        with self.lock:
            return [[k, p.kind, [v for q in p.pts for v in
                                 (round(q[0], 1), round(q[1], 4), round(q[2], 4), round(q[3]))]]
                    for k, p in self.planes.items() if p.kind and len(p.pts) > 1]
