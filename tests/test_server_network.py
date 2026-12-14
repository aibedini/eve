"""Network rates stay distinct from byte counters and stale/unauthorized data."""
import base64
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock

import requests

_db = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_db.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _db.name.replace(os.sep, '/'))
os.environ.setdefault('SESSION_SECRET', 'server-network-test')
os.environ.setdefault('SERVER_PASSWORD_KEY', base64.urlsafe_b64encode(b'0' * 32).decode())
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'
os.environ['EVE_SKIP_IMPORT_MIGRATIONS'] = '1'
os.environ['FLASK_ENV'] = 'development'

from panel.adapters.xui import _normalize_server_status_payload
from panel.services import server_network as network
from panel.services import xui_live


class NetworkRatesTests(unittest.TestCase):
    def test_worker_state_requires_a_fresh_sample_for_the_configured_server(self):
        redis = Mock()
        redis.get.return_value = json.dumps({'sampled_at': 98})
        with patch.object(xui_live, 'configured_servers', return_value={9}), \
             patch.object(xui_live, 'get_redis', return_value=redis), \
             patch.object(xui_live.time, 'time', side_effect=[100, 107]):
            self.assertEqual(xui_live.worker_state(8), 'not_configured')
            self.assertEqual(xui_live.worker_state(9), 'streaming')
            self.assertEqual(xui_live.worker_state(9), 'waiting')

    def test_websocket_probe_verifies_the_status_frame(self):
        socket = Mock()
        socket.recv.side_effect = [
            '{"type":"traffic","payload":{"onlineClients":[]}}',
            '{"type":"status","payload":{"netIO":{"up":0,"down":5}}}',
        ]

        def answer(_server_id, _config, _event, *, reader):
            return reader(socket, 1, None)

        server = Mock(id=1, host='https://example.test', panel_type='sanaei', allow_insecure=False)
        with patch.object(xui_live, '_connect', side_effect=answer), \
             patch.object(xui_live, '_publish') as publish:
            self.assertEqual(xui_live.probe(server), 'verified')
        publish.assert_not_called()

    def test_upgrade_uses_prefixed_cookie_route_and_verified_tls(self):
        from flask import has_app_context

        session = requests.Session()
        session.cookies.set('3x-ui', 'example-cookie', domain='panel.example', path='/prefix', secure=True)

        def cookie_login(*args, **kwargs):
            self.assertTrue(has_app_context())
            return session

        def consume_socket(*args, **kwargs):
            self.assertFalse(has_app_context())

        with patch('app.decrypt_server_password', return_value='login-password'), \
             patch.object(xui_live, 'get_xui_cookie_session', side_effect=cookie_login) as login, \
             patch('websockets.sync.client.connect') as connect, \
             patch.object(xui_live, '_consume', side_effect=consume_socket) as consume:
            xui_live._connect(1, ('https://panel.example:8443/prefix/', 'user', 'encrypted', 'sanaei', False),
                              threading.Event())
        login.assert_called_once_with('https://panel.example:8443/prefix/', 'user', 'login-password',
                                      'sanaei', allow_insecure=False, cache=False)
        self.assertEqual(connect.call_args.args, ('wss://panel.example:8443/prefix/ws',))
        self.assertEqual(connect.call_args.kwargs['additional_headers'], {'Cookie': '3x-ui=example-cookie'})
        self.assertTrue(connect.call_args.kwargs['ssl'].check_hostname)
        self.assertIsNone(connect.call_args.kwargs['proxy'])
        consume.assert_called_once()

    def test_stream_supersedes_rest_until_stale_then_rest_resumes(self):
        rest = dict(server_id=1, checked_at=100, sampled_at=100, upload_bps=5, download_bps=7, error=None)
        live = dict(server_id=1, sampled_at=102, upload_bps=0, download_bps=30, source='websocket',
                    cpu_percent=10, memory_percent=50, xray_state='running', online_count=0,
                    online_sampled_at=101)
        redis = Mock()
        redis.mget.return_value = [json.dumps(rest), json.dumps(live)]
        with patch.object(network, 'get_redis', return_value=redis), \
             patch.dict(os.environ, {'EVE_XUI_WS_SERVERS': '1'}), \
             patch.object(network._pool, 'submit', return_value=Mock(done=lambda: False)) as submit:
            with patch.object(network.time, 'time', return_value=103):
                row = network.collect_network([1], None)['servers'][0]
            self.assertEqual((row['source'], row['online_count'], row['upload_bps']), ('websocket', 0, 0))
            self.assertEqual((row['cpu_percent'], row['memory_percent']), (10, 50))
            submit.assert_not_called()
            with patch.object(network.time, 'time', return_value=111):
                row = network.collect_network([1], None)['servers'][0]
            self.assertEqual((row['source'], row['upload_bps']), ('rest', 5))
            self.assertNotIn('online_count', row)
            submit.assert_called_once()

    def test_stream_keeps_online_freshness_and_publishes_only_summary(self):
        stop = threading.Event()
        clock = [100]
        frames = iter([
            '{"type":"traffic","payload":{"onlineClients":["Alice"," alice "]}}',
            '{"type":"status","payload":{"netIO":{"up":0,"down":30},"mem":{"current":1,"total":2}}}',
            '{"type":"traffic","payload":{"onlineClients":[123]}}',
            '{"type":"traffic","payload":{"onlineClients":[]}}',
        ])

        def recv(timeout):
            clock[0] += 2
            frame = next(frames, None)
            if frame is None:
                stop.set()
                raise TimeoutError
            return frame

        redis = Mock()
        with patch.object(xui_live, '_online', {}), \
             patch.object(xui_live, 'get_redis', return_value=redis), \
             patch.object(xui_live.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(xui_live.time, 'time', return_value=500):
            xui_live._consume(Mock(recv=recv), 1, stop)
            summaries = [json.loads(call.args[1]) for call in redis.set.call_args_list]
            self.assertEqual([row['online_count'] for row in summaries], [1, 1, 0])
            self.assertNotIn('alice', json.dumps(summaries))
            self.assertEqual(summaries[-1]['sampled_at'], 496)
            self.assertEqual(xui_live.online_index(1, 110), {'pairs': set(), 'emails': set()})
            self.assertIsNone(xui_live.online_index(1, 121))

    def setUp(self):
        network._cache.clear()
        network._inflight.clear()
        network._scheduled.clear()
        self.redis = patch.object(network, 'get_redis', return_value=None)
        self.redis.start()
        self.addCleanup(self.redis.stop)

    def test_netio_is_bytes_per_second_and_not_cumulative_traffic(self):
        result = _normalize_server_status_payload({
            'netIO': {'up': 10485760, 'down': 0},
            'netTraffic': {'sent': 999999999, 'recv': 888888888},
        })
        self.assertEqual(result['network_up_bps'], 10485760)
        self.assertEqual(result['network_down_bps'], 0)
        self.assertIsNone(_normalize_server_status_payload({'netTraffic': {'sent': 4}})['network_up_bps'])

    def test_invalid_rates_are_unknown_and_zero_is_valid(self):
        for value in (None, '123', True, -1, float('nan'), float('inf'), 10**1000):
            with self.subTest(value=str(value)[:20]):
                result = _normalize_server_status_payload({'netIO': {'up': value, 'down': 0}})
                self.assertIsNone(result['network_up_bps'])
                self.assertEqual(result['network_down_bps'], 0)

    def test_viewers_share_sample_and_failure_does_not_turn_into_zero(self):
        with patch.object(network, '_read_server', return_value=(50, 70, None, None)) as read:
            with patch.object(network.time, 'time', return_value=100):
                first = network._sample(1, None)
                self.assertEqual(network._sample(1, None), first)
            self.assertEqual(read.call_count, 1)
        with patch.object(network, '_read_server', side_effect=RuntimeError('secret must not leak')):
            with patch.object(network.time, 'time', return_value=106):
                failed = network._sample(1, None)
        self.assertEqual(failed['sampled_at'], 100)
        self.assertEqual(failed['upload_bps'], 50)
        self.assertEqual(failed['error'], 'connection')

    def test_totals_include_only_fresh_rows_and_zero_counts_as_reporting(self):
        network._cache.update({
            1: dict(server_id=1, checked_at=100, sampled_at=100, upload_bps=0, download_bps=80, error=None),
            2: dict(server_id=2, checked_at=100, sampled_at=50, upload_bps=900, download_bps=900, error=None),
            3: dict(server_id=3, checked_at=100, sampled_at=100, upload_bps=900, download_bps=900, error='connection'),
        })
        with patch.object(network.time, 'time', return_value=102):
            result = network.collect_network([1, 2, 3], None)
        self.assertEqual(result['totals'], dict(upload_bps=0, download_bps=80, reporting=1, expected=3))
        self.assertFalse(result['servers'][1]['fresh'])
        self.assertFalse(result['servers'][2]['fresh'])

    def test_initial_response_does_not_wait_for_panels_and_bounds_queue(self):
        with patch.object(network._pool, 'submit', return_value=Mock(done=lambda: False)) as submit:
            with patch.object(network.time, 'time', return_value=100):
                first = network.collect_network(list(range(20)), None)
                network.collect_network(list(range(20)), None)
        self.assertEqual(submit.call_count, 8)
        self.assertIsNone(first['totals']['upload_bps'])
        self.assertEqual(first['totals']['expected'], 20)

    def test_redis_sample_is_reused_across_workers(self):
        import json
        sample = dict(server_id=1, checked_at=100, sampled_at=100, upload_bps=4, download_bps=5, error=None)
        redis = Mock()
        redis.get.return_value = json.dumps(sample)
        with patch.object(network, 'get_redis', return_value=redis), patch.object(network.time, 'time', return_value=102):
            with patch.object(network, '_read_server') as read:
                self.assertEqual(network._sample(1, None), sample)
                read.assert_not_called()

    def test_another_worker_owns_the_probe_and_is_not_duplicated(self):
        redis = Mock()
        redis.get.return_value = None
        redis.set.return_value = False
        with patch.object(network, 'get_redis', return_value=redis):
            with patch.object(network, '_read_server') as read:
                self.assertEqual(network._sample(1, None)['error'], 'pending')
                read.assert_not_called()
                redis.eval.assert_not_called()
        self.assertNotIn(1, network._inflight)

    def test_missing_netio_is_unavailable_not_a_live_zero(self):
        with patch.object(network, '_read_server', return_value=(None, None, 'unsupported', None)):
            with patch.object(network.time, 'time', return_value=100):
                network._sample(1, None)
                result = network.collect_network([1], None)
        self.assertIsNone(result['totals']['upload_bps'])
        self.assertEqual(result['totals']['reporting'], 0)
        self.assertEqual(result['servers'][0]['error'], 'unsupported')


class NetworkAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app
        cls.app = app.app
        cls.context = cls.app.app_context()
        cls.context.push()
        app.db.create_all()

    @classmethod
    def tearDownClass(cls):
        from panel.extensions import db
        db.session.remove()
        cls.context.pop()

    def test_anonymous_cannot_read_network(self):
        with patch.object(network, 'collect_network') as collect:
            response = self.app.test_client().get('/api/servers/network')
            self.assertIn(response.status_code, (302, 401))
            collect.assert_not_called()

    def test_expanded_details_use_rest_machine_and_label_socket_data_stale(self):
        from panel.extensions import db
        from panel.models import Admin, Server

        admin = Admin(username='details-access-test', password_hash='x', role='superadmin', is_superadmin=True)
        server = Server(name='details', host='https://example.test', username='operator', password='')
        db.session.add_all([admin, server])
        db.session.commit()
        path = f'/api/servers/{server.id}/live-details'
        client = self.app.test_client()
        self.assertEqual(client.get(path).status_code, 401)
        with client.session_transaction() as browser:
            browser['admin_id'] = admin.id
        stamp = time.time() - 1
        live = {'parts': {'machine': {'at': stamp, 'rows': {'disk_percent': 10}},
                          'nodes': {'at': stamp, 'rows': [{'name': 'edge'}]}}}
        with patch.object(xui_live, 'configured_servers', return_value={server.id}), \
             patch.object(xui_live, 'worker_state', return_value='waiting'), \
             patch.object(xui_live.xui_live_details, 'read', return_value=live), \
             patch.object(network, 'cached_machine', return_value=(stamp, {'disk_percent': 20})), \
             patch('panel.services.xui_traffic_view.view', return_value={'traffic': {}}):
            response = client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        parts = response.get_json()['parts']
        self.assertEqual(parts['machine'], {'source': 'rest', 'at': stamp, 'rows': {'disk_percent': 20}})
        self.assertEqual(parts['nodes']['source'], 'snapshot')

    def test_only_accessible_enabled_visible_servers_are_collected(self):
        from panel.extensions import db
        from panel.models import Admin
        from types import SimpleNamespace
        admin = Admin(username='network-access-test', password_hash='x', role='reseller')
        db.session.add(admin)
        db.session.commit()
        client = self.app.test_client()
        with client.session_transaction() as browser:
            browser.update(admin_id=admin.id, role='reseller', admin_username=admin.username)
        # The established access helper filters disabled and unassigned servers.
        rows = [SimpleNamespace(id=1, hidden=False), SimpleNamespace(id=2, hidden=True)]
        with patch('app.get_accessible_servers', return_value=rows) as accessible:
            with patch.object(network, 'collect_network', return_value={'servers': [], 'totals': {}}) as collect:
                response = client.get('/api/servers/network')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(accessible.call_args.args[0].id, admin.id)
        self.assertEqual(collect.call_args.args[0], [1])
        collect.reset_mock()
        with patch('app.get_accessible_servers', return_value=rows), patch.object(network, 'collect_network', collect):
            self.assertEqual(client.get('/api/servers/network?server_id=1').status_code, 200)
            collect.assert_called_once()
            self.assertEqual(collect.call_args.args[0], [1])
            for server_id in ('2', '999', 'invalid'):
                self.assertEqual(client.get('/api/servers/network?server_id=' + server_id).status_code, 404)
            self.assertEqual(collect.call_count, 1)


if __name__ == '__main__':
    unittest.main()
