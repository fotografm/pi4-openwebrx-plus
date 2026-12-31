# pi4-openwebrx-plus (raspi88)

Raspberry Pi 4 Statistical Spectrum Analyser and Signal Recorder with RTL-SDR
and Wi-Fi hotspot: a Raspberry Pi 4B in a metal case with an RTL-SDR dongle and
an RTC module. OpenWebRX+ runs the dongle; the statistical spectrum recorder
(port 8200) shares its samples, finds every signal in a band, gives its exact
carrier frequency and records it. A USB GPS (port 8201) sets the clock, logs the
track and puts every recording on a map. The Pi serves its own 2.4 GHz Wi-Fi hotspot;
a laptop joins it and uses the browser as the terminal. Ethernet is for programming and, when it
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
| GPS (optional) | u-blox 8 USB GPS (before: VK-162 G-Mouse, u-blox 7; both work), port 8201 |
| Power (optional) | Geekworm X1209 UPS HAT + 1-cell Li-ion pack, fed by a power bank or 12 V |

![Live page on PMR446: two signals at 446.044 and 446.181 MHz, bars with peak ticks, waterfall, signals table](docs/recorder-446.png)

## How it works

### The idea

A normal SDR receiver listens to one frequency at a time, or watches a fixed list of
channels. That misses carriers between channels, and a strong signal shows up on its
neighbouring channels too. This project instead watches **every 244 Hz slice ("bin") of
a whole band, four times a second**, works out the noise floor of each bin, and treats
anything that stands clearly above that floor as a signal, whether it carries speech,
data or nothing at all (a blank carrier). Neighbouring bins that are on together are
one signal, so each transmitter appears once, at its real carrier frequency.

Nothing judges whether a signal is "interesting": no squelch, no voice detection.
Every signal over the threshold is shown, logged and (with Recording ON) recorded.

### The signal path

    antenna
       │
    RTL-SDR dongle  ── USB ──►  rtl_connector (part of OpenWebRX+)
                                   │  raw I/Q samples, 1.0 MS/s
                   ┌───────────────┴────────────────┐
                   ▼                                ▼
            OpenWebRX+ (:8073)            recorder rec49_server.py (:8200)
            waterfall, demodulators,      read-only copy of the same samples
            its own web page              │
                                          ├─ FFT 4096 → 244 Hz bins, 0.25 s rows
                                          ├─ noise floor per bin, SNR per bin
                                          ├─ bins → signals (start / end rules)
                                          ├─ live page: bars, waterfall, tables
                                          └─ recording process rec49_rec.py
                                               ├─ 8 kHz FM channel per signal (3 slots)
                                               ├─ MP3 files + daily.mp3 (lame)
                                               └─ live sound to the browser

            gps_server.py (:8201) ── position of each recording, track, map, clock

**One dongle, shared.** An RTL-SDR can only be opened by one program. OpenWebRX+ owns
it; its `rtl_connector` hands the raw samples to OpenWebRX+ over a local TCP data port.
The recorder connects to that same data port and reads a copy. It never sends commands
to the dongle, so OpenWebRX+ keeps working normally and both run at the same time.
To change band, the recorder asks OpenWebRX+ to switch profile, exactly as OpenWebRX+'s
own profile menu does (this moves every OpenWebRX+ listener, as there is only one dongle).

### What the recorder does, four times a second

1. **Spectrum:** about 60 FFTs of 4096 points are averaged into one row of 244 Hz bins
   (about 820 bins across a 200 kHz band). Averaging makes the noise smooth, so a fixed
   threshold means the same thing everywhere.
2. **Noise floor:** for each bin, the floor is the **median of all bins in that row**
   (this follows a moving antenna at once, because wideband noise lifts every bin) plus
   that bin's **shape**: the dongle's passband ripple and any steady interference,
   learnt slowly from bins with nothing on them. Accepted birdies (see *Calibrate
   birdies*) raise the floor where they are.
3. **SNR** of each bin = its level minus its floor, in dB.
4. **Signals:** a signal **starts** when bins are **6 dB** over the floor and **ends**
   when they have been under **3 dB** for **1.5 s**. Bins over the end threshold that
   touch (gaps up to 1 kHz) are one signal. Its frequency is the power centre of its bins.
   Very short blips (under 0.5 s) are not logged.
5. **Overload check:** a very strong nearby transmitter overloads the dongle and makes
   false signals across the band. New signals that appear while that happens, and are
   much weaker, are marked "overload" and not recorded.
6. **Recording:** a new signal gets one of **3 recording slots**. The recording process
   cuts an 8 kHz channel around it, demodulates FM, filters the audio like OpenWebRX+'s
   NFM mode, and writes an MP3 that starts 0.1 s before the detection and ends 0.2 s
   after the carrier goes. Long signals are split into 5-minute parts.

### DC line and profile tuning

An RTL-SDR always shows a spike at its exact tuning frequency, the **DC line**: a small
DC offset in its I/Q samples, which the detector would see as a permanent carrier. A
strong signal also makes a weak **mirror image** at the same distance on the other side
of the tuning frequency. So each band's OpenWebRX+ profile is tuned **beside** the band,
not in its middle: the DC line and the mirror images then fall outside the band.

| Band | Profile centre | DC line |
|---|---|---|
| 49.80-50.00 MHz | 50.02 MHz | 20 kHz above the band |
| 446.00-446.20 MHz | 446.25 MHz | 50 kHz above the band |
| 70.00-70.50 MHz | 70.00 MHz (1.2 MS/s) | at the band's bottom edge |

The 4 m band is 500 kHz wide. At 1.0 MS/s, with the centre at 70.0 MHz, the dongle
would deliver only up to 70.5 MHz, right at its filter edge (and the recorder allows
only 45 %, 70.45 MHz). So the `70` profile runs at **1.2 MS/s** with the centre at
**70.000 MHz**: the DC line sits at the band's bottom edge (the detector ignores ±3 kHz
around it, `dc_guard_hz`), mirror images of signals in the band fall below 70.0, outside
it, and the band reaches 0.5 MHz = 42 % of the sample rate. **Measured** (2026-12-21,
antenna noise, 25 kHz steps relative to the centre region): flat within about ±1.5 dB
from 70.000 to 70.525 MHz, then -2 to -2.5 dB at 70.525-70.6 (and -2.4 to -3.5 dB below
69.5 on the other side). So the whole band, including 70.450, is inside the flat part.
Before 2026-12-21 the profile was centred at 70.25 MHz (1.0 MS/s), with the DC line in
the middle of the band.

**For a new band:** tune its profile so the band sits to one side of the centre, clear
of the DC line by a few tens of kHz, and within about ±45 % of the sample rate (the
recorder checks this).

### Reading the live page (port 8200)

- **Status bar, top row (readouts):** GPS lock and satellites; **Floor** (the band's
  median level, dB); **Signals** (how many are on now); **REC** (recordings running /
  slots); the state (RUNNING, WARMUP while the floor shape is learnt after a start, band
  switch or gain change, SWITCHING, PAUSED when OpenWebRX+ is on a profile with no band,
  NO SDR). In the centre the **Band** dropdown and the bin width; on the right **CPU**
  and, with the UPS HAT, **Battery** (voltage and time left).
- **Status bar, second row (controls):** **Gain** (saved into the band's OpenWebRX+
  profile), **Recording ON/OFF**, **Sound** on/off with volume (hear the signals being
  recorded), **Recordings** (opens the recordings page), **Calibrate birdies**.
- **Bar graph:** one bar per kHz across the band. The height is the SNR of the strongest
  244 Hz bin in that kHz, coloured by SNR. A white tick holds each bar's peak for 2 s.
  The **green dashed line** is the start threshold (6 dB), the **orange** one the end
  threshold (3 dB). **Purple strips** mark accepted birdies. A **red triangle** above a
  signal means it is being recorded (green = heard only, with Recording OFF). Hover for
  the frequency.
- **Waterfall:** the last 30 s, newest at the top, one line every 0.25 s, at the full
  244 Hz resolution and lined up under the bars. Dark blue = floor, then green, yellow
  and white up to 30 dB SNR. A blank carrier is a thin straight line; FM speech is a
  wider band that comes and goes.
- **Signals now:** each signal that is on: its frequency (median over its life and now),
  SNR now and maximum, how long it has been on, and its recording state (REC, REC p2,
  listen, capped, overload).
- **Recent signals:** signals of this band that have ended: time, frequency, length,
  maximum and mean SNR.

### Software modules

**In this repository** (Python 3, all web servers use aiohttp):

| File | What it does |
|---|---|
| `rec49_server.py` | The recorder's main process (port 8200): reads the samples from OpenWebRX+'s connector, FFT and noise floor, finds signals, overload and birdie rules, talks to OpenWebRX+ (band and gain), serves the live page, the recordings page and their API, starts the recording process |
| `rec49_rec.py` | The recording process (its own CPU core): keeps the last moments of samples, demodulates up to 3 signals at once, writes MP3 parts through `lame`, mixes the live sound |
| `rec49_dsp.py` | The signal processing for recording (numpy only): shared fast-convolution channelizer, 8 kHz channel filter, FM discriminator, OpenWebRX+-style audio filter |
| `rec49_store.py` | Recordings on disk: file names, `index.jsonl`, the joined `daily.mp3`, deleting, saving parts left open by a power cut |
| `gps_server.py` | GPS + map (port 8201): reads the USB GPS (pyserial, NMEA), sets the clock without internet, logs the track (JSONL + GPX), serves the map with a local tile cache |
| `ups_batt.py` | Reads the UPS HAT's battery gauge (I²C, smbus2) and the input-power pin: voltage and time left, for the landing page and the recorder |
| `landing_server.py` | Landing page (port 80): status badges, buttons to every page, Restart / Power off |
| `services_server.py` | Services page (port 8098, runs as root): start / stop / restart the services, clock, power |
| `terminal_server.py` | Browser terminal (port 8096): a shell in the browser through xterm.js |
| `templates/` | The HTML pages (`rec49.html` live page, `rec49-recordings.html`, `gps-map.html`, `landing.html`, `services.html`, `terminal.html`) |
| `static/` | Shared style, the A−/A+ text-size control, bundled xterm.js and Leaflet (no internet needed) |
| `config/` | Default settings: `rec49-settings.json` (bands, thresholds, recording), `owrx-settings.json` (first OpenWebRX+ setup) |
| `systemd/`, `udev/`, `rtc/` | Services, dongle replug handling (restarts OpenWebRX+ when an RTL-SDR is plugged in), RTC load / save |
| `install*.sh`, `deploy.sh` | Install scripts (run on the Pi) and the copy-and-run helper (run on the PC) |

**From outside** (installed by the scripts):

| Software | Used for |
|---|---|
| OpenWebRX+ (luarvique packages) with `rtl_connector` / `rtl-sdr` | Owns the dongle, waterfall and listening in the browser, band profiles |
| Python 3: `aiohttp`, `numpy`, `smbus2`, `pyserial` | Web servers, signal processing, battery gauge, GPS |
| `lame` | MP3 encoding |
| NetworkManager | The Wi-Fi hotspot and its DHCP / NAT |
| systemd | Running and restarting every service, the hardware watchdog |
| Leaflet 1.9.4, xterm.js (bundled) | The map and the browser terminal |
| OpenStreetMap tiles | Map background, cached on the Pi for use without internet |


## Install

Everything is done from a Linux PC on the same network as the Pi, over SSH.
The scripts copy themselves to the Pi; git is not needed on the Pi.

### 1. What you need

- Raspberry Pi 4B, microSD card (16 GB or more), 5.1 V / 3 A power supply
- RTL-SDR dongle (RTL2832U) and antenna
- DS3231 RTC module on the I²C pins (for another chip, change `RTC_CHIP`
  at the top of `install.sh`)
- Optional: a USB GPS (u-blox, e.g. VK-162) and a Geekworm X1209 UPS HAT with a battery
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
    ./deploy.sh 198.51.100.200 install-rec49.sh
    ./deploy.sh 198.51.100.200 install-gps.sh

1. Updates the OS.
2. Base install: hotspot, RTC, landing / terminal / services pages,
   watchdog, journal.
3. Reboot: loads the RTC overlay, Wi-Fi country and any new kernel.
4. OpenWebRX+ (keep the dongle plugged in).
5. Optional: the statistical spectrum recorder (port 8200, see below). Installs
   `python3-numpy` + `lame` and turns on OpenWebRX+ always-on.
6. Optional: GPS + map (port 8201, see below). Installs `python3-serial`.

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
| 80 | Landing: clock, badges (OpenWebRX+, dongle, GPS lock + satellites, RTC, power, internet, hotspot clients, Ethernet), buttons, Restart / Power off | user |
| 8073 | OpenWebRX+ | openwebrx |
| 8096 | Terminal (xterm.js, bundled, bright green) | user |
| 8098 | Services: start / stop / restart, live status | root |
| 8200 | Statistical spectrum recorder: live bins, signals; `/recordings` (optional, `install-rec49.sh`) | user |
| 8201 | GPS + map: GPS status, track, recordings on the map (optional, `install-gps.sh`) | user |

Landing buttons open in new tabs: **Statistical spectrum recorder**, **OpenWebRX+**,
**Recordings**, **Map**, **Terminal**, **Services**, plus **Restart** and **Power off** (with confirm).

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
- **GPS (no NTP):** `gps_server.py` sets the clock from a valid GPS fix when it is
  more than 5 s off (at most every 5 min), then writes the RTC with
  `raspi-rtc save-gps`; with the clock already right it still writes the RTC from
  GPS every 30 min. With NTP synchronised the GPS never touches the clock.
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
- Always-on: off after `install-owrx.sh` (the dongle is only opened while a
  page is open); `install-rec49.sh` turns it on, because the recorder needs
  the dongle running with no browser open. It also writes `bias_tee: false`
  into every profile that lacks it (a profile made in the admin pages has no
  `bias_tee` key).
- Profile `446`: 446.25 MHz, 1.0 MS/s, NFM from 446.100, for the recorder's
  PMR446 band (made in the admin pages).
- Profile `70`: 70.00 MHz, 1.2 MS/s (was 70.25 MHz at 1.0 MS/s, first 70.4 MHz at 2.4 MS/s), NFM from 70.360, for the recorder's 4 m
  band (made in the admin pages).
- **Stop openwebrx before editing settings.json**: it rewrites the file on
  start.
- The log lines `The SDR source type "airspyhf" / "sdrplay" is not
  available` are normal (types that aren't installed).
- Live check without a browser: a small aiohttp ws client to
  `ws://127.0.0.1:8073/ws/` sending `SERVER DE CLIENT client=check.py
  type=receiver` + `dspcontrol start` starts the dongle; then
  `pgrep -af rtl_connector`.

## Statistical spectrum recorder (port 8200)

Watches one band at a time for any signal, blank carriers included, with no
judgement about modulation, and reports its exact carrier frequency. Bands:

| Band | OpenWebRX+ profile | Profile tuning |
|---|---|---|
| 49.80-50.00 MHz | `50` | 50.02 MHz, 1.0 MS/s |
| 446.00-446.20 MHz (PMR446) | `446` | 446.25 MHz, 1.0 MS/s |
| 70.00-70.50 MHz (4 m) | `70` | 70.00 MHz, 1.2 MS/s |

Each band = one OpenWebRX+ profile (matched by profile name). The DC line and
the dongle's mirror images of the band fall outside it in the `50` and `446`
profiles. In `70` the DC line is at the band's bottom edge, 70.000 MHz (the detector
skips ±3 kHz around it, `dc_guard_hz`), and mirror images fall below the band (see
*DC line and profile tuning*). Bins there are 293 Hz (1.2 MS/s / 4096). At 2.4 MS/s
(the profile's first setting) the recorder used about 37 % of a core; at 1.0 MS/s
about 19 %, like the other bands; 1.2 MS/s should cost about a fifth more than 1.0 (not measured).
Note: `ps` keeps showing the connector's first `-s` (sample rate) and `-f` after a
profile switch; OpenWebRX+ changes both through the control port. The recorder takes
the real values from OpenWebRX+'s websocket config.
**Built:** live detection, MP3 recording of every signal, birdie calibration,
overload rules, live sound, GPS position of every recording (port 8201).

- **Samples:** a read-only tap on OpenWebRX+'s `rtl_connector` DATA port
  (127.0.0.1, port read from `ps` at every connect; it changes at every
  connector start). The CONTROL port is never touched, so the recorder cannot
  retune or change gain directly. OpenWebRX+ keeps running and its
  waterfall never stops. A reader thread drains the connector at full speed and
  drops only whole 8-byte samples when the recorder falls behind (counted in
  `/api/status` as `dropped`; no longer shown on the page), never back-pressure onto OpenWebRX+.
- **Tuning:** a profile switch retunes through the control port and does not
  show in the connector's command line, so one websocket to OpenWebRX+ stays
  open and reads its config and profile list. It shows as one extra listener
  in OpenWebRX+. The recorder follows whichever band OpenWebRX+ is on; a
  profile with no band (869, 128, 135 ...) = **PAUSED**.
- **Band dropdown** (status line): picking a band sends OpenWebRX+ one
  `selectprofile` for that band's profile, the same message as OpenWebRX+'s own
  profile menu. **It moves every OpenWebRX+ listener too** (one dongle). That is
  the only message besides the handshake the recorder ever sends. After a
  switch: SWITCHING, then about 10 s WARMUP (new floor shape), then
  RUNNING. Picking a profile in OpenWebRX+ itself moves the recorder the same way.
  Note: OpenWebRX+ sends a config's profile before its new frequency, so the
  recorder shows SWITCHING (not PAUSED) for that moment.
- **Gain dropdown** (status line): the R820T2's fixed gain steps (0.0 ... 49.6 dB;
  no "auto", which would change the level under the detector unseen). Picking
  one saves `rf_gain` into the **current band's OpenWebRX+ profile** through
  OpenWebRX+'s own admin form: the recorder logs in as `admin` with
  `OWRX_ADMIN_PASSWORD` from `secrets.env` on the Pi (read at that moment,
  never sent to the browser or logged), posts, and logs out. OpenWebRX+ applies
  it **live** (no restart) and keeps it; every OpenWebRX+ listener hears it.
  The recorder then warms up again (about 10 s) at the new level. The dropdown
  shows the step nearest to the profile's value (30.0 shows as 29.7).
  - **The admin form deletes every optional profile setting missing from a
    post.** So a save always sends `rf_gain` + `bias_tee=false`, is refused if
    the profile has any other optional setting (`ppm`, `lfo_offset`,
    `waterfall_levels` ...: then use the admin pages), and the profile is
    compared before/after: any other change is shown as an error.
  - aiohttp drops cookies from an IP host such as 127.0.0.1 unless the cookie
    jar is `CookieJar(unsafe=True)`: without it the login cookie is lost and
    OpenWebRX+ redirects the save to `/login`.
- **Detection,** every 0.25 s row:
  - FFT 4096 at 1.0 MS/s = 244 Hz bins (~820 in the band), about 60 frames
    averaged per row, so a fixed threshold means the same everywhere.
  - Floor per bin = **median of all band bins in the same row** (follows a
    moving antenna at once; wideband noise lifts every bin, so it is never a
    signal) + the bin's **shape** (passband ripple, birdies), learnt slowly
    (5 min) only from bins with nothing on or near them.
  - **The shape is never learnt under a tracked signal,** but it is learnt fast
    (`relearn_tau_s` 2 s) under anything that is a floor error, so a wrong shape
    cannot lock itself in:
    - bins over the end threshold that belong to no signal (they never reached
      the start threshold);
    - a "signal" wider than any real one (`max_sig_hz` 25 kHz) and under
      `strong_db` (20 dB) for `wide_relearn_s` (3 s);
    - a "signal" on for `weak_s` (30 s) whose level averages under the start
      threshold.
    Real signals are not touched (tested: 7 dB carrier held, 60 dB transmitter
    tracked).
  - **Floor jump:** if the band floor jumps by 3 dB or more within a second
    (`floor_jump_db`: antenna unplugged), the shape is cleared and WARMUP starts
    again, except while any bin is `strong_db` over the median: a strong nearby
    transmitter lifts the whole band, and that is not an antenna change.
  - **Overload products:** a new signal that starts while some bin is 60 dB or
    more over the floor (`ovl_strong_db`) and is itself 40 dB or more weaker
    (`ovl_below_db`) is logged with `"overload": true` but not recorded (page:
    "overload" in the rec column). A very strong nearby transmitter overloads the
    dongle and makes false signals across the band.
    A second rule catches the products the 40 dB rule misses (a 79 dB own
    transmission made 20-53 dB products at 70.00, 70.06, 70.10 and 70.18 MHz):
    while at least 0.1 % of the row's samples are at the ADC's full scale
    (`ovl_clip_pct`), a new signal more than 6 dB under the strongest
    (`ovl_clip_db`) is an overload product too. The clip % is still measured
    (`clip_pct` in the live message) but no longer shown on the page.
  - **Birdies:** each band has a list of accepted birdies
    `[freq_hz, half_width_hz, level_db, note]`. Over ±half width the floor is at
    least the birdie's level + 1 dB (`birdie_margin_db`), so the bars there drop
    to zero and only a signal 6 dB over the birdie starts a recording.
  - Two scales: one bin (blank carriers) and 3 kHz smoothed (voice FM).
  - Start at **6 dB** over the floor, end below **3 dB** for **1.5 s**;
    shorter than **0.5 s** is not logged.
  - Bins over the end threshold that touch (gaps up to 1 kHz) are **one
    signal**, so a strong signal never shows on its neighbours. Frequency =
    power centroid of its bins (exact for a carrier, the centre of FM), median
    over the signal's life.
- **Page:** heading "STATISTICAL SPECTRUM RECORDER"; state (RUNNING /
  SWITCHING / SETTING GAIN / WARMUP / PAUSED / NO SDR), floor, band dropdown,
  gain dropdown, CPU; **Recording ON/OFF** (see Recording); **Sound on/off + volume** (live sound of the signals
  being recorded, see below); 200 bars of 1 kHz (`bar_hz`; strongest bin in each, coloured by SNR,
  peak-hold ticks that fall back within 2 s, threshold lines, hover for frequency); 30 s waterfall of the
  244 Hz bins; signals now; recent signals of the current band. Green dashed
  line = start threshold, orange = end threshold, purple strip = accepted birdie.
- **Calibrate birdies** (button in the status line): a panel for the current band.
  "Scan 2 min" (`birdie_scan_s`) measures every bin's raw level over the band
  median (no learnt shape) while detection carries on; bins averaging ≥ 1.5 dB,
  grouped within 1 kHz, are listed with level, % of the time over 3 dB, max,
  width and drift. Peaks ≥ 2.5 dB and present ≥ 20 % come ticked. "Save ticked"
  writes them into the band's `birdies` in `~/.config/rec49/settings.json`
  (old file kept as `settings.json.bak`) and applies them at once. Each birdie
  covers its whole measured width + 0.5 kHz each side (at least ±1 kHz), at its
  90th-percentile level, so a wide, wobbling hump (e.g. a USB cable radiating
  next to the antenna) is covered too. A ticked peak replaces a saved birdie it
  overlaps. ✕ removes a saved one. A scan can start in RUNNING or WARMUP (it uses
  the raw level, not the learnt shape) and is cancelled only by a band switch or
  gain change (not by a floor jump: when portable the floor jumps often). Scan
  with the antenna connected, at the gain you use, and untick real transmitters.
- **Status bar layout:** row 1 = readouts: GPS, Floor, Signals, REC, state on the left;
  **Band** dropdown (with the bin width) in the centre; CPU and **Battery** pinned to the
  right edge, like a laptop. Row 2 = settings and controls: Gain, Recording ON/OFF, Sound +
  volume, Recordings, Calibrate birdies. Page width up to 1300 px; on a phone the chips wrap.
- **Browser load:** the page gets about 4 updates a second (~18 KB/s). The waterfall
  scrolls and paints only the new row (colours from a ready-made table), theme colours
  are looked up once, and a **hidden tab draws nothing** (it keeps the data and redraws
  once when shown again; live sound keeps playing). Measured in a test browser: about
  5 % of a core, against about 10 % before (2026-12-20).
- **GPS chip** first in the status line: lock YES (green) / NO (red) and satellites
  used / in view, from the GPS service (no position on this page). Frequency-axis
  labels are spaced by the canvas width (20, 40, 100 or 200 kHz), so they stay
  readable on a phone.
- **Recording** (own process `rec49_rec.py`, so it has its own core):
  - **Recording ON/OFF button** on the live page (green = on, like Sound on; amber = off), for
    everyone, saved as `record` in the settings file so it survives restarts.
    **Off:** signals are still detected, logged and shown, and the live sound still
    plays (the slots keep demodulating, shown as "listen" and a green marker), but no
    MP3 is written. Switching closes what is running (a recording made so far is
    kept if 1 s or longer), then every signal still on is picked up again at once
    (recorded, or heard when off), a capped long carrier too. Disk under 2 GB works the same way (listen only).
  - The detector keeps the last moments of raw samples. A new signal gets one of
    **3 slots**; its recording starts **0.1 s before** the detection (`pre_s`;
    1 s gave about 1.5 s of hiss in front of every recording).
  - **End:** a signal only ends after its carrier has been gone `hang_s` (1.5 s),
    which left 1.5 s of noise at the end of every recording. The recording
    process holds the audio back `hang_s` + 1 s before it goes to lame and, at the
    stop, cuts it **`tail_s` (0.2 s) after the last 0.25 s row the carrier was on**
    (by stream sample count). 5-minute part ends are not cut.
  - Demodulation (`rec49_dsp.py`, numpy only): one shared fast-convolution
    channelizer (8000-point FFT, 25 % overlap; its spectra of the last 1.5 s
    are kept, so a new slot starts in the past on the same blocks), then per
    slot an **8 kHz channel** (`chan_hz`; a busy PMR neighbour 12.5 kHz away is
    ~44 dB down) to 24 kS/s, FM discriminator, then one audio filter with
    **OpenWebRX+'s NFM audio response** (pycsdr NfmDeemphasis measured on the Pi:
    300 Hz high-pass for CTCSS, -3.5 dB at 2 kHz, -9 dB at 3 kHz, cut above 3.5 kHz;
    the first design tilted more and sounded duller), 12 kS/s. No squelch (a blank
    carrier records as near silence), no level normalisation.
  - The channel filter is windowed in time to the 25 % overlap and made causal,
    so it never wraps around a block (it did: a strong signal near the channel
    edge then gave a buzz at the 166.7 Hz block rate).
  - **The channel follows the signal:** the first frequency can be kHz off (a
    cheap transmitter's key-up chirp), so whenever the median of the signal's
    last 8 rows (2 s) moves more than `retune_hz` (1 kHz; 300 Hz re-centred voice FM ~10 times in 10 s, each a click) from the channel
    centre, the recording re-centres on it (one click).
  - **MP3** through `lame`: 32 kbps CBR mono 12 kHz (~14 MB per hour of audio).
  - Ends with the signal (incl. the 1.5 s hang). **Shorter than 1 s
    (`rec_min_s`) = not kept.** Long signals: **5-minute parts** (`_p2`, `_p3`),
    **at most 3** on the 49 MHz band (`max_parts`), then "capped" (logged only) until gone **60 s** (`rearm_s`);
    a new signal on that frequency within 60 s is capped too only if its level
    is within **8 dB** of the carrier's (`rearm_db`), so a different station on
    the same channel is recorded.
    **No cap on 446 and 70** (band setting `"max_parts": 0`): no all-day
    carriers there, and long overs in a contact must not be cut off; parts
    simply continue.
    All slots busy: a new signal takes the slot of one recording for more than
    5 minutes. The signal that gives its slot away is capped for **its own
    life only**; that cap is not remembered when it ends.
  - Band switch, gain change or a new connector session closes every recording.
  - **Leaving RUNNING** (PAUSED on a profile with no band, SWITCHING, NO DATA) also
    forgets the signals that were on. Slots are only given when a signal starts, so a
    carrier kept over a visit to 868 MHz used to come back with no slot: no recording
    and no live sound until Recording was switched off and on (fixed 2026-12-21).
  - **Under 2 GB free (`min_free_gb`): no new recordings**, the page says why;
    detection and the log carry on.
  - **Service stop** closes open recordings properly (unit `KillMode=mixed`:
    SIGTERM only to the server, which tells the recording process to finish).
  - **Power cut / kill:** each open part has a sidecar `.rec-*.json`; the next
    start saves what the part holds (`"salvaged": true` in the index).
  - Cost on the Pi 4: the recording process about 15-30 % of one core while
    recording (most of it the shared FFT), nothing when idle.
- **Files:** `~/rec49/rec/<band>/<YYYY-MM-DD>/`
  - `HH-MM-SS_<MHz>.mp3`, named by the start time and the measured frequency
    (6 decimals); `_p2`, `_p3` for later parts.
  - `index.jsonl`: one line per MP3 (time, frequency, length, part, SNR max/mean).
  - `daily.mp3` + `daily.json`: every recording of that band and day in the
    order they finished, a 0.25 s 2525 Hz beep before each, and where each one
    starts. Frame concatenation (CBR, the LAME Info frame left out), so nothing
    is re-encoded.
  - Kept until deleted on the recordings page; deleting rebuilds `daily.mp3`
    from what is left, deleting a whole day removes its folder.
- **Recordings page** `:8200/recordings` (landing button **Recordings**, link on
  the live page):
  - band (or all bands) and day selectors, newest first
  - daily recording per band with **"playing HH:MM:SS · MHz"** and the playing
    recording highlighted; click a time to jump there
  - ▶ per recording (player made on click and started by that one click, also on a slow link such as the hotspot; the list never redraws under a player that is still loading), one player at a time, place kept
    over reloads
  - delete one (✕), selected (ticks) or the whole day
  - new recordings refresh the list by themselves, but never under a playing
    player (a "New recordings" bar instead)
  - Delete = `POST /api/rec/delete` with header `X-Delete: 1`, no password (as the
    Services page). Files served at `/rec/...` with range requests.
- **Live page:** chip **REC n/3**, "rec" column (REC, REC p2, capped), red
  triangle over each signal being recorded.
- **Log:** ended signals in `~/rec49/log/YYYY-MM-DD.jsonl` (time, band, freq,
  duration, max and mean SNR, `rec` = parts kept; lines without `band` are 49 MHz).
- **Settings:** `~/.config/rec49/settings.json` (made from
  `config/rec49-settings.json` on first start; missing keys come from there).
  Edit with nano, then restart the recorder on the Services page.
  `bands`: list of `{id, name, profile, lo_hz, hi_hz, ignore}`; `profile` is
  the OpenWebRX+ profile name, and that profile's tuning must cover
  `lo_hz`-`hi_hz` within ±45 % of its sample rate. `ignore` (per band):
  `[[freq_hz, half_width_hz, "note"], ...]`. `ppm`: frequency correction
  (+ = the dongle reads low). Floor: `shape_tau_s`, `floor_jump_db`, `weak_s`,
  `relearn_tau_s`, `max_sig_hz`, `wide_relearn_s`, `strong_db`, `ovl_strong_db`, `ovl_below_db`. Birdies: `birdie_scan_s`, `birdie_margin_db`, per band
  `birdies` (set from the page). Recording: `record`, `rec_slots`, `pre_s`, `tail_s`,
  `rec_min_s`, `part_s`, `max_parts`, `rearm_s`, `chan_hz` (a band may have
  its own), `mp3_kbps`, `min_free_gb`.
- Files: `rec49_server.py`, `rec49_rec.py`, `rec49_dsp.py`, `rec49_store.py`,
  `templates/rec49.html`, `templates/rec49-recordings.html`,
  `config/rec49-settings.json`, `systemd/pi4owrx-rec49.service`,
  `install-rec49.sh` (installs `python3-numpy` + `lame`).
- Landing button **Statistical spectrum recorder** ("Live bins · port 8200", no band
  names), **Recordings** (`:8200/recordings`); Services page row **Recorder**
  (unit `pi4owrx-rec49`).
- Cost on the Pi 4: detection about 15-20 % of one core, always.

### Live sound

- The **Sound** button in the live page's status line plays the signals that are
  being **recorded** (up to 3 at once, mixed; overload products, capped long carriers
  and signals beyond 3 slots are not heard). With **Recording OFF** there is no
  15-minute cap: nothing is saved, so a long carrier keeps playing; it only gives
  up its slot when all 3 are busy and a new signal arrives. The volume slider goes from 0 to 200 %. Both settings are
  remembered per browser. A remembered "on" needs one click on the page after a reload
  (browsers only start sound after a click).
- **Sent at once, gated per slot** (5 ms fade in/out). Nothing is sent when nothing is on:
  - **Envelope squelch** for strong signals: FM has a constant envelope whatever the
    modulation, noise does not. `v = var(|z|²) / mean(|z|²)²` of the channel samples is
    about 1.0 on noise and near 0 on a clean carrier (smoothed over 30 ms; opens under
    0.45, about 6 dB SNR in the 8 kHz channel; closes over 0.65). A strong carrier that
    drops is cut at once.
  - **Weak signals** (under the noise in the 8 kHz channel, but seen by the detector in
    its 244 Hz bins, which is about 15 dB more sensitive) follow the detector's latest
    row verdict straight away. Cost: a short hiss tail at the end of a weak signal.
  - A cut looks the same as a strong signal **fading** to weak. So when the detector
    still says "on" for a whole row after a cut, the cut is undone and the signal plays
    on as a weak one (about 0.5 s gap on a slow fade).
  - The 0.1 s pre-roll is in the recording only, not in the live sound. Recordings keep
    their 1.5 s hang tail; the live sound does not play it.
- **About 0.15 s behind real time:** 40 ms blocks + a 0.1 s jitter buffer in the browser.
  The browser keeps the queue short: over 0.2 s it plays 6 % fast until back, over 0.4 s
  (a stall dumped a backlog) it drops the block, so the delay cannot creep up.
  12 kS/s 16-bit, about 24 kB/s per listener, only while a recorded signal is on.
- How: `rec49_rec.py` gets `('iq', bytes, n_end)` and `('gate', n, {slot: open})`
  from the detector, mixes in `LiveAudio`, and sends `('audio', int16 bytes)` back on a
  second pipe; the server sends these as binary websocket messages to pages that asked
  with `{"type": "audio", "on": true}`.

### Design decisions and lessons learned

How it got to this design (December 2026), for anyone changing it:

- **Share the dongle, don't take it.** One RTL-SDR can only be opened once. Our own
  engine with OpenWebRX+ stopped would have made the waterfall vanish whenever
  recording; tapping OpenWebRX+'s waterfall websocket (as another project did) loses
  the first second of every transmission and limits how many signals can be
  demodulated. The raw-sample tap on the connector's DATA port gives full IQ, any
  number of channels and a pre-roll ring, with OpenWebRX+ untouched. Only whole 8-byte
  samples may be dropped, or I/Q swap and everything after is garbage.
- **Bins, not fixed channels.** Fixed channel monitors show one strong signal on its
  neighbours too, and miss carriers between channels. 244 Hz bins, grouped into
  signals by contiguity, give one entry per signal and its real carrier frequency.
- **Floor = the row's band median + a learnt shape.** The median follows a moving
  antenna instantly (no time constant to tune). The shape (dongle ripple, birdies)
  changes slowly. **Lesson: a learnt shape must never be able to protect itself.**
  The first version froze the shape under anything above the end threshold; after the
  antenna was unplugged, or after a very strong transmitter lifted the whole band,
  the old shape left phantom "signals" 3-9 dB high that never ended and were recorded
  for ever. Now the shape is only frozen under signals actually being tracked, and is
  relearnt fast under anything that can only be a floor error (see Detection).
- **Floor jumps vs strong transmitters.** A sudden band-wide rise means an antenna
  change (re-warm) **unless** something very strong is on: a 79 dB local transmitter
  raised the band floor 5 dB, triggered the re-warm and killed its own recording.
- **ADC overload is real, and OpenWebRX+ hides it.** That transmitter put 74 % of the
  8-bit samples at full scale. OpenWebRX+'s waterfall and audio still looked clean,
  but the clipping makes intermodulation products all over the band (20+ false
  "signals" per transmission). Hence the overload rules (60 dB / 40 dB below, and
  anything 6 dB under the strongest while the ADC clips).
- **A cap must not outlive the reason for it (70.36 QSO, 2026-12-19).** During a
  contact on 70.36 the own 79 dB transmissions made overload products that filled
  all 3 slots, so the long 70.36 "signal" gave its slot away and was capped. Every
  later over on 70.36 came back within 60 s of the last, matched the capped
  frequency and was capped again, so the channel stayed silent for 13 minutes
  until Recording was switched off and on. Fixes: a slot-taken cap ends with its
  signal, a re-armed cap also needs the same level (±8 dB), and the ADC-clip
  overload rule keeps the products out of the slots.
- **Birdies: measure, then let a human decide.** Antenna off showed none in
  49.80-50.00; with the outdoor antenna there were: 49.99998 MHz (probably the Pi's
  25 MHz Ethernet clock x2, not yet proven) and a **comb spaced exactly 30.518 kHz**
  (49.813, 49.8435, 49.874, 49.9045, 49.935: one external switching source; the
  "steady weak carrier near 49.875" seen for months is its strongest tooth). A scan
  can't tell a birdie from a real steady carrier, so the scan only proposes and the
  user ticks. 446 MHz showed no birdies, so it has none.
- **Key-up chirp.** A cheap transmitter can start several kHz off and settle. With the
  channel fixed at the first row's frequency, the strong test signal recorded as pure
  buzz. Fix: the channel follows the signal (re-centre beyond 1 kHz; 300 Hz made voice
  FM re-centre ~10 times in 10 s, each a click).
- **Block-rate buzz.** A fast-convolution channelizer whose filter is longer than the
  overlap wraps around each block: a strong signal near the channel edge gave a buzz
  at the 166.7 Hz block rate. The filter is now windowed to the overlap and causal.
- **Sound like OpenWebRX+.** Our first audio sounded muffled. Measured on the same
  transmissions (raw capture + a second OpenWebRX+ listener recording its audio), our
  de-emphasis tilted more (energy in 300 Hz-1 kHz / 1-2 kHz / 2-3 kHz: 80/16/5 % vs OpenWebRX+
  67/25/8 %). The audio filter now copies OpenWebRX+'s measured NFM response.
  OpenWebRX+ also has AGC (about 8 dB louder speech, smaller loud/quiet spread);
  **deliberately not copied**, so recordings keep the real modulation level.
- **Pre-roll 0.1 s,** not 1-2 s: detection takes 0.25 s, so a long pre-roll only
  adds hiss in front of every recording.
- **Recording is a switch, not a requirement.** Watching and listening without
  filling the disk is useful (testing, a known busy band), so recording off keeps
  the slots running for the live sound and only stops writing.
- **Live sound: low delay first.** The first version held the audio until the detector
  had judged its 0.25 s row, and the browser queue had no catch-up. That was 0.5–2 s behind
  OpenWebRX+, and the delay grew after every hiccup. Now an envelope squelch gates strong
  signals at once and the detector's latest verdict covers weak ones (see Live sound).
- **Test with the real thing.** Every DSP bug here passed synthetic tests and only
  showed on real signals; the method that found them was to capture the raw samples of
  a real transmission and replay them through the code, next to OpenWebRX+'s own audio.
- **Small traps:** aiohttp drops cookies from an IP host unless
  `CookieJar(unsafe=True)`; OpenWebRX+'s admin form deletes optional profile settings
  missing from a post; Raspberry Pi Imager can set the wrong time zone (recordings
  are named by local time); on a Pi 4 every USB 2 device shares one bus whichever
  socket it is in, so distance (an extension cable) is what reduces the Pi's
  interference into the dongle, not the socket colour.

## GPS + map (port 8201)

`gps_server.py` (service `pi4owrx-gps`, `install-gps.sh`) owns the GPS: a
**u-blox 8** USB dongle (`1546:01a8`, GPS + BeiDou) on `/dev/ttyACM0`. The earlier
**VK-162 G-Mouse** (u-blox 7, `1546:01a7`, external puck) still works; its cable
radiated noise bars into the spectrum. No driver to install for either
(kernel `cdc_acm`). With both plugged in, the u-blox 8 is used.

- **u-blox 8 stick with a built-in antenna:** the flat antenna side must face the
  sky, and it has no backup battery: every power-up is a cold start.
  Its birdies are much weaker than the VK-162's, but it does not work well indoors.

- **Read directly with pyserial, no gpsd** (raspi80/cardscan lesson: gpsd needed a
  start delay and a hot-plug restart). Unplug / plug back in is handled: the
  reader looks for `/dev/serial/by-id/usb-u-blox*` every 3 s.
- **Status line** on the map page: **GPS lock YES (green) / NO (red)**, satellites
  used / in view (GGA / GSV), antenna (u-blox `ANTSTATUS`), position + HDOP,
  speed, altitude, clock state. The **landing page** shows only lock + satellites,
  **never the position** (`/api/badge`).
- **Recordings:** the server writes the fix to `/dev/shm/raspi88-gps.json` every
  second; the recorder takes lat/lon from it when a recording (or a 5-minute part)
  starts, if the fix is under 5 s old, and keeps them in the day's `index.jsonl`.
- **Track:** a point when moved > 50 m (at most every 15 s) or every 5 min, in
  `~/rec49/track/YYYY-MM-DD.jsonl` + `.gpx` (local day, like the recordings).
- **Map** (Leaflet 1.9.4 bundled in `static/leaflet/`, BSD-2, see its LICENSE):
  - day select, red track with a popup per point, a blue marker per recording
    with its player (from :8200; one player at a time), the current position in
    green, **Follow** (keeps the map on the GPS; off when you drag), **Whole day**,
    **GPX** download, **Delete track** (the recordings are kept);
  - refreshes every 10 s, but not while a popup is open (it may be playing).
- **Tiles:** `/tiles/z/x/y.png` is a cache in `~/rec49/tiles`. A tile not cached is
  fetched from OpenStreetMap when the Pi has internet (a hotspot client has internet
  only when the Pi's Ethernet has). **Pre-cache area** downloads about 5 km around the
  map centre, zoom 8-16 (about 1000 tiles), one at a time: do it at home on Ethernet
  before a drive.
- **A− / A+** scales only the top panel: CSS zoom on the whole page misplaces
  Leaflet's clicks (`PAGEZOOM_APPLY`).
- **Settings:** `~/.config/rec49/gps.json`, only the keys to change (names as
  `DEFAULTS` in `gps_server.py`), edit with nano, then restart the service.
- **Clock:** see [Clock](#clock).
- **USB:** on a Pi 4 every USB 2 device is on bus 1 whatever the socket (VIA hub), so
  keep the GPS puck away from the SDR antenna and the dongle by **distance**.

## UPS HAT (battery)

Geekworm **X1209** UPS HAT with a 1-cell 3.7 V Li-ion pack (rated 5200 mAh / 19.24 Wh).
The HAT boosts the cell to a steady 5.1 V (5.2 V measured at a USB port), so the
supply no longer depends on the power bank or cable. **Never power the Pi through
its own USB-C port while the HAT is fitted** (Geekworm's warning).

- **Gauge:** MAX17043 on I²C bus 1 at **0x36** (VCELL reg 0x02: upper 12 bits x 1.25 mV;
  SOC reg 0x04: high byte %). It measures voltage only, no current, so its % is an
  estimate. **GPIO6** = input power present (high) / lost (low).
- **`battguard`** (`/usr/local/sbin/battguard`, config `/etc/battguard.conf`, set up on
  the Pi, not in this repo): reads the gauge every second and powers off cleanly when
  input power is off and the cell stays under **3.50 V** (`THRESHOLD_V`) for **10 s**
  (`HOLD_S`). **`ARMED=1`** since 2026-12-19 (`ARMED=0` = dry run, only logs). A failed
  or impossible read is skipped; input power back resets it. Log:
  `/var/log/battguard.log` (fsync'd, survives a power cut).
- **`powerlog`**: a CSV a second in `/var/log/powerlog-*.csv` (throttled, core volts,
  temperature, clock, load, battery V and %, mains), separate from the journal.
- **Battery display** (`ups_batt.py`, in this repo): a **Battery** badge on the landing
  page and a **Battery** chip in the recorder's status bar show the 60 s average cell
  voltage and either **on mains** or the **time left** to battguard's 3.50 V shutdown
  (green, amber at 40 min or less, red at 15 min or less; hidden with no HAT). The time
  comes from a table measured on the 2026-12-20 run (7000 mAh-labelled pack, about
  6.6 W from the battery), not from the gauge's %, and assumes that normal load.
  Reads the gauge with smbus2 (`python3-smbus2`, users in the `i2c` group) and GPIO6
  with `pinctrl`; never writes anything.
- **Shutdown with external power:** while the 12 V DC jack or USB-C input is connected
  the X1209 keeps its 5 V output on after the Pi halts (it is a UPS; no GPIO or software
  control of the output exists). On battery only it cuts the power. So the landing page's
  Power off confirmation warns, in red, when external power is present: with a battery
  fitted "Remove external power before shutting down, otherwise the Pi remains with power
  on"; with no battery (the gauge answers but reads 0 V) "shut down first, then remove
  the power". `ups_batt.py` reports `hat` (gauge answers on I2C) for this.
- **Bootloader EEPROM** `POWER_OFF_ON_HALT=1` + `WAKE_ON_GPIO=0`: after a shutdown the
  HAT cuts the power; the Pi starts by itself when the charger is plugged back in.
- **Measured (2026-12-19):** the Pi + RTL-SDR + GPS with the recorder running draw
  **4.9-6.7 W** at 5.02-5.08 V (USB meter, Pi powered directly). On the battery
  (full to 3.36 V under load) it ran **1 h 28 min**, so the pack delivered about
  **10 Wh**, roughly half its rating. That pack was returned (its level LEDs flickered
  with the Pi's current peaks: high internal resistance).
- **Measured (2026-12-20), 7000 mAh-labelled pack:** charger off 10:45, battguard's
  clean shutdown at 3.495 V after **2 h 14 min**, then the HAT cut the power and
  started the Pi again when the charger came back. About **14.7 Wh** to 3.50 V, so
  about 15.5-16.5 Wh in all, **4,200-4,500 mAh** (60-65 % of the label). 60 s average
  voltage: 4.00 V = 128 min left, 3.75 V = 83, 3.60 V = 42, 3.55 V = 23, 3.52 V = 8.
- **Lessons:**
  - **A full cell reads 4.205 V on charge and drops to ~3.83 V under load at once.**
    The gauge % lags for a few minutes after the switch.
  - **3.4 V under load is practically empty, and the HAT cuts out first.** On the
    first run the battery reached 3.36 V under load at 22:25 and the power was cut
    hard at about 22:26, before any guard shut the Pi down (the power log lost its
    last 12 minutes of unwritten lines). The X1209 then switched the output back on
    each time the unloaded cell recovered ("auto power-on"), so the Pi booted **44
    times in 25 minutes**, each time collapsing about 11 s into the boot. The board's
    cut-off is therefore about 3.35 V under load; a guard must shut down above it
    (3.50 V). Disconnect the battery (or charge it) after a low-battery cut.
  - **A boot loop can wipe the journal.** Every failed boot left an 8 MB journal file
    and the 100 MB limit deleted the whole battery run; battguard's own fsync'd log
    kept the evidence.
  - **The gauge's % cannot be calibrated.** The MAX17043 measures voltage only, with a
    fixed generic cell model, and never learns the pack: it read 104 % on charge and
    3.7 % with 8 minutes left. Use the voltage, or the measured minutes-left table.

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

## Running it on other machines

The recorder, the GPS map and OpenWebRX+ are ordinary Linux software. They do not need a
Raspberry Pi: any 64-bit Debian or Ubuntu machine (arm64 or x86-64) with an RTL-SDR
can run them, and a PC has more CPU to spare. This has not been tested here, so expect
to adjust paths and service files.

- **Don't run `install.sh` on a PC.** It is written for Raspberry Pi OS: it edits
  `/boot/firmware/config.txt` (RTC overlay), sets up the hardware watchdog, and turns
  `wlan0` into a hotspot, **deleting any Wi-Fi client connection it finds**. On a PC,
  install the parts by hand instead:
  1. OpenWebRX+ from the luarvique packages (`install-owrx.sh` shows the steps:
     repository, `openwebrx` + `rtl-sdr`, DVB-T driver blacklist, bias-tee off).
  2. `sudo apt install python3-aiohttp python3-numpy python3-serial python3-smbus2 lame`.
  3. Copy the repository to the user's home, adjust `User=` and the paths in
     `systemd/pi4owrx-rec49.service` (and `pi4owrx-gps.service` for a GPS), enable them,
     and turn on OpenWebRX+'s always-on (as `install-rec49.sh` does).
- **What is Pi-only and simply missing elsewhere:** the hotspot (needs a Wi-Fi adapter
  that can be an access point), the RTC module, the Power badge (`vcgencmd`), the UPS
  HAT battery display (hidden when there is no gauge), the landing page's temperature.
  The recorder and the map don't depend on any of them.
- **On a Proxmox server:** run it in a Debian VM with the RTL-SDR passed through as a
  USB device (pass it by USB port, so a replugged or replaced dongle still arrives in
  the VM). Give the VM 2 cores. An LXC container also works, but then the DVB-T driver
  must be blacklisted on the Proxmox host itself, and the container needs access to the
  USB device. There is no hotspot, RTC or battery in a VM; open the pages over the LAN.

## Running it from Windows

**The simplest way: Windows as the PC, the Pi runs everything.** Install from Windows
and use any Windows browser for the pages. You need:

1. **Raspberry Pi Imager** for Windows (raspberrypi.com/software) to flash the card, as
   in *Install* step 2.
2. **An SSH key.** Windows 10 and 11 include OpenSSH. In PowerShell:
   `ssh-keygen -t ed25519`, then paste the contents of
   `C:\Users\<you>\.ssh\id_ed25519.pub` into Imager's SSH setting.
3. **A bash shell to run `deploy.sh`,** one of:
   - **WSL** (Windows Subsystem for Linux): in PowerShell as administrator,
     `wsl --install`, restart, open Ubuntu. Then follow *Install* exactly as on Linux
     (copy your key into WSL's `~/.ssh` or make a new one there). This is the most
     reliable choice.
   - **Git for Windows** (git-scm.com): its **Git Bash** has bash, ssh, scp and tar,
     which is all `deploy.sh` needs.
4. **Keep Linux line endings.** Git for Windows converts files to Windows line endings
   by default, and the scripts then fail on the Pi with errors like `$'\r': command not
   found`. Clone with:

       git clone -c core.autocrlf=false https://github.com/fotografm/pi4-openwebrx-plus.git

   and edit `secrets.env` with an editor that keeps Linux line endings (VS Code,
   Notepad++, or `nano` in WSL). Inside WSL this problem does not arise.
5. **Use it:** join the `raspi88` Wi-Fi from the Windows laptop and open
   `http://10.42.0.1/`, or use the Pi's address on the wired network. Chrome, Edge,
   Firefox and Brave all work. In Brave, allow autoplay for the recorder page
   (address-bar shield) or the recordings need two clicks to play.

**Running the whole system on a Windows PC (no Pi)** is not possible directly:
OpenWebRX+ only runs on Linux. It can run in Linux on the same PC, untested here:

- **WSL 2** with **usbipd-win** (github.com/dorssel/usbipd-win) to hand the RTL-SDR to
  WSL (`usbipd list`, `usbipd bind --busid <id>`, `usbipd attach --wsl --busid <id>`), with systemd turned on in WSL; then
  install as in *Running it on other machines*. The dongle has to be attached again
  after every replug or restart.
- Or a **Linux virtual machine** with USB passthrough (VirtualBox or VMware
  Workstation; Hyper-V has no USB passthrough).

Either way, the pages are then opened at `http://localhost:8200/` and so on, and there
is no hotspot, RTC or battery.
