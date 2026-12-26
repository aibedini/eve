"""Periodic reachability checks of the servers, and the admin alerts."""
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

from panel.adapters import reachability_probes
from panel.core.digits import to_persian_digits
from panel.core.redis_client import GLOBAL_SERVER_DATA
from panel.extensions import db
from panel.jobs.bnqo import bnqo_send_telegram_alert
from panel.models import Server, ServerReachability
from panel.services import reachability

POLL_SECONDS = 15
MAX_PER_TICK = 20
_BACKOFF_MINUTES = (5, 10, 20, 30)
_backoff = {'until': None, 'step': 0}
_TEHRAN_OFFSET = timedelta(hours=3, minutes=30)
_BAD_STATES = ('iran_access', 'iran_blocked', 'down')
_FIELDS = ('state', 'candidate', 'candidate_rounds', 'since', 'checked_at',
           'next_check_at', 'first_candidate_at')
_HEADLINES = {
    'iran_access': '🔴 سرور «{name}» (#{id}) ایران اکسس شده است',
    'iran_blocked': '🔴 سرور «{name}» (#{id}) در ایران فیلتر شده است',
    'down': '🔴 سرور «{name}» (#{id}) از هیچ‌جا جواب نمی‌دهد',
    'healthy': '🟢 سرور «{name}» (#{id}) دوباره وصل شد',
}


def _evidence(row):
    try:
        return json.loads(row.evidence_json)
    except (AttributeError, TypeError, ValueError):
        return {}


def _due_servers(now):
    """Create missing rows; return [(id, name, host, last port, state)] of the due servers."""
    servers = Server.query.filter(Server.enabled.is_(True)).all()
    rows = {row.server_id: row for row in ServerReachability.query.all()}
    due = []
    for server in servers:
        if server.hidden:
            continue
        row = rows.get(server.id)
        if row is None:
            db.session.add(ServerReachability(server_id=server.id))
        next_check = row.next_check_at if row else None
        if next_check is None or next_check <= now:
            due.append((next_check or datetime.min, server.id, server.name, server.host,
                        _evidence(row).get('port'), row.state if row else None))
    db.session.commit()
    return [item[1:] for item in sorted(due, key=lambda item: item[:2])[:MAX_PER_TICK]]


def _postpone(server_id, when):
    row = db.session.get(ServerReachability, server_id)
    if row is not None:
        row.next_check_at = when
        db.session.commit()


def _probe_round(probes, sleep, jobs, nodes):
    """Run {server_id: (kind, ip, port)}; return (number started, {server_id: regions})."""
    started = {}
    for index, (server_id, (kind, ip, port)) in enumerate(jobs.items()):
        if index:
            sleep(1)
        check_id = probes.start_check(kind, ip, port, nodes)
        if check_id:
            started[server_id] = (kind, check_id)
    results, pending = {}, dict(started)
    if started:
        sleep(10)
    for attempt in range(3):
        for server_id, (kind, check_id) in list(pending.items()):
            got = probes.read_check(kind, check_id, nodes)
            if got is None:
                continue
            results[server_id] = got[0]
            if got[1]:
                del pending[server_id]
        if not pending or attempt == 2:
            break
        sleep(5)
    return len(started), results


def _regions(counts):
    return reachability.region(*counts['iran']), reachability.region(*counts['abroad'])


def _try_other_ports(probes, sleep, nodes, targets, spare, first, pings):
    """A closed port is not a dead server: while ping answers, test its other ports.

    Updates ``targets`` and ``first`` with the first port that is not cut from both
    sides. All cut leaves the first port's result; an unanswered port leaves none.
    """
    cut = ('cut', 'cut')
    hunting = [server_id for server_id, ports in spare.items()
               if ports and server_id in first and server_id in pings
               and _regions(first[server_id]) == cut and 'up' in _regions(pings[server_id])]
    unanswered = set()
    while hunting:
        jobs = {server_id: ('tcp', targets[server_id][1], spare[server_id].pop(0))
                for server_id in hunting}
        results = _probe_round(probes, sleep, jobs, nodes)[1]
        for server_id, job in jobs.items():
            counts = results.get(server_id)
            if counts is None:
                unanswered.add(server_id)
            elif _regions(counts) != cut:
                targets[server_id], first[server_id] = job, counts
                unanswered.discard(server_id)
                hunting.remove(server_id)
        hunting = [server_id for server_id in hunting if spare[server_id]]
    for server_id in unanswered:
        del first[server_id]  # not every port is known to be closed: no verdict


def _observe(port, first, ping):
    """Classify one server's round; ``ping`` backs up a TCP cut seen abroad."""
    if not first:
        return None
    iran, abroad = _regions(first)
    # A service port firewalled to Iranian addresses must not look like Iran access.
    # With Iran cut as well it is a stopped service, and TCP stands.
    if port and iran == 'up' and abroad == 'cut':
        ping_abroad = _regions(ping)[1] if ping else 'unknown'
        if ping_abroad != 'cut':
            abroad = 'up' if ping_abroad == 'up' else 'unclear'
    return reachability.classify(iran, abroad)


def _apply(server_id, observed, evidence, probes, sleep, now, interval):
    """Advance one server's state machine; True when its confirmed state changed."""
    row = db.session.get(ServerReachability, server_id)
    if row is None:
        return False
    work = SimpleNamespace(**{name: getattr(row, name) for name in _FIELDS})
    db.session.commit()  # no transaction may stay open over the second source

    def confirm():
        counts = probes.globalping_regions(evidence['ip'], evidence['port'], sleep)
        if counts is None:
            return None
        evidence['second'] = counts
        answer = reachability.classify(*_regions(counts))
        # The second source is TCP only. A port that ping showed to be merely
        # firewalled looks like Iran access to it too, so that answer agrees.
        if (answer == 'iran_access' and observed == 'healthy'
                and _regions(evidence['first'])[1] == 'cut'):
            return observed
        return answer

    changed = reachability.advance(work, observed, confirm, now, interval)
    row = db.session.get(ServerReachability, server_id)
    if row is None:  # deleted meanwhile
        return False
    for name in _FIELDS:
        setattr(row, name, getattr(work, name))
    # Only rounds that match the confirmed state, so a retried alert keeps counts
    # that agree with its headline.
    if evidence.get('first') and observed == work.state:
        row.evidence_json = json.dumps(evidence)
    db.session.commit()
    return changed


def _alert_text(server_id, name, row):
    evidence = _evidence(row)
    counts, port = evidence.get('first') or {}, evidence.get('port')

    def fa(value):
        return to_persian_digits(value)

    iran, abroad = counts.get('iran') or (0, 0), counts.get('abroad') or (0, 0)
    lines = [
        _HEADLINES[row.state].format(name=name, id=fa(server_id)),
        '%s · از ایران: %s از %s · از خارج: %s از %s' % (
            'پورت %s' % fa(port) if port else 'پینگ',
            fa(iran[0]), fa(iran[1]), fa(abroad[0]), fa(abroad[1])),
    ]
    if row.since:
        lines.append('شروع: %s به وقت تهران' % fa((row.since + _TEHRAN_OFFSET).strftime('%H:%M')))
    if row.state in ('iran_access', 'iran_blocked') and (row.notice_mode or 'auto') == 'auto':
        lines.append('پیام آن در صفحهٔ اشتراک کاربران این سرور نمایش داده می‌شود.')
    return '\n'.join(lines)


def _alert(server_id, name):
    row = db.session.get(ServerReachability, server_id)
    state = row.state if row is not None else None
    if not state or state == row.alerted_state:
        db.session.commit()
        return
    if state == 'healthy' and row.alerted_state not in _BAD_STATES:
        row.alerted_state = state
        db.session.commit()
        return
    text = _alert_text(server_id, name, row)
    db.session.commit()
    delivered, recipients = bnqo_send_telegram_alert(text, release_db=True)
    if delivered or not recipients:
        row = db.session.get(ServerReachability, server_id)
        if row is not None:
            row.alerted_state = state
    db.session.commit()


def reachability_tick(now=None, probes=reachability_probes, sleep=time.sleep):
    """One pass over the due servers. Does nothing unless the checks are enabled."""
    from app import _add_health_log, app  # deferred: app-level helpers, avoids circular import
    enabled = reachability.checks_enabled()
    interval = timedelta(minutes=reachability.check_minutes())
    db.session.commit()
    if not enabled:
        return
    now = now or datetime.utcnow()
    if _backoff['until'] and now < _backoff['until']:
        return
    inbounds = [item for item in GLOBAL_SERVER_DATA.get('inbounds') or [] if 'public_tcp' in item]
    if not inbounds:
        return  # just started: without the service ports a ping would answer the wrong question
    servers = _due_servers(now)
    if not servers:
        return
    known = {str(item.get('server_id')) for item in inbounds}
    targets, spare, names = {}, {}, {}
    for server_id, name, host, last_port, state in servers:
        ip = reachability.target_ip(host)
        if ip is None:
            _postpone(server_id, now + timedelta(minutes=30))
            continue
        # Stay on the port that last worked; a server that is down starts over.
        ports = reachability.choose_ports(server_id, inbounds,
                                          prefer=None if state == 'down' else last_port)
        if not ports and last_port and str(server_id) not in known:
            ports = [last_port]  # the panel is unreadable, which is when this check matters
        port = ports[0] if ports else None
        spare[server_id] = ports[1:]
        targets[server_id] = ('tcp' if port else 'ping', ip, port)
        names[server_id] = name
    if not targets:
        return

    nodes = probes.nodes()
    started, first = _probe_round(probes, sleep, targets, nodes) if nodes else (0, {})
    if not started:
        minutes = _BACKOFF_MINUTES[min(_backoff['step'], len(_BACKOFF_MINUTES) - 1)]
        _backoff.update(until=now + timedelta(minutes=minutes), step=_backoff['step'] + 1)
        return
    _backoff.update(until=None, step=0)

    ping_jobs = {
        server_id: ('ping', ip, None)
        for server_id, (kind, ip, _port) in targets.items()
        if kind == 'tcp' and server_id in first and 'cut' in _regions(first[server_id])
    }
    pings = _probe_round(probes, sleep, ping_jobs, nodes)[1] if ping_jobs else {}
    _try_other_ports(probes, sleep, nodes, targets, spare, first, pings)

    for server_id, (_kind, ip, port) in targets.items():
        try:
            observed = _observe(port, first.get(server_id), pings.get(server_id))
            evidence = {'ip': ip, 'port': port, 'first': first.get(server_id),
                        'ping': pings.get(server_id)}
            if _apply(server_id, observed, evidence, probes, sleep, now, interval):
                state = db.session.get(ServerReachability, server_id).state
                db.session.commit()
                _add_health_log('critical' if state in _BAD_STATES else 'info', 'server',
                                'Server #%s reachability: %s' % (server_id, state))
            _alert(server_id, names[server_id])
        except Exception as exc:
            db.session.rollback()
            app.logger.warning('[reachability] server %s failed: %s', server_id, type(exc).__name__)


def reachability_worker():
    from app import app  # deferred: app-level helper, avoids circular import
    while True:
        try:
            with app.app_context():
                try:
                    reachability_tick()
                finally:
                    db.session.remove()
        except Exception as exc:
            app.logger.warning('[reachability] tick failed: %s', type(exc).__name__)
        time.sleep(POLL_SECONDS)
