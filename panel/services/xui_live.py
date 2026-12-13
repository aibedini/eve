"""Bounded, in-memory telemetry from the cookie-only 3x-ui WebSocket."""

import json
import logging
import math
import os
import random
import ssl
import threading
import time

import requests

from panel.adapters.xui import extract_base_and_webpath, get_xui_cookie_session
from panel.core import refresh_policy
from panel.core.redis_client import get_redis
from panel.services import xui_live_details


STATUS_TTL = 8
ONLINE_TTL = 12
MAX_CONNECTIONS = 32
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
_online = {}
_socket_logger = logging.Logger(__name__ + '.socket', level=logging.CRITICAL)


def configured_servers():
    try:
        ids = {int(value) for value in os.getenv('EVE_XUI_WS_SERVERS', '').split(',') if value.strip()}
    except ValueError:
        return set()
    return ids if len(ids) <= MAX_CONNECTIONS and all(sid > 0 for sid in ids) else set()


def cache_key(server_id):
    return f'eve:xui-live:{server_id}'


def fresh_status(server_id, now=None):
    """Read a bounded-life WebSocket sample across worker processes."""
    if server_id not in configured_servers():
        return None
    redis = get_redis()
    if redis is None:
        return None
    try:
        sample = json.loads(redis.get(cache_key(server_id)) or b'{}')
        now = time.time() if now is None else now
        return sample if 0 <= now - sample['sampled_at'] <= STATUS_TTL else None
    except (ValueError, TypeError, KeyError):
        return None
    except Exception:
        return None


def worker_state(server_id):
    if server_id not in configured_servers():
        return 'not_configured'
    redis = get_redis()
    if redis is None:
        return 'redis_unavailable'
    try:
        sample = json.loads(redis.get(cache_key(server_id)) or b'{}')
        age = time.time() - sample.get('sampled_at', 0)
        return 'streaming' if 0 <= age <= STATUS_TTL else 'waiting'
    except Exception:
        return 'redis_unavailable'


def online_index(server_id, now=None):
    sample = _online.get(server_id)
    now = time.monotonic() if now is None else now
    if sample and 0 <= now - sample[0] <= ONLINE_TTL:
        return {'pairs': set(), 'emails': set(sample[1])}
    return None


def _number(value):
    # A bound also rejects JSON infinities and pathological integer inputs.
    if type(value) in (int, float) and 0 <= value < 2**63:
        return value
    return None


def _read_status(payload):
    net = payload.get('netIO')
    net = net if isinstance(net, dict) else {}
    xray = payload.get('xray')
    memory = payload.get('mem')
    cpu = _number(payload.get('cpu'))
    used = _number(memory.get('current')) if isinstance(memory, dict) else None
    total = _number(memory.get('total')) if isinstance(memory, dict) else None
    return {
        'upload_bps': _number(net.get('up')),
        'download_bps': _number(net.get('down')),
        'cpu_percent': cpu if cpu is not None and cpu <= 100 else None,
        'memory_percent': round(100 * used / total, 1) if total and used is not None and used <= total else None,
        'xray_state': _xray_state(xray),
    }


def _xray_state(payload):
    state = payload.get('state') if isinstance(payload, dict) else None
    return state if state in ('running', 'stop', 'stopped', 'error', 'starting', 'restarting') else None


def _online_emails(payload):
    emails = payload.get('onlineClients')
    if not isinstance(emails, list) or len(emails) > 10000:
        return None
    if any(not isinstance(email, str) or not email.strip() or len(email) > 320 for email in emails):
        return None
    return frozenset(email.strip().lower() for email in emails)


def _publish(server_id, status, status_at, now):
    redis = get_redis()
    if redis is None:
        return
    online = _online.get(server_id)
    sampled_at = time.time()
    sample = {
        **status,
        'server_id': server_id,
        'sampled_at': sampled_at - (now - status_at),
        'source': 'websocket',
    }
    if online and 0 <= now - online[0] <= ONLINE_TTL:
        sample['online_count'] = len(online[1])
        sample['online_sampled_at'] = sampled_at - (now - online[0])
    try:
        redis.set(cache_key(server_id), json.dumps(sample), ex=STATUS_TTL)
    except Exception:
        # The stream can still supply the in-process refresh worker.
        pass


def _consume(socket, server_id, stop):
    from panel.adapters.xui_traffic_snapshot import invalidate_baseline

    status = None
    status_at = time.monotonic()
    published_at = -math.inf
    details = xui_live_details.LiveDetails(server_id)
    while not stop.is_set():
        now = time.monotonic()
        remaining = STATUS_TTL - (now - status_at)
        if remaining <= 0:
            return
        if details.pending_wake and now - details.previous_wake >= 15:
            refresh_policy.note_server_activity(server_id, share=False, reason='3x-ui websocket')
            refresh_policy.wake()
            details.previous_wake = now
            details.pending_wake = False
        try:
            raw = socket.recv(timeout=min(1, remaining))
            message = json.loads(raw)
        except (TimeoutError, ValueError, RecursionError):
            continue
        if not isinstance(message, dict):
            continue
        payload = message.get('payload')
        kind = message.get('type')
        now = time.monotonic()
        if stop.is_set():
            return
        wall = time.time()
        if kind == 'status' and isinstance(payload, dict):
            candidate = _read_status(payload)
            if any(value is not None for value in candidate.values()):
                status = candidate
                status_at = now
                health = xui_live_details.machine(payload)
                details.put('machine', health, wall)
                details.xray_state(status['xray_state'], health.get('xray_error'), wall)
        elif kind == 'traffic' and isinstance(payload, dict):
            emails = _online_emails(payload)
            if emails is not None:
                _online[server_id] = (now, emails)
            details.traffic(payload, emails, wall)
        elif kind == 'xray_state' and isinstance(payload, dict):
            state = _xray_state(payload)
            details.xray_state(state, payload.get('errorMsg'), wall)
            if state and status is not None:
                status['xray_state'] = state
        elif kind == 'client_stats' and isinstance(payload, dict):
            details.client_stats(payload, wall)
        elif kind == 'nodes' and isinstance(payload, list):
            details.nodes(payload, wall)
        elif kind == 'outbounds' and isinstance(payload, list):
            details.put('outbounds', details.traffic_rows(payload), wall)
            details.route_counters('outbound', payload, wall)
        elif kind == 'inbounds' and isinstance(payload, list):
            invalidate_baseline(server_id)
            details.pending_wake = True
        elif kind == 'invalidate' and isinstance(payload, dict) and payload.get('type') in ('inbounds', 'clients'):
            invalidate_baseline(server_id)
            details.pending_wake = True
        elif kind == 'notification' and isinstance(payload, dict):
            details.put('notification', {'title': xui_live_details._label(payload.get('title')),
                        'message': xui_live_details._label(payload.get('message'), 240)}, wall)
        details.publish(now)
        if status is not None and now - published_at >= 2:
            _publish(server_id, status, status_at, now)
            published_at = now


def _connect(server_id, config, stop, *, reader=None):
    from app import app, decrypt_server_password
    from websockets.sync.client import connect

    host, username, encrypted_password, panel_type, allow_insecure = config
    origin, prefix = extract_base_and_webpath(host)
    if allow_insecure or not origin.startswith('https://'):
        return
    url = f'{origin}{prefix}/ws'
    # Cookie login reads the DB-backed panel API profile. Release the Flask
    # session before opening the potentially long-lived socket.
    with app.app_context():
        session = get_xui_cookie_session(
            host, username, decrypt_server_password(encrypted_password), panel_type,
            allow_insecure=allow_insecure, cache=False,
        )
    if session is None:
        return
    with session:
        cookie = session.prepare_request(requests.Request('GET', url)).headers.get('Cookie')
        if not cookie or stop.is_set():
            return
        ca_file = session.verify if isinstance(session.verify, str) else requests.certs.where()
        tls = ssl.create_default_context(cafile=ca_file)
        with connect(
            'wss://' + url.removeprefix('https://'), origin=origin, ssl=tls,
            proxy=None, additional_headers={'Cookie': cookie}, compression=None,
            open_timeout=5, close_timeout=1, max_size=MAX_MESSAGE_BYTES, max_queue=4,
            logger=_socket_logger,
        ) as socket:
            return (reader or _consume)(socket, server_id, stop)


def probe(server):
    if not server.username or not server.password:
        return 'cookie_required'
    config = (server.host, server.username, server.password, server.panel_type, bool(server.allow_insecure))

    def check_status(socket, _server_id, _stop):
        deadline = time.monotonic() + 5
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                frame = json.loads(socket.recv(timeout=remaining))
            except TimeoutError:
                break
            except (ValueError, RecursionError):
                continue
            if isinstance(frame, dict) and frame.get('type') == 'status' and isinstance(frame.get('payload'), dict):
                if any(value is not None for value in _read_status(frame['payload']).values()):
                    return 'verified'
        return 'no_status'

    try:
        return _connect(server.id, config, threading.Event(), reader=check_status) or 'cookie_login_failed'
    except Exception:
        return 'unavailable'


def _run_connection(app, server_id, config, stop):
    try:
        _connect(server_id, config, stop)
    except Exception as exc:
        # Exception messages can contain a credential-bearing URL or HTTP headers.
        app.logger.debug('3x-ui telemetry stopped for server %d (%s)', server_id, type(exc).__name__)
    finally:
        _online.pop(server_id, None)
        xui_live_details.disconnect(server_id)
        redis = get_redis()
        if redis is not None:
            try:
                redis.delete(cache_key(server_id))
            except Exception:
                pass


def run_xui_live():
    from app import app
    from panel.models import Server

    ids = configured_servers()
    connections = {}
    retries = {}
    while ids:
        try:
            with app.app_context():
                xui_live_details.drain_health_events()
                rows = Server.query.filter(Server.id.in_(ids), Server.enabled.is_(True)).all()
                eligible = {
                    row.id: (row.host, row.username, row.password, row.panel_type, bool(row.allow_insecure))
                    for row in rows
                    if not row.hidden
                    and row.host.startswith('https://') and not row.allow_insecure
                    and row.username and row.password and row.panel_type in ('auto', 'sanaei')
                }
        except Exception:
            app.logger.warning('Could not read configuration for 3x-ui live telemetry')
            time.sleep(15)
            continue

        now = time.monotonic()
        for sid, (config, stop, thread, started) in list(connections.items()):
            changed = eligible.get(sid) != config
            if changed:
                stop.set()
            if not thread.is_alive():
                del connections[sid]
                if changed or now - started >= 45:
                    retries.pop(sid, None)
                if not changed:
                    failures = retries.get(sid, (0, 0))[0] + 1
                    delay = min(300, 5 * 2 ** min(failures - 1, 6))
                    retries[sid] = (failures, now + delay + random.uniform(0, 3))

        for sid, config in eligible.items():
            if sid in connections or now < retries.get(sid, (0, 0))[1]:
                continue
            stop = threading.Event()
            thread = threading.Thread(target=_run_connection, args=(app, sid, config, stop), daemon=True)
            connections[sid] = (config, stop, thread, now)
            thread.start()
        time.sleep(5)
