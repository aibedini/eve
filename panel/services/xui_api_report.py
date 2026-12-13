"""On-demand, read-only API diagnostics with a small process-local cache."""

import heapq
import json
import threading
import time
from collections import OrderedDict

import requests

from panel.adapters.xui import extract_base_and_webpath, get_xui_session
from panel.core.redis_client import GLOBAL_SERVER_DATA
from panel.services import xui_live, xui_live_details

_FEATURES = {
    'status': ('get', '/panel/api/server/status'),
    'paged_clients': ('get', '/panel/api/clients/list/paged'),
    'slim_inbounds': ('get', '/panel/api/inbounds/list/slim'),
    'traffic_snapshot': ('get', '/panel/api/inbounds/trafficSnapshot'),
    'node_health': ('get', '/panel/api/nodes/list'),
    'renewal_preview': ('post', '/panel/api/clients/renewalPreview'),
    'websocket': ('get', '/ws'),
}
_lock = threading.Lock()
_reports = OrderedDict()
_inflight = set()
_page_slots = threading.BoundedSemaphore(4)
PAGE_SIZE = 25


def cached_report(server):
    with _lock:
        entry = _reports.get(server.id)
        if entry and entry[0] == _identity(server) and time.monotonic() - entry[1] < 300:
            return entry[2]
    return None


def _identity(server):
    return hash((server.host, server.username, server.password, server.api_token, server.allow_insecure))


def _get(session, url, limit, params=None):
    deadline = time.monotonic() + 4
    try:
        with session.get(url, params=params, stream=True, allow_redirects=False,
                         timeout=(1.5, 2)) as response:
            if response.status_code != 200:
                return None, response.status_code
            body = bytearray()
            for chunk in response.iter_content(16384):
                body.extend(chunk)
                if len(body) > limit or time.monotonic() > deadline:
                    return None, None
            return json.loads(body), 200
    except (requests.RequestException, ValueError, RecursionError):
        return None, None


def inspect_api(server):
    report = {'state': 'unavailable', 'checked_at': int(time.time()),
              'features': {key: 'unknown' for key in _FEATURES}}
    base, prefix = extract_base_and_webpath(server.host)
    if not base.startswith('https://') or server.allow_insecure:
        report['state'] = 'verified_https_required'
        return report
    cached = cached_report(server)
    if cached is not None:
        return _with_worker_state(server.id, cached)
    with _lock:
        if server.id in _inflight or len(_inflight) >= 2:
            return dict(report, state='busy')
        _inflight.add(server.id)
    try:
        _inspect(server, base + prefix, report)
        with _lock:
            _reports[server.id] = (_identity(server), time.monotonic(), report)
            _reports.move_to_end(server.id)
            while len(_reports) > 128:
                _reports.popitem(last=False)
        return _with_worker_state(server.id, report)
    finally:
        with _lock:
            _inflight.discard(server.id)


def _inspect(server, base, report):
    session, error = get_xui_session(server)
    if error or session is None:
        report['state'] = 'auth_unavailable'
        return
    spec, _ = _get(session, base + '/panel/api/openapi.json', 1024 * 1024)
    paths = spec.get('paths') if isinstance(spec, dict) else None
    if isinstance(paths, dict):
        report['state'] = 'listed'
        for feature, (method, path) in _FEATURES.items():
            entry = paths.get(path)
            report['features'][feature] = 'listed' if isinstance(entry, dict) and method in entry else 'unlisted'
    # Probe only small, read-only endpoints. Fetch one slim client row at most.
    for feature, params in [('status', None), ('paged_clients', {'page': 1, 'pageSize': 1})]:
        if feature != 'status' and report['features'][feature] != 'listed':
            continue
        _, path = _FEATURES[feature]
        response, status = _get(session, base + path, 128 * 1024, params)
        if isinstance(response, dict) and response.get('success') is True and isinstance(response.get('obj'), dict):
            report['features'][feature] = 'verified'
        elif status in (401, 403):
            report['features'][feature] = 'scope_denied'
        else:
            report['features'][feature] = 'unavailable'
    if report['features']['websocket'] == 'listed' and xui_live.worker_state(server.id) != 'streaming':
        report['features']['websocket'] = xui_live.probe(server)


def _with_worker_state(server_id, report):
    state = xui_live.worker_state(server_id)
    if state == 'streaming':
        report = dict(report, features=dict(report['features'], websocket='verified'))
    return dict(report, websocket_worker=state)


def _client_rows(items, source):
    result = []
    for row in items:
        if not isinstance(row, dict) or not isinstance(row.get('email'), str):
            continue
        item = {'email': row['email'], 'enabled': row.get('enable') is True}
        traffic = row.get('traffic') if source == 'rest' else row
        if isinstance(traffic, dict):
            up, down = traffic.get('up'), traffic.get('down')
            if all(type(value) is int and 0 <= value < 2**63 for value in (up, down)):
                item.update(upload_bytes=up, download_bytes=down, usage_source=source)
            last = traffic.get('lastOnline')
            if type(last) is int and 0 < last <= (time.time() + 300) * 1000:
                item['last_online_ms'] = last
        if source == 'snapshot' and row.get('is_online') is True:
            item.update(online=True, activity_source='snapshot')
        result.append(item)
    return result


def _snapshot_page(server_id, page, search):
    statuses = GLOBAL_SERVER_DATA.get('servers_status') or ()
    inbounds = [row for row in GLOBAL_SERVER_DATA.get('inbounds') or ()
                if str(row.get('server_id')) == str(server_id)]
    if not inbounds and not any(str(row.get('server_id')) == str(server_id) and row.get('success') for row in statuses):
        return None
    search = search.casefold()
    unique = {}
    for inbound in inbounds:
        for row in _client_rows(inbound.get('clients') or (), 'snapshot'):
            key = row['email'].casefold()
            if search in key:
                previous = unique.get(key)
                if previous is None or row['enabled']:
                    unique[key] = row
    offset = (page - 1) * PAGE_SIZE
    keys = heapq.nsmallest(offset + PAGE_SIZE, unique)
    return {'source': 'snapshot', 'total': len(unique), 'items': [unique[key] for key in keys[offset:]]}


def read_client_page(server, page, search):
    base, prefix = extract_base_and_webpath(server.host)
    if base.startswith('https://') and not server.allow_insecure and _page_slots.acquire(blocking=False):
        try:
            session, error = get_xui_session(server)
            if session is not None and not error:
                data, _ = _get(session, base + prefix + _FEATURES['paged_clients'][1], 256 * 1024, {
                    'page': page, 'pageSize': PAGE_SIZE, 'search': search, 'sort': 'email', 'order': 'ascend',
                })
                obj = data.get('obj') if isinstance(data, dict) and data.get('success') is True else None
                if isinstance(obj, dict) and isinstance(obj.get('items'), list) and type(obj.get('filtered')) is int:
                    items = _client_rows(obj['items'][:PAGE_SIZE], 'rest')
                    if server.id in xui_live.configured_servers():
                        xui_live_details.add_client_activity(server.id, items)
                    return {'source': 'panel', 'total': max(0, obj['filtered']), 'items': items}
        finally:
            _page_slots.release()
    result = _snapshot_page(server.id, page, search)
    if result and server.id in xui_live.configured_servers():
        xui_live_details.add_client_activity(server.id, result['items'])
    return result
