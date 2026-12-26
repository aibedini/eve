"""Reachability from Iran and abroad: classification, probes, alerts and notices."""
import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

_DB = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _DB.name.replace(os.sep, '/'))
os.environ.setdefault('EVE_SKIP_IMPORT_MIGRATIONS', '1')
os.environ.setdefault('SESSION_SECRET', 'eve-test-session-secret')
os.environ.setdefault('SERVER_PASSWORD_KEY',
                      base64.urlsafe_b64encode(b'eve-test-key-32-bytes-padded-000').decode())
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'

from app import Admin, Server, app, db  # noqa: E402
from panel.adapters import reachability_probes as probes_mod  # noqa: E402
from panel.jobs import reachability as job  # noqa: E402
from panel.models import HealthLog, ServerReachability, SystemSetting  # noqa: E402
from panel.routes import subscription_pages  # noqa: E402
from panel.services import reachability as service  # noqa: E402

NOW = datetime(2026, 1, 1, 12, 0)
HOUR = timedelta(hours=1)


def advance(row, observed, confirm, now, interval=HOUR):
    return service.advance(row, observed, confirm, now, interval)


def new_row(**values):
    row = SimpleNamespace(state=None, candidate=None, candidate_rounds=0, since=None,
                          checked_at=None, next_check_at=None, first_candidate_at=None)
    row.__dict__.update(values)
    return row


class LogicTests(unittest.TestCase):
    def test_region_and_classify(self):
        for counts, expected in (((2, 2), 'unknown'), ((3, 5), 'up'), ((1, 5), 'cut'),
                                 ((0, 3), 'cut'), ((2, 5), 'unclear')):
            self.assertEqual(service.region(*counts), expected, counts)
        self.assertEqual(service.classify('up', 'up'), 'healthy')
        self.assertEqual(service.classify('up', 'cut'), 'iran_access')
        self.assertEqual(service.classify('cut', 'up'), 'iran_blocked')
        self.assertEqual(service.classify('cut', 'cut'), 'down')
        for pair in (('unknown', 'up'), ('up', 'unclear')):
            self.assertIsNone(service.classify(*pair))

    def test_one_bad_round_never_changes_state(self):
        row = new_row(state='healthy', checked_at=NOW)
        self.assertFalse(advance(row, 'down', self.fail, NOW))
        self.assertEqual((row.state, row.checked_at), ('healthy', NOW))
        self.assertEqual(row.next_check_at, NOW + timedelta(seconds=60))
        advance(row, 'healthy', self.fail, NOW)
        self.assertIsNone(row.candidate)

    def test_two_rounds_and_agreement_commit(self):
        row = new_row(state='healthy')
        advance(row, 'iran_access', self.fail, NOW)
        later = NOW + timedelta(minutes=1)
        self.assertTrue(advance(row, 'iran_access', lambda: 'iran_access', later))
        self.assertEqual((row.state, row.since, row.checked_at, row.candidate),
                         ('iran_access', NOW, later, None))

    def test_disagreement_and_inconclusive_keep_state(self):
        row = new_row(state='healthy')
        advance(row, 'down', self.fail, NOW)
        self.assertFalse(advance(row, 'down', lambda: 'healthy', NOW))
        self.assertEqual((row.state, row.candidate_rounds), ('healthy', 2))
        self.assertEqual(row.next_check_at, NOW + timedelta(minutes=15))
        self.assertFalse(advance(row, None, self.fail, NOW))
        self.assertEqual((row.state, row.candidate, row.checked_at), ('healthy', 'down', None))

    def test_unavailable_second_source_needs_four_rounds(self):
        row = new_row(state='healthy')
        results = [advance(row, 'down', lambda: None, NOW) for _ in range(4)]
        self.assertEqual(results, [False, False, False, True])

    def test_interval_applies_to_healthy_results_only(self):
        def due(row, observed, confirm=None, interval=HOUR):
            advance(row, observed, confirm or self.fail, NOW, interval)
            return row.next_check_at - NOW

        quarter = timedelta(minutes=15)
        for interval in (quarter, timedelta(minutes=30), HOUR):
            self.assertEqual(due(new_row(state='healthy'), 'healthy', interval=interval), interval)
            for state in ('iran_access', 'iran_blocked', 'down'):
                self.assertEqual(due(new_row(state=state), state, interval=interval), quarter)
        self.assertEqual(due(new_row(state='healthy'), None), quarter)
        self.assertEqual(due(new_row(state='down'), 'healthy'), timedelta(seconds=60))
        pending = {'candidate': 'healthy', 'candidate_rounds': 1, 'first_candidate_at': NOW}
        self.assertEqual(due(new_row(state='down', **pending), 'healthy', lambda: 'healthy'), HOUR)
        pending['candidate'] = 'down'
        self.assertEqual(due(new_row(state='healthy', **pending), 'down', lambda: 'down'), quarter)

    def test_choose_ports(self):
        def inbound(port, clients, **extra):
            raw = dict({'server_id': 1, 'enable': True, 'port': port, 'protocol': 'vless',
                        'client_count': clients}, **extra)
            return dict(raw, public_tcp=service.is_public_tcp(raw))
        inbounds = [
            inbound(1000, 99, enable=False), inbound(1001, 99, listen='127.0.0.1'),
            inbound(1002, 99, protocol='hysteria2'), inbound(1003, 99, streamSettings={'network': 'kcp'}),
            inbound(1004, 99, streamSettings='{"network": "quic"}'), inbound(0, 99),
            inbound(2000, 5), inbound(1500, 5, streamSettings={'network': 'ws'}),
            inbound(3000, 1), inbound(4000, 99, server_id=2),
        ]
        self.assertEqual(service.choose_ports(1, inbounds), [1500, 2000, 3000])
        inbounds += [inbound(3000, 7), inbound(1500, 1)]  # one entry per port, its busiest
        self.assertEqual(service.choose_ports(1, inbounds, limit=5), [3000, 1500, 2000])
        self.assertEqual(service.choose_ports(1, inbounds, prefer=2000, limit=2), [2000, 3000])
        self.assertEqual(service.choose_ports(1, inbounds, prefer=1001), [3000, 1500, 2000])
        self.assertEqual(service.choose_ports(3, inbounds), [])
        inbounds += [inbound(2095, 500, nodeId=1)]
        self.assertNotIn(2095, service.choose_ports(1, inbounds, prefer=2095))

    def test_inbounds_of_remote_nodes_are_not_tested(self):
        self.assertTrue(service.is_public_tcp({'protocol': 'vless'}))
        for node in (None, 0, '0', ''):
            self.assertTrue(service.is_public_tcp({'nodeId': node}), node)
        for node in (1, 2, '2'):
            self.assertFalse(service.is_public_tcp({'nodeId': node}), node)

    def test_target_ip_rejects_private_and_unresolvable(self):
        def resolves(ip):
            return mock.patch.object(service.socket, 'getaddrinfo',
                                     return_value=[(2, 1, 6, '', (ip, 0))])
        for ip in ('10.0.0.1', '127.0.0.1', '192.168.1.1', '169.254.0.1', '240.0.0.1'):
            with resolves(ip):
                self.assertIsNone(service.target_ip('https://panel.test:8443/x'), ip)
        with resolves('8.8.8.8'):
            self.assertEqual(service.target_ip('https://panel.test:8443/x'), '8.8.8.8')
        with mock.patch.object(service.socket, 'getaddrinfo', side_effect=OSError):
            self.assertIsNone(service.target_ip('https://panel.test'))


class ProbeParsingTests(unittest.TestCase):
    NODES = {'ir1': 'iran', 'ir2': 'iran', 'ir3': 'iran', 'de1': 'abroad'}

    def read(self, kind, payload):
        with mock.patch.object(probes_mod, '_request', return_value=payload):
            return probes_mod.read_check(kind, 'id', self.NODES)

    def test_tcp_and_ping_payloads(self):
        regions, complete = self.read('tcp', {
            'ir1': [{'address': '8.8.8.8', 'time': 0.04}],
            'ir2': [{'error': 'Connection refused'}], 'ir3': None,
            'de1': [{'address': '8.8.8.8', 'time': 0.01}]})
        self.assertEqual(regions, {'iran': (1, 2), 'abroad': (1, 1)})
        self.assertFalse(complete)
        regions, complete = self.read('ping', {
            'ir1': [[['OK', 0.04, '8.8.8.8'], ['OK', 0.05], ['TIMEOUT', 3.0]]],
            'ir2': [[['OK', 0.04, '8.8.8.8'], ['TIMEOUT', 3.0]]],
            'ir3': [[None]], 'de1': None})
        self.assertEqual(regions, {'iran': (1, 2), 'abroad': (0, 0)})
        self.assertFalse(complete)

    def test_node_selection(self):
        raw = {'ir1.x': {'location': ['ir', 'Iran', 'Tehran']}, 'ru1.x': {'location': ['ru']}}
        for code in ('de', 'fr', 'us', 'nl', 'se', 'ch', 'br'):
            raw[code + '1.x'] = {'location': [code]}
        raw['de2.x'] = {'location': ['de']}
        selected = probes_mod.select_nodes(raw)
        self.assertEqual([n for n, w in selected.items() if w == 'iran'], ['ir1.x'])
        self.assertEqual([n for n, w in selected.items() if w == 'abroad'],
                         ['de1.x', 'nl1.x', 'se1.x', 'ch1.x', 'us1.x'])

    def test_globalping(self):
        def result(country, status, rcv=None):
            body = {'status': status}
            if rcv is not None:
                body['stats'] = {'rcv': rcv}
            return {'probe': {'country': country}, 'result': body}
        replies = [{'id': 'm1'}, {'status': 'in-progress'}, {'status': 'finished', 'results': [
            result('IR', 'finished', 3), result('IR', 'finished', 0), result('IR', 'offline'),
            result('DE', 'finished', 1)]}]
        with mock.patch.object(probes_mod, '_request', side_effect=replies) as request:
            counts = probes_mod.globalping_regions('8.8.8.8', 443, lambda _s: None)
        self.assertEqual(counts, {'iran': (1, 2), 'abroad': (1, 1)})
        body = request.call_args_list[0].kwargs['json']
        self.assertEqual(body['measurementOptions'], {'packets': 3, 'protocol': 'TCP', 'port': 443})
        with mock.patch.object(probes_mod, '_request', return_value=None):
            self.assertIsNone(probes_mod.globalping_regions('8.8.8.8', None, lambda _s: None))

    def test_errors_return_none(self):
        with mock.patch.object(probes_mod.requests, 'request', side_effect=OSError('boom')):
            self.assertIsNone(probes_mod.start_check('tcp', '8.8.8.8', 443, self.NODES))
            self.assertIsNone(probes_mod.read_check('tcp', 'x', self.NODES))


UP, CUT = (5, 5), (0, 5)


class FakeProbes:
    def __init__(self):
        self.tcp = {'iran': UP, 'abroad': UP}
        self.ping = {'iran': UP, 'abroad': UP}
        self.second = None
        self.calls = []
        self.fail_start = False
        self.ports = {}  # TCP results of single ports; None never answers

    def nodes(self):
        self.calls.append(('nodes',))
        return {'ir1': 'iran'}

    def start_check(self, kind, ip, port, nodes):
        self.calls.append(('start', kind, ip, port))
        return None if self.fail_start else port or kind

    def read_check(self, kind, check_id, nodes):
        counts = self.ports.get(check_id, getattr(self, kind))
        return None if counts is None else (dict(counts), True)

    def globalping_regions(self, ip, port, sleep):
        self.calls.append(('second', ip, port))
        return self.second


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        self.context = app.app_context()
        self.context.push()
        db.drop_all()
        db.create_all()
        self.admin = Admin(username='reach-admin', password_hash='x', role='superadmin',
                           is_superadmin=True, telegram_id='100')
        self.server = Server(name='DE 1', host='https://panel.test:8443/secret-path',
                             username='u', password='p')
        db.session.add_all([self.admin, self.server])
        db.session.commit()
        self.server_id = self.server.id
        job._backoff.update(until=None, step=0)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def enable(self):
        db.session.add(SystemSetting(key=service.SETTING, value='true'))
        db.session.commit()

    def row(self, **values):
        row = db.session.get(ServerReachability, self.server_id)
        if row is None:
            row = ServerReachability(server_id=self.server_id)
            db.session.add(row)
        for key, value in values.items():
            setattr(row, key, value)
        db.session.commit()
        return row

    def client(self, admin=None):
        admin = admin or self.admin
        client = app.test_client()
        with client.session_transaction() as session:
            session['admin_id'] = admin.id
            session['role'] = admin.role
        return client


class TickTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.probes = FakeProbes()
        self.sent = []
        self.delivery = (1, 1)
        self.clock = NOW
        patches = (
            mock.patch.object(service.socket, 'getaddrinfo',
                              return_value=[(2, 1, 6, '', ('8.8.8.8', 0))]),
            mock.patch.object(job, 'bnqo_send_telegram_alert', side_effect=self._send),
            mock.patch.dict(job.GLOBAL_SERVER_DATA, {'inbounds': [
                {'server_id': self.server_id, 'enable': True, 'port': 443, 'public_tcp': True}]}),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _send(self, text, release_db=False):
        self.sent.append(text)
        return self.delivery

    def tick(self, rounds=1):
        for _ in range(rounds):
            self.clock += timedelta(minutes=16)
            job.reachability_tick(now=self.clock, probes=self.probes, sleep=lambda _s: None)
        db.session.expire_all()
        return db.session.get(ServerReachability, self.server_id)

    def test_chosen_interval_schedules_healthy_servers(self):
        self.enable()
        db.session.add(SystemSetting(key=service.INTERVAL_SETTING, value='60'))
        db.session.commit()
        self.probes.second = {'iran': UP, 'abroad': UP}
        row = self.tick(2)
        self.assertEqual((row.state, row.next_check_at), ('healthy', self.clock + HOUR))

    def test_setting_off_by_default_makes_no_calls(self):
        self.assertFalse(service.checks_enabled())
        self.assertIsNone(self.tick())
        self.assertEqual(self.probes.calls, [])

    def test_iran_access_alerts_once_then_recovery(self):
        self.enable()
        row = self.tick(2)  # first-ever healthy: two rounds, four without a second source
        self.probes.second = {'iran': UP, 'abroad': UP}
        row = self.tick()
        self.assertEqual((row.state, row.alerted_state, self.sent), ('healthy', 'healthy', []))

        self.probes.tcp = {'iran': UP, 'abroad': CUT}
        self.probes.ping = {'iran': UP, 'abroad': CUT}
        self.probes.second = {'iran': UP, 'abroad': CUT}
        row = self.tick(2)
        self.assertEqual((row.state, row.alerted_state), ('iran_access', 'iran_access'))
        self.tick(2)
        self.assertEqual(len(self.sent), 1)
        lines = self.sent[0].split('\n')
        self.assertEqual(lines[0], '🔴 سرور «DE 1» (#۱) ایران اکسس شده است')
        self.assertEqual(lines[1], 'پورت ۴۴۳ · از ایران: ۵ از ۵ · از خارج: ۰ از ۵')
        self.assertIn('به وقت تهران', lines[2])
        self.assertEqual(len(lines), 4)

        self.probes.tcp = {'iran': UP, 'abroad': UP}
        self.probes.second = {'iran': UP, 'abroad': UP}
        row = self.tick(2)
        self.assertEqual(row.state, 'healthy')
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.sent[1].startswith('🟢'))
        self.assertEqual(HealthLog.query.filter_by(level='critical').count(), 1)

    def test_unreadable_panel_keeps_testing_the_last_known_port(self):
        self.enable()
        self.probes.second = {'iran': UP, 'abroad': UP}
        self.tick(2)
        job.GLOBAL_SERVER_DATA['inbounds'] = []
        self.probes.calls.clear()
        self.tick()  # nothing loaded yet: no guess with a ping
        self.assertEqual(self.probes.calls, [])
        job.GLOBAL_SERVER_DATA['inbounds'] = [{'server_id': 999, 'public_tcp': True}]
        self.tick()
        self.assertEqual(self.probes.calls[1:], [('start', 'tcp', '8.8.8.8', 443)])

    def test_failed_delivery_is_retried(self):
        self.enable()
        self.probes.tcp = {'iran': CUT, 'abroad': UP}
        self.probes.second = {'iran': CUT, 'abroad': UP}
        self.delivery = (0, 1)
        row = self.tick(2)
        self.assertEqual((row.state, row.alerted_state), ('iran_blocked', None))
        self.delivery = (1, 1)
        row = self.tick()
        self.assertEqual(row.alerted_state, 'iran_blocked')
        self.tick()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(HealthLog.query.count(), 1)

    def test_firewalled_port_is_not_iran_access(self):
        self.enable()
        self.probes.tcp = {'iran': UP, 'abroad': CUT}
        self.probes.second = {'iran': UP, 'abroad': CUT}
        row = self.tick(2)
        self.assertEqual(row.state, 'healthy')
        self.assertEqual(self.sent, [])

    def test_stopped_service_is_down_even_when_ping_answers(self):
        self.enable()
        self.probes.tcp = {'iran': CUT, 'abroad': CUT}
        self.probes.second = {'iran': CUT, 'abroad': CUT}
        self.assertEqual(self.tick(2).state, 'down')

    def use_ports(self, *ports):
        """Inbounds on these ports, busiest first; every one refused until told otherwise."""
        job.GLOBAL_SERVER_DATA['inbounds'] = [
            {'server_id': self.server_id, 'enable': True, 'port': port, 'public_tcp': True,
             'client_count': 100 - index} for index, port in enumerate(ports)]
        self.probes.ports = {port: {'iran': CUT, 'abroad': CUT} for port in ports}

    def tcp_ports(self):
        return [call[3] for call in self.probes.calls if call[:2] == ('start', 'tcp')]

    def test_closed_first_port_is_not_down(self):
        self.enable()
        self.use_ports(2095, 443, 8443)
        self.probes.ports[443] = {'iran': UP, 'abroad': UP}
        self.probes.second = {'iran': UP, 'abroad': UP}
        row = self.tick(2)
        self.assertEqual((row.state, self.sent), ('healthy', []))
        evidence = json.loads(row.evidence_json)
        self.assertEqual((evidence['port'], evidence['first']),
                         (443, {'iran': list(UP), 'abroad': list(UP)}))
        self.assertIn(('second', '8.8.8.8', 443), self.probes.calls)
        self.probes.calls.clear()
        self.tick()
        self.assertEqual(self.tcp_ports(), [443])

    def test_alternate_port_firewalled_abroad_is_not_iran_access(self):
        self.enable()
        self.use_ports(2095, 443)
        self.probes.ports[443] = {'iran': UP, 'abroad': CUT}
        self.probes.second = {'iran': UP, 'abroad': CUT}
        self.assertEqual(self.tick(2).state, 'healthy')

    def test_down_server_recovers_through_another_port(self):
        self.enable()
        self.use_ports(2095, 443, 8443)
        self.probes.ports[443] = {'iran': UP, 'abroad': UP}
        self.probes.second = {'iran': UP, 'abroad': UP}
        self.row(state='down', alerted_state='down', evidence_json='{"port": 8443}')
        self.tick()
        self.assertEqual(self.tcp_ports(), [2095, 443])  # the stored port does not lead
        row = self.tick()
        self.assertEqual((row.state, json.loads(row.evidence_json)['port']), ('healthy', 443))
        self.assertTrue(self.sent[0].startswith('🟢'))

    def test_down_needs_three_closed_ports_and_tries_no_more(self):
        self.enable()
        self.use_ports(2095, 443, 8443, 9443)
        self.probes.second = {'iran': CUT, 'abroad': CUT}
        self.assertIsNone(self.tick().state)
        self.assertEqual(self.tcp_ports(), [2095, 443, 8443])
        row = self.tick()
        self.assertEqual((row.state, json.loads(row.evidence_json)['port']), ('down', 2095))
        self.assertEqual(self.tcp_ports(), [2095, 443, 8443] * 2)

    def test_unanswered_port_gives_no_verdict(self):
        self.enable()
        self.use_ports(2095, 443, 8443)
        self.probes.ports[443] = None
        self.probes.second = {'iran': CUT, 'abroad': CUT}
        row = self.tick(3)
        self.assertEqual((row.state, row.candidate), (None, None))

    def test_other_ports_stay_untouched(self):
        self.enable()
        self.use_ports(2095, 443)
        self.probes.ping = {'iran': CUT, 'abroad': CUT}
        self.tick()
        self.assertEqual(self.tcp_ports(), [2095])
        self.probes.calls.clear()
        self.probes.ping = {'iran': UP, 'abroad': UP}
        self.probes.ports[2095] = {'iran': CUT, 'abroad': UP}
        self.tick()
        self.assertEqual(self.tcp_ports(), [2095])

    def test_only_ip_and_port_leave(self):
        self.enable()
        self.probes.tcp = {'iran': CUT, 'abroad': UP}
        self.tick(2)
        sent = [call for call in self.probes.calls if call[0] != 'nodes']
        self.assertEqual(set(sent), {('start', 'tcp', '8.8.8.8', 443), ('start', 'ping', '8.8.8.8', None),
                                     ('second', '8.8.8.8', 443)})

    def test_failed_starts_back_off_and_keep_state(self):
        self.enable()
        self.probes.fail_start = True
        row = self.tick()
        self.assertIsNone(row.state)
        self.assertEqual(job._backoff['until'], self.clock + timedelta(minutes=5))


class RouteTests(DatabaseCase):
    TEXT = service.NOTICES['iran_access']['en']

    def test_public_notice_modes_and_freshness(self):
        def notice():
            return service.public_notice(self.server_id, 'en', now=NOW)
        self.assertIsNone(notice())
        self.row(state='iran_access', checked_at=NOW)
        self.assertIsNone(notice())  # checks are off
        self.enable()
        self.assertEqual(notice(), {'state': 'iran_access', 'text': self.TEXT})
        self.row(checked_at=NOW - timedelta(minutes=46))
        self.assertIsNone(notice())
        self.row(state='down', checked_at=NOW)
        self.assertIsNone(notice())
        self.row(notice_mode='mci_blocked', checked_at=None)
        self.assertEqual(notice()['state'], 'mci_blocked')
        self.row(notice_mode='off', state='iran_access', checked_at=NOW)
        self.assertIsNone(notice())

    def live(self, error):
        inbounds = [{'id': 1, 'enable': True, 'settings': {'clients': [{'subId': 'mine'}]}}]
        result = (None, [], None, None, 'boom') if error else (
            None, inbounds, {'subId': 'mine'}, inbounds[0], None)
        return mock.patch.object(subscription_pages, '_fetch_live_subscription_context',
                                 return_value=result)

    def test_status_endpoint_carries_notice(self):
        self.row(notice_mode='iran_access')
        url = '/s/%d/mine/inbound-status' % self.server_id
        for error, status in ((False, 200), (True, 503)):
            with self.live(error):
                response = app.test_client().get(url)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json['notice']['state'], 'iran_access')

    def test_failed_live_read_shows_notice(self):
        self.row(notice_mode='iran_access')
        url = '/s/%d/mine?view=1' % self.server_id
        details = subscription_pages.subscription_details
        with self.live(True), mock.patch.object(details, 'last_page', return_value=None):
            response = app.test_client().get(url)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_data(as_text=True), self.TEXT)
        self.assertEqual(response.mimetype, 'text/plain')
        with self.live(True):
            vpn = app.test_client().get('/s/%d/mine' % self.server_id)
        self.assertEqual(vpn.get_data(as_text=True), 'Unable to load live subscription')

    def test_stale_page_gets_notice(self):
        self.row(notice_mode='iran_access')
        with self.live(True), \
                mock.patch.object(subscription_pages.subscription_details, 'last_page',
                                  return_value=({}, 'en')), \
                mock.patch.object(subscription_pages, '_private_subscription_page',
                                  return_value='ok') as page:
            app.test_client().get('/s/%d/mine?view=1' % self.server_id)
        self.assertEqual(page.call_args.kwargs['reach_notice']['text'], self.TEXT)

    def test_server_list_hides_reachability_from_resellers(self):
        self.row(state='healthy', checked_at=datetime.utcnow())
        reseller = Admin(username='reach-reseller', password_hash='x', role='reseller',
                         allowed_servers='*')
        db.session.add(reseller)
        db.session.commit()
        item = self.client().get('/api/servers').json[0]
        self.assertEqual((item['reachability']['state'], item['reachability']['stale']),
                         ('healthy', False))
        items = self.client(reseller).get('/api/servers').json
        self.assertTrue(items)
        self.assertNotIn('reachability', items[0])
        self.assertEqual(self.client(reseller).get('/api/servers/reachability-settings').status_code, 403)

    def test_stale_allows_for_a_long_interval(self):
        def stale(age):
            self.row(state='healthy', checked_at=NOW - timedelta(minutes=age))
            return service.admin_payload([self.server_id], now=NOW)[self.server_id]['stale']

        self.assertEqual(service.check_minutes(), 15)
        self.assertEqual((stale(45), stale(46)), (False, True))
        setting = SystemSetting(key=service.INTERVAL_SETTING, value='60')
        db.session.add(setting)
        db.session.commit()
        self.assertEqual((stale(120), stale(121)), (False, True))
        for value in ('5', 'often', ''):
            setting.value = value
            db.session.commit()
            self.assertEqual(service.check_minutes(), 15, value)

    def test_interval_setting_route(self):
        client = self.client()
        url = '/api/servers/reachability-settings'
        for body in ({}, {'minutes': 5}, {'minutes': '30'}, {'minutes': True},
                     {'enabled': 'yes', 'minutes': 30}, [30]):
            response = client.put(url, json=body)
            self.assertEqual(response.headers.get('X-Eve-Status'), '400', body)
        self.assertEqual(service.check_minutes(), 15)

        later = datetime.utcnow() + timedelta(minutes=55)
        self.row(state='healthy', checked_at=datetime.utcnow(), next_check_at=later)
        response = client.put(url, json={'minutes': 30})
        self.assertEqual((response.json['minutes'], response.json['enabled']), (30, False))
        db.session.expire_all()
        pulled = self.row().next_check_at
        self.assertLessEqual(pulled, datetime.utcnow() + timedelta(minutes=30))
        self.assertGreater(pulled, datetime.utcnow() + timedelta(minutes=29))
        client.put(url, json={'minutes': 60})
        db.session.expire_all()
        self.assertEqual(self.row().next_check_at, pulled)  # never pushed back

        response = client.get(url)
        self.assertEqual((response.json['minutes'], response.json['servers']), (60, {}))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        client.put(url, json={'enabled': True})
        servers = client.get(url).json['servers']
        self.assertEqual((servers[str(self.server_id)]['state'],
                          servers[str(self.server_id)]['stale']), ('healthy', False))

    def test_notice_mode_and_setting_routes(self):
        client = self.client()
        url = '/api/servers/%d' % self.server_id
        response = client.put(url, json={'name': 'Renamed', 'reachability_notice': 'nope'})
        # The app passes JSON business errors through the CDN as 200 + X-Eve-Status.
        self.assertEqual(response.headers.get('X-Eve-Status'), '400')
        self.assertFalse(response.json['success'])
        db.session.expire_all()
        self.assertEqual(db.session.get(Server, self.server_id).name, 'DE 1')
        self.assertEqual(client.put(url, json={'reachability_notice': 'off'}).status_code, 200)
        db.session.expire_all()
        self.assertEqual(db.session.get(ServerReachability, self.server_id).notice_mode, 'off')

        settings = '/api/servers/reachability-settings'
        self.assertFalse(client.get(settings).json['enabled'])
        self.assertEqual(client.put(settings, json={'enabled': True}).status_code, 200)
        self.assertTrue(client.get(settings).json['enabled'])


class MigrationTests(unittest.TestCase):
    def test_revision_is_the_single_head_and_idempotent(self):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine, inspect

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = ScriptDirectory(os.path.join(root, 'alembic'))
        self.assertEqual(script.get_heads(), ['a7d3e9c41f20'])
        module = script.get_revision('a7d3e9c41f20').module
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                module.upgrade()
                module.upgrade()
            columns = {column['name'] for column in inspect(connection).get_columns('server_reachability')}
        self.assertEqual(columns, {column.name for column in ServerReachability.__table__.columns})


if __name__ == '__main__':
    unittest.main()
