#!/bin/bash
# install.sh — raspi88 pi4-openwebrx-plus: base install
# Raspberry Pi 4B, Raspberry Pi OS Lite 64-bit (Trixie / Debian 13), user "user".
#
# Run ON THE PI from the unpacked repo (deploy.sh on the desktop does this):
#   sudo bash ~/pi4-openwebrx-plus/install.sh
# OpenWebRX+ is a separate step afterwards: install-owrx.sh
#
# Idempotent: safe to re-run. Needs internet over Ethernet for apt.

set -euo pipefail

# ── Settings ─────────────────────────────────────────────────────────────────
U=user
H=/home/$U
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOTSPOT_CON=raspi88-hotspot
HOTSPOT_SSID=raspi88
HOTSPOT_CHANNEL=6
WIFI_COUNTRY=DE
RTC_CHIP=ds3231              # dtoverlay=i2c-rtc,<chip>  (ds3231, pcf8523, ds1307 ...)
CONFIG_TXT=/boot/firmware/config.txt

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
# Passwords live in secrets.env, which is not in git (see secrets.env.example).
[ -f "$APP_DIR/secrets.env" ] || { echo "Missing secrets.env: copy secrets.env.example and set the passwords"; exit 1; }
. "$APP_DIR/secrets.env"
grep -q CHANGE_ME "$APP_DIR/secrets.env" && { echo "secrets.env still has CHANGE_ME values"; exit 1; }
[ "${#HOTSPOT_PSK}" -ge 8 ] || { echo "HOTSPOT_PSK must be at least 8 characters"; exit 1; }
id "$U" >/dev/null 2>&1 || { echo "User '$U' does not exist"; exit 1; }
[ "$APP_DIR" = "$H/pi4-openwebrx-plus" ] || { echo "Unpack the repo to $H/pi4-openwebrx-plus first"; exit 1; }

# ── 1. Packages ──────────────────────────────────────────────────────────────
echo "[1/8] Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3-aiohttp python3-smbus2 rfkill iw i2c-tools util-linux-extra \
    systemd-timesyncd curl ca-certificates gpg
apt-get clean

# NetworkManager's shared mode does the hotspot NAT itself using the nft
# binary. nftables.service would flush those rules at boot, so keep it off.
if systemctl is-enabled nftables >/dev/null 2>&1; then
    echo "     nftables.service was enabled — disabling (it would flush NM's NAT rules)"
    systemctl disable nftables
fi

# ── 2. System tweaks ─────────────────────────────────────────────────────────
echo "[2/8] Wi-Fi country, rfkill, locales, journal, watchdog"
if command -v raspi-config >/dev/null; then
    raspi-config nonint do_wifi_country "$WIFI_COUNTRY" || true
fi
rfkill unblock all 2>/dev/null || true

# SSH from the desktop forwards LANG/LC_* (de_DE): generate those locales so
# logins and perl/apt don't warn "cannot change locale"
sed -i -E 's/^# *(de_DE.UTF-8 UTF-8|en_GB.UTF-8 UTF-8|en_US.UTF-8 UTF-8)/\1/' /etc/locale.gen
locale-gen >/dev/null

# Persistent journal, so a hang can be looked at after the reboot (raspi20)
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/50-raspi88.conf << 'EOF'
[Journal]
Storage=persistent
SystemMaxUse=100M
SyncIntervalSec=30s
EOF
systemctl restart systemd-journald

# Hardware watchdog: a hung Pi reboots itself after 15 s (raspi20)
mkdir -p /etc/systemd/system.conf.d
cat > /etc/systemd/system.conf.d/50-raspi88-watchdog.conf << 'EOF'
[Manager]
RuntimeWatchdogSec=15
EOF

# ── 3. Real-time clock ───────────────────────────────────────────────────────
# Boot:   udev rule → rtc-hctosys.service → system time from the RTC (if valid)
# Online: rtc-save.timer → RTC written from system time, ONLY when NTP synced
# No hwclock-set edit (packaged file, an upgrade would revert it).
echo "[3/8] RTC ($RTC_CHIP), NTP"
if ! grep -qE "^dtoverlay=i2c-rtc" "$CONFIG_TXT"; then
    printf '\n[all]\n# raspi88 RTC module\ndtoverlay=i2c-rtc,%s\n' "$RTC_CHIP" >> "$CONFIG_TXT"
    echo "     added dtoverlay=i2c-rtc,$RTC_CHIP to $CONFIG_TXT (active after reboot)"
fi
# i2c-dev gives /dev/i2c-1 for `i2cdetect -y 1` (the RTC driver itself does not need it)
echo i2c-dev > /etc/modules-load.d/raspi88-i2c.conf
modprobe i2c-dev 2>/dev/null || true
install -m 755 "$APP_DIR/rtc/raspi-rtc" /usr/local/sbin/raspi-rtc
install -m 644 "$APP_DIR/rtc/99-raspi88-rtc.rules" /etc/udev/rules.d/99-raspi88-rtc.rules
for u in rtc-hctosys.service rtc-save.service rtc-save.timer; do
    install -m 644 "$APP_DIR/systemd/$u" "/etc/systemd/system/$u"
done
# fake-hwclock would set a stale time at boot; the RTC replaces it
if dpkg -s fake-hwclock >/dev/null 2>&1; then
    systemctl disable --now fake-hwclock 2>/dev/null || true
    apt-get purge -y fake-hwclock
fi
timedatectl set-local-rtc 0 || true
timedatectl set-ntp true || true
udevadm control --reload-rules

# ── 4. Hotspot: 2.4 GHz, NetworkManager shared mode on 10.42.0.1 ─────────────
# Shared mode runs dnsmasq for DHCP/DNS and NATs hotspot clients out of
# Ethernet whenever Ethernet has a default route (internet passthrough).
echo "[4/8] Hotspot $HOTSPOT_SSID on wlan0"
# Remove Wi-Fi client profiles (e.g. from Imager) — wlan0 is the hotspot only
nmcli -t -f NAME,TYPE connection show | while IFS=: read -r name type; do
    if [ "$type" = "802-11-wireless" ] && [ "$name" != "$HOTSPOT_CON" ]; then
        echo "     deleting Wi-Fi client profile '$name'"
        nmcli connection delete "$name" || true
    fi
done
if ! nmcli -t -f NAME connection show | grep -qx "$HOTSPOT_CON"; then
    nmcli connection add type wifi ifname wlan0 con-name "$HOTSPOT_CON" ssid "$HOTSPOT_SSID"
fi
# WPA2-PSK/CCMP with PMF off: brcmfmac AP mode is unreliable with WPA3/PMF
nmcli connection modify "$HOTSPOT_CON" \
    connection.autoconnect yes connection.autoconnect-priority 100 \
    802-11-wireless.mode ap 802-11-wireless.band bg 802-11-wireless.channel "$HOTSPOT_CHANNEL" \
    ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method disabled \
    wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp \
    wifi-sec.pmf disable wifi-sec.psk "$HOTSPOT_PSK"
nmcli connection up "$HOTSPOT_CON" || echo "     WARNING: hotspot did not come up yet — check after reboot"

# ── 5. systemd units ─────────────────────────────────────────────────────────
echo "[5/8] systemd units"
UNITS=(rfkill-unblock pi4owrx-landing pi4owrx-terminal pi4owrx-services)
for u in "${UNITS[@]}"; do
    install -m 644 "$APP_DIR/systemd/$u.service" "/etc/systemd/system/$u.service"
done
systemctl daemon-reload
systemctl enable "${UNITS[@]}" rtc-save.timer

# ── 6. (Re)start ─────────────────────────────────────────────────────────────
echo "[6/8] Starting services"
chown -R "$U:$U" "$APP_DIR"
systemctl restart rfkill-unblock pi4owrx-landing pi4owrx-terminal pi4owrx-services rtc-save.timer
# RTC already visible (re-run after the first reboot): load it now if valid
[ -e /dev/rtc0 ] && systemctl start rtc-hctosys.service || true

# ── 7. RTC check ─────────────────────────────────────────────────────────────
echo "[7/8] RTC"
if [ -e /dev/rtc0 ]; then
    /usr/local/sbin/raspi-rtc status
else
    echo "     /dev/rtc0 not there yet — normal before the first reboot."
    echo "     After reboot: sudo i2cdetect -y 1 should show UU at 0x68."
fi

# ── 8. Summary ───────────────────────────────────────────────────────────────
sleep 3
echo "[8/8] Status"
for u in "${UNITS[@]}" rtc-save.timer; do printf '     %-22s %s\n' "$u" "$(systemctl is-active "$u" || true)"; done
echo
echo "  Hotspot   SSID $HOTSPOT_SSID  ->  http://10.42.0.1/"
ETH_IP=$(ip -4 -o addr show eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
[ -n "$ETH_IP" ] && echo "  Ethernet  http://$ETH_IP/"
echo
echo "  Next: reboot (RTC overlay, Wi-Fi country, watchdog), then"
echo "        ./deploy.sh <pi-ip> install-owrx.sh   on the desktop."
