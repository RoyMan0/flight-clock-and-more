"""
A trip: up to eight flights ("legs") followed one after the other.

Stored in data/trip.json (the clock updates it as the trip goes along, so it isn't in
config.json). Only the current leg is tracked, starting LEAD_SECS before its departure.

A leg is over when it lands (seen on the ground after flying, or past its arrival time without
a signal), or, if it never got into the air, when the next leg is about to leave (missed
connection) or GIVE_UP_SECS after its arrival time. The trip is cleared after the last leg.

A leg more than two days away has only a flight number and a date; its times are filled in
once the sources list it (needs_times → set_times).

The idea is from c0wsaysmoo/plane-tracker-rgb-pi's multi-leg trips.
"""

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime

from utilities.paths import DATA_ROOT

log = logging.getLogger(__name__)

TRIP_FILE = os.path.join(DATA_ROOT, "data", "trip.json")
MAX_LEGS = 8
LEAD_SECS = 30 * 60             # start looking for a leg this long before it leaves
EARLY_SECS = 10 * 60            # in the air earlier than this = the previous flight with this number
NO_SIGNAL_LANDED_SECS = 10 * 60  # flew, silent, and this far past its arrival time: it has landed
UNKNOWN_ARRIVAL_SECS = 4 * 3600  # the same when the arrival time isn't known, after the last signal
GIVE_UP_SECS = 6 * 3600         # never seen in the air: stop waiting this long after its arrival time
LOOKUP_DAYS = 2                 # how far ahead the sources list departures
LOOKUP_RETRY_SECS = 3 * 3600
KEEP_AFTER_LAST_SECS = 3600     # leave a finished trip listed on the settings page for a while

WAITING, AIRBORNE, LANDED, MISSED = "waiting", "airborne", "landed", "missed"
_FIELDS = ("ident", "callsign", "fa_id", "origin", "destination", "sched_dep", "est_dep", "sched_arr", "est_arr",
           "dep_date", "dep_text")


class TripError(Exception):
    """Something to tell the user."""


def _day_start(date_iso: str) -> float:
    return datetime.fromisoformat(date_iso).timestamp()


class Trip:
    def __init__(self, path: str = TRIP_FILE, clock=time.time):
        self._path, self._clock = path, clock
        self._lock = threading.RLock()
        self._legs: list = []
        self._load()

    # ── storage ──────────────────────────────────────────────────────────────

    def _load(self):
        try:
            with open(self._path, encoding="utf-8") as f:
                self._legs = [leg for leg in json.load(f)["legs"] if leg.get("id") and leg.get("dep_date")]
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"[trip] Couldn't read the saved trip: {e}")

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"legs": self._legs}, f, indent=1)
            os.replace(tmp, self._path)
        except OSError as e:
            log.warning(f"[trip] Couldn't save the trip: {e}")

    # ── editing ──────────────────────────────────────────────────────────────

    def legs(self) -> list:
        with self._lock:
            return [dict(leg) for leg in self._legs]

    def __bool__(self):
        return bool(self._legs)

    def add(self, flight: dict) -> dict:
        """flight: one of flight_search.lookup()'s, or {"ident", "dep_date"} for a later date."""
        leg = {k: flight.get(k) for k in _FIELDS}
        leg["ident"] = (leg["ident"] or leg["callsign"] or "").upper()
        try:
            day = _day_start(leg["dep_date"])
        except (TypeError, ValueError):
            raise TripError("Pick the date the flight leaves.")
        for k in ("sched_dep", "est_dep", "sched_arr", "est_arr"):
            leg[k] = int(leg[k]) if isinstance(leg[k], (int, float)) else None
        if not leg["ident"]:
            raise TripError("Enter a flight number.")
        now = self._clock()
        if leg["sched_dep"] is None and day + 86400 < now:
            raise TripError("That date has passed.")
        with self._lock:
            self._drop_finished(now, right_away=True)
            if len(self._legs) >= MAX_LEGS:
                raise TripError(f"A trip can have up to {MAX_LEGS} flights.")
            if any(o["ident"] == leg["ident"] and o["dep_date"] == leg["dep_date"]
                   and (o["sched_dep"] is None or leg["sched_dep"] is None or o["sched_dep"] == leg["sched_dep"])
                   for o in self._legs):
                raise TripError("That flight is already in the trip.")
            leg.update(id=uuid.uuid4().hex[:8], status=WAITING, last_seen=None, ended_at=None, tried_at=None)
            self._legs.append(leg)
            self._sort()
            self._save()
            return dict(leg)

    def remove(self, leg_id: str) -> bool:
        with self._lock:
            kept = [leg for leg in self._legs if leg["id"] != leg_id]
            changed = len(kept) != len(self._legs)
            if changed:
                self._legs = kept
                self._save()
            return changed

    def clear(self):
        with self._lock:
            self._legs = []
            self._save()

    @staticmethod
    def _starts(leg) -> float:
        """When a leg leaves; with only a date, the end of that day so it sorts after timed legs."""
        return leg["sched_dep"] or _day_start(leg["dep_date"]) + 86399

    def _sort(self):
        self._legs.sort(key=self._starts)

    # ── progress ─────────────────────────────────────────────────────────────

    def _get(self, leg_id):
        return next((leg for leg in self._legs if leg["id"] == leg_id), None)

    def note_airborne(self, leg_id: str, est_arr=None):
        with self._lock:
            leg, now = self._get(leg_id), self._clock()
            if leg is None:
                return
            first = leg["status"] != AIRBORNE
            # The file only needs a rough "last seen": every 10 minutes is enough (SD card wear)
            due = first or now - (leg.get("saved_seen") or 0) >= 600
            leg["status"], leg["last_seen"] = AIRBORNE, now
            if est_arr:
                leg["est_arr"] = int(est_arr)
            if due:
                leg["saved_seen"] = now
                self._save()

    def note_landed(self, leg_id: str):
        with self._lock:
            leg = self._get(leg_id)
            if leg is not None:
                self._end(leg, LANDED)

    def _end(self, leg, status):
        leg["status"], leg["ended_at"] = status, self._clock()
        log.info(f"[trip] {leg['callsign'] or leg['ident']} {leg['origin'] or '?'}→{leg['destination'] or '?'}: {status}")
        self._save()

    def _is_over(self, leg, following, now):
        """LANDED / MISSED if this leg is finished, else None."""
        arrives = leg["est_arr"] or leg["sched_arr"]
        if leg["status"] == AIRBORNE:
            seen = leg["last_seen"] or 0
            silent = now - seen >= NO_SIGNAL_LANDED_SECS
            if arrives:
                return LANDED if silent and now >= arrives + NO_SIGNAL_LANDED_SECS else None
            return LANDED if now - seen >= UNKNOWN_ARRIVAL_SECS else None
        if following is not None and following["sched_dep"] and now >= following["sched_dep"] - LEAD_SECS:
            return MISSED
        if leg["sched_dep"]:
            return MISSED if now >= (arrives or leg["sched_dep"]) + GIVE_UP_SECS else None
        return MISSED if now >= _day_start(leg["dep_date"]) + 2 * 86400 else None

    def _drop_finished(self, now, right_away=False):
        done = [leg for leg in self._legs if leg["status"] in (LANDED, MISSED)]
        if self._legs and len(done) == len(self._legs) and (
                right_away or now >= max(leg["ended_at"] or 0 for leg in done) + KEEP_AFTER_LAST_SECS):
            log.info("[trip] Finished")
            self._legs = []
            self._save()

    def current(self):
        """Move past finished legs and return a copy of the one being followed (or None)."""
        with self._lock:
            now = self._clock()
            for i, leg in enumerate(self._legs):
                if leg["status"] in (LANDED, MISSED):
                    continue
                following = self._legs[i + 1] if i + 1 < len(self._legs) else None
                over = self._is_over(leg, following, now)
                if over is None:
                    return dict(leg)
                self._end(leg, over)
            self._drop_finished(now)
            return None

    def is_due(self, leg) -> bool:
        """Time to look for this leg in the air?"""
        if leg["status"] == AIRBORNE:
            return True
        if not leg["callsign"]:
            return False
        starts = leg["sched_dep"] or _day_start(leg["dep_date"])
        return self._clock() >= starts - LEAD_SECS

    def too_early(self, leg) -> bool:
        """In the air already? Then it's still the previous flight with this number."""
        return bool(leg["status"] == WAITING and leg["sched_dep"] and self._clock() < leg["sched_dep"] - EARLY_SECS)

    def position(self, leg_id: str) -> tuple:
        """(leg number, number of legs)"""
        with self._lock:
            ids = [leg["id"] for leg in self._legs]
            return (ids.index(leg_id) + 1 if leg_id in ids else 0), len(ids)

    # ── times for legs added by date ─────────────────────────────────────────

    def needs_times(self):
        """The next leg that has only a date and is close enough to look up, or None."""
        with self._lock:
            now = self._clock()
            for leg in self._legs:
                if leg["status"] == WAITING and leg["sched_dep"] is None \
                        and now >= _day_start(leg["dep_date"]) - (LOOKUP_DAYS - 1) * 86400 \
                        and now - (leg.get("tried_at") or 0) >= LOOKUP_RETRY_SECS:
                    leg["tried_at"] = now
                    self._save()
                    return dict(leg)
            return None

    def taken(self) -> set:
        with self._lock:
            return {leg["sched_dep"] for leg in self._legs if leg["sched_dep"]}

    def set_times(self, leg_id: str, flight: dict):
        with self._lock:
            leg = self._get(leg_id)
            if leg is None:
                return
            leg.update({k: flight.get(k) for k in _FIELDS if k not in ("ident", "dep_date")})
            self._sort()
            self._save()


def date_text(date_iso: str) -> str:
    d = datetime.fromisoformat(date_iso)
    return f"{d.strftime('%a %b')} {d.day}"


_trip = None
_trip_lock = threading.Lock()


def get_trip() -> Trip:
    global _trip
    with _trip_lock:
        if _trip is None:
            _trip = Trip()
        return _trip
