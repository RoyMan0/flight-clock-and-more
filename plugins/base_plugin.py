"""
BasePlugin — abstract interface that every plugin must implement.

Lifecycle:
  1. __init__()  — called once at startup; do NOT make network calls here
  2. update()    — called in a background thread at update_interval; fetch data
  3. draw()      — called every frame (~10fps) when this plugin is active
  4. reset()     — called each time this plugin becomes the active display

Live priority (see core/plugin_manager.py):
  plugin_manager checks has_live_priority() AND has_live_content() each frame
  (flight tracker first, then plugin_order). live_priority_mode() decides how a
  live plugin interrupts:
    "takeover"    preempts the rotation for as long as both stay True. For a
                  one-off alert, clear has_live_content() after one pass.
    "interleave"  is shown between every normal module while live.
  on_priority_view(True) is called before reset() when shown as a priority.

Describe (Mac app flip-board / e-ink screens):
  describe() returns a JSON-safe dict of what the plugin shows right now
  (data, page and view — not pixels or scroll offsets). Only the web API
  calls it (GET /api/display/model); the draw loop never does. Return None
  and the Mac app restyles the 64x32 pixels instead.

Cycling:
  is_cycle_complete() returning True signals the manager to advance to the
  next plugin even if display_duration hasn't expired yet.
"""

from abc import ABC, abstractmethod


class BasePlugin(ABC):
    PLUGIN_ID = "base"

    def __init__(self, display_manager, config: dict, secrets: dict):
        self.display_manager = display_manager
        self.config = dict(config)
        self.secrets = dict(secrets)

    # ------------------------------------------------------------------
    # Required
    # ------------------------------------------------------------------

    @abstractmethod
    def draw(self) -> bool:
        """
        Render one frame to display_manager.canvas.
        Return True if content was drawn, False if nothing to show.
        """

    # ------------------------------------------------------------------
    # Optional overrides
    # ------------------------------------------------------------------

    def update(self):
        """Fetch / refresh external data. Called in background thread."""

    def reset(self):
        """Called when this plugin becomes the active display."""

    def on_config_change(self, new_config: dict):
        """Called by ConfigManager when web UI saves new settings."""
        self.config = dict(new_config)

    # ------------------------------------------------------------------
    # Priority
    # ------------------------------------------------------------------

    def has_live_priority(self) -> bool:
        """
        True if this plugin CAN interrupt the normal rotation.
        Evaluated every frame; only preempts when has_live_content() is also True.
        """
        return False

    def has_live_content(self) -> bool:
        """True if there is actually live content to display right now."""
        return False

    def live_priority_mode(self) -> str:
        """"takeover" (preempt while live) or "interleave" (between modules)."""
        return "takeover"

    def on_priority_view(self, active: bool):
        """Called before reset(): True when shown as a live priority, False
        for a normal rotation turn. Override to show a priority-only view."""

    # ------------------------------------------------------------------
    # Describe (for high-res renderers)
    # ------------------------------------------------------------------

    def describe(self):
        """What is on screen now, as a JSON-safe dict, or None (pixel fallback).
        Called from the web thread: read shared state under the plugin's lock
        and return copies."""
        return None

    # ------------------------------------------------------------------
    # Cycling control
    # ------------------------------------------------------------------

    def has_content(self) -> bool:
        """
        True if this plugin has anything to show right now.
        Return False to skip this plugin in the rotation (no screen switch).
        """
        return True

    def is_cycle_complete(self) -> bool:
        """
        True when this plugin has shown all its content for this rotation pass.
        The manager will advance to the next plugin when this returns True,
        regardless of display_duration.
        """
        return False

    @property
    def display_duration(self) -> float:
        """Seconds to show this plugin before advancing (if cycle not complete)."""
        return float(self.config.get("display_duration", 30))

    @property
    def update_interval(self) -> float:
        """How often (seconds) to call update() in the background thread."""
        return float(self.config.get("update_interval", 60))

    @property
    def enabled(self) -> bool:
        # Off until the user turns it on: a module that arrives with an update isn't in the
        # saved config yet, and must not start by itself.
        return bool(self.config.get("enabled", False))
