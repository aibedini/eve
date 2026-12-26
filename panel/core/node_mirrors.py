"""Hide copies of a client that several panels see through one shared 3x-ui node.

When more than one panel attaches the same node, each panel lists the node's inbound
with every client of all of them, so one account would appear on every server. A copy
is hidden only when another server proves it is the client's home: same node, same
email and subId, plus a local inbound there. Anything unproven stays visible.
"""
from __future__ import annotations

import json


def _email(client):
    if not isinstance(client, dict):
        return ''
    return str(client.get('email') or '').strip().casefold()


def _sub_id(client):
    return str(client.get('subId') or '').strip()


def _node_guid(node_id, origin_guid):
    """GUID of the hosting node for a shared inbound, '' for a local one."""
    return '' if node_id is None else str(origin_guid or '').strip()


def _clients(inbound):
    settings = inbound.get('settings')
    if isinstance(settings, (str, bytes)):
        try:
            settings = json.loads(settings)
        except ValueError:
            return []
    clients = settings.get('clients') if isinstance(settings, dict) else None
    return clients if isinstance(clients, list) else []


def mirrored_emails(inbounds, server_id, snapshot_inbounds) -> set[str]:
    """Casefolded emails of this server's clients whose home is another server.

    ``inbounds`` is the raw panel list of server ``server_id``; ``snapshot_inbounds``
    are processed EVE blocks of any server.
    """
    shared = {}  # email -> {(guid, subId)} on this server
    local = set()
    for inbound in inbounds or []:
        if not isinstance(inbound, dict):
            continue
        guid = _node_guid(inbound.get('nodeId'), inbound.get('originNodeGuid'))
        for client in _clients(inbound):
            email = _email(client)
            if not email:
                continue
            if guid:
                shared.setdefault(email, set()).add((guid, _sub_id(client)))
            else:
                local.add(email)
    candidates = {email: keys for email, keys in shared.items()
                  if email not in local and all(sub_id for _, sub_id in keys)}
    if not candidates:
        return set()

    guids = {guid for keys in candidates.values() for guid, _ in keys}
    blocks = {}  # other server -> [(guid, inbound)]
    peers = set()  # other servers that have one of those nodes
    for inbound in snapshot_inbounds or []:
        if not isinstance(inbound, dict) or inbound.get('server_id') in (None, server_id):
            continue
        other = inbound.get('server_id')
        guid = _node_guid(inbound.get('node_id'), inbound.get('origin_node_guid'))
        blocks.setdefault(other, []).append((guid, inbound))
        if guid in guids:
            peers.add(other)

    proven = {email: set() for email in candidates}
    for other in peers:
        on_node = set()
        at_home = set()
        for guid, inbound in blocks[other]:
            if guid and guid not in guids:
                continue
            for client in inbound.get('clients') or []:
                email = _email(client)
                if email not in candidates:
                    continue
                if guid:
                    on_node.add((email, guid, _sub_id(client)))
                else:
                    at_home.add((email, _sub_id(client)))
        for email, guid, sub_id in on_node:
            if (email, sub_id) in at_home:
                proven[email].add((guid, sub_id))

    return {email for email, keys in candidates.items() if keys <= proven[email]}
