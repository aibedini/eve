"""Opt-in comparison of Sanaei's traffic snapshot with Eve's polling reads."""

import os
import re
from copy import copy
from threading import Lock
from weakref import WeakKeyDictionary

import requests

from panel.adapters.xui import extract_base_and_webpath, session_tls_verify


# Keep only an opaque revision for each live panel session.
_REVISIONS = WeakKeyDictionary()
_REVISION_LOCK = Lock()


class TrafficSnapshotTrial:
    @classmethod
    def for_server(cls, server, session):
        server_ids = os.environ.get('EVE_TRAFFIC_SNAPSHOT_SHADOW_SERVERS', '').split(',')
        if str(server.id) in (value.strip() for value in server_ids):
            return cls(server, session)
        return None

    def __init__(self, server, session):
        self.server_id = server.id
        self.host = server.host
        self.session = session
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

    def compare(self, inbounds, online_index, online_error, logger):
        if online_error or self.legacy_responses < 2:
            logger.info('trafficSnapshot shadow server=%s legacy_incomplete', self.server_id)
            return

        with _REVISION_LOCK:
            previous_host, revision = _REVISIONS.get(self.session, (None, ''))
        if previous_host != self.host:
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
