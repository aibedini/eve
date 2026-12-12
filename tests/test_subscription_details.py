import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch

from panel.services import subscription_details as details


class SubscriptionDetailsTests(unittest.TestCase):
    def test_live_info_exposes_only_validated_metrics_and_link_formats(self):
        data = {
            'sId': 'demo', 'uploadByte': 15, 'downloadByte': 25, 'totalByte': 100, 'expire': 1820000000,
            'subJsonUrl': 'https://subscriptions.example/json/demo',
            'subClashUrl': 'https://other.example/clash/different-account',
            'emails': ['customer@example.com'], 'links': ['vless://secret'],
        }
        self.assertEqual(details._live_info(data, 'demo'), {
            'used': 40, 'quota': 100, 'expiry': 1820000000,
            'formats': {'json': 'https://subscriptions.example/json/demo'},
        })
        self.assertIsNone(details._live_info(data, 'other'))
        self.assertIsNone(details._live_info(dict(data, uploadByte=True), 'demo'))

    def test_history_is_reduced_to_usage_cycles(self):
        payload = {'obj': {
            'email': 'demo@example.com', 'currentUp': 10, 'currentDown': 20,
            'changes': [{'from': 'private'}], 'nodes': [{'name': 'internal'}],
            'windows': [{'at': 1820000000000, 'up': 40, 'down': 60, 'reason': 'renew', 'email': 'private'}],
        }}
        with patch.object(details, 'get_xui_session', return_value=(object(), None)), \
             patch.object(details, '_v3_get', return_value=(True, payload, None)) as get:
            result = details._history(object(), 'demo@example.com')
            self.assertIsNone(details._history(object(), 'different@example.com'))
        self.assertTrue(get.call_args_list[0].args[2].endswith('/demo%40example.com'))
        self.assertEqual(result, {'current': 30, 'periods': [{'at': 1820000000000, 'used': 100, 'reason': 'renew'}]})

    def test_expired_cache_returns_last_reading_and_coalesces_refresh(self):
        key = (1, 'demo', 'customer@example.com', 'summary')
        value = {'usage': {'used': 40}}
        with patch.object(details, '_cache', OrderedDict({key: (90, value)})), \
             patch.object(details, '_pending', set()), \
             patch.object(details.time, 'monotonic', return_value=100), \
             patch.object(details.threading, 'Thread') as worker:
            for _ in range(2):
                self.assertEqual(details.read_or_schedule(None, *key), dict(value, stale=True, pending=True))
            worker.assert_called_once()

    def test_restart_snapshot_omits_configs_and_expires(self):
        server = SimpleNamespace(id=1, host='https://panel.example')
        with patch.object(details, '_page_cache', OrderedDict()), \
             patch.object(details.time, 'monotonic', side_effect=[100, 101, 1001]):
            details.remember_page(server, 'demo', {'total_used': '4 GB', 'configs': ['secret']}, 'en')
            client, lang = details.last_page(server, 'demo')
            self.assertEqual((client['total_used'], lang), ('4 GB', 'en'))
            self.assertNotIn('configs', client)
            self.assertIsNone(details.last_page(server, 'demo'))
