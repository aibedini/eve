import unittest
from types import SimpleNamespace
from unittest.mock import patch

from panel.services import xui_api_report as api


class PanelApiReportTests(unittest.TestCase):
    def test_client_page_is_bounded_and_removes_sensitive_fields(self):
        server = SimpleNamespace(id=1, host='https://fixture.example/prefix', allow_insecure=False)
        payload = {'success': True, 'obj': {'items': [
            {'email': 'sample', 'enable': True, 'subId': 'hidden', 'comment': 'private'},
        ], 'filtered': 51}}
        with patch.object(api, 'get_xui_session', return_value=(object(), None)), \
             patch.object(api, '_get', return_value=(payload, 200)) as get:
            self.assertEqual(api.read_client_page(server, 2, 'sam'), {
                'source': 'panel', 'total': 51, 'items': [{'email': 'sample', 'enabled': True}],
            })
        self.assertEqual(get.call_args.args[3]['pageSize'], 25)
        self.assertEqual(get.call_args.args[3]['page'], 2)

    def test_client_page_uses_only_selected_server_snapshot(self):
        server = SimpleNamespace(id=1, host='https://fixture.example/prefix', allow_insecure=False)
        data = {'inbounds': [
            {'server_id': 1, 'clients': [{'email': 'Alice', 'enable': False}, {'email': 'other'}]},
            {'server_id': 1, 'clients': [{'email': 'alice', 'enable': True}]},
            {'server_id': 2, 'clients': [{'email': 'alicia', 'enable': True}]},
        ]}
        with patch.object(api, 'get_xui_session', return_value=(None, 'offline')), \
             patch.object(api, 'GLOBAL_SERVER_DATA', data):
            self.assertEqual(api.read_client_page(server, 1, 'ALI'), {
                'source': 'snapshot', 'total': 1, 'items': [{'email': 'alice', 'enabled': True}],
            })

    def test_http_does_not_authenticate(self):
        server = SimpleNamespace(host='http://fixture.example/prefix', allow_insecure=True)
        with patch.object(api, 'get_xui_session') as login:
            self.assertEqual(api.inspect_api(server)['state'], 'verified_https_required')
        login.assert_not_called()

    def test_declared_and_verified_are_independent(self):
        server = SimpleNamespace(id=981, host='https://fixture.example/prefix', username='sample',
                                 password='', api_token='', allow_insecure=False)
        paths = {path: {verb: {}} for verb, path in api._FEATURES.values()}
        with patch.object(api, 'get_xui_session', return_value=(object(), None)), \
             patch.object(api.xui_live, 'worker_state', return_value='not_configured'), \
             patch.object(api.xui_live, 'probe', return_value='verified') as probe, \
             patch.object(api, '_get', side_effect=[
                 ({'paths': paths}, 200), ({'success': True, 'obj': {}}, 200), (None, 403),
             ]) as get:
            report = api.inspect_api(server)
            self.assertEqual(report['features']['status'], 'verified')
            self.assertEqual(report['features']['paged_clients'], 'scope_denied')
            self.assertEqual(report['features']['websocket'], 'verified')
            self.assertEqual(report['websocket_worker'], 'not_configured')
            self.assertEqual(get.call_args.kwargs.get('params', get.call_args.args[-1]), {'page': 1, 'pageSize': 1})
            self.assertEqual(api.inspect_api(server), report)
            self.assertEqual(get.call_count, 3)
            probe.assert_called_once_with(server)
