"""Superadmin-configured, sustained-condition recovery for a single X-UI panel."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from statistics import median

import requests
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from panel.adapters.xui import extract_base_and_webpath, fetch_server_status, get_xui_session
from panel.core.redis_client import get_redis
from panel.extensions import db
from panel.models import Admin, HealthLog, Server, SystemSetting
from panel.services import xui_live

RULES_KEY = 'xui_recovery_rules'
STATE_PREFIX = 'xui_recovery_state:'
DAILY_KEY = 'xui_daily_restart_servers'
DAILY_PREFIX = 'xui_daily_restart_state:'
ONLINE_PREFIX = 'xui_online_history:'
LOG_CATEGORY = 'xui_recovery'
METRICS = {
    'cpu_percent': ('gte', 0, 100),
    'memory_percent': ('gte', 0, 100),
    'network_kbps': ('lte', 0, 1_000_000),
    'xray_down': ('gte', 1, 1),
}
SAMPLE_SECONDS = 10
MAX_GAP = 25
ONLINE_INTERVAL = 300
QUIET_WINDOW = 1800
DAY = 86400
RESTART_SPACING = 900
# Two consecutive daily targets can be less than 24 hours apart.
DAILY_COOLDOWN = DAY // 2


def _setting(key, fallback):
    row = db.session.get(SystemSetting, key)
    return _decode(row.value if row else None, fallback)


def _decode(value, fallback):
    try:
        result = json.loads(value) if value is not None else fallback
        return result if isinstance(result, type(fallback)) else fallback
    except (ValueError, TypeError):
        return fallback


def rules():
    return _setting(RULES_KEY, [])


def server_state(server_id):
    return _setting(STATE_PREFIX + str(server_id), {})


def normalize_rules(data, server_ids):
    if not isinstance(data, list) or len(data) > 32:
        raise ValueError('invalid_rules')
    result = []
    seen = set()
    for rule in data:
        if not isinstance(rule, dict):
            raise ValueError('invalid_rule')
        sid = rule.get('server_id')
        mode, join = rule.get('mode'), rule.get('join')
        duration, cooldown = rule.get('duration'), rule.get('cooldown')
        notify, custom = rule.get('notify'), str(rule.get('chat_id') or '').strip()
        conditions = rule.get('conditions')
        if (type(sid) is not int or sid not in server_ids or sid in seen
                or mode not in ('off', 'observe', 'restart') or join not in ('all', 'any')
                or type(duration) is not int or not 30 <= duration <= 3600
                or type(cooldown) is not int or not 900 <= cooldown <= 86400
                or notify not in ('none', 'backup', 'admins', 'custom')
                or (notify == 'custom' and not _valid_chat(custom))
                or not isinstance(conditions, list) or not 1 <= len(conditions) <= len(METRICS)):
            raise ValueError('invalid_rule')
        checks = {}
        for condition in conditions:
            if not isinstance(condition, dict):
                raise ValueError('invalid_condition')
            metric, value = condition.get('metric'), condition.get('value')
            if not isinstance(metric, str) or metric not in METRICS or metric in checks:
                raise ValueError('invalid_condition')
            _, low, high = METRICS[metric]
            if type(value) not in (int, float) or not low <= value <= high:
                raise ValueError('invalid_condition')
            checks[metric] = value
        if mode == 'restart' and 'network_kbps' in checks and (join == 'any' or len(checks) == 1):
            raise ValueError('network_requires_confirmation')
        seen.add(sid)
        result.append({'server_id': sid, 'mode': mode, 'join': join, 'duration': duration,
                       'cooldown': cooldown, 'notify': notify, 'chat_id': custom if notify == 'custom' else '',
                       'conditions': [{'metric': key, 'value': value} for key, value in checks.items()]})
    return result


def _valid_chat(value):
    try:
        number = int(value)
        return str(number) == value and 0 < abs(number) < 2**63
    except (ValueError, TypeError):
        return False


def _metrics(status):
    up, down = status.get('upload_bps'), status.get('download_bps')
    xray = status.get('xray_state')
    return {'cpu_percent': status.get('cpu_percent'), 'memory_percent': status.get('memory_percent'),
            'network_kbps': round((up + down) * 8 / 1000, 2) if up is not None and down is not None else None,
            'xray_down': int(xray in ('error', 'stopped', 'stop')) if xray in ('running', 'error', 'stopped', 'stop') else None}


def _sample(server, now, conditions):
    live = None
    redis = get_redis()
    if redis is not None and server.id in xui_live.configured_servers():
        try:
            value = json.loads(redis.get(xui_live.cache_key(server.id)) or b'{}')
            stamp = value.get('sampled_at')
            if type(stamp) in (float, int) and 0 <= now - stamp <= xui_live.STATUS_TTL:
                live = stamp, 'websocket', _metrics(value)
                if all(live[2].get(check['metric']) is not None for check in conditions):
                    return live
        except Exception:
            pass
    session, error = get_xui_session(server)
    if session is not None and not error:
        status, error, _ = fetch_server_status(session, server.host, server.panel_type)
        if not error and status:
            sample = dict(status, upload_bps=status.get('network_up_bps'), download_bps=status.get('network_down_bps'))
            metrics = _metrics(sample)
            if live is None or all(metrics.get(check['metric']) is not None for check in conditions):
                return time.time(), 'rest', metrics
    return live


def evaluate(rule, previous, sample):
    if sample is None:
        return {'state': 'no_data'}, False
    stamp, source, values = sample
    matches = []
    for condition in rule['conditions']:
        key, expected = condition['metric'], condition['value']
        actual = values.get(key)
        if actual is None:
            matches.append(None)
        elif METRICS[key][0] == 'gte':
            matches.append(actual >= expected)
        else:
            matches.append(actual <= expected)
    met = all(match is True for match in matches) if rule['join'] == 'all' else True in matches
    state = {'state': 'monitoring', 'sampled_at': stamp, 'source': source, 'values': values,
             'matched': [check['metric'] for check, match in zip(rule['conditions'], matches) if match]}
    if not met:
        state['state'] = 'insufficient_metrics' if None in matches else 'monitoring'
        return state, False
    last_stamp = previous.get('sampled_at', 0)
    if stamp <= last_stamp:
        return previous, False
    since = (previous.get('since') or stamp) if 0 < stamp - last_stamp <= MAX_GAP else stamp
    state.update(state='holding', since=since)
    return state, stamp - since >= rule['duration']


def _reserve(server_id, rule, stamp, *, prefix=STATE_PREFIX):
    key = prefix + str(server_id)
    row = db.session.get(SystemSetting, key, populate_existing=True)
    old = row.value if row else None
    previous = _decode(old, {})
    if stamp - previous.get('attempted_at', 0) < rule['cooldown']:
        return False
    value = json.dumps({'attempted_at': stamp, 'result': 'reserved', 'mode': rule['mode']})
    try:
        if row is None:
            db.session.add(SystemSetting(key=key, value=value))
        elif not SystemSetting.query.filter_by(key=key, value=old).update({'value': value}, synchronize_session=False):
            db.session.rollback()
            return False
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False
    return True


def _restart(server):
    session, error = get_xui_session(server)
    if session is None or error:
        return 'auth_unavailable'
    base, prefix = extract_base_and_webpath(server.host)
    try:
        with session.post(base + prefix + '/panel/api/setting/restartPanel',
                          json={}, timeout=(3, 8), allow_redirects=False, stream=True) as response:
            if response.status_code in (401, 403, 404, 405):
                return 'rejected_' + str(response.status_code)
            if response.status_code != 200:
                return 'unconfirmed'
            body = bytearray()
            for chunk in response.iter_content(1024):
                body.extend(chunk)
                if len(body) > 4096:
                    return 'unconfirmed'
            result = json.loads(body)
            return 'acknowledged' if isinstance(result, dict) and result.get('success') is True else 'rejected'
    except (requests.RequestException, ValueError):
        # A restarting listener can close before the HTTP response arrives.
        return 'unconfirmed'


def _alert(rule, message):
    from app import _telegram_bot_api_client
    from panel.jobs.messaging import _notification_bot_for_reseller
    from panel.services.backup import _get_telegram_backup_settings, _telegram_backup_route_proxies
    from telegram_bot_runtime import TelegramBotApi, TelegramRoute

    notify = rule['notify']
    if notify == 'none':
        return 'off'
    if notify == 'backup':
        cfg = _get_telegram_backup_settings()
        chat = str(cfg.get('chat_id') or '').strip()
        if not cfg.get('bot_token') or not _valid_chat(chat):
            return 'not_configured'
        proxies, error = _telegram_backup_route_proxies(cfg)
        if error:
            return 'route_unavailable'
        api = TelegramBotApi(cfg['bot_token'], [TelegramRoute('backup', proxies)])
        destinations = {int(chat)}
    else:
        bot = _notification_bot_for_reseller(None)
        if bot is None:
            return 'not_configured'
        api = _telegram_bot_api_client(bot)
        destinations = {int(rule['chat_id'])} if notify == 'custom' else {
            int(admin.telegram_id) for admin in Admin.query.filter_by(enabled=True)
            if (admin.is_superadmin or admin.role in ('admin', 'superadmin'))
            and _valid_chat(str(admin.telegram_id or '').strip()) and int(admin.telegram_id) > 0
        }
    if not destinations:
        return 'not_configured'
    delivered = set()
    for chat in sorted(destinations):
        try:
            api.send_message(chat, message)
            delivered.add(chat)
        except Exception:
            continue
    return 'sent' if delivered == destinations else 'partial' if delivered else 'failed'


def _persist_state(server_id, state):
    key = STATE_PREFIX + str(server_id)
    row = db.session.get(SystemSetting, key, populate_existing=True)
    value = _decode(row.value if row else None, {})
    if row is None:
        row = SystemSetting(key=key)
        db.session.add(row)
    value.update(state)
    if row.value == json.dumps(value):
        return
    row.value = json.dumps(value)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()


def _eligible(server):
    return (server is not None and server.enabled and not server.hidden
            and not server.allow_insecure and server.host.startswith('https://')
            and server.panel_type in ('auto', 'sanaei'))


def _log_details(server, rule, state, kind, **extra):
    return {
        'kind': kind, 'server_id': server.id, 'server_name': server.name, 'mode': rule['mode'],
        'join': rule['join'], 'duration': rule['duration'], 'source': state.get('source'),
        'checks': [{'metric': check['metric'], 'threshold': check['value'],
                    'value': state.get('values', {}).get(check['metric']),
                    'matched': check['metric'] in state.get('matched', [])}
                   for check in rule['conditions']],
        **extra,
    }


def history(limit=50):
    rows = (HealthLog.query.filter(or_(
        HealthLog.category == LOG_CATEGORY,
        and_(HealthLog.category == 'server', HealthLog.message.like('Eve · % · X-UI recovery%')),
    )).order_by(HealthLog.timestamp.desc(), HealthLog.id.desc()).limit(limit).all())
    return [{'id': row.id, 'at': row.timestamp.isoformat() + 'Z' if row.timestamp else None,
             'message': row.message, **_decode(row.details, {})} for row in rows]


def run_check(app, rule, previous):
    from app import _add_health_log

    with app.app_context():
        server_id = rule['server_id']
        server = db.session.get(Server, server_id)
        if not _eligible(server):
            state = {'state': 'server_ineligible', 'since': None}
            _persist_state(server_id, state)
            return state
        state, trigger = evaluate(rule, previous, _sample(server, time.time(), rule['conditions']))
        stamp = time.time()
        newly_matched = set(state.get('matched', ())) - set(previous.get('matched', ()))
        if newly_matched:
            _add_health_log('info', LOG_CATEGORY, f'X-UI recovery conditions matched for {server.name}',
                            details=_log_details(server, rule, state, 'condition_matched',
                                                 newly_matched=sorted(newly_matched)))
        if state.get('since') is not None and state['since'] == previous.get('since') and previous.get('acted'):
            state.update(state='cooldown', acted=True)
        elif trigger:
            # Read the current policy after the sample, before any external side effect.
            db.session.expire_all()
            if rule not in rules():
                return {}
            if not _eligible(db.session.get(Server, server_id, populate_existing=True)):
                state = {'state': 'server_ineligible', 'since': None}
                _persist_state(server_id, state)
                return state
            if rule['mode'] == 'restart' and _recent_restart(server_id, DAILY_PREFIX, stamp):
                state['state'] = 'cooldown'
                _persist_state(server_id, state)
                return state
            if not _reserve(server_id, rule, stamp):
                state['state'] = 'cooldown'
                state['acted'] = True
                _add_health_log('info', LOG_CATEGORY, f'X-UI recovery cooldown for {server.name}',
                                details=_log_details(server, rule, state, 'cooldown'))
            else:
                result = _restart(server) if rule['mode'] == 'restart' else 'observation_only'
                conditions = ', '.join(f"{check['metric']}={state['values'].get(check['metric'])}"
                                       f" ({METRICS[check['metric']][0]} {check['value']})" for check in rule['conditions'])
                message = f"Eve · {server.name} · X-UI recovery\nResult: {result}\n{rule['join'].upper()} for {rule['duration']}s · {state['source']}\n{conditions}"
                _persist_state(server_id, {'result': result})
                try:
                    notification = _alert(rule, message)
                except Exception:
                    notification = 'failed'
                _persist_state(server_id, {'telegram': notification})
                _add_health_log('warning', LOG_CATEGORY, message,
                                details=_log_details(server, rule, state, 'action',
                                                     result=result, telegram=notification))
                state.update(state='cooldown', acted=True)
        state.setdefault('since', None)
        state.setdefault('acted', False)
        _persist_state(server_id, state)
        return state


def daily_servers():
    return _setting(DAILY_KEY, [])


def remove_daily_server(server_id):
    enabled = daily_servers()
    if server_id in enabled:
        db.session.get(SystemSetting, DAILY_KEY).value = json.dumps(
            [sid for sid in enabled if sid != server_id])
    SystemSetting.query.filter(SystemSetting.key.in_(
        [prefix + str(server_id) for prefix in (DAILY_PREFIX, ONLINE_PREFIX)]
    )).delete(synchronize_session=False)


def _recent_restart(server_id, prefix, now):
    state = _setting(prefix + str(server_id), {})
    return state.get('mode') == 'restart' and now - state.get('attempted_at', 0) < RESTART_SPACING


def _current_online(server_id, rest, now):
    live = xui_live.fresh_status(server_id, now=now) or {}
    candidates = [
        (live.get('online_sampled_at'), live.get('online_count'), 'websocket'),
        (rest.get('at'), rest.get('count'), 'rest'),
    ]
    valid = [sample for sample in candidates if type(sample[0]) in (int, float)
             and type(sample[1]) is int and sample[1] >= 0 and 0 <= now - sample[0] <= ONLINE_INTERVAL]
    return max(valid, key=lambda sample: sample[0], default=None)


def online_profile(history, now):
    """Aim at the half hour that was quietest on the last complete UTC day.

    A rolling 24 hours would move the target: the half hours before it keep
    becoming the new minimum, and the restart slips to the next day again.
    """
    recent = [sample for sample in history if 0 <= now - sample[0] <= DAY]
    today = int(now // DAY) * DAY
    windows = {}
    for at, count, _source in history:
        if today - DAY <= at < today:
            windows.setdefault(int(at // QUIET_WINDOW), []).append(count)
    covered = {index: median(counts) for index, counts in windows.items() if len(counts) >= 3}
    best = min(covered, key=lambda index: (covered[index], index)) if len(covered) >= 36 else None
    suggested = None if best is None else best * QUIET_WINDOW + DAY
    if suggested is not None and now >= suggested + QUIET_WINDOW:
        suggested += DAY
    return {
        'minimum': min(recent, key=lambda sample: (sample[1], -sample[0]), default=None),
        'latest': max(recent, default=None),
        'samples': len(recent),
        'windows': len(covered),
        'suggested_at': suggested,
        'typical_online': covered.get(best),
    }


def _daily_due(profile, online, now):
    at, typical = profile['suggested_at'], profile['typical_online']
    if at is None or not at <= now < at + QUIET_WINDOW:
        return False
    # Nights differ, so only an unusually busy one holds the restart back.
    return online <= max(typical * 1.5, typical + 5)


def _collect_online(servers, now):
    from panel.core.redis_client import GLOBAL_SERVER_DATA

    rest = {row.get('server_id'): row.get('online_measurement') or {}
            for row in GLOBAL_SERVER_DATA.get('servers_status') or []
            if row.get('success') and row.get('reachable') is not False}
    rows = _settings_by_prefix(ONLINE_PREFIX, servers)
    due = {}
    enabled = set(daily_servers())
    attempts = _settings_by_prefix(DAILY_PREFIX, enabled)
    for sid in servers:
        row = rows.get(sid)
        history = _decode(row.value, []) if row else []
        sample = _current_online(sid, rest.get(sid, {}), now)
        if sample and (not history or sample[0] // ONLINE_INTERVAL > history[-1][0] // ONLINE_INTERVAL):
            history = [point for point in history if now - point[0] < 2 * DAY]
            # Same shape as the stored samples: online_profile orders them together.
            history.append(list(sample))
            if row is None:
                row = SystemSetting(key=ONLINE_PREFIX + str(sid))
                db.session.add(row)
            row.value = json.dumps(history)
        last = _decode(attempts[sid].value, {}).get('attempted_at', 0) if sid in attempts else 0
        if sid in enabled and sample and now - last >= DAILY_COOLDOWN:
            profile = online_profile(history, now)
            if _daily_due(profile, sample[1], now):
                due[sid] = profile
    db.session.commit()
    return due


def _settings_by_prefix(prefix, server_ids):
    rows = SystemSetting.query.filter(SystemSetting.key.in_([prefix + str(sid) for sid in server_ids])).all()
    return {int(row.key.removeprefix(prefix)): row for row in rows}


def _run_daily(app, sid, profile):
    from app import _add_health_log
    from panel.core.redis_client import GLOBAL_SERVER_DATA

    with app.app_context():
        now = time.time()
        server = db.session.get(Server, sid)
        if sid not in daily_servers() or not _eligible(server) or _recent_restart(sid, STATE_PREFIX, now):
            return
        row = next((item for item in GLOBAL_SERVER_DATA.get('servers_status') or []
                    if item.get('server_id') == sid and item.get('success')
                    and item.get('reachable') is not False), {})
        sample = _current_online(sid, row.get('online_measurement') or {}, now)
        if sample is None or not _daily_due(profile, sample[1], now):
            return
        if not _reserve(sid, {'mode': 'restart', 'cooldown': DAILY_COOLDOWN}, now, prefix=DAILY_PREFIX):
            return
        result = _restart(server)
        message = f'Eve · {server.name} · Daily X-UI restart\nOnline: {sample[1]} · Result: {result}'
        rule = next((item for item in rules() if item['server_id'] == sid), {'notify': 'backup'})
        try:
            notification = _alert(rule, message)
        except Exception:
            notification = 'failed'
        row = db.session.get(SystemSetting, DAILY_PREFIX + str(sid))
        row.value = json.dumps({'mode': 'restart', 'attempted_at': now, 'result': result,
                                'online': sample[1], 'telegram': notification})
        db.session.commit()
        _add_health_log('warning', LOG_CATEGORY, message,
                        details={'kind': 'daily_restart', 'server_id': sid, 'server_name': server.name,
                                 'online': sample[1], 'source': sample[2], 'result': result,
                                 'telegram': notification})


def daily_view():
    servers = Server.query.filter_by(enabled=True, hidden=False).order_by(Server.name).all()
    ids = [server.id for server in servers]
    history = _settings_by_prefix(ONLINE_PREFIX, ids)
    state = _settings_by_prefix(DAILY_PREFIX, ids)
    enabled = set(daily_servers())
    now = time.time()
    return [{'id': server.id, 'name': server.name, 'eligible': _eligible(server),
             'enabled': server.id in enabled,
             'last_run': _decode(state[server.id].value, {}) if server.id in state else {},
             **online_profile(_decode(history[server.id].value, []) if server.id in history else [], now)}
            for server in servers]


def worker():
    from app import app

    workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='xui-recovery')
    pending = {}
    observed = {}
    scheduled = {}
    online_due = {}
    next_collection = 0
    while True:
        try:
            with app.app_context():
                active = {rule['server_id']: rule for rule in rules() if rule['mode'] != 'off'}
            for sid, (rule, task) in list(pending.items()):
                if task.done():
                    del pending[sid]
                    try:
                        result = task.result()
                        if rule is not None:
                            observed[sid] = (rule, result)
                    except Exception:
                        observed.pop(sid, None)
                        app.logger.warning('X-UI recovery check failed for server %d', sid)
            for sid in observed.keys() - active.keys():
                observed.pop(sid, None)
            now = time.monotonic()
            if now >= next_collection:
                next_collection = now + 60
                with app.app_context():
                    ids = [sid for (sid,) in db.session.query(Server.id).filter_by(enabled=True, hidden=False)]
                    online_due = _collect_online(ids, time.time())
            for sid in list(online_due):
                if len(pending) >= 4:
                    break
                if sid not in pending:
                    pending[sid] = (None, workers.submit(_run_daily, app, sid, online_due.pop(sid)))
            for sid in scheduled.keys() - active.keys():
                scheduled.pop(sid, None)
            for sid, rule in sorted(active.items(), key=lambda item: scheduled.get(item[0], 0)):
                if len(pending) >= 4:
                    break
                if sid in pending or now < scheduled.get(sid, 0):
                    continue
                previous_rule, previous = observed.get(sid, (None, {}))
                pending[sid] = (rule, workers.submit(run_check, app, rule, previous if previous_rule == rule else {}))
                scheduled[sid] = now + SAMPLE_SECONDS
        except Exception as error:
            app.logger.warning('X-UI recovery pass failed: %s', type(error).__name__)
        time.sleep(3)


def view():
    saved = rules()
    ids = [rule['server_id'] for rule in saved]
    states = db.session.query(SystemSetting).filter(SystemSetting.key.in_([STATE_PREFIX + str(sid) for sid in ids])).all()
    servers = Server.query.filter_by(enabled=True).order_by(Server.name).all()
    return {'rules': saved, 'states': {row.key.removeprefix(STATE_PREFIX): _decode(row.value, {}) for row in states},
            'servers': [{'id': item.id, 'name': item.name} for item in servers if not item.hidden]}
