"""Reverse one completed panel mutation after checking the live account."""
import json
import logging
from datetime import datetime
from functools import wraps

from flask import jsonify, request
from panel.adapters import xui
from panel.core.advisory_lock import resource_lock
from panel.extensions import db
from panel.models import ClientOperation, RenewalEvent, Server, ServiceOwnership
from panel.services.billing import log_transaction
from panel.services.client_operations import _refund_operation, operation_context, operation_expected, operation_response
from panel.services.renew_activation import normalize_expiry
from panel.services.usage_intelligence.events import record_terms_correction

TERMS = ('expiryTime', 'totalGB', 'enable')
logger = logging.getLogger(__name__)


def _account_resource(server_id, email):
    return f'client-mutation:{server_id}:{"".join(email.lower().split())}'


def serialize_account_mutation(view):
    @wraps(view)
    def wrapped(server_id, inbound_id, *args, **kwargs):
        body = request.get_json(silent=True)
        email = args[0] if args else kwargs.get('email')
        if email is None and isinstance(body, dict):
            email = body.get('email')
        if not isinstance(email, str) or not email.strip():
            return view(server_id, inbound_id, *args, **kwargs)
        with resource_lock(_account_resource(server_id, email)) as locked:
            if not locked:
                return jsonify(success=False, error='Another account operation is in progress.'), 409
            return view(server_id, inbound_id, *args, **kwargs)
    return wrapped


def _live(server, session, operation, modern):
    from app import find_client

    rows, error, _ = xui.fetch_inbounds(session, server.host, server.panel_type, force_fresh=True)
    if error:
        return False, None, None
    client, inbound = find_client(rows, operation.inbound_id, operation.client_email)
    exists_on_other_inbound = not client and any(
        find_client([row], row.get('id'), operation.client_email)[0] for row in rows
    )
    if modern:
        details = xui.v3_get_client_details(server, session, operation.client_email)
        if details['ok']:
            return True, details['client'], inbound
        missing = str(details['error']).strip().lower() in ('client not found', 'record not found', 'http 404')
        return missing and not client and not exists_on_other_inbound, None, None
    if exists_on_other_inbound:
        return False, None, None
    return True, client, inbound


def _identity(client):
    return str(client.get('uuid') or client.get('id') or client.get('password') or '')


def _match_terms(current, target, *, anchor=None):
    return current and all(current.get(field) == target.get(field) for field in TERMS[1:]) and (
        current.get('expiryTime') == target.get('expiryTime')
        or (anchor and normalize_expiry(target.get('expiryTime'), current.get('expiryTime'),
                                        anchor_ms=anchor)['matched'])
    )


def _write_terms(server, session, operation, client, inbound, modern, before):
    from app import CLIENT_UPDATE_FALLBACKS, _json_field, _push_full_inbound, build_panel_url, collect_endpoint_templates
    from panel.security import outbound_tls_verify

    updated = dict(client, **{name: before[name] for name in TERMS})
    if modern:
        xui.v3_update_client_result(server, session, operation.client_email, updated, preserved_client=client)
        return
    if inbound.get('protocol') == 'shadowsocks':
        settings = _json_field(inbound.get('settings'), {})
        settings['clients'] = [updated if item.get('email') == operation.client_email else item
                               for item in settings.get('clients', [])]
        _push_full_inbound(server, session, inbound, settings)
        return
    client_id = _identity(client)
    inbound_id = operation.inbound_id
    replacements = dict(id=inbound_id, inbound_id=inbound_id, inboundId=inbound_id,
                        clientId=client_id, client_id=client_id, email=operation.client_email)
    for template in collect_endpoint_templates(server.panel_type, 'client_update', CLIENT_UPDATE_FALLBACKS):
        url = build_panel_url(server.host, template, replacements)
        if not url:
            continue
        response = session.post(url, json={'id': inbound_id, 'settings': json.dumps({'clients': [updated]})},
                                verify=outbound_tls_verify('EVE_XUI_CA_BUNDLE'), timeout=10)
        if response.ok and response.json().get('success'):
            return


def reverse_client_operation(operation, actor, *, order=None, kind=None):
    if not operation or operation.action not in ('add_client', 'renew') or not operation.client_email:
        return False, 'This order has no recorded panel operation.'
    with resource_lock(_account_resource(operation.server_id, operation.client_email)) as locked:
        if not locked:
            return False, 'Another reversal is in progress.'
        return _reverse(operation, actor, order=order, kind=kind)


def _reverse(operation, actor, *, order, kind):
    from app import _delete_client_core, _has_client_access, _log_audit, patch_cached_client, remove_cached_client
    from panel.services.order_cancellation import refund_order_wallet

    db.session.refresh(operation)
    if operation.state == 'revoked':
        return True, None
    retry = operation.state == 'revoking'
    if not retry and operation.state != 'completed':
        return False, 'This operation has not been verified as complete.'
    if not actor or (actor.role == 'support' and order is None):
        return False, 'This account is outside your access.'
    if ClientOperation.query.filter(
        ClientOperation.server_id == operation.server_id,
        db.func.lower(ClientOperation.client_email) == operation.client_email.lower(),
        ClientOperation.id > operation.id,
        ClientOperation.state != 'failed',
    ).first():
        return False, 'A newer operation exists for this account.'
    server = db.session.get(Server, operation.server_id)
    if not server:
        return False, 'The account server is unavailable.'
    context = operation_context(operation)
    expected = operation_expected(operation)
    before = context.get('before_evidence') or {}
    renewal = operation.action == 'renew'
    event = RenewalEvent.query.filter_by(operation_id=operation.idempotency_key, verified=True).first() if renewal else None
    identity = (context.get('reversal_client_uuid') or (event.client_uuid if event else None)) if renewal else expected.get('client_uuid')
    if not identity and not renewal:
        return False, 'The created account identity was not recorded.'
    if renewal and (not identity or before.get('status') != 'ok' or context.get('reset_traffic')
                    or (event and event.traffic_reset) or type(before.get('expiryTime')) is not int
                    or any(before.get(name) is None or expected.get(name) is None for name in TERMS)):
        return False, 'The original account state cannot be restored safely.'
    if order is not None:
        ownership = (order.ownership if renewal else ServiceOwnership.query.filter_by(
            server_id=server.id, client_uuid=str(identity), revoked_at=None,
        ).first())
        if (ownership and (ownership.customer_id != order.customer_id or ownership.server_id != server.id or ownership.revoked_at
                           or str(ownership.client_uuid) != str(identity))) or (not ownership and not retry):
            return False, 'The account ownership changed after the order.'
    session, error = xui.get_xui_session(server)
    if error or session is None:
        return False, 'The account server is unavailable.'
    modern = xui.server_is_v3(server, session)
    if renewal and modern:
        verification = operation_response(operation).get('verify') or {}
        if (before['expiryTime'] < 0 or before.get('source_endpoint') != 'clients/get'
                or verification.get('repair_attempts')):
            return False, 'This renewal needs manual review to restore the original account state.'
    ok, client, inbound = _live(server, session, operation, modern)
    if not ok or (client and _identity(client) != str(identity)):
        return False, 'The original account could not be verified.'
    if (client or not retry) and not _has_client_access(
            actor, operation.server_id, operation.client_email, inbound_id=operation.inbound_id,
            client_uuid=str(identity)):
        return False, 'This account is outside your access.'
    already_restored = retry and (_match_terms(client, before) if renewal else client is None)
    if not already_restored:
        if not client or (renewal and not _match_terms(client, expected, anchor=expected.get('anchor_ms'))):
            return False, 'The account changed after this operation.'
        operation.state = 'revoking'
        db.session.commit()
        try:
            if renewal:
                _write_terms(server, session, operation, client, inbound, modern, before)
            else:
                _delete_client_core(actor, server, operation.inbound_id, operation.client_email,
                                    expected_uuid=str(identity))
        except Exception as exc:
            # The network can fail after the panel has applied the change.
            logger.warning('Could not confirm write for reversal of operation %s (%s)',
                           operation.id, type(exc).__name__)
        ok, current, _ = _live(server, session, operation, modern)
        verified = (_match_terms(current, before) and _identity(current) == str(identity)
                    if renewal else current is None)
        if not ok or not verified:
            return False, 'The reversal could not be verified. Check the server and retry.'
    if renewal:
        if event:
            event.event_type = 'revoked_renewal'
        sub_id = event.sub_id if event else client.get('subId')
        record_terms_correction(server_id=server.id, client_uuid=str(identity),
                                before=expected, after=dict(before, subId=sub_id),
                                fields=('expiryTime', 'totalGB'))
        patch_cached_client(server.id, operation.client_email, client_uuid=str(identity),
                            expiry_ts=before['expiryTime'], total_gb_bytes=before['totalGB'],
                            enable=before['enable'])
    else:
        ServiceOwnership.query.filter_by(server_id=server.id, client_uuid=str(identity), revoked_at=None).update(
            {ServiceOwnership.revoked_at: datetime.utcnow()}, synchronize_session=False)
        remove_cached_client(server.id, operation.client_email, client_uuid=str(identity))
    if operation.credit_reserved and operation.amount:
        log_transaction(operation.billing_admin_id or operation.admin_id, operation.amount,
                        'refund', 'Account operation reversed', server_id=server.id,
                        client_email=operation.client_email)
    _refund_operation(operation)
    if order is not None:
        refund_order_wallet(order, kind)
        order.status = 'revoked'
        order.reviewed_at = datetime.utcnow()
    operation.state = 'revoked'
    _log_audit('client_operation.revoked', target=str(operation.id), actor=actor,
               meta={'order_id': order.id, 'order_kind': kind} if order is not None else None)
    db.session.commit()
    return True, None
