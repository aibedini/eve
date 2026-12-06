"""God AI's v1 read-only context API and proposal intake."""
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from functools import wraps
from uuid import uuid4

from flask import Blueprint, abort, g, jsonify, request
from sqlalchemy import and_, func, or_
from werkzeug.exceptions import HTTPException

from panel.extensions import db
from panel.models import CustomerAccount, ServiceOwnership
from panel.models.machine import MachinePhoneLookup, MachineProposal
from panel.models.core import Admin, BankCard, Package, RenewalEvent
from panel.services import machine_context as context
from panel.services.machine_inventory import contact_pepper_tag, email_lookup_hash, service_inventory
from panel.services.machine_security import (
    authenticate, check_network, configured_secret, phone_lookup_hash, private_service_identity, public_service_key,
    timestamp, utcnow,
)

bp = Blueprint('machine', __name__, url_prefix='/machine/v1')
audit = logging.getLogger('eve.machine.audit')


def envelope(**data):
    return jsonify(**data, schema_version=1, source='eve', fetched_at=timestamp(utcnow()))


@bp.before_request
def authenticate_machine():
    request_id = request.headers.get('X-Request-ID', '')
    g.request_id = request_id if re.fullmatch(
        r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', request_id
    ) else str(uuid4())
    check_network()
    authenticate()
    if request.method not in ('GET', 'POST'):
        abort(405)


@bp.after_request
def response_headers(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Request-ID'] = g.request_id
    if getattr(g, 'machine_key_id', None):
        audit.info('machine_access key_id=%s endpoint=%s status=%s request_id=%s',
                   g.machine_key_id, request.endpoint, response.status_code, g.request_id)
    return response


@bp.errorhandler(404)
@bp.errorhandler(405)
@bp.errorhandler(413)
@bp.errorhandler(429)
@bp.errorhandler(HTTPException)
def machine_error(error):
    response = envelope(error=error.name)
    response.status_code = error.code
    if error.code == 401:
        response.headers['WWW-Authenticate'] = 'Bearer'
    if error.code == 429:
        response.headers['Retry-After'] = str(getattr(g, 'machine_retry_after', 60))
    return response


@bp.errorhandler(Exception)
def unavailable(error):
    db.session.rollback()
    audit.error('machine_api_failed endpoint=%s type=%s', request.endpoint, type(error).__name__)
    return envelope(error='Service Unavailable'), 503


def scope(name):
    def decorate(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if name not in g.machine_scopes:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorate


def customer(customer_id):
    if not 0 < customer_id <= 2147483647:
        abort(400)
    return db.get_or_404(CustomerAccount, customer_id)


def service(key):
    owner = context.find_service(key)
    if owner is None:
        abort(404)
    return owner


def limit(default, maximum=100):
    value = request.args.get('limit', str(default))
    if not re.fullmatch(r'[0-9]{1,3}', value) or not 1 <= int(value) <= maximum:
        abort(400)
    return int(value)


def parse_time(value):
    if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)', value):
        abort(400)
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        abort(400)


@bp.get('/health', provide_automatic_options=False)
def health():
    from app import APP_VERSION
    return envelope(status='ok', version=APP_VERSION)


@bp.get('/catalog/packages', provide_automatic_options=False)
@scope('context.catalog.read')
def catalog_packages():
    packages = Package.query.filter(
        Package.enabled.is_(True),
        Package.is_trial.is_(False),
        Package.show_on_renew.is_(True),
        # The operator's own catalog: global packages plus the personal
        # packages of a super admin (reseller-assigned packages stay out).
        or_(
            Package.scope == 'global',
            and_(
                Package.scope == 'personal',
                Package.created_by.in_(db.session.query(Admin.id).filter(Admin.is_superadmin.is_(True))),
            ),
        ),
    ).order_by(Package.display_order, Package.volume, Package.id).all()
    return envelope(items=[{
        'id': package.id,
        'name': package.name,
        'days': package.days,
        'volume_gb': package.volume,
        'price': package.price,
        'display_order': package.display_order or 0,
        'enabled': package.enabled,
        'show_on_renew': package.show_on_renew,
    } for package in packages])


@bp.get('/catalog/bank-cards', provide_automatic_options=False)
@scope('context.cards.read')
def catalog_bank_cards():
    cards = db.session.query(
        BankCard.id, BankCard.label, BankCard.bank_name, BankCard.card_number, BankCard.is_active,
    ).filter(BankCard.reseller_id.is_(None), BankCard.is_active.is_(True)).all()
    items = []
    for card in cards:
        digits = re.sub(r'[\s-]+', '', card.card_number or '')
        if re.fullmatch(r'[0-9]{16,19}', digits):
            items.append({
                'id': card.id,
                'label': card.label,
                'bank_name': card.bank_name or '',
                'card_number': digits,
                'is_active': card.is_active,
            })
    return envelope(items=items)


@bp.get('/customers/<int:customer_id>', provide_automatic_options=False)
@scope('context.customer.read')
def get_customer(customer_id):
    return envelope(**customer_views([customer(customer_id)])[0])


def customer_views(rows):
    return context.customer_views(rows, include_name='context.customer.read_name' in g.machine_scopes)


def lookup_values(name):
    values = request.args.getlist(name)
    if set(request.args) != {name} or not 1 <= len(values) <= 100:
        abort(400)
    return values


@bp.get('/customers:lookup', provide_automatic_options=False)
@scope('context.customer.read')
def lookup_customer():
    values = lookup_values('phone_hash')
    if any(not re.fullmatch(r'[0-9a-f]{64}', value) for value in values):
        abort(400)
    pepper = configured_secret('EVE_MACHINE_PHONE_PEPPER')
    if not pepper:
        abort(503)
    lookup = db.select(
        MachinePhoneLookup.customer_id, MachinePhoneLookup.phone_hash,
        func.row_number().over(partition_by=MachinePhoneLookup.phone_hash,
                               order_by=MachinePhoneLookup.customer_id).label('rank'),
    ).where(MachinePhoneLookup.phone_hash.in_(set(values))).subquery()
    rows = db.session.execute(db.select(CustomerAccount, lookup.c.phone_hash).join(
        lookup, lookup.c.customer_id == CustomerAccount.id).where(lookup.c.rank <= 100).order_by(CustomerAccount.id))
    # Recompute using the current phone and pepper before exposing a match.
    verified = [(row, digest) for row, digest in rows if phone_lookup_hash(row.primary_phone, pepper) == digest]
    by_hash = defaultdict(list)
    for (_, digest), item in zip(verified, customer_views([row for row, _ in verified])):
        by_hash[digest].append(dict(item, match_basis='phone_hash'))
    if len(values) == 1:
        return envelope(items=by_hash[values[0]])
    return envelope(items=[{'index': index, 'items': by_hash[value]} for index, value in enumerate(values)])


@bp.get('/customers', provide_automatic_options=False)
@scope('context.customer.read')
def customers():
    count = limit(50)
    query = CustomerAccount.query
    since = request.args.get('updated_since')
    if since:
        query = query.filter(CustomerAccount.updated_at >= parse_time(since))
    cursor = request.args.get('cursor')
    if cursor:
        stamp, separator, row_id = cursor.rpartition('~')
        if not separator or not re.fullmatch(r'[1-9][0-9]{0,9}', row_id) or int(row_id) > 2147483647:
            abort(400)
        value = parse_time(stamp)
        query = query.filter(or_(CustomerAccount.updated_at > value,
                                 and_(CustomerAccount.updated_at == value, CustomerAccount.id > int(row_id))))
    rows = query.order_by(CustomerAccount.updated_at, CustomerAccount.id).limit(count + 1).all()
    next_cursor = f'{timestamp(rows[count - 1].updated_at)}~{rows[count - 1].id}' if len(rows) > count else None
    return envelope(items=customer_views(rows[:count]), next_cursor=next_cursor)


@bp.get('/customers/<int:customer_id>/services', provide_automatic_options=False)
@scope('context.service.read')
def customer_services(customer_id):
    customer(customer_id)
    return envelope(items=context.service_views(
        context.active_services().filter_by(customer_id=customer_id).order_by(ServiceOwnership.id).limit(100).all()))


@bp.get('/services/<service_key>', provide_automatic_options=False)
@scope('context.service.read')
def get_service(service_key):
    return envelope(**context.service_views([service(service_key)])[0])


@bp.get('/services', provide_automatic_options=False)
@scope('context.service.read')
def services():
    count = limit(50)
    inventory = service_inventory()
    stamp, server, identity = inventory.c.updated_at, inventory.c.server_id, inventory.c.client_uuid
    query = db.select(inventory)
    if since := request.args.get('updated_since'):
        query = query.where(stamp >= parse_time(since))
    if cursor := request.args.get('cursor'):
        date, separator, key = cursor.partition('~')
        decoded = private_service_identity(key) if separator else None
        if not decoded:
            abort(400)
        at = parse_time(date)
        query = query.where(or_(stamp > at, and_(stamp == at, or_(
            server > decoded[0], and_(server == decoded[0], identity > decoded[1])))))
    rows = db.session.execute(query.order_by(stamp, server, identity).limit(count + 1)).all()
    items = context.service_views(rows[:count])
    cursor = f'{timestamp(rows[count - 1].updated_at)}~{items[-1]["service_key"]}' if len(rows) > count else None
    return envelope(items=items, next_cursor=cursor)


@bp.get('/services:lookup', provide_automatic_options=False)
@scope('context.service.read')
def lookup_service():
    inventory = service_inventory()
    if 'phone_hash' in request.args:
        digests = lookup_values('phone_hash')
        if len(digests) != 1 or not re.fullmatch(r'[0-9a-f]{64}', digests[0]):
            abort(400)
        pepper = configured_secret('EVE_MACHINE_PHONE_PEPPER')
        if not pepper:
            abort(503)
        matches = db.session.execute(db.select(inventory).where(inventory.c.phone_hash == digests[0],
                                                               inventory.c.contact_pepper == contact_pepper_tag(pepper))
                                     .order_by(inventory.c.server_id, inventory.c.client_uuid)).all()
        return envelope(items=context.service_views(matches))

    emails = [value.strip() for value in lookup_values('client_email')]
    if any(not email or len(email) > 255 or any(ord(char) < 32 for char in email) for email in emails):
        abort(400)
    emails = [email.lower() for email in emails]
    by_digest = {email_lookup_hash(email): email for email in emails}
    fallback = func.lower(inventory.c.client_email_snapshot)
    rows = db.session.execute(db.select(inventory).where(or_(inventory.c.email_hash.in_(set(by_digest)),
        and_(inventory.c.email_hash.is_(None), fallback.in_(set(emails)))))).all()
    matches = defaultdict(list)
    for row in rows:
        email = by_digest[row.email_hash] if row.email_hash else row.client_email_snapshot.lower()
        matches[email].append(row)
    if len(emails) == 1:
        rows = matches[emails[0]]
        if not rows:
            abort(404)
        if len(rows) > 1:
            abort(409)
        return envelope(**context.service_views(rows)[0])
    by_email = {email: {'status': 409} for email, matching_rows in matches.items() if len(matching_rows) > 1}
    unique = [(email, matching_rows[0]) for email, matching_rows in matches.items() if len(matching_rows) == 1]
    for (email, _), item in zip(unique, context.service_views([owner for _, owner in unique])):
        by_email[email] = {'status': 200, 'item': item}
    return envelope(items=[dict(by_email.get(email, {'status': 404}), index=index)
                           for index, email in enumerate(emails)])


@bp.get('/services/<service_key>/renewals', provide_automatic_options=False)
@scope('context.renewal.read')
def renewals(service_key):
    rows = context.renewal_rows(service(service_key)).order_by(RenewalEvent.renewed_at.desc(), RenewalEvent.id.desc())
    return envelope(items=[context.renewal_view(row) for row in rows.limit(limit(20))])


@bp.get('/customers/<int:customer_id>/payments', provide_automatic_options=False)
@scope('context.payment.read_masked')
def payments(customer_id):
    customer(customer_id)
    since = request.args.get('since')
    return envelope(items=context.payment_views(customer_id, parse_time(since) if since else None))


@bp.get('/customers/<int:customer_id>/support-requests', provide_automatic_options=False)
@scope('context.support.read')
def support_requests(customer_id):
    customer(customer_id)
    return envelope(items=context.support_views(customer_id))


@bp.get('/ownership-claims', provide_automatic_options=False)
@scope('context.customer.read')
def claims():
    status = request.args.get('status', 'pending')
    if status not in ('pending', 'approved', 'rejected', 'needs_attention', 'partially_approved'):
        abort(400)
    return envelope(items=context.claim_views(status))


@bp.get('/knowledge/faqs', provide_automatic_options=False)
@scope('context.knowledge.read')
def knowledge():
    return envelope(**context.knowledge_view())


@bp.get('/sms/notifications/<service_key>', provide_automatic_options=False)
@scope('context.service.read')
def notifications(service_key):
    return envelope(items=context.notification_views(service(service_key)))


@bp.post('/proposals', provide_automatic_options=False)
@scope('proposals.write')
def proposals():
    if request.content_length is not None and request.content_length > 65536:
        abort(400)
    if not request.is_json:
        abort(400)
    try:
        raw = request.stream.read(65537)
        if len(raw) > 65536:
            abort(400)
        data = json.loads(raw)
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
        size = len(payload.encode('utf-8'))
    except (ValueError, RecursionError):
        abort(400)
    if not isinstance(data, dict) or not data or size > 65536:
        abort(400)
    row = MachineProposal(id=str(uuid4()), key_id=g.machine_key_id, payload=payload,
                          status='pending', created_at=utcnow())
    db.session.add(row)
    db.session.commit()
    return envelope(proposal_id=row.id, status=row.status), 202
