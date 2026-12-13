"""Per-direction route telemetry. Independent denominators for inbound and outbound."""

import json
import time
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import requests

from panel.adapters.xui import extract_base_and_webpath, get_xui_session
from panel.core.redis_client import get_redis
from panel.extensions import db
from panel.models import Server

MAX_ROUTES = 256
MAX_ROWS = 25
WINDOW = 300
MIN_STEP = 3
_lock = threading.Lock()
_rest = {}
_jobs = {}
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='xui-traffic-view')


def counters(rows, *, inbound=False):
    if not isinstance(rows, list):
        return None
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        identifier = row.get('id') if inbound else None
        tag = str(identifier) if type(identifier) is int else row.get('tag')
        up, down = row.get('up'), row.get('down')
        if not isinstance(tag, str) or not tag or not all(type(x) is int and 0 <= x < 2**63 for x in (up, down)):
            continue
        label = row.get('remark') or row.get('tag') or ('#' + tag if inbound else tag)
        result[tag[:160]] = (up, down, str(label)[:160])
        if len(result) > MAX_ROUTES:
            return None
    return result


class RouteRates:
    def __init__(self):
        self.previous = {}
        self.intervals = {}
        self.views = {}

    def sample(self, kind, snapshot, stamp, source):
        if snapshot is None:
            return
        previous_stamp, previous = self.previous.get(kind, (0, {}))
        elapsed = stamp - previous_stamp
        if elapsed < MIN_STEP:
            return
        self.previous[kind] = (stamp, snapshot)
        intervals = self.intervals.setdefault(kind, deque(maxlen=101))
        if elapsed > 45:
            intervals.clear()
        current = {}
        if intervals or 0 < elapsed <= 45:
            reset = previous.keys() - snapshot.keys()
            for tag, (up, down, label) in snapshot.items():
                old = previous.get(tag)
                if old and up >= old[0] and down >= old[1]:
                    current[tag] = (up - old[0], down - old[1])
                elif old:
                    reset.add(tag)
            if reset:
                for _, _, values in intervals:
                    for tag in reset:
                        values.pop(tag, None)
            intervals.append((stamp, elapsed, current))
        while intervals and stamp - intervals[0][0] > WINDOW:
            intervals.popleft()
        totals = [sum(up for up, _ in current.values()), sum(down for _, down in current.values())]
        data = []
        for tag, (up, down, label) in snapshot.items():
            delta = current.get(tag)
            if not delta:
                data.append({'tag': tag, 'label': label, 'up': up, 'down': down})
                continue
            samples = [(length, values[tag]) for _, length, values in intervals if tag in values]
            length = sum(item[0] for item in samples)
            avg = [sum(value[i] for _, value in samples) * 8 / length for i in (0, 1)]
            data.append({'tag': tag, 'label': label, 'up': up, 'down': down,
                         'up_bps': delta[0] * 8 / elapsed, 'down_bps': delta[1] * 8 / elapsed,
                         'avg_up_bps': avg[0], 'avg_down_bps': avg[1], 'avg_seconds': round(length),
                         'share': 100 * sum(delta) / sum(totals) if sum(totals) else None})
        ranked = sorted(data, key=lambda row: (row.get('up_bps', 0) + row.get('down_bps', 0),
                                               row['up'] + row['down'], row['tag']), reverse=True)
        observed = [(duration, values) for _, duration, values in intervals if values]
        measured_seconds = sum(duration for duration, _ in observed)
        average = [
            sum(value[direction] for _, values in observed for value in values.values()) * 8 / measured_seconds
            if measured_seconds else None for direction in (0, 1)
        ]
        self.views[kind] = {'at': stamp, 'source': source, 'rows': ranked[:MAX_ROWS], 'total': len(data),
                            'up_bps': totals[0] * 8 / elapsed if current else None,
                            'down_bps': totals[1] * 8 / elapsed if current else None,
                            'avg_up_bps': average[0], 'avg_down_bps': average[1],
                            'avg_seconds': round(measured_seconds)}


def _api(session, url, *, data=None, limit=1024 * 1024):
    request = session.get if data is None else session.post
    kwargs = {} if data is None else {'data': data}
    try:
        deadline = time.monotonic() + 5
        with request(url, timeout=(2, 3), allow_redirects=False, stream=True, **kwargs) as response:
            if response.status_code != 200:
                return None
            raw = bytearray()
            for chunk in response.iter_content(16384):
                raw.extend(chunk)
                if len(raw) > limit or time.monotonic() > deadline:
                    return None
        obj = json.loads(raw)
        return obj.get('obj') if isinstance(obj, dict) and obj.get('success') is True else None
    except (requests.RequestException, ValueError, RecursionError):
        return None


def _balancers(session, base):
    config = _api(session, base + '/panel/api/xray/', data={})
    if not isinstance(config, dict):
        return None
    template = config.get('xraySetting')
    try:
        if isinstance(template, str):
            template = json.loads(template)
    except (ValueError, RecursionError):
        return None
    routing = template.get('routing') if isinstance(template, dict) else None
    rows = routing.get('balancers', []) if isinstance(routing, dict) else []
    if not isinstance(rows, list):
        return None
    tags = [row['tag'][:120] for row in rows[:MAX_ROWS] if isinstance(row, dict)
            and isinstance(row.get('tag'), str) and row['tag'] and ',' not in row['tag']]
    values = _api(session, base + '/panel/api/xray/balancerStatus', data={'tags': ','.join(tags)}) if tags else {}
    outbounds = template.get('outbounds', []) if isinstance(template, dict) else []
    outbound_tags = [row['tag'][:160] for row in outbounds[:MAX_ROUTES] if isinstance(row, dict)
                     and isinstance(row.get('tag'), str)] if isinstance(outbounds, list) else []
    return [{'tag': row['tag'][:120], 'strategy': str(row.get('strategy', {}).get('type', 'random'))[:40]
             if isinstance(row.get('strategy'), dict) else 'random',
             'selectors': _tag_list(row.get('selector')),
             'members': [tag for tag in outbound_tags if any(tag.startswith(prefix) for prefix in _tag_list(row.get('selector')))],
             **_balancer_state(values, row['tag'])}
            for row in rows[:MAX_ROWS] if isinstance(row, dict) and row.get('tag') in tags]


def _tag_list(value):
    return [tag[:160] for tag in value[:MAX_ROWS] if isinstance(tag, str) and tag] if isinstance(value, list) else []


def _balancer_state(values, tag):
    value = values.get(tag) if isinstance(values, dict) else None
    if not isinstance(value, dict):
        return {'available': False}
    override = value.get('override')
    if isinstance(override, dict):
        override = override.get('target')
    principal = value.get('selected', value.get('principleTarget', value.get('principle_target')))
    if isinstance(principal, dict):
        principal = principal.get('tag', principal.get('tags'))
    return {'available': value.get('running') is not False,
            'override': override[:160] if isinstance(override, str) else '',
            'preferred': _tag_list(principal)}


def _collect(app, server_id, rate, previous_balancers, balancer_at, needed):
    with app.app_context():
        server = db.session.get(Server, server_id)
        if not server or server.hidden or not server.enabled or server.allow_insecure or not server.host.startswith('https://'):
            return rate, previous_balancers, balancer_at
        session, error = get_xui_session(server)
        if not session or error:
            return rate, previous_balancers, balancer_at
        base, prefix = extract_base_and_webpath(server.host)
        url = base + prefix
        if 'inbound' in needed:
            inbound = _api(session, url + '/panel/api/inbounds/list/slim')
            rate.sample('inbound', counters(inbound, inbound=True), time.time(), 'rest')
        if 'outbound' in needed:
            outbound = _api(session, url + '/panel/api/xray/getOutboundsTraffic')
            rate.sample('outbound', counters(outbound), time.time(), 'rest')
        if time.time() - balancer_at >= 120:
            rows = _balancers(session, url)
            if rows is not None:
                previous_balancers, balancer_at = rows, time.time()
        return rate, previous_balancers, balancer_at


def view(server_id, app, live=None):
    live = live or {}
    now = time.time()
    with _lock:
        for sid, job in list(_jobs.items()):
            if job.done():
                try:
                    _rest[sid] = (now, *job.result())
                except Exception:
                    pass
                del _jobs[sid]
        for sid, value in list(_rest.items()):
            if now - value[0] > 600 or len(_rest) > 128:
                del _rest[sid]
        last_poll, rate, balancers, balancer_at = _rest.get(server_id, (0, RouteRates(), None, 0))
        needed = {key for key in ('inbound', 'outbound') if now - live.get(key, {}).get('at', 0) > 30}
        result = {}
        for key in ('inbound', 'outbound'):
            latest = max((live.get(key, {}), rate.views.get(key, {})), key=lambda item: item.get('at', 0))
            if latest and now - latest['at'] <= 300:
                result[key] = dict(latest, stale=now - latest['at'] > 30)
        if server_id not in _jobs and len(_jobs) < 4 and now - last_poll >= 10:
            if needed or now - balancer_at > 120:
                _jobs[server_id] = _pool.submit(_collect, app, server_id, rate, balancers, balancer_at, needed)
        return {'traffic': result, 'balancers': balancers if now - balancer_at <= 600 else None,
                'balancer_at': balancer_at, 'pending': server_id in _jobs}
