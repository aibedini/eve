"""Server reachability from Iran and abroad: classification, state machine, notices.

Probing lives in panel/adapters/reachability_probes.py, scheduling and alerts in
panel/jobs/reachability.py.
"""
import ipaddress
import json
import socket
from datetime import datetime, timedelta
from urllib.parse import urlparse

from panel.extensions import db
from panel.models import ServerReachability, SystemSetting

STATES = ('healthy', 'iran_access', 'iran_blocked', 'down')
NOTICE_MODES = ('auto', 'off', 'iran_access', 'iran_blocked', 'mci_blocked')
# Opt-in: the checks send server IPs and ports to outside services.
SETTING = 'reachability_checks_enabled'
FRESH_FOR = timedelta(minutes=45)
# How often a healthy server is checked; anything else is rechecked within RECHECK_BAD.
INTERVAL_SETTING = 'reachability_check_minutes'
CHECK_MINUTES = (15, 30, 60)
RECHECK_BAD = timedelta(minutes=15)
RECHECK_SOON = timedelta(seconds=60)

NOTICES = {
    'iran_access': {
        'fa': 'ارتباط این سرور با اینترنت بین‌الملل قطع شده است. در حال پیگیری هستیم.',
        'en': 'This server has lost its international connection. We are working on it.',
    },
    'iran_blocked': {
        'fa': 'دسترسی به این سرور از داخل ایران مختل شده است. در حال پیگیری هستیم.',
        'en': 'Access to this server from inside Iran is disrupted. We are working on it.',
    },
    'mci_blocked': {
        'fa': 'این سرور فعلاً روی اینترنت همراه اول مشکل دارد. با وای‌فای یا سیم‌کارت دیگر امتحان کنید.',
        'en': 'This server currently has a problem on Hamrah-e Aval mobile internet. Try Wi-Fi or another SIM.',
    },
}

_UDP_PROTOCOLS = {'hysteria', 'hysteria2', 'wireguard', 'tuic'}
_UDP_NETWORKS = {'kcp', 'mkcp', 'quic', 'hysteria'}


def checks_enabled():
    row = db.session.get(SystemSetting, SETTING)
    return row is not None and str(row.value).strip().lower() in ('1', 'true', 'on', 'yes')


def check_minutes():
    row = db.session.get(SystemSetting, INTERVAL_SETTING)
    try:
        value = int(str(row.value).strip())
    except (AttributeError, TypeError, ValueError):
        return CHECK_MINUTES[0]
    return value if value in CHECK_MINUTES else CHECK_MINUTES[0]


def region(ok, answered):
    if answered < 3:
        return 'unknown'
    ratio = ok / answered
    if ratio >= 0.6:
        return 'up'
    if ratio <= 0.2:
        return 'cut'
    return 'unclear'


def classify(iran, abroad):
    return {
        ('up', 'up'): 'healthy',
        ('up', 'cut'): 'iran_access',
        ('cut', 'up'): 'iran_blocked',
        ('cut', 'cut'): 'down',
    }.get((iran, abroad))


def advance(row, observed, confirm, now, interval):
    """Apply one round to ``row``. True when the confirmed state changed.

    A new state needs two rounds plus the second source (``confirm``), or four
    rounds when that source is unavailable. ``interval`` is the pause after a
    healthy result.
    """
    def pause(state):
        return interval if state == 'healthy' else min(interval, RECHECK_BAD)

    if observed is None:
        row.next_check_at = now + min(interval, RECHECK_BAD)
        return False
    if observed == row.state:
        row.candidate, row.candidate_rounds, row.first_candidate_at = None, 0, None
        row.checked_at = now
        row.next_check_at = now + pause(observed)
        return False
    if observed == row.candidate:
        row.candidate_rounds = (row.candidate_rounds or 0) + 1
    else:
        row.candidate, row.candidate_rounds, row.first_candidate_at = observed, 1, now
    if row.candidate_rounds < 2:
        row.next_check_at = now + RECHECK_SOON
        return False
    second = confirm()
    if second is None and row.candidate_rounds < 4:
        row.next_check_at = now + RECHECK_SOON
        return False
    if second not in (None, observed):
        row.next_check_at = now + min(interval, RECHECK_BAD)
        return False
    row.next_check_at = now + pause(observed)
    row.state, row.since, row.checked_at = observed, row.first_candidate_at, now
    row.candidate, row.candidate_rounds, row.first_candidate_at = None, 0, None
    return True


def _clients(inbound):
    return inbound.get('client_count') or len(inbound.get('clients') or [])


def is_public_tcp(inbound):
    """True when a raw panel inbound accepts TCP on a public address.

    Computed while the raw inbound is at hand, so the cached copy (which resellers
    can read) carries a yes/no instead of the bind address. An inbound with a
    ``nodeId`` runs on a remote 3x-ui node, not on this server's address.
    """
    stream = inbound.get('streamSettings')
    if isinstance(stream, str):
        try:
            stream = json.loads(stream)
        except ValueError:
            stream = None
    network = str((stream or {}).get('network') or 'tcp') if isinstance(stream, dict) else 'tcp'
    listen = str(inbound.get('listen') or '').strip().lower()
    remote = str(inbound.get('nodeId') or 0).strip() not in ('', '0')
    return not (remote or listen.startswith(('127.', '/', '@')) or listen in ('::1', '[::1]', 'localhost')
                or str(inbound.get('protocol') or '').lower() in _UDP_PROTOCOLS
                or network.lower() in _UDP_NETWORKS)


def choose_ports(server_id, inbounds, prefer=None, limit=3):
    """Up to ``limit`` TCP ports of this server to test (cached inbounds).

    The ports most clients use come first; ``prefer`` leads while it is still one of them.
    """
    clients = {}
    for inbound in inbounds or []:
        try:
            if (int(inbound.get('server_id')) != int(server_id) or not inbound.get('enable')
                    or not inbound.get('public_tcp')):
                continue
            port = int(inbound.get('port'))
        except (AttributeError, TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            clients[port] = max(clients.get(port, 0), _clients(inbound))
    ports = sorted(clients, key=lambda port: (port != prefer, -clients[port], port))
    return ports[:limit]


def target_ip(host):
    """Public IPv4 of the panel URL's host, or None."""
    try:
        text = str(host or '').strip()
        name = urlparse(text if '://' in text else '//' + text).hostname
        if not name:
            return None
        for info in socket.getaddrinfo(name, None, socket.AF_INET):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_global and not ip.is_multicast:
                return str(ip)
    except (OSError, ValueError, UnicodeError):
        return None
    return None


def public_notice(server_id, lang, now=None):
    """The customer notice for a server: {'state', 'text'} or None. Never raises."""
    try:
        row = db.session.get(ServerReachability, server_id)
        if row is None:
            return None
        mode = row.notice_mode or 'auto'
        if mode == 'off':
            return None
        if mode in NOTICES:
            state = mode
        else:
            now = now or datetime.utcnow()
            if (row.state not in ('iran_access', 'iran_blocked') or row.checked_at is None
                    or now - row.checked_at > FRESH_FOR or not checks_enabled()):
                return None
            state = row.state
        return {'state': state, 'text': NOTICES[state]['fa' if lang == 'fa' else 'en']}
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        return None


def admin_payload(server_ids, now=None):
    now = now or datetime.utcnow()
    ids = list(server_ids)
    if not ids:
        return {}
    rows = ServerReachability.query.filter(ServerReachability.server_id.in_(ids)).all()

    def iso(value):
        return value.isoformat() + 'Z' if value else None

    # A healthy server is legitimately unchecked for a whole interval.
    stale_after = max(FRESH_FOR, timedelta(minutes=2 * check_minutes()))

    return {
        row.server_id: {
            'state': row.state,
            'since': iso(row.since),
            'checked_at': iso(row.checked_at),
            'stale': row.checked_at is None or now - row.checked_at > stale_after,
            'notice_mode': row.notice_mode or 'auto',
        }
        for row in rows
    }
