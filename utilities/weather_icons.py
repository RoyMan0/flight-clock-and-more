"""
The 10×10 weather icons (icons/<code>.png), still or animated: shared by the clock's
forecast row (scenes/daysforecast.py) and the snow report (plugins/snow_report/render.py).
The animation itself is utilities/icon_anim.py.
"""

import logging
import os
import time
from datetime import datetime, timezone

from PIL import Image

from utilities import icon_anim
from utilities.paths import APP_ROOT

ICON_SIZE = 10
_images: dict = {}        # code -> RGB image or None
_anims: dict = {}         # code -> (day it was prepared, anim or None): the moon changes daily


def load(code):
    """The still icon as an RGB image, or None if there's no such icon."""
    code = str(code)
    if code not in _images:
        try:
            img = Image.open(os.path.join(APP_ROOT, "icons", f"{code}.png"))
            try:
                resample = Image.Resampling.LANCZOS
            except AttributeError:
                resample = Image.ANTIALIAS
            img.thumbnail((ICON_SIZE, ICON_SIZE), resample)
            _images[code] = img.convert("RGB")
        except OSError:
            _images[code] = None
    return _images[code]


def has_night(code) -> bool:
    return os.path.exists(os.path.join(APP_ROOT, "icons", f"{code}1.png"))


def choose(code, night: bool) -> str:
    """The icon to show for a weather code: its night (moon) version after dark, if there is one."""
    return f"{code}1" if night and has_night(code) else str(code)


def is_dark_today(sunset, now=None) -> bool:
    """True from today's sunset until midnight. `sunset` is an aware datetime or None."""
    if sunset is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now >= sunset and now.astimezone().date() == sunset.astimezone().date()


def _anim(code):
    code = str(code)
    today = int(time.time() // 86400)
    hit = _anims.get(code)
    if hit is None or hit[0] != today:
        anim, img = None, load(code)
        if img is not None:
            try:
                import config as cfg
                south = float(cfg.LOCATION_HOME[0]) < 0
            except Exception:
                south = False
            try:
                anim = icon_anim.prepare(code, img, south=south)
            except Exception:
                logging.exception(f"[WeatherIcons] can't animate {code}")
        hit = _anims[code] = (today, anim)
    return hit[1]


def pixels(code, t: float):
    """(x, y, r, g, b) for the icon at time t; x can reach a few columns either side of the
    icon's own ten (a swaying cloud). Black pixels are included, so nothing leaves a trail."""
    anim = _anim(code)
    if anim is not None:
        yield from icon_anim.frame(code, anim, t)
        return
    img = load(code)
    if img is None:
        return
    px = img.load()
    for y in range(img.height):
        for x in range(img.width):
            yield (x, y) + px[x, y]


def paste(img, code, x0: int, y0: int, t=None, x_min: int = 0, x_max: int = 63):
    """Draw an icon into a PIL image: still when t is None, else its frame at time t, kept
    within columns x_min..x_max."""
    if t is None:
        icon = load(code)
        if icon is not None:
            img.paste(icon, (x0, y0))
        return
    out = img.load()
    for x, y, r, g, b in pixels(code, t):
        if x_min <= x0 + x <= x_max and 0 <= y0 + y < img.height:
            out[x0 + x, y0 + y] = (r, g, b)
