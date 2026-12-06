#!/bin/bash
# deploy.sh — copy this repo to raspi88 and run install.sh there.
# Run on the desktop:  ./deploy.sh [pi-ip] [script]
#   ./deploy.sh                                  base install (install.sh)
#   ./deploy.sh 198.51.100.200 install-owrx.sh   OpenWebRX+ add-on
set -euo pipefail

# Site addresses are not kept in git: give them on the command line or put
# them in site.env next to this script (copy site.env.example; site.env is ignored).
[ -f "$(dirname "$0")/site.env" ] && . "$(dirname "$0")/site.env"
PI=${1:-${PI:-}}
[ -n "${PI:-}" ] || { echo "Give the Pi IP: $0 <ip>, or set PI= in site.env (see site.env.example)"; exit 1; }
SCRIPT=${2:-install.sh}
[ -f "$(dirname "$0")/$SCRIPT" ] || { echo "No such script: $SCRIPT"; exit 1; }
cd "$(dirname "$0")"

TAR=$(mktemp --suffix=.tar.gz)
trap 'rm -f "$TAR"' EXIT
tar --exclude=.git -czf "$TAR" .

scp "$TAR" "user@$PI:/tmp/pi4-openwebrx-plus.tar.gz"
ssh "user@$PI" 'mkdir -p ~/pi4-openwebrx-plus && tar -xzf /tmp/pi4-openwebrx-plus.tar.gz -C ~/pi4-openwebrx-plus && rm /tmp/pi4-openwebrx-plus.tar.gz'
ssh -t "user@$PI" "sudo bash ~/pi4-openwebrx-plus/$SCRIPT"
