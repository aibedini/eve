"""Chat drafts for X-UI recovery policies. Approval is bound to one exact draft."""

import json
import secrets
import time

from sqlalchemy.exc import IntegrityError

from panel.extensions import db
from panel.models import Server, SystemSetting
from panel.services import audit, telegram_workspace, xui_recovery
from panel.services.permissions import normalize_role


PREFIX = 'telegram_recovery_draft:'
TTL = 600
METRICS = {'cpu': 'cpu_percent', 'ram': 'memory_percent',
           'network': 'network_kbps', 'xray': 'xray_down'}


def operator(bot, user_id):
    if not user_id or bot.owner_admin_id is not None:
        return None
    admin = telegram_workspace.operator_for(user_id, bot)
    return admin if normalize_role(admin) == 'superadmin' else None


def parse_rule(text):
    parts = text.split()
    if len(parts) != 7 or len(text) > 240:
        raise ValueError('invalid_rule')
    sid, mode, join, duration, cooldown, notify, checks = parts
    try:
        conditions = []
        for check in checks.split(','):
            metric, value = check.split('=', 1)
            conditions.append({'metric': METRICS[metric], 'value': float(value)})
        channel, _, chat_id = notify.partition(':')
        if chat_id and channel != 'custom':
            raise ValueError('invalid_destination')
        return {'server_id': int(sid), 'mode': mode, 'join': join, 'duration': int(duration),
                'cooldown': int(cooldown), 'notify': channel, 'chat_id': chat_id, 'conditions': conditions}
    except (ValueError, KeyError) as exc:
        raise ValueError('invalid_rule') from exc


def _key(bot_id, user_id):
    return f'{PREFIX}{bot_id}:{user_id}'


def _read(value):
    try:
        draft = json.loads(value or '{}')
        return draft if isinstance(draft, dict) else {}
    except (TypeError, ValueError):
        return {}


def _server_ids():
    return {row.id for row in Server.query.filter_by(enabled=True, hidden=False)}


def create_draft(bot, user_id, rule, now=None):
    admin = operator(bot, user_id)
    if admin is None:
        return None
    normalized = xui_recovery.normalize_rules([rule], _server_ids())[0]
    baseline = next((row for row in xui_recovery.rules() if row['server_id'] == normalized['server_id']), None)
    draft = {'rule': normalized, 'baseline': baseline, 'nonce': secrets.token_urlsafe(9),
             'actor_id': admin.id, 'until': (time.time() if now is None else now) + TTL}
    key = _key(bot.id, user_id)
    row = db.session.get(SystemSetting, key)
    if row is None:
        row = SystemSetting(key=key)
        db.session.add(row)
    row.value = json.dumps(draft)
    try:
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise ValueError('draft_conflict') from exc
    return draft


def pending(bot, now=None):
    stamp = time.time() if now is None else now
    prefix = _key(bot.id, '')
    rows = (SystemSetting.query.filter(SystemSetting.key.startswith(prefix, autoescape=True))
            .order_by(SystemSetting.key).limit(64))
    for row in rows:
        draft = _read(row.value)
        if draft.get('until', 0) > stamp:
            yield int(row.key.removeprefix(prefix)), draft


def cancel_draft(bot, user_id, nonce):
    if operator(bot, user_id) is None:
        return False
    row = db.session.get(SystemSetting, _key(bot.id, user_id), populate_existing=True)
    if row is None or _read(row.value).get('nonce') != nonce:
        return False
    removed = SystemSetting.query.filter_by(key=row.key, value=row.value).delete(synchronize_session=False)
    db.session.commit()
    return bool(removed)


def apply_draft(bot, approver_id, requester_id, nonce, now=None):
    approver = operator(bot, approver_id)
    requester = operator(bot, requester_id)
    if approver is None or requester is None or approver.id == requester.id:
        return 'second_admin_required'
    stamp = time.time() if now is None else now
    key = _key(bot.id, requester_id)
    row = db.session.get(SystemSetting, key, populate_existing=True)
    value = row.value if row else None
    draft = _read(value)
    if not draft or draft.get('nonce') != nonce or draft.get('actor_id') != requester.id or draft['until'] <= stamp:
        return 'draft_expired'
    settings = db.session.get(SystemSetting, xui_recovery.RULES_KEY, populate_existing=True)
    original = settings.value if settings else None
    rules = xui_recovery.rules()
    new = draft['rule']
    existing = next((rule for rule in rules if rule['server_id'] == new['server_id']), None)
    if existing != draft['baseline']:
        return 'rule_changed'
    try:
        updated = xui_recovery.normalize_rules(
            [rule for rule in rules if rule['server_id'] != new['server_id']] + [new], _server_ids())
    except ValueError as exc:
        return str(exc)
    try:
        if not SystemSetting.query.filter_by(key=key, value=value).delete(synchronize_session=False):
            db.session.rollback()
            return 'draft_expired'
        if settings is None:
            db.session.add(SystemSetting(key=xui_recovery.RULES_KEY, value=json.dumps(updated)))
        elif not SystemSetting.query.filter_by(key=settings.key, value=original).update(
                {'value': json.dumps(updated)}, synchronize_session=False):
            db.session.rollback()
            return 'rule_changed'
        audit.record('xui.recovery.telegram_policy', target=('Server', new['server_id']), actor=approver,
                     meta={'requester': requester.id, 'mode': new['mode'], 'join': new['join'],
                           'conditions': new['conditions'], 'duration': new['duration']})
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return 'rule_changed'
    return 'saved'
