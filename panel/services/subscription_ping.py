"""Published TCP latency for inbounds with configured BNQO targets."""

import json
import math
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import func, tuple_

from panel.extensions import db
from panel.models import BnqoLink, BnqoServiceProbe, SystemSetting

SETTING = 'subscription_ping_owners'


def enabled_owners():
    row = db.session.get(SystemSetting, SETTING)
    if row is None:
        return []
    try:
        value = json.loads(row.value)
    except (TypeError, ValueError):
        return []
    return [owner for owner in value if type(owner) is int] if isinstance(value, list) else []


def add_measurements(server, inbounds, items):
    host = urlsplit(server.host).hostname
    if not host or not items:
        return
    assigned = {item['id']: item for item in items if item['state'] == 'active'}
    ports = {}
    for inbound in inbounds:
        try:
            port = int(inbound.get('port'))
        except (TypeError, ValueError):
            continue
        if inbound.get('id') in assigned and 1 <= port <= 65535:
            ports.setdefault(port, []).append(assigned[inbound['id']])
    if not ports:
        return

    targets = {}
    for link in BnqoLink.query.filter_by(enabled=True):
        for target in link.profile().get('service_targets') or []:
            if target.get('host', '').rstrip('.').lower() == host.rstrip('.').lower() and target.get('port') in ports:
                targets[(link.id, target['name'])] = target['port']
    if not targets:
        return

    latest = db.session.query(
        BnqoServiceProbe.link_id, BnqoServiceProbe.target_name, BnqoServiceProbe.tcp_ms,
        BnqoServiceProbe.ok, BnqoServiceProbe.created_at, BnqoServiceProbe.id,
        func.row_number().over(
            partition_by=(BnqoServiceProbe.link_id, BnqoServiceProbe.target_name),
            order_by=(BnqoServiceProbe.created_at.desc(), BnqoServiceProbe.id.desc()),
        ).label('rank'),
    ).filter(
        BnqoServiceProbe.created_at >= datetime.utcnow() - timedelta(minutes=5),
        tuple_(BnqoServiceProbe.link_id, BnqoServiceProbe.target_name).in_(list(targets)),
    ).subquery()
    for link_id, name, latency, ok in db.session.query(
            latest.c.link_id, latest.c.target_name, latest.c.tcp_ms, latest.c.ok
    ).filter(latest.c.rank == 1).order_by(latest.c.created_at.desc(), latest.c.id.desc()):
        if ok and latency is not None and math.isfinite(latency) and latency >= 0:
            for item in ports[targets[(link_id, name)]]:
                item.setdefault('ping_ms', round(latency))
