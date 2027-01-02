#!/usr/bin/env bash
# harden.sh — make a Raspberry Pi clock ride out memory pressure, hangs and crashes.
#
#   sudo bash scripts/harden.sh                      stability settings
#   sudo bash scripts/harden.sh --wifi-watchdog      … and recover Wi-Fi by itself (may reboot)
#   sudo bash scripts/harden.sh --no-wifi-watchdog   take the Wi-Fi watchdog off again
#
# Safe to run again at any time. install.sh runs it on new installs.
#   1. Swap in compressed RAM (zram) instead of on the SD card, which is slow enough to
#      freeze a 512 MB Pi and wears the card out
#   2. Hardware watchdog: the Pi reboots itself if it hangs for 15 seconds
#   3. Logs survive a reboot (at most 50 MB), so a crash can be looked into afterwards
#   4. The clock is always started again if it stops
#   5. On a 4-core Pi, one core is kept for the LED panel, which stops most flicker
#      (undo: take isolcpus=3 out of cmdline.txt and reboot)
#
# Based on setup/harden.sh from c0wsaysmoo/plane-tracker-rgb-pi.
set -euo pipefail

SERVICE_NAME="${SERVICE_NAME:-its-a-plane}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WIFI_WATCHDOG=""
for arg in "$@"; do
    case "$arg" in
        --wifi-watchdog)    WIFI_WATCHDOG=on ;;
        --no-wifi-watchdog) WIFI_WATCHDOG=off ;;
        *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
done

[[ $EUID -eq 0 ]] || { echo "Run with sudo:  sudo bash $0" >&2; exit 1; }
if ! grep -qi "raspberry pi" /proc/device-tree/model 2>/dev/null; then
    echo "This isn't a Raspberry Pi — nothing changed." >&2
    exit 1
fi

say()  { echo "  $*"; }
step() { echo; echo "== $*"; }
zram_on() { grep -q '^/dev/zram' /proc/swaps; }

# ── 1. Swap ───────────────────────────────────────────────────────
step "Swap in compressed RAM"
if zram_on; then
    # Don't restart it: everything in it would have to fit back into RAM first
    say "Already on."
elif [[ -n "$(systemctl list-unit-files 'systemd-zram-setup@*' --no-legend 2>/dev/null)" ]]; then
    # Trixie and newer bring their own; zram-tools would fight it over /dev/zram0
    systemctl disable --now zramswap.service 2>/dev/null || true
    systemctl start systemd-zram-setup@zram0.service 2>/dev/null || true
else
    if DEBIAN_FRONTEND=noninteractive apt-get install -y -q zram-tools >/dev/null; then
        for algo in zstd lz4; do                 # older kernels don't have zstd
            printf 'ALGO=%s\nPERCENT=75\nPRIORITY=100\n' "$algo" > /etc/default/zramswap
            systemctl restart zramswap 2>/dev/null || true
            if zram_on; then break; fi
        done
        systemctl enable zramswap 2>/dev/null || true
    else
        say "Couldn't install zram-tools (is the Pi online?)."
    fi
fi

if zram_on; then
    say "zram is on."
    # Only now take the SD card's swapfile away, and only if what's in it fits into free RAM
    if [[ -n "$(systemctl list-unit-files 'dphys-swapfile*' --no-legend 2>/dev/null)" ]]; then
        systemctl disable dphys-swapfile 2>/dev/null || true         # not after the next boot
    fi
    free_kb=$(awk '/^MemAvailable/{print $2}' /proc/meminfo)
    while read -r file used_kb; do
        if [[ $used_kb -lt $((free_kb / 2)) ]] && swapoff "$file" 2>/dev/null; then
            say "SD card swap $file is off."
        else
            say "SD card swap $file is in use; it goes away with the next reboot."
        fi
    done < <(awk 'NR>1 && $2=="file"{print $1, $4}' /proc/swaps)
    cat > /etc/sysctl.d/99-flightclock-zram.conf <<'CFG'
# Swap is compressed RAM: use it early, one page at a time
vm.swappiness=100
vm.page-cluster=0
CFG
    sysctl -q -p /etc/sysctl.d/99-flightclock-zram.conf || say "(some settings need a reboot)"
else
    say "zram didn't start, so the swap stays as it was."
fi

# ── 2. Hardware watchdog ──────────────────────────────────────────
step "Hardware watchdog"
modprobe bcm2835_wdt 2>/dev/null || true                             # built in on newer kernels
if [[ -e /dev/watchdog || -e /dev/watchdog0 ]]; then
    mkdir -p /etc/systemd/system.conf.d
    printf '[Manager]\nRuntimeWatchdogSec=15\n' > /etc/systemd/system.conf.d/99-flightclock-watchdog.conf
    systemctl daemon-reexec
    say "On: the Pi reboots if it hangs for 15 seconds."
else
    say "This Pi doesn't offer one — skipped."
fi

# ── 3. Logs that survive a reboot ─────────────────────────────────
step "Logs kept across reboots"
mkdir -p /var/log/journal /etc/systemd/journald.conf.d
# 99-: some systems ship a drop-in that keeps logs in RAM only, and the last file wins
printf '[Journal]\nStorage=persistent\nSystemMaxUse=50M\n' > /etc/systemd/journald.conf.d/99-flightclock.conf
systemctl restart systemd-journald || true
journalctl --flush 2>/dev/null || true
say "On, at most 50 MB."

# ── 4. Always restart the clock ───────────────────────────────────
step "Restart the clock if it stops"
if systemctl cat "$SERVICE_NAME" >/dev/null 2>&1; then
    mkdir -p "/etc/systemd/system/${SERVICE_NAME}.service.d"
    printf '[Unit]\nStartLimitIntervalSec=0\n\n[Service]\nRestart=always\nRestartSec=5\n' \
        > "/etc/systemd/system/${SERVICE_NAME}.service.d/10-restart.conf"
    systemctl daemon-reload
    say "On."
else
    say "No service called ${SERVICE_NAME} — skipped."
fi

# ── 5. A processor core just for the panel ───────────────────────
# The LED library refreshes the panel from core 3; anything else running there shows as flicker.
step "Processor core for the panel"
CMDLINE="${CMDLINE:-/boot/firmware/cmdline.txt}"
[[ -f "$CMDLINE" ]] || CMDLINE=/boot/cmdline.txt                     # before Bookworm
if [[ "$(getconf _NPROCESSORS_CONF)" != 4 ]]; then
    say "This Pi doesn't have 4 cores — skipped."
elif grep -q 'isolcpus=' "$CMDLINE" 2>/dev/null; then
    say "Already set."
elif [[ "$(grep -c . "$CMDLINE" 2>/dev/null)" != 1 ]] || ! grep -q 'root=' "$CMDLINE"; then
    say "$CMDLINE doesn't look as expected — left alone."
else
    # The Pi can't boot without this file: write it in full next to the old one, then swap
    line=$(grep . "$CMDLINE" | tr -d '\r' | sed 's/[[:space:]]*$//')
    if cp "$CMDLINE" "$CMDLINE.bak" && printf '%s isolcpus=3\n' "$line" > "$CMDLINE.new" \
            && sync && mv "$CMDLINE.new" "$CMDLINE" && sync; then
        say "On after the next reboot."
    else
        rm -f "$CMDLINE.new"
        say "Couldn't change $CMDLINE — left alone."
    fi
fi

# ── 6. Wi-Fi watchdog (optional) ──────────────────────────────────
BIN=/usr/local/sbin/flightclock-netwatch
UNIT=/etc/systemd/system/flightclock-netwatch
if [[ $WIFI_WATCHDOG == on ]]; then
    step "Wi-Fi watchdog"
    install -m 755 "$HERE/netwatch.sh" "$BIN"
    printf '[Unit]\nDescription=Flight Clock Wi-Fi watchdog\n\n[Service]\nType=oneshot\nExecStart=%s\n' "$BIN" > "$UNIT.service"
    printf '[Unit]\nDescription=Check the Wi-Fi every 3 minutes\n\n[Timer]\nOnBootSec=5min\nOnUnitActiveSec=3min\n\n[Install]\nWantedBy=timers.target\n' > "$UNIT.timer"
    systemctl daemon-reload
    systemctl enable --now flightclock-netwatch.timer
    say "On: restarts the Wi-Fi after about 6 minutes offline, the Pi after about 12."
elif [[ $WIFI_WATCHDOG == off ]]; then
    step "Wi-Fi watchdog"
    systemctl disable --now flightclock-netwatch.timer 2>/dev/null || true
    rm -f "$BIN" "$UNIT.service" "$UNIT.timer"
    systemctl daemon-reload
    say "Off."
fi

echo
echo "Done. Reboot once to finish:  sudo reboot"
