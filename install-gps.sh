#!/bin/bash
# install-gps.sh — raspi88 pi4-openwebrx-plus: GPS + map on port 8201
# Kept separate from the other install scripts on purpose (shorter scripts fail less).
# Run ON THE PI after install-rec49.sh:
#   sudo bash ~/pi4-openwebrx-plus/install-gps.sh
# (deploy.sh does this with:  ./deploy.sh 198.51.100.200 install-gps.sh)
#
# Idempotent. GPS = u-blox USB (VK-162) on /dev/ttyACM0, read directly (no gpsd).
# The recorder (:8200) is restarted too, so its recordings get the GPS position.

set -euo pipefail

U=user
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

echo "[1/4] python3-serial"
export DEBIAN_FRONTEND=noninteractive
dpkg -s python3-serial >/dev/null 2>&1 || { apt-get update; apt-get install -y python3-serial; apt-get clean; }
id -nG "$U" | grep -qw dialout || usermod -aG dialout "$U"

echo "[2/4] raspi-rtc (adds save-gps: RTC from GPS when there is no NTP)"
install -m 755 "$APP_DIR/rtc/raspi-rtc" /usr/local/sbin/raspi-rtc

echo "[3/4] pi4owrx-gps service"
install -m 644 "$APP_DIR/systemd/pi4owrx-gps.service" /etc/systemd/system/pi4owrx-gps.service
systemctl daemon-reload
systemctl enable pi4owrx-gps
systemctl restart pi4owrx-gps
# recorder (positions), landing (badge + Map button) and services page (row)
systemctl restart pi4owrx-rec49 pi4owrx-landing pi4owrx-services

echo "[4/4] Status"
sleep 4
for u in pi4owrx-gps pi4owrx-rec49 pi4owrx-landing pi4owrx-services; do
    printf '     %-18s %s\n' "$u" "$(systemctl is-active "$u" || true)"
done
ls -l /dev/serial/by-id/ 2>/dev/null | grep -i u-blox || echo "     no u-blox GPS plugged in (the service waits for it)"
echo "Open http://<pi>:8201/ (or the Map button on the landing page)."
