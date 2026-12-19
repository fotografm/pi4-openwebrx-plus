#!/usr/bin/env python3
"""
services_server.py  —  raspi88 pi4-openwebrx-plus
Service control panel on port 8098. Runs as root (systemctl, clock, power).
Based on raspi84 reticulum-cyberdeck services_server.py.

  GET  /                            services.html
  GET  /api/services                status of every service
  POST /api/service/<name>/<action> start | stop | restart
  POST /api/timesync                clock from the browser (last resort, see below)
  POST /api/reboot                  reboot
  POST /api/shutdown                power off
"""

import asyncio
import logging
import socket
import subprocess
import time
from pathlib import Path

from aiohttp import web

logging.basicConfig(level=logging.INFO, format='%(asctime)s [services] %(levelname)s %(message)s',
                    datefmt='%Y-%m-%dT%H:%M:%S')
log = logging.getLogger('services')

PORT    = 8098
APP_DIR = Path(__file__).resolve().parent
HOST    = socket.gethostname().split('.')[0]
RTC_SYS = Path('/sys/class/rtc/rtc0/since_epoch')
RTC_MIN = 1767225600          # 2026-01-01, same as raspi-rtc

# start = enable --now, stop = disable --now (stays off after a reboot),
# restart = restart. NetworkManager carries the hotspot: restart only.
ALL = ['start', 'stop', 'restart']
SERVICES = [
    {'name': 'openwebrx',        'label': 'OpenWebRX+ (RTL-SDR)',          'port': 8073, 'actions': ALL},
    {'name': 'pi4owrx-rec49',    'label': 'Recorder',                      'port': 8200, 'actions': ALL},
    {'name': 'pi4owrx-gps',      'label': 'GPS + map',                     'port': 8201, 'actions': ALL},
    {'name': 'pi4owrx-terminal', 'label': 'Terminal Server',               'port': 8096, 'actions': ALL},
    {'name': 'pi4owrx-landing',  'label': 'Landing Page',                  'port': 80,   'actions': ALL},
    {'name': 'systemd-timesyncd','label': 'NTP time sync',                 'port': None, 'actions': ['restart']},
    {'name': 'rtc-save.timer',   'label': 'RTC update from NTP (30 min)',  'port': None, 'actions': ALL},
    {'name': 'NetworkManager',   'label': 'NetworkManager (hotspot)',      'port': None, 'actions': ['restart']},
    {'name': 'pi4owrx-services', 'label': 'Services Control (this page)',  'port': 8098, 'actions': []},
    {'name': 'rfkill-unblock',   'label': 'RF Kill Unblock',               'port': None, 'actions': []},
]
SVC_BY_NAME = {s['name']: s for s in SERVICES}


def _run(cmd, timeout=10):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _svc_status(name):
    try:
        return _run(['systemctl', 'is-active', name], 3).stdout.strip() or 'unknown'
    except Exception:
        return 'unknown'


def _ntp_synced():
    return Path('/run/systemd/timesync/synchronized').exists()


def _rtc_valid():
    try:
        return int(RTC_SYS.read_text().strip()) >= RTC_MIN
    except Exception:
        return False


def json_resp(data, status=200):
    return web.json_response(data, status=status)


async def handle_root(request):
    text = (APP_DIR / 'templates' / 'services.html').read_text().replace('@HOST@', HOST)
    return web.Response(text=text, content_type='text/html')


async def api_services(request):
    loop = asyncio.get_running_loop()
    out = []
    for svc in SERVICES:
        out.append({**svc, 'status': await loop.run_in_executor(None, _svc_status, svc['name'])})
    return json_resp(out)


async def api_service_action(request):
    name, action = request.match_info['name'], request.match_info['action']
    svc = SVC_BY_NAME.get(name)
    if not svc or action not in svc['actions']:
        return json_resp({'ok': False, 'message': 'Not allowed'}, 403)
    cmd = {'start':   ['systemctl', 'enable', '--now', name],
           'stop':    ['systemctl', 'disable', '--now', name],
           'restart': ['systemctl', 'restart', name]}[action]
    try:
        r = await asyncio.get_running_loop().run_in_executor(None, lambda: _run(cmd, 90))
    except Exception as e:
        return json_resp({'ok': False, 'message': str(e)}, 500)
    ok = r.returncode == 0
    log.info('%s %s -> %s', action.upper(), name, 'ok' if ok else r.stderr.strip())
    return json_resp({'ok': ok, 'message': r.stderr.strip() or action + 'ed'})


async def api_timesync(request):
    """Clock order of trust: NTP > RTC > browser. The browser's time is used
    only when NTP is not synced AND the RTC is missing or invalid (flat coin
    cell). It never writes the RTC — only NTP does (rtc-save.timer)."""
    try:
        epoch = float((await request.json())['epoch_ms']) / 1000.0
    except Exception:
        return json_resp({'ok': False, 'message': 'Bad request'}, 400)
    if epoch < RTC_MIN:
        return json_resp({'ok': False, 'message': 'Browser clock looks wrong'}, 400)
    drift = round(epoch - time.time(), 1)
    if _ntp_synced():
        return json_resp({'ok': True, 'action': 'ntp', 'drift_s': drift})
    if _rtc_valid():
        return json_resp({'ok': True, 'action': 'rtc', 'drift_s': drift})
    if abs(drift) < 5:
        return json_resp({'ok': True, 'action': 'none', 'drift_s': drift})
    r = _run(['date', '-u', '-s', f'@{epoch:.3f}'], 5)
    if r.returncode != 0:
        return json_resp({'ok': False, 'message': r.stderr.strip()}, 500)
    log.info('Clock set from browser %s (drift was %.1f s, no NTP, no valid RTC)', request.remote, drift)
    return json_resp({'ok': True, 'action': 'set', 'drift_s': drift})


async def api_reboot(request):
    log.info('Reboot requested from %s', request.remote)
    subprocess.Popen(['systemctl', 'reboot'])
    return json_resp({'ok': True, 'message': 'Rebooting…'})


async def api_shutdown(request):
    log.info('Shutdown requested from %s', request.remote)
    subprocess.Popen(['systemctl', 'poweroff'])
    return json_resp({'ok': True, 'message': 'Shutting down…'})


@web.middleware
async def cors_mw(request, handler):
    if request.method == 'OPTIONS':
        return web.Response(headers={'Access-Control-Allow-Origin': '*',
                                     'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
                                     'Access-Control-Allow-Headers': 'Content-Type'})
    resp = await handler(request)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


def build_app():
    app = web.Application(middlewares=[cors_mw])
    app.router.add_get('/', handle_root)
    app.router.add_get('/api/services', api_services)
    app.router.add_post('/api/service/{name}/{action}', api_service_action)
    app.router.add_post('/api/timesync', api_timesync)
    app.router.add_post('/api/reboot', api_reboot)
    app.router.add_post('/api/shutdown', api_shutdown)
    app.router.add_static('/static', APP_DIR / 'static')
    return app


if __name__ == '__main__':
    log.info('Services server starting on port %d', PORT)
    web.run_app(build_app(), host='0.0.0.0', port=PORT, access_log=None, print=None)
