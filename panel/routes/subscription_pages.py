"""Public subscription page, usage-history, and direct-link routes (extracted from app.py)."""
import base64
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint, after_this_request, current_app, g, jsonify, make_response, render_template, request,
    session,
)
from sqlalchemy import func, or_
from itsdangerous import BadData

from panel.adapters.xui import fetch_inbounds, get_xui_session, persist_detected_panel_type
from panel.core import subscription_cache
from panel.core.digits import to_persian_digits
from panel.extensions import db, limiter
from panel.models import (
    Admin, Announcement, BackupConfig, ClientOwnership, CYCLE_BOUNDARY_EVENT_TYPES, FAQ, OnlineChatScript,
    RenewalEvent, Server, ServiceObservedState, SubAppConfig, SystemConfig,
    UsageCounterState, UsageDaily,
)
from panel.routes.common import login_required
from panel.services import manual_setup, subscription_details, subscription_layout, subscription_ping
from panel.services import lifecycle as lifecycle_service
from panel.services import subscription_ended
from panel.services.reachability import public_notice
from panel.services.backup import _parse_int
from panel.services.billing import (
    _build_sub_page_packages, _build_subscription_package_recommendation, pricing_owner,
)
from panel.services.subscription import (
    DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_EN,
    DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_FA,
    SUBSCRIPTION_STATISTICS_ENABLED_KEY,
    SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY,
    SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY,
    build_panel_subscription_url,
    build_public_subscription_url,
    build_subscription_profile_title,
    build_subscription_configs,
    clone_subscription_config_with_name,
    ensure_subscription_identity,
    name_subscription_configs,
    fetch_subscription_last_connection,
    fetch_subscription_profile_metadata,
    render_fast_subscription,
    render_subscription_statistics_name,
)

bp = Blueprint('subscription_pages', __name__)


def _subscription_inbound_clients(inbound):
    settings = inbound.get('settings') or {}
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except (TypeError, ValueError):
            settings = {}
    if not isinstance(settings, dict):
        return []
    clients = settings.get('clients') or []
    return clients if isinstance(clients, list) else []


def _find_live_subscription_client(inbounds, sub_id):
    normalized_sub_id = str(sub_id or '').strip()
    for inbound in inbounds or []:
        for client in _subscription_inbound_clients(inbound):
            client_sub_id = str(client.get('subId') or '').strip()
            client_uuid = str(client.get('id') or '').strip()
            if normalized_sub_id and (
                normalized_sub_id == client_sub_id
                or (not client_sub_id and normalized_sub_id == client_uuid)
            ):
                return client, inbound
    return None, None


def _assigned_inbound_statuses(inbounds, sub_id):
    """Expose only inbounds containing the client identified by this subscription."""
    normalized_sub_id = str(sub_id or '').strip()
    result = []
    for inbound in inbounds or []:
        for client in _subscription_inbound_clients(inbound):
            client_sub_id = str(client.get('subId') or '').strip()
            client_uuid = str(client.get('id') or '').strip()
            if normalized_sub_id != client_sub_id and not (
                not client_sub_id and normalized_sub_id == client_uuid
            ):
                continue
            assigned_ids = client.get('inboundIds')
            if assigned_ids is None:
                assigned_ids = client.get('inbound_ids')
            if isinstance(assigned_ids, list):
                try:
                    if int(inbound.get('id')) not in {int(value) for value in assigned_ids}:
                        continue
                except (TypeError, ValueError):
                    continue
            enabled = bool(inbound.get('enable', True))
            result.append({
                'id': inbound.get('id'),
                'name': inbound.get('remark') or inbound.get('tag') or 'Inbound',
                'state': 'active' if enabled else 'disabled',
            })
            break
    return result


def _fetch_live_subscription_context(server, sub_id, *, browser_cache=False):
    """Read credentials from X-UI for every subscription request."""
    session_obj, login_error = get_xui_session(server)
    if login_error or not session_obj:
        return None, [], None, None, login_error or 'Panel authentication failed'

    def read_inbounds():
        return fetch_inbounds(session_obj, server.host, server.panel_type)

    inbounds, fetch_error, detected_type = (
        subscription_cache.browser_inbounds(server, read_inbounds) if browser_cache else read_inbounds()
    )
    if fetch_error:
        return session_obj, [], None, None, fetch_error

    persist_detected_panel_type(server, detected_type)
    target_client, target_inbound = _find_live_subscription_client(inbounds, sub_id)
    return session_obj, inbounds or [], target_client, target_inbound, None


@bp.route('/api/client/direct-link/<int:server_id>/<sub_id>')
@login_required
@limiter.limit("60 per minute")
def get_client_direct_link(server_id, sub_id):
    """
    Build direct config links from a fresh X-UI API read.

    The upstream subscription endpoint is deliberately not proxied because its
    payload can lag behind credential changes.
    """
    from app import app  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    server = db.session.get(Server, server_id)

    normalized_sub_id = str(sub_id).strip()

    # Basic hardening: keep the identifier path-safe (the upstream URL embeds it in the path)
    if any(c in normalized_sub_id for c in ('/', '\\', '?', '#', '@', ':')) or '..' in normalized_sub_id:
        return jsonify({"success": False, "error": "Invalid subscription ID"}), 400
    
    if not server:
        return jsonify({"success": False, "error": "Server not found"}), 404

    live_session, live_inbounds, target_client, target_inbound, live_error = (
        _fetch_live_subscription_context(server, normalized_sub_id)
    )
    if live_error:
        app.logger.warning(
            f"Direct subscription fetch failed for server {server_id}: {live_error}"
        )
        return jsonify({
            "success": False,
            "error": "Unable to load live subscription data",
        }), 502
    if not target_client or not target_inbound:
        return jsonify({"success": False, "error": "Subscription not found"}), 404

    resolved_client_uuid = str(target_client.get('id') or '').strip() or None
    resolved_client_email = str(target_client.get('email') or '').strip() or None
    
    # Check permission
    if user.role == 'reseller':
        ownership = None

        lookup_uuid = resolved_client_uuid or normalized_sub_id
        if lookup_uuid:
            ownership = ClientOwnership.query.filter_by(
                reseller_id=user.id,
                server_id=server_id,
                client_uuid=lookup_uuid
            ).first()

        if not ownership and resolved_client_email:
            ownership = ClientOwnership.query.filter(
                ClientOwnership.reseller_id == user.id,
                ClientOwnership.server_id == server_id,
                func.lower(ClientOwnership.client_email) == resolved_client_email.lower()
            ).first()

        if not ownership:
            return jsonify({"success": False, "error": "Access denied"}), 403
    
    # Uses only the cached settings metadata. No panel call is introduced here.
    sub_url = build_panel_subscription_url(server, normalized_sub_id)
    
    configs = build_subscription_configs(
        server,
        normalized_sub_id,
        target_client,
        target_inbound,
        live_session=live_session,
        live_inbounds=live_inbounds,
    )
    configs = ensure_subscription_identity(configs, resolved_client_email)
    return jsonify({
        "success": True,
        "configs": configs,
        "direct_link": configs[0] if configs else None,
        "sub_url": sub_url,
    })
def _history_cursor_encode(period: str, boundary_date) -> str:
    payload = json.dumps({'v': 1, 'p': period, 'd': boundary_date.isoformat()}, separators=(',', ':'))
    return base64.urlsafe_b64encode(payload.encode('utf-8')).decode('ascii').rstrip('=')


def _history_cursor_decode(raw: str | None, period: str):
    if not raw:
        return None
    try:
        padded = str(raw) + ('=' * (-len(str(raw)) % 4))
        payload = json.loads(base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
        if payload.get('v') != 1 or payload.get('p') != period:
            return None
        return datetime.strptime(str(payload.get('d') or ''), '%Y-%m-%d').date()
    except Exception:
        return None


def _subscription_rollup_history(server_id: int, sub_id: str, period: str,
                                 cursor: str | None = None, page_size: int = 10):
    from app import _USAGE_TEHRAN_OFFSET  # deferred: app-level helper, avoids circular import
    cursor_date = _history_cursor_decode(cursor, period)
    query = UsageDaily.query.filter_by(server_id=server_id, sub_id=sub_id)
    if cursor:
        if cursor_date is None:
            return jsonify({'success': False, 'error': 'Invalid history cursor'}), 400
        query = query.filter(UsageDaily.usage_date < cursor_date)

    # Daily pages need N+1 rows. Monthly pages read at most N+1 complete months
    # worth of compact daily rollups, still bounded and independent of history age.
    row_limit = (page_size + 1) if period == 'day' else ((page_size + 1) * 32)
    rows = (query.order_by(UsageDaily.usage_date.desc()).limit(row_limit).all())

    buckets = {}
    for row in rows:
        key = row.usage_date.strftime('%Y-%m') if period == 'month' else row.usage_date.isoformat()
        item = buckets.setdefault(key, {
            'delta_upload': 0, 'delta_download': 0, 'delta_total': 0,
            'remaining': None, 'volume_limit': None, 'date': row.usage_date,
        })
        item['delta_upload'] += int(row.upload_bytes or 0)
        item['delta_download'] += int(row.download_bytes or 0)
        item['delta_total'] += int(row.upload_bytes or 0) + int(row.download_bytes or 0)
        item['remaining'] = row.remaining_bytes
        item['volume_limit'] = row.volume_limit_bytes
        item['date'] = row.usage_date

    history = []
    for key, item in buckets.items():
        local_midnight = datetime.combine(item['date'], datetime.min.time())
        recorded_at = local_midnight - _USAGE_TEHRAN_OFFSET
        history.append({
            'period_key': key, 'recorded_at': recorded_at.isoformat() + 'Z',
            'delta_upload': item['delta_upload'], 'delta_download': item['delta_download'],
            'delta_total': item['delta_total'], 'remaining': item['remaining'],
            'volume_limit': item['volume_limit'], 'is_cumulative': False,
        })
    history.sort(key=lambda item: item['recorded_at'], reverse=True)
    has_more = len(history) > page_size
    history = history[:page_size]

    end_cursor = None
    if history:
        boundary = (datetime.strptime(history[-1]['period_key'], '%Y-%m').date().replace(day=1)
                    if period == 'month'
                    else datetime.strptime(history[-1]['period_key'], '%Y-%m-%d').date())
        end_cursor = _history_cursor_encode(period, boundary)

    events = (RenewalEvent.query.filter_by(server_id=server_id, sub_id=sub_id, verified=True)
              .order_by(RenewalEvent.renewed_at.desc(), RenewalEvent.id.desc()))
    # Use the usage cursor as the exclusive upper bound on older pages.
    # The first page also shows new events before the next usage sample arrives.
    if cursor_date is not None:
        upper = datetime.combine(cursor_date, datetime.min.time()) - _USAGE_TEHRAN_OFFSET
        events = events.filter(RenewalEvent.renewed_at < upper)
    if history and has_more:
        lower = datetime.combine(boundary, datetime.min.time()) - _USAGE_TEHRAN_OFFSET
        events = events.filter(RenewalEvent.renewed_at >= lower)
    renewals = events.filter(RenewalEvent.event_type.in_(CYCLE_BOUNDARY_EVENT_TYPES)).limit(30).all()
    corrections = events.filter_by(event_type='terms_correction').limit(30).all()
    renewal_rows, seen = [], set()
    for row in renewals:
        key = (row.renewed_at.replace(second=0, microsecond=0), row.volume_bytes, row.days,
               row.is_unlimited_volume, row.is_unlimited_time)
        if key in seen:
            continue
        seen.add(key)
        renewal_rows.append({
            'renewed_at': row.renewed_at.isoformat() + 'Z', 'volume_bytes': row.volume_bytes,
            'days': row.days, 'is_unlimited_volume': row.is_unlimited_volume,
            'is_unlimited_time': row.is_unlimited_time,
        })

    state = UsageCounterState.query.filter_by(server_id=server_id, sub_id=sub_id).first()
    return jsonify({
        'success': True, 'period': period, 'history': history, 'renewals': renewal_rows,
        'corrections': [{
            'changed_at': row.renewed_at.isoformat() + 'Z',
            'previous_volume_limit_bytes': row.previous_volume_limit_bytes,
            'new_volume_limit_bytes': row.new_volume_limit_bytes,
            'previous_expiry_ms': row.previous_expiry_ms,
            'new_expiry_ms': row.new_expiry_ms,
        } for row in corrections],
        'snapshot_count': len(rows),
        'page_info': {
            'has_more': has_more,
            'has_previous': bool(cursor),
            'end_cursor': end_cursor,
            'page_size': page_size,
        },
        'latest_remaining': state.remaining_bytes if state else None,
        'latest_volume_limit': state.volume_limit_bytes if state else None,
        'latest_recorded_at': (state.observed_at.isoformat() + 'Z') if state else None,
    })


@bp.route('/sub/history/<int:server_id>/<sub_id>')
def sub_usage_history(server_id, sub_id):
    """Return compact daily/monthly usage rollups and renewal events.

    Query params:
      period: day | month
      cursor: opaque cursor returned by page_info.end_cursor
      limit: page size (5..31, default 10)
    """
    normalized_sub_id = str(sub_id or '').strip()
    if not normalized_sub_id or any(c in normalized_sub_id for c in ('/', '\\', '?', '#', '@', ':')):
        return jsonify({'success': False, 'error': 'Invalid subscription ID'}), 400

    server = db.session.get(Server, server_id)
    if not server:
        return jsonify({'success': False, 'error': 'Server not found'}), 404

    period = (request.args.get('period') or 'day').strip().lower()
    if period not in ('day', 'month'):
        period = 'day'

    cursor = (request.args.get('cursor') or '').strip() or None
    page_size = _parse_int(request.args.get('limit'), 10, min_value=5, max_value=31)

    return _subscription_rollup_history(
        server_id, normalized_sub_id, period, cursor=cursor, page_size=page_size,
    )


def _subscription_statistics_settings():
    rows = SystemConfig.query.filter(SystemConfig.key.in_([
        SUBSCRIPTION_STATISTICS_ENABLED_KEY,
        SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY,
        SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY,
    ])).all()
    values = {row.key: row.value for row in rows}
    enabled_raw = values.get(SUBSCRIPTION_STATISTICS_ENABLED_KEY)
    enabled = (
        True if enabled_raw is None
        else str(enabled_raw).strip().lower() in {'1', 'true', 'yes', 'on'}
    )
    return {
        'enabled': enabled,
        'template_fa': (
            values.get(SUBSCRIPTION_STATISTICS_TEMPLATE_FA_KEY)
            or DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_FA
        ),
        'template_en': (
            values.get(SUBSCRIPTION_STATISTICS_TEMPLATE_EN_KEY)
            or DEFAULT_SUBSCRIPTION_STATISTICS_TEMPLATE_EN
        ),
    }


def _format_statistics_bytes(value):
    if value is None:
        return ''
    size = max(int(value or 0), 0)
    gb = size / (1024 ** 3)
    if gb >= 1024:
        return f"{gb / 1024:.2f}".rstrip('0').rstrip('.') + ' TB'
    return f"{gb:.2f}".rstrip('0').rstrip('.') + ' GB'


def _build_subscription_statistics_values(
    state, expiry_info, remaining_bytes, total_limit, total_used, client_email, lang,
):
    fa = str(lang or '').strip().lower() == 'fa'
    state_key = str((state or {}).get('key') or 'active')
    if state_key in {'expired', 'volume_ended', 'inactive'}:
        renewal = 'نیاز به تمدید' if fa else 'Renewal required'
    elif state_key in {'expiring_soon', 'volume_low'}:
        renewal = 'به‌زودی نیاز به تمدید' if fa else 'Renewal needed soon'
    else:
        renewal = 'نیاز به تمدید ندارد' if fa else 'No renewal needed'

    expiry_type_key = str((expiry_info or {}).get('type') or 'normal').lower()
    expiry_types = {
        'unlimited': ('نامحدود' if fa else 'Unlimited'),
        'start_after_use': ('بعد از اولین اتصال' if fa else 'After first connection'),
        'expired': ('منقضی شده' if fa else 'Expired'),
    }
    expiry_type = expiry_types.get(
        expiry_type_key, 'تاریخ ثابت' if fa else 'Fixed date',
    )
    raw_days = (expiry_info or {}).get('days')
    if expiry_type_key == 'today':
        # "0 روز" is what a same-day expiry used to produce here: the renewal is
        # still hours away, so the countdown sentence is the truth, not a rounded
        # day count.
        days = str((expiry_info or {}).get('text') or '').strip() or (
            'امروز' if fa else 'Today')
    elif isinstance(raw_days, (int, float)) and raw_days >= 0:
        days = f"{int(raw_days)} روز" if fa else f"{int(raw_days)} days"
    else:
        days = 'نامحدود' if fa else 'Unlimited'

    if total_limit and total_limit > 0:
        remaining_value = _format_statistics_bytes(remaining_bytes)
        volume = (
            f"{remaining_value} باقی‌مانده" if fa
            else f"{remaining_value} remaining"
        )
        total_volume = _format_statistics_bytes(total_limit)
    else:
        remaining_value = 'نامحدود' if fa else 'Unlimited'
        total_volume = remaining_value
        volume = 'حجم نامحدود' if fa else 'Unlimited data'

    return {
        'emoji': str((state or {}).get('emoji') or ''),
        'status': str((state or {}).get('label') or ('فعال' if fa else 'Active')),
        'renewal': renewal,
        'days': days,
        'volume': volume,
        'remaining_volume': remaining_value,
        'total_volume': total_volume,
        'used_volume': _format_statistics_bytes(total_used),
        'expiry': str((expiry_info or {}).get('text') or ''),
        'expiry_type': expiry_type,
        'email': str(client_email or ''),
    }


def _subscription_ended_notice(*, server_id, client_email, client, state_key,
                               expiry_ms, lang):
    """The "when did it run out" sentence for the public page, or None.

    The STATE is the live panel read; only the MOMENT comes from the observed-state
    ledger, and only when its quality can support it. A missing ledger row is not an
    error: an expired subscription still knows its own expiry timestamp.

    Never raises: a display line must not be able to break a customer's page.
    """
    if str(state_key or '') not in subscription_ended.ENDED_STATES:
        return None
    try:
        from app import format_app_datetime  # deferred: app-level helper
        row = None
        try:
            service_key = lifecycle_service.resolve_canonical_service_key(
                server_id, email=client_email, client=client)
            if service_key:
                row = ServiceObservedState.query.filter_by(
                    service_key=service_key).first()
        except Exception:
            row = None
        return subscription_ended.build_notice(
            state_key=state_key,
            # The ledger can be a poll behind the live read. Its state_entered_at is
            # only the moment THIS state began when both agree; otherwise it is the
            # moment some earlier state began (e.g. `active` after a renewal) and
            # must never be printed as "when your data ran out".
            ledger_state=getattr(row, 'last_state', None),
            state_entered_at=getattr(row, 'state_entered_at', None),
            quality=getattr(row, 'state_entered_at_quality', None),
            expiry_ms=expiry_ms,
            lang=lang,
            formatter=format_app_datetime,
        )
    except Exception:
        return None


def _spawn_subscription_refresh(server_id, sub_id, cache_key, variant):
    """Refresh one cached subscription off the request path, single-flight.

    The public request that noticed the stale entry is answered immediately; the
    panel read happens here, so an X-UI outage or latency can never block a VPN
    client, and a burst of stale hits still triggers exactly one refresh.
    """
    if not subscription_cache.enabled() or variant != 'fast':
        return False
    if not subscription_cache.begin(cache_key):
        return False

    def _work():
        from app import app  # deferred: app-level helper, avoids circular import
        from panel.models import Server as _Server
        try:
            # The request's Server instance belongs to the request session, so the
            # background pass loads its own inside this context.
            with app.app_context():
                try:
                    server = db.session.get(_Server, int(server_id))
                    if server is not None:
                        rendered = render_fast_subscription(server, sub_id)
                        if rendered:
                            subscription_cache.set(cache_key, rendered, variant=variant)
                finally:
                    db.session.remove()
        except Exception:
            pass
        finally:
            subscription_cache.end(cache_key)

    threading.Thread(target=_work, name='eve-subscription-refresh', daemon=True).start()
    return True


@bp.route('/s/<int:server_id>/<sub_id>/inbound-status')
@limiter.limit('60 per minute')
def subscription_inbound_status(server_id, sub_id):
    """Return the panel's latest enabled state for this subscriber's inbounds."""
    normalized_sub_id = str(sub_id or '').strip()
    if not normalized_sub_id or any(
        part in normalized_sub_id for part in ('/', '\\', '?', '#', '@', ':', '..')
    ):
        return jsonify({'error': 'Invalid subscription ID'}), 400
    server = db.session.get(Server, server_id)
    if server is None:
        return jsonify({'error': 'Subscription not found'}), 404
    _, inbounds, client, inbound, error = _fetch_live_subscription_context(
        server, normalized_sub_id, browser_cache=True
    )
    if error:
        response = jsonify({'error': 'Status is temporarily unavailable',
                            'notice': public_notice(server_id, _page_lang())})
        response.headers['Cache-Control'] = 'no-store'
        return response, 503
    if client is None:
        return jsonify({'error': 'Subscription not found'}), 404
    items = _assigned_inbound_statuses(inbounds, normalized_sub_id)
    ping_owners = subscription_ping.enabled_owners()
    show_ping = False
    if ping_owners:
        owner = pricing_owner(server.id, client.get('id'), client.get('email'), inbound_id=inbound.get('id'))
        show_ping = (owner or 0) in ping_owners
        if show_ping:
            subscription_ping.add_measurements(server, inbounds, items)
    response = jsonify({
        'checked_at': datetime.now(timezone.utc).isoformat(),
        'inbounds': items,
        'show_ping': show_ping,
        'notice': public_notice(server_id, _page_lang()),
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/s/<int:server_id>/<sub_id>')
def client_subscription(server_id, sub_id):
    from app import _compute_client_service_state, _get_dashboard_status_thresholds, _get_or_create_system_setting, app, format_bytes, format_remaining_days  # deferred: app-level helper, avoids circular import
    server = db.session.get(Server, server_id)
    if not server:
        return "Subscription not found", 404

    wants_html_view = str(request.args.get('view', '')).strip().lower() in ('1', 'true', 'yes')
    accept = (request.headers.get('Accept') or '').lower()
    accept_prefers_html = 'text/html' in accept or 'application/xhtml+xml' in accept
    browser_view = wants_html_view or (
        'mozilla' in request.user_agent.string.lower() and accept_prefers_html
    )

    # Normalize subscription identifier early
    normalized_sub_id = str(sub_id).strip()
    
    # SSRF/Path Traversal Protection: Ensure sub_id doesn't contain characters that could manipulate the URL
    if any(c in normalized_sub_id for c in ('/', '\\', '?', '#', '@', ':', '..')):
        app.logger.warning("Potential SSRF/Traversal attempt with sub_id: %s", normalized_sub_id)
        return "Invalid subscription ID", 400

    statistics_settings = _subscription_statistics_settings()

    # When statistics are disabled, v2rayNG can use the fast authoritative
    # config-only path. An enabled statistics entry needs live usage/expiry
    # values, so it intentionally continues through the full live read below.
    request_user_agent = (request.headers.get('User-Agent') or '').lower()
    fast_variant = 'v2rayng' in request_user_agent and not statistics_settings['enabled']

    # ── Response cache ────────────────────────────────────────────────────────
    # VPN clients poll subscriptions on their own schedule and many clients share
    # one subscription id; serving a short-TTL cached response keeps the panel out
    # of the request path. A burst of misses for the same key triggers one panel
    # read; the others reuse its result.
    cache_key = None
    cache_variant = 'fast' if fast_variant else 'full'
    if subscription_cache.enabled():
        cache_key = subscription_cache.make_key(
            server_id, normalized_sub_id,
            cache_variant + (':html' if wants_html_view else ''))
        # Read the stale copy first: get() removes an expired entry.
        stale_entry = subscription_cache.peek_stale(cache_key)
        cached = subscription_cache.get(cache_key)
        if cached is None:
            if subscription_cache.in_flight(cache_key):
                subscription_cache.wait_for_fill(cache_key)
                cached = subscription_cache.get(cache_key)
            if cached is None:
                subscription_cache.note_miss()
                # Stale-while-revalidate: a VPN client must never wait on X-UI. If a
                # previous body exists, answer with it and refresh off-request
                # (single-flight, so a burst still causes one panel read at most).
                if stale_entry is not None:
                    _spawn_subscription_refresh(server_id, normalized_sub_id,
                                                cache_key, cache_variant)
                    body, status, headers = stale_entry
                    return body, status, {**headers, 'X-Eve-Cache': 'stale'}
        if cached is not None:
            body, status, headers = cached
            return body, status, {**headers, 'X-Eve-Cache': 'hit'}
        if subscription_cache.begin(cache_key):
            @after_this_request
            def _store_subscription_response(response):
                try:
                    if response.status_code == 200:
                        subscription_cache.set(
                            cache_key,
                            (response.get_data(), response.status_code, dict(response.headers)),
                            variant=cache_variant)
                    response.headers['X-Eve-Cache'] = 'miss'
                finally:
                    subscription_cache.end(cache_key)
                return response

    if fast_variant:
        # One shared renderer for the request path and the background pre-warm; the
        # route hands over the session it just authenticated.
        fast_session, fast_login_error = get_xui_session(server)
        if not fast_login_error and fast_session:
            fast_response = render_fast_subscription(
                server, normalized_sub_id, session_obj=fast_session)
            if fast_response:
                return fast_response

    live_session, live_inbounds, target_client, target_inbound, live_error = (
        _fetch_live_subscription_context(server, normalized_sub_id, browser_cache=browser_view)
    )
    if live_error:
        app.logger.warning(
            f"Live subscription fetch failed for server {server_id}: {live_error}"
        )
        saved = subscription_details.last_page(server, normalized_sub_id) if browser_view and server.enabled else None
        if saved:
            client, page_lang = saved
            client['subscription_url'] = build_public_subscription_url(
                server.id, normalized_sub_id, request.url_root,
            ) or request.base_url
            client['configs'] = []
            return _private_subscription_page(
                client=client, apps=[], faqs=[], support={}, channels={}, announcements=[],
                active_online_chat_script=None, backup_configs=[], sub_packages=[], renewal_recommendation=None,
                page_lang=page_lang, server_id=server_id, sub_id=normalized_sub_id, inbound_statuses=[],
                sub_layout=subscription_layout.page_layout(subscription_layout.load_layout()), stale_page=True,
                reach_notice=public_notice(server_id, page_lang),
            )
        notice = public_notice(server_id, _page_lang()) if browser_view else None
        if notice:
            return notice['text'], 502, {'Content-Type': 'text/plain; charset=utf-8'}
        return "Unable to load live subscription", 502

    if not target_client or not target_inbound:
        subscription_details.forget_page(server, normalized_sub_id)
        return "Subscription not found", 404

    client_email = target_client.get('email') or f"user-{normalized_sub_id}"

    def _to_int_or_none(value):
        if value is None:
            return None
        if isinstance(value, bool):
            return int(value)
        try:
            return int(value)
        except Exception:
            try:
                return int(float(str(value).strip()))
            except Exception:
                return None

    up = _to_int_or_none(target_client.get('up'))
    down = _to_int_or_none(target_client.get('down'))

    if up is None or down is None:
        client_stats = target_inbound.get('clientStats') or []
        for stat in client_stats:
            if stat.get('email') == target_client.get('email'):
                up = _to_int_or_none(stat.get('up'))
                down = _to_int_or_none(stat.get('down'))
                break

    up = up or 0
    down = down or 0

    total_used = (up or 0) + (down or 0)
    try:
        total_limit = int(target_client.get('totalGB') or 0)
    except (TypeError, ValueError):
        total_limit = 0
    remaining = max(total_limit - total_used, 0) if total_limit > 0 else None
    percentage_used = round((total_used / total_limit) * 100, 2) if total_limit else 0

    page_lang = (_get_or_create_system_setting('subscription_page_lang', 'en') or 'en').strip().lower()
    if page_lang not in ('fa', 'en'):
        page_lang = 'en'

    expiry_raw_ms = target_client.get('expiryTime', 0)
    expiry_info = format_remaining_days(expiry_raw_ms, lang=page_lang)
    # Customer-facing page: Persian copy reads with Persian digits. The conversion is
    # applied HERE (not inside format_remaining_days) because operator screens render
    # the same helper and must keep the digits their tables already use.
    if page_lang == 'fa':
        expiry_info = dict(expiry_info)
        expiry_info['text'] = to_persian_digits(expiry_info.get('text'))

    try:
        expiry_ts_norm = int(expiry_raw_ms or 0)
    except Exception:
        expiry_ts_norm = 0

    subscription_state = _compute_client_service_state(
        enabled=bool(target_client.get('enable', True)),
        total_bytes=int(total_limit or 0),
        remaining_bytes=(None if remaining is None else int(remaining)),
        expiry_ts=expiry_ts_norm,
        expiry_info=expiry_info,
        thresholds=_get_dashboard_status_thresholds(),
        lang=page_lang,
    )

    # "Your data ran out at ..." — only from an evidenced ledger moment.
    ended_notice = _subscription_ended_notice(
        server_id=server.id,
        client_email=client_email,
        client=target_client,
        state_key=subscription_state.get('key'),
        expiry_ms=expiry_ts_norm,
        lang=page_lang,
    )
    ended_at_text = ''
    if ended_notice:
        ended_at_text = (to_persian_digits(ended_notice['text'])
                         if page_lang == 'fa' else ended_notice['text'])

    # Prepare fallback headers for client apps (used for both upstream-proxy and manual generation)
    expiry_time_ms = expiry_raw_ms or 0
    expiry_time_sec = int(expiry_time_ms / 1000) if expiry_time_ms and expiry_time_ms > 0 else 0
    
    # Fix: If expire is 0 (unlimited), set to far future to prevent v2rayNG from hanging/looping
    # v2rayNG interprets expire=0 incorrectly, causing subscription loading issues
    if expiry_time_sec == 0:
        expiry_time_sec = int(time.time()) + 315360000  # 10 years in the future
    
    user_info_header = f"upload={up}; download={down}; total={total_limit}; expire={expiry_time_sec}"
    profile_metadata = fetch_subscription_profile_metadata(
        server,
        session_obj=live_session,
    )
    _profile_title_raw = build_subscription_profile_title(
        profile_metadata.get('sub_title'),
        server.name,
    )
    _profile_title_b64 = base64.b64encode(_profile_title_raw.encode('utf-8')).decode('utf-8')
    fallback_headers = {
        'Subscription-Userinfo': user_info_header,
        'Profile-Update-Interval': profile_metadata.get('update_interval', '24'),
        'Content-Type': 'text/plain; charset=utf-8',
        'Profile-Title': f"base64:{_profile_title_b64}",
        'Cache-Control': 'private, no-store, no-cache, must-revalidate, max-age=0',
        'Pragma': 'no-cache',
    }

    # Prepare User-Agent check
    user_agent = (request.headers.get('User-Agent') or '').lower()
    # Comprehensive list of V2Ray/Xray client user-agents
    agent_tokens = [
        # --- Universal / Cross Platform ---
        'v2ray', 'xray', 'shadowsocks', 'clash', 'sing-box', 'tuic', 'hysteria',
        'hiddify', 'happ', 'karing',

        # --- iOS Clients ---
        'shadowrocket', 'streisand', 'v2box', 'kitsunebi', 'quantumult',
        'surge', 'loon', 'stash', 'fair', 'pepi', 'i2ray', 'foxray', 'potatso',
        'oneclick', 'v2rayu', 'spectre', 'shadowlink',

        # --- Android Clients ---
        'v2rayng', 'sagernet', 'nekobox', 'matsuri', 'bifrostv',
        'igniter', 'anxray', 'surfboard', 'v2raytun', 'mahsa', 'napsternetv', 'npv',
        'invizible', 'karimg',

        # --- Desktop (Windows, Mac, Linux) ---
        'nekoray', 'v2rayn', 'v2raya', 'qv2ray', 'mellow', 'flclash', 'furious',
        'clash-verge', 'clashverge', 'v2rayx', 'musedaq',
    ]
    wants_b64 = request.args.get('format', '').lower() == 'b64'
    # A request is browser-like only if it BOTH sends text/html in Accept AND has a browser UA.
    # Everything else (unknown UA, no Accept, Accept:*/*, known V2Ray UA) is treated as a client app.
    is_browser_like = accept_prefers_html and ('mozilla' in user_agent)
    is_client_app = (
        wants_b64 or
        any(token in user_agent for token in agent_tokens) or
        (accept and not accept_prefers_html) or
        not is_browser_like
    )

    # v2rayNG is more reliable when the subscription response is base64.
    # Some versions can appear to hang/spin when the server returns plain text.
    if 'v2rayng' in user_agent:
        wants_b64 = True

    configs = build_subscription_configs(
        server,
        normalized_sub_id,
        target_client,
        target_inbound,
        live_session=live_session,
        live_inbounds=live_inbounds,
    )
    configs = ensure_subscription_identity(configs, client_email)

    subscription_entries = [entry for entry in configs if entry]
    # The statistics entry exists only in the client-app payload. It clones a
    # real config belonging to this user, so an accidental selection still
    # connects. The HTML page's manual config list continues to use `configs`.
    if statistics_settings['enabled']:
        try:
            statistics_values = _build_subscription_statistics_values(
                subscription_state,
                expiry_info,
                remaining,
                total_limit,
                total_used,
                client_email,
                page_lang,
            )
            template = (
                statistics_settings['template_fa'] if page_lang == 'fa'
                else statistics_settings['template_en']
            )
            statistics_name = render_subscription_statistics_name(
                template, statistics_values,
            )
            statistics_line = clone_subscription_config_with_name(
                subscription_entries, statistics_name,
            )
            if statistics_line:
                subscription_entries.append(statistics_line)
        except Exception:
            app.logger.exception('connectable statistics config build failed')
    # Do NOT fall back to sub_url — returning a URL as a "config" causes
    # "Subscription does not contain valid configurations" in every V2Ray client.
    subscription_blob = '\n'.join(subscription_entries)
    encoded_blob = base64.b64encode(subscription_blob.encode('utf-8')).decode('utf-8')

    if is_client_app and not wants_html_view:
        headers = dict(fallback_headers)
        headers['Content-Type'] = 'text/plain; charset=utf-8'
        return encoded_blob, 200, headers

    last_connection = fetch_subscription_last_connection(
        server,
        client_email,
        session_obj=live_session,
    )

    client_payload = {
        "email": client_email,
        "last_ip": last_connection.get('ip', ''),
        "last_ip_operator": last_connection.get('operator', ''),
        "is_active": target_client.get('enable', True),
        "service_state": subscription_state.get('key', 'active'),
        "service_state_label": subscription_state.get('label', ('فعاله' if page_lang == 'fa' else 'Active')),
        "service_state_emoji": subscription_state.get('emoji', '✅'),
        "service_state_tag": subscription_state.get('tag', 'ok'),
        "total_used": format_bytes(total_used),
        "total_limit": format_bytes(total_limit) if total_limit > 0 else "Unlimited",
        "percentage_used": percentage_used,
        "expiry": expiry_info['text'],
        "expiry_days": expiry_info.get('days', 0),
        "expiry_type": expiry_info.get('type', 'normal'),
        # The live countdown works on absolute milliseconds, never on the rendered
        # sentence: the browser rebases both clocks once (see the page script) and
        # then recomputes from the difference every 30 s. `server_now_ms` is a
        # reference clock; `expiry_ms` is 0 for unlimited AND for a delayed start,
        # where a countdown would be meaningless and the static text is correct.
        "expiry_ms": int(expiry_ts_norm) if expiry_ts_norm and expiry_ts_norm > 0 else 0,
        "server_now_ms": int(time.time() * 1000),
        # When the subscription actually ran out, or '' when the ledger cannot prove
        # it (or the account is active again after a renewal).
        "ended_at_text": ended_at_text,
        "remaining": format_bytes(remaining) if remaining is not None else None,
        "subscription_url": build_public_subscription_url(
            server.id, normalized_sub_id, request.url_root,
        ) or request.base_url,
        "configs": configs,
        "server_name": server.name
    }
    client_payload['details_ticket'] = subscription_details.ticket_serializer(current_app.secret_key).dumps(
        [server.id, normalized_sub_id, client_email],
    )

    apps = SubAppConfig.query.filter_by(is_enabled=True).all()
    apps_payload = [app.to_dict() for app in apps]

    # Get FAQs
    faqs = FAQ.query.filter_by(is_enabled=True).all()
    faqs_payload = [faq.to_dict() for faq in faqs]
    
    # Get support info
    support_telegram = db.session.get(SystemConfig, 'support_telegram')
    support_whatsapp = db.session.get(SystemConfig, 'support_whatsapp')
    support_sms_cfg = db.session.get(SystemConfig, 'support_sms')

    # Get channel links
    channel_telegram = db.session.get(SystemConfig, 'channel_telegram')
    channel_whatsapp = db.session.get(SystemConfig, 'channel_whatsapp')

    def _normalize_url(raw: str, *, default_prefix: str | None = None) -> str:
        val = (raw or '').strip()
        if not val:
            return ''
        if val.startswith('@'):
            val = val[1:].strip()
        if val.startswith('http://') or val.startswith('https://'):
            return val
        if val.startswith('t.me/') or val.startswith('telegram.me/'):
            return f"https://{val}"
        if default_prefix:
            return f"{default_prefix}{val}"
        return f"https://{val}"
    
    support_info = {
        'telegram': support_telegram.value if support_telegram else '',
        'whatsapp': support_whatsapp.value if support_whatsapp else '',
        'sms': (support_sms_cfg.value if support_sms_cfg else '').strip() or '',
    }

    channels_info = {
        'telegram': _normalize_url(channel_telegram.value if channel_telegram else '', default_prefix='https://t.me/'),
        'whatsapp': _normalize_url(channel_whatsapp.value if channel_whatsapp else '')
    }

    # If this client is assigned to a reseller, use reseller-defined support/channels instead of global SystemConfig.
    sub_owner_reseller = None  # the account's reseller owner (if any), used for sub-page packages
    try:
        cu = (target_client.get('id') or '').strip() if isinstance(target_client, dict) else ''
        email_l = (client_email or '').strip().lower()
        reseller_id = pricing_owner(server.id, cu, email_l)
        reseller = db.session.get(Admin, reseller_id) if reseller_id else None
        if reseller and getattr(reseller, 'role', None) == 'reseller':
            sub_owner_reseller = reseller
            def _clean_telegram_username(v: str | None) -> str:
                val = (v or '').strip()
                if not val:
                    return ''
                if val.startswith('@'):
                    val = val[1:].strip()
                val = re.sub(r'^(https?://)?(t\.me/|telegram\.me/)', '', val, flags=re.IGNORECASE)
                val = val.strip('/').strip()
                val = re.sub(r'[^0-9a-zA-Z_]', '', val)
                return (val or '')[:100]

            def _clean_whatsapp_number(v: str | None) -> str:
                val = (v or '').strip()
                if not val:
                    return ''
                val = re.sub(r'^(https?://)?wa\.me/', '', val, flags=re.IGNORECASE)
                val = val.strip('/').strip()
                val = re.sub(r'[^0-9+]', '', val)
                return (val or '')[:64]

            support_info = {
                'telegram': _clean_telegram_username(getattr(reseller, 'support_telegram', None)),
                'whatsapp': _clean_whatsapp_number(getattr(reseller, 'support_whatsapp', None)),
                'sms': _clean_whatsapp_number(getattr(reseller, 'support_sms', None)),
            }

            channels_info = {
                'telegram': _normalize_url(getattr(reseller, 'channel_telegram', '') or '', default_prefix='https://t.me/'),
                'whatsapp': _normalize_url(getattr(reseller, 'channel_whatsapp', '') or ''),
            }
    except Exception:
        pass

    # Announcements (server+inbound scoped) for subscription page
    announcements_payload = []
    try:
        def _parse_int_or_none(val):
            if val is None:
                return None
            try:
                return int(val)
            except Exception:
                try:
                    return int(float(str(val).strip()))
                except Exception:
                    return None

        inbound_id = None
        try:
            inbound_id = _parse_int_or_none((target_inbound or {}).get('id'))
            if inbound_id is None:
                inbound_id = _parse_int_or_none((target_inbound or {}).get('inbound_id'))
        except Exception:
            inbound_id = None

        def _normalize_targets(raw_targets, *, fallback_all_servers: bool, fallback_server_ids: list[int]):
            if raw_targets is None:
                if fallback_all_servers:
                    return '*'
                return [{'server_id': int(sid), 'inbounds': '*'} for sid in (fallback_server_ids or [])]

            if raw_targets == '*':
                return '*'

            if isinstance(raw_targets, str):
                trimmed = raw_targets.strip()
                if not trimmed:
                    if fallback_all_servers:
                        return '*'
                    return [{'server_id': int(sid), 'inbounds': '*'} for sid in (fallback_server_ids or [])]
                if trimmed == '*':
                    return '*'
                try:
                    parsed = json.loads(trimmed)
                    return _normalize_targets(parsed, fallback_all_servers=fallback_all_servers, fallback_server_ids=fallback_server_ids)
                except Exception:
                    # Back-compat: comma-separated server ids
                    ids = []
                    for part in trimmed.split(','):
                        try:
                            ids.append(int(part.strip()))
                        except Exception:
                            continue
                    return [{'server_id': int(sid), 'inbounds': '*'} for sid in ids]

            entries = raw_targets if isinstance(raw_targets, list) else [raw_targets]
            merged: dict[int, str | set[int]] = {}
            for item in entries:
                server_id = None
                inbounds: str | list[int] = '*'

                if isinstance(item, (int, float)):
                    server_id = _parse_int_or_none(item)
                    inbounds = '*'
                elif isinstance(item, str):
                    if item.strip() == '*':
                        return '*'
                    server_id = _parse_int_or_none(item)
                    inbounds = '*'
                elif isinstance(item, dict):
                    server_id = _parse_int_or_none(item.get('server_id') or item.get('server') or item.get('id'))
                    raw_inb = item.get('inbounds')
                    if raw_inb == '*' or (isinstance(raw_inb, str) and raw_inb.strip() == '*') or raw_inb is None:
                        inbounds = '*'
                    elif isinstance(raw_inb, list):
                        inbounds = [v for v in (_parse_int_or_none(x) for x in raw_inb) if v is not None]
                    else:
                        one = _parse_int_or_none(raw_inb)
                        inbounds = [] if one is None else [one]

                if not server_id:
                    continue

                if server_id not in merged:
                    merged[server_id] = '*' if inbounds == '*' else set(inbounds)
                else:
                    if merged[server_id] == '*' or inbounds == '*':
                        merged[server_id] = '*'
                    else:
                        for v in inbounds:
                            merged[server_id].add(int(v))

            return [
                {
                    'server_id': sid,
                    'inbounds': '*' if inb == '*' else sorted(list(inb)),
                }
                for sid, inb in merged.items()
            ]

        def _announcement_allows(ann: Announcement, *, server_id: int, inbound_id: int | None) -> bool:
            try:
                rules = _normalize_targets(
                    ann.targets,
                    fallback_all_servers=bool(ann.all_servers),
                    fallback_server_ids=[s.id for s in (ann.servers or [])],
                )
                if rules == '*':
                    return True
                for rule in rules:
                    try:
                        if int(rule.get('server_id')) != int(server_id):
                            continue
                    except Exception:
                        continue

                    inb = rule.get('inbounds')
                    if inb == '*':
                        return True
                    if inbound_id is None:
                        return True
                    if isinstance(inb, list) and any(int(x) == int(inbound_id) for x in inb if x is not None):
                        return True
                return False
            except Exception:
                # Fail closed (do not show announcement) on malformed targeting
                return False

        now_utc = datetime.utcnow()
        q = Announcement.query.filter(
            Announcement.channel == 'subscription',
            Announcement.start_at <= now_utc,
            Announcement.end_at >= now_utc,
        )
        q = q.order_by(Announcement.created_at.desc())
        active = q.all()
        announcements_payload = [
            a.to_dict() for a in active
            if _announcement_allows(a, server_id=server.id, inbound_id=inbound_id)
            and not (getattr(a, 'hide_from_resellers', False) and sub_owner_reseller is not None)
        ]
    except Exception:
        announcements_payload = []

    # Active Online Chat snippet for subscription page
    active_online_chat_script = ''
    try:
        active_chat = OnlineChatScript.query.filter_by(is_active=True).order_by(OnlineChatScript.id.desc()).first()
        if active_chat and active_chat.script_code:
            nonce = getattr(g, 'csp_nonce', '') or ''
            snippet = (active_chat.script_code or '').strip()
            if nonce and snippet:
                snippet = re.sub(r'<script(?![^>]*\bnonce=)', f'<script nonce="{nonce}"', snippet, flags=re.IGNORECASE)
            active_online_chat_script = snippet
            if active_online_chat_script:
                g.allow_external_chat_widget = True
    except Exception:
        active_online_chat_script = ''

    backup_configs_payload = []
    try:
        from sqlalchemy import or_ as _or
        _bcs = BackupConfig.query.filter(
            BackupConfig.is_enabled == True,
            _or(BackupConfig.server_id == server.id, BackupConfig.server_id == None)
        ).order_by(BackupConfig.sort_order, BackupConfig.id).all()
        backup_configs_payload = [bc.to_dict() for bc in _bcs]
    except Exception:
        backup_configs_payload = []

    # Renewal packages to show on the sub page, based on the account owner.
    sub_packages_payload = _build_sub_page_packages(sub_owner_reseller, server_id=server.id)
    renewal_recommendation = _build_subscription_package_recommendation(
        server.id,
        normalized_sub_id,
        sub_packages_payload,
        terminal=subscription_state.get('tag') in ('expired', 'ended'),
        live_usage={
            'total_bytes': total_used,
            'volume_limit_bytes': total_limit,
            'expiry_ts_ms': expiry_ts_norm,
            'observed_at': datetime.utcnow(),
        },
    )
    if renewal_recommendation:
        recommended_id = renewal_recommendation.get('package_id')
        comfort_id = renewal_recommendation.get('comfort_package_id')
        for package in sub_packages_payload:
            package['is_personalized'] = package.get('id') == recommended_id
            package['is_comfort'] = bool(comfort_id and package.get('id') == comfort_id)

    subscription_details.remember_page(server, normalized_sub_id, client_payload, page_lang)
    inbound_statuses = _assigned_inbound_statuses(live_inbounds, normalized_sub_id)
    assigned_ids = {item['id'] for item in inbound_statuses}
    manual_configs = name_subscription_configs(
        configs, [item for item in live_inbounds or [] if item.get('id') in assigned_ids], client_email)
    return _private_subscription_page(
        client=client_payload,
        apps=apps_payload,
        faqs=faqs_payload,
        support=support_info,
        channels=channels_info,
        announcements=announcements_payload,
        active_online_chat_script=active_online_chat_script,
        backup_configs=backup_configs_payload,
        sub_packages=sub_packages_payload,
        renewal_recommendation=renewal_recommendation,
        page_lang=page_lang,
        server_id=server_id,
        sub_id=normalized_sub_id,
        inbound_statuses=inbound_statuses,
        manual_configs=manual_configs,
        inbound_checked_at=datetime.now(timezone.utc).isoformat(),
        sub_layout=subscription_layout.page_layout(subscription_layout.load_layout()),
        reach_notice=public_notice(server_id, page_lang),
    )


def _page_lang():
    from app import _get_or_create_system_setting  # deferred: app-level helper, avoids circular import
    try:
        lang = (_get_or_create_system_setting('subscription_page_lang', 'en') or 'en').strip().lower()
    except Exception:  # an optional notice must never break the status answer
        db.session.rollback()
        return 'en'
    return lang if lang in ('fa', 'en') else 'en'


def _private_subscription_page(**context):
    _resp = make_response(render_template(
        'subscription.html', manual_setup=manual_setup.page_content(context['page_lang']), **context))
    _resp.headers['Cache-Control'] = (
        'private, no-store, no-cache, must-revalidate, max-age=0')
    _resp.headers['Pragma'] = 'no-cache'
    _resp.headers['Expires'] = '0'
    return _resp


@bp.route('/sub/details')
@limiter.limit('30 per minute')
def subscription_live_details():
    ticket = request.headers.get('X-Eve-Subscription', '')
    if not ticket or len(ticket) > 2048:
        return jsonify(error='Subscription unavailable'), 404
    try:
        server_id, sub_id, email = subscription_details.ticket_serializer(current_app.secret_key).loads(
            ticket, max_age=6 * 60 * 60,
        )
    except (BadData, ValueError, TypeError):
        return jsonify(error='Subscription unavailable'), 404
    kind = 'history' if request.args.get('kind') == 'history' else 'summary'
    data = subscription_details.read_or_schedule(
        current_app._get_current_object(), server_id, sub_id, email, kind,
        refresh=kind == 'summary' and request.args.get('refresh') == '1',
    )
    response = jsonify(data)
    response.status_code = 202 if data.get('pending') else 200
    response.headers['Cache-Control'] = 'private, no-store'
    return response
