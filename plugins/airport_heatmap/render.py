"""
The heatmap as a 64x32 LED picture, in plain Python (no numpy on the Pi).

Each flight's path is added into a small grid: colour by altitude (one scale for arrivals, one
for departures), weight by how many flights used that cell. The grid is then tone-mapped on a
log scale, so a handful of flights is already bright and thousands still show their structure.
Adding a flight costs a few hundred steps, so finished flights are added once and kept.

The desktop app draws the same thing in high resolution (desktop/panel/js/heatmap.js, which has
the same colours: change both).
"""

import math

from PIL import Image

W, H = 64, 32
NM_PER_MILE = 0.868976

# (feet above the airport, colour)
STOPS = {
    "a": ((0, (255, 120, 40)), (2500, (255, 50, 40)), (6000, (255, 30, 90)), (10000, (225, 40, 200)),
          (15000, (140, 50, 255)), (21000, (60, 80, 255)), (30000, (40, 200, 255))),
    "d": ((0, (255, 70, 40)), (2000, (255, 140, 30)), (5000, (255, 225, 50)), (9000, (120, 255, 50)),
          (15000, (30, 230, 90)), (22000, (20, 220, 200)), (30000, (40, 170, 255))),
}
_BAND_FT = 500


def _colour(kind, feet):
    stops = STOPS[kind]
    if feet <= stops[0][0]:
        return stops[0][1]
    for (a, ca), (b, cb) in zip(stops, stops[1:]):
        if feet <= b:
            f = (feet - a) / (b - a)
            return tuple(ca[i] + (cb[i] - ca[i]) * f for i in range(3))
    return stops[-1][1]


_LUT = {k: [_colour(k, i * _BAND_FT) for i in range(30000 // _BAND_FT + 1)] for k in STOPS}


def colour(kind, feet):
    lut = _LUT.get(kind) or _LUT["a"]
    return lut[max(0, min(len(lut) - 1, int(feet / _BAND_FT + 0.5)))]


class LedMap:
    """The accumulated grid for one airport and zoom."""

    def __init__(self, lat, lon, elev, range_mi):
        self.lat, self.lon, self.elev = lat, lon, elev or 0
        self.scale = W / 2 / (range_mi * NM_PER_MILE)          # pixels per nm
        self._cos = math.cos(math.radians(lat))
        self.acc = [0.0] * (W * H * 4)                         # r, g, b (weighted), weight
        self.added = 0

    def project(self, lat, lon):
        dlon = (lon - self.lon + 540) % 360 - 180
        return W / 2 + dlon * 60 * self._cos * self.scale, H / 2 - (lat - self.lat) * 60 * self.scale

    def add(self, kind, flat):
        """One flight: [lat, lon, alt, ...] in 1/10000 degree and hundreds of feet."""
        acc, prev = self.acc, None
        self.added += 1
        for i in range(0, len(flat), 3):
            x, y = self.project(flat[i] / 1e4, flat[i + 1] / 1e4)
            ft = flat[i + 2] * 100 - self.elev
            if prev:
                x0, y0, f0 = prev
                length = math.hypot(x - x0, y - y0)
                n = max(1, math.ceil(length / 0.7))
                for k in range(n):
                    f = (k + 0.5) / n
                    px, py = x0 + (x - x0) * f - 0.5, y0 + (y - y0) * f - 0.5
                    ix, iy = math.floor(px), math.floor(py)
                    if ix < 0 or iy < 0 or ix >= W - 1 or iy >= H - 1:
                        continue
                    fx, fy, w = px - ix, py - iy, length / n
                    r, g, b = colour(kind, f0 + (ft - f0) * f)
                    for dx, dy, q in ((0, 0, (1 - fx) * (1 - fy)), (1, 0, fx * (1 - fy)),
                                      (0, 1, (1 - fx) * fy), (1, 1, fx * fy)):
                        q *= w
                        p = ((iy + dy) * W + ix + dx) * 4
                        acc[p] += r * q
                        acc[p + 1] += g * q
                        acc[p + 2] += b * q
                        acc[p + 3] += q
            prev = (x, y, ft)

    def image(self):
        acc = self.acc
        weights = sorted(w for w in acc[3::4] if w > 0.2)
        ref = max(1.5, weights[int(len(weights) * 0.985)]) if weights else 1.5
        scale = 1 / math.log(1 + ref)
        # LEDs show faint light as grey mush, so the low end is pushed down once there's enough
        # traffic to make mush; with few flights the lone lines stay visible
        curve = max(1.0, min(2.1, 0.7 + 0.17 * math.log2(1 + ref)))
        out = bytearray(W * H * 3)
        for i in range(W * H):
            w = acc[i * 4 + 3]
            if w < 0.05:
                continue
            v = math.log(1 + w) * scale
            k = min(1.0, v) ** curve / w
            white = max(0.0, min(0.6, (v - 0.95) * 2))
            for c in range(3):
                q = acc[i * 4 + c] * k
                out[i * 3 + c] = min(255, int(q + (255 - q) * white))
        return Image.frombytes("RGB", (W, H), bytes(out))
