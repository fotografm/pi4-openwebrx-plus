"""
ups_batt.py  —  raspi88 pi4-openwebrx-plus: Geekworm X1209 UPS HAT battery reading

Cell voltage from the HAT's MAX17043 gauge (I2C bus 1, address 0x36, VCELL register 0x02)
and input power from GPIO6 (high = charger / DC input present). Read-only: the low-battery
shutdown is battguard's job (3.50 V on the Pi, not in this repo).

The gauge's own % is not used: it is voltage-based with a generic cell model and was
measured wrong on this pack (104 % on charge, 3.7 % with 8 minutes left). Instead the
minutes left come from a table measured on 2026-12-20: the 7000 mAh-labelled pack,
Pi + RTL-SDR + GPS at about 6.6 W, from 4.05 V down to battguard's shutdown at 3.50 V.
The voltage is a 60 s average, because the Pi's current peaks make it jump by ~10 mV.

Batt().state() -> {'hat', 'present', 'v', 'mains', 'mins'}   (thread samples every 2 s)
hat = the gauge answers on I2C (with 12 V and no battery it answers and reads 0 V).
"""
import subprocess
import threading
import time
from collections import deque

BUS, ADDR, VREG = 1, 0x36, 0x02
AVG_S = 60

# (volts, minutes to battguard shutdown at 3.50 V); 60 s average voltage, 6.6 W load
TABLE = [(4.00, 128), (3.95, 121), (3.90, 113), (3.85, 104), (3.80, 94), (3.75, 83),
         (3.70, 71), (3.65, 57), (3.62, 48), (3.60, 42), (3.58, 35), (3.56, 27),
         (3.55, 23), (3.54, 18), (3.53, 13), (3.52, 8), (3.51, 3), (3.50, 0)]


def minutes_left(v):
    """Minutes to the 3.50 V shutdown, interpolated; None above the table (more than ~2 h)."""
    if v is None or v > TABLE[0][0]:
        return None
    for (v1, m1), (v2, m2) in zip(TABLE, TABLE[1:]):
        if v >= v2:
            return round(m2 + (m1 - m2) * (v - v2) / (v1 - v2))
    return 0


def _read_v(bus):
    w = bus.read_word_data(ADDR, VREG)            # SMBus word is little-endian: swap
    raw = ((w & 0xFF) << 8 | w >> 8) >> 4
    return raw * 1.25 / 1000


def _mains():
    try:
        out = subprocess.run(['pinctrl', 'get', '6'], capture_output=True, text=True, timeout=2).stdout
        return '| hi' in out
    except Exception:
        return None


class Batt:
    def __init__(self):
        self.q = deque()
        self.st = {'hat': False, 'present': False, 'v': None, 'mains': None, 'mins': None}
        self.lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            from smbus2 import SMBus
        except ImportError:
            return                                 # no smbus2: no battery shown
        bus = None
        while True:
            try:
                if bus is None:
                    bus = SMBus(BUS)
                v = _read_v(bus)
                hat = True
                ok = 2.5 < v < 4.5
            except Exception:
                hat = ok = False
                try:
                    bus.close()
                except Exception:
                    pass
                bus = None
            mains = _mains()
            now = time.time()
            if ok:
                self.q.append((now, v))
            while self.q and now - self.q[0][0] > AVG_S:
                self.q.popleft()
            if self.q:
                avg = sum(x for _, x in self.q) / len(self.q)
                st = {'hat': hat, 'present': True, 'v': round(avg, 3), 'mains': mains,
                      'mins': None if mains else minutes_left(avg)}
            else:
                st = {'hat': hat, 'present': False, 'v': None, 'mains': mains, 'mins': None}
            with self.lock:
                self.st = st
            time.sleep(2)

    def state(self):
        with self.lock:
            return dict(self.st)
