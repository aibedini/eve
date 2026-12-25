import json
import threading
import unittest
from queue import Queue
from unittest.mock import Mock, patch

from panel.services import xui_live, xui_live_details as details


class LiveDetailsTests(unittest.TestCase):
    def test_publish_bounds_account_counters_and_does_not_send_email(self):
        live = details.LiveDetails(9)
        now = 100
        live.traffic({'lastOnlineMap': {'alice': 99000}}, {'alice'}, now)
        live.client_stats({'snapshot': True, 'clients': [
            {'email': 'alice', 'up': 0, 'down': 512},
            {'email': 'bob', 'up': 2, 'down': 3},
        ]}, now)
        redis = Mock()
        with patch.object(details, 'get_redis', return_value=redis):
            live.publish(100)
            live.publish(101)
        redis.set.assert_called_once()
        raw = redis.set.call_args.args[1]
        self.assertNotIn('alice', raw)
        self.assertNotIn('bob', raw)
        accounts = [{'email': 'alice'}, {'email': 'bob'}]
        with patch.object(details, 'read', return_value=json.loads(raw)), \
             patch.object(details.time, 'time', return_value=105):
            details.add_client_activity(9, accounts)
        self.assertEqual(accounts[0]['download_bytes'], 512)
        self.assertTrue(accounts[0]['online'])
        self.assertFalse(accounts[1]['online'])
        self.assertNotIn('upload_bytes', accounts[1])

    def test_active_inbounds_drop_null_lists_and_the_partial_report_tag(self):
        live = details.LiveDetails(9)
        live.traffic({'activeInbounds': {'a': None, 'b': ['in-1', '\x00'], 'c': ['\x00']}},
                     set(), 100)
        self.assertEqual(live.parts['active_inbounds']['rows'],
                         [{'node': 'b', 'tags': ['in-1']}])

    def test_incident_is_one_notification_per_outage_and_recovery(self):
        live = details.LiveDetails(9)
        queue = Queue()
        with patch.object(details, 'read', return_value={}), patch.object(details, '_incidents_for_log', queue):
            for i, state in enumerate(('running', 'error', 'stopped', 'starting', 'running')):
                live.xray_state(state, 'test error', 100 + i)
        self.assertEqual([event['state'] for event in live.incidents], ['running', 'error'])
        self.assertEqual(live.incidents[1]['at'], 101)
        self.assertEqual([queue.get_nowait(), queue.get_nowait()], [(9, 'error'), (9, 'running')])
        self.assertTrue(queue.empty())

    def test_array_frames_and_invalidation_wakes_are_handled(self):
        clock = [100]
        stop = threading.Event()
        frames = iter([
            {'type': 'nodes', 'payload': [{'name': 'edge-1'}]},
            {'type': 'outbounds', 'payload': [{'tag': 'direct', 'up': 1, 'down': 9}]},
            {'type': 'inbounds', 'payload': []},
            {'type': 'invalidate', 'payload': {'type': 'clients'}},
            {'type': 'invalidate', 'payload': {'type': 'inbounds'}},
            {'type': 'status', 'payload': {'cpu': 2}},
        ])

        def recv(timeout):
            clock[0] += 1
            frame = next(frames, None)
            if frame is None:
                stop.set()
                raise TimeoutError
            return json.dumps(frame)

        live = details.LiveDetails(9)
        with patch.object(xui_live.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(xui_live.refresh_policy, 'note_server_activity') as activity, \
             patch.object(xui_live.refresh_policy, 'wake'), \
             patch.object(xui_live, '_publish'), \
             patch.object(live, 'publish'), \
             patch.object(details, 'LiveDetails', return_value=live), \
             patch.object(details, 'read', return_value={}):
            xui_live._consume(Mock(recv=recv), 9, stop)
        activity.assert_called_once_with(9, share=False, reason='3x-ui websocket')
        self.assertEqual(live.parts['nodes']['rows'][0]['name'], 'edge-1')
        self.assertEqual(live.parts['outbounds']['rows'][0]['tag'], 'direct')
