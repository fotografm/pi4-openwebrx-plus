#!/usr/bin/env python3
"""
gps_server.py  —  raspi88 pi4-openwebrx-plus: GPS + map (port 8201)

Owns the GPS (u-blox 8, 1546:01a8, or the earlier VK-162 G-Mouse, u-blox 7, 1546:01a7;
both USB CDC on /dev/ttyACM0, NMEA). With both plugged in the u-blox 8 is used. Read directly
with pyserial, no gpsd (cardscan / raspi80 lessons: gpsd needed a start delay + hot-plug
restart). Unplugging and plugging back in is handled: the reader reopens every 3 s.

  - Position for the recorder: /dev/shm/raspi88-gps.json, rewritten every second
    ({t, fix, lat, lon, alt, kmh, sats, view}); the recorder stores lat/lon with each
    recording part when there is a fresh fix.
  - Clock: when NTP is NOT synchronised and the GPS time (RMC, valid fix) differs from the
    system clock by more than clock_drift_s, the clock is set from GPS (sudo -n date) at
    most every clock_every_s, and the RTC is written too (raspi-rtc save-gps). With no NTP
    and the clock already right, the RTC is still written from GPS every rtc_every_s.
  - Track: a point when moved > track_move_m (at most every track_min_s) or every
    track_still_s; ~/rec49/track/YYYY-MM-DD.jsonl + .gpx (local day, like recordings).
  - Map tiles: /tiles/z/x/y.png = a cache in ~/rec49/tiles; a tile not cached is fetched
    from OpenStreetMap when the Pi has internet (hotspot clients have internet only when
    the Pi's Ethernet has). "Pre-cache" downloads cache_radius_km around the map centre,
    zoom cache_zmin..cache_zmax, one tile at a time (cache_delay_s apart), for use offline.

Pages / API:
  /                     map page (status line, track, recording markers with players)
  /api/status           full GPS state (incl. position) for the map page
  /api/badge            lock + satellites only (landing page: NO coordinates)
  /api/days             days with a track or recordings
  /api/day?day=D        track points + recordings with a position
  /track/D.gpx          GPX download
  POST /api/track/delete    body = day: deletes the track (recordings are kept)
  POST /api/cache_area  {"lat":..,"lon":..}   /api/cache_status
Settings: ~/.config/rec49/gps.json (only keys to change; edit with nano, restart).
"""

import asyncio
import calendar
import glob
import html
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

APP_DIR = Path(__file__).resolve().parent
TMPL_DIR = APP_DIR / 'templates'
HOST = socket.gethostname().split('.')[0]
PORT = 8201
HOME = Path.home()
DATA = HOME / 'rec49'
TRACK_DIR = DATA / 'track'
TILE_DIR = DATA / 'tiles'
REC_DIR = DATA / 'rec'
SHM = Path('/dev/shm/raspi88-gps.json')
SETTINGS = HOME / '.config' / 'rec49' / 'gps.json'
NTP_FLAG = Path('/run/systemd/timesync/synchronized')
DAY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

DEFAULTS = {
    # first match wins: u-blox 8, then any other u-blox (u-blox 7), then the plain port
    'devices': ['/dev/serial/by-id/usb-u-blox*u-blox_GNSS_receiver*',
                '/dev/serial/by-id/usb-u-blox*', '/dev/ttyACM0'],
    'baud': 9600,
    'track_move_m': 50, 'track_min_s': 15, 'track_still_s': 300,
    'gpx_every_s': 60,
    'clock_drift_s': 5, 'clock_every_s': 300, 'rtc_every_s': 1800,
    'tile_url': 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
    'user_agent': 'raspi88-gps-map/1.0 (private use; Raspberry Pi)',
    'cache_radius_km': 5.0, 'cache_zmin': 8, 'cache_zmax': 16, 'cache_delay_s': 0.2,
}


def load_cfg():
    c = dict(DEFAULTS)
    try:
        c.update(json.loads(SETTINGS.read_text()))
    except (OSError, ValueError):
        pass
    return c


CFG = load_cfg()


def log(msg):
    print(msg, flush=True)


# ── NMEA (from cardscan / lorachat GPS) ──────────────────────────────────────
def nmea_ok(line):
    if not line.startswith('$') or '*' not in line:
        return False
    body, _, cs = line[1:].partition('*')
    c = 0
    for ch in body:
        c ^= ord(ch)
    try:
        return c == int(cs[:2], 16)
    except ValueError:
        return False


def nmea_deg(v, hemi):
    if not v:
        return None
    d = v.index('.') - 2
    deg = float(v[:d]) + float(v[d:]) / 60
    return -deg if hemi in ('S', 'W') else deg


class Gps:
    def __init__(self):
        self.lock = threading.Lock()
        self.present = False         # serial port open
        self.dev = ''
        self.seen = 0.0              # monotonic of the last good sentence
        self.lat = self.lon = self.alt = None
        self.kmh = 0.0
        self.hdop = None
        self.sats = 0                # used in the fix (GGA)
        self.view = {}               # talker -> (in view, monotonic) from GSV
        self.rmc_ok = False
        self.quality = 0
        self.t_rmc = self.t_gga = 0.0
        self.utc = None              # (epoch from RMC, monotonic when received)
        self.antenna = ''
        self.chip = ''
        self.buf = b''

    def reset(self):
        """Forget everything from the last receiver: another one may be plugged in now."""
        with self.lock:
            self.seen = 0.0
            self.lat = self.lon = self.alt = self.hdop = self.utc = None
            self.kmh, self.sats, self.quality, self.rmc_ok = 0.0, 0, 0, False
            self.view = {}
            self.antenna = self.chip = ''
            self.buf = b''

    def feed(self, data):
        self.buf += data
        while b'\n' in self.buf:
            raw, self.buf = self.buf.split(b'\n', 1)
            self.line(raw.decode('ascii', 'replace').strip())
        if len(self.buf) > 2000:
            self.buf = b''

    def line(self, ln):
        if not nmea_ok(ln):
            return
        f = ln.split('*')[0].split(',')
        talker, kind = f[0][1:3], f[0][3:]
        m = time.monotonic()
        with self.lock:
            self.seen = m
            try:
                if kind == 'RMC' and len(f) > 9:
                    self.rmc_ok = f[2] == 'A'
                    self.t_rmc = m
                    if self.rmc_ok:
                        self.lat, self.lon = nmea_deg(f[3], f[4]), nmea_deg(f[5], f[6])
                        self.kmh = float(f[7] or 0) * 1.852
                        if len(f[1]) >= 6 and len(f[9]) == 6:
                            t = calendar.timegm((2000 + int(f[9][4:6]), int(f[9][2:4]), int(f[9][0:2]),
                                                 int(f[1][0:2]), int(f[1][2:4]), int(float(f[1][4:])), 0, 0, 0))
                            self.utc = (t + (float(f[1][4:]) % 1), m)
                elif kind == 'GGA' and len(f) > 9:
                    self.quality = int(f[6] or 0)
                    self.sats = int(f[7] or 0)
                    self.hdop = float(f[8]) if f[8] else None
                    self.alt = float(f[9]) if f[9] else None
                    self.t_gga = m
                elif kind == 'GSV' and len(f) > 3 and f[3]:
                    self.view[talker] = (int(f[3]), m)
                elif kind == 'TXT' and len(f) > 4:
                    if f[4].startswith('ANTSTATUS='):
                        self.antenna = f[4][10:]
                    elif f[4].startswith('HW '):
                        self.chip = f[4][3:].split()[0]
            except (ValueError, IndexError):
                pass

    def fix(self):
        m = time.monotonic()
        return (self.rmc_ok and self.quality > 0 and self.lat is not None
                and m - self.t_rmc < 5 and m - self.t_gga < 5)

    def in_view(self):
        m = time.monotonic()
        return sum(n for n, t in self.view.values() if m - t < 10)

    def state(self):
        with self.lock:
            fix = self.fix()
            alive = self.present and time.monotonic() - self.seen < 5
            return {
                'present': self.present, 'alive': alive, 'dev': self.dev, 'chip': self.chip,
                'fix': fix, 'sats': self.sats if alive else 0, 'view': self.in_view() if alive else 0,
                'lat': round(self.lat, 6) if fix else None, 'lon': round(self.lon, 6) if fix else None,
                'alt': round(self.alt, 1) if fix and self.alt is not None else None,
                'kmh': round(self.kmh, 1) if fix else None, 'hdop': self.hdop if fix else None,
                'antenna': self.antenna,
                'utc': (self.utc[0] + time.monotonic() - self.utc[1])
                if self.utc and self.rmc_ok and time.monotonic() - self.utc[1] < 3 else None,
            }


GPS = Gps()


def find_dev():
    for pat in CFG['devices']:
        for p in sorted(glob.glob(pat)):
            if os.path.exists(p):
                return p
    return None


def reader():
    """Serial reader thread: (re)open the GPS every 3 s while it is missing."""
    import serial
    while True:
        dev = find_dev()
        if not dev:
            GPS.present = False
            time.sleep(3)
            continue
        try:
            with serial.Serial(dev, CFG['baud'], timeout=1) as s:
                GPS.reset()
                GPS.present, GPS.dev = True, os.path.realpath(dev)
                log(f'GPS open: {dev} -> {GPS.dev}')
                while True:
                    data = s.read(4096)
                    if data:
                        GPS.feed(data)
        except Exception as e:
            log(f'GPS closed: {e}')
        GPS.present = False
        time.sleep(3)


# ── track + GPX (from cardscan) ──────────────────────────────────────────────
DATA_LOCK = threading.Lock()


def haversine_m(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def track_add(ev):
    TRACK_DIR.mkdir(parents=True, exist_ok=True)
    day = time.strftime('%Y-%m-%d', time.localtime(ev['ts']))
    with DATA_LOCK, open(TRACK_DIR / (day + '.jsonl'), 'a') as f:
        f.write(json.dumps(ev) + '\n')
    return day


def track_read(day):
    out = []
    if not DAY_RE.match(day):
        return out
    try:
        with open(TRACK_DIR / (day + '.jsonl')) as f:
            for ln in f:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return out


def recs_read(day):
    """Recordings of that day (every band) that have a position."""
    out = []
    if not DAY_RE.match(day):
        return out
    for p in sorted(REC_DIR.glob(f'*/{day}/index.jsonl')):
        band = p.parent.parent.name
        try:
            lines = p.read_text().splitlines()
        except OSError:
            continue
        for ln in lines:
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get('lat') is None or r.get('lon') is None:
                continue
            if not (p.parent / r.get('file', '')).exists():
                continue
            out.append({'band': band, 'file': r['file'], 't': r.get('t'), 'time': r.get('time'),
                        'f': r.get('f'), 'dur': r.get('dur'), 'part': r.get('part', 1),
                        'snr_max': r.get('snr_max'), 'lat': r['lat'], 'lon': r['lon']})
    out.sort(key=lambda r: r.get('t') or 0)
    return out


def days():
    d = set()
    try:
        d |= {n[:-6] for n in os.listdir(TRACK_DIR) if n.endswith('.jsonl') and DAY_RE.match(n[:-6])}
    except FileNotFoundError:
        pass
    for p in REC_DIR.glob('*/*/index.jsonl'):
        if DAY_RE.match(p.parent.name):
            d.add(p.parent.name)
    return sorted(d, reverse=True)


def gpx_text(day):
    trk, recs = track_read(day), recs_read(day)

    def t(ts):
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<gpx version="1.1" creator="{HOST} gps_server" xmlns="http://www.topografix.com/GPX/1/1">']
    for r in recs:
        out.append('<wpt lat="%.6f" lon="%.6f"><time>%s</time><name>%s %.6f MHz</name><desc>%s %ds</desc></wpt>'
                   % (r['lat'], r['lon'], t(r['t'] or 0), html.escape(str(r.get('time', ''))[-8:]),
                      (r['f'] or 0) / 1e6, html.escape(r['band'] + '/' + r['file']), round(r.get('dur') or 0)))
    out.append(f'<trk><name>{HOST} {day}</name><trkseg>')
    for e in trk:
        ele = '<ele>%.1f</ele>' % e['alt'] if e.get('alt') is not None else ''
        out.append('<trkpt lat="%.6f" lon="%.6f">%s<time>%s</time></trkpt>' % (e['lat'], e['lon'], ele, t(e['ts'])))
    out.append('</trkseg></trk></gpx>')
    return '\n'.join(out) + '\n'


def gpx_write(day):
    if not DAY_RE.match(day):
        return
    p = TRACK_DIR / (day + '.gpx')
    tmp = p.with_suffix('.gpx.tmp')
    tmp.write_text(gpx_text(day))
    os.replace(tmp, p)


# ── clock ────────────────────────────────────────────────────────────────────
def run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        return 1, str(e)


class Clock:
    def __init__(self):
        self.msg = ''
        self.set_t = -1e9            # monotonic of the last clock set
        self.rtc_t = -1e9            # monotonic of the last RTC write from GPS

    def check(self, st):
        if not st['fix'] or st['utc'] is None:
            return
        if NTP_FLAG.exists():
            if not self.msg.startswith('clock set'):
                self.msg = ''
            return
        m = time.monotonic()
        drift = st['utc'] - time.time()
        if abs(drift) > CFG['clock_drift_s']:
            if m - self.set_t < CFG['clock_every_s']:
                return
            self.set_t = m
            rc, out = run(['sudo', '-n', 'date', '-u', '-s', '@%.0f' % (GPS.state()['utc'] or st['utc'])])
            if rc == 0:
                self.msg = 'clock set from GPS %s (was %+.0f s off)' % (time.strftime('%H:%M:%S'), -drift)
                log(self.msg)
                self.rtc(force=True)
            else:
                self.msg = 'clock: ' + out[:60]
                log(self.msg)
        else:
            self.rtc()

    def rtc(self, force=False):
        m = time.monotonic()
        if not force and m - self.rtc_t < CFG['rtc_every_s']:
            return
        self.rtc_t = m
        rc, out = run(['sudo', '-n', '/usr/local/sbin/raspi-rtc', 'save-gps'])
        if rc != 0:
            log('RTC from GPS failed: ' + out[:80])


CLOCK = Clock()


# ── tiles ────────────────────────────────────────────────────────────────────
class Tiles:
    def __init__(self):
        self.session = None
        self.sem = asyncio.Semaphore(2)
        self.online = None
        self.online_t = -1e9
        self.count = None
        self.job = {'running': False, 'total': 0, 'done': 0, 'new': 0, 'failed': 0, 'message': 'idle'}

    def path(self, z, x, y):
        return TILE_DIR / str(z) / str(x) / f'{y}.png'

    def counted(self):
        if self.count is None:
            self.count = sum(1 for _ in TILE_DIR.glob('*/*/*.png')) if TILE_DIR.exists() else 0
        return self.count

    async def is_online(self):
        m = time.monotonic()
        if m - self.online_t < 30:
            return self.online
        self.online_t = m
        try:
            await asyncio.get_running_loop().getaddrinfo('tile.openstreetmap.org', 443)
            self.online = True
        except Exception:
            self.online = False
        return self.online

    async def fetch(self, z, x, y):
        if self.session is None:
            self.session = ClientSession(timeout=ClientTimeout(total=15),
                                         headers={'User-Agent': CFG['user_agent']})
        url = CFG['tile_url'].format(z=z, x=x, y=y)
        async with self.sem:
            async with self.session.get(url) as r:
                if r.status != 200:
                    raise RuntimeError(f'HTTP {r.status}')
                data = await r.read()
        p = self.path(z, x, y)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, p)
        if self.count is not None:
            self.count += 1
        return data

    async def get(self, z, x, y):
        p = self.path(z, x, y)
        if p.exists():
            return p.read_bytes()
        if not await self.is_online():
            return None
        try:
            return await self.fetch(z, x, y)
        except Exception:
            self.online_t = time.monotonic() - 20      # look again in 10 s
            return None

    @staticmethod
    def xy(lat, lon, z):
        n = 2 ** z
        x = int((lon + 180.0) / 360.0 * n)
        lr = math.radians(lat)
        y = int((1.0 - math.log(math.tan(lr) + 1.0 / math.cos(lr)) / math.pi) / 2.0 * n)
        return max(0, min(n - 1, x)), max(0, min(n - 1, y))

    async def cache_area(self, lat, lon):
        j = self.job
        try:
            r = CFG['cache_radius_km']
            dlat, dlon = r / 111.0, r / (111.0 * math.cos(math.radians(lat)))
            todo = []
            for z in range(int(CFG['cache_zmin']), int(CFG['cache_zmax']) + 1):
                x0, y0 = self.xy(lat + dlat, lon - dlon, z)
                x1, y1 = self.xy(lat - dlat, lon + dlon, z)
                todo += [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
            j.update(total=len(todo), message=f'{len(todo)} tiles, zoom {CFG["cache_zmin"]}-{CFG["cache_zmax"]}')
            for z, x, y in todo:
                if not self.path(z, x, y).exists():
                    try:
                        await self.fetch(z, x, y)
                        j['new'] += 1
                    except Exception:
                        j['failed'] += 1
                    await asyncio.sleep(CFG['cache_delay_s'])
                j['done'] += 1
            j['message'] = f'done: {j["new"]} new, {j["failed"]} failed, {j["total"] - j["new"] - j["failed"]} already cached'
        except Exception as e:
            j['message'] = f'error: {e}'
        j['running'] = False
        log('pre-cache ' + j['message'])


TILES = None


# ── 1 s housekeeping: shm file, track, GPX, clock ────────────────────────────
class House:
    def __init__(self):
        self.trk_last = None
        self.gpx_dirty = set()
        self.gpx_t = 0.0
        self.clock_t = 0.0
        self.fix_was = None

    def shm(self, st):
        d = {'t': round(time.time(), 1), 'fix': st['fix'], 'lat': st['lat'], 'lon': st['lon'],
             'alt': st['alt'], 'kmh': st['kmh'], 'sats': st['sats'], 'view': st['view']}
        tmp = SHM.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps(d))
            os.replace(tmp, SHM)
        except OSError:
            pass

    def track(self, st):
        if not st['fix']:
            return
        m = time.monotonic()
        here = (st['lat'], st['lon'])
        if self.trk_last:
            moved = haversine_m(self.trk_last[:2], here)
            age = m - self.trk_last[2]
            if not ((moved > CFG['track_move_m'] and age >= CFG['track_min_s']) or age >= CFG['track_still_s']):
                return
        try:
            self.gpx_dirty.add(track_add({'ts': round(time.time(), 1), 'lat': st['lat'], 'lon': st['lon'],
                                          'alt': st['alt'], 'sats': st['sats'], 'kmh': st['kmh']}))
            self.trk_last = (st['lat'], st['lon'], m)
        except OSError:
            pass

    def gpx(self, force=False):
        if self.gpx_dirty and (force or time.monotonic() - self.gpx_t >= CFG['gpx_every_s']):
            for d in list(self.gpx_dirty):
                try:
                    gpx_write(d)
                except OSError:
                    pass
            self.gpx_dirty.clear()
            self.gpx_t = time.monotonic()

    async def loop(self):
        loop = asyncio.get_running_loop()
        while True:
            st = GPS.state()
            if st['fix'] != self.fix_was:
                log('GPS fix %s (%d sats used, %d in view)' % ('YES' if st['fix'] else 'NO', st['sats'], st['view']))
                self.fix_was = st['fix']
            self.shm(st)
            self.track(st)
            self.gpx()
            if time.monotonic() - self.clock_t >= 10:
                self.clock_t = time.monotonic()
                await loop.run_in_executor(None, CLOCK.check, st)
            await asyncio.sleep(1)


HOUSE = House()


# ── web ──────────────────────────────────────────────────────────────────────
def status():
    st = GPS.state()
    st.pop('utc', None)
    st['ntp'] = NTP_FLAG.exists()
    st['clock'] = CLOCK.msg
    st['track_pts'] = len(track_read(time.strftime('%Y-%m-%d')))
    st['tiles'] = TILES.counted()
    st['online'] = TILES.online
    st['cache'] = dict(TILES.job)
    st['epoch'] = round(time.time(), 1)
    return st


async def h_page(req):
    return web.Response(text=(TMPL_DIR / 'gps-map.html').read_text().replace('@HOST@', HOST),
                        content_type='text/html', headers={'Cache-Control': 'no-store'})


async def h_status(req):
    await TILES.is_online()
    st = await asyncio.get_running_loop().run_in_executor(None, status)
    return web.json_response(st, headers={'Cache-Control': 'no-store'})


async def h_badge(req):
    st = GPS.state()
    return web.json_response({'present': st['present'], 'alive': st['alive'], 'fix': st['fix'],
                              'sats': st['sats'], 'view': st['view']},
                             headers={'Cache-Control': 'no-store'})


async def h_days(req):
    return web.json_response(await asyncio.get_running_loop().run_in_executor(None, days))


async def h_day(req):
    day = req.query.get('day', '')
    if not DAY_RE.match(day):
        raise web.HTTPBadRequest(text='bad day')
    loop = asyncio.get_running_loop()
    trk = await loop.run_in_executor(None, track_read, day)
    recs = await loop.run_in_executor(None, recs_read, day)
    return web.json_response({'day': day, 'trk': trk, 'rec': recs}, headers={'Cache-Control': 'no-store'})


async def h_gpx(req):
    day = req.match_info['day']
    if not DAY_RE.match(day):
        raise web.HTTPNotFound()
    txt = await asyncio.get_running_loop().run_in_executor(None, gpx_text, day)
    return web.Response(text=txt, content_type='application/gpx+xml',
                        headers={'Content-Disposition': f'attachment; filename="{HOST}-{day}.gpx"'})


async def h_track_delete(req):
    day = (await req.text()).strip()
    if not DAY_RE.match(day):
        raise web.HTTPBadRequest(text='bad day')
    gone = 0
    with DATA_LOCK:
        for ext in ('.jsonl', '.gpx'):
            try:
                (TRACK_DIR / (day + ext)).unlink()
                gone += 1
            except FileNotFoundError:
                pass
    HOUSE.gpx_dirty.discard(day)
    if day == time.strftime('%Y-%m-%d'):
        HOUSE.trk_last = None
    log(f'track {day} deleted on the map page')
    return web.json_response({'ok': True, 'files': gone})


async def h_tile(req):
    try:
        z, x, y = int(req.match_info['z']), int(req.match_info['x']), int(req.match_info['y'])
    except ValueError:
        raise web.HTTPNotFound()
    if not (0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise web.HTTPNotFound()
    data = await TILES.get(z, x, y)
    if data is None:
        raise web.HTTPNotFound()
    return web.Response(body=data, content_type='image/png', headers={'Cache-Control': 'public, max-age=86400'})


async def h_cache_area(req):
    if TILES.job['running']:
        return web.json_response({'error': 'a pre-cache is already running'}, status=409)
    try:
        b = await req.json()
        lat, lon = float(b['lat']), float(b['lon'])
        if not (-85 < lat < 85 and -180 <= lon <= 180):
            raise ValueError
    except Exception:
        return web.json_response({'error': 'no position given'}, status=400)
    TILES.online_t = -1e9
    if not await TILES.is_online():
        return web.json_response({'error': 'no internet on the Pi (Ethernet needed)'}, status=503)
    TILES.job.update(running=True, total=0, done=0, new=0, failed=0, message='building the tile list')
    asyncio.get_running_loop().create_task(TILES.cache_area(lat, lon))
    log('pre-cache started (%.0f km)' % CFG['cache_radius_km'])
    return web.json_response({'ok': True})


async def h_cache_status(req):
    return web.json_response(dict(TILES.job))


async def on_start(app):
    global TILES
    TILES = Tiles()
    threading.Thread(target=reader, daemon=True, name='gps').start()
    app['house'] = asyncio.get_running_loop().create_task(HOUSE.loop())


async def on_stop(app):
    HOUSE.gpx(force=True)
    if TILES and TILES.session:
        await TILES.session.close()


def build_app():
    app = web.Application()
    app.router.add_get('/', h_page)
    app.router.add_get('/api/status', h_status)
    app.router.add_get('/api/badge', h_badge)
    app.router.add_get('/api/days', h_days)
    app.router.add_get('/api/day', h_day)
    app.router.add_get('/track/{day}.gpx', h_gpx)
    app.router.add_post('/api/track/delete', h_track_delete)
    app.router.add_get('/tiles/{z}/{x}/{y}.png', h_tile)
    app.router.add_post('/api/cache_area', h_cache_area)
    app.router.add_get('/api/cache_status', h_cache_status)
    app.router.add_static('/static', APP_DIR / 'static')
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


if __name__ == '__main__':
    log(f'gps server starting on port {PORT}')
    web.run_app(build_app(), host='0.0.0.0', port=PORT, access_log=None, print=None,
                shutdown_timeout=1)
