import unittest
from types import SimpleNamespace
from unittest.mock import patch

from panel.services import xui_api_report as api


class PanelApiReportTests(unittest.TestCase):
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
             patch.object(api, '_get', side_effect=[
                 ({'paths': paths}, 200), ({'success': True, 'obj': {}}, 200), (None, 403),
             ]) as get:
            report = api.inspect_api(server)
            self.assertEqual(report['features']['status'], 'verified')
            self.assertEqual(report['features']['paged_clients'], 'scope_denied')
            self.assertEqual(report['features']['websocket'], 'listed')
            self.assertEqual(get.call_args.kwargs.get('params', get.call_args.args[-1]), {'page': 1, 'pageSize': 1})
            self.assertIs(api.inspect_api(server), report)
            self.assertEqual(get.call_count, 3)
