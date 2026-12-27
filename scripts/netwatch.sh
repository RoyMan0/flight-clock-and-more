#!/usr/bin/env bash
# netwatch.sh — bring the Pi's Wi-Fi back when it dies and doesn't recover by itself.
# Installed by `harden.sh --wifi-watchdog`; a timer runs it every 3 minutes.
#   2 failed checks in a row (~6 min):   restart NetworkManager and the Wi-Fi driver
#   4 or more (~12 min):                 reboot, at most once every 6 hours, so a router
#                                        that's off all night doesn't mean rebooting all night
#
# Based on setup/netwatch.sh from c0wsaysmoo/plane-tracker-rgb-pi.
set -u

FAILS=/run/flightclock-netwatch.fails
LAST_REBOOT=/var/lib/flightclock-netwatch.reboot
REBOOT_EVERY=$((6 * 3600))
note() { logger -t netwatch "$*"; }

# The setup hotspot is up (Wi-Fi as an access point): being offline is expected
hotspot() {
    local name
    while IFS= read -r name; do
        [ -n "$name" ] && [ "$(nmcli -g 802-11-wireless.mode connection show "$name" 2>/dev/null)" = ap ] && return 0
    done < <(nmcli -g NAME connection show --active 2>/dev/null)
    return 1
}

online() {
    local gateway
    gateway=$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')
    [ -n "$gateway" ] && ping -c1 -W3 "$gateway" >/dev/null 2>&1 && return 0
    ping -c1 -W3 1.1.1.1 >/dev/null 2>&1           # some routers don't answer pings
}

if hotspot || online; then
    rm -f "$FAILS"
    exit 0
fi

fails=$(( $(cat "$FAILS" 2>/dev/null || echo 0) + 1 ))
echo "$fails" > "$FAILS"
note "offline (check $fails)"

if [ "$fails" -eq 2 ]; then
    note "restarting the Wi-Fi"
    systemctl restart NetworkManager
    sleep 20
    if ! online; then
        modprobe -r brcmfmac_wcc brcmfmac 2>/dev/null || modprobe -r brcmfmac 2>/dev/null
        sleep 2
        modprobe brcmfmac 2>/dev/null
    fi
elif [ "$fails" -ge 4 ]; then
    now=$(date +%s)
    last=$(cat "$LAST_REBOOT" 2>/dev/null || echo 0)
    # Offline, the Pi's clock can be a little behind after a boot: count that as "just now"
    if [ "$((now - last))" -ge "$REBOOT_EVERY" ]; then
        note "still offline — rebooting"
        echo "$now" > "$LAST_REBOOT"
        sync
        systemctl reboot
    fi
fi
exit 0
