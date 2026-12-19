#!/usr/bin/env python3
"""
rec49_rec.py  —  the recording process of the raspi88 recorder (own process = own core).

The detector (rec49_server.py) sends, over one pipe, in order:
  ('start', slot, info, ring)  a new recording; ring = the last seconds of raw samples
                               when nothing was recording (the channelizer starts fresh
                               from them), else None (the channelizer is already running)
  ('iq', bytes, n_end)         raw complex float32 samples, sent only while recording;
                               n_end = stream sample count at the end of this chunk
  ('gate', n, {slot: open})    live listening: the detector's verdict for every sample up
                               to n: open = the slot's signal was above the end threshold
  ('part', slot, meta)         close the current 5-minute part, go on in the next
  ('stop', slot, meta, keep)   close the recording; keep=False deletes it (too short)
  ('quit',)
info['save'] False (recording switched off on the live page): the slot is demodulated for
the live sound only, no file is written.
Each recording starts pre_s seconds in the past (taken from the channelizer's ring),
is demodulated by rec49_dsp and piped into lame. A finished part goes into
rec49_store (index, daily.mp3).

Live listening: the same demodulated audio is also held back until the detector has judged
the row it belongs to (one 0.25 s row), then only the slots whose gate is open are mixed
and sent back over the second pipe as ('audio', int16 bytes at 12 kS/s): silence (nothing
sent) with no signal, and no hiss tail after a carrier drops.
"""

import json
import signal
import subprocess
import sys
import time
import traceback
from collections import deque

import numpy as np

import rec49_dsp as dsp
import rec49_store as store


def log(msg):
    print(f'rec: {msg}', flush=True)


class Recording:
    def __init__(self, slot, info, chz):
        self.slot = slot
        self.info = info
        self.band = info['band']
        self.kbps = info['kbps']
        self.dsp = dsp.Slot(chz, info['shift_hz'], info['chan_hz'])
        self.part = 1
        self.base = None
        self.samples = 0
        self.t_part = None                      # wall time of this part's first sample
        self.day = None
        self.proc = None
        self.tmp = None
        self.save = info.get('save', True)      # False = recording switched off: listen only
        # audio is held back hold_s before it goes to lame, so that at the stop the noise
        # tail (the detector's hang_s wait) can be cut off at meta['end_n']
        self.hold = deque()                     # (n_end, pcm), oldest first
        self.held = 0
        self.hold_max = int(info.get('hold_s', 2.5) * store.AUDIO_HZ)
        self.ratio = info['sr'] / store.AUDIO_HZ   # stream samples per audio sample

    def _open(self, t0):
        self.t_part = t0
        self.samples = 0
        if not self.save:                       # demodulated for live sound, no file
            return
        if self.day is None:
            self.day = time.strftime('%Y-%m-%d', time.localtime(t0))
        dd = store.day_dir(self.band, self.day)
        dd.mkdir(parents=True, exist_ok=True)
        self.tmp = dd / f'.rec-{int(t0)}-{self.slot}-{self.part}.mp3'
        # sidecar: lets the next start save this part if the Pi loses power mid-recording
        self.tmp.with_suffix('.json').write_text(json.dumps(
            {'band': self.band, 'day': self.day, 't_part': t0, 'f': self.info['f'], 'part': self.part,
             'base': self.base, 'sig': self.info['sig'], 'kbps': self.kbps}))
        self.proc = subprocess.Popen(store.lame_cmd(self.kbps, self.tmp), stdin=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)   # lame warns about -r on every file
        self.samples = 0

    def put(self, pcm, n_end):
        if self.proc is None or not len(pcm):
            return
        self.hold.append((n_end, pcm))
        self.held += len(pcm)
        while self.hold and self.held - len(self.hold[0][1]) >= self.hold_max:
            _, p = self.hold.popleft()
            self.held -= len(p)
            self.write(p)

    def flush(self, end_n=None):
        """Write the held audio; with end_n, only the audio up to that stream sample."""
        cut = 0
        while self.hold:
            n_end, p = self.hold.popleft()
            if end_n is not None:
                n0 = n_end - len(p) * self.ratio
                if n0 >= end_n:
                    cut += len(p)
                    continue
                if n_end > end_n:
                    k = max(0, int((end_n - n0) / self.ratio))
                    cut += len(p) - k
                    p = p[:k]
            self.write(p)
        self.held = 0
        return cut / store.AUDIO_HZ

    def write(self, pcm):
        if self.proc is None or not len(pcm):
            return
        try:
            self.proc.stdin.write(pcm.tobytes())
            self.samples += len(pcm)
        except (BrokenPipeError, OSError) as e:
            log(f'lame stopped for slot {self.slot}: {e}')
            self.proc = None

    def _close(self, meta, keep, end_n=None):
        cut = self.flush(end_n)
        if cut > 0.05:
            log(f'slot {self.slot}: noise tail {cut:.1f} s cut off')
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
            p.wait(timeout=30)
        except Exception as e:
            log(f'lame close: {e}')
        self.tmp.with_suffix('.json').unlink(missing_ok=True)
        if not keep or not self.tmp.exists():
            self.tmp.unlink(missing_ok=True)
            return
        if self.base is None:                   # named once, after its first part
            self.base = time.strftime('%H-%M-%S', time.localtime(self.t_part)) + f'_{meta["f"] / 1e6:.6f}MHz'
        name = self.base + ('' if self.part == 1 else f'_p{self.part}') + '.mp3'
        rec = {'file': name, 'band': self.band, 't': round(self.t_part, 2),
               'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.t_part)),
               'f': meta['f'], 'dur': round(self.samples / store.AUDIO_HZ, 2), 'part': self.part,
               'snr_max': meta['snr_max'], 'snr_mean': meta['snr_mean'],
               'sig': self.info['sig'], 'sig_dur': meta['sig_dur']}
        if meta.get('lat') is not None:         # GPS fix at the start of this part (gps_server)
            rec['lat'], rec['lon'] = meta['lat'], meta['lon']
        try:
            rec = store.add(self.band, self.day, rec, self.tmp, self.kbps)
            log(f'saved {self.band}/{self.day}/{rec["file"]} ({rec["dur"]:.1f} s)')
        except Exception as e:
            log(f'store: {type(e).__name__}: {e}')
            self.tmp.unlink(missing_ok=True)

    def start(self, chz):
        pre = chz.past(self.info['pre_s'])
        pre_s = sum(len(X) for _, X in pre) * chz.S / chz.sr
        self._open(self.info['t'] - pre_s)
        out = []
        for n0, X in pre:
            pcm = self.dsp.process(n0, X)
            self.put(pcm, self.info.get('n_end', 0))
            out.append(pcm)
        return out

    def next_part(self, meta):
        self.flush()                            # all held audio belongs to this part
        t_next = self.t_part + self.samples / store.AUDIO_HZ
        self._close(meta, True)
        self.part += 1
        self._open(t_next)

    def fallback_meta(self):
        return {'f': self.info['f'], 'snr_max': None, 'snr_mean': None, 'sig_dur': None}

    def stop(self, meta, keep):
        self._close(meta, keep, meta.get('end_n'))


def salvage():
    """Parts left behind by a power cut or a kill: save what they hold."""
    for side in store.REC_DIR.glob('*/*/.rec-*.json'):
        mp3 = side.with_suffix('.mp3')
        try:
            j = json.loads(side.read_text())
            if mp3.exists() and store.mp3_seconds(mp3) >= 1.0:
                base = j['base'] or (time.strftime('%H-%M-%S', time.localtime(j['t_part'])) +
                                     f'_{j["f"] / 1e6:.6f}MHz')
                rec = {'file': base + ('' if j['part'] == 1 else f'_p{j["part"]}') + '.mp3',
                       'band': j['band'], 't': round(j['t_part'], 2),
                       'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(j['t_part'])),
                       'f': j['f'], 'dur': 0, 'part': j['part'], 'snr_max': None, 'snr_mean': None,
                       'sig': j['sig'], 'sig_dur': None, 'salvaged': True}
                rec = store.add(j['band'], j['day'], rec, mp3, j['kbps'])
                log(f'salvaged {j["band"]}/{j["day"]}/{rec["file"]} ({rec["dur"]:.1f} s)')
        except Exception as e:
            log(f'salvage {side.name}: {type(e).__name__}: {e}')
        side.unlink(missing_ok=True)
        mp3.unlink(missing_ok=True)
    for old in store.REC_DIR.glob('*/*/.rec-*.mp3'):  # no sidecar: nothing to name it by
        old.unlink(missing_ok=True)


class LiveAudio:
    FADE = 60                                   # 5 ms ramps at 12 kS/s: no clicks at the gate
    BLOCK = 600                                 # send in 50 ms blocks
    MAXQ = 400                                  # chunks held back (~3 s): gates stopped coming

    def __init__(self, aconn):
        self.aconn = aconn
        self.fifo = deque()                     # (n_end, {slot: pcm}) waiting for the gate
        self.was = {}                           # slot -> gate open at the last released chunk
        self.buf = []
        self.nbuf = 0

    def add(self, n_end, slot, pcm):
        if self.aconn is None or not len(pcm):
            return
        if self.fifo and self.fifo[-1][0] == n_end:
            self.fifo[-1][1][slot] = pcm
        else:
            self.fifo.append((n_end, {slot: pcm}))
            while len(self.fifo) > self.MAXQ:
                self.fifo.popleft()

    def reset(self):
        self.fifo.clear()
        self.was.clear()

    def gate(self, n, states):
        while self.fifo and self.fifo[0][0] <= n:
            _, ch = self.fifo.popleft()
            mix = None
            for slot, pcm in ch.items():
                op, was = bool(states.get(slot)), self.was.get(slot, False)
                self.was[slot] = op
                if not op and not was:
                    continue
                x = pcm.astype(np.float32)
                k = min(self.FADE, len(x))
                if op and not was:
                    x[:k] *= np.linspace(0.0, 1.0, k, dtype=np.float32)
                elif was and not op:            # carrier gone: 5 ms fade, then silence
                    x[:k] *= np.linspace(1.0, 0.0, k, dtype=np.float32)
                    x[k:] = 0.0
                if mix is None:
                    mix = x
                else:
                    m = max(len(mix), len(x))
                    mix = np.pad(mix, (0, m - len(mix))) + np.pad(x, (0, m - len(x)))
            for slot in [s for s in self.was if s not in ch]:
                del self.was[slot]
            if mix is None:
                self.flush()
                continue
            self.buf.append(np.clip(mix, -32768, 32767).astype(np.int16))
            self.nbuf += len(mix)
            if self.nbuf >= self.BLOCK:
                self.flush()

    def flush(self):
        if not self.buf:
            return
        b = np.concatenate(self.buf).tobytes()
        self.buf, self.nbuf = [], 0
        try:
            self.aconn.send(('audio', b))
        except (OSError, EOFError, ValueError):
            self.aconn = None                   # server gone: recordings carry on


def run(conn, aconn=None):
    salvage()
    chz = None
    recs = {}
    live = LiveAudio(aconn)
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            break
        kind = msg[0]
        try:
            if kind == 'iq':
                if chz is not None and recs:
                    r = chz.feed(np.frombuffer(msg[1], dtype=np.complex64))
                    if r:
                        for rc in recs.values():
                            pcm = rc.dsp.process(*r)
                            rc.put(pcm, msg[2])
                            live.add(msg[2], rc.slot, pcm)
            elif kind == 'gate':
                live.gate(msg[1], msg[2])
            elif kind == 'start':
                _, slot, info, ring = msg
                if ring is not None or chz is None or chz.sr != info['sr']:
                    for rc in recs.values():            # should be none: keep what they have
                        rc.stop(rc.fallback_meta(), True)
                    recs.clear()
                    live.reset()
                    chz = dsp.Channelizer(info['sr'])
                    if ring:
                        chz.feed(np.frombuffer(ring, dtype=np.complex64))
                rc = Recording(slot, info, chz)
                for pcm in rc.start(chz):               # pre-roll: heard too, from the first gate
                    live.add(info.get('n_end', 0), slot, pcm)
                recs[slot] = rc
            elif kind == 'tune':
                _, slot, shift_hz = msg
                if slot in recs and recs[slot].dsp.retune(shift_hz):
                    log(f'slot {slot}: channel moved to {shift_hz:+.0f} Hz from the centre')
            elif kind == 'part':
                _, slot, meta = msg
                if slot in recs:
                    recs[slot].next_part(meta)
            elif kind == 'stop':
                _, slot, meta, keep = msg
                rc = recs.pop(slot, None)
                if rc:
                    rc.stop(meta, keep)
            elif kind == 'quit':
                break
        except Exception:
            log('error:\n' + traceback.format_exc())
    for rc in recs.values():                    # detector gone: keep what was recorded
        rc.stop(rc.fallback_meta(), True)


def main(conn, app_dir, aconn=None):
    sys.path.insert(0, str(app_dir))
    # Ctrl-C / a stray SIGTERM must not cut recordings: the server ends us with ('quit',)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    run(conn, aconn)
