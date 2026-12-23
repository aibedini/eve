"""Bounded projections of the 3x-ui stream for on-demand operator views."""

import hashlib
import heapq
import json
import math
import time
from collections import OrderedDict
from itertools import islice
from queue import Empty, Full, Queue

from panel.core.redis_client import get_redis
from panel.services import xui_traffic_view

PUBLISH_SECONDS = 10
STALE_SECONDS = 300
ROW_LIMIT = 20
CLIENT_LIMIT = 1024
_incidents_for_log = Queue(maxsize=64)


def _number(value):
    if type(value) in (int, float) and 0 <= value < 2**63:
        return value
    return None


#: 3x-ui 3.13 puts this in a node's tag list to mark a partial report.
_PARTIAL_REPORT_TAG = '\x00'


def _label(value, limit=160):
    return value.strip()[:limit] if isinstance(value, str) else ''


def _client_key(value):
    return hashlib.sha256(value.strip().casefold().encode('utf-8', errors='replace')).hexdigest()[:32]


def _key(server_id, kind):
    return f'eve:xui-detail:{server_id}:{kind}'


def read(server_id, kind='server'):
    redis = get_redis()
    if redis is None:
        return {}
    try:
        value = json.loads(redis.get(_key(server_id, kind)) or b'{}')
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def recent(value, max_age, now):
    return type(value) in (float, int) and 0 <= now - value <= max_age


def drain_health_events():
    from app import _add_health_log

    for _ in range(8):
        try:
            server_id, state = _incidents_for_log.get_nowait()
        except Empty:
            return
        recovered = state == 'running'
        _add_health_log(
            'info' if recovered else 'error', 'server',
            'Xray recovered' if recovered else 'Xray service interruption',
            details={'server_id': server_id, 'source': '3x-ui WebSocket', 'state': state},
            resolved=recovered,
        )


def add_client_activity(server_id, items):
    if not items:
        return
    data = read(server_id, 'clients')
    now = time.time()
    fresh = recent(data.get('online_at'), 20, now)
    online = set(data.get('online', ())) if fresh else set()
    last = data.get('last', {})
    counters = data.get('counters', {})
    for row in items:
        key = _client_key(row['email'])
        if fresh:
            row.update(online=key in online, activity_source='websocket')
        if key in last:
            row['last_online_ms'] = max(last[key], row.get('last_online_ms', 0))
        counter = counters.get(key)
        if counter and recent(counter[2], 30, now):
            row.update(upload_bytes=counter[0], download_bytes=counter[1], usage_source='websocket')


def machine(payload):
    xray = payload.get('xray')
    rows = {'uptime': _number(payload.get('uptime')), 'tcp': _number(payload.get('tcpCount')),
            'udp': _number(payload.get('udpCount'))}
    if isinstance(xray, dict):
        rows['xray_error'] = _label(xray.get('errorMsg'), 240)
    for field in ('disk', 'swap'):
        value = payload.get(field)
        if isinstance(value, dict):
            used, total = _number(value.get('current')), _number(value.get('total'))
            if used is not None and total and used <= total:
                rows[field + '_percent'] = round(100 * used / total, 1)
    load = payload.get('loads')
    if isinstance(load, list) and len(load) >= 3:
        rows['load'] = [_number(value) for value in load[:3]]
    return rows


class LiveDetails:
    def __init__(self, server_id):
        self.server_id = server_id
        self.parts = {}
        self.online = []
        self.online_emails = None
        self.online_at = None
        self.last = {}
        self.counters = OrderedDict()
        self.incidents = None
        self.state = None
        self.dirty = False
        self.clients_dirty = False
        self.published_at = -math.inf
        self.previous_wake = -math.inf
        self.pending_wake = False
        self.restore_pending = True
        self.stats_at = -math.inf
        self.last_at = -math.inf
        self.rates = xui_traffic_view.RouteRates()

    def put(self, key, rows, now):
        self.parts[key] = {'at': now, 'rows': rows}
        self.dirty = True

    def xray_state(self, state, error, now):
        if not state or state == self.state:
            return
        previous = self.state
        self.state = state
        if self.incidents is None:
            self.incidents = read(self.server_id).get('incidents', [])[:ROW_LIMIT]
        if previous is None and self.incidents:
            previous = self.incidents[0].get('state')
        if state not in ('running', 'stop', 'stopped', 'error'):
            return
        if previous is None and state == 'running':
            return
        if self.incidents and (self.incidents[0]['state'] == 'running') == (state == 'running'):
            return
        self.incidents.insert(0, {'at': now, 'state': state, 'error': _label(error, 240)})
        del self.incidents[ROW_LIMIT:]
        try:
            _incidents_for_log.put_nowait((self.server_id, state))
        except Full:
            pass
        self.dirty = True

    def traffic(self, payload, emails, now):
        if emails is not None:
            if emails != self.online_emails:
                self.online = [_client_key(email) for email in emails]
                self.online_emails = emails
            self.online_at = now
            self.clients_dirty = True
        last = payload.get('lastOnlineMap')
        if isinstance(last, dict) and now - self.last_at >= PUBLISH_SECONDS:
            self.last_at = now
            latest = heapq.nlargest(CLIENT_LIMIT, (
                (stamp, email) for email, stamp in last.items()
                if 0 < len(email) <= 320 and type(stamp) is int and 0 < stamp <= (now + 300) * 1000
            ))
            self.last.update({_client_key(email): stamp for stamp, email in latest})
            if len(self.last) > CLIENT_LIMIT:
                self.last = dict(heapq.nlargest(CLIENT_LIMIT, self.last.items(), key=lambda item: item[1]))
            self.clients_dirty = True
        active = payload.get('activeInbounds')
        if isinstance(active, dict):
            rows = [{'node': _label(guid),
                     'tags': [_label(tag) for tag in tags[:ROW_LIMIT]
                              if isinstance(tag, str) and tag != _PARTIAL_REPORT_TAG]}
                    for guid, tags in islice(active.items(), ROW_LIMIT)
                    if isinstance(tags, list) and tags and tags != [_PARTIAL_REPORT_TAG]]
            self.put('active_inbounds', rows, now)
        online_by_node = payload.get('onlineByGuid')
        if isinstance(online_by_node, dict):
            rows = [{'node': _label(guid), 'online': len(values)}
                    for guid, values in islice(online_by_node.items(), ROW_LIMIT) if isinstance(values, list)]
            self.put('online_by_node', rows, now)
        if isinstance(payload.get('traffics'), list):
            self.put('traffic_deltas', self.traffic_rows(payload['traffics'], delta=True), now)

    @staticmethod
    def traffic_rows(rows, *, delta=False):
        def candidates():
            for row in rows:
                if not isinstance(row, dict):
                    continue
                tag = _label(row.get('Tag' if delta else 'tag'))
                up = _number(row.get('Up' if delta else 'up'))
                down = _number(row.get('Down' if delta else 'down'))
                if tag and up is not None and down is not None:
                    kind = 'inbound' if delta and row.get('IsInbound') is True else 'outbound'
                    yield {'tag': tag, 'kind': kind, 'up': up, 'down': down}
        return heapq.nlargest(ROW_LIMIT, candidates(), key=lambda row: row['up'] + row['down'])

    def client_stats(self, payload, now):
        self.route_counters('inbound', payload.get('inbounds'), now)
        rows = payload.get('clients')
        if not isinstance(rows, list) or now - self.stats_at < 2:
            return
        self.stats_at = now
        complete = payload.get('snapshot') is True
        if complete:
            self.counters.clear()
        # Only retain accounts with recent activity. Large complete snapshots
        # can still supply the currently online accounts in a single pass.
        active = set(self.online) if recent(self.online_at, 20, now) else set()
        if complete and not active:
            self.clients_dirty = True
            return
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            email = _label(row.get('email'), 320)
            if not email:
                continue
            key = _client_key(email)
            if complete and key not in active:
                continue
            if key in seen:
                self.counters.pop(key, None)
                continue
            seen.add(key)
            up, down = _number(row.get('up')), _number(row.get('down'))
            if up is not None and down is not None:
                self.counters[key] = (up, down, now)
                self.counters.move_to_end(key)
                if len(self.counters) > CLIENT_LIMIT:
                    self.counters.popitem(last=False)
        self.clients_dirty = True

    def route_counters(self, kind, rows, now):
        if self.rates.views.get(kind, {}).get('at', 0) + PUBLISH_SECONDS > now:
            return
        self.rates.sample(kind, xui_traffic_view.counters(rows, inbound=kind == 'inbound'), now, 'websocket')
        if self.rates.views.get(kind, {}).get('at') == now:
            self.put('rates', self.rates.views.copy(), now)

    def nodes(self, rows, now):
        result = []
        for row in rows[:ROW_LIMIT]:
            if not isinstance(row, dict):
                continue
            result.append({'id': _label(row.get('guid')), 'name': _label(row.get('name')),
                           'state': _label(row.get('status'), 24), 'xray': _label(row.get('xrayState'), 24),
                           'latency_ms': _number(row.get('latencyMs')),
                           'heartbeat_ms': _number(row.get('heartbeatAgeMillis')),
                           'online': _number(row.get('onlineCount')),
                           'cpu': _number(row.get('cpuPct')), 'ram': _number(row.get('memPct'))})
        self.put('nodes', result, now)

    def publish(self, monotonic):
        if monotonic - self.published_at < PUBLISH_SECONDS or not (self.dirty or self.clients_dirty):
            return
        self.published_at = monotonic
        redis = get_redis()
        if redis is None:
            return
        try:
            if self.dirty:
                if self.restore_pending:
                    previous = read(self.server_id)
                    for key, value in previous.get('parts', {}).items():
                        self.parts.setdefault(key, value)
                    if self.incidents is None:
                        self.incidents = previous.get('incidents', [])[:ROW_LIMIT]
                    self.restore_pending = False
                redis.set(_key(self.server_id, 'server'),
                          json.dumps({'parts': self.parts, 'incidents': self.incidents or []}), ex=86400)
                self.dirty = False
            if self.clients_dirty:
                redis.set(_key(self.server_id, 'clients'), json.dumps({
                    'online': self.online, 'online_at': self.online_at, 'last': self.last, 'counters': self.counters,
                }), ex=STALE_SECONDS)
                self.clients_dirty = False
        except Exception:
            pass


def disconnect(server_id):
    redis = get_redis()
    if redis is None:
        return
    try:
        redis.delete(_key(server_id, 'clients'))
    except Exception:
        pass
