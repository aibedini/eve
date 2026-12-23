"""Validation and retention for BNQO passive network telemetry."""

import json
import re
from datetime import timedelta

from panel.extensions import db
from panel.models import BnqoNetworkSample, BnqoServiceProbe

INTERFACE_NAME = re.compile(r'[A-Za-z0-9_.-]{1,15}')
NETWORK_RETENTION = timedelta(hours=2)
NETWORK_LIVE_SECONDS = 20
INTERFACE_VALUES = ('rx_bps', 'tx_bps', 'rx_errors', 'tx_errors', 'rx_drops', 'tx_drops')
TCP_VALUES = ('retransmits', 'failed_connects', 'established_resets', 'established',
              'listen_overflows', 'listen_drops', 'syn_retransmits')


def _counter(value, limit=2**63 - 1):
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError('invalid network counter')
    return value


def _percentage(value):
    if value is not None and (type(value) not in (int, float) or not 0 <= value <= 100):
        raise ValueError('invalid CPU percentage')
    return value


def _xray_rates(value, now, parse_timestamp):
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get('tags'), list) or len(value['tags']) > 48:
        raise ValueError('invalid Xray rates')
    stamp = parse_timestamp(value.get('sampled_at'))
    if stamp is None or not now - NETWORK_RETENTION <= stamp <= now + timedelta(minutes=5):
        return None
    interval = _counter(value.get('interval_ms'), 30_000)
    if interval < 1000:
        raise ValueError('invalid Xray sample interval')
    tags = []
    for row in value['tags']:
        if not isinstance(row, dict):
            raise ValueError('invalid Xray tag rate')
        side, tag = row.get('side'), row.get('tag')
        if side not in ('inbound', 'outbound') or not isinstance(tag, str) or not tag or len(tag.encode('utf-8')) > 64:
            raise ValueError('invalid Xray tag')
        tags.append({'side': side, 'tag': tag, **{
            key: _counter(row[key]) if row.get(key) is not None else None
            for key in ('uplink_bps', 'downlink_bps')
        }})
    return {'sampled_at': stamp.isoformat() + 'Z', 'interval_ms': interval, 'tags': tags}


def network_sample_rows(samples, agent_id, now, parse_timestamp):
    if not isinstance(samples, list) or len(samples) > 200:
        raise ValueError('invalid network samples')
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError('invalid network sample')
        stamped = parse_timestamp(sample.get('sampled_at'))
        if stamped is None:
            raise ValueError('invalid network sample timestamp')
        if not now - NETWORK_RETENTION <= stamped <= now + timedelta(minutes=5):
            continue
        interfaces = sample.get('interfaces')
        tcp = sample.get('tcp')
        if not isinstance(interfaces, list) or len(interfaces) > 64 or not isinstance(tcp, dict):
            raise ValueError('invalid interface or TCP sample')
        cleaned_interfaces = {}
        for interface in interfaces:
            name = interface.get('name') if isinstance(interface, dict) else None
            if not isinstance(name, str) or not INTERFACE_NAME.fullmatch(name) or name in cleaned_interfaces:
                raise ValueError('invalid network interface')
            cleaned_interfaces[name] = {key: _counter(interface.get(key)) for key in INTERFACE_VALUES}
        interval_ms = _counter(sample.get('interval_ms'), 30_000)
        if interval_ms < 100:
            raise ValueError('invalid network sample interval')
        cleaned = {
            'capacity_ready': sample.get('capacity_ready') is True,
            'xray': _xray_rates(sample.get('xray'), now, parse_timestamp),
            'interval_ms': interval_ms,
            'interfaces': cleaned_interfaces,
            'tcp': {key: _counter(tcp[key]) for key in TCP_VALUES if key in tcp},
            'busiest_cpu_pct': _percentage(sample.get('busiest_cpu_pct')),
            'cpu_steal_pct': _percentage(sample.get('cpu_steal_pct')),
            **{key: _counter(sample[key]) if sample.get(key) is not None else None
               for key in ('conntrack_count', 'conntrack_max')},
        }
        yield BnqoNetworkSample(agent_id=agent_id, sampled_at=stamped, received_at=now,
                                data_json=json.dumps(cleaned, separators=(',', ':')))


def prune_network_samples(now):
    expired = (db.select(BnqoNetworkSample.id)
               .where(BnqoNetworkSample.sampled_at < now - NETWORK_RETENTION)
               .order_by(BnqoNetworkSample.sampled_at).limit(5000))
    db.session.execute(db.delete(BnqoNetworkSample).where(BnqoNetworkSample.id.in_(expired)))
    old_service_checks = (db.select(BnqoServiceProbe.id)
                          .where(BnqoServiceProbe.created_at < now - timedelta(days=14),
                                 BnqoServiceProbe.target_name.in_(('customer-path', 'direct-tcp')))
                          .order_by(BnqoServiceProbe.created_at).limit(5000))
    db.session.execute(db.delete(BnqoServiceProbe).where(BnqoServiceProbe.id.in_(old_service_checks)))
