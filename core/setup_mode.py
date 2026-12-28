"""
setup_mode.py — first-boot WiFi setup orchestration.

Captive portal approach:
  - A tiny Python UDP socket server listens on _DNS_PORT and returns
    HOTSPOT_IP for every DNS query (no dnsmasq, no NM dependency).
  - iptables redirects port 53 UDP → _DNS_PORT and port 80 TCP → 8080.
  - Works regardless of NM's DNS backend (systemd-resolved, dnsmasq, etc).
"""

import logging
import os
import socket
import subprocess
import struct
import threading
import time

from utilities.paths import DATA_ROOT, DESKTOP

log = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Hotspot constants
# ------------------------------------------------------------------
HOTSPOT_SSID     = "FltClk"
HOTSPOT_PASSWORD = "setup123"
HOTSPOT_IP       = "10.42.0.1"
HOTSPOT_IFACE    = "wlan0"

_DNS_PORT   = 5300   # our DNS spoof server (iptables redirects :53 here)
_SETUP_FLAG = "/tmp/flightclock-setup-requested"
_hotspot_connection_name = "Hotspot"


# ------------------------------------------------------------------
# WiFi state helpers
# ------------------------------------------------------------------

def _nmcli(*args, sudo: bool = False, timeout: float = 10) -> subprocess.CompletedProcess:
    cmd = (["sudo"] if sudo else []) + ["nmcli", *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _active_connections() -> list[tuple[str, str]]:
    """(uuid, type) of the connections that are fully up, not still connecting."""
    out = _nmcli("-t", "-f", "UUID,TYPE,STATE", "connection", "show", "--active").stdout
    rows = [line.split(":") for line in out.splitlines()]
    return [(r[0], r[1]) for r in rows if len(r) == 3 and r[2] == "activated"]


def _active_wifi() -> tuple[str, str]:
    """(uuid, "ap" or "client") of the active Wi-Fi connection, or ("", "").

    The mode comes from the connection's own profile. `nmcli dev wifi` can't be used: it
    listed our own hotspot as an ordinary network, so setup thought it had joined the home
    Wi-Fi and switched the hotspot off seconds after starting it."""
    try:
        for uuid, kind in _active_connections():
            if kind in ("802-11-wireless", "wifi"):
                r = _nmcli("-g", "802-11-wireless.mode", "connection", "show", uuid)
                if r.returncode == 0:
                    return uuid, "ap" if r.stdout.strip() == "ap" else "client"
    except Exception as e:
        log.warning(f"[setup] Couldn't read the Wi-Fi state: {e}")
    return "", ""


def is_wifi_client_connected() -> bool:
    """True only when joined to a Wi-Fi network, never for our own hotspot."""
    return _active_wifi()[1] == "client"


def hotspot_active() -> bool:
    return _active_wifi()[1] == "ap"


def is_online() -> bool:
    """On a network, so setup isn't needed: Wi-Fi, or an Ethernet cable."""
    if is_wifi_client_connected():
        return True
    try:
        return any(kind in ("802-3-ethernet", "ethernet") for _, kind in _active_connections())
    except Exception:
        return False


def _saved_wifi() -> set[str]:
    try:
        out = _nmcli("-t", "-f", "UUID,TYPE", "connection", "show").stdout
    except Exception:
        return set()
    rows = [line.split(":") for line in out.splitlines()]
    return {r[0] for r in rows if len(r) == 2 and r[1] in ("802-11-wireless", "wifi")}


def scan_networks() -> list[dict]:
    """Networks in range, strongest first."""
    try:
        out = _nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes",
                     sudo=True, timeout=25).stdout
    except Exception as e:
        log.warning(f"[setup] Scan failed: {e}")
        return []
    found = {}
    for line in out.splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) != 3:
            continue
        ssid = parts[0].replace("\\:", ":").replace("\\\\", "\\")
        signal = int(parts[1]) if parts[1].isdigit() else 0
        if ssid and ssid != HOTSPOT_SSID and signal >= found.get(ssid, {}).get("signal", -1):
            found[ssid] = {"ssid": ssid, "signal": signal, "security": parts[2], "current": False}
    return sorted(found.values(), key=lambda n: n["signal"], reverse=True)


def _profile_ssid(uuid: str) -> str:
    out = _nmcli("-g", "802-11-wireless.ssid", "connection", "show", uuid).stdout.rstrip("\n")
    return out.replace("\\:", ":").replace("\\\\", "\\")


def _activate(uuid: str) -> str:
    """Bring a saved Wi-Fi up. "" once it's the active one, otherwise nmcli's error."""
    try:
        r = _nmcli("--wait", "40", "connection", "up", uuid, sudo=True, timeout=50)
    except subprocess.TimeoutExpired:
        return "timed out"
    if r.returncode != 0:
        return r.stderr.strip() or "failed"
    return "" if _active_wifi()[0] == uuid else "not active afterwards"


def join_wifi(ssid: str, password: str, security: str | None = None) -> str:
    """Join a network: "" when joined, "password" if it was refused, else "failed".

    Writes the whole profile itself. `nmcli dev wifi connect` reuses a saved profile for the
    same network and then fails with "key-mgmt: property is missing", so a network the clock
    already knew couldn't be joined again. The old profile is only removed once the new one
    works; a new one that fails is removed, or it would keep being tried."""
    before = _saved_wifi()
    same = [u for u in before if _profile_ssid(u) == ssid]
    if not password and same:                       # known network, nothing new typed
        error = _activate(same[0])
        if error:
            log.warning(f"[setup] Joining the saved Wi-Fi failed: {error}")
        return "failed" if error else ""

    result = "failed"
    for attempt in range(1, 4):
        nets = scan_networks()                      # it has to be seen again after the hotspot
        kind = security or next((n["security"] for n in nets if n["ssid"] == ssid), "")
        cmd = ["connection", "add", "type", "wifi", "ifname", HOTSPOT_IFACE, "con-name", ssid,
               "ssid", ssid, "connection.autoconnect", "yes"]
        if password:
            wpa3_only = "WPA3" in kind and "WPA2" not in kind
            cmd += ["wifi-sec.key-mgmt", "sae" if wpa3_only else "wpa-psk", "wifi-sec.psk", password]
        r = _nmcli(*cmd, sudo=True, timeout=20)
        new = _saved_wifi() - before
        error = (r.stderr.strip() or "no profile") if r.returncode != 0 or not new else _activate(next(iter(new)))
        if not error:
            for uuid in same:
                _nmcli("connection", "delete", uuid, sudo=True)
            log.info(f"[setup] Joined the chosen Wi-Fi (try {attempt})")
            return ""
        log.warning(f"[setup] Joining Wi-Fi failed (try {attempt}): {error}")
        for uuid in new:
            _nmcli("connection", "delete", uuid, sudo=True)
        if "secrets were required" in error.lower():
            result = "password"
            break                                   # trying again only keeps the person waiting
        time.sleep(3)
    return result


def switch_wifi(ssid: str, password: str):
    """The config page's Connect: back to the old network if the new one doesn't work."""
    original = _active_wifi()[0]
    if join_wifi(ssid, password) and original:
        _activate(original)


def _wait_online(seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if is_online():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def setup_requested() -> bool:
    return os.path.exists(_SETUP_FLAG)


def clear_setup_flag():
    try:
        os.remove(_SETUP_FLAG)
    except FileNotFoundError:
        pass


def request_setup():
    with open(_SETUP_FLAG, "w") as f:
        f.write("")


# ------------------------------------------------------------------
# Python DNS spoof server
# ------------------------------------------------------------------

def _build_dns_response(data: bytes, ip_bytes: bytes) -> bytes | None:
    """
    Build a minimal DNS A response that returns ip_bytes for any query.
    Handles A queries; returns NXDOMAIN for anything else gracefully.
    """
    if len(data) < 12:
        return None
    txid    = data[:2]
    flags   = b'\x84\x00'          # QR=1, AA=1, RCODE=0
    qdcount = data[4:6]
    header  = txid + flags + qdcount + b'\x00\x01\x00\x00\x00\x00'
    question = data[12:]            # copy question section verbatim
    answer = (
        b'\xc0\x0c'                # name pointer to offset 12
        + b'\x00\x01'             # type A
        + b'\x00\x01'             # class IN
        + b'\x00\x00\x00\x00'    # TTL 0 (no caching)
        + b'\x00\x04'             # rdlength 4
        + ip_bytes
    )
    return header + question + answer


def run_dns_spoof(stop_event: threading.Event):
    """
    UDP server that listens on _DNS_PORT and returns HOTSPOT_IP for every
    DNS query.  iptables redirects port 53 here so clients never see the
    real internet — triggering the captive-portal popup.
    """
    ip_bytes = socket.inet_aton(HOTSPOT_IP)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", _DNS_PORT))
        sock.settimeout(1.0)
        log.info(f"[setup] DNS spoof server on port {_DNS_PORT}")
        while not stop_event.is_set():
            try:
                data, addr = sock.recvfrom(512)
                response = _build_dns_response(data, ip_bytes)
                if response:
                    sock.sendto(response, addr)
            except socket.timeout:
                continue
            except Exception:
                continue
    except Exception as e:
        log.warning(f"[setup] DNS server error: {e}")
    finally:
        try:
            sock.close()
        except Exception:
            pass


# ------------------------------------------------------------------
# Captive portal — nftables (always available on Bookworm; iptables not required)
# ------------------------------------------------------------------

_NFT_TABLE      = "flightclock_nat"
_NFT_RULES_FILE = "/tmp/flightclock_nft.conf"


def _nft(*args) -> tuple[bool, str]:
    for cmd in ("nft", "/usr/sbin/nft"):
        try:
            r = subprocess.run(
                ["sudo", cmd] + list(args),
                capture_output=True, text=True, timeout=5,
            )
            out = (r.stdout + r.stderr).strip()
            if r.returncode == 0:
                return True, out
            log.warning(f"[setup] nft rc={r.returncode}: {out}")
        except FileNotFoundError:
            continue
        except Exception as e:
            log.warning(f"[setup] nft error: {e}")
    return False, ""


def start_captive_portal() -> bool:
    """
    Add nftables NAT rules in their own table (flightclock_nat):
      UDP :53 → _DNS_PORT  (our Python DNS spoof server)
      TCP :80 → 8080       (Flask setup wizard)
    Uses nft -f to load from a file, avoiding shell-quoting headaches.
    """
    rules = (
        # Start from an empty table: the hotspot can be started more than once
        f"table ip {_NFT_TABLE}\n"
        f"delete table ip {_NFT_TABLE}\n"
        f"table ip {_NFT_TABLE} {{\n"
        f"    chain prerouting {{\n"
        f"        type nat hook prerouting priority -100;\n"
        f"        udp dport 53 redirect to :{_DNS_PORT}\n"
        f"        tcp dport 80 redirect to :8080\n"
        f"    }}\n"
        f"}}\n"
    )
    try:
        with open(_NFT_RULES_FILE, "w") as f:
            f.write(rules)
    except Exception as e:
        log.warning(f"[setup] Could not write nft rules file: {e}")
        return False

    ok, out = _nft("-f", _NFT_RULES_FILE)
    if not ok:
        log.warning(f"[setup] nft -f failed: {out}")
        return False

    ok, listing = _nft("list", "table", "ip", _NFT_TABLE)
    has_53 = str(_DNS_PORT) in listing
    has_80 = "8080" in listing
    log.info(f"[setup] Captive portal — DNS redirect:{has_53}  HTTP redirect:{has_80}")
    if not has_53 or not has_80:
        log.warning(f"[setup] nft table listing:\n{listing or '(empty)'}")
    return has_53 and has_80


def stop_captive_portal():
    log.info("[setup] Removing captive portal nft rules")
    _nft("delete", "table", "ip", _NFT_TABLE)
    try:
        os.remove(_NFT_RULES_FILE)
    except FileNotFoundError:
        pass


# ------------------------------------------------------------------
# Hotspot
# ------------------------------------------------------------------

def start_hotspot(tries: int = 3) -> bool:
    """Start the hotspot and check that it really is up."""
    for attempt in range(1, tries + 1):
        log.info(f"[setup] Starting hotspot SSID={HOTSPOT_SSID} (try {attempt})")
        try:
            _nmcli("radio", "wifi", "on", sudo=True)
            _nmcli("connection", "delete", _hotspot_connection_name, sudo=True)   # a leftover one
            r = _nmcli("device", "wifi", "hotspot", "ifname", HOTSPOT_IFACE,
                       "con-name", _hotspot_connection_name, "ssid", HOTSPOT_SSID,
                       "band", "bg",                    # 2.4 GHz: every phone can see it
                       "password", HOTSPOT_PASSWORD, sudo=True, timeout=30)
            if r.returncode == 0:
                for _ in range(5):
                    if hotspot_active():
                        log.info(f"[setup] Hotspot active at {HOTSPOT_IP}")
                        return True
                    time.sleep(1)
            log.warning(f"[setup] Hotspot didn't start: {r.stderr.strip() or 'not active'}")
        except Exception as e:
            log.warning(f"[setup] Hotspot start error: {e}")
        time.sleep(3)
    return False


def stop_hotspot():
    log.info("[setup] Stopping hotspot")
    try:
        subprocess.run(
            ["sudo", "nmcli", "connection", "delete", _hotspot_connection_name],
            capture_output=True, timeout=10,
        )
    except Exception as e:
        log.warning(f"[setup] Hotspot stop error: {e}")


# ------------------------------------------------------------------
# QR matrix helper
# ------------------------------------------------------------------

def generate_wifi_qr_matrix(ssid: str, password: str) -> list[list[bool]] | None:
    return qr_matrix(f"WIFI:T:WPA;S:{ssid};P:{password};;")


def qr_matrix(text: str) -> list[list[bool]] | None:
    """The QR code for text, or None if it's too big for the panel."""
    try:
        import qrcode
        import qrcode.constants
        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=1,
            border=0,
        )
        qr.add_data(text)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        size = len(matrix)
        log.info(f"[setup] QR code: version={qr.version}, size={size}×{size}px")
        if size > 32:
            log.warning(f"[setup] QR too large ({size}px > 32px) — text fallback only")
            return None
        return matrix
    except Exception as e:
        log.warning(f"[setup] QR generation failed: {e}")
        return None


# ------------------------------------------------------------------
# Top-level orchestration
# ------------------------------------------------------------------

IDLE_SECONDS  = 300     # hotspot time without anyone using the wizard before the saved Wi-Fi is retried
NEW_IDLE_SECONDS = 900  # the same for a clock that was never set up: give people time to unpack it
GRACE_SECONDS = 25      # at startup, how long the saved Wi-Fi gets before the hotspot starts


class SetupSession:
    """What the Wi-Fi page (web thread) and the setup loop share. Joining the chosen Wi-Fi ends
    the hotspot (there's one radio), so the hotspot only asks for the Wi-Fi; the rest of the
    wizard runs from the clock's address on the home network, where it can look up addresses."""

    def __init__(self):
        self.networks: list[dict] = []      # scanned before the hotspot started
        self.pending: tuple[str, str] | None = None
        self.error = ""
        self.finished = threading.Event()
        self.last_used = time.monotonic()
        self.idle_seconds = IDLE_SECONDS

    def touch(self):
        self.last_used = time.monotonic()

    def idle(self) -> bool:
        return time.monotonic() - self.last_used > self.idle_seconds


def _configured(cfg) -> bool:
    """Set up before: it has a home location."""
    home = (cfg.get("location") or {}).get("location_home") or []
    try:
        return any(float(v or 0) for v in home)
    except (TypeError, ValueError):
        return False


_SETUP_DONE = os.path.join(DATA_ROOT, "data", "setup_done")


def needs_setup(cfg) -> bool:
    """Online but never set up: the web page opens the wizard, and the panel keeps showing the
    address. Ends with a home location, or once the wizard is finished or skipped."""
    return not DESKTOP and not _configured(cfg) and not os.path.exists(_SETUP_DONE)


def mark_setup_done():
    try:
        os.makedirs(os.path.dirname(_SETUP_DONE), exist_ok=True)
        open(_SETUP_DONE, "w").close()
    except OSError as e:
        log.warning(f"[setup] Couldn't mark setup as done: {e}")


def _serve_hotspot(session: SetupSession) -> str:
    """Wait while the hotspot is up: "finished", "idle", "online" or "dropped"."""
    session.touch()
    missing = 0
    while True:
        if session.finished.wait(timeout=4):
            time.sleep(2)                   # let the phone receive the last page
            return "finished"
        if session.idle():
            return "idle"
        mode = _active_wifi()[1]
        if mode == "client":
            return "online"
        missing = 0 if mode == "ap" else missing + 1
        if missing >= 3:
            return "dropped"


def _setup_loop(cfg, session: SetupSession, screen, forced: bool):
    """Returns when the clock should start: it's online, or it was set up before and its
    Wi-Fi is only away (NetworkManager keeps trying that by itself)."""
    original = _active_wifi()[0]
    if not forced and not _configured(cfg):
        session.idle_seconds = NEW_IDLE_SECONDS
    if not forced and _saved_wifi():
        screen.show_message("Joining", "Wi-Fi...")
        if _wait_online(GRACE_SECONDS):
            return

    screen.show_message("Starting", "setup...")
    session.networks = scan_networks()
    while True:
        if start_hotspot():
            time.sleep(3)                   # NM finishes its own firewall rules first
            start_captive_portal()
            screen.show_qr()
            log.info(f"[setup] Setup wizard at http://{HOTSPOT_IP}:8080/setup")
            outcome = _serve_hotspot(session)
        else:
            screen.show_message("No hotspot", "Retrying")
            outcome = "failed"
        log.info(f"[setup] Hotspot phase over: {outcome}")
        if outcome == "dropped":
            continue

        screen.show_message("Joining", "Wi-Fi...")
        stop_captive_portal()
        stop_hotspot()
        time.sleep(2)

        if outcome == "finished":
            session.finished.clear()
            if session.pending:
                ssid, password = session.pending
                session.pending = None
                kind = next((n["security"] for n in session.networks if n["ssid"] == ssid), None)
                problem = join_wifi(ssid, password, kind)
                if not problem:
                    from core.address_card import mark_just_set_up
                    mark_just_set_up()      # the clock shows its address for a minute
                    return
                if problem == "password":
                    session.error = f"{ssid} didn't accept the password. Check it and try again."
                    screen.show_message("Can't join", "Check the", "password")
                else:
                    session.error = f"Couldn't join {ssid}. Check the password, or move the clock closer to the router, and try again."
                    screen.show_message("Can't join", "Try again")
                time.sleep(8)
                session.networks = scan_networks() or session.networks
                continue

        if original:
            try:
                _nmcli("connection", "up", original, sudo=True, timeout=45)
            except Exception as e:
                log.warning(f"[setup] Reconnect failed: {e}")
        if _wait_online(45):
            return
        if _configured(cfg) and not session.error:
            log.info("[setup] Set up before: starting the clock without Wi-Fi")
            return
        session.networks = scan_networks() or session.networks


def _close_on_exec():
    """Let go of every open file and socket when os.execv replaces this process. Flask's server
    marks its socket to be passed on, which kept port 8080 taken: the restarted clock's web
    page couldn't start, and the address on the panel didn't open."""
    os.environ.pop("WERKZEUG_SERVER_FD", None)
    for fd in range(3, 1024):
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass                        # not open


def run_setup_mode(cfg, args, forced: bool = False):
    """
    Full setup-mode flow.  Never returns: when it's over, os.execv's back into
    main.py with --skip-setup.
    """
    import sys
    from core.display_manager import DisplayManager

    clear_setup_flag()
    hardware = not args.no_hardware

    display = DisplayManager(cfg.get("display") or {}, software_mode=args.no_hardware)
    log.info(f"[setup] Display initialised ({'hardware' if hardware else 'software'} mode)")

    from plugins.setup_qr.manager import SetupQRPlugin
    screen = SetupQRPlugin(display, {}, {})
    if hardware:
        screen.show_message("Starting", "setup...")

    stop = threading.Event()

    def _display_loop():
        while not stop.is_set():
            screen.draw()
            display.swap()
            time.sleep(0.1)

    display_thread = threading.Thread(target=_display_loop, daemon=True, name="setup-display")
    display_thread.start()

    if hardware:
        threading.Thread(target=run_dns_spoof, args=(stop,), daemon=True, name="setup-dns").start()

    from web.app import create_app
    from web.blueprints import setup as wizard
    session = SetupSession() if hardware else None
    wizard.set_stop_event(stop)
    wizard.set_session(session)

    app = create_app(cfg, display, None, setup_mode=True)
    web_cfg = cfg.get("web") or {}
    threading.Thread(
        target=lambda: app.run(
            host=web_cfg.get("host", "0.0.0.0"),
            port=web_cfg.get("port", 8080),
            debug=False,
            use_reloader=False,
        ),
        daemon=True,
        name="setup-web",
    ).start()

    if hardware:
        _setup_loop(cfg, session, screen, forced)
    else:
        log.info("[setup] No-hardware mode — skipping network operations")
        stop.wait(timeout=600)

    stop.set()
    display_thread.join(timeout=2)
    display.clear()

    if not hardware:
        log.info("[setup] Setup mode complete (no-hardware) — exiting")
        sys.exit(0)

    new_argv = [a for a in sys.argv if a != "--setup"]
    if "--skip-setup" not in new_argv:
        new_argv.append("--skip-setup")
    log.info(f"[setup] Restarting: {sys.executable} {' '.join(new_argv)}")
    _close_on_exec()
    os.execv(sys.executable, [sys.executable] + new_argv)
