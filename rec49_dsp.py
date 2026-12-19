#!/usr/bin/env python3
"""
rec49_dsp.py  —  NBFM channel demodulators for the raspi88 recorder (numpy only, no scipy)

Channelizer (ONE per recorder, shared by every slot): fast convolution, overlap-save,
25 % overlap. One FFT of L samples per S = 3L/4 new samples, L = sr / 125 Hz (8000 at
1 MS/s). The spectra of the last few seconds are kept (ring), so a new slot can start
in the past (pre-roll) on exactly the same blocks as the live stream.
The big FFT is the only heavy part (~140 ms per second of samples on a Pi 4); each
slot then only picks OUT_N = 192 bins around its signal, weights them with the channel
filter and does a 192-point inverse FFT -> exactly 24 kS/s (sr * 192 / L).

Slot: the channel follows the signal: retune() when the detector reports that its
frequency moved (key-up chirp of cheap transmitters). Bin shift k0 rounded to 125 Hz (what is left over, <= 62 Hz, is only a DC offset
on the FM audio, removed by the high-pass). Block n starts at sample n*S, so a shift of
k0 bins turns by 2*pi*k0*S/L per block: corrected so the output is continuous.
Audio: FM discriminator at 24 kS/s, one FIR with OpenWebRX+'s NFM audio response
(300 Hz high-pass: removes CTCSS tones; gentle de-emphasis; cut above 3.5 kHz),
then every 2nd sample -> 12 kS/s int16. Full scale = 5 kHz deviation. No squelch: a
blank carrier gives near silence, no carrier gives hiss. No level normalisation.
"""

from collections import deque

import numpy as np

OUT_N = 192             # bins kept per block per slot
BIN_TARGET = 125.0      # Hz per bin of the big FFT
AUDIO_TAPS = 255
FULL_SCALE_DEV = 5000.0
TAPER_HZ = 1000.0       # channel filter edge (raised cosine)


# OpenWebRX+'s NFM audio response (pycsdr NfmDeemphasis, measured on raspi88 at 12 kHz,
# dB re 1 kHz). Our first design (2nd-order 300 Hz high-pass + 6 dB/oct de-emphasis +
# 3.4 kHz low-pass) tilted more (+4.4 dB at 500 Hz, -5.8 at 2 kHz) and sounded duller.
OWRX_NFM_DB = [(50, -40.0), (100, -28.4), (200, -22.9), (300, -4.0), (500, 1.7), (1000, -0.1),
               (1500, -1.5), (2000, -3.5), (2500, -5.8), (3000, -9.1), (3500, -14.2),
               (4000, -45.4), (5000, -73.0), (6000, -80.0)]


def _audio_fir(fs):
    """Linear-phase FIR with OpenWebRX+'s NFM audio response (frequency sampling + window)."""
    n = 4096
    f = np.maximum(np.fft.rfftfreq(n, 1.0 / fs), 1.0)
    pf = np.log10([p[0] for p in OWRX_NFM_DB])
    db = np.interp(np.log10(f), pf, [p[1] for p in OWRX_NFM_DB], left=-60.0, right=-80.0)
    mag = 10.0 ** (db / 20.0)
    mag[0] = 0.0
    h = np.fft.irfft(mag, n)
    h = np.roll(h, AUDIO_TAPS // 2)[:AUDIO_TAPS] * np.hamming(AUDIO_TAPS)
    return h.astype(np.float32)


class Channelizer:
    def __init__(self, sr, ring_s=1.5):
        L = int(round(sr / BIN_TARGET))
        L -= L % 4
        self.sr, self.L, self.S = sr, L, 3 * L // 4
        self.keep = OUT_N * self.S // L               # output samples per block per slot (144)
        self.fs_out = sr * OUT_N / L
        self.bin_hz = sr / L
        self.hist = np.zeros(L - self.S, np.complex64)
        self.pend = np.zeros(0, np.complex64)
        self.nblk = 0                                  # number of the next block
        self.ring = deque()                            # (first block number, spectra[nb, L])
        self.ring_blocks = int(np.ceil(ring_s * sr / self.S))
        self._ring_n = 0

    def feed(self, x):
        """Raw samples in; returns (first block number, spectra) or None."""
        self.pend = np.concatenate([self.pend, x]) if len(self.pend) else x
        nb = len(self.pend) // self.S
        if nb == 0:
            return None
        L, S = self.L, self.S
        data = np.concatenate([self.hist, self.pend[:nb * S]])
        frames = np.lib.stride_tricks.sliding_window_view(data, L)[::S][:nb]
        X = np.fft.fft(frames, axis=1).astype(np.complex64, copy=False)
        n0 = self.nblk
        self.nblk += nb
        self.hist = data[-(L - S):].copy()
        self.pend = self.pend[nb * S:].copy()
        self.ring.append((n0, X))
        self._ring_n += nb
        while self.ring and self._ring_n - len(self.ring[0][1]) >= self.ring_blocks:
            self._ring_n -= len(self.ring.popleft()[1])
        return n0, X

    def past(self, seconds):
        """The ring's spectra for the last `seconds` (for a new slot's pre-roll)."""
        want = int(np.ceil(seconds * self.sr / self.S))
        out, have = [], 0
        for n0, X in reversed(self.ring):
            if have >= want:
                break
            take = min(len(X), want - have)
            out.append((n0 + len(X) - take, X[len(X) - take:]))
            have += take
        return list(reversed(out))


def channel_filter(chz, chan_hz):
    """The channel filter on the big FFT's bins, for overlap-save: the raised-cosine
    response is windowed in time to 2*D = L - S samples and delayed by D, so it is
    causal and shorter than the overlap. Without that the response wrapped around the
    block: a strong signal near the channel edge then gave a buzz at the block rate."""
    L, D = chz.L, (chz.L - chz.S) // 2
    mm = np.fft.fftfreq(L, 1.0 / L)                    # signed bin numbers
    fm = np.abs(mm * chz.bin_hz)
    half = chan_hz / 2.0
    H = np.where(fm <= half, 1.0,
                 np.where(fm >= half + TAPER_HZ, 0.0,
                          0.5 * (1 + np.cos(np.pi * (fm - half) / TAPER_HZ))))
    h = np.fft.ifft(H)                                 # zero phase, around sample 0
    w = np.where(np.abs(mm) < D, 0.5 + 0.5 * np.cos(np.pi * mm / D), 0.0)
    Hw = np.fft.fft(h * w) * np.exp(-2j * np.pi * mm * D / L)
    m = np.arange(-OUT_N // 2, OUT_N // 2)
    return (np.fft.ifftshift(Hw[m % L]) * OUT_N / L).astype(np.complex64)


class Slot:
    def __init__(self, chz, shift_hz, chan_hz):
        self.chz = chz
        self.H = channel_filter(chz, chan_hz)
        self.k0 = None
        self.retune(shift_hz)
        self.last = np.complex64(1)
        self.h_audio = _audio_fir(chz.fs_out)
        self.ahist = np.zeros(AUDIO_TAPS - 1, np.float32)
        self.scale = chz.fs_out / (2 * np.pi) / FULL_SCALE_DEV
        self.dec_phase = 0
        self.v = 1.0                                   # envelope variance of the last batch (live squelch)

    def retune(self, shift_hz):
        """Centre the channel on a new frequency (the signal settled after key-up)."""
        k0 = int(round(shift_hz / self.chz.bin_hz))
        if k0 == self.k0:
            return False
        L = self.chz.L
        self.k0 = k0
        m = np.arange(-OUT_N // 2, OUT_N // 2)
        self.idx = np.fft.ifftshift((k0 + m) % L)
        self.turn = -2j * np.pi * k0 * self.chz.S / L       # phase per block
        return True

    def baseband(self, n0, X):
        y = np.fft.ifft(X[:, self.idx] * self.H, axis=1)[:, OUT_N - self.chz.keep:]
        rot = np.exp(self.turn * (np.arange(n0, n0 + len(X)) % self.chz.L)).astype(np.complex64)
        return (y * rot[:, None]).reshape(-1).astype(np.complex64, copy=False)

    def audio(self, z):
        if len(z) == 0:
            return np.zeros(0, np.int16)
        prev = np.concatenate([[self.last], z[:-1]])
        self.last = z[-1]
        d = np.angle(z * np.conj(prev)).astype(np.float32) * self.scale
        buf = np.concatenate([self.ahist, d])
        a = np.convolve(buf, self.h_audio, mode='valid')
        self.ahist = buf[-(AUDIO_TAPS - 1):]
        a = a[self.dec_phase::2]
        self.dec_phase = (self.dec_phase + len(d)) % 2
        return np.clip(a * 29000.0, -32767, 32767).astype(np.int16)

    def process(self, n0, X):
        """Spectra block batch in, int16 audio at 12 kS/s out."""
        z = self.baseband(n0, X)
        p = (z.real * z.real + z.imag * z.imag).astype(np.float64)
        m = p.mean() if len(p) else 0.0
        self.v = float(p.var() / (m * m)) if m > 0 else 1.0
        return self.audio(z)
