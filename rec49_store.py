#!/usr/bin/env python3
"""
rec49_store.py  —  recordings on disk for the raspi88 recorder (shared by the recording
process and the web server; every change to a day happens under that day's lock).

Layout: ~/rec49/rec/<band>/<YYYY-MM-DD>/
    HH-MM-SS_<MHz>.mp3 (+ _p2, _p3 for later 5-minute parts of the same signal)
    index.jsonl   one line per MP3 (file, band, t, time, f, dur, part, snr_max, snr_mean, sig, sig_dur)
    daily.mp3     every recording of that band and day, in the order they finished,
                  a short beep (2525 Hz, 0.25 s) before each one
    daily.json    {"entries": [{file, off, dur, f, time}], "dur": total s} = where each
                  recording starts in daily.mp3 (the page shows which one is playing)
Kept until deleted on the recordings page. Deleting recordings rebuilds daily.mp3 from
what is left; deleting the last one (or the day) removes the day folder.

MP3s are CBR mono 12 kHz (MPEG-2.5 layer III), so the daily file is plain frame
concatenation: the LAME "Info" frame of each recording is left out (it would carry the
wrong length), and every frame is 576 samples = 48 ms, which gives exact offsets.
"""

import fcntl
import json
import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

REC_DIR = Path.home() / 'rec49' / 'rec'
AUDIO_HZ = 12000
BEEP_HZ, BEEP_S = 2525.0, 0.25

_BR1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
_BR2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
_SR = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def lame_cmd(kbps, out):
    return ['lame', '-r', '-s', str(AUDIO_HZ / 1000), '--bitwidth', '16', '--signed', '--little-endian',
            '-m', 'm', '--cbr', '-b', str(int(kbps)), '--resample', str(AUDIO_HZ / 1000), '-q', '5',
            '--quiet', '-', str(out)]


def frames(data):
    """Yield (offset, length, samples) of each MPEG audio layer III frame."""
    i = 0
    if data[:3] == b'ID3' and len(data) >= 10:
        i = 10 + ((data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | (data[9] & 127))
    while i + 4 <= len(data):
        h = data[i:i + 4]
        if h[0] != 0xFF or (h[1] & 0xE0) != 0xE0:
            break
        ver, layer = (h[1] >> 3) & 3, (h[1] >> 1) & 3
        bri, sri, pad = h[2] >> 4, (h[2] >> 2) & 3, (h[2] >> 1) & 1
        if ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
            break
        br = (_BR1 if ver == 3 else _BR2)[bri] * 1000
        sr = _SR[ver][sri]
        n = (144 * br // sr if ver == 3 else 72 * br // sr) + pad
        if i + n > len(data):
            break
        yield i, n, (1152 if ver == 3 else 576), sr
        i += n


def audio_frames(data):
    """(frame bytes without the Info/Xing frame, seconds)."""
    out, secs = [], 0.0
    for k, (i, n, ns, sr) in enumerate(frames(data)):
        f = data[i:i + n]
        if k == 0 and (b'Info' in f[:64] or b'Xing' in f[:64]):
            continue
        out.append(f)
        secs += ns / sr
    return b''.join(out), secs


def mp3_seconds(path):
    try:
        return audio_frames(Path(path).read_bytes())[1]
    except OSError:
        return 0.0


_beep = {}


def beep(kbps):
    """The beep as MP3 frames (made once with lame, cached in REC_DIR)."""
    if kbps in _beep:
        return _beep[kbps]
    p = REC_DIR / f'.beep-{int(kbps)}.mp3'
    if not p.exists():
        REC_DIR.mkdir(parents=True, exist_ok=True)
        import numpy as np
        n = int(AUDIO_HZ * BEEP_S)
        t = np.arange(n) / AUDIO_HZ
        env = np.minimum(1.0, np.minimum(t, BEEP_S - t) / 0.01)
        pcm = (np.sin(2 * np.pi * BEEP_HZ * t) * env * 8000).astype('<i2').tobytes()
        sil = bytes(int(AUDIO_HZ * 0.15) * 2)
        tmp = p.with_suffix('.tmp')
        subprocess.run(lame_cmd(kbps, tmp), input=sil + pcm + sil, check=True, stderr=subprocess.DEVNULL)
        tmp.rename(p)
    _beep[kbps] = audio_frames(p.read_bytes())
    return _beep[kbps]


def day_dir(band, day):
    return REC_DIR / band / day


def valid(band, day, name=None):
    ok = band.replace('-', '').isalnum() and len(day) == 10 and day[4] == '-' and day[7] == '-' \
        and day.replace('-', '').isdigit()
    if name is not None:
        ok = ok and name.endswith('.mp3') and '/' not in name and not name.startswith('.') \
            and name not in ('daily.mp3',)
    return ok


@contextmanager
def locked(dd):
    dd.mkdir(parents=True, exist_ok=True)
    with open(dd / '.lock', 'w') as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_index(dd):
    out = []
    try:
        for line in (dd / 'index.jsonl').read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return out


def _write_atomic(path, data):
    tmp = path.with_name('.' + path.name + '.tmp')
    if isinstance(data, str):
        tmp.write_text(data)
    else:
        tmp.write_bytes(data)
    os.replace(tmp, path)


def _entry(rec, off):
    return {'file': rec['file'], 'off': round(off, 3), 'dur': rec['dur'], 'f': rec['f'],
            'time': rec['time'], 'part': rec.get('part', 1)}


def add(band, day, rec, mp3_path, kbps):
    """Move a finished MP3 into the day folder, index it and append it to daily.mp3."""
    dd = day_dir(band, day)
    with locked(dd):
        name = rec['file']
        dest = dd / name
        k = 2
        while dest.exists():                     # same second + same frequency: rare
            name = rec['file'][:-4] + f'_{k}.mp3'
            dest = dd / name
            k += 1
        rec['file'] = name
        os.replace(mp3_path, dest)
        body, secs = audio_frames(dest.read_bytes())
        rec['dur'] = round(secs, 2)
        with open(dd / 'index.jsonl', 'a') as fh:
            fh.write(json.dumps(rec) + '\n')
        bframes, bsecs = beep(kbps)
        try:
            dj = json.loads((dd / 'daily.json').read_text())
        except (OSError, ValueError):
            dj = None
        if dj is None or not (dd / 'daily.mp3').exists():
            _rebuild(dd, kbps)
            return rec
        with open(dd / 'daily.mp3', 'ab') as fh:
            fh.write(bframes + body)
        dj['entries'].append(_entry(rec, dj['dur']))
        dj['dur'] = round(dj['dur'] + bsecs + secs, 3)
        _write_atomic(dd / 'daily.json', json.dumps(dj))
    return rec


def _rebuild(dd, kbps):
    recs = [r for r in read_index(dd) if (dd / r['file']).exists()]
    if not recs:
        for n in ('daily.mp3', 'daily.json', 'index.jsonl', '.lock'):
            try:
                (dd / n).unlink()
            except OSError:
                pass
        try:
            dd.rmdir()
        except OSError:
            pass
        return
    bframes, bsecs = beep(kbps)
    parts, entries, off = [], [], 0.0
    for r in recs:
        body, secs = audio_frames((dd / r['file']).read_bytes())
        entries.append(_entry(r, off))
        parts.append(bframes + body)
        off += bsecs + secs
    _write_atomic(dd / 'daily.mp3', b''.join(parts))
    _write_atomic(dd / 'daily.json', json.dumps({'entries': entries, 'dur': round(off, 3)}))


def delete(band, day, files, kbps):
    """Delete the named recordings (None = the whole day). Returns how many were deleted."""
    dd = day_dir(band, day)
    if not dd.is_dir():
        return 0
    with locked(dd):
        recs = read_index(dd)
        gone = {r['file'] for r in recs} if files is None else set(files)
        n = 0
        for name in gone:
            try:
                (dd / name).unlink()
                n += 1
            except OSError:
                pass
        keep = [r for r in recs if r['file'] not in gone]
        if files is None:
            for p in dd.glob('*.mp3'):           # stray files of the day too
                if not p.name.startswith('.'):
                    p.unlink(missing_ok=True)
            keep = []
        _write_atomic(dd / 'index.jsonl', ''.join(json.dumps(r) + '\n' for r in keep))
        _rebuild(dd, kbps)
    return n


def days():
    """[{band, day, n, secs}] newest day first."""
    out = []
    if not REC_DIR.is_dir():
        return out
    for bd in REC_DIR.iterdir():
        if not bd.is_dir() or bd.name.startswith('.'):
            continue
        for dd in bd.iterdir():
            if dd.is_dir() and valid(bd.name, dd.name):
                recs = read_index(dd)
                if recs:
                    out.append({'band': bd.name, 'day': dd.name, 'n': len(recs),
                                'secs': round(sum(r.get('dur', 0) for r in recs))})
    out.sort(key=lambda d: (d['day'], d['band']), reverse=True)
    return out


def listing(band, day):
    dd = day_dir(band, day)
    try:
        dj = json.loads((dd / 'daily.json').read_text())
    except (OSError, ValueError):
        dj = None
    return {'recs': read_index(dd), 'daily': dj}


def stamp():
    """Changes whenever any day's index changes (for the page's "new recordings" bar)."""
    m = 0.0
    if REC_DIR.is_dir():
        for p in REC_DIR.glob('*/*/index.jsonl'):
            try:
                m = max(m, p.stat().st_mtime)
            except OSError:
                pass
    return m


def free_gb():
    REC_DIR.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(REC_DIR).free / 1e9
