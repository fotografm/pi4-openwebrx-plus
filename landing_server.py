#!/usr/bin/env python3
"""
landing_server.py  —  raspi88 pi4-openwebrx-plus
aiohttp landing page server (port 80), runs as user "user".
  /             landing.html
  /static/...   css, textsize.js
  /api/sysinfo  uptime, CPU, RAM, disk, temp, power, clock (NTP/RTC), IPs (JSON)
  /api/status   openwebrx state, RTL-SDR dongle present, internet (JSON)
Needs AmbientCapabilities=CAP_NET_BIND_SERVICE for port 80.
Based on raspi84 reticulum-cyberdeck landing_server.py.
"""

import asyncio
import os
import re
import socket
import subprocess
import time
import urllib.request
import json
from pathlib import Path

from aiohttp import web

from ups_batt import Batt      # X1209 UPS HAT: voltage + minutes left
BATT = Batt()

APP_DIR  = Path(__file__).resolve().parent
TMPL_DIR = APP_DIR / 'templates'
HOST     = socket.gethostname().split('.')[0]
PORT     = 80
RTC_SYS  = Path('/sys/class/rtc/rtc0/since_epoch')
RTC_MIN  = 1767225600          # 2026-01-01, same as raspi-rtc
RTL_IDS  = {('0bda', '2838'), ('0bda', '2832')}


def _run(cmd, timeout=5) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ''


def _ipv4(ifname):
    m = re.search(r'inet (\d+\.\d+\.\d+\.\d+)', _run(['ip', '-4', '-o', 'addr', 'show', ifname]))
    return m.group(1) if m else None


def _uptime():
    try:
        s = float(Path('/proc/uptime').read_text().split()[0])
    except Exception:
        return '—'
    d, h, m = int(s // 86400), int(s % 86400 // 3600), int(s % 3600 // 60)
    return f'{d}d {h}h {m}m' if d else f'{h}h {m}m' if h else f'{m}m'


def _cpu_pct():
    def read():
        v = list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:]))
        return v[3], sum(v)
    try:
        i1, t1 = read()
        time.sleep(0.1)
        i2, t2 = read()
        return round(100 * (1 - (i2 - i1) / (t2 - t1))) if t2 != t1 else 0
    except Exception:
        return 0


def _rtc():
    """RTC epoch, or None if there is no RTC."""
    try:
        return int(RTC_SYS.read_text().strip())
    except Exception:
        return None


def _get_sysinfo():
    mem = {}
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            k, v = line.split(':')
            mem[k] = int(v.split()[0])
    except Exception:
        pass
    total_mb = mem.get('MemTotal', 0) // 1024
    used_mb  = total_mb - mem.get('MemAvailable', 0) // 1024

    try:
        st = os.statvfs('/')
        disk_total = st.f_blocks * st.f_frsize // 2**20
        disk_used  = disk_total - st.f_bavail * st.f_frsize // 2**20
    except Exception:
        disk_total = disk_used = 0

    try:
        temp = round(int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) / 1000, 1)
    except Exception:
        temp = None

    # vcgencmd get_throttled: bit 0 = under-voltage now, bit 16 = since boot
    m = re.search(r'throttled=(0x[0-9a-fA-F]+)', _run(['vcgencmd', 'get_throttled']))

    now = time.time()
    rtc = _rtc()
    return {
        'host':          HOST,
        'uptime':        _uptime(),
        'cpu_pct':       _cpu_pct(),
        'cpu_temp':      temp,
        'ram_used_mb':   used_mb,
        'ram_total_mb':  total_mb,
        'disk_used_mb':  disk_used,
        'disk_total_mb': disk_total,
        'throttled':     int(m.group(1), 16) if m else None,
        'epoch_ms':      int(now * 1000),
        'ntp_synced':    Path('/run/systemd/timesync/synchronized').exists(),
        'rtc_present':   rtc is not None,
        'rtc_valid':     rtc is not None and rtc >= RTC_MIN,
        'rtc_offset_s':  None if rtc is None else round(rtc - now),
        'eth_ip':        _ipv4('eth0'),
        'hotspot_ip':    _ipv4('wlan0'),
        'hotspot_clients': _run(['/usr/sbin/iw', 'dev', 'wlan0', 'station', 'dump']).count('Station '),
    }


def _sdr_present():
    for dev in Path('/sys/bus/usb/devices').glob('*'):
        try:
            ids = ((dev / 'idVendor').read_text().strip(), (dev / 'idProduct').read_text().strip())
        except Exception:
            continue
        if ids in RTL_IDS:
            try:
                return (dev / 'product').read_text().strip() or 'RTL2838'
            except Exception:
                return 'RTL2838'
    return None


def _gps():
    """Lock + satellites from gps_server (:8201). Never coordinates on the landing page."""
    try:
        with urllib.request.urlopen('http://127.0.0.1:8201/api/badge', timeout=1) as r:
            g = json.load(r)
        return {k: g.get(k) for k in ('present', 'alive', 'fix', 'sats', 'view')}
    except Exception:
        return None


def _get_status():
    return {
        'openwebrx': _run(['systemctl', 'is-active', 'openwebrx']).strip() or 'unknown',
        'sdr':       _sdr_present(),
        'internet':  'default' in _run(['ip', 'route', 'show', 'default']),
        'gps':       _gps(),
        'batt':      BATT.state(),
    }


def _page(name):
    return web.Response(text=(TMPL_DIR / name).read_text().replace('@HOST@', HOST),
                        content_type='text/html')


async def handle_landing(req):
    return _page('landing.html')


async def handle_sysinfo(req):
    return web.json_response(await asyncio.get_running_loop().run_in_executor(None, _get_sysinfo))


async def handle_status(req):
    return web.json_response(await asyncio.get_running_loop().run_in_executor(None, _get_status))


def build_app():
    app = web.Application()
    app.router.add_get('/', handle_landing)
    app.router.add_get('/api/sysinfo', handle_sysinfo)
    app.router.add_get('/api/status', handle_status)
    app.router.add_static('/static', APP_DIR / 'static')
    return app


if __name__ == '__main__':
    print(f'Landing server starting on port {PORT}', flush=True)
    web.run_app(build_app(), host='0.0.0.0', port=PORT, access_log=None, print=None)
