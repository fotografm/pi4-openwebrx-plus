#!/bin/bash
# install-rec49.sh — raspi88 pi4-openwebrx-plus: 49 MHz recorder on port 8200
# Kept separate from install.sh / install-owrx.sh on purpose (shorter scripts fail less).
# Run ON THE PI after install-owrx.sh:
#   sudo bash ~/pi4-openwebrx-plus/install-rec49.sh
# (deploy.sh does this with:  ./deploy.sh 198.51.100.200 install-rec49.sh)
#
# Idempotent. Turns on OpenWebRX+ "always-on" for the RTL-SDR (the recorder needs
# the dongle running with no browser open); openwebrx is restarted only if that
# setting had to change. User settings in ~/.config/rec49/ are never overwritten.

set -euo pipefail

U=user
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SETTINGS=/var/lib/openwebrx/settings.json

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

# ── 1. Packages ──────────────────────────────────────────────────────────────
echo "[1/4] python3-numpy + lame (MP3 recordings)"
export DEBIAN_FRONTEND=noninteractive
NEED_PKG=""
for p in python3-numpy lame; do dpkg -s "$p" >/dev/null 2>&1 || NEED_PKG="$NEED_PKG $p"; done
[ -z "$NEED_PKG" ] || { apt-get update; apt-get install -y $NEED_PKG; apt-get clean; }

# ── 2. OpenWebRX+ always-on (bias-tee stays false everywhere) ────────────────
echo "[2/4] OpenWebRX+ always-on for the RTL-SDR"
[ -f "$SETTINGS" ] || { echo "No $SETTINGS: run install-owrx.sh first"; exit 1; }
NEED=$(python3 - "$SETTINGS" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
s = d['sdrs']['rtlsdr']
bad = s.get('always-on') is not True or s.get('bias_tee') is not False \
      or any(p.get('bias_tee') is not False for p in s['profiles'].values())
print('yes' if bad else 'no')
EOF
)
if [ "$NEED" = yes ]; then
    systemctl stop openwebrx
    cp -p "$SETTINGS" "$SETTINGS.bak-$(date +%Y%m%d-%H%M%S)-rec49"
    python3 - "$SETTINGS" <<'EOF'
import json, sys
f = sys.argv[1]
d = json.load(open(f))
s = d['sdrs']['rtlsdr']
s['always-on'] = True
s['bias_tee'] = False
for p in s['profiles'].values():
    p['bias_tee'] = False
json.dump(d, open(f, 'w'), indent=4)
EOF
    chown openwebrx:openwebrx "$SETTINGS"
    systemctl start openwebrx
    echo "     always-on set, bias-tee false on the device and every profile; openwebrx restarted"
else
    echo "     already set"
fi

# ── 3. Service ───────────────────────────────────────────────────────────────
echo "[3/4] pi4owrx-rec49 service"
install -m 644 "$APP_DIR/systemd/pi4owrx-rec49.service" /etc/systemd/system/pi4owrx-rec49.service
systemctl daemon-reload
systemctl enable pi4owrx-rec49
systemctl restart pi4owrx-rec49
# landing (button) and services page (row) read their lists at start
systemctl restart pi4owrx-landing pi4owrx-services

# ── 4. Check ─────────────────────────────────────────────────────────────────
echo "[4/4] Status"
sleep 3
for u in openwebrx pi4owrx-rec49 pi4owrx-landing pi4owrx-services; do
    printf '     %-18s %s\n' "$u" "$(systemctl is-active "$u" || true)"
done
echo "Open http://<pi>:8200/ (or the button on the landing page)."
