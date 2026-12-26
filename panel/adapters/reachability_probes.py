"""HTTP probes from Iran and abroad: check-host.net, and Globalping as second source.

Only an IP and a port are sent out. Every function returns None on any error and
never raises.
"""
import logging
import time

import requests

logger = logging.getLogger(__name__)

CHECK_HOST = 'https://check-host.net'
GLOBALPING = 'https://api.globalping.io/v1/measurements'
_HEADERS = {'Accept': 'application/json', 'User-Agent': 'net-check/1.0'}
_TIMEOUT = 10
_ABROAD = ('de', 'nl', 'se', 'ch', 'pl', 'at', 'gb', 'us')
_NODE_TTL = 24 * 3600
_node_cache = {'at': 0.0, 'nodes': None}


def _request(method, url, **kwargs):
    try:
        response = requests.request(method, url, headers=_HEADERS, timeout=_TIMEOUT,
                                    allow_redirects=False, **kwargs)
        if response.status_code not in (200, 202):
            logger.warning('[reachability] probe HTTP %s', response.status_code)
            return None
        data = response.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning('[reachability] probe failed: %s', type(exc).__name__)
        return None


def select_nodes(raw):
    """{node name: 'iran' | 'abroad'}: every Iranian node plus 5 countries abroad."""
    iran, abroad = [], {}
    for name, info in sorted((raw or {}).items()):
        try:
            country = str(info['location'][0]).lower()
        except (KeyError, IndexError, TypeError):
            continue
        if country == 'ir':
            iran.append(name)
        elif country != 'ru':
            abroad.setdefault(country, name)
    order = sorted(abroad, key=lambda c: (_ABROAD.index(c) if c in _ABROAD else len(_ABROAD), c))
    selected = {name: 'iran' for name in iran}
    selected.update({abroad[country]: 'abroad' for country in order[:5]})
    return selected


def nodes():
    if _node_cache['nodes'] and time.monotonic() - _node_cache['at'] < _NODE_TTL:
        return _node_cache['nodes']
    data = _request('GET', CHECK_HOST + '/nodes/hosts')
    selected = select_nodes((data or {}).get('nodes'))
    if not selected:
        return None
    _node_cache.update(at=time.monotonic(), nodes=selected)
    return selected


def start_check(kind, ip, port, nodes):
    """Start a 'tcp' or 'ping' check; return its request id or None."""
    host = '%s:%d' % (ip, port) if kind == 'tcp' else ip
    data = _request('GET', '%s/check-%s' % (CHECK_HOST, kind),
                    params=[('host', host)] + [('node', name) for name in nodes])
    if not data or data.get('ok') != 1:
        return None
    return data.get('request_id') or None


def _node_result(kind, value):
    """True/False for a node's answer, None when it has not answered."""
    if not isinstance(value, list) or not value:
        return None
    if kind == 'tcp':
        first = value[0]
        if not isinstance(first, dict):
            return None
        return 'time' in first
    pings = value[0]
    if not isinstance(pings, list) or not pings or pings[0] is None:
        return None
    return sum(1 for p in pings if isinstance(p, list) and p and p[0] == 'OK') >= 2


def read_check(kind, check_id, nodes):
    """({'iran': (ok, answered), 'abroad': (ok, answered)}, complete) or None."""
    data = _request('GET', '%s/check-result/%s' % (CHECK_HOST, check_id))
    if data is None:
        return None
    counts = {'iran': [0, 0], 'abroad': [0, 0]}
    complete = True
    for name, where in nodes.items():
        value = data.get(name)
        if value is None:
            complete = False
            continue
        result = _node_result(kind, value)
        if result is not None:
            counts[where][0] += int(result)
            counts[where][1] += 1
    return {where: tuple(pair) for where, pair in counts.items()}, complete


def globalping_regions(ip, port, sleep=time.sleep):
    """The same region counts from Globalping, or None."""
    body = {
        'type': 'ping',
        'target': ip,
        'locations': [{'country': 'IR', 'limit': 5}, {'country': 'DE', 'limit': 1},
                      {'country': 'NL', 'limit': 1}, {'country': 'FR', 'limit': 1}],
        'measurementOptions': {'packets': 3},
    }
    if port:
        body['measurementOptions'].update(protocol='TCP', port=port)
    created = _request('POST', GLOBALPING, json=body)
    if not created or not created.get('id'):
        return None
    for _ in range(10):
        sleep(2)
        data = _request('GET', '%s/%s' % (GLOBALPING, created['id']))
        if data is None:
            return None
        if data.get('status') == 'finished':
            return _globalping_counts(data)
    return None


def _globalping_counts(data):
    try:
        counts = {'iran': [0, 0], 'abroad': [0, 0]}
        for item in data['results']:
            result = item['result']
            if result.get('status') != 'finished':
                continue
            where = 'iran' if item['probe']['country'] == 'IR' else 'abroad'
            counts[where][0] += int((result.get('stats') or {}).get('rcv', 0) >= 1)
            counts[where][1] += 1
        return {where: tuple(pair) for where, pair in counts.items()}
    except (KeyError, TypeError, AttributeError):
        return None
