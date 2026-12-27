"""Client management API routes (extracted from app.py)."""
import base64
import copy
import io
import json
import math
import re
import secrets
import string
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import qrcode
import requests
from flask import Blueprint, abort, g, jsonify, request, session
from sqlalchemy import func, or_

from panel.adapters import xui as xui_adapter
from panel.extensions import db, limiter
from panel.models import (
    Admin, BankCard, ClientOperation, ClientOwnership, NotificationTemplate, Package, RenewTemplate,
    Server, ServiceOwnership, Transaction, VolumeRulePreset,
)
from panel.routes.common import admin_is_superadmin, login_required, permission_required
from panel.security import outbound_tls_verify, panel_tls_verify
from panel.services import client_operations as client_operations_state
from panel.services.billing import (
    creation_reseller_id, package_allowed_in_panel, pricing_owner, pricing_quote,
    pricing_quote_revision, renewal_pricing_owner,
)
from panel.services.client_mutation_queue import (
    activity_pending_jobs, cancel_queued_job, enqueue_dashboard_mutation, foreign_operations, job_status,
    pending_jobs, recent_finished_account_jobs,
)
from panel.services.client_operations import (
    begin_client_operation, complete_client_operation, fail_client_operation,
    install_client_operation_response_guard, load_client_operation,
    mark_client_operation_applied, mark_client_operation_activation_pending,
    operation_context, operation_expected, operation_response,
    prepare_client_operation_expected,
)
from panel.services.client_reversal import reverse_client_operation, serialize_account_mutation
from panel.services.client_state import verified_state_from_panel
from panel.services import lifecycle as lifecycle_service
from panel.services import panel_capabilities, renew_activation, renew_finalization
from panel.services import renew_notifications
from panel.services.usage_intelligence import record_verified_renewal
from panel.services.payment_duplicate import (
    duplicate_check_enabled, normalized_sender_code, recent_sender_card_matches,
)

bp = Blueprint('clients', __name__)

# A visible progress dialog polls every 1.5 s; the general 500/hour budget is too low.
RENEW_PROGRESS_POLL_LIMIT = '6000 per hour; 40000 per day'

@bp.get('/api/client-jobs')
@login_required
@permission_required('clients.write')
def client_jobs():
    return jsonify(jobs=pending_jobs(session['admin_id'])), 200, {'Cache-Control': 'no-store'}


@bp.get('/api/client-jobs/<job_id>')
@limiter.limit(RENEW_PROGRESS_POLL_LIMIT)
@login_required
@permission_required('clients.write')
def client_job(job_id):
    return jsonify(job_status(session['admin_id'], job_id)), 200, {'Cache-Control': 'no-store'}


@bp.post('/api/client-jobs/<job_id>/cancel')
@login_required
@permission_required('clients.write')
def cancel_client_job(job_id):
    if not cancel_queued_job(session['admin_id'], job_id):
        return jsonify(success=False, code='client_job_already_started'), 409
    return jsonify(success=True, state='cancelled')


@bp.post('/api/client-operations/<operation_key>/revoke')
@limiter.limit('20 per minute')
@login_required
@permission_required('clients.write')
def revoke_account_operation(operation_key):
    if operation_key.startswith(('telegram-renew:', 'telegram-purchase:')):
        abort(404)
    actor = db.session.get(Admin, session['admin_id'])
    operation = ClientOperation.query.filter(
        ClientOperation.idempotency_key == operation_key, ClientOperation.admin_id == actor.id,
        ClientOperation.created_at >= actor.created_at,
    ).first_or_404()
    success, error = reverse_client_operation(operation, actor)
    return jsonify(success=success, error=error), 200 if success else 409


def _pricing_payer(actor, reseller_id):
    if reseller_id is None:
        return actor if actor.role == 'reseller' else None
    reseller = db.session.get(Admin, reseller_id)
    if not reseller or reseller.role != 'reseller' or not reseller.enabled:
        raise ValueError('The service reseller is unavailable')
    return reseller


def _support_pricing_owner(actor, detected_owner):
    from flask import g
    if actor.role == 'support':
        profile = getattr(g, 'support_profile', None)
        if not profile or profile.owner_id != detected_owner:
            raise PermissionError('Account is outside the support operator scope')
    return detected_owner


def _operation_pricing(actor, payer, server_id, action, *, package=None, volume=0, days=0,
                       unlimited=False, free=False, order_quote=None):
    if order_quote is not None:
        if (not package or order_quote.get('package_id') != package.id
                or order_quote.get('reseller_id') != (payer.id if payer else None)
                or order_quote.get('server_id') != server_id):
            raise ValueError('Order pricing no longer matches the service or reseller')
        if free:
            return dict(order_quote, amount=0, quota_mib=0)
        return order_quote
    if package and not package_allowed_in_panel(package, actor, payer.id if payer else None, action):
        raise ValueError('Package is unavailable for this operation')
    return pricing_quote(payer, package=package, volume_gb=volume, days=days,
                         server_id=server_id, unlimited=unlimited, free=free)


@bp.route('/api/payments/check-sender-card', methods=['GET'])
@login_required
@permission_required('clients.write')
@limiter.limit('60 per minute')
def check_sender_card_payment():
    """Warn about declarations using the same sender reference and destination."""
    from panel.routes.bank_cards import _bank_card_accessible_to

    if not duplicate_check_enabled():
        return jsonify({'success': False, 'error': 'Check disabled'}), 404
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 401
    card_id = request.args.get('card_id', type=int)
    sender_card = (request.args.get('sender_card') or '').strip()
    client_email = (request.args.get('client_email') or '').strip()
    if not card_id or len(sender_card) > 512 or len(client_email) > 255 or not normalized_sender_code(sender_card):
        return jsonify({'success': False, 'error': 'Destination card and sender code required (max 512 characters)'}), 400
    card = db.session.get(BankCard, card_id)
    if not card or not card.is_active or not _bank_card_accessible_to(card, user):
        return jsonify({'success': False, 'error': 'Card unavailable'}), 404
    admin_id = None if admin_is_superadmin(user) else user.id
    matches = recent_sender_card_matches(card_id, sender_card, admin_id=admin_id,
                                         exclude_client_email=client_email)
    return jsonify({
        'success': True,
        'matches': [
            {
                'user': item['user'],
                'amount': item['amount'],
                'created_at': item['created_at'].replace(tzinfo=timezone.utc).isoformat(),
            }
            for item in matches
        ],
    })

# Sources the renew endpoint may declare for the business event it records. The
# default is the explicit operator/API renewal; an automation may pass its own.
_RENEWAL_SOURCES = ('explicit_renew', 'admin_reset', 'telegram_renew', 'api_mutation')


def _note_restoration(server, email: str, event_type: str, operation_id=None) -> None:
    """Advance the lifecycle generation after a non-renewal restoration.

    Used by the traffic-reset-with-new-cap, the superadmin edit and the bulk
    repair actions: each of them can make an existing depletion reminder false,
    and each of them has no verified read-back, so the consequence is logged
    rather than raised -- a lifecycle bookkeeping problem must never fail the
    operator's change."""
    try:
        lifecycle_service.note_service_lifecycle_change(
            server_id=getattr(server, 'id', server),
            client_uuid=lifecycle_service.cached_client_uuid(getattr(server, 'id', server), email),
            client_email=email,
            event_type=event_type,
            operation_id=operation_id,
        )
    except Exception:
        try:
            from app import app  # deferred: Flask instance lives in app.py
            app.logger.exception(
                "[lifecycle] %s note failed (server=%s)", event_type,
                getattr(server, 'id', server),
            )
        except Exception:
            pass


def _read_activation_layers(*, email, expected, caps, server=None, session_obj=None,
                            inbounds=None, fetch_inbounds_fn=None,
                            read_global=None, read_traffic=None, node_pending=None,
                            write_may_be_partial=False, auth_degraded=False,
                            fallback_client=None, before=None, mutation_evidence=None):
    """Read every activation layer the panel exposes and classify them.

    Read-only. Each layer is read from its own authoritative source, and no layer
    is allowed to overwrite another:

    * **global** - ``GET /clients/get/{email}``, which also carries the panel's own
      ``inboundIds`` (the membership list);
    * **memberships** - the client row inside EVERY attached inbound, from a
      fresh inbound read, plus the inbound the renewal was requested for;
    * **traffic** - ``GET /clients/traffic/{email}`` when the capability is proven.

    The readers are injectable so the layer semantics can be tested without a
    panel (and so the caller can reuse a read it already made). ``fallback_client``
    is the aggregate inbound row the caller already holds: it is used for the CONFIG
    fields when the client-level read is unavailable (a legacy panel, or a v3 panel
    whose client route failed), which must not silently turn into "not applied".
    """
    from panel.adapters import xui as xui_adapter

    read_global = read_global or (
        lambda: xui_adapter.v3_get_client_details(server, session_obj, email))
    read_traffic = read_traffic or (
        lambda: xui_adapter.v3_client_traffic(server, session_obj, email))

    details = {}
    try:
        details = read_global() or {}
    except Exception as exc:
        details = {'ok': False, 'error': str(exc)}
    client = details.get('client') if details.get('ok') else None
    inbound_ids = list(details.get('inbound_ids') or [])
    if client is None and isinstance(fallback_client, dict):
        # The client-level read is unavailable: the aggregate row is the only
        # evidence of the config layer. Using it is honest; inventing an empty
        # global layer would report a delivered renewal as NOT_APPLIED.
        client = fallback_client

    if inbounds is None and fetch_inbounds_fn is not None:
        try:
            inbounds, _err, _dt = fetch_inbounds_fn()
        except Exception:
            inbounds = []
    memberships = renew_activation.membership_map(
        inbounds or [], email,
        inbound_ids=(inbound_ids or None))

    traffic = None
    if caps is not None and getattr(caps, 'client_traffic', False):
        try:
            traffic = read_traffic()
        except Exception as exc:
            traffic = {'available': False, 'reason': str(exc)}

    layers = renew_activation.analyze_activation(
        expected=expected, global_client=client, inbound_ids=inbound_ids,
        memberships=memberships, traffic=traffic, node_pending=node_pending,
        write_may_be_partial=write_may_be_partial, auth_degraded=auth_degraded)
    layers.read_error = details.get('error')
    read = {'source_endpoint': ('/panel/api/clients/get/{email}' if details.get('ok')
                               else 'inbounds/list'),
            'timestamp_ms': int(time.time() * 1000),
            'status': ('failed' if caps is not None and getattr(caps, 'first_class', False)
                       and not details.get('ok') else 'ok' if client is not None else 'failed'),
            'error': details.get('error')}
    raw = details.get('raw') or {}
    obj = raw.get('obj') if isinstance(raw.get('obj'), dict) else raw
    fresh_pending = obj.get('nodePending', (client or {}).get('nodePending'))
    if isinstance(fresh_pending, bool):
        layers.node_pending = fresh_pending
    read['layers'] = {
        'global': {'source_endpoint': read['source_endpoint'], 'status': read['status']},
        'memberships': {'source_endpoint': 'inbounds/list', 'status': 'ok' if inbounds is not None else 'failed'},
        'traffic': {'source_endpoint': '/panel/api/clients/traffic/{email}',
                    'status': 'ok' if layers.traffic_available else 'unavailable'},
    }
    layers = renew_activation.classify_layers(
        layers, expected=expected, auth_degraded=auth_degraded,
        before=before, mutation=mutation_evidence, read=read)
    return layers


def _activation_trace_fields(*, trace_id, strategy, caps, mutation, layers,
                             operation_id=None, repair_attempts=None) -> dict:
    """The structured, non-secret fields one renewal trace must carry.

    Never includes a UUID credential, a password, a subId, a subscription URL or an
    API token: only identities EVE already stores as plain keys (server id, email),
    capability facts, per-inbound ids and booleans.
    """
    caps_view = caps.as_dict() if caps is not None else {}
    return {
        'trace_id': trace_id,
        'operation_id': operation_id,
        'detected_version': caps_view.get('version'),
        'compat_profile': caps_view.get('profile'),
        'strategy': getattr(strategy, 'value', strategy),
        'capabilities': caps_view,
        'mutation_endpoint': None,
        'mutation_http_status': None,
        'panel_success': (mutation.panel_success if mutation is not None else None),
        'node_pending': (mutation.node_pending if mutation is not None else None),
        'node_results': list(getattr(mutation, 'node_results', [])),
        # A trace must survive a path where the layers were never measured (the client
        # was not found, or the read failed): "not measured" is None, never a guess.
        'config_applied': getattr(layers, 'config_applied', None),
        'global_enable': getattr(layers, 'global_enable', None),
        'membership_count': len(getattr(layers, 'expected_inbound_ids', []) or []),
        'disabled_membership_ids': list(getattr(layers, 'disabled_inbound_ids', []) or []),
        'missing_membership_ids': list(getattr(layers, 'missing_inbound_ids', []) or []),
        'traffic_enable': getattr(layers, 'traffic_enable', None),
        'runtime_sync_state': getattr(layers, 'runtime_sync_state', None),
        'repair_attempt': repair_attempts,
        'final_state': getattr(layers, 'final_state', None),
        'panel_skipped': list(mutation.skipped) if mutation is not None else [],
    }


def _observed_int(observed, key, fallback):
    """A read-back counter or limit; missing/None is unknown, never 0."""
    value = observed.get(key)
    return fallback if value is None else int(value)


def _renewal_source_from_payload(data) -> str:
    """Which path performed this renewal, as the business-event vocabulary spells it."""
    requested = ''
    try:
        requested = str((data or {}).get('source') or '').strip().lower()
    except Exception:
        requested = ''
    return requested if requested in _RENEWAL_SOURCES else 'explicit_renew'


def _timestamp_age_seconds(stamp):
    """Age of one naive-UTC ISO timestamp, or None when it cannot be told."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return max(0.0, (datetime.utcnow() - parsed).total_seconds())


def _cached_telemetry_age_seconds(row, fallback_stamp=None):
    """Age of a cached client row's traffic view, or None when it cannot be told.

    A renewal derives the new cap and the "previous" figures in its ledger entry from
    the pre-mutation traffic state, so the age of that state is a correctness input,
    not a performance detail. The row's own per-layer stamp
    (``panel/jobs/refresh.py: _stamp_snapshot_rows``) is the precise answer; the
    snapshot's ``last_update`` is the conservative bound when the row predates those
    stamps, because a row can never be newer than the snapshot it was published in.
    A missing or unparseable stamp on both reports None, which the caller reads as
    "unknown", not as "old".
    """
    if isinstance(row, dict):
        age = _timestamp_age_seconds(
            row.get('telemetry_updated_at') or row.get('config_updated_at'))
        if age is not None:
            return age
    return _timestamp_age_seconds(fallback_stamp)


def _cached_baseline_is_fresh(row, max_age: float, fallback_stamp=None) -> bool:
    """Whether a cached row may stand in for the panel as a renewal baseline.

    Only a KNOWN age is a reason to refuse the cache. A row with no usable stamp is
    accepted, because the cache is then the only state anybody has and reading the
    panel first would buy nothing; what this bound exists for is the row that says, by
    its own stamp, that it is too old to be the pre-mutation state.
    """
    age = _cached_telemetry_age_seconds(row, fallback_stamp)
    if max_age <= 0 or age is None:
        return True
    return age <= max_age


@bp.route('/api/clients/search')
@login_required
@permission_required('clients.read')
@limiter.limit("60 per minute")
def global_client_search():
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_SERVER_DATA, get_accessible_servers, get_reseller_access_maps,
        is_inbound_accessible,
    )
    user = db.session.get(Admin, session['admin_id'])
    query = (request.args.get('email') or '').strip().lower()
    if not query:
        return jsonify({"success": False, "error": "Query parameter 'email' is required"}), 400

    try:
        limit = int(request.args.get('limit', 500))
    except ValueError:
        limit = 500
    limit = max(1, min(limit, 5000))

    # --- اصلاح حرفه‌ای: جستجو در کش (RAM) به جای درخواست مجدد ---
    
    # اگر کش خالی است (برنامه تازه اجرا شده)، پیام مناسب بدهد
    if not GLOBAL_SERVER_DATA.get('inbounds'):
        return jsonify({"success": True, "results": [], "errors": ["System is starting up, please wait..."]})

    matches = []
    
    # دریافت دسترسی‌های کاربر برای فیلتر کردن نتایج
    accessible_servers = get_accessible_servers(user)
    accessible_server_ids = {s.id for s in accessible_servers}
    
    # تنظیمات دسترسی ریسلر
    allowed_map = '*'
    assignments = {}
    if user.role == 'reseller':
        allowed_map, assignments = get_reseller_access_maps(user)

    # جستجو در داده‌های موجود در رم
    for inbound in GLOBAL_SERVER_DATA['inbounds']:
        sid = inbound.get('server_id')
        iid = inbound.get('id')

        # 1. بررسی دسترسی به سرور
        if sid not in accessible_server_ids:
            continue

        # 2. بررسی دسترسی به اینباند (مخصوص ریسلرها)
        if user.role == 'reseller':
            if not is_inbound_accessible(sid, iid, allowed_map, assignments):
                continue

        # 3. جستجو در کلاینت‌های این اینباند
        clients = inbound.get('clients', [])
        for client in clients:
            c_email = (client.get('email') or '').lower()
            c_comment = (client.get('comment') or '').lower()
            if query not in c_email and query not in c_comment:
                continue
            # کلاینت پیدا شد
            matches.append({
                "server_id": sid,
                "server_name": inbound.get('server_name'),
                "panel_type": next((s.panel_type for s in accessible_servers if s.id == sid), 'auto'),
                "inbound_id": iid,
                "inbound": {
                    "id": iid,
                    "remark": inbound.get('remark', ''),
                    "port": inbound.get('port', ''),
                    "protocol": inbound.get('protocol', ''),
                    "enable": inbound.get('enable', False)
                },
                "client": client
            })

            if len(matches) >= limit:
                break
        
        if len(matches) >= limit:
            break

    return jsonify({"success": True, "results": matches, "errors": []})


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/toggle', methods=['POST'])
@login_required
@permission_required('clients.write')
def toggle_client(server_id, inbound_id):
    from app import _toggle_client_core  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 401

    server = Server.query.get_or_404(server_id)

    try:
        data = request.get_json() or {}
        email = data.get('email')
        enable = data.get('enable', True)
        if not email:
            return jsonify({"success": False, "error": "Email required"}), 400
    except Exception:
        return jsonify({"success": False, "error": "Invalid JSON"}), 400

    ok, error_message, status_code = _toggle_client_core(user, server, inbound_id, email, enable)
    if ok:
        response = {"success": True}
        if user.role == 'reseller':
            response["remaining_credit"] = user.credit
        return jsonify(response)
    return jsonify({"success": False, "error": error_message}), status_code


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/reset', methods=['POST'])
@login_required
@permission_required('clients.write')
def reset_client_traffic(server_id, inbound_id):
    from app import (  # deferred: app-level helper, avoids circular import
        CLIENT_RESET_FALLBACKS, CLIENT_UPDATE_FALLBACKS, _has_client_access, _json_field,
        _push_full_inbound, _reseller_can_create_free, app, build_panel_url,
        collect_endpoint_templates, fetch_inbounds, find_client,
        get_xui_session, log_transaction, patch_cached_client, server_is_v3,
        v3_reset_client, v3_update_client,
    )
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 401
    
    server = Server.query.get_or_404(server_id)
    
    try:
        data = request.get_json() or {}
    except:
        return jsonify({"success": False, "error": "Invalid JSON"}), 400

    email = data.get('email')
    if not email:
        return jsonify({"success": False, "error": "Email required"}), 400
    try:
        volume_gb = int(data.get('volume_gb', 0) or 0)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid volume value"}), 400
    if volume_gb < 0:
        volume_gb = 0
    
    is_free = bool(data.get('is_free', False))
    if is_free and not _reseller_can_create_free(user):
        return jsonify({"success": False, "error": "Free creation is not permitted for your account"}), 403
    if user.role == 'reseller':
        if not _has_client_access(user, server_id, email, inbound_id=inbound_id):
            return jsonify({"success": False, "error": "Access denied"}), 403
        if not is_free and volume_gb <= 0:
            return jsonify({"success": False, "error": "Billable volume required"}), 400
    try:
        payer = _pricing_payer(user, pricing_owner(
            server_id, lifecycle_service.cached_client_uuid(server_id, email, inbound_id), email,
            inbound_id=inbound_id))
        quote = pricing_quote(payer, volume_gb=volume_gb, server_id=server_id,
                              free=is_free or not volume_gb, include_duration=False)
    except ValueError as exc:
        return jsonify(success=False, error=str(exc)), 400
    charge_amount = quote['amount']

    def record_reset_charge():
        if not (charge_amount or quote['quota_mib']):
            return None
        return log_transaction(
            (payer or user).id, -charge_amount if payer else charge_amount, 'reset_traffic', 'Reset traffic',
            server_id=server.id, sender_card=data.get('sender_card') or '', card_id=data.get('card_id'),
            category='usage' if payer else 'income', client_email=email, volume_gb=volume_gb,
        )

    operation_key = (
        request.headers.get('Idempotency-Key')
        or data.get('operation_id')
        or f"legacy-reset:{user.id}:{secrets.token_urlsafe(24)}"
    )
    operation_payload = dict(data)
    operation_payload.pop('operation_id', None)
    client_operation, disposition, operation_data = begin_client_operation(
        idempotency_key=operation_key, action='reset_traffic', admin=user,
        server_id=server_id, inbound_id=inbound_id, client_email=email,
        amount=charge_amount, payload=operation_payload, quote=quote,
    )
    if disposition == 'replay':
        operation_data.setdefault('idempotent_replay', True)
        return jsonify(operation_data)
    if disposition != 'new':
        status = 402 if disposition == 'insufficient_credit' else 409
        return jsonify({
            'success': False,
            'code': 'operation_in_progress' if disposition == 'in_progress' else 'operation_rejected',
            'error': operation_data.get('error') or 'Reset operation rejected',
        }), status
    install_client_operation_response_guard(client_operation)

    session_obj, error = get_xui_session(server)
    if error: return jsonify({"success": False, "error": error}), 400

    def _apply_volume_cap_after_reset(target_client):
        """After a successful traffic reset, set totalGB if caller specified a volume cap."""
        if volume_gb <= 0:
            return
        target_client['totalGB'] = volume_gb * 1024 * 1024 * 1024
        try:
            if server_is_v3(server):
                v3_update_client(server, session_obj, email, target_client)
            elif 'id' not in target_client:
                # Shadowsocks: need full inbound update
                _ibs_r, _fe_r, _ = fetch_inbounds(session_obj, server.host, server.panel_type)
                _full_ib_r = None
                if not _fe_r:
                    for _ib_r in (_ibs_r or []):
                        if _ib_r.get('id') == inbound_id:
                            _full_ib_r = _ib_r
                            break
                if _full_ib_r:
                    _fs_r = _json_field(_full_ib_r.get('settings'), {})
                    _fs_r['clients'] = [
                        target_client if c.get('email') == email else c
                        for c in _fs_r.get('clients', [])
                    ]
                    _push_full_inbound(server, session_obj, _full_ib_r, _fs_r)
            else:
                client_id = target_client.get('id', target_client.get('password', email))
                up = {'id': inbound_id, 'settings': json.dumps({'clients': [target_client]})}
                rpl = {'id': inbound_id, 'inbound_id': inbound_id, 'inboundId': inbound_id,
                       'clientId': client_id, 'client_id': client_id, 'email': email}
                for tpl in collect_endpoint_templates(server.panel_type, 'client_update', CLIENT_UPDATE_FALLBACKS):
                    url2 = build_panel_url(server.host, tpl, rpl)
                    if not url2:
                        continue
                    r2 = session_obj.post(url2, json=up, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
                    if r2.status_code == 200:
                        break
        except Exception as exc:
            app.logger.warning("apply_volume_cap_after_reset failed for %s: %s", email, exc)

    try:
        # v3: reset the first-class client by email (legacy resetClientTraffic is 404).
        if server_is_v3(server):
            ok, _vr, verr = v3_reset_client(server, session_obj, email)
            if not ok:
                return jsonify({"success": False, "error": f"v3 reset failed: {verr}"}), 502

            if volume_gb > 0:
                inbounds_r, _, _ = fetch_inbounds(session_obj, server.host, server.panel_type)
                target_r, _ = find_client(inbounds_r, inbound_id, email)
                if target_r:
                    _apply_volume_cap_after_reset(target_r)

            mark_client_operation_applied(client_operation, {
                'up': 0, 'down': 0,
                'totalGB': volume_gb * 1024 * 1024 * 1024 if volume_gb > 0 else None,
            })

            transaction_record = record_reset_charge()
            patch_cached_client(server.id, email, up=0, down=0,
                                total_gb_bytes=(volume_gb * 1024 * 1024 * 1024 if volume_gb > 0 else None))
            if volume_gb > 0:
                # A reset that also RAISES the cap restores quota, so an existing
                # 'volume ended' reminder is now false. A bare counter reset grants
                # nothing and must NOT suppress a legitimate alert.
                _note_restoration(server, email, 'volume_reset', operation_key)
            response = {"success": True}
            if user.role == 'reseller':
                response["remaining_credit"] = user.credit
            complete_client_operation(client_operation, response, transaction_record)
            return jsonify(response)

        templates = collect_endpoint_templates(server.panel_type, 'client_reset_traffic', CLIENT_RESET_FALLBACKS)
        replacements = {
            'id': inbound_id,
            'inbound_id': inbound_id,
            'inboundId': inbound_id,
            'email': email
        }

        errors = []
        for template in templates:
            full_url = build_panel_url(server.host, template, replacements)
            if not full_url:
                continue
            requires_path_email = (':email' in template) or ('{email}' in template)
            payload = None if requires_path_email else {"email": email}
            try:
                if payload is None:
                    resp = session_obj.post(full_url, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
                else:
                    resp = session_obj.post(full_url, json=payload, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
            except Exception as exc:
                errors.append(f"{template}: {exc}")
                continue

            if resp.status_code == 200:
                try:
                    resp_json = resp.json()
                    if isinstance(resp_json, dict) and resp_json.get('success') is False:
                        errors.append(f"{template}: success false")
                        continue
                except ValueError:
                    pass

                if volume_gb > 0:
                    inbounds_r, _, _ = fetch_inbounds(session_obj, server.host, server.panel_type)
                    target_r, _ = find_client(inbounds_r, inbound_id, email)
                    if target_r:
                        _apply_volume_cap_after_reset(target_r)

                mark_client_operation_applied(client_operation, {
                    'up': 0, 'down': 0,
                    'totalGB': volume_gb * 1024 * 1024 * 1024 if volume_gb > 0 else None,
                })

                transaction_record = record_reset_charge()

                patch_cached_client(server.id, email, up=0, down=0,
                                    total_gb_bytes=(volume_gb * 1024 * 1024 * 1024 if volume_gb > 0 else None))
                if volume_gb > 0:
                    # Same rule as the v3 branch: only a reset that also raises the
                    # cap restores quota.
                    _note_restoration(server, email, 'volume_reset', operation_key)
                response = {"success": True}
                if user.role == 'reseller':
                    response["remaining_credit"] = user.credit
                complete_client_operation(client_operation, response, transaction_record)
                return jsonify(response)

            errors.append(f"{template}: {resp.status_code}")
            if resp.status_code != 404:
                break

        app.logger.warning("Reset traffic failed for %s: %s", email, '; '.join(errors))
        return jsonify({"success": False, "error": "Reset endpoint returned error"}), 400
    except Exception as e:
        app.logger.error("Reset error: %s", e)
        return jsonify({"success": False, "error": str(e)}), 400


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/<email>/edit', methods=['POST'])
@login_required
@permission_required('clients.write')
@enqueue_dashboard_mutation('edit')
@serialize_account_mutation
def edit_client(server_id, inbound_id, email):
    from app import (  # deferred: app-level helper, avoids circular import
        CLIENT_UPDATE_FALLBACKS, GLOBAL_REFRESH_LOCK, GLOBAL_SERVER_DATA, _get_panel_ui_lang,
        _has_client_access, _json_field, _push_full_inbound, _v3_sanitize_email, app,
        build_panel_url, collect_endpoint_templates, fetch_inbounds, find_client,
        get_xui_session, patch_cached_client, persist_detected_panel_type, server_is_v3,
        v3_update_client,
    )
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 401
    
    server = Server.query.get_or_404(server_id)
    
    # Check ownership for resellers
    if user.role == 'reseller':
        if not _has_client_access(user, server_id, email, inbound_id=inbound_id):
            return jsonify({"success": False, "error": "Access denied"}), 403
    
    try:
        data = request.get_json() or {}
        new_email = data.get('new_email', '').strip()
        new_total_gb = data.get('totalGB')
        new_expiry_time = data.get('expiryTime')
        new_comment = data.get('comment')
        sms_opt_out = data.get('sms_opt_out')
        if sms_opt_out is not None and (type(sms_opt_out) is not bool or (user.role != 'superadmin' and not user.is_superadmin)):
            return jsonify({"success": False, "error": "Invalid SMS preference"}), 403
    except:
        return jsonify({"success": False, "error": "Invalid data"}), 400

    if not new_email:
        return jsonify({"success": False, "error": "New email is required"}), 400
        
    session_obj, error = get_xui_session(server)
    if error:
        return jsonify({"success": False, "error": error}), 400

    # One capability answer for the whole route (the same planner the renewal path
    # uses): an edit is a mutation too, and a boolean cannot tell "route absent"
    # from "credential rejected".
    edit_caps, edit_caps_reason = panel_capabilities.capabilities_for(server, session_obj)
    edit_is_v3 = (edit_caps.client_api_family
                  == panel_capabilities.CLIENT_API_FIRST_CLASS)
    editing_terms = user.is_superadmin and (
        new_total_gb is not None or new_expiry_time is not None)

    try:
        # The dashboard cache already carries the panel's raw client object. For
        # the common v3 field-edit case (no rename), reuse it and avoid a full,
        # slow inbounds read before the actual update. Renames still fetch the
        # authoritative server list so duplicate-email validation stays strict.
        inbounds = None
        target_client = None
        fetched_inbound_row_edit = None
        if (not getattr(g, 'client_mutation_job', False) and edit_is_v3 and new_email == email
                and _v3_sanitize_email(email) == email):
            try:
                with GLOBAL_REFRESH_LOCK:
                    for ib in (GLOBAL_SERVER_DATA.get('inbounds') or []):
                        if (int(ib.get('server_id', -1)) != int(server_id)
                                or int(ib.get('id', -1)) != int(inbound_id)):
                            continue
                        for cached_client in (ib.get('clients') or []):
                            if ((cached_client.get('email') or '').strip().lower()
                                    == (email or '').strip().lower()):
                                raw = cached_client.get('raw_client')
                                if isinstance(raw, dict):
                                    target_client = copy.deepcopy(raw)
                                    break
                        if target_client:
                            break
            except Exception:
                target_client = None

        if not target_client:
            read_options = {'force_fresh': True} if editing_terms or getattr(g, 'client_mutation_job', False) else {}
            inbounds, fetch_err, detected_type = fetch_inbounds(session_obj, server.host, server.panel_type, **read_options)
            if fetch_err:
                return jsonify({"success": False, "error": "Failed to fetch inbounds"}), 400
            persist_detected_panel_type(server, detected_type)
            target_client, fetched_inbound_row_edit = find_client(inbounds, inbound_id, email)

        if not target_client and server_is_v3(server):
            # Spaced-name client: panel stores it space-free → retry sanitized.
            _ce = _v3_sanitize_email(email)
            if _ce and _ce != email:
                target_client, fetched_inbound_row_edit = find_client(inbounds, inbound_id, _ce)
                if target_client:
                    email = _ce
        if not target_client:
            return jsonify({"success": False, "error": "Client not found"}), 404

        # v3.4+ rejects any client email containing a space (validateClientEmail),
        # so the edit/rename silently fails. Force the new email space-free first,
        # then apply the rest of the edit — "fix the name, then do whatever".
        if edit_is_v3:
            _clean_new = _v3_sanitize_email(new_email)
            if _clean_new:
                new_email = _clean_new

        # Check for duplicate email on the same server (excluding current client)
        if new_email != email:
            for ib in (inbounds or []):
                settings = _json_field(ib.get('settings'), {})
                clients = settings.get('clients', [])
                for c in clients:
                    if c.get('email') == new_email:
                        return jsonify({"success": False, "error": f"Client with email '{new_email}' already exists on this server."}), 400

        # The dashboard cache can predate an edit. Use a fresh client record for
        # the before-values and preserve current terms the operator did not edit.
        before_terms = dict(target_client)
        authoritative_terms = None
        if edit_is_v3 and _v3_sanitize_email(email) == email:
            read_ok, before_terms = xui_adapter.read_authoritative_client_settings(
                server, session_obj, email)
            if not read_ok:
                return jsonify(success=False, error='Could not read current client settings'), 502
            authoritative_terms = before_terms
            for field in ('totalGB', 'expiryTime'):
                if field in before_terms:
                    target_client[field] = before_terms[field]

        # Extract ID before modification to ensure we target the correct client
        client_id = target_client.get('id', target_client.get('password', email))

        # Update email
        target_client['email'] = new_email

        # Comment can be edited by anyone
        previous_comment = target_client.get('comment')
        if sms_opt_out is not None:
            current_comment = previous_comment or ''
            cleaned = re.sub(r'\s*#\s*nosms(?![\w-])', '', current_comment, flags=re.IGNORECASE).strip()
            new_comment = (cleaned + ' #nosms').strip() if sms_opt_out else cleaned
        if new_comment is not None:
            target_client['comment'] = new_comment

        # Only superadmin can edit volume and expiry
        edited_terms = {}
        if user.is_superadmin:
            if new_total_gb is not None:
                try:
                    edited_terms['totalGB'] = int(float(new_total_gb) * 1024 ** 3)
                except (ValueError, TypeError, OverflowError):
                    pass
            if new_expiry_time is not None:
                try:
                    edited_terms['expiryTime'] = int(new_expiry_time)
                except (ValueError, TypeError, OverflowError):
                    pass
        target_client.update(edited_terms)
        changed_terms = {field for field, value in edited_terms.items()
                         if before_terms.get(field) != value}

        # v3: use first-class client endpoint (legacy updateClient is 404 on v3).
        # The response is parsed, not discarded: obj.nodePending means the panel
        # committed the edit while its node has not synchronised yet, which the
        # operator should see instead of a bare "saved".
        if edit_is_v3:
            _edit_mutation = xui_adapter.v3_update_client_result(
                server, session_obj, email, target_client,
                preserved_client=authoritative_terms)
            ok_v3 = _edit_mutation.ok
            verr = _edit_mutation.error
            if not ok_v3:
                detail = verr or 'panel rejected update'
                app.logger.warning("v3 edit client failed for %s: %s", email, detail)
                prefix = 'پنل خطا برگرداند' if _get_panel_ui_lang() == 'fa' else 'The panel returned an error'
                return jsonify({"success": False, "error": f"{prefix}: {detail}"}), 502
            success = True
        elif 'id' not in target_client:
            # Shadowsocks clients have no UUID — use full inbound update.
            _full_ib_edit = fetched_inbound_row_edit
            if _full_ib_edit is None:
                return jsonify({"success": False, "error": "shadowsocks: could not get full inbound for update"}), 400
            _full_settings_edit = _json_field(_full_ib_edit.get('settings'), {})
            _full_settings_edit['clients'] = [
                target_client if c.get('email') == email else c
                for c in _full_settings_edit.get('clients', [])
            ]
            _ok_push_edit, _push_err_edit = _push_full_inbound(server, session_obj, _full_ib_edit, _full_settings_edit)
            if not _ok_push_edit:
                detail = _push_err_edit or 'shadowsocks inbound update failed'
                app.logger.warning("Edit client failed for %s: %s", email, detail)
                prefix = 'آپدیت ناموفق بود' if _get_panel_ui_lang() == 'fa' else 'Update failed'
                return jsonify({"success": False, "error": f"{prefix} — {detail}"}), 400
            success = True
        else:
            update_payload = {
                "id": inbound_id,
                "settings": json.dumps({"clients": [target_client]})
            }

            replacements = {
                'id': inbound_id,
                'inbound_id': inbound_id,
                'inboundId': inbound_id,
                'clientId': client_id,
                'client_id': client_id,
                'email': email
            }

            templates = collect_endpoint_templates(server.panel_type, 'client_update', CLIENT_UPDATE_FALLBACKS)
            errors = []
            success = False

            for template in templates:
                full_url = build_panel_url(server.host, template, replacements)
                if not full_url:
                    continue
                try:
                    resp = session_obj.post(full_url, json=update_payload, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
                except Exception as exc:
                    errors.append(f"{template}: {exc}")
                    continue

                if resp.status_code == 200:
                    try:
                        resp_json = resp.json()
                        if isinstance(resp_json, dict) and resp_json.get('success') is False:
                            panel_msg = resp_json.get('msg') or resp_json.get('message') or 'success=false'
                            errors.append(f"{template}: {panel_msg}")
                            continue
                    except ValueError:
                        pass

                    success = True
                    break

                errors.append(f"{template}: HTTP {resp.status_code}")

            if not success:
                detail = '; '.join(errors) or 'no endpoint succeeded'
                app.logger.warning("Edit client failed for %s: %s", email, detail)
                prefix = 'آپدیت ناموفق بود' if _get_panel_ui_lang() == 'fa' else 'Update failed'
                return jsonify({"success": False, "error": f"{prefix} — {detail}"}), 400

        if success:
            if new_comment is not None:
                from panel.services.machine_events import record_opt_out
                if record_opt_out(server_id, target_client.get('id'), previous_comment, new_comment):
                    db.session.commit()
            # Update ownership if exists
            email_l = (email or '').strip().lower()
            ownerships = ClientOwnership.query.filter(
                ClientOwnership.server_id == server_id,
                or_(
                    ClientOwnership.client_uuid == str(client_id),
                    func.lower(ClientOwnership.client_email) == email_l,
                )
            ).all()
            for own in ownerships:
                own.client_email = new_email
                if (not (own.client_uuid or '').strip()) and str(client_id):
                    own.client_uuid = str(client_id)
            if changed_terms:
                from panel.services.usage_intelligence.events import record_terms_correction

                if edit_is_v3:
                    _, after_terms = xui_adapter.read_authoritative_client_settings(
                        server, session_obj, new_email)
                else:
                    fresh, read_error, _ = fetch_inbounds(
                        session_obj, server.host, server.panel_type, force_fresh=True)
                    after_terms, _ = find_client(fresh, inbound_id, new_email) if not read_error else (None, None)
                if after_terms:
                    record_terms_correction(
                        server_id=server_id, client_uuid=target_client.get('id'),
                        before=before_terms, after=after_terms, fields=changed_terms,
                    )
                else:
                    app.logger.warning('Could not confirm subscription correction on server %s', server_id)
            db.session.commit()

            # Write-through cache: reflect the edit instantly (no panel re-fetch).
            cache_sync = False
            try:
                cache_sync = patch_cached_client(
                    server_id, email, client_uuid=str(client_id) if client_id else None,
                    new_email=(new_email if new_email != email else None),
                    comment=(new_comment if new_comment is not None else None),
                    total_gb_bytes=edited_terms.get('totalGB'), expiry_ts=edited_terms.get('expiryTime'))
            except Exception:
                app.logger.warning(
                    "Edit cache sync failed (server_id=%s, email=%s)",
                    server_id, email, exc_info=True,
                )

            # A terms edit can change whether a depletion reminder is current.
            # Skip untargeted or unchanged terms to preserve the generation.
            if changed_terms:
                _note_restoration(
                    server, email,
                    'extension' if 'expiryTime' in changed_terms else 'volume_reset',
                )

            return jsonify({"success": True, "cache_sync": bool(cache_sync)})

    except Exception as e:
        app.logger.error("Edit client error: %s", e)
        return jsonify({"success": False, "error": str(e)}), 400


@bp.route('/api/client/<int:server_id>/<email>/inbounds', methods=['POST'])
@login_required
@permission_required('clients.write')
def set_client_inbounds(server_id, email):
    """Change which inbounds a v3 client is assigned to (add/replace/remove)."""
    from app import (  # deferred: app-level helper, avoids circular import
        _reconcile_client_inbounds,
    )
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 401

    server = Server.query.get_or_404(server_id)

    data = request.get_json(silent=True) or {}
    mode = (data.get('mode') or 'set').lower()
    inbound_ids = data.get('inbound_ids') or []
    client_uuid = (data.get('client_uuid') or '').strip()

    ok, err, status, info = _reconcile_client_inbounds(
        user, server, email, client_uuid, inbound_ids, mode)
    if ok:
        return jsonify({"success": True, "info": info or {}})
    code = status if (isinstance(status, int) and status >= 400) else 400
    return jsonify({"success": False, "error": err or "Failed"}), code


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/<email>/delete', methods=['POST'])
@login_required
@permission_required('clients.write')
@serialize_account_mutation
def delete_client(server_id, inbound_id, email):
    from app import _delete_client_core, app  # deferred: app-level helper, avoids circular import
    try:
        user = db.session.get(Admin, session['admin_id'])
        if not user:
            return jsonify({"success": False, "error": "User not found"}), 401

        server = Server.query.get_or_404(server_id)

        ok, error_message, status_code = _delete_client_core(user, server, inbound_id, email)
        if ok:
            return jsonify({"success": True})
        return jsonify({"success": False, "error": error_message}), status_code
    except Exception as exc:
        app.logger.error("Unhandled delete_client error: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": f"Server error: {exc}"}), 500


@bp.route('/api/volume-rule-presets', methods=['GET'])
@login_required
def list_volume_rule_presets():
    """Return volume-filter presets visible to the current user (own + global)."""
    user = db.session.get(Admin, session['admin_id'])
    q = VolumeRulePreset.query
    if user and user.role == 'reseller':
        q = q.filter((VolumeRulePreset.owner_id == user.id) | (VolumeRulePreset.owner_id == None))  # noqa: E711
    presets = q.order_by(VolumeRulePreset.created_at.desc()).all()
    return jsonify({'success': True, 'presets': [p.to_dict() for p in presets]})


@bp.route('/api/volume-rule-presets', methods=['POST'])
@login_required
def save_volume_rule_preset():
    """Create or overwrite (by same name + owner) a volume-filter preset."""
    user = db.session.get(Admin, session['admin_id'])
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    rules = data.get('rules')
    if not name:
        return jsonify({'success': False, 'error': 'Name is required'}), 400
    if not isinstance(rules, list) or not rules:
        return jsonify({'success': False, 'error': 'At least one rule is required'}), 400

    rules_json = json.dumps(rules, ensure_ascii=False)
    # Overwrite an existing preset with the same name for this owner
    existing = VolumeRulePreset.query.filter_by(name=name, owner_id=user.id).first()
    if existing:
        existing.rules = rules_json
        preset = existing
    else:
        preset = VolumeRulePreset(name=name, rules=rules_json, owner_id=user.id)
        db.session.add(preset)
    db.session.commit()
    return jsonify({'success': True, 'preset': preset.to_dict()})


@bp.route('/api/volume-rule-presets/<int:preset_id>', methods=['DELETE'])
@login_required
def delete_volume_rule_preset(preset_id):
    user = db.session.get(Admin, session['admin_id'])
    preset = db.session.get(VolumeRulePreset, preset_id)
    if not preset:
        return jsonify({'success': False, 'error': 'Preset not found'}), 404
    # Only the owner (or superadmin) can delete
    if preset.owner_id != user.id and not admin_is_superadmin(user):
        return jsonify({'success': False, 'error': 'Access denied'}), 403
    db.session.delete(preset)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/client/bulk', methods=['POST'])
@login_required
@permission_required('clients.write')
def bulk_client_action():
    from app import (  # deferred: app-level helper, avoids circular import
        BULK_JOBS, BULK_JOBS_CLIENTS, BULK_JOBS_LOCK, _load_bulk_jobs_locked, _parse_bool,
        _prune_bulk_jobs_locked, _run_bulk_job, _save_bulk_jobs_locked, _summarize_bulk_job,
        _utc_iso_now,
    )
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 401

    try:
        payload = request.get_json() or {}
    except Exception:
        return jsonify({"success": False, "error": "Invalid JSON"}), 400

    wait_for_completion = _parse_bool(request.args.get('wait')) or _parse_bool(payload.get('wait'))

    action = payload.get('action')
    clients = payload.get('clients')
    data = payload.get('data') or {}
    conditions = payload.get('conditions') or {}

    allowed_actions = {'enable', 'disable', 'delete', 'assign_owner', 'unassign_owner', 'add_days', 'add_volume', 'volume_policy', 'volume_multiplier', 'set_start_after_use', 'set_inbounds'}
    if action not in allowed_actions:
        return jsonify({"success": False, "error": "Invalid action"}), 400
    if not isinstance(clients, list) or len(clients) == 0:
        return jsonify({"success": False, "error": "Clients list required"}), 400

    if action == 'set_inbounds':
        if not isinstance(data, dict):
            return jsonify({"success": False, "error": "Invalid data"}), 400
        _mode = str(data.get('inbound_mode') or 'set').strip().lower()
        if _mode not in ('set', 'add', 'remove'):
            return jsonify({"success": False, "error": "inbound_mode must be set, add or remove"}), 400
        if not isinstance(data.get('inbound_ids'), list) or len(data.get('inbound_ids') or []) == 0:
            return jsonify({"success": False, "error": "inbound_ids required"}), 400

    reseller_id = None
    if action in ('assign_owner', 'unassign_owner'):
        if user.role == 'reseller':
            return jsonify({"success": False, "error": "Access denied"}), 403

    if action in ('add_days', 'add_volume', 'volume_policy', 'volume_multiplier'):
        # Basic payload validation here; deep validation happens in the worker.
        if not isinstance(data, dict):
            return jsonify({"success": False, "error": "Invalid data"}), 400
        if action == 'add_days':
            if 'days_delta' not in data:
                return jsonify({"success": False, "error": "days_delta required"}), 400
        if action == 'add_volume':
            if 'volume_gb_delta' not in data:
                return jsonify({"success": False, "error": "volume_gb_delta required"}), 400
        if action == 'volume_policy':
            if not isinstance(data.get('volume_rules'), list) or len(data.get('volume_rules') or []) == 0:
                return jsonify({"success": False, "error": "volume_rules required"}), 400
        if action == 'volume_multiplier':
            try:
                factor = float(data.get('factor', 0) or 0)
            except (TypeError, ValueError):
                factor = 0
            if factor <= 0:
                return jsonify({"success": False, "error": "factor must be > 0"}), 400
            mode = str(data.get('mode') or 'set_remaining').strip().lower()
            if mode not in ('set_remaining', 'reset_and_set'):
                return jsonify({"success": False, "error": "mode must be set_remaining or reset_and_set"}), 400
            # Optional skip_min_gb / skip_max_gb — must be non-negative if provided
            for _skk in ('skip_min_gb', 'skip_max_gb'):
                _skv = data.get(_skk)
                if _skv is not None:
                    try:
                        _skf = float(_skv)
                    except (TypeError, ValueError):
                        return jsonify({"success": False, "error": f"{_skk} must be a number"}), 400
                    if _skf < 0:
                        return jsonify({"success": False, "error": f"{_skk} must be >= 0"}), 400

    if conditions is not None and not isinstance(conditions, dict):
        return jsonify({"success": False, "error": "Invalid conditions"}), 400

    if action == 'assign_owner':
        reseller_id = data.get('reseller_id')
        try:
            reseller_id = int(reseller_id)
        except (TypeError, ValueError):
            reseller_id = None
        if not reseller_id:
            return jsonify({"success": False, "error": "reseller_id required"}), 400
        reseller = db.session.get(Admin, reseller_id)
        if not reseller or reseller.role != 'reseller':
            return jsonify({"success": False, "error": "Invalid reseller"}), 400

    # Enqueue as an async job so the UI can show progress.
    # The (potentially huge) client list is kept in memory only — never written
    # to the shared JSON file — so disk writes stay tiny and fast at any scale.
    job_id = secrets.token_hex(8)
    job = {
        'id': job_id,
        'state': 'queued',
        'action': action,
        'data': data,
        'conditions': conditions,
        'user_id': user.id,
        'created_at': _utc_iso_now(),
        'created_at_ts': time.time(),
        'started_at': None,
        'finished_at': None,
        'progress': {
            'total': len(clients),
            'processed': 0,
            'success': 0,
            'failed': 0,
            'skipped': 0,
        },
        'errors': [],
        'report_rows': [],
        'report_rules': data.get('volume_rules') if action == 'volume_policy' else None,
        'error': None,
    }
    with BULK_JOBS_LOCK:
        _load_bulk_jobs_locked()
        BULK_JOBS[job_id] = job
        BULK_JOBS_CLIENTS[job_id] = clients
        _save_bulk_jobs_locked()
        _prune_bulk_jobs_locked()

    if wait_for_completion:
        _run_bulk_job(job_id)
        with BULK_JOBS_LOCK:
            _load_bulk_jobs_locked()
            done_job = BULK_JOBS.get(job_id)
            summary = _summarize_bulk_job(done_job) if done_job else None
        return jsonify({'success': True, 'job_id': job_id, 'done': True, 'job': summary})

    t = threading.Thread(target=_run_bulk_job, args=(job_id,), daemon=True)
    t.start()
    return jsonify({'success': True, 'job_id': job_id})


@bp.route('/api/client/bulk/job/<job_id>', methods=['GET'])
@login_required
@limiter.exempt
def bulk_client_job(job_id):
    from app import (  # deferred: app-level helper, avoids circular import
        BULK_JOBS, BULK_JOBS_LOCK, _load_bulk_jobs_locked, _summarize_bulk_job,
    )
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 401

    with BULK_JOBS_LOCK:
        _load_bulk_jobs_locked()
        job = BULK_JOBS.get(job_id)
        if not job:
            return jsonify({'success': False, 'error': 'Job not found'}), 404

        # Simple access control: only the job owner or superadmin can view
        try:
            if int(job.get('user_id') or 0) != int(user.id) and not admin_is_superadmin(user):
                return jsonify({'success': False, 'error': 'Access denied'}), 403
        except Exception:
            if not admin_is_superadmin(user):
                return jsonify({'success': False, 'error': 'Access denied'}), 403

        resp = jsonify({'success': True, 'job': _summarize_bulk_job(job)})
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        resp.headers['Pragma'] = 'no-cache'
        return resp


@bp.route('/api/client/<email>/last-renewal', methods=['GET'])
@login_required
@permission_required('clients.read')
def client_last_renewal(email):
    """Return the most recent renewal transaction(s) for a client email so the
    operator can avoid charging the same account twice."""
    from app import format_jalali  # deferred: app-level helper, avoids circular import
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    email_l = (email or '').strip()
    if not email_l:
        return jsonify({'success': True, 'renewals': []})

    # Match space-insensitively: v3 renames spaced emails on the panel, so old
    # transactions may be stored under the spaced email while the modal now
    # queries with the clean one (or vice versa). Normalize both sides.
    email_norm = email_l.replace(' ', '').lower()

    q = Transaction.query.filter(
        func.replace(func.lower(Transaction.client_email), ' ', '') == email_norm,
        Transaction.type == 'renew',
    )
    # Resellers only see their own transactions
    if user.role == 'reseller':
        q = q.filter(Transaction.admin_id == user.id)

    rows = q.order_by(Transaction.created_at.desc()).limit(3).all()

    renewals = []
    now = datetime.utcnow()
    for t in rows:
        created = t.created_at
        days_ago = None
        hours_ago = None
        if created:
            delta = now - created
            days_ago = delta.days
            hours_ago = int(delta.total_seconds() // 3600)
        card_label = ''
        try:
            if t.card:
                card_label = t.card.label or t.card.masked_card() or ''
        except Exception:
            card_label = ''
        renewals.append({
            'id': t.id,
            'amount': t.amount,
            'date_jalali': format_jalali(created) if created else None,
            'date_iso': created.isoformat() if created else None,
            'days_ago': days_ago,
            'hours_ago': hours_ago,
            'sender_card': t.sender_card or '',
            'dest_card': card_label,
            'description': t.description or '',
            'admin_username': (t.admin.username if getattr(t, 'admin', None) else ''),
        })

    # Gift history: gift renewals carry the Royalty marker in their description.
    # (gifts are conventionally given once, so the operator should be warned.)
    last_gift = None
    gift_count = 0
    try:
        gq = Transaction.query.filter(
            func.replace(func.lower(Transaction.client_email), ' ', '') == email_norm,
            or_(
                Transaction.description.like('%هدیه رویالتی%'),
                Transaction.description.like('%for Royalty%'),
            ),
        )
        if user.role == 'reseller':
            gq = gq.filter(Transaction.admin_id == user.id)
        gift_rows = gq.order_by(Transaction.created_at.desc()).all()
        gift_count = len(gift_rows)
        if gift_rows:
            g = gift_rows[0]
            gb = None
            m = re.search(r'\+\s*(\d+)\s*(?:GB|گیگ)', g.description or '')
            if m:
                try:
                    gb = int(m.group(1))
                except Exception:
                    gb = None
            gcreated = g.created_at
            last_gift = {
                'date_jalali': format_jalali(gcreated) if gcreated else None,
                'date_iso': gcreated.isoformat() if gcreated else None,
                'days_ago': (now - gcreated).days if gcreated else None,
                'gift_gb': gb,
                'admin_username': (g.admin.username if getattr(g, 'admin', None) else ''),
            }
    except Exception:
        last_gift = None
        gift_count = 0

    return jsonify({'success': True, 'renewals': renewals, 'last_gift': last_gift, 'gift_count': gift_count})


def _acquire_renew_lock(key: str, ttl: int = 45) -> str | None:
    """Best-effort cross-worker lock so a slow v3.4 renew (panel takes 10-18s to
    push to the node) can't be charged / SMS'd twice when the operator retries.
    Returns an owner token if acquired (or when Redis is unavailable), otherwise
    None. The token prevents an expired request from deleting a newer lease."""
    from app import get_redis  # deferred: app-level helper, avoids circular import
    token = secrets.token_urlsafe(24)
    r = get_redis()
    if r is None:
        return token
    try:
        return token if r.set(key, token, nx=True, ex=ttl) else None
    except Exception:
        return token


def _release_renew_lock(key: str, token: str | None) -> None:
    from app import get_redis  # deferred: app-level helper, avoids circular import
    r = get_redis()
    if r is None or not token:
        return
    try:
        r.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('del', KEYS[1]) else return 0 end",
            1, key, token,
        )
    except Exception:
        pass


def _start_renew_lock_heartbeat(key: str, token: str, ttl: int = 45):
    """Renew a lock lease only while this request still owns its token."""
    from app import get_redis  # deferred: app-level helper, avoids circular import
    r = get_redis()
    if r is None:
        return None
    stop = threading.Event()

    def _worker():
        interval = max(5, ttl // 3)
        while not stop.wait(interval):
            try:
                renewed = r.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end",
                    1, key, token, ttl,
                )
                if not renewed:
                    break
            except Exception:
                break

    threading.Thread(target=_worker, daemon=True).start()
    return stop


def _renew_result_key(lock_key: str) -> str:
    return lock_key.replace('renew:lock:', 'renew:result:', 1)


def _clear_renew_result(lock_key: str) -> None:
    """Discard the previous completed result when a genuinely new renew starts."""
    from app import get_redis  # deferred: app-level helper, avoids circular import
    r = get_redis()
    if r is None:
        return
    try:
        r.delete(_renew_result_key(lock_key))
    except Exception:
        pass


def _store_renew_result(lock_key: str, payload: dict, ttl: int = 180) -> None:
    """Keep the exact successful response for duplicate-request Re-checks.

    The duplicate request cannot reconstruct the original package/message from a
    panel read-back alone. Redis is already required for the cross-worker renew
    lock, so keeping this short-lived result beside that lock also works when the
    retry and the original request land on different gunicorn workers.
    """
    from app import get_redis  # deferred: app-level helper, avoids circular import
    r = get_redis()
    if r is None:
        return
    try:
        r.set(_renew_result_key(lock_key), json.dumps(payload, ensure_ascii=False), ex=ttl)
    except Exception:
        pass


def _load_renew_result(lock_key: str) -> dict | None:
    from app import get_redis  # deferred: app-level helper, avoids circular import
    r = get_redis()
    if r is None:
        return None
    try:
        raw = r.get(_renew_result_key(lock_key))
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _fire_renew_postcheck(server_id: int, inbound_id: int, email: str,
                          client_snapshot: dict) -> None:
    """Reconcile a completed renew without holding the browser request open.

    v3 node panels may take several seconds to make an update visible.  The
    renew call has already received a successful response from the panel at
    this point, so the read-back and the defensive re-enable are post-commit
    maintenance rather than part of the operator-facing critical path.
    """
    from app import (  # deferred: app-level helper, avoids circular import
        _v3_sanitize_email, app, fetch_inbounds, find_client, get_xui_session,
        patch_cached_client, server_is_v3, v3_enable_client,
    )
    snapshot = copy.deepcopy(client_snapshot or {})

    def _worker():
        with app.app_context():
            try:
                server = db.session.get(Server, server_id)
                if not server:
                    return
                session_obj, error = get_xui_session(server)
                if error:
                    return
                lookup_email = email
                observed = None
                expected_expiry = int(snapshot.get('expiryTime') or 0)
                expected_total = int(snapshot.get('totalGB') or 0)
                # The same capability answer the request path used, so the post-check
                # cannot disagree with it about which API family this panel is.
                caps, _caps_reason = panel_capabilities.capabilities_for(server, session_obj)
                is_v3 = caps.client_api_family == panel_capabilities.CLIENT_API_FIRST_CLASS
                # A successful v3 response can precede read-after-write
                # visibility on every node. Retry only in this background task;
                # never put this settling delay back on the browser request.
                for attempt in range(3):
                    inbounds, fetch_err, _ = fetch_inbounds(
                        session_obj, server.host, server.panel_type,
                    )
                    if not fetch_err and inbounds:
                        observed, _ = find_client(inbounds, inbound_id, lookup_email)
                        if not observed and is_v3:
                            clean = _v3_sanitize_email(lookup_email)
                            if clean and clean != lookup_email:
                                observed, _ = find_client(inbounds, inbound_id, clean)
                                if observed:
                                    lookup_email = clean
                        if observed:
                            observed_expiry = int(observed.get('expiryTime') or 0)
                            observed_total = int(observed.get('totalGB') or 0)
                            if observed_expiry == expected_expiry and observed_total == expected_total:
                                break
                    if attempt < 2:
                        time.sleep(1)
                if not observed:
                    return

                observed_expiry = int(observed.get('expiryTime') or 0)
                observed_total = int(observed.get('totalGB') or 0)
                if observed_expiry != expected_expiry or observed_total != expected_total:
                    app.logger.warning(
                        f"Renew post-check still stale for {lookup_email}; "
                        "leaving optimistic cache intact"
                    )
                    return

                # The primary update always sends enable=True. Keep the safety net,
                # but judge it on EVERY membership, not only the requested inbound,
                # and re-assert with the capability-correct primitive: a client can be
                # enabled globally and disabled inside one of its inbounds, and that is
                # still an offline customer.
                if is_v3:
                    def _layers_now():
                        _inb, _err, _ = fetch_inbounds(
                            session_obj, server.host, server.panel_type)
                        if _err or not _inb:
                            return renew_activation.analyze_activation(
                                expected={'expiryTime': expected_expiry,
                                          'totalGB': expected_total,
                                          'inbound_id': inbound_id},
                                global_client=None, inbound_ids=[], memberships={},
                                traffic=None)
                        return _read_activation_layers(
                            email=lookup_email,
                            expected={'expiryTime': expected_expiry,
                                      'totalGB': expected_total,
                                      'inbound_id': inbound_id,
                                      'now_ms': int(time.time() * 1000)},
                            caps=caps, server=server, session_obj=session_obj,
                            inbounds=_inb)

                    def _repair():
                        snapshot['enable'] = True
                        _ok, _resp, _err = v3_enable_client(
                            server, session_obj, lookup_email, snapshot,
                            capabilities=caps)
                        return {'transport_ok': bool(_ok), 'panel_success': bool(_ok),
                                'error': _err}

                    _layers, _history = renew_activation.converge_activation(
                        verify=_layers_now, repair=_repair, attempts=3,
                        sleep=lambda _n: time.sleep(1))
                    if _layers.activation_converged:
                        observed['enable'] = True
                        if _history and any(step.get('repair') == 'called'
                                            for step in _history):
                            app.logger.warning(
                                "Renew post-check converged activation for %s",
                                lookup_email)
                    else:
                        app.logger.error(
                            "Renew post-check: %s still not active across %d "
                            "membership(s) after repair attempts",
                            lookup_email, len(_layers.expected_inbound_ids) or 1)

                patch_cached_client(
                    server_id, lookup_email,
                    client_uuid=str(observed.get('id')) if observed.get('id') else None,
                    total_gb_bytes=observed_total,
                    expiry_ts=observed_expiry,
                    enable=bool(observed.get('enable', True)),
                    comment=observed.get('comment'),
                )
            except Exception:
                app.logger.exception('[renew-postcheck] failed')

    threading.Thread(target=_worker, daemon=True).start()


def _fire_renew_whatsapp(server_id: int, email: str, text: str,
                         recipient_comment: str = '') -> None:
    """Send the transactional renew WhatsApp message off the request path."""
    from app import (  # deferred: app-level helper, avoids circular import
        _send_whatsapp_message, _whatsapp_automation_allowed_for_account, app,
    )
    def _worker():
        with app.app_context():
            try:
                if _whatsapp_automation_allowed_for_account(server_id, email):
                    _send_whatsapp_message(
                        'renew_success', email, text,
                        recipient_comment=recipient_comment,
                    )
            except Exception:
                app.logger.exception('[renew-whatsapp] send failed')

    threading.Thread(target=_worker, daemon=True).start()


def _visible_renew_operations():
    return ClientOperation.query.filter_by(action='renew', admin_id=session['admin_id'])


def _renew_operation_accessible(operation):
    from app import _has_client_access
    user = db.session.get(Admin, session['admin_id'])
    return bool(user and (user.role != 'reseller' or _has_client_access(
        user, operation.server_id, operation.client_email, inbound_id=operation.inbound_id)))


def _foreign_renew_operations(admin):
    # Read scope only: every write route keeps using _visible_renew_operations.
    return foreign_operations(ClientOperation.query.filter(ClientOperation.action == 'renew'), admin)


@bp.route('/api/client-operations/renewals', methods=['GET'])
@limiter.limit(RENEW_PROGRESS_POLL_LIMIT)
@login_required
@permission_required('clients.read')
def recent_renewal_operations():
    """Poll the durable ledger, never the remote panel, for routine progress."""
    from panel.services import renew_progress
    from panel.services.permissions import has_permission
    admin = db.session.get(Admin, session['admin_id'])
    can_view_jobs = has_permission(admin, 'clients.write')
    rows = (_visible_renew_operations().order_by(ClientOperation.created_at.desc())
            .limit(50).all())
    rows = [row for row in rows if _renew_operation_accessible(row)]
    if admin.role == 'reseller':
        # The join already proves ownership, so no per-row access check.
        rows += (_foreign_renew_operations(admin)
                 .order_by(ClientOperation.created_at.desc()).limit(50).all())
        rows = sorted(rows, key=lambda row: row.created_at, reverse=True)[:50]
    logs = renew_progress.notification_logs(rows)
    response = jsonify(success=True, operations=[renew_progress.snapshot(
        row, logs.get(renew_progress.notification_id(row)), detail=False, viewer_id=admin.id)
        for row in rows],
        active_jobs=activity_pending_jobs(admin) if can_view_jobs else [],
        finished_jobs=recent_finished_account_jobs(admin) if can_view_jobs else [],
        history={'limit': 50, 'time_range': 'all', 'count': len(rows),
                 'scope': 'owned_accounts' if admin.role == 'reseller' else 'current_user'},
        checked_at=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/client-operations/renewals/<operation_key>', methods=['GET'])
@limiter.limit(RENEW_PROGRESS_POLL_LIMIT)
@login_required
@permission_required('clients.read')
def renewal_operation_progress(operation_key):
    from panel.services import renew_progress
    admin = db.session.get(Admin, session['admin_id'])
    operation = _visible_renew_operations().filter_by(idempotency_key=operation_key).first()
    if operation is None and admin.role == 'reseller':
        operation = _foreign_renew_operations(admin).filter(
            ClientOperation.idempotency_key == operation_key).first()
    elif operation is not None and not _renew_operation_accessible(operation):
        operation = None
    if operation is None:
        return jsonify(success=False, code='operation_not_found'), 404
    logs = renew_progress.notification_logs([operation])
    response = jsonify(success=True, operation=renew_progress.snapshot(
        operation, logs.get(renew_progress.notification_id(operation)), viewer_id=admin.id))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/client-operations/renewals/<operation_key>/recheck-sms', methods=['POST'])
@login_required
@permission_required('clients.read')
@limiter.limit('20 per minute')
def recheck_renewal_sms(operation_key):
    """Read this notification from its recorded gateway; never enqueue a message."""
    from panel.services import renew_progress
    from panel.jobs.messaging import _refresh_pending_sms_statuses
    operation = _visible_renew_operations().filter_by(idempotency_key=operation_key).first()
    if operation is None or not _renew_operation_accessible(operation):
        return jsonify(success=False, code='operation_not_found'), 404
    logs = renew_progress.notification_logs([operation])
    row = logs.get(renew_progress.notification_id(operation))
    gateway_checked = bool(row and row.request_id)
    if gateway_checked:
        try:
            _refresh_pending_sms_statuses(log_id=row.id)
            db.session.refresh(row)
            row = renew_progress.notification_logs([operation]).get(
                renew_progress.notification_id(operation))
        except Exception:
            db.session.rollback()
            return jsonify(success=False, code='sms_gateway_status_unavailable'), 502
    response = jsonify(success=True, gateway_checked=gateway_checked,
        checked_at=datetime.now(timezone.utc).isoformat(),
        operation=renew_progress.snapshot(operation, row))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/api/client-operations/renewals/<operation_key>/retry-sms', methods=['POST'])
@login_required
@permission_required('clients.write')
@limiter.limit('10 per minute')
def retry_renewal_sms(operation_key):
    from panel.services import renew_progress
    operation = _visible_renew_operations().filter_by(idempotency_key=operation_key).first()
    if operation is None or not _renew_operation_accessible(operation):
        return jsonify(success=False, code='operation_not_found'), 404
    logs = renew_progress.notification_logs([operation])
    view = renew_progress.snapshot(operation, logs.get(renew_progress.notification_id(operation)))
    if not view['sms']['retryable']:
        return jsonify(success=False, code='sms_not_retryable'), 409
    # Historical success is not proof that the account is still active today.
    from panel.jobs.renew_activation import _default_read_layers
    try:
        read = _default_read_layers(operation)
        active_now = read is not None and read().final_state == renew_activation.STATE_APPLIED_ACTIVE
    except Exception:
        active_now = False
    if not active_now:
        return jsonify(success=False, code='sms_activation_not_confirmed'), 409
    original = operation.response_json
    result = operation_response(operation)
    result['renew_sms_attempt'] = int(result.get('renew_sms_attempt') or 0) + 1
    result.pop('renew_sms_sent_at', None)
    # Compare-and-swap makes two clicks/workers reserve a single new attempt.
    changed = (ClientOperation.query.filter_by(id=operation.id, response_json=original)
               .update({'response_json': json.dumps(result, ensure_ascii=False),
                        'updated_at': datetime.utcnow()}, synchronize_session=False))
    db.session.commit()
    if changed != 1:
        return jsonify(success=False, code='sms_retry_in_progress'), 409
    db.session.refresh(operation)
    sent = renew_notifications.send_renewal_confirmation_once(
        operation, activation_converged=True, node_pending=False)
    return jsonify(success=bool(sent.get('sent')), operation=renew_progress.snapshot(operation))


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/<email>/renew', methods=['POST'])
@login_required
@permission_required('clients.write')
@enqueue_dashboard_mutation('renew')
@serialize_account_mutation
def renew_client(server_id, inbound_id, email, *, order_quote=None):
    """Renew client expiry and/or volume"""
    from app import (  # deferred: app-level helper, avoids circular import
        CLIENT_RESET_FALLBACKS, CLIENT_UPDATE_FALLBACKS, DEFAULT_RENEW_SMS_TEMPLATE,
        DEFAULT_RENEW_TEMPLATE, DEFAULT_TG_TPL_RENEW, GLOBAL_SERVER_DATA,
        RENEW_SMS_TEMPLATE_TYPE, _account_info_channel_links,
        _clear_message_cooldown, _compute_client_service_state,
        _fire_automation_sms, _fire_cancel_stale_account_sms,
        _get_dashboard_status_thresholds, _get_panel_ui_lang,
        _get_telegram_depletion_settings, _get_whatsapp_runtime_settings, _has_client_access,
        _json_field, _notification_bot_for_account, _notify_customer_telegram,
        _push_full_inbound, _recommendation_template_vars, _render_text_template,
        _reseller_can_create_free, _toggle_optout_tags, _v3_sanitize_email,
        _whatsapp_automation_allowed_for_account, _whatsapp_render_bot_template, app,
        build_panel_url, collect_endpoint_templates, fetch_inbounds,
        find_client, format_jalali, format_remaining_days, get_xui_session, log_transaction,
        patch_cached_client, persist_detected_panel_type, server_is_v3, v3_enable_client,
        _v3_get_client,
        v3_reset_client, v3_update_client,
    )
    t0 = time.perf_counter()
    renewal_trace_id = secrets.token_hex(4)
    panel_is_fa = _get_panel_ui_lang() == 'fa'
    renew_lock_heartbeat_stop = None
    client_operation = None
    client_operation_completed = False
    client_operation_panel_applied = False
    #: The stable public id of this renewal. Set as soon as the operation exists, and
    #: echoed in EVERY outcome (success, in-progress, not-verified, activation-pending)
    #: so a later Re-check can load the durable operation instead of a 3-minute cache.
    operation_id_holder = {'key': None}
    write_attempted = False
    timing = {
        "total_ms": None,
        "used_cache_client": False,
        "login_ms": None,
        "fetch_inbounds_ms": None,
        "update_post_ms": None,
        "reset_traffic_ms": None,
        "verify_fetch_ms": None,
        "prepare_ms": None,
        "verify_total_ms": None,
        "converge_ms": None,
        "finish_ms": None,
        "cache_patch_ms": None,
        "queue_wait_ms": g.get('queue_wait_ms'),
        "update_endpoint": None,
        "update_status": None,
    }

    t_finish0 = None  # set once the cache patch is done

    def _finish(payload: dict, status_code: int = 200):
        nonlocal renew_lock_heartbeat_stop, client_operation
        if renew_lock_heartbeat_stop is not None:
            renew_lock_heartbeat_stop.set()
            renew_lock_heartbeat_stop = None
        try:
            timing["total_ms"] = int((time.perf_counter() - t0) * 1000)
        except Exception:
            timing["total_ms"] = None
        if t_finish0 is not None:
            timing["finish_ms"] = int((time.perf_counter() - t_finish0) * 1000)
            if isinstance(payload, dict) and isinstance(payload.get('timing'), dict):
                payload['timing']['finish_ms'] = timing["finish_ms"]
        if isinstance(payload, dict):
            if client_operation is not None and 'verify' not in payload and operation_expected(client_operation):
                context = operation_context(client_operation)
                unknown = renew_activation.classify_layers(
                    renew_activation.ActivationLayers(), expected=operation_expected(client_operation),
                    auth_degraded=payload.get('final_state') == renew_activation.STATE_AUTH_DEGRADED,
                    before=context.get('before_evidence'), mutation=context.get('mutation_evidence'),
                    read={'status': 'failed', 'timestamp_ms': int(time.time() * 1000)})
                payload['verify'] = {'final_state': unknown.final_state,
                                     'reason_codes': unknown.reason_codes, 'evidence': unknown.evidence}
                payload.setdefault('final_state', unknown.final_state)
                payload.setdefault('business_finalized', False)
                payload.setdefault('sending_allowed', False)
            payload.setdefault("trace_id", renewal_trace_id)
            payload.setdefault("timing", timing)
            # Every outcome of a renewal carries the SAME durable operation id, so a
            # Re-check (on any worker, minutes or days later) can load the operation
            # instead of depending on a 180-second Redis cache. Identifying a renewal
            # by (server, email) is not enough: the same account is renewed many times.
            if operation_id_holder['key']:
                payload.setdefault("operation_id", operation_id_holder['key'])
        if client_operation is not None and not client_operation_completed and status_code >= 400:
            try:
                fail_client_operation(
                    client_operation,
                    (payload or {}).get('error') if isinstance(payload, dict) else 'renew failed',
                    payload if isinstance(payload, dict) else None,
                    uncertain=client_operation_panel_applied or write_attempted,
                )
            except Exception:
                app.logger.exception("Renew operation finalization failed (trace=%s)", renewal_trace_id)
            client_operation = None
        # Log only slow renews (keeps logs clean)
        try:
            if (timing.get("total_ms") is not None
                    and (timing.get("queue_wait_ms") or 0) + timing["total_ms"] >= 2000):
                app.logger.info(
                    f"Renew timing: trace={renewal_trace_id}, server={server_id}, inbound={inbound_id}, timing={timing}"
                )
        except Exception:
            pass
        return jsonify(payload), status_code

    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return _finish({"success": False, "error": "User not found"}, 401)

    server = db.session.get(Server, server_id)
    if not server:
        return _finish({"success": False, "error": "Server not found"}, 404)

    try:
        data = request.get_json() or {}
    except Exception:
        return _finish({"success": False, "error": "Invalid request data"}, 400)

    start_after_first_use = bool(data.get('start_after_first_use', False))
    reset_traffic = bool(data.get('reset_traffic', False))
    is_free = bool(data.get('free', False))
    if is_free and not _reseller_can_create_free(user):
        return _finish({"success": False, "error": "Free renewal is not permitted for your account"}, 403)
    mode = (data.get('mode') or 'custom').lower()
    if mode not in ('package', 'custom'):
        mode = 'custom'

    price = 0
    days_to_add = 0
    volume_gb_to_add = 0
    volume_provided = False
    description = ""
    pkg_name = None

    def _fractional_renew_value(value, field_name):
        number = float(value or 0)
        if not math.isfinite(number):
            raise ValueError(f'{field_name} must be a finite number')
        # Keep the existing clean labels/audit values for whole numbers while
        # preserving actual fractions such as 0.5.
        return int(number) if number.is_integer() else number

    try:
        reseller_id = renewal_pricing_owner(server_id, email, inbound_id)
        if order_quote is not None and reseller_id is None:
            reseller_id = order_quote.get('reseller_id')
        payer = _pricing_payer(user, _support_pricing_owner(user, reseller_id))
        if mode == 'package':
            pkg_id = data.get('package_id')
            package = db.session.get(Package, pkg_id) if pkg_id else None
            if not package:
                return _finish({"success": False, "error": "Invalid package selected"}, 400)
            quote = _operation_pricing(user, payer, server_id, 'renew', package=package,
                                       free=is_free, order_quote=order_quote)
            days_to_add = int(quote['days'])
            volume_gb_to_add = int(quote['volume_gb'])
            volume_provided = True
            price = quote['amount']
            pkg_name = quote['package_name']
            description = f"Renew Package: {package.name} - {email}"
            if days_to_add < 0:
                return _finish({"success": False, "error": "Package is misconfigured (negative days)"}, 400)
        else:
            days_to_add = _fractional_renew_value(data.get('days', 0), 'days')
            raw_volume = data.get('volume', None)
            if raw_volume is None:
                volume_provided = False
                volume_gb_to_add = 0
            elif isinstance(raw_volume, str) and raw_volume.strip() == '':
                volume_provided = False
                volume_gb_to_add = 0
            else:
                volume_provided = True
                volume_gb_to_add = _fractional_renew_value(raw_volume, 'volume')
            if volume_gb_to_add < 0:
                volume_gb_to_add = 0
            if days_to_add < 0:
                days_to_add = 0
            # 0 days or 0 volume means unlimited; allowed for unlimited users
            
            quote = _operation_pricing(
                user, payer, server_id, 'renew', volume=volume_gb_to_add, days=days_to_add,
                unlimited=volume_provided and volume_gb_to_add == 0, free=is_free)
            price = quote['amount']
            days_label = f"{days_to_add} Days" if days_to_add > 0 else "Unlimited Days"
            if not volume_provided:
                vol_label = "Keep Volume"
            else:
                vol_label = f"{volume_gb_to_add} GB" if volume_gb_to_add > 0 else "Unlimited Volume"
            pkg_name = 'Custom'
            description = f"Renew Custom: {days_label}, {vol_label} - {email}"
    except PermissionError:
        return _finish({"success": False, "error": "Access denied"}, 403)
    except (ValueError, TypeError) as e:
        return _finish({"success": False, "error": f"Invalid data: {e}"}, 400)
    except Exception as e:
        app.logger.error("Renew price-calc error (trace=%s): %s", renewal_trace_id, e, exc_info=True)
        return _finish({"success": False, "error": f"Server error during price calculation: {e}"}, 500)

    # Gift volume: added on top of the renewal volume, free of charge.
    try:
        gift_volume_gb = int(data.get('gift_volume_gb') or 0)
        if gift_volume_gb < 0:
            gift_volume_gb = 0
    except (TypeError, ValueError):
        gift_volume_gb = 0

    if gift_volume_gb > 0:
        volume_gb_to_add += gift_volume_gb
        volume_provided = True
        gift_note = f"+{gift_volume_gb} گیگ هدیه رویالتی" if panel_is_fa else f"+{gift_volume_gb} GB for Royalty"
        description = f"{description} ({gift_note})"

    try:
        if user.role == 'reseller':
            if not _has_client_access(user, server_id, email, inbound_id=inbound_id):
                return _finish({"success": False, "error": "Access denied"}, 403)
    except Exception as e:
        app.logger.error("Renew access-check error (trace=%s): %s", renewal_trace_id, e, exc_info=True)
        return _finish({"success": False, "error": f"Server error during access check: {e}"}, 500)

    operation_key = (
        request.headers.get('Idempotency-Key')
        or data.get('operation_id')
        or f"legacy-renew:{user.id}:{secrets.token_urlsafe(24)}"
    )
    if order_quote is None and str(operation_key).strip().startswith(('telegram-renew:', 'telegram-purchase:')):
        return _finish({'success': False, 'error': 'Invalid operation identifier'}, 400)
    operation_payload = dict(data)
    operation_payload.pop('operation_id', None)
    operation_id_holder['key'] = operation_key
    if (not is_free and data.get('quote_revision') and data['quote_revision'] != pricing_quote_revision(quote)
            and not load_client_operation(operation_key, action='renew', admin_id=user.id)):
        return _finish({'success': False, 'code': 'pricing_changed',
                        'error': 'Price changed. Refresh the quote and confirm again.'}, 409)
    client_operation, operation_disposition, operation_data = begin_client_operation(
        idempotency_key=operation_key,
        action='renew',
        admin=user,
        server_id=server_id,
        inbound_id=inbound_id,
        client_email=email,
        amount=price,
        payload=operation_payload,
        quote=dict(quote, free=is_free) if user.role == 'support' else quote,
    )
    if operation_disposition == 'replay':
        client_operation = None
        operation_data.setdefault('idempotent_replay', True)
        # The replay IS the answer for this operation, so it carries the same machine
        # fields as a fresh response: the dashboard renders state, never prose.
        operation_data.setdefault('final_state', renew_activation.STATE_APPLIED_ACTIVE
                                  if operation_data.get('success') else
                                  renew_activation.STATE_ACTIVATION_PENDING)
        operation_data.setdefault('message_key', 'renew_applied_active'
                                  if operation_data.get('success')
                                  else 'renew_activation_pending')
        operation_data.setdefault('config_applied', bool(operation_data.get('success')))
        operation_data.setdefault('business_finalized', True)
        return _finish(operation_data)
    if operation_disposition != 'new':
        _in_flight_expected = {}
        try:
            _in_flight_expected = operation_expected(client_operation) or {}
        except Exception:
            _in_flight_expected = {}
        client_operation = None
        code = 'renew_in_progress' if operation_disposition == 'in_progress' else 'renew_operation_rejected'
        status_code = 402 if operation_disposition == 'insufficient_credit' else 409
        return _finish({
            'success': False,
            'code': code,
            'message_key': ('renew_in_progress' if code == 'renew_in_progress'
                            else 'renew_not_applied'),
            # The running operation's intent: the dashboard must be able to show WHAT is
            # in flight instead of empty expectations (the old UI nulled them). Both
            # spellings are sent because the modal reads `verify.expected` while the
            # machine-state contract speaks `expected`.
            'expected': _in_flight_expected,
            'verify': {'expected': _in_flight_expected},
            'config_applied': False,
            'activation_config_converged': False,
            'business_finalized': False,
            'error': operation_data.get('error') or 'Renew operation rejected',
        }, status_code)

    # Optimization: Try to find client in global cache first to avoid slow fetch_inbounds
    # NOTE: cached display rows include usage stats while `raw_client` often does not.
    #
    # The cache is only allowed to stand in for the panel while its traffic view is
    # fresh. A renewal's new cap and its "previous" ledger figures come from this
    # state, so an arbitrarily old row is a wrong baseline, not just a slow one; when
    # the stamp is too old (or absent) the read below falls through to the panel.
    target_client = None
    cached_client_row = None
    fetched_inbound_row = None
    stats_up = 0
    stats_down = 0
    from panel.core import refresh_policy as _refresh_policy  # deferred: keeps route import light
    baseline_max_age = _refresh_policy.baseline_max_age_seconds()
    baseline_snapshot_stamp = GLOBAL_SERVER_DATA.get('last_update')
    queued_job = getattr(g, 'client_mutation_job', False)
    cached_inbounds = [] if queued_job else (GLOBAL_SERVER_DATA.get('inbounds') or [])
    for ib in cached_inbounds:
        try:
            if int(ib.get('server_id', -1)) == int(server.id) and int(ib.get('id', -1)) == int(inbound_id):
                for c in ib.get('clients', []):
                    if c.get('email') == email and 'raw_client' in c:
                        age = _cached_telemetry_age_seconds(c, baseline_snapshot_stamp)
                        timing["cache_baseline_age_seconds"] = (
                            None if age is None else round(age, 3))
                        if not _cached_baseline_is_fresh(
                                c, baseline_max_age, baseline_snapshot_stamp):
                            timing["cache_baseline_rejected"] = True
                            continue
                        target_client = copy.deepcopy(c['raw_client'])
                        cached_client_row = c
                        timing["used_cache_client"] = True
                        timing["baseline_source"] = 'cache'
                        break
        except (ValueError, TypeError):
            continue
        if target_client: break
    if target_client is None:
        timing.setdefault("baseline_source", 'panel')

    t_login0 = time.perf_counter()
    session_obj, error = get_xui_session(server)
    timing["login_ms"] = int((time.perf_counter() - t_login0) * 1000)
    if error:
        return _finish({"success": False, "error": error}, 400)

    # One renew per (server, account) at a time. The v3.4 panel update is slow,
    # so a timed-out request gets retried while the first is still running — which
    # would double-charge + double-SMS. Held for the TTL on SUCCESS (so a retry
    # right after completion is also blocked) and released immediately on failure.
    _renew_lock_key = f"renew:lock:{server_id}:{(email or '').strip().lower()}"
    _renew_lock_token = None if queued_job else _acquire_renew_lock(_renew_lock_key, ttl=45)
    if not queued_job and not _renew_lock_token:
        _lang = _get_panel_ui_lang()
        _msg = ("این اکانت همین الان در حال تمدید است — چند لحظه صبر کنید و سپس Re-check بزنید."
                if _lang == 'fa' else
                "This account is already being renewed — please wait a moment, then press Re-check.")
        # Not an error to throw at the user: the renew IS happening. Signal the UI
        # to open the result modal in an "in progress" state (with Re-check) rather
        # than a red error toast, and never double-charge.
        return _finish({"success": False, "code": "renew_in_progress", "error": _msg,
                        "server_id": server_id, "inbound_id": inbound_id, "email": email}, 409)
    if _renew_lock_token:
        renew_lock_heartbeat_stop = _start_renew_lock_heartbeat(
            _renew_lock_key, _renew_lock_token, ttl=45,
        )

    # This is a new renewal, not a duplicate retry. Do not let a short-lived
    # result from the previous renewal satisfy this one's Re-check.
    _clear_renew_result(_renew_lock_key)

    try:
        if not target_client:
            # Fallback to fetching from panel if not in cache
            t_fetch0 = time.perf_counter()
            read_options = {'force_fresh': True} if queued_job else {}
            inbounds, fetch_err, detected_type = fetch_inbounds(session_obj, server.host, server.panel_type, **read_options)
            timing["fetch_inbounds_ms"] = int((time.perf_counter() - t_fetch0) * 1000)
            if fetch_err:
                return _finish({"success": False, "error": "Failed to fetch inbounds"}, 400)

            persist_detected_panel_type(server, detected_type)
            target_client, fetched_inbound_row = find_client(inbounds, inbound_id, email)
            if not target_client:
                return _finish({"success": False, "error": "Client not found"}, 404)

            # Try to capture traffic usage from the inbound's clientStats.
            # Many panels do NOT include up/down in the client settings list.
            try:
                for st in (fetched_inbound_row or {}).get('clientStats', []) or []:
                    if (st.get('email') or '') == email:
                        stats_up = int(st.get('up') or 0)
                        stats_down = int(st.get('down') or 0)
                        break
            except Exception:
                stats_up = 0
                stats_down = 0

        t_prepare0 = time.perf_counter()
        # If we used cached raw_client, merge in traffic/cap fields from the cached row.
        # This avoids undercounting usage when `raw_client` is missing one direction
        # OR contains a stale smaller number.
        # NOTE: cached_client_row.expiryTime is a human string; use expiryTimestamp instead.
        if cached_client_row and isinstance(target_client, dict):
            try:
                cached_up = int(cached_client_row.get('up') or 0)
            except Exception:
                cached_up = 0
            try:
                cur_up = int(target_client.get('up') or 0)
            except Exception:
                cur_up = 0
            if cached_up > cur_up:
                target_client['up'] = cached_up

            try:
                cached_down = int(cached_client_row.get('down') or 0)
            except Exception:
                cached_down = 0
            try:
                cur_down = int(target_client.get('down') or 0)
            except Exception:
                cur_down = 0
            if cached_down > cur_down:
                target_client['down'] = cached_down

            try:
                if target_client.get('totalGB') in (None, '', 0) and cached_client_row.get('totalGB') not in (None, ''):
                    target_client['totalGB'] = cached_client_row.get('totalGB')
            except Exception:
                pass
            try:
                if target_client.get('expiryTime') in (None, '', 0) and cached_client_row.get('expiryTimestamp') not in (None, ''):
                    target_client['expiryTime'] = cached_client_row.get('expiryTimestamp')
            except Exception:
                pass

        _before_evidence = {name: target_client.get(name) for name in
                            ('expiryTime', 'totalGB', 'enable', 'up', 'down')}
        _reversal_client_uuid = target_client.get('uuid') or target_client.get('id')
        _before_evidence.update(source_endpoint='inbounds/list',
                                timestamp_ms=int(time.time() * 1000), status='ok')
        if user.role == 'support':
            from panel.services.support import scoped_account
            valid, live = xui_adapter.read_authoritative_client_settings(server, session_obj, email)
            if (not valid or not isinstance(live, dict) or str(live.get('id')) !=
                    getattr(g, 'support_client_uuid', None) or
                    not scoped_account(g.support_profile, server_id, inbound_id, email, live)):
                return _finish({'success': False, 'code': 'account_scope_changed'}, 409)
        if timing.get('used_cache_client'):
            # A cache can guide intent arithmetic; it cannot prove a panel change.
            _before_evidence = {'source_endpoint': 'cache', 'status': 'unverified'}
        _before_ok, _before_client = xui_adapter.read_authoritative_client_settings(
            server, session_obj, email)
        if _before_ok and isinstance(_before_client, dict):
            _before_evidence = {name: _before_client.get(name) for name in
                                ('expiryTime', 'totalGB', 'enable', 'up', 'down')}
            _reversal_client_uuid = _before_client.get('uuid') or _before_client.get('id')
            _before_evidence.update(source_endpoint='clients/get', status='ok',
                                    timestamp_ms=int(time.time() * 1000))
        try:
            current_expiry_ms = int(target_client.get('expiryTime') or 0)
        except (TypeError, ValueError):
            current_expiry_ms = 0

        # Snapshot current remaining values for message rendering.
        # IMPORTANT: keep rounding consistent with UI (format_remaining_days uses floor .days).
        remaining_days_before = 0
        try:
            expiry_info_before = format_remaining_days(current_expiry_ms)
            raw_days = int(expiry_info_before.get('days') or 0)
            if raw_days > 0:
                remaining_days_before = raw_days
            elif expiry_info_before.get('type') == 'start_after_use' and raw_days >= 0:
                remaining_days_before = raw_days
            else:
                remaining_days_before = 0
        except Exception:
            remaining_days_before = 0

        try:
            current_total_bytes = int(target_client.get('totalGB') or 0)
        except (TypeError, ValueError):
            current_total_bytes = 0

        try:
            used_up = int(target_client.get('up') or 0)
        except (TypeError, ValueError):
            used_up = 0
        try:
            used_down = int(target_client.get('down') or 0)
        except (TypeError, ValueError):
            used_down = 0

        # If the raw client doesn't carry traffic fields (common), fall back to clientStats.
        # Some panels only include one direction (up/down) in the client settings list.
        # Prefer clientStats when it provides missing OR higher values to avoid undercounting usage.
        try:
            if stats_up or stats_down:
                try:
                    su = int(stats_up or 0)
                except Exception:
                    su = 0
                try:
                    sd = int(stats_down or 0)
                except Exception:
                    sd = 0

                if su:
                    used_up = max(int(used_up or 0), su)
                if sd:
                    used_down = max(int(used_down or 0), sd)
        except Exception:
            pass
        used_bytes = max(0, used_up + used_down)

        remaining_gb_before = 0
        remaining_gb_before_exact = 0.0
        has_limited_volume = current_total_bytes > 0
        if has_limited_volume:
            remaining_bytes = current_total_bytes - used_bytes
            if remaining_bytes < 0:
                remaining_bytes = 0

            # Keep an exact value for renewal message (e.g. 45.11GB).
            remaining_gb_before_exact = (
                remaining_bytes / float(1024 * 1024 * 1024) if remaining_bytes > 0 else 0.0
            )

            # Keep a coarse integer variant for legacy template placeholders.
            gb_float = remaining_gb_before_exact
            rounded_gb = int(gb_float + 0.5) if gb_float > 0 else 0
            remaining_gb_before = max(1, rounded_gb) if remaining_bytes > 0 else 0
        
        # Panels store expiry in integer milliseconds. Convert only after applying
        # the fractional-day value so e.g. 0.5 days remains exactly 12 hours.
        duration_ms = int(round(days_to_add * 86400000))

        # Calculate new expiry
        if days_to_add == 0:
            # 0 days = unlimited expiry
            new_expiry = 0
        elif start_after_first_use:
            new_expiry = -duration_ms
        else:
            current_expiry = target_client.get('expiryTime', 0)
            # If the client is not started yet (negative expiry), keep it not-started
            # and add days to the pending duration.
            try:
                current_expiry_int = int(current_expiry or 0)
            except (TypeError, ValueError):
                current_expiry_int = 0

            if current_expiry_int < 0:
                new_expiry = current_expiry_int - duration_ms
            elif current_expiry_int > 0:
                # Add days in milliseconds (avoids DST/timezone edge cases).
                # An already-expired timestamp must NOT be extended in the past:
                # the panel's own watchdog would disable the client again within
                # a minute. Base the extension on "now" so the renewed account
                # actually goes (and stays) active.
                now_ms = int(time.time() * 1000)
                base_expiry = current_expiry_int if current_expiry_int > now_ms else now_ms
                new_expiry = base_expiry + duration_ms
            else:
                new_expiry = int(time.time() * 1000) + duration_ms
        
        # Update volume
        current_volume = current_total_bytes
        
        if reset_traffic:
            target_client['up'] = 0
            target_client['down'] = 0
            # If resetting, keep cap unless user explicitly provided a new cap.
            if not volume_provided:
                new_volume = current_volume
            else:
                # 0 = unlimited, >0 = set exact cap
                if volume_gb_to_add > 0:
                    new_volume = int(round(volume_gb_to_add * 1024 * 1024 * 1024))
                else:
                    new_volume = 0  # unlimited
        else:
            # When adding volume:
            # - If volume not provided: keep existing cap
            # - If provided: 0 means set to unlimited, >0 means add to current
            if not volume_provided:
                new_volume = current_volume
            elif volume_gb_to_add == 0:
                new_volume = 0  # unlimited
            elif volume_gb_to_add > 0:
                # If current is unlimited (0), keep unlimited.
                if current_volume == 0:
                    new_volume = 0
                else:
                    new_volume = current_volume + int(round(volume_gb_to_add * 1024 * 1024 * 1024))
            else:
                new_volume = current_volume
        
        # Check if client was disabled before we re-enable it (for notification)
        _was_disabled = not target_client.get('enable', True)

        # Before-state for the business event (RFP section 4/9): captured before the
        # renewal overwrites the panel values below.
        _previous_expiry_ms = 0
        try:
            _previous_expiry_ms = int(target_client.get('expiryTime') or 0)
        except (TypeError, ValueError):
            _previous_expiry_ms = 0
        _previous_volume_limit_bytes = int(current_total_bytes or 0)
        _previous_remaining_bytes = None
        if _previous_volume_limit_bytes > 0:
            _previous_remaining_bytes = max(
                _previous_volume_limit_bytes - int(used_bytes or 0), 0)

        # Update client — always re-enable so disabled-due-to-traffic clients go active immediately
        target_client['expiryTime'] = new_expiry
        target_client['totalGB'] = new_volume
        target_client['enable'] = True
        # Renew = active customer again → strip the #nosms/#nopm opt-out tags that
        # the disable flow added, so automation messaging resumes (mirrors the
        # manual enable toggle). No-op when the comment has no such tags.
        previous_opt_out_comment = target_client.get('comment')
        target_client['comment'] = _toggle_optout_tags(previous_opt_out_comment, add=False)

        client_id = target_client.get('id', target_client.get('password', email))

        update_payload = {
            "id": inbound_id,
            "settings": json.dumps({"clients": [target_client]})
        }

        replacements = {
            'id': inbound_id,
            'inbound_id': inbound_id,
            'inboundId': inbound_id,
            'clientId': client_id,
            'client_id': client_id,
            'email': email
        }

        # Persist the intended panel state before the slow write starts. A
        # duplicate browser request can land on another worker and open the
        # Re-check modal while this request is still inside 3x-ui. Without
        # these expected values Re-check can only report a generic pending
        # state if the original worker dies before storing its final result.
        #
        # This is DURABLE now (the operation row), not only a 180-second Redis cache:
        # a Re-check after the cache expires, on another worker, or after a Redis
        # restart must still know what this renewal asked the panel for.
        _expected_intent = {
            'expiryTime': new_expiry,
            'totalGB': new_volume,
            'enable': True,
            # The instant the write is sent. A delayed-start expiry (negative) may be
            # converted by the panel into an absolute deadline anchored on THIS moment,
            # so verification must compare against it instead of a "now" that drifts
            # with every later Re-check.
            'anchor_ms': int(time.time() * 1000),
        }
        if user.role == 'support':
            _expected_intent['client_uuid'] = g.support_client_uuid
        _intent_context = {
            'server_id': server.id,
            'inbound_id': inbound_id,
            'client_email': email,
            'mode': data.get('mode'),
            'days': data.get('days'),
            'volume_gb': data.get('volume'),
            'reset_traffic': bool(reset_traffic),
            'start_after_first_use': bool(start_after_first_use),
            'is_free': bool(is_free),
            'price': locals().get('price'),
            'source': _renewal_source_from_payload(data),
            'renewal_trace_id': renewal_trace_id,
            'before_evidence': _before_evidence,
            'reversal_client_uuid': _reversal_client_uuid,
            'mutation_evidence': {'accepted': None, 'rejected': False,
                                  'operation_id': getattr(client_operation, 'idempotency_key', None),
                                  'trace_id': renewal_trace_id,
                                  'traffic_reset': {'requested': bool(reset_traffic), 'accepted': None}},
        }
        try:
            prepare_client_operation_expected(client_operation, _expected_intent,
                                              context=_intent_context)
        except Exception:
            app.logger.exception(
                "Renew could not persist the expected state (trace=%s)", renewal_trace_id)
        _store_renew_result(_renew_lock_key, {
            'state': 'pending',
            'stored_at_ts': time.time(),
            'operation_id': getattr(client_operation, 'idempotency_key', None),
            'verify': {
                'expected': dict(_expected_intent),
            },
        })

        # ── Capability-based routing ──────────────────────────────────────────
        # One boolean cannot route a mutation: it cannot distinguish "the route is
        # absent" from "the credential was rejected" or "the request never reached a
        # verdict". Collapsing those into "legacy" is how a scoped token makes a
        # modern panel receive an updateClient call that silently leaves the renewed
        # customer disabled. The planner answers with capabilities + a strategy, and
        # a panel that cannot be classified is BLOCKED rather than guessed.
        caps, caps_reason = panel_capabilities.capabilities_for(server, session_obj)
        strategy = panel_capabilities.select_renew_strategy(caps)
        _is_v3 = caps.client_api_family == panel_capabilities.CLIENT_API_FIRST_CLASS
        _mutation_result = None
        _write_may_be_partial = False
        _layers = None
        timing["strategy"] = strategy.value
        timing["capabilities"] = caps.as_dict()
        if strategy is panel_capabilities.RenewStrategy.BLOCKED:
            # Fail closed with an actionable diagnostic: no write, no charge, no
            # notification, and the operator learns which credential to fix.
            _fail_reason = ("تعیین نسخه/دسترسی API پنل ممکن نشد: %s. پیش از تمدید دسترسی API را "
                            "اصلاح کنید." % (caps_reason or caps.probe_state)
                            if panel_is_fa else
                            "The panel API could not be classified: %s. Fix the API "
                            "credential/scope before renewing."
                            % (caps_reason or caps.probe_state))
            if client_operation is not None:
                try:
                    fail_client_operation(client_operation, _fail_reason,
                                          {'probe_state': caps.probe_state}, uncertain=False)
                    client_operation_completed = True
                except Exception:
                    pass
            return _finish({
                "success": False,
                "code": "panel_api_unclassified",
                "error": _fail_reason,
                "final_state": renew_activation.STATE_AUTH_DEGRADED,
                "capabilities": caps.as_dict(),
            }, 409)
        # Shadowsocks clients have no UUID 'id' field — updateClient/:clientId won't work.
        _is_shadowsocks_no_id = (not _is_v3) and ('id' not in target_client)

        class _SyntheticOK:  # lets the v3 path reuse the legacy post-success block
            status_code = 200
            @staticmethod
            def json():
                return {"success": True}

        templates = collect_endpoint_templates(server.panel_type, 'client_update', CLIENT_UPDATE_FALLBACKS)
        errors = []
        t_update0 = time.perf_counter()
        timing["prepare_ms"] = int((t_update0 - t_prepare0) * 1000)
        for template in templates:
            full_url = build_panel_url(server.host, template, replacements)
            if not full_url:
                continue
            if _is_v3:
                # v3: first-class client update by email (legacy updateClient is 404).
                # The RESULT is kept, not just the boolean: from 3.3.1 the response
                # carries obj.nodePending, which means the config was committed while
                # the node has not synchronised - the difference between "renewed" and
                # "the customer is online".
                write_attempted = True
                _mutation_result = xui_adapter.v3_update_client_result(
                    server, session_obj, email, target_client)
                if not _mutation_result.ok:
                    # A 403 is refused before the panel touches anything: the
                    # operation can fail and refund instead of waiting for a human.
                    _refused = _mutation_result.http_status == 403
                    if _refused:
                        write_attempted = False
                    else:
                        _write_may_be_partial = True
                    _intent_context['mutation_evidence'].update(
                        accepted=False if _mutation_result.transport_ok else None,
                        rejected=bool(_mutation_result.transport_ok and not _mutation_result.panel_success),
                        http_status=_mutation_result.http_status,
                        source_endpoint='/panel/api/clients/update/{email}')
                    prepare_client_operation_expected(client_operation, _expected_intent,
                                                      context=_intent_context)
                    _detail = f"v3 update: {_mutation_result.error}"
                    if _refused:
                        _detail = (("پنل تغییر را رد کرد (HTTP 403) و چیزی اعمال نشد: %s"
                                    if panel_is_fa else
                                    "The panel refused the change (HTTP 403); nothing was applied: %s")
                                   % _detail)
                    errors.append(_detail)
                    break
                # v3 renames the client to the space-free email on the panel during
                # the update, so every later lookup (reset, verify) and the success
                # message must use the clean email — otherwise find_client returns
                # client_not_found and the message shows the old spaced email.
                email = _v3_sanitize_email(email)
                resp = _SyntheticOK()
            elif _is_shadowsocks_no_id:
                # Shadowsocks clients have no UUID — use full inbound update instead.
                _full_ib = fetched_inbound_row
                if _full_ib is None:
                    # Came from cache; re-fetch to get the complete inbound object.
                    _ibs_fresh, _fe2, _ = fetch_inbounds(session_obj, server.host, server.panel_type)
                    if not _fe2:
                        for _ib in (_ibs_fresh or []):
                            if _ib.get('id') == inbound_id:
                                _full_ib = _ib
                                break
                if _full_ib is None:
                    errors.append("shadowsocks: could not fetch full inbound for update")
                    break
                _full_settings = _json_field(_full_ib.get('settings'), {})
                _full_settings['clients'] = [
                    target_client if c.get('email') == email else c
                    for c in _full_settings.get('clients', [])
                ]
                _ok_push, _push_err = _push_full_inbound(server, session_obj, _full_ib, _full_settings)
                if not _ok_push:
                    errors.append(f"shadowsocks inbound update: {_push_err}")
                    break
                resp = _SyntheticOK()
            else:
                try:
                    write_attempted = True
                    resp = session_obj.post(full_url, json=update_payload, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
                except Exception as exc:
                    errors.append(f"{template}: {exc}")
                    continue
            if resp.status_code == 200:
                timing["update_post_ms"] = int((time.perf_counter() - t_update0) * 1000)
                timing["update_endpoint"] = template
                timing["update_status"] = resp.status_code
                try:
                    resp_json = resp.json()
                    if isinstance(resp_json, dict) and resp_json.get('success') is False:
                        errors.append(f"{template}: success false")
                        continue
                except ValueError:
                    pass

                mark_client_operation_applied(client_operation, {
                    'expiryTime': new_expiry,
                    'totalGB': new_volume,
                    'enable': True,
                    **({'client_uuid': g.support_client_uuid} if user.role == 'support' else {}),
                })
                client_operation_panel_applied = True
                
                # If reset_traffic was requested, we must call the specific reset endpoint
                # because updateClient usually ignores 'up'/'down' fields.
                _reset_evidence = {'requested': bool(reset_traffic), 'accepted': None,
                                   'http_status': None}
                if reset_traffic and _is_v3:
                    t_reset0 = time.perf_counter()
                    _reset_ok, _reset_response, _reset_error = v3_reset_client(server, session_obj, email)
                    _reset_evidence.update(accepted=bool(_reset_ok), error=_reset_error,
                                           source_endpoint='/panel/api/clients/resetTraffic/{email}')
                    _reset_evidence['http_status'] = (_reset_response or {}).get('_eve_http_status')
                    timing["reset_traffic_ms"] = int((time.perf_counter() - t_reset0) * 1000)
                elif reset_traffic:
                    reset_templates = collect_endpoint_templates(server.panel_type, 'client_reset_traffic', CLIENT_RESET_FALLBACKS)
                    t_reset0 = time.perf_counter()
                    for r_template in reset_templates:
                        r_url = build_panel_url(server.host, r_template, replacements)
                        if not r_url: continue
                        
                        # Some panels need email in body, some in URL. Try both if needed.
                        requires_path_email = (':email' in r_template) or ('{email}' in r_template)
                        r_payload = None if requires_path_email else {"email": email}
                        
                        try:
                            if r_payload is None:
                                _reset_response = session_obj.post(r_url, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=5)
                            else:
                                _reset_response = session_obj.post(r_url, json=r_payload, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=5)
                            _reset_evidence['http_status'] = _reset_response.status_code
                            _reset_evidence['source_endpoint'] = r_template
                            try:
                                _reset_evidence['accepted'] = bool(
                                    _reset_response.status_code == 200 and _reset_response.json().get('success'))
                            except (ValueError, AttributeError):
                                _reset_evidence['accepted'] = None
                            # We don't strictly check success here as the main update succeeded, 
                            # but we try our best to reset traffic.
                        except:
                            pass
                    timing["reset_traffic_ms"] = int((time.perf_counter() - t_reset0) * 1000)

                t_verify0 = time.perf_counter()
                # Account read-back still gates charging and EVE's cache update.
                # Notification dispatch is independent of activation verification.
                _mutation_evidence = {
                    'accepted': bool(_mutation_result.ok) if _mutation_result is not None else True,
                    'rejected': False,
                    'http_status': (_mutation_result.http_status if _mutation_result is not None
                                    else timing.get('update_status')),
                    'source_endpoint': ('/panel/api/clients/update/{email}' if _is_v3
                                        else timing.get('update_endpoint')),
                    'operation_id': getattr(client_operation, 'idempotency_key', None),
                    'trace_id': renewal_trace_id, 'traffic_reset': _reset_evidence,
                }
                _intent_context['mutation_evidence'] = _mutation_evidence
                prepare_client_operation_expected(client_operation, _expected_intent,
                                                  context=_intent_context)
                if _is_v3:
                    # A depleted client needs its requested reset before enable.
                    # An enable timeout must still reach read-back and finalization.
                    enabled, _enable_response, enable_error = v3_enable_client(
                        server, session_obj, email, target_client, capabilities=caps)
                    if not enabled:
                        app.logger.warning("Renew activation enable failed (trace=%s, server_id=%s): %s",
                                           renewal_trace_id, server.id, enable_error)
                # Build copyable success text (dynamic template)
                now_utc = datetime.utcnow()

                # Message values:
                # - If start_after_first_use: show the package/custom amount (days_to_add)
                # - If reset_traffic: show the package/custom amount (volume_gb_to_add)
                # - Otherwise: show remaining_before + added (days/GB)
                if days_to_add <= 0:
                    msg_days = '♾️'
                    days_label = "♾️"
                elif start_after_first_use:
                    msg_days = days_to_add
                    days_label = f"{msg_days} Days"
                else:
                    msg_days = int(remaining_days_before) + days_to_add
                    days_label = f"{msg_days} Days"

                if not volume_provided:
                    # No volume change: show remaining (or unlimited)
                    if not has_limited_volume:
                        msg_volume = '♾️'
                        volume_label = "♾️"
                    else:
                        msg_volume = int(remaining_gb_before)
                        volume_label = f"{remaining_gb_before_exact:.2f}GB"
                elif volume_gb_to_add == 0:
                    msg_volume = '♾️'
                    volume_label = "♾️"
                elif reset_traffic:
                    msg_volume = volume_gb_to_add
                    volume_label = f"{msg_volume}GB"
                else:
                    if not has_limited_volume:
                        msg_volume = '♾️'
                        volume_label = "♾️"
                    else:
                        msg_volume = int(remaining_gb_before) + volume_gb_to_add
                        volume_label = f"{(remaining_gb_before_exact + float(volume_gb_to_add)):.2f}GB"

                # `{date}` should represent the new expiry, not "now".
                # - Finite expiry (>0): show Jalali Tehran date+time
                # - Unlimited (0): Persian label
                # - Not started (<0): show "N days after first use"
                if new_expiry == 0:
                    date_label = "نامحدود" if panel_is_fa else "Unlimited"
                elif new_expiry < 0:
                    date_label = (f"{msg_days} روز بعد از اولین اتصال" if panel_is_fa
                                  else f"{msg_days} days after first connection")
                else:
                    try:
                        expiry_dt_utc = datetime.utcfromtimestamp(int(new_expiry) / 1000)
                    except Exception:
                        expiry_dt_utc = now_utc
                    date_label = format_jalali(expiry_dt_utc) or ''

                # Dashboard link
                app_base = request.url_root.rstrip('/')
                final_id = target_client.get('subId') or target_client.get('id') or ''
                dashboard_link = f"{app_base}/s/{server.id}/{final_id}" if final_id else ""

                active_tpl = RenewTemplate.query.filter_by(is_active=True).first()
                tpl_content = active_tpl.content if active_tpl else DEFAULT_RENEW_TEMPLATE
                _ch_links = _account_info_channel_links(db.session.get(Admin, session.get('admin_id'))) \
                    if session.get('admin_id') else {'telegram_channel': '', 'whatsapp_channel': ''}
                _renew_tpl_vars = {
                    'email': email,
                    'days': msg_days,
                    'days_label': days_label,
                    'volume': msg_volume,
                    'volume_label': volume_label,
                    'date': date_label,
                    'server_name': getattr(server, 'name', '') or '',
                    'mode': mode,
                    'dashboard_link': dashboard_link,
                    # Account-Info-style aliases so a template written with the
                    # account-info placeholders ({service_name}/{remaining_time}/
                    # {remaining_volume}/{account_name}/{sub_link}) also renders.
                    'service_name': email,
                    'account_name': email,
                    'remaining_time': days_label,
                    'remaining_volume': volume_label,
                    'sub_link': dashboard_link,
                    # Gift: {gift_volume} holds the amount; {gift_given} drives the
                    # {if_gift}...{/if_gift} conditional block in the template.
                    'gift_volume': str(gift_volume_gb) if gift_volume_gb > 0 else '',
                    'gift_given': gift_volume_gb > 0,
                    # Channel links resolved by role (superadmin→global, reseller→own).
                    'telegram_channel': _ch_links.get('telegram_channel', ''),
                    'whatsapp_channel': _ch_links.get('whatsapp_channel', ''),
                    '_sub_id': final_id,
                }
                _renew_tpl_vars.update(_recommendation_template_vars(
                    server.id, final_id, email, terminal=False,
                ))
                copy_text = _render_text_template(tpl_content, _renew_tpl_vars)

                # Dispatch independently while the account read-back runs.
                try:
                    renew_notifications.start_renewal_notification(
                        client_operation, _renew_tpl_vars,
                        (target_client.get('comment') or '') if target_client else '')
                except Exception:
                    app.logger.exception('Renew SMS dispatch could not start (trace=%s)',
                                         renewal_trace_id)
                verify = {
                    "attempted": True,
                    "ok": None,
                    "error": None,
                    "expected": {
                        "expiryTime": new_expiry,
                        "totalGB": new_volume,
                        "enable": True,
                    },
                    "observed": {
                        "expiryTime": None,
                        "totalGB": None,
                    },
                }
                defer_inline_verify = False
                try:
                    if defer_inline_verify:
                        v_inbounds, v_err = [], 'verification_deferred'
                        timing["verify_fetch_ms"] = 0
                    else:
                        t_v0 = time.perf_counter()
                        v_inbounds, v_err, _ = fetch_inbounds(
                            session_obj, server.host, server.panel_type, force_fresh=True,
                        )
                        timing["verify_fetch_ms"] = int((time.perf_counter() - t_v0) * 1000)
                    if v_err or not v_inbounds:
                        verify["ok"] = False
                        verify["error"] = v_err or "verify_fetch_failed"
                    else:
                        v_client, v_inbound = find_client(v_inbounds, inbound_id, email)
                        # The global client record may fill in a CONFIG field (expiry,
                        # quota) when the inbound list has not caught up, but it must
                        # never overwrite membership activation: "enabled globally,
                        # disabled inside inbound 24" is exactly the divergence that
                        # used to verify as success. Both layers are read separately
                        # below and neither is allowed to speak for the other.
                        _global_details = {}
                        _global_client = None
                        if _is_v3:
                            _global_details = xui_adapter.v3_get_client_details(
                                server, session_obj, email)
                            _global_client = _global_details.get('client')
                            if not v_client and _global_client:
                                v_client = _global_client
                        if not v_client and _is_v3:
                            # v3 stores the email space-free; after a spaced-email
                            # rename the lookup must use the sanitized form, else
                            # verify wrongly reports "not verified".
                            _vc = _v3_sanitize_email(email)
                            if _vc and _vc != email:
                                v_client, v_inbound = find_client(v_inbounds, inbound_id, _vc)
                                if v_client:
                                    email = _vc
                        if not v_client:
                            verify["ok"] = False
                            verify["error"] = "client_not_found_after_update"
                        else:
                            try:
                                verify["observed"]["expiryTime"] = int(v_client.get('expiryTime') or 0)
                            except Exception:
                                verify["observed"]["expiryTime"] = None
                            try:
                                verify["observed"]["totalGB"] = int(v_client.get('totalGB') or 0)
                            except Exception:
                                verify["observed"]["totalGB"] = None

                            # Record enable up-front — before the best-effort
                            # service-state block below — so the re-enable safety
                            # net always sees the panel's actual value even when
                            # the state computation fails.
                            verify["observed"]["enable"] = bool(v_client.get('enable', True))

                            # Compute service state for immediate UI update
                            try:
                                # Traffic counters: the client-level read (v3) carries
                                # its own up/down and reflects a reset immediately,
                                # while the aggregate inbound list can still show the
                                # pre-reset numbers. Read both and keep the larger, the
                                # same "never undercount usage" rule the baseline uses.
                                # Traffic counters: the client-level read (v3) carries
                                # its own up/down and reflects a reset immediately,
                                # while the aggregate inbound list can still show the
                                # pre-reset numbers. Read both and keep the larger, the
                                # same "never undercount usage" rule the baseline uses.
                                # This is the traffic LAYER, kept separate from the
                                # membership layer: taking the counters from the client
                                # read must not (and no longer does) let it speak for
                                # per-inbound activation.
                                _traffic_source = (_global_client
                                                   if isinstance(_global_client, dict)
                                                   else v_client)
                                v_up = 0
                                v_down = 0
                                try:
                                    v_up = int(_traffic_source.get('up') or 0)
                                except (TypeError, ValueError):
                                    v_up = 0
                                try:
                                    v_down = int(_traffic_source.get('down') or 0)
                                except (TypeError, ValueError):
                                    v_down = 0
                                for st in (v_inbound.get('clientStats', []) if v_inbound else []):
                                    if st.get('email') == email:
                                        try:
                                            v_up = max(v_up, int(st.get('up') or 0))
                                        except (TypeError, ValueError):
                                            pass
                                        try:
                                            v_down = max(v_down, int(st.get('down') or 0))
                                        except (TypeError, ValueError):
                                            pass
                                        break
                                
                                v_total = verify["observed"]["totalGB"] or 0
                                v_remaining = max(v_total - (v_up + v_down), 0) if v_total > 0 else None
                                v_expiry = verify["observed"]["expiryTime"] or 0
                                v_expiry_info = format_remaining_days(v_expiry, lang=_get_panel_ui_lang())
                                
                                v_state = _compute_client_service_state(
                                    enabled=bool(v_client.get('enable', True)),
                                    total_bytes=v_total,
                                    remaining_bytes=v_remaining,
                                    expiry_ts=v_expiry,
                                    expiry_info=v_expiry_info,
                                    thresholds=_get_dashboard_status_thresholds(),
                                    lang=_get_panel_ui_lang()
                                )
                                verify["observed"]["service_state"] = v_state.get('key')
                                verify["observed"]["service_state_label"] = v_state.get('label')
                                verify["observed"]["service_state_emoji"] = v_state.get('emoji')
                                verify["observed"]["service_state_tag"] = v_state.get('tag')
                                verify["observed"]["up"] = v_up
                                verify["observed"]["down"] = v_down
                                verify["observed"]["enable"] = bool(v_client.get('enable', True))
                            except Exception as e:
                                app.logger.error("Error computing service state in renew verify: %s", e)

                            # ── Layered activation verdict ────────────────────
                            # config_applied (expiry/quota are what we asked for),
                            # activation_config_converged (global client AND every
                            # attached membership are enabled, and the traffic row
                            # does not still report it disabled) and runtime_sync_state
                            # (the panel's own nodePending flag, or "not_exposed") are
                            # three separate facts. HTTP 200 with a global enable=true
                            # is NOT the verdict, and neither is the inbound we happened
                            # to request: every membership the panel reports is checked.
                            _layers = _read_activation_layers(
                                email=email,
                                expected={"expiryTime": new_expiry,
                                          "totalGB": new_volume,
                                          "inbound_id": inbound_id,
                                          "anchor_ms": _expected_intent.get('anchor_ms'),
                                          "now_ms": int(time.time() * 1000)},
                                caps=caps if _is_v3 else None,
                                server=server, session_obj=session_obj,
                                inbounds=v_inbounds,
                                read_global=(
                                    (lambda: _global_details) if _global_details else None),
                                fallback_client=v_client,
                                node_pending=(_mutation_result.node_pending
                                              if _mutation_result is not None else None),
                                write_may_be_partial=_write_may_be_partial,
                        before=_before_evidence, mutation_evidence=_mutation_evidence,
                            )
                            # The membership layer is authoritative for activation;
                            # the global layer only reports what the panel says about
                            # the account as a whole. Report both, minus any escalation.
                            if _is_v3 and _layers.expected_inbound_ids:
                                verify["observed"]["enable"] = (
                                    _layers.global_enable is not False
                                    and not _layers.disabled_inbound_ids
                                    and not _layers.missing_inbound_ids)
                            # Config fields follow the client-level read when it
                            # answered (it reflects a write sooner than the aggregate
                            # list), while the aggregate remains the fallback.
                            if _layers.global_found:
                                if _layers.global_expiry is not None:
                                    verify["observed"]["expiryTime"] = _layers.global_expiry
                                if _layers.global_total is not None:
                                    verify["observed"]["totalGB"] = _layers.global_total
                            verify["memberships"] = _layers.as_dict()["memberships"]
                            verify["traffic"] = _layers.as_dict()["traffic"]
                            verify["global"] = _layers.as_dict()["global"]
                            verify["config_applied"] = _layers.config_applied
                            verify["activation_config_converged"] = (
                                _layers.activation_converged)
                            verify["runtime_sync_state"] = _layers.runtime_sync_state
                            verify["node_pending"] = _layers.node_pending
                            verify["evidence"] = _layers.evidence
                            verify["reason_codes"] = _layers.reason_codes
                            verify["layer_notes"] = list(_layers.notes)
                            verify["final_state"] = _layers.final_state
                            # The verdict is the FINAL STATE, not a conjunction of
                            # booleans: a panel that reports nodePending committed the
                            # config but has not synchronised it, which is not success
                            # for a customer who is still offline.
                            verify["ok"] = (_layers.final_state
                                            == renew_activation.STATE_APPLIED_ACTIVE)
                            if not verify["ok"]:
                                verify["error"] = (
                                    "activation_pending" if _layers.config_applied
                                    else "renew_result_not_applied_yet")
                            if _layers.final_state:
                                verify["state"] = _layers.final_state
                except Exception as exc:
                    verify["ok"] = False
                    verify["error"] = str(exc)

                # ── Activation-only convergence ───────────────────────────────
                # Only when the config write is confirmed AND the account is no
                # longer depleted: enabling a still-depleted client is a lost race
                # (3x-ui disables it again on the next traffic cycle). The repair
                # touches activation and nothing else - no days, no volume, no gift,
                # no billing, no notification - so repeating it cannot double-charge
                # the customer.
                _depleted_now, _depleted_reason = renew_activation.account_is_still_depleted(
                    _layers if _layers is not None
                    else renew_activation.ActivationLayers(),
                    {"expiryTime": new_expiry, "totalGB": new_volume,
                     "now_ms": int(time.time() * 1000)})
                _repair_calls = {"count": 0}

                _membership_ids = (list(_layers.expected_inbound_ids)
                                   if _layers is not None else None)

                def _activation_repair():
                    _repair_calls["count"] += 1
                    target_client["enable"] = True
                    if _is_v3:
                        # BOTH enable layers: the global client record AND every
                        # attached inbound's copy of this client. Repairing one and
                        # reporting success is how the customer stayed offline.
                        _ok, _resp, _err = v3_enable_client(
                            server, session_obj, email, target_client,
                            capabilities=caps)
                        _members = xui_adapter.v3_enable_client_memberships(
                            server, session_obj, email, _membership_ids)
                        return {'transport_ok': bool(_ok) or _members.get('attempted', False),
                                'panel_success': bool(_ok) and bool(_members.get('ok')),
                                'global_error': _err,
                                'memberships': _members,
                                'error': _err or _members.get('error')}
                    try:
                        _resp = session_obj.post(
                            full_url, json=update_payload,
                            verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
                        return {'transport_ok': True,
                                'panel_success': getattr(_resp, 'status_code', 0) == 200}
                    except Exception as _exc:
                        return {'transport_ok': False, 'panel_success': False,
                                'error': str(_exc)}

                def _reverify():
                    _fresh, _ferr, _ = fetch_inbounds(
                        session_obj, server.host, server.panel_type, force_fresh=True)
                    if _ferr or not _fresh:
                        return renew_activation.analyze_activation(
                            expected={"expiryTime": new_expiry, "totalGB": new_volume,
                                      "inbound_id": inbound_id,
                                      "anchor_ms": _expected_intent.get('anchor_ms')},
                            global_client=None, inbound_ids=[],
                            memberships={}, traffic=None)
                    return _read_activation_layers(
                        email=email,
                        expected={"expiryTime": new_expiry, "totalGB": new_volume,
                                  "inbound_id": inbound_id,
                                  "anchor_ms": _expected_intent.get('anchor_ms'),
                                  "now_ms": int(time.time() * 1000)},
                        caps=caps if _is_v3 else None,
                        server=server, session_obj=session_obj,
                        inbounds=_fresh,
                        # nodePending is a property of the WRITE we just made, not of
                        # a later read: carrying it forward is what keeps "applied but
                        # the node has not caught up" from turning into a charged
                        # success on the repair attempt's own re-read.
                        node_pending=(_mutation_result.node_pending
                                      if _mutation_result is not None else None),
                        before=_before_evidence, mutation_evidence=_mutation_evidence,
                    )

                if (not verify.get("ok")) and verify.get("config_applied") \
                        and not _depleted_now and _is_v3:
                    t_converge0 = time.perf_counter()
                    _layers, _repair_history = renew_activation.converge_activation(
                        verify=_reverify,
                        repair=_activation_repair,
                        attempts=1,
                        initial=_layers,
                        should_repair=lambda _l: (
                            (False, 'the panel reports nodePending: waiting for its '
                                    'node to synchronise rather than writing again')
                            if (_mutation_result is not None
                                and _mutation_result.node_pending)
                            else
                            (True, 'activation not converged')
                            if _l.config_applied and not _l.activation_converged
                            else (False, 'nothing to repair')),
                    )
                    timing["converge_ms"] = int((time.perf_counter() - t_converge0) * 1000)
                    verify["repair_attempts"] = _repair_calls["count"]
                    verify["repair_history"] = _repair_history
                    if _repair_calls["count"]:
                        verify["re_enabled"] = bool(_layers.activation_converged)
                    verify["recheck"] = {
                        "config_applied": _layers.config_applied,
                        "activation_config_converged": _layers.activation_converged,
                        "runtime_sync_state": _layers.runtime_sync_state,
                        "final_state": _layers.final_state,
                    }
                    verify["memberships"] = _layers.as_dict()["memberships"]
                    verify["evidence"] = _layers.evidence
                    verify["reason_codes"] = _layers.reason_codes
                    verify["traffic"] = _layers.as_dict()["traffic"]
                    verify["global"] = _layers.as_dict()["global"]
                    verify["observed"]["enable"] = bool(
                        (_layers.global_enable is not False)
                        and not _layers.disabled_inbound_ids
                        and not _layers.missing_inbound_ids)
                    verify["activation_config_converged"] = _layers.activation_converged
                    verify["runtime_sync_state"] = _layers.runtime_sync_state
                    verify["ok"] = (_layers.final_state
                                    == renew_activation.STATE_APPLIED_ACTIVE)
                    verify["state"] = _layers.final_state
                    verify["final_state"] = _layers.final_state
                    if verify["ok"]:
                        verify["error"] = None
                        verify["re_enabled"] = True
                        app.logger.warning(
                            "Renew converged activation for %s after %d repair attempt(s)",
                            email, _repair_calls["count"])
                    else:
                        verify["error"] = verify.get("error") or "enable_reassert_failed"
                        app.logger.error(
                            "Renew could not converge activation for %s (%s)",
                            email, verify.get("error"))
                elif _depleted_now and not verify.get("ok"):
                    # The write landed but the account is STILL depleted: repairing
                    # activation here would be undone by the panel on its next cycle.
                    verify["error"] = "still_depleted_after_write"
                    verify["layer_notes"] = list(verify.get("layer_notes") or []) + [
                        _depleted_reason or 'the account is still depleted']

                # ── The two facts, separated ──────────────────────────────────
                # config_applied: the panel holds the expiry/quota we asked for.
                # activation: the customer is enabled across every membership.
                # The old code treated them as one boolean and RETURNED here as soon
                # as activation had not converged - before the transaction, the
                # renewal event, the customer text and complete_client_operation()
                # below. An account whose quota and expiry HAD been applied was
                # therefore left in EVE with no financial record and no message, and
                # the operator could not tell whether to charge or to renew again.
                timing["verify_total_ms"] = int((time.perf_counter() - t_verify0) * 1000)
                _final_state = verify.get("final_state")
                _config_applied = bool(verify.get("config_applied") or verify.get("ok"))
                _activation_converged = (
                    _final_state == renew_activation.STATE_APPLIED_ACTIVE)
                if not _final_state:
                    _final_state = (renew_activation.STATE_APPLIED_ACTIVE
                                    if verify.get("ok") else
                                    renew_activation.STATE_PARTIALLY_APPLIED
                                    if verify.get("state") == 'partially_applied'
                               else renew_activation.STATE_UNKNOWN)
                    _activation_converged = (_final_state
                                             == renew_activation.STATE_APPLIED_ACTIVE)
                _runtime_sync = verify.get("runtime_sync_state")

                if not _config_applied:
                    # Genuinely not applied: keep the failure path, but speak in the
                    # machine vocabulary the UI renders (never a bare internal code).
                    _store_renew_result(_renew_lock_key, {"verify": verify})
                    verify["trace"] = _activation_trace_fields(
                        trace_id=renewal_trace_id, strategy=strategy, caps=caps,
                        mutation=_mutation_result, layers=_layers,
                        operation_id=getattr(client_operation, 'id', None),
                        repair_attempts=verify.get("repair_attempts"))
                    app.logger.warning(
                        "Renew not applied (trace=%s, server=%s, email=%s, state=%s): %s",
                        renewal_trace_id, server.id, email, _final_state,
                        verify.get("trace"))
                    return _finish({
                        "success": False,
                        "code": "renew_not_verified",
                        "message_key": ("renew_partially_applied"
                                        if _final_state == renew_activation.STATE_PARTIALLY_APPLIED
                                         else "renew_not_applied" if _final_state == renew_activation.STATE_NOT_APPLIED
                                         else "renew_unknown"),
                        "final_state": _final_state,
                        "config_applied": False,
                        "activation_config_converged": False,
                        "runtime_sync_state": _runtime_sync,
                        "business_finalized": False,
                        "verify": verify,
                    }, 409)

                # The config IS applied. Record the operation state before the
                # business work so a crash in between leaves a resumable operation
                # rather than a silent one.
                try:
                    if client_operation is not None and not _activation_converged:
                        mark_client_operation_activation_pending(
                            client_operation, expected=_expected_intent)
                except Exception:
                    app.logger.exception(
                        "Renew could not mark the operation activation-pending (trace=%s)",
                        renewal_trace_id)

                # The panel holds the intended config, so the FINANCIAL and FACTUAL
                # side is recorded now - exactly once - whether or not the customer is
                # active yet. A retry/Re-check finds the recorded payload and reuses
                # it instead of creating a second transaction.
                _stored_business = None
                try:
                    _stored_business = renew_finalization.stored_business(client_operation)
                except Exception:
                    _stored_business = None
                sender_card = data.get('sender_card', '') or ''
                card_id = data.get('card_id')
                transaction_record = None
                if _stored_business is not None:
                    # Already finalized by an earlier attempt of this same operation.
                    _tx_id = _stored_business.get('transaction_id')
                    if _tx_id:
                        try:
                            transaction_record = db.session.get(Transaction, int(_tx_id))
                        except Exception:
                            transaction_record = None
                    app.logger.info(
                        "Renew operation %s was already finalized; reusing its durable "
                        "record (trace=%s)",
                        getattr(client_operation, 'idempotency_key', None), renewal_trace_id)
                elif is_free or price > 0 or quote['quota_mib']:
                    transaction_record = log_transaction(
                        (payer or user).id, -price if payer else price, 'renew', description[:255],
                        server_id=server.id, sender_card=sender_card, card_id=card_id,
                        category='usage' if payer else 'income', client_email=email,
                        package_name=pkg_name, volume_gb=volume_gb_to_add, days=days_to_add,
                    )


                whatsapp_runtime = _get_whatsapp_runtime_settings()
                _client_comment = (target_client.get('comment') or '') if target_client else ''
                # WhatsApp bot uses its own renew template (falls back to the
                # generic renew copy when no bot template is configured).
                _wa_text = _whatsapp_render_bot_template('renew_success', _renew_tpl_vars, whatsapp_runtime) or copy_text
                # Skip the automated send for reseller-owned accounts whose owner
                # has not enabled WhatsApp automation — don't message their
                # clients from the system number.
                whatsapp_allowed = _whatsapp_automation_allowed_for_account(server.id, email)
                whatsapp_scheduled = bool(
                    whatsapp_allowed
                    and whatsapp_runtime.get('enabled', False)
                    and whatsapp_runtime.get('deployment_region') != 'iran'
                    and whatsapp_runtime.get('trigger_renew_success', False)
                )
                whatsapp_delivery = {
                    'sent': False,
                    'scheduled': whatsapp_scheduled,
                    'reason': None if whatsapp_allowed else 'reseller_automation_disabled',
                }

                # Write through before cancelling stale warnings. A depletion worker
                # may already have classified this account and must see the renewed
                # state during its final pre-dispatch validation.
                # A queued job writes it after its result is stored; until then the
                # lifecycle generation and snapshot-age checks reject the old row.
                #
                # The panel was read back above, so the canonical state travels with
                # the write-through: the browser can patch the card and its search
                # index from this response instead of waiting for a poll (Phase 3).
                mutation = None
                verified_state = None
                # What the panel actually holds now. Once the config was read back and
                # matched, that read is authoritative even while activation is still
                # pending; the values we intended to set are not evidence until then.
                _observed = (verify.get('observed') or {}) if _config_applied else {}
                # config_applied proves the intent for total/expiry, so it fills a
                # field the read omitted. Unknown counters stay None (left untouched).
                _write_total = _observed_int(_observed, 'totalGB', new_volume)
                _write_expiry = _observed_int(_observed, 'expiryTime', new_expiry)
                _write_up = _observed_int(_observed, 'up', 0 if reset_traffic else None)
                _write_down = _observed_int(_observed, 'down', 0 if reset_traffic else None)
                _write_enable = _observed.get('enable') is not False
                if (_observed.get('totalGB') is not None
                        and _observed.get('expiryTime') is not None
                        and _write_up is not None and _write_down is not None):
                    _verified_raw = dict(target_client or {})
                    _verified_raw.update({
                        'email': email,
                        'enable': _write_enable,
                        'totalGB': _write_total,
                        'expiryTime': _write_expiry,
                    })
                    # The observed service state was computed from the global record;
                    # with a disabled membership it would still read as active, so
                    # leave it to the patched row, which carries the observed enable.
                    _state_view = _observed if _write_enable else {}
                    verified_state = verified_state_from_panel(
                        _verified_raw,
                        up=_write_up,
                        down=_write_down,
                        service_state=_state_view.get('service_state'),
                        service_state_label=_state_view.get('service_state_label'),
                        service_state_emoji=_state_view.get('service_state_emoji'),
                        service_state_tag=_state_view.get('service_state_tag'),
                        inbound_id=inbound_id,
                    )
                cache_sync = False
                cache_pending = False
                # Business fact (RFP sections 6-9): the panel write was read back and
                # matched, so this renewal is authoritative. It is recorded here -
                # after verification, before the operation commit - so a failed panel
                # write or read-back can never create a cycle boundary, and a rolled
                # over quota is stored as granted + carried_over instead of one number.
                renewal_event = None
                if _config_applied:
                    try:
                        _granted_volume_bytes = None
                        if reset_traffic:
                            # The traffic counters restart: the whole new cap is granted.
                            _granted_volume_bytes = int(new_volume or 0)
                        elif volume_provided and volume_gb_to_add > 0:
                            _granted_volume_bytes = int(round(volume_gb_to_add * 1024 ** 3))
                        elif not volume_provided:
                            _granted_volume_bytes = 0
                        renewal_event = record_verified_renewal(
                            server_id=server_id,
                            sub_id=final_id or (target_client.get('id') or ''),
                            operation_id=operation_key,
                            email=email,
                            client_uuid=(str(target_client.get('id'))
                                         if target_client.get('id') else None),
                            source=_renewal_source_from_payload(data),
                            days=int(round(days_to_add or 0)),
                            previous_volume_limit_bytes=_previous_volume_limit_bytes,
                            new_volume_limit_bytes=int(new_volume or 0),
                            previous_remaining_bytes=_previous_remaining_bytes,
                            granted_volume_bytes=_granted_volume_bytes,
                            traffic_reset=bool(reset_traffic),
                            previous_expiry_ms=_previous_expiry_ms,
                            new_expiry_ms=int(new_expiry or 0),
                        )
                        from panel.services.machine_events import record_opt_out
                        record_opt_out(server_id, target_client.get('id'), previous_opt_out_comment,
                                       target_client.get('comment'))
                    except Exception:
                        renewal_event = None
                        app.logger.warning(
                            "Renewal event could not be recorded (trace=%s, server_id=%s)",
                            renewal_trace_id, server_id, exc_info=True,
                        )
                try:
                    if not _config_applied:
                        # Unverified (only reachable when a caller disables the
                        # verification gate): fall back to the pre-mutation snapshot,
                        # plus the one intent a reset expresses about the counters.
                        _write_up = 0 if reset_traffic else None
                        _write_down = 0 if reset_traffic else None
                        _write_total = int(target_client.get('totalGB') or 0)
                        _write_expiry = int(target_client.get('expiryTime') or 0)
                        _write_enable = True
                    t_patch0 = time.perf_counter()
                    # A queued job answers first and rewrites the cached block after
                    # the result is stored; a direct call keeps writing it here.
                    after_stored = g.get('after_job_stored') if queued_job else None
                    patch_kwargs = dict(
                        client_uuid=str(target_client.get('id')) if target_client and target_client.get('id') else None,
                        total_gb_bytes=_write_total,
                        expiry_ts=_write_expiry,
                        enable=_write_enable,
                        comment=target_client.get('comment'),
                        up=_write_up,
                        down=_write_down,
                        operation='renew',
                        verified_state=verified_state,
                        inbound_id=inbound_id)
                    if after_stored is None:
                        mutation = patch_cached_client(server_id, email, **patch_kwargs)
                        cache_sync = bool(mutation)
                    else:
                        from panel.jobs.refresh import announce_client_patch  # deferred
                        apply = announce_client_patch(
                            server_id, email, before_wait=0.2, **patch_kwargs)
                        mutation = apply.announced
                        after_stored.append(_deferred_cache_apply(
                            apply, server_id, email, renewal_trace_id))
                        cache_pending = True
                    timing["cache_patch_ms"] = int((time.perf_counter() - t_patch0) * 1000)
                except Exception:
                    app.logger.warning(
                        "Renew cache sync failed (trace=%s, server_id=%s, email=%s)",
                        renewal_trace_id, server_id, email, exc_info=True,
                    )
                t_finish0 = time.perf_counter()

                # SMS automation (GMweb) — non-reseller-owned accounts only; runs
                # in a background thread so it never delays the renew response.
                # The renewal succeeded on the panel and was read back, so the
                # service's notification lifecycle advances from HERE -- never
                # before. That single call advances the durable generation, records
                # a durable invalidation-outbox event, asks the gateway to revoke
                # older reminders, and resets the local cooldowns (below).
                _renewed_identity = (verify.get('observed') or {}).get('id') \
                    or target_client.get('id')
                # ── Customer messaging: only for a fully active account ───────
                # The renewal is APPLIED, but telling the customer "your account is
                # renewed and ready" while activation has not converged is how EVE
                # created the very ticket this change fixes. The stale-reminder
                # cancellation below still runs: a depletion notice that is factually
                # obsolete must not stay queued just because the node is behind.
                _activation_ready = bool(_activation_converged)
                _renewed_identity = (verify.get('observed') or {}).get('id') \
                    or target_client.get('id')
                _fire_cancel_stale_account_sms(
                    server.id, email, reason='renew_success',
                    client=target_client,
                    client_uuid=(str(_renewed_identity) if _renewed_identity else None),
                    event_type='renewal',
                    operation_id=operation_key,
                    correlation_id=renewal_trace_id,
                    observed_state=(verify.get('observed') or {}).get('service_state'),
                )
                if _activation_ready:
                    # The SMS itself is fired further below, once the durable business
                    # payload exists: the confirmation belongs to the OPERATION, so it
                    # must survive this request dying and be sendable later by the
                    # background reconciler if activation converges after the browser
                    # has gone. Telegram is not operation-scoped, so it stays here.
                    # Telegram confirmation for bot-linked customers — reseller-owned
                    # accounts are messaged through the reseller's own bot.
                    try:
                        telegram_runtime = _get_telegram_depletion_settings()
                        _tg_bot, _tg_own = _notification_bot_for_account(server.id, email)
                        _tg_text = _render_text_template(
                            telegram_runtime.get('tpl_renew') or DEFAULT_TG_TPL_RENEW,
                            _renew_tpl_vars,
                        )
                        if (telegram_runtime.get('trigger_renew_success', True)
                                and _tg_own and _tg_bot and (_tg_text or '').strip()):
                            _notify_customer_telegram(_tg_own.customer_id, _tg_text, bot=_tg_bot)
                    except Exception:
                        pass
                else:
                    app.logger.info(
                        "Renew applied but activation is pending for %s; the customer "
                        "success message is withheld (trace=%s, disabled_memberships=%s)",
                        email, renewal_trace_id,
                        (verify.get('memberships') or {}).get('disabled_ids'))
                whatsapp_meta = {
                    'enabled': whatsapp_runtime.get('enabled', False),
                    'deployment_region': whatsapp_runtime.get('deployment_region', 'outside'),
                    'provider': whatsapp_runtime.get('provider', 'baileys'),
                    'trigger_renew_success': whatsapp_runtime.get('trigger_renew_success', False),
                    'blocked_reason': whatsapp_runtime.get('blocked_reason') if not whatsapp_runtime.get('enabled', False) else None,
                    'delivery': whatsapp_delivery,
                    'withheld_until_active': not _activation_ready,
                }

                # Reset send counter + automation cooldown so a renewed account can
                # be messaged again from scratch (both SMS and WhatsApp).
                _clear_message_cooldown(email, server_id)
                if whatsapp_scheduled and _activation_ready:
                    _fire_renew_whatsapp(server.id, email, _wa_text, _client_comment)

                _failed_steps = renew_activation.activation_failures(_layers)
                completed_payload = {
                    "success": True,
                    "copy_text": copy_text,
                    "tpl_vars": _renew_tpl_vars,
                    "verify": verify,
                    "whatsapp": whatsapp_meta,
                    "was_reactivated": _was_disabled,
                    "cache_sync": bool(cache_sync),
                    "final_state": _final_state,
                    "config_applied": True,
                    "activation_config_converged": bool(_activation_converged),
                    "runtime_sync_state": _runtime_sync,
                    "message_key": ("renew_applied_active" if _activation_converged
                                    else "renew_activation_pending"),
                    "business_finalized": True,
                    "sending_allowed": bool(_activation_converged),
                    "activation_pending": not _activation_converged,
                    # The intent is part of the durable answer: a Re-check on another
                    # worker must be able to render deterministic badges without the
                    # Redis cache.
                    "expected": dict(_expected_intent),
                    # Why activation did not converge, per step, so the modal can name
                    # the failing layer instead of saying "Partial".
                    "failed_steps": _failed_steps,
                    "repairable": any(item.get('repairable') for item in _failed_steps),
                }
                if not _activation_converged:
                    # Machine-readable only: the dashboard renders localized text from
                    # `final_state`/`message_key`. The backend must not decide the UI
                    # language, and an internal code must never be the operator copy.
                    completed_payload["code"] = "activation_pending"
                    completed_payload["note"] = (
                        "config_applied; activation is still synchronizing")
                if cache_pending:
                    completed_payload["cache_pending"] = True
                if mutation is not None:
                    # The canonical post-mutation state (null when the panel was not
                    # read back) plus the revision it landed at, for the browser.
                    _mutation_payload = mutation.to_payload()
                    completed_payload["mutation"] = _mutation_payload
                    completed_payload["client_state"] = _mutation_payload["client_state"]
                if renewal_event is not None:
                    # The business fact this request created (redacted: no email).
                    completed_payload["renewal_event"] = renewal_event.to_dict()
                if user.role == 'reseller':
                    completed_payload['remaining_credit'] = user.credit
                try:
                    # Record the durable business facts (transaction id, renewal event
                    # id, customer text) so a Re-check on ANY worker, minutes later,
                    # can return the same answer without the Redis cache.
                    renew_finalization.record_business_result(
                        client_operation,
                        {
                            'transaction_id': getattr(transaction_record, 'id', None),
                            'renewal_event_id': getattr(renewal_event, 'id', None),
                            'copy_text': copy_text,
                            'tpl_vars': _renew_tpl_vars,
                            'client_comment': _client_comment,
                            'was_reactivated': _was_disabled,
                            'final_state': _final_state,
                            'expected': _expected_intent,
                        },
                        final_state=_final_state,
                        config_applied=True,
                        activation_converged=bool(_activation_converged),
                        runtime_sync_state=_runtime_sync)
                except Exception:
                    app.logger.exception(
                        "Renew could not record its durable business result (trace=%s)",
                        renewal_trace_id)
                # ── Customer confirmation ─────────────────────────────────────
                # New requests already dispatched alongside verification. This is
                # the recovery path for older operations that have not scheduled it.
                _sms_result = {'sent': False, 'reason': 'not_attempted'}
                try:
                    if client_operation is not None:
                        _sms_result = renew_notifications.send_renewal_confirmation_once(
                            client_operation,
                            activation_converged=bool(_activation_ready),
                            node_pending=False)
                    elif _activation_ready:
                        # A renewal EVE never recorded an operation for: nothing to
                        # deduplicate against, so send exactly what the old path did.
                        _fire_automation_sms(
                            'renew', server.id, email, RENEW_SMS_TEMPLATE_TYPE,
                            DEFAULT_RENEW_SMS_TEMPLATE, _renew_tpl_vars, _client_comment,
                            server_name=getattr(server, 'name', '') or '')
                        _sms_result = {'sent': True, 'reason': 'no_operation'}
                except Exception:
                    app.logger.exception(
                        "Renew confirmation could not be sent (trace=%s)", renewal_trace_id)
                if _sms_result.get('sent'):
                    completed_payload['customer_sms'] = 'sent'
                elif _activation_ready:
                    completed_payload['customer_sms'] = _sms_result.get('reason')
                # Persist telemetry with the original result, never from a duplicate
                # request whose ORM copy may predate another worker's finalization.
                completed_payload['trace_id'] = renewal_trace_id
                completed_payload['timing'] = dict(timing, total_ms=int(
                    (time.perf_counter() - t0) * 1000), finish_ms=int(
                    (time.perf_counter() - t_finish0) * 1000))
                complete_client_operation(
                    client_operation, completed_payload, transaction_record,
                    # The operation stays resumable while activation has not converged:
                    # the reconciler owns the rest, and the business facts above are
                    # already durable.
                    state=(client_operations_state.STATE_COMPLETED
                           if _activation_converged
                           else client_operations_state.STATE_ACTIVATION_PENDING))
                client_operation_completed = True
                _store_renew_result(_renew_lock_key, {
                    "state": "complete",
                    "operation_id": getattr(client_operation, 'idempotency_key', None),
                    "final_state": _final_state,
                    "copy_text": copy_text,
                    "tpl_vars": _renew_tpl_vars,
                    "verify": verify,
                    "client_comment": _client_comment,
                    "was_reactivated": _was_disabled,
                    "cache_sync": bool(cache_sync),
                })
                return _finish(completed_payload)

            errors.append(f"{template}: {resp.status_code}")
            timing["update_endpoint"] = template
            timing["update_status"] = resp.status_code
            if resp.status_code != 404:
                break

        app.logger.warning("Renew failed for %s: %s", email, '; '.join(errors))
        # Surface the REAL panel error (was a useless generic string), so the UI
        # shows what actually went wrong instead of "Server error (HTTP 400)".
        detail = '; '.join(str(e) for e in errors) or 'Client update failed on the panel'
        if 'duplicate subid' in detail.lower():
            detail += ((' — این اکانت subId تکراری دارد و پنل اجازه‌ی آپدیت نمی‌دهد. در پنل، subId را یکتا کنید و دوباره تمدید کنید.'
                        if panel_is_fa else
                        ' — This account has a duplicate subId, so the panel rejected the update. Make its subId unique in the panel, then retry the renewal.'))
        if 'empty client id' in detail.lower():
            detail += ((' — کلاینت در فهرست این اینباند روی پنل وجود ندارد؛ معمولاً چون چند پنل یک اینباند مشترک روی نود دارند. ممکن است بخشی از تمدید اعمال شده باشد، پس پیش از بررسی اکانت دوباره تمدید نکنید.'
                        if panel_is_fa else
                        ' — The client is missing from that inbound\'s list on the panel, usually because several panels share one node inbound. Part of the renewal may have been applied, so do not renew again before checking the account.'))
        _release_renew_lock(_renew_lock_key, _renew_lock_token)  # failed → allow an immediate retry
        return _finish({"success": False, "error": detail}, 400)
    except Exception as e:
        app.logger.error("Renew error: %s", e)
        _release_renew_lock(_renew_lock_key, _renew_lock_token)  # failed → allow an immediate retry
        return _finish({"success": False, "error": str(e)}, 400)


def _deferred_cache_apply(apply, server_id, email, trace_id):
    """The queued renewal's cache write, run after its job result is stored."""
    def run():
        from app import app  # deferred: app-level helper, avoids circular import
        from panel.jobs.refresh import _request_targeted_cache_repair  # deferred
        started = time.perf_counter()
        try:
            apply(wait_seconds=30.0, deferred=True)
        except Exception:
            _request_targeted_cache_repair(server_id, email)
            raise
        finally:
            app.logger.info(
                'Renew cache apply: trace=%s, server=%s, ms=%d, ok=%s',
                trace_id, server_id, int((time.perf_counter() - started) * 1000), apply.ok)
    return run


@bp.route('/api/client/<int:server_id>/rotate', methods=['POST'])
@login_required
@permission_required('clients.write')
def rotate_client(server_id):
    """Replace a leaked client: disable the old one (uid/link revoked) and create
    a fresh client (new UUID + new subId) carrying over the remaining traffic
    bytes and remaining time."""
    from app import (  # deferred: app-level helper, avoids circular import
        GLOBAL_REFRESH_LOCK, GLOBAL_SERVER_DATA, _add_client_to_inbound, _has_client_access,
        _json_field, _push_full_inbound, _recompute_cached_client, add_cached_client, app,
        build_panel_subscription_url, build_public_subscription_url, fetch_inbounds,
        get_xui_session, invalidate_ownership_cache,
        persist_detected_panel_type, server_is_v3, v3_add_client, v3_update_client,
    )
    user = db.session.get(Admin, session['admin_id'])
    if not user:
        return jsonify({"ok": False, "success": False, "error": "User not found"}), 401

    server = db.session.get(Server, server_id)
    if not server:
        return jsonify({"ok": False, "success": False, "error": "Server not found"}), 404

    try:
        data = request.get_json() or {}
    except Exception:
        return jsonify({"ok": False, "success": False, "error": "Invalid request data"}), 400

    email = (data.get('client_email') or '').strip()
    if not email:
        return jsonify({"ok": False, "success": False, "error": "client_email is required"}), 400

    try:
        if user.role == 'reseller' and not _has_client_access(user, server_id, email):
            return jsonify({"ok": False, "success": False, "error": "Access denied"}), 403
    except Exception as e:
        app.logger.error("Rotate access-check error: %s", e, exc_info=True)
        return jsonify({"ok": False, "success": False, "error": "Server error during access check"}), 500

    # Locate the client in the global cache first (any inbound on this server).
    target_client = None
    cached_client_row = None
    inbound_id = None
    known_emails = set()
    for ib in (GLOBAL_SERVER_DATA.get('inbounds') or []):
        try:
            if int(ib.get('server_id', -1)) != int(server.id):
                continue
        except (ValueError, TypeError):
            continue
        for c in ib.get('clients', []):
            c_email = c.get('email')
            if c_email:
                known_emails.add(c_email)
            if c_email == email and 'raw_client' in c and target_client is None:
                target_client = copy.deepcopy(c['raw_client'])
                cached_client_row = c
                try:
                    inbound_id = int(ib.get('id'))
                except (ValueError, TypeError):
                    inbound_id = None

    session_obj, error = get_xui_session(server)
    if error:
        return jsonify({"ok": False, "success": False, "error": error}), 400

    # Same lock family as renew: a rotate must never overlap a renew (or a second
    # rotate) of the same account — both rewrite the client on the panel.
    _rotate_lock_key = f"renew:lock:{server_id}:{email.lower()}"
    _rotate_lock_token = _acquire_renew_lock(_rotate_lock_key, ttl=45)
    if not _rotate_lock_token:
        return jsonify({"ok": False, "success": False, "code": "rotate_in_progress",
                        "error": "This account is already being rotated/renewed — please wait a moment."}), 409
    _rotate_lock_heartbeat_stop = _start_renew_lock_heartbeat(
        _rotate_lock_key, _rotate_lock_token, ttl=45,
    )

    fetched_inbound_row = None
    try:
        if not target_client:
            # Fallback to fetching from the panel if not in cache
            inbounds, fetch_err, detected_type = fetch_inbounds(session_obj, server.host, server.panel_type)
            if fetch_err:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": "Failed to fetch inbounds"}), 400
            persist_detected_panel_type(server, detected_type)
            for ib in (inbounds or []):
                settings = _json_field(ib.get('settings'), {})
                for c in settings.get('clients', []):
                    c_email = c.get('email')
                    if c_email:
                        known_emails.add(c_email)
                    if c_email == email and target_client is None:
                        target_client = copy.deepcopy(c)
                        fetched_inbound_row = ib
                        try:
                            inbound_id = int(ib.get('id'))
                        except (ValueError, TypeError):
                            inbound_id = None
            if not target_client:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": "Client not found"}), 404

        if inbound_id is None:
            _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
            return jsonify({"ok": False, "success": False, "error": "Could not determine client's inbound"}), 400

        # Merge in traffic/cap fields from the cached row (raw_client often lacks usage).
        if cached_client_row and isinstance(target_client, dict):
            for _field in ('up', 'down'):
                try:
                    _cached_v = int(cached_client_row.get(_field) or 0)
                except Exception:
                    _cached_v = 0
                try:
                    _cur_v = int(target_client.get(_field) or 0)
                except Exception:
                    _cur_v = 0
                if _cached_v > _cur_v:
                    target_client[_field] = _cached_v
            try:
                if target_client.get('totalGB') in (None, '', 0) and cached_client_row.get('totalGB') not in (None, ''):
                    target_client['totalGB'] = cached_client_row.get('totalGB')
            except Exception:
                pass
            try:
                if target_client.get('expiryTime') in (None, '', 0) and cached_client_row.get('expiryTimestamp') not in (None, ''):
                    target_client['expiryTime'] = cached_client_row.get('expiryTimestamp')
            except Exception:
                pass

        # ── Snapshot remaining quota ──
        try:
            current_total_bytes = int(target_client.get('totalGB') or 0)
        except (TypeError, ValueError):
            current_total_bytes = 0
        try:
            used_bytes = max(0, int(target_client.get('up') or 0) + int(target_client.get('down') or 0))
        except (TypeError, ValueError):
            used_bytes = 0
        # 0 totalGB = unlimited → stays unlimited (0)
        remaining_bytes = max(0, current_total_bytes - used_bytes) if current_total_bytes > 0 else 0

        try:
            current_expiry_ms = int(target_client.get('expiryTime') or 0)
        except (TypeError, ValueError):
            current_expiry_ms = 0
        now_ms = int(time.time() * 1000)
        if current_expiry_ms > 0:
            remaining_ms = max(0, current_expiry_ms - now_ms)
            new_expiry_ms = now_ms + remaining_ms
            remaining_days = remaining_ms // 86400000
        elif current_expiry_ms < 0:
            # start-after-first-use pending form → preserve as-is
            new_expiry_ms = current_expiry_ms
            remaining_days = (-current_expiry_ms) // 86400000
        else:
            # 0 = unlimited expiry → stays unlimited
            new_expiry_ms = 0
            remaining_days = None

        # ── New email: <base>_vN with N above any existing suffix on this server ──
        base_email = re.sub(r'_v\d+$', '', email)
        _max_v = 1
        for _e in known_emails:
            _m = re.match(r'^(.*)_v(\d+)$', _e or '')
            if _m and _m.group(1) == base_email:
                try:
                    _max_v = max(_max_v, int(_m.group(2)))
                except (TypeError, ValueError):
                    pass
        new_email = f"{base_email}_v{_max_v + 1}"
        while new_email in known_emails:
            _max_v += 1
            new_email = f"{base_email}_v{_max_v + 1}"

        # ── Disable the old client with a documentation comment ──
        old_comment = (target_client.get('comment') or '').strip()
        rotate_note = f"rotated -> {new_email} (uid/link revoked)"
        disabled_client = copy.deepcopy(target_client)
        disabled_client['enable'] = False
        disabled_client['comment'] = f"{old_comment} | {rotate_note}" if old_comment else rotate_note

        _is_v3 = server_is_v3(server)
        if _is_v3:
            ok, _vr, verr = v3_update_client(server, session_obj, email, disabled_client)
            if not ok:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": f"v3 disable failed: {verr}"}), 502
        else:
            # Legacy/SS: no per-client disable endpoint — push the full inbound.
            if fetched_inbound_row is None:
                _ibs_fresh, _fe, _ = fetch_inbounds(session_obj, server.host, server.panel_type)
                if not _fe:
                    for _ib in (_ibs_fresh or []):
                        if _ib.get('id') == inbound_id:
                            fetched_inbound_row = _ib
                            break
            if fetched_inbound_row is None:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": "Could not fetch full inbound for update"}), 502
            _full_settings = _json_field(fetched_inbound_row.get('settings'), {})
            _full_settings['clients'] = [
                disabled_client if c.get('email') == email else c
                for c in _full_settings.get('clients', [])
            ]
            _ok_push, _push_err = _push_full_inbound(server, session_obj, fetched_inbound_row, _full_settings)
            if not _ok_push:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": f"Disable failed: {_push_err}"}), 502

        # ── Create the replacement client ──
        _is_shadowsocks_no_id = 'id' not in target_client
        new_sub_id = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
        new_client = {
            "email": new_email,
            "comment": f"rotated from {email} | uid/link replaced",
            "enable": True,
            "expiryTime": new_expiry_ms,
            "totalGB": remaining_bytes,
            "subId": new_sub_id,
            "limitIp": target_client.get('limitIp', 0),
            "flow": target_client.get('flow', ''),
            "tgId": target_client.get('tgId', ''),
            "reset": target_client.get('reset', 0),
        }
        if not _is_shadowsocks_no_id:
            new_client["id"] = str(uuid.uuid4())
        new_client_uuid = new_client.get('id') or ''

        if _is_v3:
            ok, _vr, verr = v3_add_client(server, session_obj, new_client, [inbound_id])
            if not ok:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": f"v3 add failed: {verr}"}), 502
        else:
            _ok_add, _add_err = _add_client_to_inbound(server, session_obj, fetched_inbound_row, new_client)
            if not _ok_add:
                _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
                return jsonify({"ok": False, "success": False, "error": f"Add failed: {_add_err}"}), 502

        # ── Ownership rows ──
        old_uuid = str(target_client.get('id') or '')
        now_utc = datetime.utcnow()
        try:
            old_so = None
            if old_uuid:
                old_so = ServiceOwnership.query.filter_by(
                    server_id=server.id, client_uuid=old_uuid).first()
            if old_so is None:
                old_so = ServiceOwnership.query.filter_by(
                    server_id=server.id, client_email_snapshot=email, revoked_at=None).first()
            if old_so is not None:
                old_so.revoked_at = now_utc
                db.session.add(ServiceOwnership(
                    customer_id=old_so.customer_id,
                    server_id=server.id,
                    client_uuid=new_client_uuid or new_email,
                    client_email_snapshot=new_email,
                    reseller_id=old_so.reseller_id,
                    verification_method=old_so.verification_method,
                    verified_by_admin_id=old_so.verified_by_admin_id,
                    verified_at=old_so.verified_at,
                ))
            # ClientOwnership has no revoke field — point it at the new identity.
            co_query = ClientOwnership.query.filter_by(server_id=server.id, client_email=email)
            for co in co_query.all():
                co.client_email = new_email
                co.client_uuid = new_client_uuid or co.client_uuid
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.error("Rotate ownership update failed for %s: %s", email, e, exc_info=True)
            _release_renew_lock(_rotate_lock_key, _rotate_lock_token)
            return jsonify({"ok": False, "success": False, "error": "Rotated on panel, but ownership update failed"}), 500

        invalidate_ownership_cache()
        add_cached_client(server.id, [inbound_id], new_client)
        # Mark the old client disabled in the cache too.
        try:
            if cached_client_row is not None:
                with GLOBAL_REFRESH_LOCK:
                    cached_client_row.setdefault('raw_client', {})
                    cached_client_row['raw_client']['enable'] = False
                    cached_client_row['raw_client']['comment'] = disabled_client['comment']
                    _recompute_cached_client(cached_client_row)
        except Exception:
            pass

        # ── New subscription links ──
        final_id = new_sub_id or new_client_uuid
        sub_url = build_panel_subscription_url(server, final_id)
        dash_sub_url = build_public_subscription_url(
            server.id, final_id, request.url_root,
        )

        remaining_gb = None
        if current_total_bytes > 0:
            remaining_gb = round(remaining_bytes / float(1024 * 1024 * 1024), 2)

        return jsonify({
            "ok": True,
            "success": True,
            "new_email": new_email,
            "sub_url": sub_url,
            "dash_sub_url": dash_sub_url,
            "remaining_days": remaining_days,
            "remaining_gb": remaining_gb,
        })
    except Exception as e:
        app.logger.error("Rotate error for %s: %s", email, e, exc_info=True)
        _release_renew_lock(_rotate_lock_key, _rotate_lock_token)  # failed → allow an immediate retry
        return jsonify({"ok": False, "success": False, "error": str(e)}), 400
    finally:
        if _rotate_lock_heartbeat_stop is not None:
            _rotate_lock_heartbeat_stop.set()


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/<email>/renew/verify', methods=['POST'])
@login_required
@permission_required('clients.read')
@serialize_account_mutation
def verify_renew_client(server_id, inbound_id, email):
    """Re-check a renewal: the same state machine the renew route drives.

    Input is the OPERATION first, not a set of expected values typed by a browser:

      {"operation_id": "renew-<uuid>",            # durable, authoritative
       "expected_expiryTime": <ms>,               # legacy/backward compatible
       "expected_totalGB": <bytes>,
       "expected_enable": true,
       "awaiting_result": <bool>}

    The operation row carries the intended state that was persisted BEFORE the panel
    write, so this endpoint works after the 180-second Redis result expired, on a
    different worker, or after a Redis restart. ``renew_result_unavailable`` is now
    reachable only when neither the operation nor the cache knows anything - i.e. for
    a renewal this EVE never recorded.
    """
    from app import (  # deferred: app-level helper, avoids circular import
        _has_client_access, _v3_sanitize_email, app, fetch_inbounds, find_client,
        get_xui_session, patch_cached_client, persist_detected_panel_type, server_is_v3,
        v3_enable_client, _v3_get_client,
    )
    trace_id = secrets.token_hex(4)
    t0 = time.perf_counter()

    def _finish(payload: dict, status_code: int = 200):
        try:
            payload.setdefault('timing', {})
            payload['timing']['total_ms'] = int((time.perf_counter() - t0) * 1000)
        except Exception:
            payload.setdefault('timing', {})
            payload['timing']['total_ms'] = None
        payload.setdefault('trace_id', trace_id)
        return jsonify(payload), status_code

    user = db.session.get(Admin, session.get('admin_id'))
    if not user:
        return _finish({'success': False, 'error': 'User not found'}, 401)

    server = Server.query.get_or_404(server_id)

    try:
        data = request.get_json() or {}
    except Exception:
        data = {}

    expected_expiry = data.get('expected_expiryTime', None)
    expected_total = data.get('expected_totalGB', None)
    expected_enable = data.get('expected_enable', True)
    awaiting_result = bool(data.get('awaiting_result', False))
    # "Force Enable": the operator explicitly asked for the enable steps to run
    # again. It never unlocks anything the automatic path refuses (a depleted
    # account, or a config the panel never applied) - it retries the enable layers
    # once more and reports exactly which one is still failing.
    force_enable = bool(data.get('force_enable', False))
    requested_operation_id = str(data.get('operation_id') or '').strip()
    try:
        expected_expiry = None if expected_expiry is None else int(expected_expiry)
    except Exception:
        expected_expiry = None
    try:
        expected_total = None if expected_total is None else int(expected_total)
    except Exception:
        expected_total = None
    if isinstance(expected_enable, str):
        expected_enable = expected_enable.strip().lower() not in {'0', 'false', 'no', 'off'}
    else:
        expected_enable = bool(expected_enable)

    # Access control for resellers
    if user.role == 'reseller':
        if not _has_client_access(user, server_id, email, inbound_id=inbound_id):
            return _finish({'success': False, 'error': 'Access denied'}, 403)

    # ── The durable operation is the source of truth ──────────────────────────
    # It is loaded by operation id (the same account can be renewed many times, so
    # (server, email) cannot identify one renewal) and it must belong to this admin,
    # this server and this account.
    operation = None
    operation_denied = False
    _conversion_anchor = None
    if requested_operation_id:
        try:
            operation = load_client_operation(requested_operation_id, action='renew')
        except Exception:
            operation = None
        if operation is not None:
            email_l = (email or '').strip().lower()
            owner_ok = (operation.admin_id == user.id) or bool(getattr(user, 'is_superadmin', False))
            scope_ok = (operation.server_id == server_id
                        and (operation.client_email or '').strip().lower() == email_l)
            if not (owner_ok and scope_ok):
                return _finish({
                    'success': False,
                    'code': 'operation_not_found',
                    'error': 'This renewal operation does not belong to this account',
                }, 403)
        else:
            operation_denied = True
    if operation is not None:
        if operation.state in ('revoking', 'revoked'):
            return _finish({'success': False, 'code': 'operation_reversed'}, 409)
        _op_expected = operation_expected(operation)
        expected_expiry = _op_expected.get('expiryTime')
        expected_total = _op_expected.get('totalGB')
        # The instant this renewal was written. A delayed-start expiry may have been
        # converted to an absolute deadline anchored there, so it is the reference a
        # much later Re-check must still compare against.
        _conversion_anchor = _op_expected.get('anchor_ms')
        if _conversion_anchor is None:
            # Operations recorded before the anchor existed: their last update is
            # the closest durable timestamp to the write. A drifted anchor can only
            # cause a mismatch, never a false match.
            try:
                _conversion_anchor = int(operation.updated_at.timestamp() * 1000)
            except Exception:
                _conversion_anchor = None
        if 'enable' in _op_expected and expected_enable is True:
            expected_enable = bool(_op_expected.get('enable', True))
        # An operation exists, so this is NOT an "unknown expectation" case: the
        # awaiting flag must not downgrade it to the Redis-only path.
        if expected_expiry is not None or expected_total is not None:
            awaiting_result = awaiting_result and not _op_expected
    elif operation_denied and requested_operation_id:
        return _finish({'success': False, 'final_state': renew_activation.STATE_UNKNOWN,
                        'code': 'operation_not_found', 'business_finalized': False}, 404)
        # A supplied id that resolves to nothing is a stale browser, not a systemic
        # failure: fall through to the legacy/cache path and say so in the payload.
        app.logger.info("Re-check for unknown operation %s (trace=%s)",
                        requested_operation_id, trace_id)

    t_login0 = time.perf_counter()
    session_obj, error = get_xui_session(server)
    login_ms = int((time.perf_counter() - t_login0) * 1000)
    if error:
        return _finish({'success': False, 'error': error, 'timing': {'login_ms': login_ms}}, 400)

    verify = {
        'attempted': True,
        'ok': None,
        'error': None,
        'expected': {
            'expiryTime': expected_expiry,
            'totalGB': expected_total,
            'enable': expected_enable,
        },
        'observed': {'expiryTime': None, 'totalGB': None, 'enable': None},
        'checks': {},
        'state': 'checking',
    }

    renew_lock_key = f"renew:lock:{server_id}:{(email or '').strip().lower()}"

    try:
        t_v0 = time.perf_counter()
        caps, caps_reason = panel_capabilities.capabilities_for(server, session_obj)
        is_v3 = caps.client_api_family == panel_capabilities.CLIENT_API_FIRST_CLASS
        verify['strategy'] = panel_capabilities.select_renew_strategy(caps).value
        verify['capabilities'] = caps.as_dict()
        if caps_reason:
            verify['degraded_reason'] = caps_reason
        inbounds, fetch_err, detected_type = fetch_inbounds(
            session_obj, server.host, server.panel_type, force_fresh=True,
        )
        verify_fetch_ms = int((time.perf_counter() - t_v0) * 1000)
        persist_detected_panel_type(server, detected_type)
        if fetch_err or not inbounds:
            verify['ok'] = False
            verify['error'] = fetch_err or 'verify_fetch_failed'
            return _finish({'success': True, 'verify': verify, 'timing': {'login_ms': login_ms, 'verify_fetch_ms': verify_fetch_ms}})

        v_client, _ = find_client(inbounds, inbound_id, email)
        if is_v3:
            _clean = _v3_sanitize_email(email)
            if _clean and _clean != email and not v_client:
                v_client, _ = find_client(inbounds, inbound_id, _clean)
                if v_client:
                    email = _clean

        # ── Layered Re-check ──────────────────────────────────────────────────
        # Re-check reports what EACH layer says, and the verdict is the conjunction:
        # the config fields, the global client's enable flag, every attached inbound
        # membership's enable flag, and the traffic row. A global enable=true with one
        # disabled membership is NOT "applied" — that collapse is what let a customer
        # stay offline while the panel showed the renewal as successful.
        _cached_result = _load_renew_result(renew_lock_key) or {}
        _cached_verify = (_cached_result or {}).get('verify') or {}
        if operation is None and not requested_operation_id:
            _cached_expected = _cached_verify.get('expected') or _cached_result.get('expected') or {}
            if expected_expiry is None:
                expected_expiry = _cached_expected.get('expiryTime')
            if expected_total is None:
                expected_total = _cached_expected.get('totalGB')
            verify['expected'].update(expiryTime=expected_expiry, totalGB=expected_total)
        _node_pending = None  # Re-check must not replay a historical nodePending flag.
        _layers = _read_activation_layers(
            email=email,
            expected={'expiryTime': expected_expiry, 'totalGB': expected_total,
                      'inbound_id': inbound_id,
                      'anchor_ms': _conversion_anchor,
                      'now_ms': int(time.time() * 1000)},
            caps=caps if is_v3 else None,
            server=server, session_obj=session_obj, inbounds=inbounds,
            node_pending=_node_pending,
            fallback_client=v_client,
            before=operation_context(operation).get('before_evidence'),
            mutation_evidence=operation_context(operation).get('mutation_evidence'),
        )
        if not _layers.global_found and v_client:
            # The global read failed but the inbound row exists: keep that as the
            # observed config so Re-check still answers for legacy panels.
            _layers.global_found = True
            _layers.global_enable = bool(v_client.get('enable', True))
            try:
                _layers.global_expiry = int(v_client.get('expiryTime') or 0)
                _layers.global_total = int(v_client.get('totalGB') or 0)
            except (TypeError, ValueError):
                pass
            _layers = renew_activation.classify_layers(
                _layers,
                expected={'expiryTime': expected_expiry, 'totalGB': expected_total,
                          'inbound_id': inbound_id,
                          'anchor_ms': _conversion_anchor,
                          'now_ms': int(time.time() * 1000)})
        if not _layers.global_found:
            verify['ok'] = False
            verify['final_state'] = renew_activation.STATE_UNKNOWN
            verify['evidence'] = _layers.evidence
            verify['reason_codes'] = _layers.reason_codes
            verify['error'] = 'client_not_found'
            verify['memberships'] = _layers.as_dict()['memberships']
            client_operations_state.record_client_operation_verification(operation, {'verify': verify,
                'final_state': renew_activation.STATE_UNKNOWN, 'sending_allowed': False})
            return _finish({'success': True, 'verify': verify,
                            'timing': {'login_ms': login_ms,
                                       'verify_fetch_ms': verify_fetch_ms}})

        verify['observed']['expiryTime'] = _layers.global_expiry
        verify['observed']['totalGB'] = _layers.global_total
        verify['observed']['enable'] = bool(
            _layers.global_enable is not False
            and not _layers.disabled_inbound_ids
            and not _layers.missing_inbound_ids)
        verify['global'] = _layers.as_dict()['global']
        verify['evidence'] = _layers.evidence
        verify['reason_codes'] = _layers.reason_codes
        verify['memberships'] = _layers.as_dict()['memberships']
        verify['traffic'] = _layers.as_dict()['traffic']
        verify['config_applied'] = _layers.config_applied
        verify['activation_config_converged'] = _layers.activation_converged
        verify['runtime_sync_state'] = _layers.runtime_sync_state
        verify['node_pending'] = _layers.node_pending
        verify['final_state'] = _layers.final_state
        verify['layer_notes'] = list(_layers.notes)

        # Re-check is also a bounded, activation-only repair: it must never re-send
        # days, volume, a gift or a traffic reset (that would double-charge), and it
        # must not enable a client that is still depleted (the panel would disable it
        # again on its next traffic cycle).
        if force_enable and (not is_v3 or not _layers.config_applied):
            # Say WHY an explicit repair was refused instead of silently doing nothing.
            verify['force_enable_refused'] = (
                'config_not_applied' if is_v3 and not _layers.config_applied
                else 'activation_not_repairable')
        if is_v3 and not _layers.activation_converged and _layers.config_applied:
            verify['forced'] = bool(force_enable)
            _depleted, _depleted_reason = renew_activation.account_is_still_depleted(
                _layers, {'expiryTime': _layers.global_expiry,
                          'totalGB': _layers.global_total,
                          'now_ms': int(time.time() * 1000)})
            if _depleted:
                verify['layer_notes'] = list(verify['layer_notes']) + [
                    _depleted_reason or 'the account is still depleted']
            else:
                repair_client = dict(v_client or {'email': email, 'id': email})
                repair_client['enable'] = True
                repair_client['expiryTime'] = _layers.global_expiry
                repair_client['totalGB'] = _layers.global_total
                _repair_calls = {'count': 0}

                _membership_ids = list(_layers.expected_inbound_ids)

                def _repair():
                    _repair_calls['count'] += 1
                    # Both enable layers, exactly as the background reconciler does:
                    # a Re-check that repaired only the global record left the
                    # customer's inbounds disabled and reported the renewal pending
                    # forever.
                    _ok, _response, _error = v3_enable_client(
                        server, session_obj, email, repair_client, capabilities=caps)
                    _members = xui_adapter.v3_enable_client_memberships(
                        server, session_obj, email, _membership_ids)
                    return {'transport_ok': bool(_ok) or _members.get('attempted', False),
                            'panel_success': bool(_ok) and bool(_members.get('ok')),
                            'global_error': _error,
                            'memberships': _members,
                            'error': _error or _members.get('error')}

                def _reverify():
                    _fresh, _ferr, _ = fetch_inbounds(
                        session_obj, server.host, server.panel_type, force_fresh=True)
                    if _ferr or not _fresh:
                        return _layers
                    return _read_activation_layers(
                        email=email,
                        expected={'expiryTime': expected_expiry, 'totalGB': expected_total,
                                  'inbound_id': inbound_id,
                                  'anchor_ms': _conversion_anchor,
                                  'now_ms': int(time.time() * 1000)},
                        caps=caps, server=server, session_obj=session_obj,
                inbounds=_fresh, node_pending=_node_pending,
                before=operation_context(operation).get('before_evidence'),
                mutation_evidence=operation_context(operation).get('mutation_evidence'))

                _layers, _history = renew_activation.converge_activation(
                    verify=_reverify, repair=_repair, attempts=4 if force_enable else 3,
                    initial=_layers, sleep=lambda _n: time.sleep(0.4))
                verify['repair_attempts'] = _repair_calls['count']
                verify['repair_history'] = _history
                verify['re_enabled'] = bool(_layers.activation_converged)
                verify['observed']['enable'] = bool(
                    _layers.global_enable is not False
                    and not _layers.disabled_inbound_ids
                    and not _layers.missing_inbound_ids)
                verify['global'] = _layers.as_dict()['global']
                verify['evidence'] = _layers.evidence
                verify['reason_codes'] = _layers.reason_codes
                verify['memberships'] = _layers.as_dict()['memberships']
                verify['traffic'] = _layers.as_dict()['traffic']
                verify['config_applied'] = _layers.config_applied
                verify['activation_config_converged'] = _layers.activation_converged
                verify['runtime_sync_state'] = _layers.runtime_sync_state
                verify['final_state'] = _layers.final_state
                verify['layer_notes'] = list(_layers.notes)
                if _repair_calls['count'] and not _layers.activation_converged:
                    verify['enable_repair_error'] = (
                        'activation did not converge after %d repair attempt(s)'
                        % _repair_calls['count'])

        completed_result = _load_renew_result(renew_lock_key)
        completed_verify = (completed_result or {}).get('verify') or {}
        completed_expected = completed_verify.get('expected') or {}
        # The durable operation outranks the cache: it was written before the panel
        # write, it survives Redis, and it is the same record the renew route used.
        _op_stored = renew_finalization.stored_business(operation) if operation is not None else None
        if _op_stored:
            for key in ('copy_text', 'tpl_vars', 'client_comment', 'was_reactivated'):
                if _op_stored.get(key) is not None:
                    completed_result = completed_result or {}
                    completed_result[key] = _op_stored.get(key)
            _stored_expected = _op_stored.get('expected') or operation_expected(operation)
            if _stored_expected:
                completed_expected = _stored_expected
        elif operation is not None and not completed_expected:
            completed_expected = operation_expected(operation)

        def _set_check(name, expected, observed):
            extra = {}
            if expected is None:
                status = 'unknown'
                matches = None
            elif name == 'expiryTime':
                # Expiry is compared through the representation-aware helper: a
                # delayed-start value the panel turned into a deadline is a match,
                # and the raw numbers of the two forms are never equal.
                comparison = renew_activation.normalize_expiry(
                    expected, observed, anchor_ms=_conversion_anchor,
                    now_ms=int(time.time() * 1000))
                # An unreadable observed value is NOT a match: leaving it None would
                # drop the expiry out of the conjunction below and let the other two
                # fields declare a not-verified renewal "applied".
                matches = comparison['matched'] is True
                status = 'applied' if matches else 'not_applied'
                extra = {'mode': comparison['mode'],
                         'target': comparison['target_ms'],
                         'difference_ms': comparison['difference_ms']}
            else:
                matches = observed == expected
                status = 'applied' if matches else 'not_applied'
            verify['checks'][name] = {
                'expected': expected,
                'observed': observed,
                'matches': matches,
                'status': status,
                **extra,
            }
            return matches

        # A duplicate/while-running request uses the expected state persisted
        # before the panel write.  Always return per-field truth from 3x-ui;
        # callers must not collapse a partial result back to a generic spinner.
        if awaiting_result:
            cached_expiry = completed_expected.get('expiryTime')
            cached_total = completed_expected.get('totalGB')
            cached_enable = bool(completed_expected.get('enable', True))
            if (cached_expiry is None and cached_total is None):
                # Nothing anywhere knows what this renewal asked for. With the durable
                # operation this is now reachable only for a renewal EVE never
                # recorded (an old browser session talking to a pruned row), never for
                # a healthy renewal whose operation exists.
                verify['ok'] = False
                verify['error'] = 'renew_result_unavailable'
                verify['state'] = 'observed_without_expected'
                _set_check('expiryTime', None, verify['observed']['expiryTime'])
                _set_check('totalGB', None, verify['observed']['totalGB'])
                _set_check('enable', True, verify['observed']['enable'])
            else:
                cached_expiry = None if cached_expiry is None else int(cached_expiry)
                cached_total = None if cached_total is None else int(cached_total)
                ok_exp = _set_check('expiryTime', cached_expiry, verify['observed']['expiryTime'])
                ok_vol = _set_check('totalGB', cached_total, verify['observed']['totalGB'])
                ok_enable = _set_check('enable', cached_enable, verify['observed']['enable'])
                verify['expected'] = {
                    'expiryTime': cached_expiry,
                    'totalGB': cached_total,
                    'enable': cached_enable,
                }
                known_matches = [value for value in (ok_exp, ok_vol, ok_enable) if value is not None]
                verify['ok'] = bool(known_matches and all(known_matches))
                applied_count = sum(value is True for value in known_matches)
                if verify['ok']:
                    verify['state'] = 'applied'
                elif applied_count:
                    verify['state'] = 'partially_applied'
                else:
                    verify['state'] = 'not_applied'
                if not verify['ok']:
                    verify['error'] = 'renew_result_not_applied_yet'
        elif expected_expiry is None and expected_total is None:
            ok_enable = _set_check('enable', expected_enable, verify['observed']['enable'])
            verify['ok'] = ok_enable is True
            verify['state'] = 'applied' if verify['ok'] else 'not_applied'
        else:
            ok_exp = _set_check('expiryTime', expected_expiry, verify['observed']['expiryTime'])
            ok_vol = _set_check('totalGB', expected_total, verify['observed']['totalGB'])
            ok_enable = _set_check('enable', expected_enable, verify['observed']['enable'])
            known_matches = [value for value in (ok_exp, ok_vol, ok_enable) if value is not None]
            verify['ok'] = bool(known_matches and all(known_matches))
            applied_count = sum(value is True for value in known_matches)
            verify['state'] = ('applied' if verify['ok'] else
                               'partially_applied' if applied_count else 'not_applied')

        # The field checks above answer "are the numbers what we asked for". They
        # cannot answer "is this customer actually active across every inbound", so
        # the layered verdict is folded in: a renewal whose expiry/quota match while a
        # membership or the node is not active is NOT `applied`, and Re-check must not
        # report it as one (that is how it previously said ok=true for a client that
        # stayed offline). `final_state` carries the new vocabulary; `state` keeps the
        # legacy words for existing callers.
        if _layers is not None:
            _layered_ok = (_layers.final_state
                           == renew_activation.STATE_APPLIED_ACTIVE)
            if verify.get('ok') and not _layered_ok:
                verify['ok'] = False
                verify['error'] = verify.get('error') or (
                    'activation_pending' if _layers.config_applied
                    else 'renew_result_not_applied_yet')
                verify['state'] = ('partially_applied' if _layers.config_applied
                                   else 'not_applied')
            verify['final_state'] = _layers.final_state

        cache_sync = None
        mutation = None
        if verify.get('ok'):
            try:
                mutation = patch_cached_client(
                    server_id, email,
                    client_uuid=str(v_client.get('id')) if v_client.get('id') else None,
                    total_gb_bytes=verify['observed']['totalGB'],
                    expiry_ts=verify['observed']['expiryTime'],
                    enable=verify['observed']['enable'],
                    comment=v_client.get('comment'),
                    operation='verify',
                    verified_state=verified_state_from_panel(
                        v_client,
                        up=int(verify['observed'].get('up') or 0),
                        down=int(verify['observed'].get('down') or 0),
                        service_state=verify['observed'].get('service_state'),
                        service_state_label=verify['observed'].get('service_state_label'),
                        service_state_emoji=verify['observed'].get('service_state_emoji'),
                        service_state_tag=verify['observed'].get('service_state_tag'),
                        inbound_id=inbound_id),
                    inbound_id=inbound_id,
                )
                cache_sync = bool(mutation)
            except Exception:
                cache_sync = False
                app.logger.warning(
                    "Renew verify cache repair failed (trace=%s, server_id=%s, email=%s)",
                    trace_id, server_id, email, exc_info=True,
                )

        payload = {'success': True, 'verify': verify, 'cache_sync': bool(cache_sync),
                   'timing': {'login_ms': login_ms, 'verify_fetch_ms': verify_fetch_ms}}
        if mutation is not None:
            payload['mutation'] = mutation.to_payload()
            payload['client_state'] = payload['mutation']['client_state']
        # Machine state for the UI. The dashboard renders its own localized text from
        # `final_state`/`message_key`; internal codes stay in `verify.error` for the
        # diagnostic line only.
        _state_for_ui = verify.get('final_state') or (
            renew_activation.STATE_APPLIED_ACTIVE if verify.get('ok') else
            renew_activation.STATE_PARTIALLY_APPLIED
            if verify.get('state') == 'partially_applied' else
            renew_activation.STATE_UNKNOWN)
        payload['final_state'] = _state_for_ui
        payload['config_applied'] = bool(verify.get('config_applied') or verify.get('ok'))
        payload['activation_config_converged'] = bool(
            verify.get('activation_config_converged')
            or _state_for_ui == renew_activation.STATE_APPLIED_ACTIVE)
        payload['runtime_sync_state'] = verify.get('runtime_sync_state')
        # WHICH step is still failing, in machine-readable form: the dashboard says
        # "Membership is still disabled in inbounds 5, 10, 17" instead of the vague
        # "Partial", and only offers Force Enable when an enable step can fix it.
        payload['failed_steps'] = renew_activation.activation_failures(_layers)
        payload['repairable'] = any(item.get('repairable')
                                    for item in payload['failed_steps'])
        payload['message_key'] = {
            renew_activation.STATE_APPLIED_ACTIVE: 'renew_applied_active',
            renew_activation.STATE_ACTIVATION_PENDING: 'renew_activation_pending',
            renew_activation.STATE_PARTIALLY_APPLIED: 'renew_partially_applied',
            renew_activation.STATE_NOT_APPLIED: 'renew_not_applied',
            renew_activation.STATE_AUTH_DEGRADED: 'renew_auth_degraded',
        }.get(_state_for_ui, 'renew_unknown')
        _durable = renew_finalization.public_business_view(operation) if operation is not None else {}
        payload['business_finalized'] = bool(_durable.get('business_finalized'))
        payload['sending_allowed'] = bool(payload['business_finalized'] and
                                          _state_for_ui == renew_activation.STATE_APPLIED_ACTIVE)
        if operation is not None:
            payload['operation_id'] = operation.idempotency_key
        if _durable:
            payload.setdefault('expected', _durable.get('expected'))
        # The customer text is durable: it is returned whenever the business fact was
        # recorded, which is now independent of activation. `Send to Client` decides
        # on `final_state`, not on whether the text exists.
        _copy_source = _durable if operation is not None else None
        if _copy_source:
            payload.update({
                'copy_text': (_copy_source or {}).get('copy_text') or '',
                'tpl_vars': (_copy_source or {}).get('tpl_vars') or {},
                'client_comment': (_copy_source or {}).get('client_comment') or '',
                'was_reactivated': bool((_copy_source or {}).get('was_reactivated', False)),
            })
        # A config-applied/pending operation is a real progress state: make sure the
        # caller can drive the same state machine from here (activation repair runs
        # inside the layered verification above), and mark the operation completed
        # once it has converged.
        if operation is not None and _state_for_ui == renew_activation.STATE_APPLIED_ACTIVE and _durable.get('business_finalized'):
            try:
                renew_finalization.mark_activation_converged(
                    operation, payload={'runtime_sync_state': verify.get('runtime_sync_state')})
            except Exception:
                app.logger.exception("Re-check could not complete operation %s",
                                     operation.idempotency_key)
        if operation is not None and not _durable.get('business_finalized'):
            operation.state = client_operations_state.STATE_NEEDS_RECONCILIATION
        # Re-check is a first-class observer of convergence: the operator may be
        # pressing it precisely because the panel took longer than the request. The
        # confirmation is operation-scoped, so it is sent here exactly once even
        # when the original request withheld it.
        if operation is not None:
            try:
                _confirm = renew_notifications.send_renewal_confirmation_once(
                    operation,
                    activation_converged=bool(payload['activation_config_converged']),
                    node_pending=bool(verify.get('node_pending')))
                payload['customer_sms'] = ('sent' if _confirm.get('sent')
                                           else _confirm.get('reason'))
            except Exception:
                app.logger.exception("Re-check could not send the confirmation for %s",
                                     operation.idempotency_key)
        client_operations_state.record_client_operation_verification(operation, payload)
        return _finish(payload)
    except Exception as exc:
        verify['ok'] = False
        verify['error'] = str(exc)
        return _finish({'success': True, 'verify': verify, 'timing': {'login_ms': login_ms}})


@bp.route('/api/client/qrcode', methods=['GET'])
@login_required
def generate_qrcode():
    """Generate QR code from URL query parameter (GET request)"""
    from app import app  # deferred: app-level helper, avoids circular import
    link = request.args.get('link', '')
    if not link:
        return jsonify({"success": False, "error": "Link required"}), 400
    
    try:
        qr = qrcode.QRCode(version=1, box_size=10, border=2)
        qr.add_data(link)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        buffer.seek(0)
        qr_base64 = base64.b64encode(buffer.getvalue()).decode()
        return jsonify({"success": True, "qrcode": f"data:image/png;base64,{qr_base64}"})
    except Exception as e:
        app.logger.error("QR Code error: %s", e)
        return jsonify({"success": False, "error": str(e)}), 400


@bp.route('/api/client/<int:server_id>/qrcode', methods=['POST'])
@login_required
def client_qrcode():
    data = request.json
    url = data.get('url')
    if not url: return jsonify({"success": False}), 400
    
    try:
        qr = qrcode.QRCode(version=1, box_size=10, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        buffer.seek(0)
        qr_base64 = base64.b64encode(buffer.getvalue()).decode()
        return jsonify({"success": True, "qrcode": f"data:image/png;base64,{qr_base64}"})
    except:
        return jsonify({"success": False}), 400


@bp.route('/api/client/<int:server_id>/<int:inbound_id>/add', methods=['POST'])
@login_required
@permission_required('clients.write')
@enqueue_dashboard_mutation('add')
@serialize_account_mutation
def add_client(server_id, inbound_id, *, order_quote=None):
    from app import (  # deferred: app-level helper, avoids circular import
        CLIENT_CREATED_SMS_TEMPLATE_TYPE, DEFAULT_CLIENT_CREATED_SMS_TEMPLATE,
        GLOBAL_SERVER_DATA, INBOUND_GET_FALLBACKS, INBOUND_UPDATE_FALLBACKS,
        _account_info_channel_links, _cancel_stale_account_sms,
        _fire_automation_sms, _json_field, _render_text_template, _reseller_can_create_free,
        _safe_response_json, _ss_password, add_cached_client, app,
        build_panel_subscription_url, build_panel_url, build_public_subscription_url,
        collect_endpoint_templates,
        ensure_reseller_allowed_for_assignment, fetch_inbounds, generate_client_link, get_reseller_access_maps,
        get_xui_session, invalidate_ownership_cache, is_inbound_accessible,
        is_server_accessible, log_transaction, server_is_v3, v3_add_client,
    )
    user = db.session.get(Admin, session['admin_id'])
    server = Server.query.get_or_404(server_id)
    allowed_map, assignments = get_reseller_access_maps(user) if user.role == 'reseller' else ('*', {})
    
    data = request.json or {}
    email = data.get('email', '').strip()
    
    if not email: return jsonify({"success": False, "error": "Email is required"})

    mode = data.get('mode', 'custom')
    start_after_first_use = bool(data.get('start_after_first_use', False))
    is_free = bool(data.get('free', False))
    if is_free and not _reseller_can_create_free(user):
        return jsonify({"success": False, "error": "Free creation is not permitted for your account"}), 403

    if not email: return jsonify({"success": False, "error": "Email is required"})

    price = 0
    days = 0
    volume_gb = 0
    description = ""
    pkg_name = None

    try:
        if user.role == 'support':
            from flask import g
            profile = getattr(g, 'support_profile', None)
            if not profile:
                raise PermissionError('Access denied')
            reseller_id = profile.owner_id
        else:
            reseller_id = order_quote.get('reseller_id') if order_quote else creation_reseller_id(user, data.get('reseller_id'))
        payer = _pricing_payer(user, reseller_id)
        if mode == 'package':
            pkg_id = data.get('package_id')
            package = db.session.get(Package, pkg_id) if pkg_id else None
            if not package:
                raise ValueError('Invalid package')
            quote = _operation_pricing(user, payer, server_id, 'create', package=package,
                                       free=is_free, order_quote=order_quote)
        else:
            days = int(data.get('days', 30))
            volume_gb = int(data.get('volume', 0))
            if not 0 <= days <= 10000 or not 0 <= volume_gb <= 1000000:
                raise ValueError('Duration or volume is outside the supported range')
            quote = _operation_pricing(user, payer, server_id, 'create', volume=volume_gb,
                                       days=days, unlimited=volume_gb == 0, free=is_free)
        price = quote['amount']
        days, volume_gb = quote['days'], quote['volume_gb']
        pkg_name = quote['package_name']
        description = f"Purchase Package: {pkg_name} - {email}" if mode == 'package' else (
            f"Custom Plan: {days} Days, {volume_gb} GB - {email}")
    except PermissionError as exc:
        return jsonify(success=False, error=str(exc)), 403
    except (ValueError, TypeError, OverflowError) as exc:
        return jsonify(success=False, error=str(exc)), 400

    if user.role == 'reseller':
        if not is_server_accessible(server_id, allowed_map, assignments):
            return jsonify({"success": False, "error": "Access to this server is denied"}), 403
        if not is_inbound_accessible(server_id, inbound_id, allowed_map, assignments):
            return jsonify({"success": False, "error": "Access to this inbound is denied"}), 403
        

    operation_key = (
        request.headers.get('Idempotency-Key')
        or data.get('operation_id')
        or f"legacy-add:{user.id}:{secrets.token_urlsafe(24)}"
    )
    if order_quote is None and str(operation_key).strip().startswith(('telegram-renew:', 'telegram-purchase:')):
        return jsonify(success=False, error='Invalid operation identifier'), 400
    operation_payload = dict(data)
    operation_payload.pop('operation_id', None)
    if (not is_free and data.get('quote_revision') and data['quote_revision'] != pricing_quote_revision(quote)
            and not load_client_operation(operation_key, action='add_client', admin_id=user.id)):
        return jsonify(success=False, code='pricing_changed', error='Price changed. Refresh the quote and confirm again.'), 409
    client_operation, disposition, operation_data = begin_client_operation(
        idempotency_key=operation_key, action='add_client', admin=user,
        server_id=server_id, inbound_id=inbound_id, client_email=email,
        amount=price, payload=operation_payload,
        quote=dict(quote, free=is_free) if user.role == 'support' else quote,
    )
    if disposition == 'replay':
        operation_data.setdefault('idempotent_replay', True)
        return jsonify(operation_data)
    if disposition != 'new':
        status = 402 if disposition == 'insufficient_credit' else 409
        return jsonify({
            'success': False,
            'code': 'operation_in_progress' if disposition == 'in_progress' else 'operation_rejected',
            'error': operation_data.get('error') or 'Add operation rejected',
        }), status
    install_client_operation_response_guard(client_operation)

    session_obj, error = get_xui_session(server)
    if error: return jsonify({"success": False, "error": error})

    def record_creation_charge(sender_card, card_id):
        if not (is_free or price > 0 or quote['quota_mib']):
            return None
        return log_transaction(
            (payer or user).id, -price if payer else price, 'purchase', description[:255],
            server_id=server.id, sender_card=sender_card, card_id=card_id,
            category='usage' if payer else 'income', client_email=email,
            package_name=pkg_name, volume_gb=volume_gb, days=days,
        )

    try:
        client_uuid = str(uuid.uuid4())
        client_sub_id = ''.join(secrets.choice(string.ascii_letters + string.digits) for i in range(16))
        
        expiry_time = 0
        if start_after_first_use:
            expiry_time = -1 * (days * 86400000)
        elif days > 0:
            expiry_time = int((datetime.now() + timedelta(days=days)).timestamp() * 1000)
            
        new_client = {
            "id": client_uuid,
            "email": email,
            "comment": (data.get('comment') or '').strip(),
            "enable": True,
            "expiryTime": expiry_time,
            "totalGB": volume_gb * 1024 * 1024 * 1024 if volume_gb > 0 else 0,
            "subId": client_sub_id,
            "limitIp": 0,
            "flow": "",
            "tgId": "",
            "reset": 0
        }

        # ── 3x-ui v3+ : assign one client to one OR MANY inbounds in a single call.
        # v3.9+ inbound updates no longer mutate clients, including a single
        # inbound assignment, so always use the first-class client endpoint.
        _req_inbound_ids = data.get('inbound_ids')
        if server_is_v3(server, session_obj):
            try:
                assign_ids = sorted({int(x) for x in _req_inbound_ids if x is not None})
            except Exception:
                assign_ids = []
            if not assign_ids:
                assign_ids = [inbound_id]

            ok, _vr, verr = v3_add_client(server, session_obj, new_client, assign_ids)
            if not ok:
                return jsonify({"success": False, "error": f"v3 add failed: {verr}"}), 502
            mark_client_operation_applied(client_operation, {
                'client_uuid': client_uuid, 'email': email, 'inbound_ids': assign_ids,
            })

            # Billing (charged once for the whole client)
            sender_card = data.get('sender_card', '') or ''
            card_id = data.get('card_id')
            transaction_record = None
            transaction_record = record_creation_charge(sender_card, card_id)

            # Ownership row per assigned inbound (price recorded once on the first)
            for _idx, _iid in enumerate(assign_ids):
                db.session.add(ClientOwnership(
                    reseller_id=(payer or user).id, server_id=server.id, inbound_id=_iid,
                    client_email=email, client_uuid=client_uuid,
                    price=(price if _idx == 0 else 0)))
                try:
                    ensure_reseller_allowed_for_assignment(payer or user, server.id, _iid)
                except Exception:
                    pass
            db.session.commit()
            invalidate_ownership_cache()
            add_cached_client(server.id, assign_ids, new_client)

            # Links from subId (one subscription aggregates all assigned inbounds)
            final_id = client_sub_id or client_uuid
            sub_url = build_panel_subscription_url(server, final_id)
            dash_sub_url = build_public_subscription_url(
                server.id, final_id, request.url_root,
            )

            # Protocol label = distinct protocols across the assigned inbounds
            _protos = []
            for ib in (GLOBAL_SERVER_DATA.get('inbounds') or []):
                try:
                    if int(ib.get('server_id', -1)) == int(server.id) and int(ib.get('id', -1)) in assign_ids:
                        _protos.append(ib.get('protocol') or '')
                except Exception:
                    continue
            proto_label = ', '.join(sorted({p for p in _protos if p})) or 'vless'

            copy_text = ''
            try:
                active_tpl = NotificationTemplate.query.filter_by(type='client_created', is_active=True).first()
                if active_tpl and active_tpl.content:
                    vol_label = '♾️' if volume_gb == 0 else f'{volume_gb} GB'
                    days_label_cc = '♾️' if days == 0 else f'{days}'
                    copy_text = _render_text_template(active_tpl.content, {
                        'service_name': email, 'email': email, 'protocol': proto_label,
                        'volume': vol_label, 'days': days_label_cc, 'sub_link': sub_url,
                        'dashboard_link': dash_sub_url, 'server_name': getattr(server, 'name', '') or '',
                        'comment': data.get('comment', '') or '',
                    })
            except Exception:
                copy_text = ''

            # SMS automation (GMweb) on create — non-reseller-owned accounts only.
            _cc_days_label = ('♾️' if days == 0 else f'{days}')
            _cc_volume_label = ('♾️' if volume_gb == 0 else f'{volume_gb} GB')
            _cc_volume_num = ('♾️' if volume_gb == 0 else str(volume_gb))
            _cancel_stale_account_sms(server.id, email, reason='client_created')
            _fire_automation_sms('created', server.id, email, CLIENT_CREATED_SMS_TEMPLATE_TYPE,
                                 DEFAULT_CLIENT_CREATED_SMS_TEMPLATE, {
                                     'service_name': email, 'account_name': email, 'email': email, 'protocol': proto_label,
                                     'volume': _cc_volume_label, 'volume_label': _cc_volume_label,
                                     'days': _cc_days_label, 'days_label': _cc_days_label,
                                     # Account-info-style aliases used by many SMS templates
                                     # ({remaining_volume}GB{remaining_time}روز). Number-only so a
                                     # template that appends its own GB/روز reads right.
                                     'remaining_volume': _cc_volume_num, 'remaining_time': _cc_days_label,
                                     'sub_link': sub_url,
                                     'dashboard_link': dash_sub_url, 'server_name': getattr(server, 'name', '') or '',
                                     'comment': data.get('comment', '') or '',
                                     # No gift on creation: keep {if_gift}…{/if_gift} blocks empty.
                                     'gift_volume': '', 'gift_given': False,
                                 }, data.get('comment', '') or '',
                                 server_name=getattr(server, 'name', '') or '')

            completed_payload = {
                "success": True,
                "copy_text": copy_text,
                "client": {
                    "email": email, "comment": data.get('comment', '') or '',
                    "protocol": proto_label, "volume": volume_gb, "days": days,
                    "sub_link": sub_url, "direct_link": None, "dashboard_link": dash_sub_url,
                    "inbound_ids": assign_ids,
                }
            }
            if user.role == 'reseller':
                completed_payload['remaining_credit'] = user.credit
            complete_client_operation(client_operation, completed_payload, transaction_record)
            return jsonify(completed_payload)

        inbound_data = None
        last_fetch_error = None
        last_fetch_url = None

        for tpl in collect_endpoint_templates(server.panel_type, 'inbounds_get', INBOUND_GET_FALLBACKS):
            get_url = build_panel_url(server.host, tpl, {'id': inbound_id})
            if not get_url:
                continue
            last_fetch_url = get_url
            try:
                # Use a short connect timeout and a longer read timeout to reduce false failures on slow panels.
                get_resp = session_obj.get(get_url, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=(3, 20))
            except requests.exceptions.ConnectTimeout:
                app.logger.warning("Panel connect timeout while fetching inbound (server_id=%s, host=%s, url=%s)", server.id, server.host, get_url)
                return jsonify({"success": False, "error": f"Connection timeout to panel for server '{server.name}'. Check port/firewall and panel availability."}), 504
            except requests.exceptions.ReadTimeout:
                app.logger.warning("Panel read timeout while fetching inbound (server_id=%s, host=%s, url=%s)", server.id, server.host, get_url)
                return jsonify({"success": False, "error": f"Panel response timeout for server '{server.name}'. The panel may be slow or overloaded."}), 504
            except requests.exceptions.ConnectionError as exc:
                app.logger.warning("Panel connection error while fetching inbound (server_id=%s, host=%s, url=%s): %s", server.id, server.host, get_url, exc)
                return jsonify({"success": False, "error": f"Unable to connect to panel for server '{server.name}'. Check host/port and network connectivity."}), 502

            if get_resp.status_code != 200:
                last_fetch_error = f"Unexpected status {get_resp.status_code}"
                continue

            get_json, get_err = _safe_response_json(get_resp)
            if get_err:
                last_fetch_error = get_err
                continue

            if not isinstance(get_json, dict):
                last_fetch_error = "Unexpected response shape"
                continue

            obj = get_json.get('obj')
            if obj is None:
                obj = get_json.get('data')

            if isinstance(obj, dict) and obj:
                inbound_data = obj
                break

            # Some panels wrap as {success:true, data:{...}} or return empty on wrong endpoint.
            last_fetch_error = "Empty inbound data"

        if not inbound_data and server.panel_type in ('sanaei', 'auto'):
            # Older 3x-ui exposes a POST list without a single-inbound read.
            inbounds, _, _ = fetch_inbounds(session_obj, server.host, server.panel_type, force_fresh=True)
            inbound_data = next((row for row in (inbounds or [])
                                 if isinstance(row, dict) and str(row.get('id')) == str(inbound_id)), None)
        if not inbound_data:
            details = last_fetch_error or 'Failed to fetch inbound data from panel'
            if last_fetch_url:
                details = f"{details} (last url: {last_fetch_url})"
            return jsonify({
                "success": False,
                "error": f"{details}. If this is an Alireza panel, ensure endpoints like /xui/API/... are reachable and server Panel URL/webpath is correct."
            }), 502

        settings = _json_field(inbound_data.get('settings'), {})
        settings.setdefault('clients', [])

        for c in settings['clients']:
            if c['email'] == email: return jsonify({"success": False, "error": f"Email '{email}' already exists on server"})

        # Protocol-specific credentials. VLESS/VMess use `id` (already set); but
        # Shadowsocks needs a per-client method+password and Trojan needs a
        # password — without them x-ui fails: "Shadowsocks password is not specified".
        _proto = (inbound_data.get('protocol') or '').lower()
        if _proto == 'shadowsocks':
            _ss_method = settings.get('method') or 'chacha20-ietf-poly1305'
            new_client['method'] = _ss_method
            new_client['password'] = _ss_password(_ss_method)
        elif _proto == 'trojan':
            new_client['password'] = new_client.get('password') or secrets.token_urlsafe(16)

        settings['clients'].append(new_client)
        
        update_data = inbound_data.copy()
        update_data['settings'] = json.dumps(settings)

        update_ok = False
        update_error = None

        for tpl in collect_endpoint_templates(server.panel_type, 'inbounds_update', INBOUND_UPDATE_FALLBACKS):
            up_url = build_panel_url(server.host, tpl, {'id': inbound_id})
            if not up_url:
                continue
            try:
                up_resp = session_obj.post(up_url, json=update_data, verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=(3, 20))
            except requests.exceptions.ConnectTimeout:
                app.logger.warning("Panel connect timeout while updating inbound (server_id=%s, host=%s, url=%s)", server.id, server.host, up_url)
                return jsonify({"success": False, "error": f"Connection timeout to panel for server '{server.name}'. Check port/firewall and panel availability."}), 504
            except requests.exceptions.ReadTimeout:
                app.logger.warning("Panel read timeout while updating inbound (server_id=%s, host=%s, url=%s)", server.id, server.host, up_url)
                return jsonify({"success": False, "error": f"Panel response timeout for server '{server.name}'. The panel may be slow or overloaded."}), 504
            except requests.exceptions.ConnectionError as exc:
                app.logger.warning("Panel connection error while updating inbound (server_id=%s, host=%s, url=%s): %s", server.id, server.host, up_url, exc)
                return jsonify({"success": False, "error": f"Unable to connect to panel for server '{server.name}'. Check host/port and network connectivity."}), 502

            if up_resp.status_code != 200:
                update_error = f"Unexpected status {up_resp.status_code}"
                continue

            up_json, up_err = _safe_response_json(up_resp)
            if up_err:
                update_error = up_err
                continue
            if isinstance(up_json, dict) and up_json.get('success'):
                update_ok = True
                break

            if isinstance(up_json, dict):
                update_error = up_json.get('msg') or up_json.get('message') or 'Panel update failed'
            else:
                update_error = 'Panel update failed'

        if update_ok:

            mark_client_operation_applied(client_operation, {
                'client_uuid': client_uuid, 'email': email, 'inbound_ids': [inbound_id],
            })

            sender_card = data.get('sender_card', '') or ''
            card_id = data.get('card_id')
            transaction_record = None
            transaction_record = record_creation_charge(sender_card, card_id)
            
            ownership = ClientOwnership(
                reseller_id=(payer or user).id,
                server_id=server.id,
                inbound_id=inbound_id,
                client_email=email,
                client_uuid=client_uuid,
                price=price
            )
            db.session.add(ownership)

            # Keep reseller "Allowed Servers" UI in sync with ownership creation
            try:
                ensure_reseller_allowed_for_assignment(payer or user, server.id, inbound_id)
            except Exception:
                pass

            db.session.commit()
            invalidate_ownership_cache()
            add_cached_client(server.id, [inbound_id], new_client)

            # Generate Links for Response
            final_id = client_sub_id if client_sub_id else client_uuid

            sub_url = build_panel_subscription_url(server, final_id)
            app_base = request.url_root.rstrip('/')
            dash_sub_url = f"{app_base}/s/{server.id}/{final_id}"
            
            # Fetch direct link from upstream subscription instead of generating manually.
            # Short timeout so a slow/overloaded panel doesn't add seconds to every
            # "add client" call — we fall back to local generation immediately.
            direct_link = None
            try:
                sub_resp = requests.get(
                    sub_url,
                    headers={'User-Agent': 'v2rayng'},
                    timeout=(2, 3),
                    verify=panel_tls_verify(server),
                    allow_redirects=False
                )
                if sub_resp.status_code == 200:
                    raw_content = sub_resp.content or b''
                    try:
                        decoded = base64.b64decode(raw_content).decode('utf-8')
                    except Exception:
                        decoded = raw_content.decode('utf-8', errors='ignore')
                    configs = [line.strip() for line in decoded.splitlines() if line.strip()]
                    if configs:
                        direct_link = configs[0]  # First config is usually the main one
            except Exception as e:
                app.logger.debug("Failed to fetch direct link from sub: %s", e)
            
            # Fallback to manual generation if upstream failed
            if not direct_link:
                direct_link = generate_client_link(new_client, inbound_data, server.host)

            # Render the active Client Created Notification template (if any).
            vol_label = '♾️' if volume_gb == 0 else f'{volume_gb} GB'
            days_label_cc = '♾️' if days == 0 else f'{days}'
            _cc_ch_links = _account_info_channel_links(db.session.get(Admin, session.get('admin_id'))) \
                if session.get('admin_id') else {'telegram_channel': '', 'whatsapp_channel': ''}
            _cc_tpl_vars = {
                'service_name': email,
                'email': email,
                'protocol': inbound_data.get('protocol', 'vless'),
                'volume': vol_label,
                'volume_label': vol_label,
                'days': days_label_cc,
                'days_label': days_label_cc,
                'sub_link': sub_url,
                'dashboard_link': dash_sub_url,
                'server_name': getattr(server, 'name', '') or '',
                'comment': data.get('comment', '') or '',
                # No gift on creation: keep {if_gift}…{/if_gift} blocks empty.
                'gift_volume': '', 'gift_given': False,
                # Account-Info-style aliases so account-info placeholders render too.
                # Number-only volume/time so a template that appends its own GB/روز
                # (e.g. "{remaining_volume}GB{remaining_time}روز") doesn't double the unit.
                'account_name': email,
                'remaining_time': days_label_cc,
                'remaining_volume': ('♾️' if volume_gb == 0 else str(volume_gb)),
                # Channel links resolved by role (superadmin→global, reseller→own).
                'telegram_channel': _cc_ch_links.get('telegram_channel', ''),
                'whatsapp_channel': _cc_ch_links.get('whatsapp_channel', ''),
            }
            copy_text = ''
            try:
                active_tpl = NotificationTemplate.query.filter_by(
                    type='client_created', is_active=True
                ).first()
                if active_tpl and active_tpl.content:
                    copy_text = _render_text_template(active_tpl.content, _cc_tpl_vars)
            except Exception:
                copy_text = ''

            # SMS automation (GMweb) on create — non-reseller-owned accounts only.
            _cancel_stale_account_sms(server.id, email, reason='client_created')
            _fire_automation_sms('created', server.id, email, CLIENT_CREATED_SMS_TEMPLATE_TYPE,
                                 DEFAULT_CLIENT_CREATED_SMS_TEMPLATE, _cc_tpl_vars, data.get('comment', '') or '',
                                 server_name=getattr(server, 'name', '') or '')

            completed_payload = {
                "success": True,
                "copy_text": copy_text,
                "tpl_vars": _cc_tpl_vars,
                "client": {
                    "email": email,
                    "comment": data.get('comment', '') or '',
                    "protocol": inbound_data.get('protocol', 'vless'),
                    "volume": volume_gb,
                    "days": days,
                    "sub_link": sub_url,
                    "direct_link": direct_link,
                    "dashboard_link": dash_sub_url
                }
            }
            if user.role == 'reseller':
                completed_payload['remaining_credit'] = user.credit
            complete_client_operation(client_operation, completed_payload, transaction_record)
            return jsonify(completed_payload)
        else:
            return jsonify({"success": False, "error": f"Panel Error: {update_error or 'Panel update failed'}"})

    except Exception as e:
        app.logger.error("Add client error (server_id=%s, inbound_id=%s): %s", server_id, inbound_id, e)
        return jsonify({"success": False, "error": str(e)})
