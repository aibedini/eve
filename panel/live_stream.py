"""Optional ASGI revision stream. The authenticated Eve endpoint issues its tickets."""

import asyncio
import json
import os
import secrets
import time
from urllib.parse import parse_qs

TICKET_PREFIX = 'eve:live-stream:ticket:'
REVISION_KEY = 'eve:snapshot_delta:revision'
STREAM_PATH = '/eve-live/stream'
MAX_CONNECTIONS = 256
CONSUME_TICKET = """local value = redis.call('GET', KEYS[1])
if value then redis.call('DEL', KEYS[1]) end
return value"""
_active = 0
_reader = None
_revision = None
_changed = None
_last_read_at = None


def issue_ticket(client, since):
    ticket = secrets.token_urlsafe(24)
    client.set(TICKET_PREFIX + ticket, json.dumps({'since': since}), ex=15)
    return ticket


async def _read_revisions(client):
    global _revision, _changed, _last_read_at
    while True:
        try:
            value = int(await client.get(REVISION_KEY) or 0)
            _last_read_at = time.monotonic()
            if value != _revision:
                _revision = value
                previous = _changed
                _changed = asyncio.Event()
                if previous:
                    previous.set()
        except Exception:
            pass
        await asyncio.sleep(.25)


async def _status(send, status):
    await send({'type': 'http.response.start', 'status': status,
                'headers': [(b'cache-control', b'no-store')]})
    await send({'type': 'http.response.body', 'body': b''})


async def _event(send, name, revision=None):
    prefix = f'id: {revision}\n' if revision is not None else ''
    data = json.dumps({'revision': revision} if revision is not None else {})
    await send({'type': 'http.response.body', 'more_body': True,
                'body': f'{prefix}event: {name}\ndata: {data}\n\n'.encode()})


async def application(scope, receive, send):
    global _active, _reader, _revision, _changed
    if scope['type'] == 'lifespan':
        from redis.asyncio import Redis

        while True:
            event = await receive()
            if event['type'] == 'lifespan.startup':
                _reader = Redis.from_url(os.environ['REDIS_URL'], socket_timeout=1, socket_connect_timeout=1)
                _revision = None
                _changed = asyncio.Event()
                task = asyncio.create_task(_read_revisions(_reader))
                await send({'type': 'lifespan.startup.complete'})
            elif event['type'] == 'lifespan.shutdown':
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await _reader.aclose()
                await send({'type': 'lifespan.shutdown.complete'})
                return
    if scope['type'] != 'http':
        return
    if scope.get('path') != STREAM_PATH or scope.get('method') != 'GET':
        return await _status(send, 404)
    if (_reader is None or _revision is None or _active >= MAX_CONNECTIONS
            or _last_read_at is None or time.monotonic() - _last_read_at > 5):
        return await _status(send, 503)
    query = scope.get('query_string', b'')
    if len(query) > 128:
        return await _status(send, 403)
    ticket = parse_qs(query.decode('ascii', 'replace')).get('ticket', [''])[0]
    if len(ticket) != 32 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in ticket):
        return await _status(send, 403)
    _active += 1
    disconnect = None
    try:
        try:
            raw = await _reader.eval(CONSUME_TICKET, 1, TICKET_PREFIX + ticket)
            claim = json.loads(raw) if raw else None
        except Exception:
            return await _status(send, 503)
        if not claim:
            return await _status(send, 403)
        await send({'type': 'http.response.start', 'status': 200, 'headers': [
            (b'content-type', b'text/event-stream'), (b'cache-control', b'no-store'),
            (b'x-accel-buffering', b'no'), (b'referrer-policy', b'no-referrer'),
        ]})
        async def wait_disconnect():
            while (await receive())['type'] != 'http.disconnect':
                pass

        disconnect = asyncio.create_task(wait_disconnect())
        revision = _revision
        await _event(send, 'hello', revision)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            changed = asyncio.create_task(_changed.wait())
            _, pending = await asyncio.wait({disconnect, changed}, timeout=min(15, deadline - time.monotonic()),
                                            return_when=asyncio.FIRST_COMPLETED)
            if changed in pending:
                changed.cancel()
            if disconnect.done():
                return
            if time.monotonic() - _last_read_at > 5:
                break
            if _revision != revision:
                revision = _revision
                await _event(send, 'snapshot.changed', revision)
            else:
                await send({'type': 'http.response.body', 'body': b': keep-alive\n\n', 'more_body': True})
        await _event(send, 'bye')
        await send({'type': 'http.response.body', 'body': b''})
    finally:
        _active -= 1
        if disconnect:
            disconnect.cancel()
