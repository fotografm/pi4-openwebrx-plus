#!/usr/bin/env python3
"""
rec49_server.py  —  raspi88 pi4-openwebrx-plus: band signal watcher (port 8200)

Live detection (step 1) + recording (step 2) of every signal in the band.
Bands (settings "bands"): 49.80-50.00 MHz (OpenWebRX+ profile 50) and
446.00-446.20 MHz PMR446 (profile 446). Each band = one OpenWebRX+ profile.

Samples: a READ-ONLY tap on OpenWebRX+'s rtl_connector DATA port (127.0.0.1, port
looked up from `ps` at every connect, because it changes at every connector start).
The CONTROL port is never touched, so nothing here can retune or change gain directly.
A reader thread drains the connector at full speed into a bounded queue and
drops only whole 8-byte complex float32 samples when we fall behind: never
back-pressure onto the connector, which also feeds OpenWebRX+ itself.

Tuning: a profile switch retunes through the control port and does NOT show in the
connector's command line, so one websocket to OpenWebRX+ stays open and reads its
config messages. It sends the handshake line, and a "selectprofile" ONLY when the user
picks a band on the page (user decision 2026-12-17: this moves every OpenWebRX+
listener too, exactly like OpenWebRX+'s own profile menu). The recorder follows
whichever band OpenWebRX+ is on; a profile with no band = PAUSED.

Gain (user decision 2026-12-17): the page's gain dropdown lists the R820T2's fixed
steps (no auto). Picking one logs in to OpenWebRX+'s admin pages as "admin" (password
read from secrets.env on the Pi at that moment; never sent to the browser or logged)
and saves rf_gain into the CURRENT band's profile, exactly like the admin page form.
OpenWebRX+ applies it live (no restart) and keeps it. It affects every listener.

Detection (every row = row_s of samples, default 0.25 s):
  - FFT fft_size (4096 at 1 MS/s = 244 Hz bins), Hann window, frames averaged
  - floor per bin = median of all watched bins in the SAME row (follows the moving
    antenna instantly; wideband noise lifts every bin, so it is never a signal)
    + that bin's shape (passband ripple, birdies), learnt slowly (shape_tau_s) only
    from bins with no signal on or near them
  - a sudden band-floor jump of floor_jump_db (antenna unplugged, ...) clears the shape
    and starts WARMUP again; a "signal" on for weak_s whose level averages (weak_s/4)
    under start_db has the shape relearnt under it (relearn_tau_s), so a stale-shape
    phantom dies away; so does one wider than max_sig_hz and under strong_db for
    wide_relearn_s (a broad shape error, e.g. learnt while a strong transmitter
    overloaded the dongle). No floor jump while a bin is strong_db over the median.
  - accepted birdies (band 'birdies': [[freq_hz, half_width_hz, level_db, note]], from
    the page's Calibrate scan of birdie_scan_s) set a minimum floor of level +
    birdie_margin_db over their bins: only a signal start_db over the birdie counts
  - two scales: narrow (one bin: blank carriers) and wide (wide_hz smoothed: voice FM)
  - a signal starts at start_db over the floor, ends when it stays under end_db for
    hang_s; shorter than min_s = not logged
  - bins over end_db that touch (gaps up to merge_hz) form ONE signal; frequency =
    power centroid of its bins, median over the signal's life
Ended signals go to ~/rec49/log/YYYY-MM-DD.jsonl.
ADC clipping: every row counts the samples at the dongle's full scale (|I| or |Q| >= 0.995);
the page shows the worst of the last second (clip_pct): the gain is too high for a strong
local signal when this is well over zero (the overload products then appear).

Recording (step 2): the worker keeps the last pre_s of raw samples. A new signal gets
one of rec_slots slots: ('start', slot, info, ring) goes to the recording process
(rec49_rec.py, its own process so it has its own core), which demodulates the signal's
channel from pre_s before the detection and writes MP3 through lame. While anything
records, every raw chunk follows as ('iq', ...). Parts of part_s (5 min), at most
max_parts per signal; then the signal is "capped" (logged only) until it has been gone
rearm_s. All slots busy: a new signal takes the slot of one recording longer than
part_s. A signal shorter than rec_min_s is not kept. Band switch, gain change or a new
connector session closes every recording first. Under min_free_gb free: no new ones.
Recordings page: /recordings (rec49_store.py keeps the files, index and daily.mp3).

Settings: ~/.config/rec49/settings.json (missing keys come from
config/rec49-settings.json in this repo). Edit with nano, then restart the service.
"""

import asyncio
import json
import multiprocessing
import os
import queue
import socket
import subprocess
import threading
import time
from collections import deque

GPS_SHM = '/dev/shm/raspi88-gps.json'      # written every second by gps_server.py (:8201)


GPS_BADGE = {'v': None}

from ups_batt import Batt                  # X1209 UPS HAT: voltage + minutes left (status bar)
BATT = None

def gps_badge_poll():
    """Lock + satellites from gps_server (:8201) every 2 s, for the live page's GPS chip
    (no coordinates: the live page may be screenshotted)."""
    import urllib.request
    while True:
        try:
            with urllib.request.urlopen('http://127.0.0.1:8201/api/badge', timeout=1) as r:
                g = json.load(r)
            GPS_BADGE['v'] = {k: g.get(k) for k in ('present', 'alive', 'fix', 'sats', 'view')}
        except Exception:
            GPS_BADGE['v'] = None              # gps service off
        time.sleep(2)

def gps_pos():
    """(lat, lon) of a fresh GPS fix, else None. Never blocks: a small RAM file."""
    try:
        with open(GPS_SHM) as f:
            g = json.load(f)
        if g.get('fix') and time.time() - g.get('t', 0) < 5:
            return (g['lat'], g['lon'])
    except (OSError, ValueError, KeyError):
        pass
    return None
from pathlib import Path
from urllib.parse import quote

import numpy as np
from aiohttp import web, ClientSession, CookieJar, WSMsgType

import rec49_store as store

PORT = 8200
APP_DIR = Path(__file__).resolve().parent
TMPL_DIR = APP_DIR / 'templates'
DEFAULTS = APP_DIR / 'config' / 'rec49-settings.json'
SETTINGS = Path.home() / '.config' / 'rec49' / 'settings.json'
LOG_DIR = Path.home() / 'rec49' / 'log'
HOST = socket.gethostname().split('.')[0]

OWRX_SETTINGS = Path('/var/lib/openwebrx/settings.json')    # world-readable
SECRETS = APP_DIR / 'secrets.env'                           # mode 600, user
# R820T2 / R860 tuner gain steps in dB (librtlsdr); "auto" left out on purpose:
# it would change the level under the detector without anyone knowing
GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9,
         25.4, 28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5,
         48.0, 49.6]

# OpenWebRX+'s profile form DELETES every optional key that is missing from a post
# (owrx/form/section.py OptionalSection.parse). These are the rtl_sdr profile's
# optional keys (1.2.133). A gain save always sends rf_gain + bias_tee=false, and is
# refused if the profile holds any other optional key, so nothing is ever lost.
OWRX_OPTIONAL = {'bias_tee', 'direct_sampling', 'eibi_bookmarks_range', 'initial_nr_level',
                 'initial_squelch_level', 'iqswap', 'key_locked', 'lfo_offset', 'ppm',
                 'repeater_range', 'rf_gain', 'rig_enabled', 'rig_rx_enabled',
                 'waterfall_auto_level_default_mode', 'waterfall_levels'}

CHUNK = 1 << 16
QUEUE_CHUNKS = 256                 # ~2 s at 8 MB/s
RECENT_MAX = 40


def load_settings():
    s = json.loads(DEFAULTS.read_text())
    if SETTINGS.exists():
        try:
            s.update(json.loads(SETTINGS.read_text()))
        except ValueError as e:
            print(f'settings file unreadable, using defaults: {e}', flush=True)
    else:
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(DEFAULTS.read_text())
    return s


def save_record(on):
    """Write the recording on/off switch into the user settings file (kept over restarts)."""
    cur = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    cur['record'] = bool(on)
    return write_settings(cur)


def save_birdies(bid, lst):
    """Write a band's birdie list into the user settings file (old file kept as .bak)."""
    cur = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else json.loads(DEFAULTS.read_text())
    if 'bands' not in cur:
        cur['bands'] = json.loads(DEFAULTS.read_text())['bands']
    band = next((b for b in cur['bands'] if b.get('id') == bid), None)
    if band is None:
        return f'band {bid} is not in {SETTINGS}'
    band['birdies'] = lst
    return write_settings(cur)


def write_settings(cur):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    if SETTINGS.exists():
        (SETTINGS.parent / (SETTINGS.name + '.bak')).write_text(SETTINGS.read_text())
    tmp = SETTINGS.parent / (SETTINGS.name + '.tmp')
    tmp.write_text(json.dumps(cur, indent=4) + '\n')
    os.replace(tmp, SETTINGS)
    return None


def clean_birdies(eng, bid, raw):
    """Validate a birdie list from the page: [[freq_hz, half_hz, level_db, note], ...]."""
    band = next((b for b in eng.c['bands'] if b['id'] == bid), None)
    if band is None or not isinstance(raw, list) or len(raw) > 100:
        return None, 'bad band or list'
    out = []
    try:
        for b in raw:
            f, half, lvl = float(b[0]), float(b[1]), float(b[2])
            note = str(b[3])[:60] if len(b) > 3 else ''
            if not (band['lo_hz'] - 5000 <= f <= band['hi_hz'] + 5000 and 100 <= half <= 5000
                    and -5 <= lvl <= 40):
                return None, f'birdie out of range: {b}'
            out.append([round(f), round(half), round(lvl, 1), note])
    except (TypeError, ValueError, IndexError):
        return None, 'bad birdie entry'
    out.sort(key=lambda x: x[0])
    return out, None


def connector():
    """(data_port, samplerate, frequency, gain) of the running rtl_connector, or None."""
    out = subprocess.run(['ps', '-eo', 'args'], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.startswith('rtl_connector') or '/rtl_connector ' in line:
            a = line.split()
            opt = {a[i]: a[i + 1] for i in range(len(a) - 1) if a[i].startswith('-')}
            try:
                return int(opt['-p']), int(opt.get('-s', 0)), int(opt.get('-f', 0)), opt.get('-g', '?')
            except (KeyError, ValueError):
                return None
    return None


def fmt_mhz(hz):
    return f'{hz / 1e6:.4f}'


class Signal:
    _next = 1

    def __init__(self, t, f, snr):
        self.id = Signal._next
        Signal._next += 1
        self.t0 = t
        self.last = t
        self.freqs = deque([f], maxlen=400)
        self.f_now = f
        self.snr_now = snr
        self.snr_max = snr
        self.snr_sum = snr
        self.rows = 1
        self.slot = None                       # recording slot while recording
        self.part = 0
        self.part_t0 = self.rec_t0 = None
        self.parts = 0                         # parts kept (for the log)
        self.capped = False                    # max parts reached / slot taken: log only
        self.cap_kind = None                   # 'parts' (long carrier) or 'slot' (gave its slot away)
        self.lvl_avg = snr                     # running average of its level (weak_s / 4)
        self.wide_t = None                     # since when it is wider than max_sig_hz and weak
        self.relearn = False                   # judged a shape error: relearn under it until it ends
        self.overload = False                  # started 40 dB+ under a 60 dB+ signal: not recorded
        self.rec_f = None                      # frequency the recording channel is centred on
        self.listen = False                    # slot runs for the live sound only (recording off)

    def update(self, t, f, snr):
        self.last = t
        self.freqs.append(f)
        self.f_now = f
        self.snr_now = snr
        self.snr_max = max(self.snr_max, snr)
        self.snr_sum += snr
        self.rows += 1

    @property
    def freq(self):
        return float(np.median(self.freqs))

    def live(self, t, row_s):
        return {'id': self.id, 'f': round(self.freq), 'f_now': round(self.f_now),
                'snr': round(self.snr_now, 1), 'snr_max': round(self.snr_max, 1),
                'dur': round(t - self.t0 + row_s, 1), 'quiet': self.last < t,
                'rec': self.part if self.slot is not None else 0, 'capped': self.capped,
                'listen': self.listen and self.slot is not None,
                'overload': self.overload}

    def summary(self, row_s):
        return {'t': round(self.t0, 2), 'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.t0)),
                'f': round(self.freq), 'dur': round(self.last - self.t0 + row_s, 2),
                'snr_max': round(self.snr_max, 1), 'snr_mean': round(self.snr_sum / self.rows, 1),
                **({'overload': True} if self.overload else {})}


class RecLink:
    """The pipe to the recording process (rec49_rec.py), restarted if it dies."""

    def __init__(self, on_audio=None):
        self.ctx = multiprocessing.get_context('spawn')
        self.proc = self.conn = None
        self.on_audio = on_audio               # live audio blocks from the recording process
        self.lock = threading.Lock()           # worker thread + shutdown both send
        self.closed = False
        self.start()

    def start(self):
        import rec49_rec
        r, w = self.ctx.Pipe(duplex=False)
        ar, aw = self.ctx.Pipe(duplex=False)   # back channel: live audio
        self.proc = self.ctx.Process(target=rec49_rec.main, args=(r, str(APP_DIR), aw),
                                     name='rec49-rec', daemon=True)
        self.proc.start()
        r.close()
        aw.close()
        self.conn = w
        threading.Thread(target=self.audio_reader, args=(ar,), daemon=True).start()

    def audio_reader(self, ar):
        """Always drain the back channel (a full pipe would stall the recordings)."""
        while True:
            try:
                msg = ar.recv()
            except (EOFError, OSError):
                return                         # that recording process has gone
            if msg[0] == 'audio' and self.on_audio:
                try:
                    self.on_audio(msg[1])
                except Exception:
                    pass

    def send(self, msg):
        if self.closed:
            return False
        try:
            with self.lock:
                self.conn.send(msg)
            return True
        except (OSError, EOFError, ValueError) as e:
            print(f'recording process lost ({e}): restarting it', flush=True)
            try:
                self.proc.kill()
            except Exception:
                pass
            self.start()
            return False

    def close(self, timeout=20):
        try:
            with self.lock:
                self.closed = True
                self.conn.send(('quit',))
            self.proc.join(timeout)
        except Exception:
            pass


class Engine:
    """Reads the tap, builds rows, detects signals. Runs in its own threads."""

    def __init__(self, cfg, publish):
        self.c = cfg
        self.publish = publish                 # called with each row's live dict
        self.q = queue.Queue(QUEUE_CHUNKS)
        self.dropped = 0
        self.conn = None                       # (port, rate, freq, gain) from ps
        self.tuning = None                     # {'cf','sr','pid'} from OpenWebRX+
        self.pnames = {}                       # 'rtlsdr|50' -> 'RTL-SDR 50'
        self.owrx_ok = False
        self.owrx_send = None                  # coroutine fn(str), set while the websocket is up
        self.band = None                       # current band dict, or None
        self.pending = None                    # (band id, time) after a switch request
        self.rewarm = False                    # set after a gain change: relearn the floor
        self.scan = None                       # birdie scan: running dict, or its result
        self.strong_t = 0.0                    # last row with a bin strong_db over the median
        self.clip = deque(maxlen=4)            # % of samples at ADC full scale, last 4 rows (1 s)
        self._ow = (None, {})                  # (mtime, profiles) of OpenWebRX+'s settings
        self.state, self.reason = 'STARTING', ''
        self.geo = None
        self.signals = {}
        self.recent = deque(maxlen=RECENT_MAX)
        self.rows_done = 0
        self.t_start = None
        self.cpu = 0.0
        # recording
        self.audio_out = None                  # set by the web part: live audio to listeners
        self.rec_switch = False                # recording on/off changed (worker closes slots)
        self.n_in = 0                          # samples taken from the tap (live-audio gate clock)
        self.row_n = 0                         # sample count at the end of the current row
        self.link = RecLink(on_audio=lambda b: self.audio_out and self.audio_out(b))
        self.ring = deque()                    # last pre_s of raw sample chunks
        self.ring_n = 0
        self.streaming = False                 # raw chunks go to the recording process
        self.slot_sig = {}                     # slot -> signal id
        self.capped = []                       # [freq, time gone] of capped signals
        self.disk_ok, self.rec_note, self._disk_t = True, '', 0.0
        self._load_recent()

    # ── reader: connector -> queue (whole 8-byte samples only) ──────────────
    def reader(self):
        while True:
            c = connector()
            if not c:
                self.conn = None
                time.sleep(3)
                continue
            try:
                s = socket.create_connection(('127.0.0.1', c[0]), timeout=10)
            except OSError:
                time.sleep(3)
                continue
            self.conn = c
            self.q.put(None)                   # marks a new session for the worker
            print(f'reading connector port {c[0]} ({c[1]} S/s at {c[2]} Hz, gain {c[3]})', flush=True)
            carry = b''
            try:
                while True:
                    d = s.recv(CHUNK)
                    if not d:
                        break
                    d = carry + d
                    cut = len(d) - len(d) % 8
                    d, carry = d[:cut], d[cut:]
                    try:
                        self.q.put_nowait(d)
                    except queue.Full:
                        self.dropped += len(d) // 8
            except OSError as e:
                print(f'connector read: {e}', flush=True)
            finally:
                s.close()
            self.conn = None
            time.sleep(2)

    # ── geometry for one tuning ─────────────────────────────────────────────
    def make_geo(self, cf, sr, band):
        c = self.c
        n = int(c['fft_size'])
        f = cf + (np.arange(n) - n / 2) * sr / n
        watch = (f >= band['lo_hz']) & (f <= band['hi_hz']) & (np.abs(f - cf) > c['dc_guard_hz'])
        idx = np.nonzero(watch)[0]
        bin_hz = sr / n
        fw = f[idx]
        ign = np.zeros(len(idx), bool)
        for item in band.get('ignore', []):
            ign |= np.abs(fw - float(item[0])) <= float(item[1])
        nbars = max(1, int(round((band['hi_hz'] - band['lo_hz']) / c['bar_hz'])))
        edges = np.linspace(band['lo_hz'], band['hi_hz'], nbars + 1)
        bar_of = np.clip(np.searchsorted(edges, fw, side='right') - 1, 0, nbars - 1)
        k = max(1, int(round(c['wide_hz'] / bin_hz)))
        return {'cf': cf, 'sr': sr, 'band': band['id'], 'n': n, 'idx': idx, 'f': fw, 'bin_hz': bin_hz,
                'ign': ign, 'nbars': nbars, 'bar_of': bar_of, 'k': k,
                'kernel': np.ones(k) / k,
                'norm': np.convolve(np.ones(len(idx)), np.ones(k) / k, mode='same'),
                'win': np.hanning(n).astype(np.float32),
                'shape': np.zeros(len(idx)),
                'stale': np.zeros(len(idx), bool),     # shape errors: relearn fast (set by detect)
                'held': np.zeros(len(idx), bool),      # bins of tracked signals: never learnt
                'bfloor': self.birdie_floor(fw, band),  # accepted birdies: minimum floor per bin
                'fhist': deque(),                      # (t, band floor) of the last 2 s
                'row_n': int(round(sr * c['row_s'])),
                't0': time.time()}

    def birdie_floor(self, fw, band):
        """Per-bin minimum floor (dB over the band median) from the band's accepted
        birdies [[freq_hz, half_width_hz, level_db, note], ...]: level + birdie_margin_db.
        A signal then has to reach start_db over the birdie to count."""
        out = np.full(len(fw), -1e9)
        for b in band.get('birdies', []):
            m = np.abs(fw - float(b[0])) <= float(b[1])
            out[m] = np.maximum(out[m], float(b[2]) + self.c['birdie_margin_db'])
        return out

    # ── birdie calibration scan (antenna connected, no real signals wanted) ──
    def scan_start(self):
        g = self.geo
        if self.state not in ('RUNNING', 'WARMUP') or g is None or self.band is None:
            return 'not running on a band'
        if isinstance(self.scan, dict) and self.scan.get('state') == 'running':
            return 'a scan is already running'
        self.scan = {'state': 'running', 'band': g['band'], 'geo': g,
                     'dur': float(self.c['birdie_scan_s']), 'R': []}
        print(f'birdie scan started on band {g["band"]}', flush=True)
        return None

    def scan_cancel(self, why):
        if isinstance(self.scan, dict) and self.scan.get('state') == 'running':
            print(f'birdie scan cancelled: {why}', flush=True)
            self.scan = {'state': 'cancelled', 'band': self.scan['band'], 'reason': why}

    def scan_row(self, rel, t):
        sc, g = self.scan, self.geo
        if not isinstance(sc, dict) or sc.get('state') != 'running':
            return
        if sc['geo'] is not g:
            self.scan_cancel('band or tuning changed')
            return
        sc['R'].append(rel.astype(np.float32))
        if len(sc['R']) * self.c['row_s'] >= sc['dur']:
            self.scan = self.scan_result(sc, g)

    def scan_result(self, sc, g):
        """Peaks in the raw level (over the band median, no learnt shape): bins whose
        mean is >= 1.5 dB, neighbours within 1 kHz grouped into one candidate."""
        R = np.array(sc['R'])
        lin = (10.0 ** (R / 10.0)).mean(axis=0)
        mean = 10.0 * np.log10(lin)
        on3 = (R >= 3.0).mean(axis=0)
        fw = g['f']
        hot = np.nonzero(mean >= 1.5)[0]
        groups = []
        for i in hot:
            if groups and fw[i] - fw[groups[-1][-1]] <= 1000:
                groups[-1].append(i)
            else:
                groups.append([i])
        cands = []
        for grp in groups:
            grp = np.array(grp)
            top = grp[np.argmax(mean[grp])]
            w = np.clip(lin[grp] - 1.0, 0.0, None)
            f = float((fw[grp] * w).sum() / w.sum()) if w.sum() > 0 else float(fw[top])
            f *= 1.0 + self.c['ppm'] * 1e-6
            near = np.abs(fw - fw[top]) <= 1500
            pk = fw[near][np.argmax(R[:, near], axis=1)]
            lvl, on = float(mean[top]), float(on3[top])
            p90 = float(np.percentile(R[:, grp], 90, axis=0).max())   # floor for a wobbling hump
            half = (fw[grp[-1]] - fw[grp[0]] + g['bin_hz']) / 2 + 500  # whole hump + 0.5 kHz
            cands.append({'f': round(f), 'level': round(lvl, 1), 'on': round(100 * on),
                          'p90': round(max(p90, lvl), 1), 'half_hz': round(max(1000.0, half)),
                          'max': round(float(R[:, top].max()), 1),
                          'width_khz': round(float(fw[grp[-1]] - fw[grp[0]] + g['bin_hz']) / 1000, 1),
                          'spread_hz': round(float(np.std(pk))),
                          'tick': lvl >= 2.5 and on >= 0.2})
        print(f'birdie scan done on band {sc["band"]}: {len(cands)} candidate(s)', flush=True)
        return {'state': 'done', 'band': sc['band'], 'rows': len(R), 'gain_db': self.profile_gain(),
                'time': time.strftime('%H:%M:%S'), 'cands': cands}

    def scan_live(self):
        sc = self.scan
        if not isinstance(sc, dict):
            return None
        if sc.get('state') == 'running':
            return {'state': 'running', 'band': sc['band'], 'done': round(len(sc['R']) * self.c['row_s']),
                    'dur': round(sc['dur'])}
        return sc

    def set_birdies(self, bid, lst):
        """Apply a band's new birdie list at once (the settings file is already written)."""
        for b in self.c['bands']:
            if b['id'] == bid:
                b['birdies'] = lst
                g = self.geo
                if g is not None and g['band'] == bid:
                    g['bfloor'] = self.birdie_floor(g['f'], b)
        print(f'birdies for band {bid}: {len(lst)}', flush=True)

    @staticmethod
    def name_matches(name, profile):
        """OpenWebRX+ names profiles "<sdr name> <profile name>", e.g. "RTL-SDR 446"."""
        return bool(name) and (name == profile or name.endswith(' ' + profile))

    def profile_name(self):
        pid = (self.tuning or {}).get('pid')
        return self.pnames.get(pid) or (pid.split('|')[-1] if pid else None)

    def fits(self, band, cf, sr):
        """The band lies inside the clean part of the tuning (+-45 % of the rate)."""
        return band['lo_hz'] >= cf - 0.45 * sr and band['hi_hz'] <= cf + 0.45 * sr

    def find_band(self, cf, sr):
        name = self.pnames.get((self.tuning or {}).get('pid')) if self.tuning else None
        for b in self.c['bands']:
            if name is not None:
                if self.name_matches(name, b['profile']):
                    return b
            elif self.fits(b, cf, sr):         # names not known yet / no websocket
                return b
        return None

    def check_tuning(self):
        """Decide RUNNING / PAUSED from OpenWebRX+'s tuning (fallback: connector args)."""
        if not self.conn:
            return 'NO SDR', 'no rtl_connector running (is OpenWebRX+ up, dongle plugged in?)'
        if self.tuning:
            cf, sr = self.tuning['cf'], self.tuning['sr']
        else:
            cf, sr = self.conn[2], self.conn[1]
        b = self.find_band(cf, sr)
        prof = self.profile_name() or '?'
        if b is None:
            self.band = None
            return 'PAUSED', (f'OpenWebRX+ is on profile {prof} ({cf / 1e6:.3f} MHz): not a recorder band. '
                              f'Pick a band above.')
        if not self.fits(b, cf, sr):
            self.band = None
            if self.pending and self.pending[0] == b['id']:
                # OpenWebRX+ sends the new profile before its new frequency
                return 'SWITCHING', f'OpenWebRX+ is switching to {b["name"]}'
            return 'PAUSED', (f'profile {prof} is tuned to {cf / 1e6:.3f} MHz / {sr / 1e6:g} MS/s, which does not '
                              f'cover {b["name"]}')
        if self.geo is None or (self.geo['cf'], self.geo['sr'], self.geo['band']) != (cf, sr, b['id']):
            self.reset_rec()
            self.geo = self.make_geo(cf, sr, b)
            self.signals.clear()
        self.band = b
        if self.pending and self.pending[0] == b['id']:
            self.pending = None
        return 'RUNNING', ''

    def profile(self):
        """The current profile's settings dict from OpenWebRX+'s settings file (fresh read)."""
        pid = (self.tuning or {}).get('pid')
        if not pid:
            return None
        try:
            d = json.loads(OWRX_SETTINGS.read_text())
        except (OSError, ValueError):
            return None
        dev, _, key = pid.partition('|')
        return d.get('sdrs', {}).get(dev, {}).get('profiles', {}).get(key)

    def profile_gain(self):
        """rf_gain of the current profile from OpenWebRX+'s settings (re-read on change)."""
        pid = (self.tuning or {}).get('pid')
        if not pid or '|' not in pid:
            return None
        try:
            mt = OWRX_SETTINGS.stat().st_mtime
            if mt != self._ow[0]:
                d = json.loads(OWRX_SETTINGS.read_text())
                self._ow = (mt, {f'{dev}|{k}': p for dev, sdr in d.get('sdrs', {}).items()
                                 for k, p in sdr.get('profiles', {}).items()})
        except (OSError, ValueError):
            return None
        g = self._ow[1].get(pid, {}).get('rf_gain')
        return g if isinstance(g, (int, float)) else None

    def bands_info(self):
        return [{'id': b['id'], 'name': b['name']} for b in self.c['bands']]

    def request_band(self, bid, loop):
        """Ask OpenWebRX+ to switch to the band's profile (user picked it on the page)."""
        b = next((x for x in self.c['bands'] if x['id'] == bid), None)
        if b is None:
            return f'unknown band {bid}'
        pid = next((p for p, n in self.pnames.items() if self.name_matches(n, b['profile'])), None)
        if pid is None:
            return f'OpenWebRX+ has no profile "{b["profile"]}"'
        if not self.owrx_send:
            return 'no connection to OpenWebRX+'
        self.pending = (bid, time.time())
        msg = json.dumps({'type': 'selectprofile', 'params': {'profile': pid}})
        asyncio.run_coroutine_threadsafe(self.owrx_send(msg), loop) if loop else None
        print(f'band switch requested: {b["name"]} -> profile {pid}', flush=True)
        return None

    # ── worker: queue -> rows -> detection ──────────────────────────────────
    def worker(self):
        buf = bytearray()
        t_cpu, t_wall = time.process_time(), time.time()
        while True:
            try:
                d = self.q.get(timeout=1)
            except queue.Empty:                # no samples: say why, keep the page alive
                state, reason = self.check_tuning()
                if state == 'RUNNING':
                    state, reason = 'NO DATA', 'connector running but sending nothing'
                if (state, reason) != (self.state, self.reason):
                    print(f'{state}: {reason}', flush=True)
                self.state, self.reason = state, reason
                self.publish(self.idle_live())
                continue
            if d is None:                      # new connector session: start clean
                buf.clear()
                self.reset_rec()
                self.geo = None
                self.signals.clear()
                continue
            buf += d
            self.n_in += len(d) // 8
            state, reason = self.check_tuning()
            if state != 'RUNNING':
                buf.clear()
                if self.slot_sig or self.ring:
                    self.reset_rec()
                # forget the signals too: slots are only given when a signal starts, so a
                # signal kept over a pause (e.g. a visit to 868) came back with no slot and
                # no sound until Recording was switched; now it starts again as new
                self.signals.clear()
                if (state, reason) != (self.state, self.reason):
                    print(f'{state}: {reason}', flush=True)
                self.state, self.reason = state, reason
                now = time.time()
                if now - getattr(self, '_idle_pub', 0) >= 1:
                    self._idle_pub = now
                    self.publish(self.idle_live())
                continue
            if self.state != 'RUNNING':
                print('RUNNING', flush=True)
            self.state, self.reason = state, reason
            g = self.geo
            if self.rec_switch:                # recording switched on/off: close what runs now,
                self.rec_switch = False        # then pick up every signal still on (recorded,
                self.reset_rec()               # or heard when off), capped ones too
                self.capped = []
                tn = time.time()
                for sig in list(self.signals.values()):
                    sig.capped = False
                    self.rec_start(sig, tn)
            if self.rewarm:                    # gain changed: warm up again at the new level
                self.rewarm = False
                self.scan_cancel('gain changed')
                self.reset_rec()
                g['t0'] = time.time()
                self.signals.clear()
            self.ring_add(d, g['sr'])
            if self.streaming and not self.link.send(('iq', d, self.n_in)):
                self.link_lost()
            self.check_disk()
            need = g['row_n'] * 8
            while len(buf) >= need:
                iq = np.frombuffer(bytes(buf[:need]), dtype=np.complex64)
                del buf[:need]
                self.row_n = self.n_in - len(buf) // 8
                self.row(iq, time.time())
            now = time.time()
            if now - t_wall >= 5:
                self.cpu = 100.0 * (time.process_time() - t_cpu) / (now - t_wall)
                t_cpu, t_wall = time.process_time(), now

    def pending_id(self):
        if self.pending and time.time() - self.pending[1] > 15:
            self.pending = None                # OpenWebRX+ did not follow
        return self.pending[0] if self.pending else None

    def idle_live(self):
        return {'state': self.state, 'reason': self.reason, 'host': HOST,
                'bands': self.bands_info(), 'band': None, 'pending': self.pending_id(),
                'profile': self.profile_name(), 'owrx_ok': self.owrx_ok,
                'gain_db': self.profile_gain(), 'gains': GAINS}

    def row(self, iq, t):
        c, g = self.c, self.geo
        # ADC clipping: the dongle's 8-bit samples arrive as floats, full scale = +-1.0
        self.clip.append(100.0 * float(np.count_nonzero(np.abs(iq.view(np.float32)) >= 0.995))
                         / (2 * len(iq)))
        n = g['n']
        nfr = len(iq) // n
        fr = iq[:nfr * n].reshape(nfr, n) * g['win']
        spec = np.fft.fftshift(np.fft.fft(fr, axis=1), axes=1)
        p = (spec.real ** 2 + spec.imag ** 2).mean(axis=0)[g['idx']]
        pdb = 10.0 * np.log10(p + 1e-20)
        band = float(np.median(pdb))
        rel = pdb - band
        warm = (t - g['t0']) < c['warmup_s']

        # fix 1: the band floor jumped (antenna unplugged, bridge, ...): the learnt shape
        # no longer fits, so start again from a flat shape
        fh = g['fhist']
        fh.append((t, band))
        while fh and t - fh[0][0] > 2.0:
            fh.popleft()
        old = [b for (tt, b) in fh if t - tt >= 1.0]
        # a strong nearby transmitter lifts the whole band (overload, its own wideband
        # noise): that is NOT an antenna change, so no floor jump while one is on
        if float(rel.max()) >= c['strong_db']:
            self.strong_t = t
        if (not warm and old and t - self.strong_t > 3.0
                and abs(band - float(np.median(old))) >= c['floor_jump_db']):
            print(f'floor jump {float(np.median(old)):.1f} -> {band:.1f} dB: WARMUP again', flush=True)
            self.reset_rec()
            self.signals.clear()
            g['shape'][:] = 0.0
            g['stale'][:] = False
            g['held'][:] = False
            g['t0'] = t
            fh.clear()
            warm = True

        self.scan_row(rel, t)
        snr_n = rel - np.maximum(g['shape'], g['bfloor'])   # accepted birdies raise the floor
        ex = 10.0 ** (snr_n / 10.0)
        snr_w = 10.0 * np.log10(np.convolve(ex, g['kernel'], mode='same') / g['norm'])
        snr = np.maximum(snr_n, snr_w)
        snr[g['ign']] = 0.0

        keep = snr >= c['end_db']
        start = snr >= c['start_db']

        # shape: never learnt on or near (wide kernel) a TRACKED signal (g['held'], from
        # the last row's detect; during WARMUP every bin over end_db counts). Bins over
        # end_db that belong to no signal, and "signals" judged to be shape errors, are
        # in g['stale'] and are learnt fast: a floor mismatch then dies away, while a
        # real signal (it started at start_db and is tracked) is never touched
        base = keep if warm else g['held']
        near = np.convolve(base.astype(float), np.ones(2 * g['k'] + 1), mode='same') > 0
        learn = ~near
        alpha = np.full(len(rel), 0.2 if warm else min(1.0, c['row_s'] / c['shape_tau_s']))
        alpha[g['stale']] = max(alpha[0], min(1.0, c['row_s'] / c['relearn_tau_s']))
        g['shape'][learn] += alpha[learn] * (rel[learn] - g['shape'][learn])

        if not warm:
            self.detect(t, keep, start, snr, snr_n, pdb)
            self.rec_parts(t)
            self.rec_gate(t)
        self.rows_done += 1
        self.publish(self.live(t, band, snr, warm))

    def detect(self, t, keep, start, snr, snr_n, pdb):
        c, g = self.c, self.geo
        gap = max(0, int(round(c['merge_hz'] / g['bin_hz'])))
        on = np.nonzero(keep)[0]
        runs = []
        if len(on):
            s0 = prev = on[0]
            for i in on[1:]:
                if i - prev > gap + 1:
                    runs.append((s0, prev))
                    s0 = i
                prev = i
            runs.append((s0, prev))
        seen = set()
        row_max = float(snr.max()) if len(snr) else 0.0   # strongest bin this row
        g['stale'][:] = False
        g['held'][:] = False
        for a, b in runs:
            seg = slice(a, b + 1)
            # frequency = power centroid of the signal's bins (power over the floor):
            # exact for a blank carrier, and the centre of FM, whose strongest bin
            # hops between sidebands
            w = np.clip(10.0 ** (snr_n[seg] / 10.0) - 1.0, 0.0, None)
            if w.sum() > 0:
                f = float((g['f'][seg] * w).sum() / w.sum())
            else:
                f = float(g['f'][a + int(np.argmax(snr_n[seg]))])
            f *= 1.0 + c['ppm'] * 1e-6
            level = float(snr[seg].max())
            # same signal if within match_hz of a tracked one
            best = None
            for sig in self.signals.values():
                dist = abs(sig.f_now - f)
                if dist <= c['match_hz'] and (best is None or dist < abs(best.f_now - f)):
                    best = sig
            # wider than any real signal and not strong = the learnt shape is wrong there
            wide = (b - a + 1) * g['bin_hz'] > c['max_sig_hz'] and level < c['strong_db']
            if best is not None:
                if wide:
                    if best.wide_t is None:
                        best.wide_t = t
                elif best.id not in seen:
                    best.wide_t = None
                if best.wide_t is not None and t - best.wide_t >= c['wide_relearn_s']:
                    best.relearn = True        # wide + weak for wide_relearn_s
                if best.id not in seen:
                    best.lvl_avg += min(1.0, 4 * c['row_s'] / c['weak_s']) * (level - best.lvl_avg)
                if t - best.t0 >= c['weak_s'] and best.lvl_avg < c['start_db']:
                    best.relearn = True        # on for weak_s, averaging under start_db
                if best.relearn:               # sticky: every piece, until the "signal" ends
                    k = g['k']
                    g['stale'][max(0, a - k):b + k + 1] = True
                else:
                    g['held'][seg] = True
                if best.id in seen:            # a second piece of the same signal
                    if level > best.snr_now:
                        best.f_now, best.snr_now = f, level
                    continue
                best.update(t, f, level)
                best.last_n = self.row_n       # stream sample count at the end of its last "on" row
                seen.add(best.id)
            elif not start[seg].any():
                g['stale'][seg] = True         # over end_db, no signal: a floor error
            else:
                g['held'][seg] = True
                sig = Signal(t, f, level)
                sig.last_n = self.row_n
                self.signals[sig.id] = sig
                seen.add(sig.id)
                if row_max >= c['ovl_strong_db'] and level <= row_max - c['ovl_below_db']:
                    sig.overload = True        # most likely an overload product of the strong one
                elif (self.clip and self.clip[-1] >= c.get('ovl_clip_pct', 0.1)
                        and level < row_max - c.get('ovl_clip_db', 6)):
                    sig.overload = True        # ADC clipping now: anything but the strongest is a product
                self.capped = [x for x in self.capped if t - x[1] <= c['rearm_s']]
                if any(abs(x[0] - f) <= c['match_hz'] and abs(x[2] - level) <= c.get('rearm_db', 8)
                       for x in self.capped):
                    sig.capped = True          # same carrier, same level, back within rearm_s: log only
                    sig.cap_kind = 'parts'
                self.rec_start(sig, t)
        for sid in list(self.signals):
            sig = self.signals[sid]
            if t - sig.last > c['hang_s']:
                del self.signals[sid]
                self.rec_stop(sig, t)
                if sig.capped and sig.cap_kind == 'parts':
                    self.capped.append([sig.freq, t, sig.snr_sum / max(1, sig.rows)])
                summ = sig.summary(c['row_s'])
                summ['band'] = g['band']
                summ['rec'] = sig.parts
                if summ['dur'] >= c['min_s']:
                    self.recent.appendleft(summ)
                    self._log(summ)

    def live(self, t, band, snr, warm):
        g = self.geo
        bars = np.zeros(g['nbars'])
        np.maximum.at(bars, g['bar_of'], snr)
        wf = np.clip(np.round(snr), 0, 60).astype(int)
        sigs = sorted((s.live(t, self.c['row_s']) for s in self.signals.values()), key=lambda d: d['f'])
        return {'state': 'WARMUP' if warm else self.state, 'reason': self.reason, 'host': HOST,
                't': t, 'cf': g['cf'], 'sr': g['sr'], 'gain': self.conn[3] if self.conn else '?',
                'gain_db': self.profile_gain(), 'gains': GAINS,
                'profile': self.profile_name(), 'owrx_ok': self.owrx_ok,
                'bands': self.bands_info(), 'band': g['band'], 'pending': self.pending_id(),
                'band_name': self.band['name'] if self.band else '',
                'floor_db': round(band, 1), 'bars': [round(float(v), 1) for v in bars],
                'wf': wf.tolist(), 'lo': self.band['lo_hz'], 'hi': self.band['hi_hz'],
                'wf_lo': round(float(g['f'][0])), 'wf_hi': round(float(g['f'][-1])),
                'bar_hz': self.c['bar_hz'],
                'start_db': self.c['start_db'], 'end_db': self.c['end_db'],
                'signals': sigs, 'recent': list(self.recent)[:RECENT_MAX],
                'cpu': round(self.cpu, 1), 'dropped': self.dropped, 'bin_hz': round(g['bin_hz'], 1),
                'clip_pct': round(max(self.clip), 3) if self.clip else 0.0,
                'rec_busy': sum(1 for x in self.signals.values() if x.slot is not None and not x.listen),
                'rec_slots': self.c['rec_slots'], 'record': bool(self.c.get('record', True)),
                'rec_note': self.rec_note if self.c.get('record', True) else
                            'recording OFF: watching and live sound only, nothing is saved',
                'birdies': self.band.get('birdies', []),
                'birdie_margin_db': self.c['birdie_margin_db'], 'scan': self.scan_live(),
                'gps': GPS_BADGE['v'], 'batt': BATT.state() if BATT else None}

    # ── recording control (the work itself is in the recording process) ──────
    def ring_add(self, d, sr):
        self.ring.append(d)
        self.ring_n += len(d)
        lim = int((self.c['pre_s'] + 0.3) * sr * 8)
        while self.ring and self.ring_n - len(self.ring[0]) >= lim:
            self.ring_n -= len(self.ring.popleft())

    def check_disk(self):
        now = time.time()
        if now - self._disk_t < 30:
            return
        self._disk_t = now
        try:
            free = store.free_gb()
        except OSError as e:
            free, self.rec_note = 0.0, f'recordings folder: {e}'
        ok = free >= self.c['min_free_gb']
        if ok != self.disk_ok:
            print(f'disk free {free:.1f} GB: recording {"on" if ok else "OFF"}', flush=True)
        self.disk_ok = ok
        self.rec_note = '' if ok else f'only {free:.1f} GB free: not recording (detection carries on)'

    def meta(self, sig, t):
        pos = getattr(sig, 'pos', None)            # GPS fix when this part started
        return {'f': round(sig.freq), 'snr_max': round(sig.snr_max, 1),
                'snr_mean': round(sig.snr_sum / sig.rows, 1), 'sig_dur': round(t - sig.t0, 1),
                'lat': pos[0] if pos else None, 'lon': pos[1] if pos else None,
                # end of the audio to keep: tail_s after the last row the carrier was on
                # (the hang_s wait before a signal ends is cut off the recording)
                'end_n': getattr(sig, 'last_n', 0) + int(round(self.c.get('tail_s', 0.2) * self.geo['sr']))}

    def rec_start(self, sig, t):
        c, g = self.c, self.geo
        if sig.capped or sig.overload or getattr(self, 'closing', False):
            return
        # recording switched off or disk full: the slot still runs, for the live sound only
        save = bool(c.get('record', True)) and self.disk_ok
        free = [k for k in range(int(c['rec_slots'])) if k not in self.slot_sig]
        if not free:                           # all busy: take the slot of a long one
            old = [x for x in self.signals.values()
                   if x.slot is not None and t - x.rec_t0 > c['part_s']]
            if not old:
                return
            victim = min(old, key=lambda x: x.rec_t0)
            free = [victim.slot]
            self.rec_stop(victim, t)
            victim.capped = True               # this signal only: not remembered once it ends,
            victim.cap_kind = 'slot'           # so the next over on that channel is recorded
        slot = free[0]
        info = {'sr': g['sr'], 'shift_hz': sig.f_now / (1.0 + c['ppm'] * 1e-6) - g['cf'],
                'chan_hz': self.band.get('chan_hz', c['chan_hz']), 'pre_s': c['pre_s'],
                'band': g['band'], 't': t, 'sig': sig.id, 'kbps': c['mp3_kbps'], 'f': round(sig.f_now),
                'n_end': self.n_in, 'save': save, 'hold_s': c['hang_s'] + 1.0}
        ring = None
        if not self.streaming:
            ring = b''.join(self.ring)
        if not self.link.send(('start', slot, info, ring)):
            self.link_lost()
            return
        self.streaming = True
        sig.slot, sig.part, sig.part_t0, sig.rec_t0 = slot, 1, t, t
        sig.rec_f = sig.f_now
        sig.listen = not save
        sig.pos = gps_pos()
        self.slot_sig[slot] = sig.id

    def rec_parts(self, t):
        c = self.c
        for sig in list(self.signals.values()):
            # follow the signal: the first row's frequency can be off by kHz (key-up chirp)
            if sig.slot is not None and sig.rec_f is not None:
                now_f = float(np.median(list(sig.freqs)[-8:]))
                if abs(now_f - sig.rec_f) > c['retune_hz']:
                    shift = now_f / (1.0 + c['ppm'] * 1e-6) - self.geo['cf']
                    if self.link.send(('tune', sig.slot, shift)):
                        sig.rec_f = now_f
                    else:
                        self.link_lost()
                        return
            if sig.slot is None or t - sig.part_t0 < c['part_s']:
                continue
            if sig.listen:                     # recording off: nothing saved, so no parts and no
                continue                       # cap; a long one only gives way when slots are full
            mp = (self.band or {}).get('max_parts', c['max_parts'])   # per band; 0 = no cap
            if mp and sig.part >= mp:          # long carrier: log only from now on
                self.rec_stop(sig, t)
                sig.capped = True
                sig.cap_kind = 'parts'
            elif self.link.send(('part', sig.slot, self.meta(sig, t))):
                sig.part += 1
                sig.part_t0 = t
                sig.pos = gps_pos()
            else:
                self.link_lost()

    def rec_gate(self, t):
        """Live listening: this row's verdict per recording slot (above the end threshold
        this row = open). The recording process uses the latest one for weak signals."""
        if not self.slot_sig:
            return
        st = {s.slot: s.last >= t for s in self.signals.values() if s.slot is not None}
        if not self.link.send(('gate', self.row_n, st)):
            self.link_lost()

    def rec_stop(self, sig, t):
        if sig.slot is None:
            return
        keep = sig.part > 1 or (sig.last - sig.t0 + self.c['row_s']) >= self.c['rec_min_s']
        if not self.link.send(('stop', sig.slot, self.meta(sig, t), keep)):
            self.link_lost()
            return
        self.slot_sig.pop(sig.slot, None)
        sig.slot = None
        sig.parts = sig.part if keep and not sig.listen else 0
        if not self.slot_sig:
            self.streaming = False

    def reset_rec(self):
        """Close every recording (band switch, gain change, new session) and forget the ring."""
        t = time.time()
        for sig in list(self.signals.values()):
            self.rec_stop(sig, t)
        self.ring.clear()
        self.ring_n = 0
        self.streaming = False

    def link_lost(self):
        for sig in self.signals.values():
            sig.slot = None
        self.slot_sig.clear()
        self.streaming = False

    def shutdown(self):
        self.closing = True                    # the worker starts nothing new from here
        self.reset_rec()
        self.link.close()

    # ── signal log ───────────────────────────────────────────────────────────
    def _log(self, summ):
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_DIR / (time.strftime('%Y-%m-%d', time.localtime(summ['t'])) + '.jsonl'), 'a') as fh:
                fh.write(json.dumps(summ) + '\n')
        except OSError as e:
            print(f'log write: {e}', flush=True)

    def _load_recent(self):
        p = LOG_DIR / (time.strftime('%Y-%m-%d') + '.jsonl')
        if p.exists():
            for line in p.read_text().splitlines()[-RECENT_MAX:]:
                try:
                    self.recent.appendleft(json.loads(line))
                except ValueError:
                    pass


# ── OpenWebRX+ tuning watch: handshake only, then listen for config ──────────
async def watch_owrx(eng):
    uri = eng.c['owrx'].rstrip('/').replace('http', 'ws', 1) + '/ws/'
    backoff = 2.0
    cfg = {}
    while True:
        try:
            async with ClientSession() as sess:
                async with sess.ws_connect(uri, heartbeat=None, max_msg_size=0) as ws:
                    # Handshake; afterwards only a selectprofile when the user picks a band.
                    await ws.send_str(f'SERVER DE CLIENT client={HOST}-rec49 type=receiver')
                    eng.owrx_send = ws.send_str
                    eng.owrx_ok = True
                    cfg = {}
                    while True:
                        msg = await asyncio.wait_for(ws.receive(), timeout=60)
                        if msg.type == WSMsgType.TEXT:
                            try:
                                j = json.loads(msg.data)
                            except ValueError:
                                continue
                            if j.get('type') == 'profiles':
                                eng.pnames = {p.get('id'): p.get('name') for p in (j.get('value') or [])}
                            if j.get('type') == 'config':
                                cfg.update({k: v for k, v in (j.get('value') or {}).items() if v is not None})
                                if cfg.get('center_freq') and cfg.get('samp_rate'):
                                    eng.tuning = {'cf': int(cfg['center_freq']), 'sr': int(cfg['samp_rate']),
                                                  'pid': f"{cfg.get('sdr_id')}|{cfg.get('profile_id')}"}
                                    backoff = 2.0
                        elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR, WSMsgType.CLOSE):
                            break
        except Exception as e:
            if not isinstance(e, asyncio.TimeoutError):
                print(f'OpenWebRX+ websocket: {type(e).__name__}: {e}', flush=True)
        eng.owrx_ok = False
        eng.owrx_send = None
        eng.tuning = None
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 30.0)


# ── gain: save rf_gain into the current profile through OpenWebRX+'s admin form ──
def admin_password():
    try:
        for line in SECRETS.read_text().splitlines():
            if line.strip().startswith('OWRX_ADMIN_PASSWORD='):
                return line.split('=', 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return None


async def set_gain(eng, value):
    """Returns None on success, or an error text."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 'bad gain value'
    if value not in GAINS:
        return f'{value} dB is not one of the dongle\'s gain steps'
    if eng.band is None or not eng.tuning:
        return 'no band active: gain not changed'
    pid = eng.tuning['pid']
    dev, _, key = pid.partition('|')
    before = eng.profile()
    if before is None:
        return 'current profile not found in the OpenWebRX+ settings'
    other = sorted((set(before) & OWRX_OPTIONAL) - {'rf_gain', 'bias_tee'})
    if other:
        return (f'profile {before.get("name")} has other optional settings ({", ".join(other)}) that a save '
                f'from here would delete: change its gain in the OpenWebRX+ admin pages')
    pw = admin_password()
    if not pw:
        return 'no OWRX_ADMIN_PASSWORD in secrets.env on the Pi'
    base = eng.c['owrx'].rstrip('/')
    try:
        # unsafe=True: keep cookies from an IP host (127.0.0.1); aiohttp drops them otherwise
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as sess:
            r = await sess.post(base + '/login', data={'user': 'admin', 'password': pw},
                                allow_redirects=False)
            if 'owrx-session' not in r.cookies:
                return 'OpenWebRX+ admin login failed (password in secrets.env?)'
            url = f'{base}/settings/sdr/{quote(dev, safe="")}/profile/{quote(key, safe="")}'
            # bias_tee=0 keeps bias_tee explicitly false (the form would delete it otherwise)
            r = await sess.post(url, data={'rf_gain-select': 'manual', 'rf_gain-manual': f'{value:g}',
                                           'bias_tee': '0'},
                                allow_redirects=False)
            if r.status not in (301, 302, 303) or '/login' in r.headers.get('Location', ''):
                return f'OpenWebRX+ did not accept the gain (HTTP {r.status})'
            await sess.get(base + '/logout', allow_redirects=False)
    except Exception as e:
        return f'OpenWebRX+ admin: {type(e).__name__}'
    for _ in range(30):                        # wait for OpenWebRX+ to write its settings
        if eng.profile_gain() == value:
            break
        await asyncio.sleep(0.1)
    else:
        return 'OpenWebRX+ answered, but its settings do not show the new gain'
    after = eng.profile() or {}
    want = dict(before, rf_gain=value, bias_tee=False)
    if after != want:
        diff = sorted(k for k in set(after) | set(want) if after.get(k) != want.get(k))
        print(f'gain save changed more than the gain: {diff}', flush=True)
        return f'gain saved, but OpenWebRX+ also changed: {", ".join(diff)} (check the admin pages)'
    eng.rewarm = True
    print(f'gain {value:g} dB saved to profile {eng.profile_name()}', flush=True)
    return None


# ── web ──────────────────────────────────────────────────────────────────────
CLIENTS = set()
LISTEN = set()                                 # websockets with sound switched on
LAST = {'msg': None}


async def handle_page(request):
    html = (TMPL_DIR / 'rec49.html').read_text().replace('@HOST@', HOST)
    return web.Response(text=html, content_type='text/html', headers={'Cache-Control': 'no-store'})


async def handle_ws(request):
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    CLIENTS.add(ws)
    try:
        if LAST['msg']:
            await ws.send_str(LAST['msg'])
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                j = json.loads(msg.data)
            except ValueError:
                continue
            if j.get('type') == 'record':
                eng, on = request.app['eng'], bool(j.get('on'))
                err = await asyncio.get_running_loop().run_in_executor(None, save_record, on)
                if err is None and on != bool(eng.c.get('record', True)):
                    eng.c['record'] = on
                    eng.rec_switch = True
                    print(f'recording switched {"ON" if on else "OFF"} on the live page', flush=True)
                if err:
                    await ws.send_str(json.dumps({'type': 'error', 'error': err}))
            if j.get('type') == 'audio':
                (LISTEN.add if j.get('on') else LISTEN.discard)(ws)
            if j.get('type') == 'gain':
                err = await set_gain(request.app['eng'], j.get('value'))
                await ws.send_str(json.dumps({'type': 'gain', 'ok': err is None, 'error': err}))
            if j.get('type') == 'scan':
                err = request.app['eng'].scan_start()
                if err:
                    await ws.send_str(json.dumps({'type': 'error', 'error': err}))
            if j.get('type') == 'birdies':
                eng, bid = request.app['eng'], str(j.get('band'))
                lst, err = clean_birdies(eng, bid, j.get('list'))
                if err is None:
                    err = await asyncio.get_running_loop().run_in_executor(None, save_birdies, bid, lst)
                if err is None:
                    eng.set_birdies(bid, lst)
                await ws.send_str(json.dumps({'type': 'birdies', 'ok': err is None, 'error': err}))
            if j.get('type') == 'band':
                err = request.app['eng'].request_band(str(j.get('id')), asyncio.get_running_loop())
                if err:
                    await ws.send_str(json.dumps({'type': 'error', 'error': err}))
    finally:
        CLIENTS.discard(ws)
        LISTEN.discard(ws)
    return ws


async def handle_recordings_page(request):
    html = (TMPL_DIR / 'rec49-recordings.html').read_text().replace('@HOST@', HOST)
    return web.Response(text=html, content_type='text/html', headers={'Cache-Control': 'no-store'})


async def handle_rec_days(request):
    days = await asyncio.get_running_loop().run_in_executor(None, store.days)
    return web.json_response({'days': days, 'stamp': store.stamp(),
                              'bands': request.app['eng'].bands_info()},
                             headers={'Cache-Control': 'no-store'})


async def handle_rec_list(request):
    band, day = request.query.get('band', ''), request.query.get('day', '')
    if not store.valid(band, day):
        return web.json_response({'error': 'bad band or day'}, status=400)
    d = await asyncio.get_running_loop().run_in_executor(None, store.listing, band, day)
    d['stamp'] = store.stamp()
    return web.json_response(d, headers={'Cache-Control': 'no-store'})


async def handle_rec_stamp(request):
    eng = request.app['eng']
    live = [s for s in eng.signals.values() if s.slot is not None]
    return web.json_response({'stamp': store.stamp(), 'recording': len(live),
                              'band': eng.band['id'] if eng.band else None},
                             headers={'Cache-Control': 'no-store'})


async def handle_rec_delete(request):
    if request.headers.get('X-Delete') != '1':
        return web.json_response({'error': 'missing header'}, status=403)
    try:
        j = await request.json()
    except ValueError:
        return web.json_response({'error': 'bad request'}, status=400)
    band, day, files = str(j.get('band', '')), str(j.get('day', '')), j.get('files')
    if not store.valid(band, day):
        return web.json_response({'error': 'bad band or day'}, status=400)
    if files is not None:
        if not isinstance(files, list) or not all(isinstance(f, str) and store.valid(band, day, f)
                                                  for f in files):
            return web.json_response({'error': 'bad file name'}, status=400)
    kbps = request.app['eng'].c['mp3_kbps']
    n = await asyncio.get_running_loop().run_in_executor(None, store.delete, band, day, files, kbps)
    print(f'deleted {n} recording(s) from {band}/{day}' + (' (whole day)' if files is None else ''), flush=True)
    return web.json_response({'deleted': n})


async def handle_status(request):
    eng = request.app['eng']
    return web.json_response({'state': eng.state, 'reason': eng.reason,
                              'band': eng.band['id'] if eng.band else None,
                              'signals': len(eng.signals), 'host': HOST})


async def send_audio(b):
    for ws in list(LISTEN):
        try:
            await ws.send_bytes(b)
        except Exception:
            LISTEN.discard(ws)


async def broadcast(msg):
    for ws in list(CLIENTS):
        try:
            await ws.send_str(msg)
        except Exception:
            CLIENTS.discard(ws)


async def on_startup(app):
    loop = asyncio.get_running_loop()
    cfg = load_settings()

    def publish(d):
        msg = json.dumps(d, separators=(',', ':'))
        LAST['msg'] = msg
        if CLIENTS:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(broadcast(msg)))

    eng = Engine(cfg, publish)
    app['eng'] = eng

    def audio_out(b):
        if LISTEN:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(send_audio(b)))
    eng.audio_out = audio_out
    threading.Thread(target=gps_badge_poll, daemon=True).start()
    global BATT
    BATT = Batt()
    threading.Thread(target=eng.reader, daemon=True).start()
    threading.Thread(target=eng.worker, daemon=True).start()
    app['owrx_task'] = asyncio.ensure_future(watch_owrx(eng))


async def on_shutdown(app):
    """Service stop: close recordings properly first (KillMode=mixed leaves the recording
    process and lame running for this), then the browsers' websockets, which aiohttp
    would otherwise wait for."""
    eng = app.get('eng')
    if eng:
        await asyncio.get_running_loop().run_in_executor(None, eng.shutdown)
        print('recordings closed', flush=True)
    for ws in list(CLIENTS):
        try:
            await ws.close()
        except Exception:
            pass


def build_app():
    app = web.Application()
    app.router.add_get('/', handle_page)
    app.router.add_get('/ws', handle_ws)
    app.router.add_get('/api/status', handle_status)
    app.router.add_get('/recordings', handle_recordings_page)
    app.router.add_get('/api/rec/days', handle_rec_days)
    app.router.add_get('/api/rec/list', handle_rec_list)
    app.router.add_get('/api/rec/stamp', handle_rec_stamp)
    app.router.add_post('/api/rec/delete', handle_rec_delete)
    app.router.add_static('/static', APP_DIR / 'static')
    store.REC_DIR.mkdir(parents=True, exist_ok=True)
    app.router.add_static('/rec', store.REC_DIR)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == '__main__':
    print(f'rec49 server starting on port {PORT}', flush=True)
    web.run_app(build_app(), host='0.0.0.0', port=PORT, access_log=None, print=None, shutdown_timeout=3)
