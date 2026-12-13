"""Opt-in comparison of Sanaei's traffic snapshot with Eve's polling reads."""

import json
import os
import re
import time
from copy import copy
from threading import Lock
from weakref import WeakKeyDictionary

import requests

from panel.adapters.xui import extract_base_and_webpath, session_tls_verify


# Keep only an opaque revision for each live panel session.
_REVISIONS = WeakKeyDictionary()
_FAST_BASELINES = WeakKeyDictionary()
_REVISION_LOCK = Lock()


def invalidate_baseline(server_id):
    with _REVISION_LOCK:
        for session, baseline in list(_FAST_BASELINES.items()):
            if baseline[0] == server_id:
                _FAST_BASELINES.pop(session, None)


class TrafficSnapshotTrial:
    @classmethod
    def for_server(cls, server, session):
        server_ids = os.environ.get('EVE_TRAFFIC_SNAPSHOT_SHADOW_SERVERS', '').split(',')
        fast_ids = os.environ.get('EVE_TRAFFIC_SNAPSHOT_FAST_SERVERS', '').split(',')
        fast = str(server.id) in (value.strip() for value in fast_ids)
        if fast or str(server.id) in (value.strip() for value in server_ids):
            trial = cls(server, session)
            trial.fast = fast
            return trial
        return None

    def __init__(self, server, session):
        self.server_id = server.id
        self.host = server.host
        self.session = session
        self.fast = False
        self.polling_session = copy(session)
        self.legacy_bytes = 0
        self.legacy_responses = 0
        self.polling_session.hooks = {
            **session.hooks,
            'response': [*session.hooks.get('response', []), self._measure_legacy],
        }

    def _measure_legacy(self, response, **kwargs):
        self.legacy_bytes += len(response.content)
        self.legacy_responses += 1

    def read_delta(self):
        if not self.fast:
            return None
        with _REVISION_LOCK:
            baseline = _FAST_BASELINES.get(self.session)
        if not baseline:
            return None
        _, host, revision, expires, source = baseline
        if host != self.host or time.monotonic() >= expires:
            return None
        base, webpath = extract_base_and_webpath(self.host)
        try:
            response = self.session.get(
                f'{base}{webpath}/panel/api/inbounds/trafficSnapshot',
                params={'revision': revision}, allow_redirects=False,
                verify=session_tls_verify(self.session), timeout=(2, 3),
            )
            if response.status_code != 200:
                return None
            body = response.json()
            data = body['obj']
            if (body['success'] is not True or data['version'] != 1 or data['revision'] != revision
                    or data.get('structure') is not None):
                return None
            result = _apply_delta(source, data)
            with _REVISION_LOCK:
                return result if _FAST_BASELINES.get(self.session) is baseline else None
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError):
            return None

    def compare(self, inbounds, online_index, online_error, logger):
        if online_error or self.legacy_responses < 2:
            logger.info('trafficSnapshot shadow server=%s legacy_incomplete', self.server_id)
            return

        with _REVISION_LOCK:
            previous_host, revision = _REVISIONS.get(self.session, (None, ''))
        if self.fast or previous_host != self.host:
            revision = ''
        base, webpath = extract_base_and_webpath(self.host)
        try:
            response = self.session.get(
                f'{base}{webpath}/panel/api/inbounds/trafficSnapshot',
                params={'revision': revision} if revision else None,
                headers={'Cache-Control': 'no-cache'},
                verify=session_tls_verify(self.session),
                allow_redirects=False,
                timeout=(2, 3),
            )
            if response.status_code != 200:
                logger.info('trafficSnapshot shadow server=%s status=%s',
                            self.server_id, response.status_code)
                return
            payload = response.json()
            if payload['success'] is not True:
                raise ValueError('panel rejected snapshot')
            snapshot = payload['obj']
            next_revision = snapshot['revision']
            if snapshot['version'] != 1 or not re.fullmatch(r'[0-9a-f]{64}', next_revision):
                raise ValueError('unsupported snapshot schema')
            structure = snapshot.get('structure')
            if structure is None and next_revision != revision:
                raise ValueError('snapshot omitted structure for a new revision')

            legacy_inbounds = {row['id']: (row['up'], row['down']) for row in inbounds}
            snapshot_inbounds = {
                row['id']: (row['up'], row['down']) for row in snapshot['inboundTraffic']
            }
            # The list endpoint copies sibling-owned stats into each attachment.
            # Match on the traffic row's owning inbound so copies count once.
            legacy_clients = {
                (row['inboundId'], row['email'].strip().lower()): (row['up'], row['down'])
                for inbound in inbounds for row in inbound.get('clientStats') or ()
            }
            snapshot_clients = {
                (row['inboundId'], row['email'].strip().lower()): (row['up'], row['down'])
                for row in snapshot['clients']
            }
            legacy_online = online_index['emails'] | {email for _, email in online_index['pairs']}
            online_tree = snapshot.get('onlineTree') or {}
            snapshot_emails = (
                (email for emails in online_tree.values() for email in emails) if online_tree
                else snapshot.get('onlineEmails') or ()
            )
            snapshot_online = {email.strip().lower() for email in snapshot_emails if email.strip()}
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as exc:
            logger.info('trafficSnapshot shadow server=%s invalid_snapshot=%s',
                        self.server_id, type(exc).__name__)
            return

        with _REVISION_LOCK:
            _REVISIONS[self.session] = (self.host, next_revision)
            if self.fast:
                # Require parity on a complete response before trusting this revision.
                _FAST_BASELINES.pop(self.session, None)
                if (isinstance(structure, dict)
                        and legacy_inbounds == snapshot_inbounds and legacy_clients == snapshot_clients
                        and legacy_online == snapshot_online and _structure_matches(inbounds, structure)):
                    _FAST_BASELINES[self.session] = (self.server_id, self.host, next_revision, time.monotonic() + 30, inbounds)
        snapshot_bytes = len(response.content)
        logger.info(
            'trafficSnapshot shadow server=%s structure=%s legacy_responses=%s '
            'legacy_body_bytes=%s snapshot_body_bytes=%s saved_body_bytes=%s '
            'inbounds=%s clients=%s inbound_diff=%s client_diff=%s online_diff=%s',
            self.server_id, 'full' if structure is not None else 'omitted',
            self.legacy_responses, self.legacy_bytes, snapshot_bytes,
            self.legacy_bytes - snapshot_bytes, len(legacy_inbounds), len(legacy_clients),
            _count_differences(legacy_inbounds, snapshot_inbounds),
            _count_differences(legacy_clients, snapshot_clients),
            len(legacy_online ^ snapshot_online),
        )


def _count_differences(left, right):
    return sum(left.get(key) != right.get(key) for key in left.keys() | right.keys())


def _structure_matches(source, structure):
    try:
        actual = {row['id'] for row in structure['inbounds']}
        attachments = {(row['inboundId'], row['email'].casefold()) for row in structure['attachments']}
        expected = set()
        for row in source:
            settings = row.get('settings') or {}
            if isinstance(settings, str):
                settings = json.loads(settings)
            expected.update((row['id'], client['email'].casefold()) for client in settings.get('clients', []))
        return actual == {row['id'] for row in source} and expected == attachments
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _apply_delta(source, snapshot):
    inbound_traffic = {row['id']: row for row in snapshot['inboundTraffic']}
    client_traffic = {(row['inboundId'], row['email'].casefold()): row for row in snapshot['clients']}
    if len(inbound_traffic) != len(snapshot['inboundTraffic']) or len(client_traffic) != len(snapshot['clients']):
        return None
    inbounds = []
    seen = set()
    for old in source:
        counters = inbound_traffic[old['id']]
        if any(type(counters[field]) is not int or counters[field] < 0 for field in ('up', 'down')):
            return None
        stats = []
        for previous in old.get('clientStats') or ():
            key = (previous['inboundId'], previous['email'].casefold())
            current = client_traffic[key]
            if any(type(current[field]) is not int or current[field] < 0 for field in ('up', 'down')):
                return None
            # Changes in service terms require a fresh structural read.
            if any(field in current and current[field] != previous.get(field)
                   for field in ('id', 'enable', 'expiryTime', 'total')):
                return None
            stats.append({**previous, **{field: current[field] for field in ('up', 'down', 'lastOnline') if field in current}})
            seen.add(key)
        inbounds.append({**old, 'up': counters['up'], 'down': counters['down'], 'clientStats': stats})
    if seen != client_traffic.keys() or len(inbounds) != len(inbound_traffic):
        return None
    online_tree = snapshot.get('onlineTree') or {}
    pairs = {(int(inbound), email.strip().lower()) for inbound, emails in online_tree.items() for email in emails}
    emails = {email.strip().lower() for email in snapshot.get('onlineEmails') or ()} - {email for _, email in pairs}
    return inbounds, {'pairs': pairs, 'emails': emails}
