"""
AirportHeatmapPlugin: every arrival and departure of one airport, added up into a glowing map.

  recorder.py  polls the planes around the airport (adsb.fi, free, no key) and saves each
               finished arrival / departure
  render.py    the 64x32 picture
  desktop      desktop/panel/js/heatmap.js draws it in high resolution from describe() and
               GET /api/airport_heatmap/tracks

It records whenever the module is on, not just while it's on screen. The picture is prepared
in update() (background thread); draw() only pushes finished images.
"""

import logging
import math
import threading
import time

from PIL import Image

from plugins.airport_heatmap.recorder import Recorder, clean_code
from plugins.airport_heatmap.render import NM_PER_MILE, H, W, LedMap
from plugins.base_plugin import BasePlugin
from plugins.transit.render import _FONT, _bdf_draw, push_pil_to_canvas

log = logging.getLogger(__name__)

POLL_SECS = 10
STAGES = 25                           # pictures in the build-up shown when the module comes up
DRAWS_PER_STAGE = 2                   # at 10 fps: a 5 second build-up
REBUILD_SECS = 6 * 3600               # start the picture over now and then, so old flights drop out


class AirportHeatmapPlugin(BasePlugin):
    PLUGIN_ID = "airport_heatmap"

    def __init__(self, display_manager, config: dict, secrets: dict):
        super().__init__(display_manager, config, secrets)
        self._lock = threading.Lock()
        self._rec = None
        self._map = None                  # LedMap
        self._map_key = None
        self._map_at = 0.0
        self._map_last = 0                # id of the last flight added to the map
        self._stages = []
        self._img = None                  # the finished flights
        self._replay = None               # draw() counter during the build-up
        self._drawn = None

    # ---- settings ------------------------------------------------------------------------
    @property
    def update_interval(self) -> float:
        return POLL_SECS

    def _airport(self):
        """(code, name, lat, lon) from the settings, or None. The config page stores the
        position with the code; a code typed into config.json is looked up."""
        code = clean_code(self.config.get("airport"))
        if not code:
            return None
        try:
            lat, lon = float(self.config["lat"]), float(self.config["lon"])
            return code, str(self.config.get("name") or code), lat, lon
        except (KeyError, TypeError, ValueError):
            from utilities.airports import get_airport
            a = get_airport(code)
            return (code, a["name"], a["lat"], a["lon"]) if a else None

    @property
    def range_mi(self):
        try:
            return max(20, min(150, int(self.config.get("range_mi") or 60)))
        except (TypeError, ValueError):
            return 60

    @property
    def keep_days(self):
        try:
            return max(1, min(90, int(self.config.get("keep_days") or 7)))
        except (TypeError, ValueError):
            return 7

    # ---- data ----------------------------------------------------------------------------
    def _recorder(self):
        airport = self._airport()
        rec = self._rec
        if airport is None:
            self._rec = None
            return None
        code, _name, lat, lon = airport
        # Out to the corners of the picture, which is twice as wide as it's high
        range_nm = min(250, self.range_mi * math.hypot(1, 0.5) * NM_PER_MILE + 2)
        if rec is None or rec.code != code or (rec.lat, rec.lon) != (lat, lon):
            rec = Recorder(code, lat, lon, range_nm, self.keep_days)
            self._rec = rec
        rec.range_nm, rec.keep_days = range_nm, self.keep_days
        return rec

    def update(self):
        rec = self._recorder()
        if rec is None:
            return
        rec.poll()
        self._update_picture(rec)

    def _update_picture(self, rec):
        key = (rec.epoch, self.range_mi, rec.elev)
        if key != self._map_key or time.monotonic() - self._map_at > REBUILD_SECS:
            new = LedMap(rec.lat, rec.lon, rec.elev, self.range_mi)
            tracks = rec.tracks_since(0)
            every, stages = max(1, math.ceil(len(tracks) / STAGES)), []
            for i, (_id, _start, _end, kind, flat) in enumerate(tracks, 1):
                new.add(kind, flat)
                if i % every == 0:
                    stages.append(new.image())
                if i % 10 == 0:
                    time.sleep(0.002)          # leave the display thread room on a Pi
            with self._lock:
                self._map, self._map_key, self._map_at = new, key, time.monotonic()
                self._stages, self._img = stages, new.image()
                self._map_last = tracks[-1][0] if tracks else 0
            return
        fresh = rec.tracks_since(self._map_last)
        if fresh:
            for _id, _start, _end, kind, flat in fresh:
                self._map.add(kind, flat)
            img = self._map.image()
            with self._lock:
                self._img, self._map_last = img, fresh[-1][0]

    def tracks(self, epoch="", since=0):
        """For the web API: the flights the panel page doesn't have yet, and the live ones."""
        rec = self._rec
        if rec is None:
            return {"epoch": "", "tick": 0, "now": time.time(), "elev": 0, "first": 0, "tracks": [], "live": []}
        with rec.lock:
            rows = rec.tracks_since(since if epoch == rec.epoch else 0)
            return {"epoch": rec.epoch, "tick": rec.tick, "now": time.time(), "elev": rec.elev or 0,
                    "first": rec.tracks[0][0] if rec.tracks else 0,
                    "tracks": [list(t) for t in rows], "live": rec.live()}

    def status(self):
        rec = self._rec
        if rec is None:
            return {"ok": False}
        return {"ok": True, "airport": rec.code, "error": rec.error,
                "age": round(time.time() - rec.last_poll) if rec.last_poll else None, **rec.summary()}

    def clear(self):
        if self._rec:
            self._rec.clear()
            self._update_picture(self._rec)

    def describe(self):
        airport, rec = self._airport(), self._rec
        if airport is None:
            return None
        code, name, lat, lon = airport
        s = rec.summary() if rec and rec.code == code else {}
        return {"code": code, "name": name, "lat": lat, "lon": lon, "range_mi": self.range_mi,
                "arrivals": s.get("arrivals", 0), "departures": s.get("departures", 0),
                "live": s.get("live", 0), "since": s.get("since"),
                "epoch": s.get("epoch", ""), "tick": s.get("tick", 0),
                "replay": bool(self.config.get("replay", True)),
                "show_labels": bool(self.config.get("show_labels", True))}

    # ---- display -------------------------------------------------------------------------
    def has_content(self) -> bool:
        return bool(clean_code(self.config.get("airport")))

    def reset(self):
        self._drawn = None
        self._replay = 0 if self.config.get("replay", True) and len(self._stages) > 4 else None

    def prepare_sample(self):
        """For the style browser's picture: the finished map, not the build-up."""
        self._drawn = self._replay = None

    def draw(self) -> bool:
        rec = self._rec
        with self._lock:
            img, stages, led = self._img, self._stages, self._map
        if self._replay is not None:
            i = self._replay // DRAWS_PER_STAGE
            self._replay += 1
            if i < len(stages):
                self._push(stages[i], ("stage", i))
                return True
            self._replay = None
        if rec is None or img is None or led is None:
            return self._waiting()
        # The planes in the air now, as bright dots
        dots = []
        for _key, _kind, f in rec.live():
            x, y = led.project(f[-3], f[-2])
            if 0 <= x < W and 0 <= y < H:
                dots.append((int(x), int(y)))
        key = (id(img), tuple(sorted(dots)))
        if key != self._drawn:
            frame = img.copy()
            for x, y in dots:
                frame.putpixel((x, y), (255, 255, 255))
            if self.config.get("show_labels", True):
                self._label(frame, rec.code)
            self._push(frame, key)
        return True

    def _waiting(self):
        code = clean_code(self.config.get("airport"))
        if not code:
            return False
        frame = Image.new("RGB", (W, H))
        self._label(frame, code)
        self._push(frame, ("waiting", code))
        return True

    def _label(self, frame, code):
        """The airport's code in the bottom left corner, with a dark edge so it reads over lines."""
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            _bdf_draw(frame, 1 + dx, H - 6 + dy, code, _FONT, (0, 0, 0))
        _bdf_draw(frame, 1, H - 6, code, _FONT, (150, 150, 150))

    def _push(self, img, key):
        if key == self._drawn:
            return
        self._drawn = key
        push_pil_to_canvas(img, self.display_manager)
