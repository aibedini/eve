"""Renewal follow-up from the SMS audit and verified renewal ledger."""

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from panel.core.redis_client import GLOBAL_SERVER_DATA
from panel.extensions import db
from panel.models import RenewalEvent, Server, ServiceLifecycleState, ServiceNotificationEvent, ServiceObservedState, SmsSendLog
from panel.services import lifecycle, telemetry_state

STATES = ('near_expiry', 'expired', 'low_volume', 'ended', 'volume_ended')
TIME_STATES = ('near_expiry', 'expired')
FOLLOWUP_SOURCE = 'royalty_followup'
PAGE_SIZE = 25


def utc(value):
    return value.isoformat() + 'Z' if value else None


def window_start(days, now):
    try:
        zone = ZoneInfo('Asia/Tehran')
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(hours=3, minutes=30))
    tehran = now.replace(tzinfo=timezone.utc).astimezone(zone)
    local = tehran.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _ms(moment):
    return int(moment.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _sent():
    return and_(SmsSendLog.status == 'sent', SmsSendLog.successful.is_not(False),
                or_(SmsSendLog.carrier_state.is_(None), SmsSendLog.carrier_state.not_in(('failed', 'undelivered'))),
                SmsSendLog.state.in_(STATES))


def _not_renewed():
    return ~exists().where(
        RenewalEvent.server_id == SmsSendLog.server_id,
        RenewalEvent.verified.is_(True),
        or_(
            RenewalEvent.event_type.in_(('renewal', 'package_change')),
            and_(SmsSendLog.state.in_(TIME_STATES), RenewalEvent.event_type == 'expiry_extension'),
            and_(SmsSendLog.state.not_in(TIME_STATES), RenewalEvent.event_type == 'quota_topup'),
        ),
        RenewalEvent.renewed_at >= SmsSendLog.created_at,
        or_(
            and_(ServiceLifecycleState.client_uuid.is_not(None), RenewalEvent.client_uuid == ServiceLifecycleState.client_uuid),
            and_(or_(ServiceLifecycleState.client_uuid.is_(None), RenewalEvent.client_uuid.is_(None)),
                 func.lower(RenewalEvent.client_email_snapshot) == func.lower(SmsSendLog.email)),
        ),
    ).correlate(SmsSendLog, ServiceLifecycleState) & or_(
        ServiceLifecycleState.last_renewed_at.is_(None),
        ServiceLifecycleState.last_renewed_at < SmsSendLog.created_at,
    )


def _rows():
    observed = aliased(ServiceObservedState)
    legacy_key = (db.session.query(observed.service_key)
                  .filter(observed.server_id == SmsSendLog.server_id,
                          observed.client_email == SmsSendLog.email)
                  .order_by(observed.last_observed_at.desc(), observed.id.desc()).limit(1)
                  .correlate(SmsSendLog).scalar_subquery())
    service_key = func.coalesce(func.nullif(SmsSendLog.service_key, ''), legacy_key)
    return (db.session.query(SmsSendLog, Server, ServiceLifecycleState, ServiceObservedState)
            .join(Server, Server.id == SmsSendLog.server_id)
            .outerjoin(ServiceLifecycleState, ServiceLifecycleState.service_key == service_key)
            .outerjoin(ServiceObservedState, ServiceObservedState.service_key == service_key)
            .filter(_sent(), _not_renewed()))


def _cached_clients(keys):
    clients = {}
    for inbound in GLOBAL_SERVER_DATA.get('inbounds') or ():
        server_id = inbound.get('server_id')
        for row in inbound.get('clients') or ():
            key = (str(server_id), str(row.get('email') or '').strip().lower())
            if key in keys:
                clients.setdefault(key, []).append((inbound.get('id'), row))
    return clients


def _case(log, server, generation, observed, cached=()):
    email = (getattr(generation, 'client_email', None) or log.email).strip()
    expiry_ms = getattr(observed, 'last_expiry_ms', None)
    expiry = datetime.fromtimestamp(expiry_ms / 1000, timezone.utc).replace(tzinfo=None) if (
        type(expiry_ms) is int and 0 < expiry_ms <= 253402300799999) else None
    volume_end = getattr(observed, 'state_entered_at', None) if getattr(observed, 'last_state', None) in (
        'exhausted', 'volume_ended', 'ended') else None
    due = expiry if log.state in TIME_STATES else volume_end if log.state in ('ended', 'volume_ended') else None
    comment = ' '.join(str(client.get('comment') or '') for _, client in cached)
    no_sms = bool(re.search(r'#\s*(?:nosms|nopm)(?![\w-])', comment, re.IGNORECASE))
    return {
        'id': log.id, 'email': email, 'server_id': server.id, 'server': server.name, 'state': log.state,
        'due_at': utc(due), 'expiry_at': utc(expiry),
        'volume_bytes': getattr(observed, 'last_total_bytes', None),
        'remaining_bytes': getattr(observed, 'last_remaining_bytes', None),
        'sent_at': _sent_at(log), 'recipient': log.recipient, 'no_sms': no_sms,
        'no_sms_tag': bool(re.search(r'#\s*nosms(?![\w-])', comment, re.IGNORECASE)),
        'no_pm': bool(re.search(r'#\s*nopm(?![\w-])', comment, re.IGNORECASE)),
        'sms_preference_known': bool(cached), 'inbound_id': cached[0][0] if cached else None,
        'can_queue': bool(server.enabled and not server.hidden and cached and not no_sms),
    }


def _sent_at(log):
    value = log.gateway_sent_at
    if value:
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo:
                return stamp.astimezone(timezone.utc).isoformat()
            return utc(stamp)
        except ValueError:
            pass
    return utc(log.created_at)


def list_cases(days, page, search, state, now):
    since = window_start(days, now)
    time_case = SmsSendLog.state.in_(TIME_STATES)
    expiry = ServiceObservedState.last_expiry_ms
    volume = and_(SmsSendLog.state.in_(('ended', 'volume_ended')),
                  ServiceObservedState.last_state.in_(('exhausted', 'volume_ended', 'ended')),
                  ServiceObservedState.state_entered_at.is_not(None))
    query = _rows().filter(
        SmsSendLog.created_at <= now,
        or_(
            and_(time_case, expiry.between(_ms(since), _ms(now))),
            and_(volume, ServiceObservedState.state_entered_at.between(since, now)),
            and_(SmsSendLog.created_at >= since,
                 or_(and_(time_case, or_(expiry.is_(None), expiry <= 0)),
                     and_(~time_case, ~func.coalesce(volume, False)))),
        ),
    )
    if search:
        query = query.filter(or_(SmsSendLog.email.icontains(search, autoescape=True),
                                 Server.name.icontains(search, autoescape=True),
                                 ServiceLifecycleState.client_email.icontains(search, autoescape=True)))
    identity = func.coalesce(
        func.nullif(func.lower(ServiceLifecycleState.client_email), ''), func.lower(SmsSendLog.email),
    )
    ranked = query.with_entities(
        SmsSendLog.id.label('id'),
        func.row_number().over(partition_by=(SmsSendLog.server_id, identity),
                               order_by=(SmsSendLog.created_at.desc(), SmsSendLog.id.desc())).label('rank'),
    ).subquery()
    latest = _rows().join(ranked, and_(ranked.c.id == SmsSendLog.id, ranked.c.rank == 1))
    if state == 'time':
        latest = latest.filter(SmsSendLog.state.in_(TIME_STATES))
    elif state == 'volume':
        latest = latest.filter(SmsSendLog.state.not_in(TIME_STATES))
    counts = dict(latest.with_entities(SmsSendLog.state, func.count()).group_by(SmsSendLog.state).all())
    rows = latest.order_by(SmsSendLog.created_at.desc(), SmsSendLog.id.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all()
    keys = {(str(server.id), (getattr(generation, 'client_email', None) or log.email).lower())
            for log, server, generation, _ in rows}
    cache = _cached_clients(keys) if keys else {}
    counts_by_account = {}
    followups = {}
    if rows:
        ids = {server.id for _, server, _, _ in rows}
        emails = {value for log, _, generation, _ in rows for value in
                  (log.email.lower(), (getattr(generation, 'client_email', None) or log.email).lower())}
        for sid, email, count in (_rows().filter(
            SmsSendLog.server_id.in_(ids), func.lower(SmsSendLog.email).in_(emails),
        ).with_entities(SmsSendLog.server_id, func.lower(SmsSendLog.email), func.count())
          .group_by(SmsSendLog.server_id, func.lower(SmsSendLog.email)).all()):
            counts_by_account[(sid, email)] = count
        followups = {event.event_id: event for event in ServiceNotificationEvent.query.filter(
            ServiceNotificationEvent.event_id.in_(f'royalty-followup:{log.id}' for log, *_ in rows),
            ServiceNotificationEvent.source == FOLLOWUP_SOURCE,
        ).all()}
    items = []
    for log, server, generation, observed in rows:
        key = (str(server.id), (getattr(generation, 'client_email', None) or log.email).lower())
        item = _case(log, server, generation, observed, cache.get(key, ()))
        item['sms_count'] = counts_by_account.get((server.id, log.email.lower()), 1)
        event = followups.get(f'royalty-followup:{log.id}')
        if event:
            item.update(queued=event.status in (*telemetry_state.CLAIMABLE_STATUSES, telemetry_state.LEASE_STATUS, 'gateway_accepted'),
                        followup_status=event.status, followup_reason=event.last_error, next_attempt_at=utc(event.next_attempt_at))
        items.append(item)
    return {'items': items, 'total': sum(counts.values()), 'page': page, 'page_size': PAGE_SIZE,
            'time_count': sum(counts.get(key, 0) for key in TIME_STATES),
            'volume_count': sum(value for key, value in counts.items() if key not in TIME_STATES)}


def get_case(log_id):
    return _rows().filter(SmsSendLog.id == log_id).first()


def message_history(log, *, page, now):
    items = (_rows().filter(SmsSendLog.server_id == log.server_id,
                            func.lower(SmsSendLog.email) == log.email.lower(),
                            SmsSendLog.created_at <= now)
             .order_by(SmsSendLog.created_at.desc(), SmsSendLog.id.desc())
             .offset((page - 1) * 20).limit(21).all())
    return {'items': [{'state': item.state, 'sent_at': _sent_at(item), 'text': item.message_text,
                       'recipient': item.recipient, 'carrier': item.carrier_state} for item, *_ in items[:20]],
            'has_more': len(items) > 20}


def queue_sms(case, now):
    from panel.jobs.messaging import (
        _account_has_reseller_owner, _classify_cached_client_state, _get_sms_runtime_settings,
        _sms_comment_opted_out, _sms_depletion_state_still_valid, _targeted_candidate_refresh,
        _SNAPSHOT_REFRESHABLE_REASONS,
    )

    log, server, generation, _observed = case
    if not server.enabled or server.hidden:
        return 'server_unavailable'
    email = (getattr(generation, 'client_email', None) or log.email).strip().lower()
    event_id = f'royalty-followup:{log.id}'
    existing = telemetry_state.event_by_id(event_id)
    if existing:
        return 'already_queued' if existing.status in (
            *telemetry_state.CLAIMABLE_STATUSES, telemetry_state.LEASE_STATUS, 'gateway_accepted',
        ) else 'followup_already_processed'
    cfg = _get_sms_runtime_settings()
    if not cfg.get('enabled') or _account_has_reseller_owner(server.id, email):
        return 'sms_unavailable'
    rows = _cached_clients({(str(server.id), email)}).get((str(server.id), email), [])
    if not rows:
        return 'account_unavailable'
    identities = {lifecycle.service_key_for_client(server.id, row, email=email) for _, row in rows}
    if len(identities) != 1 or (log.service_key and log.service_key not in identities):
        return 'identity_changed'
    if any(_sms_comment_opted_out(row.get('comment')) for _, row in rows):
        return 'opted_out'
    key = identities.pop()
    states = {_classify_cached_client_state(row, cfg) for _, row in rows}
    eligible = TIME_STATES if log.state in TIME_STATES else ('low_volume', 'ended')
    if len(states) != 1 or not states.issubset(eligible):
        return 'state_changed'
    state = states.pop()
    generation_state = lifecycle.read_or_create_generation(
        key, server_id=server.id, client_email=email,
        client_uuid=lifecycle.resolve_client_uuid(rows[0][1]), reason=FOLLOWUP_SOURCE,
    )
    if not generation_state.get('established'):
        return 'generation_unavailable'
    expected = generation_state.get('generation')
    opts = {'service_key': key, 'expected_generation': expected}
    valid, reason = _sms_depletion_state_still_valid(server.id, email, state, cfg, **opts)
    if not valid and reason in _SNAPSHOT_REFRESHABLE_REASONS:
        refreshed, _ = _targeted_candidate_refresh(server.id, email)
        if refreshed:
            valid, reason = _sms_depletion_state_still_valid(server.id, email, state, cfg, **opts)
    if not valid or get_case(log.id) is None:
        return 'state_changed'
    latest = _rows().filter(SmsSendLog.server_id == server.id,
                            or_(SmsSendLog.service_key == key, func.lower(SmsSendLog.email) == email)
                            ).order_by(SmsSendLog.created_at.desc(), SmsSendLog.id.desc()).first()
    if not latest or latest[0].id != log.id:
        return 'newer_message_exists'
    canonical = {'near_expiry': 'expiring_soon', 'low_volume': 'volume_low',
                 'expired': 'expired', 'ended': 'volume_ended'}[state]
    db.session.add(ServiceNotificationEvent(
        event_id=event_id, service_key=key, server_id=server.id, client_email=email,
        client_uuid=lifecycle.resolve_client_uuid(rows[0][1]), state=canonical,
        notification_kind=lifecycle.sms_notification_kind(state), state_version=-log.id,
        lifecycle_generation=expected, observed_at=now, next_attempt_at=now,
        source=FOLLOWUP_SOURCE, status='pending',
    ))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if telemetry_state.event_by_id(event_id):
            return 'already_queued'
        raise
    return 'queued'
