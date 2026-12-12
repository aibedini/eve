"""Small, read-only subscription summaries refreshed outside request threads."""

import json
import threading
import time
from collections import OrderedDict
from urllib.parse import quote, unquote, urlsplit

import requests
from itsdangerous import URLSafeTimedSerializer

from panel.adapters.xui import _v3_get, get_xui_session
from panel.extensions import db
from panel.models import Server
from panel.security.network import enforce_panel_transport
from panel.security.tls import panel_tls_verify
from panel.services.subscription import build_panel_subscription_url

_lock = threading.Lock()
_cache = OrderedDict()
_page_cache = OrderedDict()
_pending = set()
_timeout = (1.5, 2)
_page_fields = (
    'email', 'is_active', 'service_state', 'service_state_label', 'service_state_emoji', 'service_state_tag',
    'total_used', 'total_limit', 'percentage_used', 'expiry', 'expiry_days', 'expiry_type', 'expiry_ms',
    'server_now_ms', 'ended_at_text', 'remaining', 'server_name', 'details_ticket',
)


def ticket_serializer(secret):
    return URLSafeTimedSerializer(secret, salt='eve-subscription-details-v1')


def remember_page(server, sub_id, client, lang):
    key = (server.id, server.host, sub_id)
    snapshot = {field: client[field] for field in _page_fields if field in client}
    snapshot.update(last_ip='', last_ip_operator='')
    with _lock:
        _page_cache[key] = (time.monotonic(), snapshot, lang)
        _page_cache.move_to_end(key)
        while len(_page_cache) > 128:
            _page_cache.popitem(last=False)


def last_page(server, sub_id):
    key = (server.id, server.host, sub_id)
    with _lock:
        stored = _page_cache.get(key)
        if stored and time.monotonic() - stored[0] < 900:
            _page_cache.move_to_end(key)
            return dict(stored[1]), stored[2]
        _page_cache.pop(key, None)
    return None


def forget_page(server, sub_id):
    with _lock:
        _page_cache.pop((server.id, server.host, sub_id), None)


def _counter(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _read_json(http, url, params=None):
    with http.get(url, params=params, timeout=_timeout, stream=True, allow_redirects=False) as response:
        if response.status_code != 200 or 'application/json' not in response.headers.get('Content-Type', ''):
            return {}
        body = bytearray()
        for chunk in response.iter_content(4096):
            body.extend(chunk)
            if len(body) > 64 * 1024:
                return {}
    value = json.loads(body)
    return value if isinstance(value, dict) else {}


def _public_link(value, sub_id):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 or c == '\\' for c in value):
        return None
    try:
        link = urlsplit(value)
        if link.scheme in ('http', 'https') and link.hostname and not link.username and not link.password:
            if unquote(link.path.rsplit('/', 1)[-1]) == sub_id and not link.query and not link.fragment:
                return value
    except ValueError:
        pass
    return None


def _live_info(source, sub_id):
    if source.get('sId') != sub_id:
        return None
    upload, download, quota = (_counter(source.get(field)) for field in ('uploadByte', 'downloadByte', 'totalByte'))
    if None in (upload, download, quota):
        return None
    expiry = source.get('expire')
    if type(expiry) is not int or abs(expiry) > 253402300799:
        expiry = None
    return {
        'used': upload + download, 'quota': quota, 'expiry': expiry,
        'formats': {kind: link for kind, field in [('json', 'subJsonUrl'), ('clash', 'subClashUrl')]
                    if (link := _public_link(source.get(field), sub_id))},
    }


def _devices(source):
    limit, registered, remaining = (_counter(source.get(field)) for field in ('limit', 'registered', 'remaining'))
    if type(source.get('active')) is not bool or None in (limit, registered, remaining):
        return None
    return {'active': source['active'], 'limit': limit, 'registered': registered, 'remaining': remaining}


def _history(server, email):
    session, error = get_xui_session(server)
    if error or session is None:
        return None
    ok, payload, _ = _v3_get(server, session, f'/panel/api/clients/usageHistory/{quote(email, safe="")}',
                             timeout=_timeout)
    data = payload.get('obj') if ok and isinstance(payload, dict) else None
    if not isinstance(data, dict) or str(data.get('email', '')).casefold() != email.casefold():
        return None
    up, down = _counter(data.get('currentUp')), _counter(data.get('currentDown'))
    if up is None or down is None:
        return None
    periods = []
    windows = data.get('windows')
    for row in windows[:20] if isinstance(windows, list) else []:
        if not isinstance(row, dict) or row.get('reason') not in ('renew', 'reset', 'earlier'):
            continue
        at, uploaded, downloaded = (_counter(row.get(field)) for field in ('at', 'up', 'down'))
        if None not in (at, uploaded, downloaded) and at <= 253402300799999:
            periods.append({'at': at, 'reason': row['reason'], 'used': uploaded + downloaded})
    return {'current': up + down, 'periods': periods}


def _collect(server, sub_id, email, kind):
    url = build_panel_subscription_url(server, sub_id)
    enforce_panel_transport(url, allow_insecure=bool(server.allow_insecure))
    with requests.Session() as http:
        http.trust_env = False
        http.verify = panel_tls_verify(server)
        try:
            info = _read_json(http, url, {'format': 'info'})
        except (requests.RequestException, ValueError):
            info = {}
        if kind == 'history':
            emails = info.get('emails')
            if info.get('sId') == sub_id and isinstance(emails, list) and email in emails:
                return {'history': _history(server, email)}
            return {}
        try:
            devices = _devices(_read_json(http, url + '/hwid-status'))
        except (requests.RequestException, ValueError):
            devices = None
        return {'usage': _live_info(info, sub_id), 'devices': devices}


def read_or_schedule(app, server_id, sub_id, email, kind, *, refresh=False):
    key = (server_id, sub_id, email, kind)
    now = time.monotonic()
    ttl = 300 if kind == 'history' else 60
    with _lock:
        cached = _cache.get(key)
        if cached:
            _cache.move_to_end(key)
            if cached[0] > now:
                if key in _pending:
                    return dict(cached[1], pending=True)
                if not refresh or cached[0] - now > ttl - 20:
                    return cached[1]
        if key not in _pending and len(_pending) < 4:
            _pending.add(key)
            try:
                threading.Thread(target=_refresh, args=(app, key), daemon=True).start()
            except RuntimeError:
                _pending.discard(key)
        return dict(cached[1], stale=cached[0] <= now, pending=key in _pending) if cached else {'pending': True}


def _refresh(app, key):
    server_id, sub_id, email, kind = key
    try:
        with app.app_context():
            server = db.session.get(Server, server_id)
            result = _collect(server, sub_id, email, kind) if server and server.enabled else {}
    except Exception:
        result = {}
    finally:
        with _lock:
            old = _cache.get(key)
            now = time.time()
            # Retain each last reading independently if that upstream endpoint fails.
            summary = {}
            for field in ('usage', 'devices', 'history'):
                if result.get(field) is not None:
                    summary[field] = result[field]
                    summary[field + '_at'] = now
                elif old and now - old[1].get(field + '_at', 0) < 900:
                    summary[field] = old[1][field]
                    summary[field + '_at'] = old[1][field + '_at']
            _cache[key] = (time.monotonic() + (300 if kind == 'history' else 60), summary)
            _cache.move_to_end(key)
            while len(_cache) > 512:
                _cache.popitem(last=False)
            _pending.discard(key)
