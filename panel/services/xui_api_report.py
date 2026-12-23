"""On-demand, read-only API diagnostics with a small process-local cache."""

import json
import threading
import time
from collections import OrderedDict

import requests

from panel.adapters.xui import extract_base_and_webpath, get_xui_session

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


def cached_report(server):
    with _lock:
        entry = _reports.get(server.id)
        if entry and entry[0] == _identity(server) and time.monotonic() - entry[1] < 300:
            return entry[2]
    return None


def _identity(server):
    return hash((server.host, server.username, server.password, server.api_token, server.allow_insecure))


def _get(session, url, limit, params=None):
    try:
        with session.get(url, params=params, stream=True, allow_redirects=False,
                         timeout=(1.5, 2)) as response:
            if response.status_code != 200:
                return None, response.status_code
            body = bytearray()
            for chunk in response.iter_content(16384):
                body.extend(chunk)
                if len(body) > limit:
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
        return cached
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
        return report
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
