"""
SetupQRPlugin — draws the WiFi setup QR code on the 64×32 LED matrix.

Layout (version 3 QR, border=0 → 29×29px):
  cols 0–28  : QR code, top-left at (0, 1) — 1px top margin, 2px bottom margin
  cols 31–63 : text panel (2px gap after QR)
    row  5   : "Join"
    row 11   : "WIFI"
    row 13   : divider line
    row 20   : SSID value
    row 26   : "PW:" label
    row 32   : password value
"""

import logging
import os
import time

from plugins.base_plugin import BasePlugin

log = logging.getLogger(__name__)

_FONTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "fonts"))
_TINY_FONT  = os.path.join(_FONTS_DIR, "tom-thumb.bdf")    # 4×6 — narrowest
_SMALL_FONT = os.path.join(_FONTS_DIR, "4x6.bdf")          # 4×6 — next up

# Colors
_WHITE  = (255, 255, 255)
_YELLOW = (254, 167, 39)
_CYAN   = (40,  200, 230)
_GREY   = (160, 160, 160)
_BLACK  = (0,   0,   0)

# QR placement — version 3, border=0 → 29×29 modules
_QR_X = 0
_QR_Y = 1   # 1px top margin; QR occupies rows 1–29, 2px blank at bottom

# Text panel: 29px QR + 0px gap (gives 35px panel, needed for header)
_TEXT_X = 29


class SetupQRPlugin(BasePlugin):
    PLUGIN_ID = "setup_qr"

    def __init__(self, display_manager, config: dict, secrets: dict):
        super().__init__(display_manager, config, secrets)

        from core.setup_mode import HOTSPOT_SSID, HOTSPOT_PASSWORD, HOTSPOT_IP, generate_wifi_qr_matrix
        self._ssid     = HOTSPOT_SSID
        self._password = HOTSPOT_PASSWORD
        self._ip       = HOTSPOT_IP

        self._qr_matrix: list[list[bool]] | None = generate_wifi_qr_matrix(
            self._ssid, self._password
        )

        self._message: tuple[str, ...] = ()     # shown instead of the QR code

        # Scroll state for fallback text mode
        self._scroll_x   = _TEXT_X
        self._last_scroll = time.monotonic()

        # Try to load graphics helpers (not available in pure software mode
        # without the rgbmatrix C extension, but they degrade gracefully)
        self._graphics = None
        self._font_tiny  = None
        self._font_small = None
        try:
            from rgbmatrix import graphics
            self._graphics = graphics
            self._font_tiny = graphics.Font()
            self._font_tiny.LoadFont(_TINY_FONT)
            self._font_small = graphics.Font()
            self._font_small.LoadFont(_SMALL_FONT)
        except Exception:
            pass  # software mode — text drawing skipped

    # ------------------------------------------------------------------

    def show_message(self, *lines: str):
        """Up to three short lines instead of the QR code, which is only shown while the
        hotspot is really up."""
        self._message = lines

    def show_qr(self):
        self._message = ()

    def draw(self) -> bool:
        canvas = self.display_manager.canvas
        canvas.Clear()

        message = self._message
        if message:
            self._draw_message(canvas, message)
            return True
        if self._qr_matrix:
            self._draw_qr(canvas)
        self._draw_text(canvas)
        return True

    def update(self):
        pass

    def has_content(self) -> bool:
        return True

    def is_cycle_complete(self) -> bool:
        return False  # show indefinitely

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _draw_message(self, canvas, lines):
        if self._graphics is None:
            return
        g = self._graphics
        y = 19 - 4 * (len(lines) - 1)
        for i, line in enumerate(lines):
            x = max(0, (64 - 4 * len(line)) // 2)
            g.DrawText(canvas, self._font_small, x, y + 8 * i, g.Color(*(_WHITE if i else _YELLOW)), line)

    def _draw_qr(self, canvas):
        """Write QR pixels directly via SetPixel."""
        matrix = self._qr_matrix
        rows = len(matrix)
        cols = len(matrix[0]) if rows else 0
        for row_idx in range(rows):
            for col_idx in range(cols):
                x = _QR_X + col_idx
                y = _QR_Y + row_idx
                if x >= 64 or y >= 32:
                    continue
                if matrix[row_idx][col_idx]:
                    canvas.SetPixel(x, y, *_WHITE)
                else:
                    canvas.SetPixel(x, y, *_BLACK)

    def _draw_text(self, canvas):
        if self._graphics is None:
            return

        g = self._graphics
        tiny = self._font_tiny

        def _color(rgb):
            return g.Color(*rgb)

        # Render "Join" and "WIFI" separately with a 3px gap so we control
        # the word spacing (the font's space char is ~5px, too wide).
        # "Join"=16px + 3px + "WIFI"=16px = 35px, fits the 35px panel.
        g.DrawText(canvas, tiny, _TEXT_X,      6, _color(_YELLOW), "Join")
        g.DrawText(canvas, tiny, _TEXT_X + 19, 6, _color(_YELLOW), "WIFI")

        # Divider immediately below text (0px gap)
        for x in range(_TEXT_X, 64):
            canvas.SetPixel(x, 7, *_GREY)

        # SSID label + value
        g.DrawText(canvas, tiny, _TEXT_X, 13, _color(_GREY), "SSID:")
        g.DrawText(canvas, tiny, _TEXT_X, 19, _color(_CYAN), self._ssid)

        # Password label + value
        g.DrawText(canvas, tiny, _TEXT_X, 25, _color(_GREY), "PW:")
        g.DrawText(canvas, tiny, _TEXT_X, 31, _color(_CYAN), self._password)
