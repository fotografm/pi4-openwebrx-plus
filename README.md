# pi4-openwebrx-plus (raspi88)

OpenWebRX+ in a box: Raspberry Pi 4B in a metal case, RTL-SDR dongle, RTC
module. The Pi serves its own 2.4 GHz Wi-Fi hotspot; a laptop joins it and
uses the browser as the terminal. Ethernet is for programming and, when it
has internet, passthrough for hotspot clients.

## Hardware / OS

| Item | Value |
|---|---|
| Board | Raspberry Pi 4B |
| OS | Raspberry Pi OS Lite 64-bit, Trixie (Debian 13), headless |
| Hostname / user | `raspi88` / `user` (passwordless sudo, desktop SSH key) |
| Ethernet | DHCP, router reserves **198.51.100.200** |
| Hotspot | onboard wlan0, SSID `raspi88`, WPA2 password from `secrets.env`, 2.4 GHz ch 6, Pi = **10.42.0.1** |
| SDR | RTL-SDR (RTL2832U), OpenWebRX+ on :8073, bias-tee OFF |
| Clock | DS3231 RTC on I²C (`dtoverlay=i2c-rtc,ds3231`), NTP over Ethernet |

## Install

Everything is done from a Linux PC on the same network as the Pi, over SSH.
The scripts copy themselves to the Pi; git is not needed on the Pi.

### 1. What you need

- Raspberry Pi 4B, microSD card (16 GB or more), 5.1 V / 3 A power supply
- RTL-SDR dongle (RTL2832U) and antenna
- DS3231 RTC module on the I²C pins (for another chip, change `RTC_CHIP`
  at the top of `install.sh`)
- Ethernet cable to a router with internet (needed for the install)
- A Linux PC with `ssh`, `git` and an SSH key (`ssh-keygen -t ed25519` if
  you have none)

### 2. Flash the SD card

Use **Raspberry Pi Imager 2.x** (AppImage from raspberrypi.com/software,
not the old 1.8.5 from apt, see *If the Pi does not come up* below).

- Device: Raspberry Pi 4. OS: **Raspberry Pi OS Lite (64-bit)**, Trixie.
- Customisation:
  - hostname `raspi88`
  - username **`user`** (the scripts expect this name) and a password
  - SSH on, public-key login, paste your PC's public key
  - time zone and keyboard as you like
  - **Wi-Fi: leave empty.** wlan0 becomes the hotspot and `install.sh`
    deletes any Wi-Fi client profile it finds.

Before ejecting, open `user-data` on the card's boot partition. It must
contain `hostname: raspi88` and a `users:` block. If it is only comments,
see below.

### 3. First boot and find the Pi

Put the card in, connect Ethernet and the RTL-SDR, power on and wait about
two minutes. Find the Pi's IP in your router's DHCP list (name `raspi88`)
and, ideally, reserve it there. The examples below use `198.51.100.200`;
use your Pi's IP everywhere instead.

    ssh user@198.51.100.200

If that logs in, carry on.

### 4. Get the repo and set the passwords (on the PC)

    git clone https://github.com/fotografm/pi4-openwebrx-plus.git
    cd pi4-openwebrx-plus
    cp secrets.env.example secrets.env
    nano secrets.env

- `HOTSPOT_PSK`: Wi-Fi password for the hotspot, 8-63 characters
- `OWRX_ADMIN_PASSWORD`: password for the OpenWebRX+ admin pages (user `admin`)

`secrets.env` is ignored by git. Wi-Fi country (`DE`), SSID and channel are
set at the top of `install.sh`; change them there if needed.

### 5. Run the install (on the PC, from the repo folder)

    ssh user@198.51.100.200 'sudo apt update && sudo apt full-upgrade -y'
    ./deploy.sh 198.51.100.200
    ssh user@198.51.100.200 sudo reboot
    ./deploy.sh 198.51.100.200 install-owrx.sh

1. Updates the OS.
2. Base install: hotspot, RTC, landing / terminal / services pages,
   watchdog, journal.
3. Reboot: loads the RTC overlay, Wi-Fi country and any new kernel.
4. OpenWebRX+ (keep the dongle plugged in).

`deploy.sh` copies the repo (including `secrets.env`) to `~/pi4-openwebrx-plus`
on the Pi and runs the script there with sudo; it asks for your password if
sudo needs one. Both scripts are safe to re-run. `install-owrx.sh` writes
`/var/lib/openwebrx/settings.json` only on the first install.

If the Pi's IP was used by another device before, clear the old key first:
`ssh-keygen -R 198.51.100.200`.

### 6. Use it

- Join the Wi-Fi network **`raspi88`** with the `HOTSPOT_PSK` password,
  then open **http://10.42.0.1/** (landing page) in a browser.
- On the wired network: http://198.51.100.200/
- OpenWebRX+ is on port **8073**, user `admin` for its settings pages.

To change the hotspot password later, edit `secrets.env` and run
`./deploy.sh 198.51.100.200` again. To reset the OpenWebRX+ admin
password: `sudo openwebrx admin resetpassword admin` on the Pi.

### If the Pi does not come up

If the Pi boots but SSH never answers, Imager probably did not write the
settings: `user-data` on the card is the stock all-comments template, so
the Pi has no user and SSH is off (it looks dead). **Cause:** Ubuntu's apt
`rpi-imager` 1.8.5 does not know the Trixie image format
(`init_format: cloudinit-rpi`) and silently writes nothing. Re-flash with
Imager 2.x, or fix the card by hand on the PC, card mounted:

- write `user-data` by hand (hostname, `users:` block with `user`, your SSH
  key and a password hash),
- `touch bootfs/ssh`,
- if the card has booted once already, add a NEW `instance-id: <something>` to
  `meta-data`. **Hyphen, not underscore:** NoCloud ignores the stock
  `instance_id:` line (the cache says `nocloud`), and without a new id
  cloud-init will not run user-data again.

## Web pages

| Port | Page | Runs as |
|---|---|---|
| 80 | Landing: clock, badges (OpenWebRX+, dongle, RTC, power, internet, hotspot clients, Ethernet), buttons, Restart / Power off | user |
| 8073 | OpenWebRX+ | openwebrx |
| 8096 | Terminal (xterm.js, bundled, bright green) | user |
| 8098 | Services: start / stop / restart, live status | root |

Landing buttons open in new tabs: **OpenWebRX+**, **Terminal**,
**Services**, plus **Restart** and **Power off** (with confirm).

Every page shows the hostname first in bold green and has an
**A− 100% A+** size control bottom right (`static/textsize.js`, same as
raspi84/raspi20/ct168). Each page keeps its own size in the browser's
localStorage, which is separate per port, so it survives reloads, tab
closes and Pi reboots. Leave the browser zoom at 100 %: Brave/Chrome/Firefox
share one zoom for all ports of the same IP. The terminal grows its xterm
font instead of zooming. OpenWebRX+ is not our code, so it has neither
(decided: it stays unpatched).

## Clock

Order of trust: **NTP > RTC > browser.**

- **Boot:** when the RTC driver creates `/dev/rtc0`, a udev rule starts
  `rtc-hctosys.service` → `raspi-rtc load`: system time from the RTC, if
  the RTC holds a sane time (≥ 2026-01-01).
- **Online:** `rtc-save.timer` (3 min after boot, then every 30 min) →
  `raspi-rtc save`: writes the RTC **only when NTP is synchronised**.
- **Browser:** the landing page sends the laptop's time. The Pi uses it
  only when there is no NTP **and** the RTC is missing or not valid (flat
  coin cell). It never writes the RTC.
- A brand-new RTC (or one after a flat coin cell) reads 1970 and the kernel
  logs `rtc-ds1307 1-0068: hctosys: unable to read the hardware clock`;
  `hwclock -r` fails with "Invalid argument". Normal: the loader ignores it
  and the first NTP sync sets it (`sudo raspi-rtc save` does it at once).
- `fake-hwclock` is purged if present (Trixie Lite does not ship it). The Adafruit `hwclock-set` edit is **not** used
  (packaged file, an upgrade would undo it).
- Check: `sudo raspi-rtc status`, `sudo hwclock -r`, `sudo i2cdetect -y 1`
  (0x68 = `UU` when the driver has it; needs `i2c-dev`, loaded at boot by
  `/etc/modules-load.d/raspi88-i2c.conf`), `journalctl -t raspi-rtc`.

## OpenWebRX+

- luarvique PPA (`trixie`), version 1.2.130 at first install, admin `admin` / password from `secrets.env`.
- Profile `50` (default, same as raspi84's 49 MHz watch profile): centre
  50.02 MHz, 1.0 MS/s (49.52-50.52), start 49.85 NFM, step 5 kHz, gain 29.7
  (provisional).
- Profile `869`: 869.5 MHz, **2.0 MS/s** (2.048 / 2.4 break Meshtastic
  decoding), gain auto.
- **Bias-tee false on the device AND the profile.** Check with a page open:
  `pgrep -af rtl_connector` (no `-b`).
- DVB-T kernel driver blacklisted, USB autosuspend off for 0bda:2838.
- **Replug / swap the dongle:** OpenWebRX+ marks its source failed when the
  dongle is pulled during use and never retries. So plugging an RTL-SDR in
  (0bda:2838 or 0bda:2832) makes udev start `owrx-replug.service` →
  `/usr/local/sbin/owrx-replug`: wait 3 s, `systemctl restart openwebrx`.
  Skipped in the first 90 s after boot and when openwebrx was stopped on
  the Services page. No serial is pinned, so any RTL-SDR works. Log:
  `journalctl -t owrx-replug`. Files: `udev/99-raspi88-rtlsdr-replug.rules`,
  `udev/owrx-replug`, `systemd/owrx-replug.service`. Not covered: a dongle
  that stays plugged in but stops delivering data (seen once on raspi84;
  needs a USB port reset).
- `bot_ban_enabled: false`, so a laptop that reconnects a lot does not get a
  12 h IP ban.
- Always-on off: the dongle is only opened while a page is open.
- **Stop openwebrx before editing settings.json**: it rewrites the file on
  start.
- The log lines `The SDR source type "airspyhf" / "sdrplay" is not
  available` are normal (types that aren't installed).
- Live check without a browser: a small aiohttp ws client to
  `ws://127.0.0.1:8073/ws/` sending `SERVER DE CLIENT client=check.py
  type=receiver` + `dspcontrol start` starts the dongle; then
  `pgrep -af rtl_connector`.

## Networking

- NetworkManager `ipv4.method shared` on the hotspot: dnsmasq DHCP/DNS and
  NAT out of eth0 whenever eth0 has a default route.
- `nftables.service` stays disabled (its ruleset flush wipes NM's NAT rules).
- WPA2-PSK/CCMP, PMF off (brcmfmac AP mode is unreliable with WPA3/PMF).

## Gotchas

- **Metal case:** the onboard Wi-Fi antenna is inside it; range is enough
  for a laptop nearby.
- WPA2 hotspot passwords must be 8-63 characters (install.sh checks).
- Undervoltage shows as a red **Power** badge. Use a proper 5.1 V / 3 A
  supply; on raspi84 a USB-PD bank + decoy + buck caused it.
- Non-login SSH has no `/usr/sbin` in PATH: use `/usr/sbin/iw` etc.
- Locales de_DE / en_GB / en_US are generated (the desktop sends LC_* =
  de_DE over SSH).
- Persistent journal (100 MB) and a 15 s hardware watchdog: after a hang,
  `journalctl --list-boots`, `journalctl -b -1 -e`.
- The hotspot IP 10.42.0.1 is the same on every raspi box. SSH over it with
  `-o HostKeyAlias=198.51.100.200`.
- Never image the SD card over Wi-Fi; back up settings only.

## Update from GitHub (no git on the Pi)

    cd ~/pi4-openwebrx-plus && wget -qO- https://github.com/fotografm/pi4-openwebrx-plus/archive/refs/heads/main.tar.gz | tar xz --strip-components=1

`secrets.env` is not in the repo; the copy already on the Pi stays.

## Site addresses

No real IP addresses are kept in this repository: the examples use the
documentation ranges 192.0.2.x / 198.51.100.x / 203.0.113.x. Give your own
addresses on the command line, or copy `site.env.example` to `site.env` next
to the scripts and fill it in once. `site.env` is listed in `.gitignore`, so it
never ends up in git.
