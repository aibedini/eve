"""Dashboard data API routes (extracted from app.py)."""
import copy
import json
import os
import threading
import time
from datetime import datetime, timezone

from flask import Blueprint, Response, jsonify, make_response, redirect, request, session, stream_with_context

from panel.core import client_events, refresh_policy, snapshot_delta
from panel.extensions import db, limiter
from panel.models import Admin, ClientOwnership, Server
from panel.routes.common import login_required

bp = Blueprint('dashboard', __name__)

#: The dashboard is a POLLING surface, not a page you visit: one visible tab asks
#: ``/api/refresh`` every ~10 s, i.e. 350-430 requests per hour and 9-14k per day.
#: The limiter's global default (``5000 per day / 500 per hour``) is right for the
#: rest of the panel but below that design rate, so a single admin who left the
#: dashboard open for half a day exhausted the daily budget and every later poll got
#: 429 - which the UI showed as "Connection Error / Failed to load data from
#: servers", indistinguishable from a panel outage, for up to 24 hours.
#:
#: These polling endpoints are authenticated reads of a cache this server owns, so
#: they get their own budget: enough for several tabs and reloads, still bounded
#: against a runaway loop. Every other endpoint keeps the global default.
DASHBOARD_POLL_LIMIT = '6000 per hour; 40000 per day'

SSE_ENABLED_ENV = 'EVE_SSE_ENABLED'
SSE_MAX_STREAMS_ENV = 'EVE_SSE_MAX_STREAMS'
SSE_MAX_SECONDS_ENV = 'EVE_SSE_MAX_SECONDS'
SSE_TICK_ENV = 'EVE_SSE_TICK_SECONDS'
SSE_HEARTBEAT_ENV = 'EVE_SSE_HEARTBEAT_SECONDS'

_stream_state = {'active': 0}
_stream_lock = threading.Lock()


def _env_flag(name) -> bool:
    return (os.environ.get(name) or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _env_number(name, default, minimum):
    raw = (os.environ.get(name) or '').strip()
    try:
        return max(minimum, float(raw)) if raw else default
    except ValueError:
        return default


def sse_enabled() -> bool:
    """Live updates are opt-in: every stream holds a worker thread until it ends."""
    return _env_flag(SSE_ENABLED_ENV)


def sse_limits() -> dict:
    return {
        'enabled': sse_enabled(),
        'max_streams': int(_env_number(SSE_MAX_STREAMS_ENV, 8, 1)),
        'max_seconds': int(_env_number(SSE_MAX_SECONDS_ENV, 120, 1)),
        'tick_seconds': _env_number(SSE_TICK_ENV, 1.0, 0.01),
        'heartbeat_seconds': _env_number(SSE_HEARTBEAT_ENV, 20.0, 0.05),
    }


def _stream_slot_available(limit) -> bool:
    with _stream_lock:
        return _stream_state['active'] < limit


def _try_acquire_stream_slot(limit) -> bool:
    with _stream_lock:
        if _stream_state['active'] >= limit:
            return False
        _stream_state['active'] += 1
        return True


def _acquire_stream_slot() -> None:
    with _stream_lock:
        _stream_state['active'] += 1


def _release_stream_slot() -> None:
    with _stream_lock:
        _stream_state['active'] = max(0, _stream_state['active'] - 1)


def sse_event(event, payload) -> str:
    return 'event: %s' % event + '\n' + 'data: %s' % json.dumps(
        payload, ensure_ascii=False, default=str) + '\n\n'


def _request_since():
    """Client's snapshot revision, from ?since= or the X-Eve-Snapshot header."""
    raw = request.args.get('since')
    if raw is None:
        raw = request.headers.get('X-Eve-Snapshot')
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _sync_report_for(inbounds, now=None):
    """Per-server scheduling/freshness rows for the panels in this response.

    Served as a side map rather than annotated onto the inbound blocks: the blocks are
    the SHARED snapshot, and writing a per-request age into them would make the delta
    fingerprint change on every poll (which would turn every delta into a full one) as
    well as let one request's view leak into another's. The map is the backend's own
    vocabulary -- ``sync_health`` is decided here, never in the browser -- and a server
    missing from it is "unknown", which the UI must not render as "live".
    """
    ids = []
    for block in inbounds or ():
        if isinstance(block, dict):
            sid = block.get('server_id')
            if sid is not None:
                ids.append(sid)
    if not ids:
        return {}
    try:
        from panel.core import refresh_policy  # deferred: keeps the route import light
        rows = refresh_policy.server_sync_report(ids, now=now)
        for row in rows.values():
            row['live_max_age_seconds'] = refresh_policy.LIVE_MAX_AGE_SECONDS
            row['fresh_max_age_seconds'] = refresh_policy.FRESH_MAX_AGE_SECONDS
        return rows
    except Exception:
        return {}


def _stamp_age_seconds(stamp, now):
    """Age of a naive-UTC ISO stamp, or None when it cannot be read."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return round(max(0.0, (datetime.utcnow() - parsed).total_seconds()), 3)


@bp.route('/api/refresh/stream')
@limiter.limit(DASHBOARD_POLL_LIMIT)
@login_required
def api_refresh_stream():
    """Server-sent events: tell the client the moment the snapshot changes.

    The stream carries only a nudge (event "changed"); the client then calls
    /api/refresh with its revision, so the delta/full decision and the merge stay
    in one place. Off unless EVE_SSE_ENABLED=1, because with gunicorn sync workers
    every open stream occupies a thread until EVE_SSE_MAX_SECONDS, and EVE_SSE_MAX_STREAMS
    bounds how many this process will hold.
    """
    from app import GLOBAL_SERVER_DATA, load_snapshot_from_redis  # deferred: app state

    if not sse_enabled():
        return jsonify({'success': False, 'error': 'Live updates are disabled'}), 404
    if _env_flag('EVE_ASYNC_LIVE'):
        from panel.core.redis_client import get_redis
        from panel.live_stream import STREAM_PATH, issue_ticket

        client = get_redis()
        if client is not None:
            try:
                ticket = issue_ticket(client, _request_since())
                refresh_policy.note_watched_servers(request.args.get('servers') or request.args.get('server_ids'))
                result = redirect(f'{STREAM_PATH}?ticket={ticket}', code=307)
                result.headers['Cache-Control'] = 'no-store'
                result.headers['Referrer-Policy'] = 'no-referrer'
                return result
            except Exception:
                pass

    limits = sse_limits()
    if not _try_acquire_stream_slot(limits['max_streams']):
        return jsonify({
            'success': False,
            'error': 'Too many live update streams; falling back to polling',
        }), 503

    since = _request_since()
    # Phase 10: an open stream keeps the panels it renders on the per-server active
    # cadence (a stream-driven tab polls /api/refresh rarely, so the mark has to be
    # renewed here). Bounded by the same watch cap.
    watched_servers = refresh_policy.note_watched_servers(
        request.args.get('servers') or request.args.get('server_ids'))

    def generate():
        client_revision = since
        # Client-level events are tracked separately: they must be replayed even when
        # the viewer's snapshot revision already moved past them.
        previous_revision = client_revision if client_revision is not None else 0
        deadline = time.monotonic() + limits['max_seconds']
        try:
            try:
                load_snapshot_from_redis()
            except Exception:
                pass
            yield 'retry: 3000' + '\n\n'
            yield sse_event('hello', {
                'revision': snapshot_delta.current_revision(GLOBAL_SERVER_DATA),
                'last_update': GLOBAL_SERVER_DATA.get('last_update'),
                'tick_seconds': limits['tick_seconds'],
                'max_seconds': limits['max_seconds'],
            })
            if client_revision is None:
                # A client without a revision bootstraps over HTTP; start the
                # stream at "now" so connecting does not trigger a redundant fetch.
                client_revision = snapshot_delta.current_revision(GLOBAL_SERVER_DATA)
            last_heartbeat = time.monotonic()
            while time.monotonic() < deadline:
                # A connected viewer counts as activity, but only once per minute
                # so a forgotten tab cannot pin the fetcher to the fast cadence.
                refresh_policy.record_activity(throttle_seconds=60.0)
                # The per-server marks are shorter lived than the stream's own
                # connection, so renew the declared panels on every tick.
                refresh_policy.note_watched_servers(watched_servers)
                # The version-key check is cheap; hydrate another worker's successful
                # publication within one tick, without another panel request.
                try:
                    load_snapshot_from_redis()
                except Exception:
                    pass
                sync = snapshot_delta.build_sync(GLOBAL_SERVER_DATA, client_revision)
                # Phase 9: hand over the individual clients that moved, with their
                # verified state, so a second tab can patch one card instead of fetching
                # a delta. Drained on every tick (a client event can land while the
                # snapshot itself looks unchanged), and the revision nudge below stays
                # the fallback for anything without a state.
                for event in client_events.since(previous_revision):
                    yield sse_event('client.changed', event)
                    last_heartbeat = time.monotonic()
                if sync['mode'] == 'unchanged':
                    if (time.monotonic() - last_heartbeat) >= limits['heartbeat_seconds']:
                        yield ': keep-alive' + '\n\n'
                        last_heartbeat = time.monotonic()
                else:
                    client_revision = sync['revision']
                    yield sse_event('changed', {
                        'type': 'snapshot.changed',
                        'server_ids': sorted({pair[0] for pair in
                                              sync.get('changed', []) + sync.get('removed', [])}, key=str),
                        'changed_inbound_keys': sync.get('changed', []),
                        'removed_inbound_keys': sync.get('removed', []),
                        'mode': sync['mode'],
                        'revision': sync['revision'],
                        'last_update': sync.get('last_update'),
                    })
                    last_heartbeat = time.monotonic()
                if client_revision and client_revision > previous_revision:
                    previous_revision = client_revision
                time.sleep(limits['tick_seconds'])
            yield sse_event('bye', {'reason': 'max_lifetime'})
        finally:
            _release_stream_slot()

    response = Response(stream_with_context(generate()), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['X-Accel-Buffering'] = 'no'   # nginx must not buffer the stream
    response.headers['Connection'] = 'keep-alive'
    return response


@bp.route('/api/refresh')
@limiter.limit(DASHBOARD_POLL_LIMIT)
@login_required
def api_refresh():
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, _ensure_snapshot_enriched, _get_refresh_job,
        _parse_bool, _summarize_job, enqueue_refresh_job,
        ensure_background_threads_started, format_bytes,
        get_reseller_access_maps, is_inbound_accessible,
        load_snapshot_from_redis,
    )
    # Dashboard traffic drives the adaptive fetch cadence.
    refresh_policy.record_activity(throttle_seconds=1.0)

    # Make sure background threads are running (covers gunicorn/uwsgi workers)
    if not os.environ.get('DISABLE_BACKGROUND_THREADS'):
        ensure_background_threads_started()

    # Multi-worker: hydrate this process from the newest shared snapshot before
    # any mode reads GLOBAL_SERVER_DATA. The loader first checks the cheap
    # version key and only decompresses when another process published changes.
    try:
        load_snapshot_from_redis()
    except Exception:
        pass

    force = _parse_bool(request.args.get('force'))
    wait = _parse_bool(request.args.get('wait'))
    server_id = request.args.get('server_id')
    mode = (request.args.get('mode') or 'cache').strip().lower()
    enqueue = request.args.get('enqueue')
    enqueue = _parse_bool(enqueue) if enqueue is not None else (mode in ('full', 'status'))
    wait_timeout = 2.0

    # Phase 10: the browser declares which panels it is rendering (`?servers=1,2,3`),
    # and a request that targets one panel marks exactly that one. Both feed the
    # per-server poll cadence, so external X-UI changes surface in seconds for the
    # panels on screen while the rest of the install keeps its idle cadence. The
    # declaration is capped (EVE_SERVER_POLL_WATCH_LIMIT) and self-expiring: nothing
    # renews it once the tab stops polling.
    watched_servers = refresh_policy.note_watched_servers(
        request.args.get('servers') or request.args.get('server_ids'))
    if server_id not in (None, ''):
        refresh_policy.note_server_activity(server_id)
        try:
            if int(server_id) not in watched_servers:
                watched_servers.append(int(server_id))
        except (TypeError, ValueError):
            pass

    job = None
    if enqueue and mode in ('full', 'status'):
        job = enqueue_refresh_job(mode=mode, server_id=server_id, force=force)

    if wait and job:
        start = time.time()
        while (time.time() - start) < wait_timeout:
            cur = _get_refresh_job(job.get('id'))
            if cur and cur.get('state') in ('done', 'error'):
                job = cur
                break
            time.sleep(0.15)

    debug_timing = _parse_bool(request.args.get('debug_timing'))
    t0 = time.perf_counter() if debug_timing else None

    never_fetched = not GLOBAL_SERVER_DATA.get('last_update')

    # Kick off a refresh job only when cache has never been populated (app start / first load)
    if not GLOBAL_SERVER_DATA.get('inbounds') and never_fetched and not GLOBAL_SERVER_DATA.get('is_updating') and not job:
        job = enqueue_refresh_job(mode='full', server_id=server_id, force=False)

    # Return early with skeleton response only when data was never fetched yet.
    # If last_update is set but inbounds is empty (server has 0 inbounds), fall through
    # so the full (empty) payload is returned and the UI can clear its skeleton.
    if not GLOBAL_SERVER_DATA.get('inbounds') and never_fetched:
        return jsonify({
            "success": True,
            "inbounds": [],
            "stats": {"total_inbounds": 0, "active_inbounds": 0, "total_clients": 0,
                      "online_clients": 0, "active_clients": 0, "inactive_clients": 0, "not_started_clients": 0, "unlimited_expiry_clients": 0, "unlimited_volume_clients": 0, "total_traffic": "0 B",
                      "total_upload": "0 B", "total_download": "0 B"},
            "servers": (GLOBAL_SERVER_DATA.get('servers_status') or []),
            "server_count": len(GLOBAL_SERVER_DATA.get('servers_status') or []),
            "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
            "refresh_job": _summarize_job(job)
        }), (202 if job and job.get('state') in ('queued', 'running') else 200)

    user = db.session.get(Admin, session['admin_id'])
    since = _request_since()
    # Opt-in compact encoding (see snapshot_model.compact_wire_inbounds); callers that
    # do not ask for it keep receiving one expanded row per membership.
    wire_compact = (request.args.get('wire') or '').strip() == '2'

    # === حالت سوپرادمین (یا ادمین معمولی غیر ریسلر) ===
    if user.role != 'reseller':
        # Enrich the shared snapshot once per version, then serve the shared lists
        # directly — no per-request deepcopy (that copy was the dominant latency at
        # scale and made the skeleton linger). Read-only response, additive fields.
        _ensure_snapshot_enriched()

        sync = snapshot_delta.build_sync(GLOBAL_SERVER_DATA, since)
        inventory = [
            [row.get('server_id'), row.get('id'), len(row.get('clients') or [])]
            for row in GLOBAL_SERVER_DATA.get('inbounds') or []
        ]
        counts = {}
        for sid, _, _ in inventory:
            counts[str(sid)] = counts.get(str(sid), 0) + 1
        sync['inventory'] = inventory
        sync['complete'] = not GLOBAL_SERVER_DATA.get('_pending_snapshot_servers') and GLOBAL_SERVER_DATA.get('_snapshot_complete', True) and all(
            (status.get('stats') or {}).get('total_inbounds', counts.get(str(status.get('server_id')), 0))
            == counts.get(str(status.get('server_id')), 0)
            for status in GLOBAL_SERVER_DATA.get('servers_status') or []
            if status.get('success')
        )
        if sync['mode'] == 'unchanged':
            # The client already holds this revision: answer with a small envelope
            # instead of the whole snapshot. The per-server freshness rows still travel,
            # because their whole point is that they move on their own: a tab whose reads
            # stopped must be able to say "stale" WITHOUT the snapshot changing (and an
            # unchanged poll is what an idle dashboard mostly sees).
            return jsonify({
                "success": True,
                "sync": sync,
                "servers_sync": _sync_report_for(
                    GLOBAL_SERVER_DATA.get('inbounds') or []),
                "refresh_job": _summarize_job(job),
                "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
            }), 200

        from panel.core import snapshot_model
        keys = sync['changed'] if sync['mode'] == 'delta' else None
        client_table = None
        if wire_compact:
            # One copy per account instead of one deep copy per inbound membership:
            # the dominant cost (and payload) of a full read at scale.
            inbounds, client_table = snapshot_model.compact_wire_inbounds(
                GLOBAL_SERVER_DATA.get('inbounds') or [],
                GLOBAL_SERVER_DATA.get('normalized_server_ids') or set(),
                keys=keys)
        else:
            inbounds = snapshot_model.materialize_retained_inbounds(
                GLOBAL_SERVER_DATA.get('inbounds') or [],
                GLOBAL_SERVER_DATA.get('normalized_server_ids') or set(),
                keys=keys)

        resp = {
            "success": True,
            "sync": sync,
            "inbounds": inbounds,
            "removed": sync.get('removed') or [],
            "stats": GLOBAL_SERVER_DATA.get('stats') or {},
            "servers": GLOBAL_SERVER_DATA.get('servers_status') or [],
            "server_count": len(GLOBAL_SERVER_DATA.get('servers_status') or []),
            "last_update": GLOBAL_SERVER_DATA.get('last_update'),
            # Freshness/mode per panel, in the backend's own vocabulary: a dashboard must
            # be able to say "Stale - 42s ago" without inventing thresholds in JS, and a
            # panel the fetcher has no row for stays absent rather than looking live.
            "servers_sync": _sync_report_for(GLOBAL_SERVER_DATA.get('inbounds') or []),
            "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
            "refresh_job": _summarize_job(job),
        }
        if client_table is not None:
            resp['wire'] = snapshot_model.WIRE_VERSION
            resp['client_table'] = client_table
        if debug_timing and t0 is not None:
            resp['timing_ms'] = {
                'total': round((time.perf_counter() - t0) * 1000.0, 2),
            }
        return jsonify(resp), (202 if job and job.get('state') in ('queued', 'running') else 200)

    # === حالت ریسلر ===
    # The reseller view is derived per user. When nothing changed since the
    # client's revision the whole deepcopy + filter pass is skipped; otherwise
    # the full filtered view is sent (the client applies it as a full snapshot).
    reseller_sync = snapshot_delta.build_sync(GLOBAL_SERVER_DATA, since)
    if reseller_sync['mode'] == 'unchanged':
        # Freshness rows travel here too (see the superadmin branch). They are limited to
        # the panels this tab declared it is rendering: the declaration comes from the
        # reseller's own page, so it cannot widen what they are allowed to see, and it
        # avoids re-running the per-reseller access queries just to decorate an envelope
        # whose whole purpose is to be cheap.
        declared = request.args.get('servers') or request.args.get('server_ids') or ''
        declared_ids = [part for part in str(declared).split(',') if part.strip()]
        return jsonify({
            "success": True,
            "sync": reseller_sync,
            "servers_sync": _sync_report_for(
                [{'server_id': sid} for sid in declared_ids]),
            "refresh_job": _summarize_job(job),
            "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
        }), 200

    # The reseller view is derived from the shared snapshot. Only the inbound
    # dicts that are actually returned are annotated (total_up/total_down,
    # clients, client_count), so each visible inbound gets a shallow copy in the
    # loop below instead of deep-copying the whole snapshot up front. That copy
    # was the dominant latency at scale (tens of MB per poll) and left the client
    # waiting. Client and server dicts are read-only here and are shared.
    data = GLOBAL_SERVER_DATA
    t_projection_start = time.perf_counter() if debug_timing else None

    # 1. دریافت دسترسی‌های سرور و اینباند
    allowed_map, assignments = get_reseller_access_maps(user)
    
    # 2. دریافت لیست کلاینت‌های Assign شده به این ریسلر از دیتابیس
    owned_ownerships = (
        db.session.query(
            ClientOwnership.server_id,
            ClientOwnership.inbound_id,
            ClientOwnership.client_email,
            ClientOwnership.client_uuid,
        )
        .filter(ClientOwnership.reseller_id == user.id)
        .all()
    )
    
    exact_matches = set()
    loose_matches = set()
    exact_uuid_matches = set()
    loose_uuid_matches = set()
    # UUID alone, independent of server_id/inbound_id. A reseller still only sees
    # clients inside inbounds they have access to (gated separately below), so
    # matching their owned UUIDs globally is safe and survives a server re-add or
    # an inbound rebuild that changes the numeric inbound_id.
    owned_uuid_any = set()

    for server_id_val, inbound_id_val, client_email_val, client_uuid_val in owned_ownerships:
        c_email = (client_email_val or '').lower()
        c_uuid = (client_uuid_val or '').strip().lower()
        sid = int(server_id_val)
        if c_uuid:
            owned_uuid_any.add(c_uuid)

        if inbound_id_val is not None:
            exact_matches.add((sid, int(inbound_id_val), c_email))
            if c_uuid:
                exact_uuid_matches.add((sid, int(inbound_id_val), c_uuid))
        else:
            loose_matches.add((sid, c_email))
            if c_uuid:
                loose_uuid_matches.add((sid, c_uuid))

    filtered_inbounds = []
    unique_server_ids = set()
    
    # متغیرهای آمار مخصوص ریسلر

    for source_inbound in data['inbounds']:
        sid = source_inbound['server_id']
        iid = source_inbound['id']

        # شرط ۱: دسترسی به اینباند (از طریق Allowed Server یا Assignment)
        if not is_inbound_accessible(sid, iid, allowed_map, assignments):
            continue

        # The shared snapshot must never be mutated by a per-user view: annotate a
        # shallow copy of this inbound only.
        inbound = dict(source_inbound)

        # اینباند مجاز است
        unique_server_ids.add(sid)
        
        # برای نمایش در لیست: آمار کل اینباند را برای ریسلر صفر می‌کنیم (طبق درخواست)
        inbound['total_up'] = "---"
        inbound['total_down'] = "---"
        
        # شمارش اینباند

        # پردازش کلاینت‌ها برای آمار دقیق و فیلتر کردن لیست نمایش
        clients_in_inbound = inbound.get('clients', [])
        filtered_clients_list = []
        
        for client in clients_in_inbound:
            c_email = client.get('email', '').lower()
            c_uuid = str(client.get('id') or '').strip().lower()
            
            # چک می‌کنیم آیا این کلاینت به ریسلر Assign شده؟
            # 1. تطابق دقیق (سرور، اینباند، ایمیل)
            # 2. تطابق بدون اینباند (سرور، ایمیل) - برای رکوردهای قدیمی یا ناقص
            is_assigned = False
            if c_uuid:
                is_assigned = (
                    c_uuid in owned_uuid_any
                    or (sid, iid, c_uuid) in exact_uuid_matches
                    or (sid, c_uuid) in loose_uuid_matches
                )
            if not is_assigned:
                is_assigned = (sid, iid, c_email) in exact_matches or (sid, c_email) in loose_matches
            
            if is_assigned:
                # اضافه کردن به لیست فیلتر شده برای نمایش
                filtered_clients_list.append(client)
                
        inbound['clients'] = filtered_clients_list
        # آپدیت تعداد کلاینت‌های نمایش داده شده در اینباند
        inbound['client_count'] = len(filtered_clients_list)

        filtered_inbounds.append(inbound)

    # فرمت کردن آمار نهایی
    from panel.core.account_stats import aggregate_accounts
    reseller_stats = aggregate_accounts(
        filtered_inbounds, modern_server_ids=data.get('normalized_server_ids') or ())
    reseller_stats["total_remaining"] = format_bytes(reseller_stats["remaining_raw"])
    reseller_stats["total_traffic"] = format_bytes(reseller_stats["upload_raw"] + reseller_stats["download_raw"])
    reseller_stats["total_upload"] = format_bytes(reseller_stats["upload_raw"])
    reseller_stats["total_download"] = format_bytes(reseller_stats["download_raw"])
    
    # فیلتر کردن وضعیت سرورها
    filtered_servers_status = [
        s for s in data['servers_status'] 
        if s['server_id'] in unique_server_ids
    ]

    # Strip raw_client from client dicts: needed in-memory but not on the wire.
    for _inb in filtered_inbounds:
        _inb['clients'] = [
            {k: v for k, v in c.items() if k != 'raw_client'}
            if isinstance(c, dict) else c
            for c in _inb.get('clients') or []
        ]

    resp = {
        "success": True,
        "sync": {
            "mode": "full",
            "reason": "reseller_view",
            "revision": reseller_sync['revision'],
            "last_update": reseller_sync.get('last_update'),
        },
        "inbounds": filtered_inbounds,
        "removed": [],
        "stats": reseller_stats,
        "servers": filtered_servers_status,
        "server_count": len(unique_server_ids),
        "last_update": data['last_update'],
        # Same side map as the superadmin path, over the panels this reseller can see.
        "servers_sync": _sync_report_for(filtered_inbounds),
        "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
        "refresh_job": _summarize_job(job),
    }
    if wire_compact:
        from panel.core import snapshot_model
        # The reseller rows are the retained objects as-is (no inbound_id stamp), so
        # the compact view stamps nothing and only removes the repeated accounts.
        resp['inbounds'], resp['client_table'] = snapshot_model.compact_wire_inbounds(
            filtered_inbounds)
        resp['wire'] = snapshot_model.WIRE_VERSION
    if debug_timing and t0 is not None and t_projection_start is not None:
        resp['timing_ms'] = {
            'projection': round((time.perf_counter() - t_projection_start) * 1000.0, 2),
            'total': round((time.perf_counter() - t0) * 1000.0, 2),
        }
    return jsonify(resp), (202 if job and job.get('state') in ('queued', 'running') else 200)


@bp.route('/api/refresh/job/<job_id>')
@login_required
@limiter.exempt
def api_refresh_job(job_id):
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, _get_refresh_job, _summarize_job,
    )
    job_copy = _get_refresh_job(job_id)
    if not job_copy:
        return jsonify({"success": False, "error": "Job not found"}), 404
    resp = make_response(jsonify({
        "success": True,
        "job": _summarize_job(job_copy),
        "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
        "last_update": GLOBAL_SERVER_DATA.get('last_update')
    }))
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp

@bp.route('/api/servers/list')
@login_required
def api_servers_list():
    from app import get_accessible_servers  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    servers = get_accessible_servers(user)
    return jsonify([{
        'id': s.id,
        'name': s.name,
        'panel_type': s.panel_type
    } for s in servers])

@bp.route('/api/traffic_check')
@login_required
def api_traffic_check():
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, format_bytes, get_accessible_servers,
    )
    user = db.session.get(Admin, session['admin_id'])
    server_id_param = request.args.get('server_id', 'all')
    end_date_param = request.args.get('end_date')  # YYYY-MM-DD

    end_ts_ms = None
    if end_date_param:
        try:
            dt = datetime.strptime(end_date_param, '%Y-%m-%d')
            dt = dt.replace(hour=23, minute=59, second=59)
            end_ts_ms = int(dt.timestamp() * 1000)
        except Exception:
            return jsonify({"success": False, "error": "Invalid end_date format"}), 400

    accessible_servers = get_accessible_servers(user)
    accessible_ids = {s.id for s in accessible_servers}
    server_names = {s.id: s.name for s in accessible_servers}

    inbounds = GLOBAL_SERVER_DATA.get('inbounds') or []
    result_clients = []
    total_remaining_bytes = 0

    for inbound in inbounds:
        try:
            sid = int(inbound.get('server_id', -1))
        except Exception:
            continue
        if sid not in accessible_ids:
            continue
        if server_id_param != 'all':
            try:
                if sid != int(server_id_param):
                    continue
            except Exception:
                continue
        for client in (inbound.get('clients') or []):
            if not client.get('enable', True):
                continue
            remaining_bytes = client.get('remaining_bytes', -1)
            if remaining_bytes is None or remaining_bytes <= 0:
                continue
            expiry_ts = int(client.get('expiryTimestamp') or 0)
            if end_ts_ms is not None:
                if expiry_ts <= 0:
                    continue
                if expiry_ts > end_ts_ms:
                    continue
            total_remaining_bytes += remaining_bytes
            result_clients.append({
                "email": client.get('email', ''),
                "server_id": sid,
                "server_name": server_names.get(sid, f"Server {sid}"),
                "expiry_text": client.get('expiryTime', ''),
                "expiry_timestamp": expiry_ts,
                "remaining": format_bytes(remaining_bytes),
                "remaining_bytes": remaining_bytes,
                "total": client.get('totalGB_formatted', ''),
                "used": format_bytes(int(client.get('up', 0) or 0) + int(client.get('down', 0) or 0)),
            })

    result_clients.sort(key=lambda x: x['remaining_bytes'], reverse=True)
    return jsonify({
        "success": True,
        "total_remaining_bytes": total_remaining_bytes,
        "total_remaining": format_bytes(total_remaining_bytes),
        "client_count": len(result_clients),
        "clients": result_clients,
    })

@bp.route('/api/server/<int:server_id>/refresh')
@login_required
def api_refresh_single_server(server_id):
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, _get_refresh_job, _parse_bool, _summarize_job,
        enqueue_refresh_job, enrich_inbounds_with_ownership,
        get_accessible_servers, load_snapshot_from_redis,
    )
    user = db.session.get(Admin, session['admin_id'])
    server = Server.query.get_or_404(server_id)
    
    if server.id not in {
        item.id for item in get_accessible_servers(user, include_disabled=True)
    }:
        return jsonify({"success": False, "error": "Access denied"}), 403

    # Non-blocking: optionally enqueue a refresh job and return cached data immediately.
    force = _parse_bool(request.args.get('force'))
    wait = _parse_bool(request.args.get('wait'))
    mode = (request.args.get('mode') or 'full').strip().lower()
    enqueue = request.args.get('enqueue')
    enqueue = _parse_bool(enqueue) if enqueue is not None else (mode != 'cache')

    # Multi-worker: pull the freshest shared snapshot so a write-through edit made
    # on another worker is visible here immediately (cheap version check; no-op
    # without Redis). This is what keeps a post-edit cache read from reverting.
    if mode == 'cache':
        try:
            load_snapshot_from_redis()
        except Exception:
            pass

    job = None
    if enqueue and mode in ('full', 'status'):
        job = enqueue_refresh_job(mode='full', server_id=server.id, force=force)

        # Optional short wait for UI actions; cap to keep endpoint snappy.
        if wait and job:
            start = time.time()
            while (time.time() - start) < 2.0:
                cur = _get_refresh_job(job.get('id'))
                if cur and cur.get('state') in ('done', 'error'):
                    job = cur
                    break
                time.sleep(0.15)

    # Pull this server's cached block (if present)
    cached_inbounds = []
    for inbound in (GLOBAL_SERVER_DATA.get('inbounds') or []):
        try:
            if int(inbound.get('server_id', -1)) == int(server.id):
                cached_inbounds.append(inbound)
        except Exception:
            continue

    cached_stats = None
    cached_status = None
    for st in (GLOBAL_SERVER_DATA.get('servers_status') or []):
        try:
            if int(st.get('server_id', -1)) == int(server.id):
                cached_stats = st.get('stats')
                cached_status = st
                break
        except Exception:
            continue

    global_stats = GLOBAL_SERVER_DATA.get('stats') or {}
    server_count = len(GLOBAL_SERVER_DATA.get('servers_status') or [])
    if user.role != 'reseller':
        cached_inbounds = copy.deepcopy(cached_inbounds)
        enrich_inbounds_with_ownership(cached_inbounds)

    return jsonify({
        "success": True,
        "server_id": server.id,
        "server_name": server.name,
        "inbounds": cached_inbounds,
        "stats": global_stats,
        "server_stats": cached_stats or {},
        "server_status": cached_status or {},
        "server_count": server_count,
        "panel_type": server.panel_type,
        "last_update": GLOBAL_SERVER_DATA.get('last_update'),
        "is_updating": bool(GLOBAL_SERVER_DATA.get('is_updating')),
        "refresh_job": _summarize_job(job)
    }), (202 if job and job.get('state') in ('queued', 'running') else 200)


@bp.route('/api/server/<int:server_id>/last-users')
@login_required
def api_server_last_users(server_id):
    """Recent users per inbound (most recent first), from cache only (fast path).
    Resellers only see clients THEY own; admins/superadmins see all."""
    from app import GLOBAL_SERVER_DATA  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    owned_emails = None  # None = no ownership filter (admin); set = reseller filter
    if user and user.role == 'reseller':
        owned_emails = {
            (o.client_email or '').strip().lower()
            for o in ClientOwnership.query.filter_by(reseller_id=user.id, server_id=server_id).all()
            if o.client_email
        }

    RECENT_N = 8
    recent_users = {}
    for inbound in (GLOBAL_SERVER_DATA.get('inbounds') or []):
        try:
            if int(inbound.get('server_id', -1)) != int(server_id):
                continue
        except Exception:
            continue
        inbound_id = inbound.get('id')
        if inbound_id is None:
            continue

        emails = []
        clients = inbound.get('clients') or []
        if isinstance(clients, list):
            for c in reversed(clients):  # most recent first
                if not isinstance(c, dict):
                    continue
                em = c.get('email')
                if not em:
                    continue
                if owned_emails is not None and str(em).strip().lower() not in owned_emails:
                    continue
                emails.append(em)
                if len(emails) >= RECENT_N:
                    break
        recent_users[str(inbound_id)] = emails

    return jsonify({
        'success': True,
        'server_id': server_id,
        'recent_users': recent_users,
        'last_users': {k: (v[0] if v else None) for k, v in recent_users.items()},
        'last_update': GLOBAL_SERVER_DATA.get('last_update')
    })


@bp.route('/api/add-client/inbounds/<int:server_id>')
@login_required
def api_add_client_inbounds(server_id):
    """Lightweight, cache-only inbound list for the Add/Renew client modal.

    Returns minimal per-inbound fields (no client arrays) + the last user, read
    straight from the in-memory snapshot. Tiny payload → the dropdown is ready
    instantly, independent of the heavy dashboard data load.
    """
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, get_reseller_access_maps, is_inbound_accessible,
    )
    user = db.session.get(Admin, session['admin_id'])
    is_reseller = bool(user and user.role == 'reseller')
    allowed_map, assignments = ('*', {})
    owned_emails = None
    if is_reseller:
        allowed_map, assignments = get_reseller_access_maps(user)
        owned_emails = {
            (o.client_email or '').strip().lower()
            for o in ClientOwnership.query.filter_by(reseller_id=user.id, server_id=server_id).all()
            if o.client_email
        }

    RECENT_N = 8
    items = []
    for inbound in (GLOBAL_SERVER_DATA.get('inbounds') or []):
        try:
            if int(inbound.get('server_id', -1)) != int(server_id):
                continue
        except Exception:
            continue

        inbound_id = inbound.get('id')
        if inbound_id is None:
            continue

        if is_reseller:
            try:
                if not is_inbound_accessible(int(server_id), int(inbound_id), allowed_map, assignments):
                    continue
            except Exception:
                continue

        clients = inbound.get('clients') or []
        try:
            active_count = inbound.get('active_count')
            if active_count is None:
                active_count = sum(1 for c in clients if isinstance(c, dict) and c.get('enable'))
        except Exception:
            active_count = 0

        # Recent users (most recent first), role-filtered for resellers.
        recent = []
        if isinstance(clients, list):
            for c in reversed(clients):
                if not isinstance(c, dict):
                    continue
                em = c.get('email')
                if not em:
                    continue
                if owned_emails is not None and str(em).strip().lower() not in owned_emails:
                    continue
                recent.append(em)
                if len(recent) >= RECENT_N:
                    break

        items.append({
            'id': inbound_id,
            'server_id': server_id,
            'remark': inbound.get('remark') or f'Inbound {inbound_id}',
            'protocol': inbound.get('protocol') or '',
            'port': inbound.get('port'),
            'client_count': inbound.get('client_count', len(clients)),
            'active_count': active_count,
            'last_user': (recent[0] if recent else None),
            'recent_users': recent,
        })

    return jsonify({
        'success': True,
        'server_id': server_id,
        'inbounds': items,
        'last_update': GLOBAL_SERVER_DATA.get('last_update'),
    })


@bp.route('/api/client/inbound-assignments/<int:server_id>')
@login_required
def api_client_inbound_assignments(server_id):
    """Authoritative source for the Edit-Client "Assigned inbounds" picker.

    Computes v3 capability server-side (Bearer or cookie authentication) and
    returns the role-filtered
    inbound list for the server plus the set of inbound ids the given client is
    currently a member of. This makes the picker work even if the dashboard's
    in-memory inbound cache for this server hasn't been populated yet.
    """
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, get_reseller_access_maps, get_xui_session,
        is_inbound_accessible, server_is_v3,
    )
    user = db.session.get(Admin, session['admin_id'])
    email = (request.args.get('email') or '').strip()
    email_l = email.lower()

    server = db.session.get(Server, server_id)
    if not server:
        return jsonify({'success': False, 'error': 'Server not found'}), 404

    panel_session, panel_error = get_xui_session(server)
    is_v3 = bool(panel_session and not panel_error
                 and server_is_v3(server, panel_session))

    is_reseller = bool(user and user.role == 'reseller')
    allowed_map, assignments = ('*', {})
    owned_emails = None
    if is_reseller:
        allowed_map, assignments = get_reseller_access_maps(user)
        owned_emails = {
            (o.client_email or '').strip().lower()
            for o in ClientOwnership.query.filter_by(reseller_id=user.id, server_id=server_id).all()
            if o.client_email
        }

    items = []
    assigned_ids = []
    for inbound in (GLOBAL_SERVER_DATA.get('inbounds') or []):
        try:
            if int(inbound.get('server_id', -1)) != int(server_id):
                continue
        except Exception:
            continue

        inbound_id = inbound.get('id')
        if inbound_id is None:
            continue

        if is_reseller:
            try:
                if not is_inbound_accessible(int(server_id), int(inbound_id), allowed_map, assignments):
                    continue
            except Exception:
                continue

        items.append({
            'id': inbound_id,
            'server_id': server_id,
            'remark': inbound.get('remark') or f'Inbound {inbound_id}',
            'port': inbound.get('port'),
        })

        if email_l:
            for c in (inbound.get('clients') or []):
                if not isinstance(c, dict):
                    continue
                if (c.get('email') or '').strip().lower() != email_l:
                    continue
                if owned_emails is not None and email_l not in owned_emails:
                    continue
                assigned_ids.append(inbound_id)
                break

    return jsonify({
        'success': True,
        'server_id': server_id,
        'is_v3': bool(is_v3),
        'inbounds': items,
        'assigned_ids': assigned_ids,
    })
