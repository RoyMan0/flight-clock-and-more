"""
Setup blueprint — served only during first-boot WiFi setup mode.
Handles the full configuration wizard at /setup.
"""

import subprocess
import threading
import time
import os
import sys

from flask import Blueprint, current_app, jsonify, redirect, render_template, request

from utilities.paths import DESKTOP
from core.setup_mode import HOTSPOT_IP

import logging
log = logging.getLogger(__name__)



# Modules offered in the first-boot wizard: (id, label, what it needs).
# Ones that need more setup can be switched on now — they're skipped in the
# rotation until they're configured on the Config page. Keep in step with
# window.PLUGIN_NAMES in base.html when adding a module.
KNOWN_PLUGINS = [
    ("clock_weather",           "Clock & Weather",         "Always on"),
    ("flight_tracker",          "Overhead Flights",        "Planes passing overhead (interrupts the rotation)"),
    ("specific_flight_tracker", "Specific Flight Tracker", "Follow flights you name on the Config page (AirLabs key)"),
    ("stock_ticker",            "Stock Ticker",            "Add symbols on the Config page"),
    ("sports",                  "Sports Scores",           "Pick leagues/teams on the Config page"),
    ("world_daylight",          "World Daylight Map",      "Ready to go"),
    ("ap_news",                 "Breaking News",           "Ready to go"),
    ("snow_report",             "Snow Report",             "Pick ski resorts on the Config page"),
    ("event_countdown",         "Event Countdown",         "Set the event on the Config page"),
    ("transit",                 "Transit Arrivals/Departures", "Choose stops on the Config page"),
    ("world_clock",             "World Clock",             "Pick cities on the Config page"),
    ("now_playing",             "Now Playing",             "Connect Spotify, your Mac or Last.fm on the Config page"),
    ("system_stats",            "System Stats",            "Shows this Pi right away; add more machines later"),
    ("ai_usage",                "AI Usage",                "Sign in on the Config page"),
    ("calendar",                "Calendar",                "Add a calendar link on the Config page"),
    ("airport_heatmap",         "Airport Heatmap",         "Pick an airport on the Config page"),
    ("maze",                    "Maze",                    "Ready to go — also playable from the Display tab"),
]

def _get_timezones() -> list[str]:
    """Return sorted list of IANA timezone names."""
    try:
        from zoneinfo import available_timezones
        return sorted(available_timezones())
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["timedatectl", "list-timezones"],
            capture_output=True, text=True, timeout=10,
        )
        zones = [z.strip() for z in result.stdout.splitlines() if z.strip()]
        if zones:
            return sorted(zones)
    except Exception:
        pass
    return sorted([
        "UTC",
        "America/Anchorage","America/Chicago","America/Denver","America/Los_Angeles",
        "America/New_York","America/Phoenix","America/Honolulu","America/Toronto",
        "America/Vancouver","America/Mexico_City","America/Sao_Paulo",
        "Europe/London","Europe/Paris","Europe/Berlin","Europe/Madrid","Europe/Rome",
        "Europe/Moscow","Europe/Istanbul","Asia/Dubai","Asia/Kolkata","Asia/Singapore",
        "Asia/Shanghai","Asia/Tokyo","Asia/Seoul","Australia/Sydney","Australia/Perth",
        "Pacific/Auckland","Pacific/Honolulu","Africa/Cairo","Africa/Johannesburg",
    ])


def _get_current_timezone() -> str:
    try:
        result = subprocess.run(
            ["timedatectl", "show", "--property=Timezone", "--value"],
            capture_output=True, text=True, timeout=5,
        )
        tz = result.stdout.strip()
        if tz:
            return tz
    except Exception:
        pass
    return ""

setup_bp = Blueprint("setup", __name__)

# Written by setup_mode.run_setup_mode() so the wizard can signal "done"
_stop_event: threading.Event | None = None


def set_stop_event(event: threading.Event):
    global _stop_event
    _stop_event = event


# The hotspot's setup_mode.SetupSession on the Pi; None in the desktop app and --no-hardware
_session = None


def set_session(session):
    global _session
    _session = session


@setup_bp.before_request
def _note_activity():
    # Keeps the hotspot up while someone is using the wizard (the page also pings)
    if _session and request.path.startswith("/setup"):
        _session.touch()


@setup_bp.get("/setup/ping")
def setup_ping():
    return jsonify({"ok": True})


BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _cfg():
    return current_app.cfg


# ------------------------------------------------------------------
# Captive-portal intercept URLs
# Phones hit these to detect captive portals; we redirect to /setup.
# ------------------------------------------------------------------
_CAPTIVE_PATHS = [
    "/generate_204",
    "/hotspot-detect.html",
    "/ncsi.txt",
    "/connecttest.txt",
    "/redirect",
    "/success.txt",
    "/canonical.html",
]

for _path in _CAPTIVE_PATHS:
    def _make_redirect(p=_path):
        def _view():
            return redirect("/setup", code=302)
        _view.__name__ = f"captive_{p.strip('/').replace('.', '_').replace('-', '_')}"
        return _view
    setup_bp.add_url_rule(_path, view_func=_make_redirect())


# ------------------------------------------------------------------
# Main wizard page
# ------------------------------------------------------------------

@setup_bp.get("/")
def root():
    return redirect("/setup")


def _short_hostname() -> str:
    import socket
    return socket.gethostname().split(".")[0]


@setup_bp.get("/setup")
def setup_page():
    cfg = _cfg()
    location = cfg.get("location") or {}
    plugins_cfg = cfg.get("plugins") or {}
    plugin_order = cfg.get("plugin_order") or []
    secrets = cfg.get_all_secrets_masked() if hasattr(cfg, "get_all_secrets_masked") else {}

    # Build plugin list for the wizard
    # Snow Report is left out — it's hidden everywhere until it's fixed.
    plugin_list = []
    for pid, label, note in KNOWN_PLUGINS:
        pcfg = plugins_cfg.get(pid, {})
        plugin_list.append({
            "id":       pid,
            "label":    label,
            "note":     note,
            "enabled":  pcfg.get("enabled", False),
            "duration": pcfg.get("display_duration", 30),
        })

    ft_cfg = plugins_cfg.get("flight_tracker", {})
    flights_cfg = cfg.get("flights") or {}

    # Timezone
    sys_tz = _get_current_timezone() or location.get("timezone", "America/New_York")

    return render_template(
        "setup.html",
        location=location,
        secrets=secrets,
        plugins=plugin_list,
        plugin_order=plugin_order,
        ft_min_altitude=ft_cfg.get("min_altitude", 8000),
        flights_email=flights_cfg.get("email", ""),
        timezones=_get_timezones(),
        current_timezone=sys_tz,
        hotspot_ip=HOTSPOT_IP,
        pi_hostname=_short_hostname(),
    )


# ------------------------------------------------------------------
# WiFi
# ------------------------------------------------------------------

@setup_bp.get("/setup/networks")
def setup_networks():
    if _session:
        # Scanning can knock phones off the hotspot, so show the list from before it started
        if request.args.get("rescan") or not _session.networks:
            from core.setup_mode import scan_networks
            _session.networks = scan_networks() or _session.networks
        return jsonify({"ok": True, "networks": _session.networks, "current": ""})
    try:
        subprocess.run(["sudo", "nmcli", "dev", "wifi", "rescan"],
                       capture_output=True, timeout=8)
        result = subprocess.run(
            ["sudo", "nmcli", "-e", "yes", "-t", "-f",
             "SSID,SIGNAL,SECURITY", "dev", "wifi", "list"],
            capture_output=True, text=True, timeout=10,
        )
        active = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
            capture_output=True, text=True, timeout=5,
        )
        current_ssid = ""
        for line in active.stdout.splitlines():
            if line.startswith("yes:"):
                current_ssid = line[4:].replace("\\:", ":")
                break
        networks = []
        seen = set()
        for line in result.stdout.splitlines():
            parts = line.rsplit(":", 2)
            if len(parts) == 3:
                ssid, signal, security = parts[0].replace("\\:", ":"), parts[1], parts[2]
            elif len(parts) == 2:
                ssid, signal, security = parts[0].replace("\\:", ":"), parts[1], ""
            else:
                continue
            if not ssid or ssid in seen:
                continue
            seen.add(ssid)
            try:
                sig_int = int(signal)
            except ValueError:
                sig_int = 0
            networks.append({
                "ssid": ssid, "signal": sig_int,
                "security": security, "current": ssid == current_ssid,
            })
        networks.sort(key=lambda x: x["signal"], reverse=True)
        return jsonify({"ok": True, "networks": networks, "current": current_ssid})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "networks": [], "current": ""}), 500


@setup_bp.post("/setup/connect")
def setup_connect():
    data = request.get_json(force=True)
    ssid = data.get("ssid", "").strip()
    password = data.get("password", "")
    if not ssid:
        return jsonify({"ok": False, "error": "SSID required"}), 400

    if _session:                        # joined after Save & Start: it ends the hotspot
        if password and not 8 <= len(password) <= 64:
            return jsonify({"ok": False, "error": "Wi-Fi passwords have at least 8 characters"}), 400
        _session.pending = (ssid, password)
        _session.error = ""
        return jsonify({"ok": True, "deferred": True})

    def _connect():
        cmd = ["sudo", "nmcli", "dev", "wifi", "connect", ssid]
        if password:
            cmd += ["password", password]
        subprocess.run(cmd, capture_output=True, timeout=30)

    threading.Thread(target=_connect, daemon=True).start()
    return jsonify({"ok": True})


@setup_bp.get("/setup/status")
def setup_status():
    if _session:
        return jsonify({"ok": True, "connected": False, "ssid": "", "error": _session.error})
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "STATE", "general"],
            capture_output=True, text=True, timeout=10,
        )
        connected = result.stdout.strip().lower().startswith("connected")
        ssid = ""
        if connected:
            active = subprocess.run(
                ["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
                capture_output=True, text=True, timeout=5,
            )
            for line in active.stdout.splitlines():
                if line.startswith("yes:"):
                    ssid = line[4:].replace("\\:", ":")
                    break
        return jsonify({"ok": True, "connected": connected, "ssid": ssid})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "connected": False, "ssid": ""}), 500


# ------------------------------------------------------------------
# Save full config from wizard
# ------------------------------------------------------------------

@setup_bp.post("/setup/save")
def setup_save():
    data = request.get_json(force=True)
    cfg = _cfg()

    # ---- location ----
    loc = data.get("location", {})
    try:
        lat = float(loc.get("lat", 0))
        lon = float(loc.get("lon", 0))
    except (TypeError, ValueError):
        lat, lon = 0.0, 0.0
    units = loc.get("units", "imperial")
    clock_format = loc.get("clock_format", "12hr")
    temp_loc = f"{lat},{lon}"

    cfg.save_config_section("location", "location_home", value=[lat, lon])
    cfg.save_config_section("location", "temperature_location", value=temp_loc)
    cfg.save_config_section("location", "units", value=units)
    cfg.save_config_section("location", "clock_format", value=clock_format)

    try:
        radius = int(loc.get("search_radius_nm", 3))
    except (TypeError, ValueError):
        radius = 3
    cfg.save_config_section("location", "search_radius_nm", value=radius)

    airport = loc.get("journey_code", "").strip().upper()
    cfg.save_config_section("location", "journey_code", value=airport)

    tz = loc.get("timezone", "").strip()
    if tz:
        cfg.save_config_section("location", "timezone", value=tz)
        if not DESKTOP:                 # the Mac app follows the Mac's own timezone
            try:
                subprocess.run(["sudo", "timedatectl", "set-timezone", tz],
                               capture_output=True, timeout=10)
            except Exception:
                pass

    try:
        min_alt = int(loc.get("min_altitude", 8000))
    except (TypeError, ValueError):
        min_alt = 8000
    ft_cfg = dict(cfg.get_plugin_config("flight_tracker"))
    ft_cfg["min_altitude"] = min_alt
    cfg.save_plugin_config("flight_tracker", ft_cfg)

    flight_email = loc.get("flight_email", "").strip()
    cfg.save_config_section("flights", "email", value=flight_email)

    # ---- secrets / API keys ----
    secrets_data = data.get("secrets", {})
    if secrets_data:
        airlabs_key = secrets_data.get("airlabs_key", "").strip()
        fa_key = secrets_data.get("flightaware_key", "").strip()
        owm_key = secrets_data.get("owm_api_key", "").strip()
        new_secrets = {
            "tomorrow_api_key": secrets_data.get("tomorrow_api_key", "").strip(),
        }
        # AirLabs/FlightAware hold several keys. The wizard shows only the first
        # (masked as ********); a new key is ADDED to the list — re-running setup
        # used to replace the list and delete any extra keys.
        for field, key in (("airlabs_api_keys", airlabs_key), ("flightaware_api_keys", fa_key)):
            if key and key != "********":
                existing = list(cfg.get_secret(field, []) or [])
                if key not in existing:
                    new_secrets[field] = existing + [key]
        if owm_key:
            new_secrets["owm_api_key"] = owm_key
        cfg.save_secrets(new_secrets)

    # ---- plugins ----
    plugins_data = data.get("plugins", [])
    old_order = list(cfg.get("plugin_order") or [])
    new_order = []
    for p in plugins_data:
        pid = p.get("id", "")
        if not pid:
            continue
        existing = dict(cfg.get("plugins", pid) or cfg.get_plugin_config(pid))
        existing["enabled"] = bool(p.get("enabled", False))
        try:
            existing["display_duration"] = int(p.get("duration", 30))
        except (TypeError, ValueError):
            pass
        cfg.save_plugin_config(pid, existing)
        if existing["enabled"]:
            new_order.append(pid)

    # Keep the existing order for modules that stay on, then add newly enabled
    # ones. Modules the wizard doesn't list (e.g. Snow Report) keep their place —
    # rebuilding the order from the wizard's list used to drop them.
    wizard_ids = {p.get("id") for p in plugins_data}
    enabled = set(new_order)
    merged = [pid for pid in old_order if pid in enabled or pid not in wizard_ids]
    merged += [pid for pid in new_order if pid not in merged]
    # Always ensure clock_weather is first and in the order
    if "clock_weather" in merged:
        merged.remove("clock_weather")
    merged.insert(0, "clock_weather")
    cfg.save_config_section("plugin_order", value=merged)

    return jsonify({"ok": True})


# ------------------------------------------------------------------
# Finish: save config and restart the app in normal mode
# ------------------------------------------------------------------

@setup_bp.post("/setup/locate")
def setup_locate():
    """Desktop app: coordinates from the computer's location (the launcher sets current_app.locate_cb)."""
    locate_cb = getattr(current_app, "locate_cb", None)
    if not locate_cb:
        return jsonify({"ok": False, "error": "not available"}), 404
    try:
        return jsonify({"ok": True, **locate_cb()})
    except Exception as e:
        log.warning(f"[setup] locate failed: {e}")
        return jsonify({"ok": False, "error": str(e)})


@setup_bp.post("/setup/geocode")
def setup_geocode():
    """Address or place name → candidate coordinates (utilities/geocode.py)."""
    from utilities import geocode
    try:
        return jsonify({"ok": True, "results": geocode.search((request.get_json(force=True) or {}).get("q", ""))})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@setup_bp.post("/setup/finish")
def setup_finish():
    if _session:                        # setup_mode leaves the hotspot, joins the Wi-Fi and restarts
        _session.finished.set()
        return jsonify({"ok": True})

    # Signal display loop to stop
    if _stop_event:
        _stop_event.set()

    restart_cb = getattr(current_app, "restart_cb", None)
    if restart_cb:                      # Mac app: relaunch into the normal display
        threading.Thread(target=lambda: (time.sleep(0.8), restart_cb()), daemon=True).start()
        return jsonify({"ok": True})

    # Restart the app via systemd (which will now have WiFi and skip setup mode)
    from core.address_card import mark_just_set_up
    mark_just_set_up()                  # the restarted clock shows its address for a minute

    def _restart():
        time.sleep(0.8)
        subprocess.run(["sudo", "systemctl", "restart", "its-a-plane"],
                       capture_output=True, timeout=10)

    threading.Thread(target=_restart, daemon=True).start()
    return jsonify({"ok": True})
