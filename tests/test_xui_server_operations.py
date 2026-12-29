import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from panel.services import xui_recovery as recovery, xui_traffic_view as traffic


def policy(**changes):
    return {
        'server_id': 9, 'mode': 'observe', 'join': 'all', 'duration': 30, 'cooldown': 900,
        'notify': 'none', 'chat_id': '', 'conditions': [{'metric': 'memory_percent', 'value': 90}], **changes,
    }


class RecoveryTests(unittest.TestCase):
    def test_daily_profile_uses_quiet_window_median_and_keeps_actual_minimum(self):
        now = 100 * recovery.DAY
        history = [(now - recovery.DAY + slot * recovery.QUIET_WINDOW + step * 300,
                    7 if slot == 4 else (0 if step == 0 else 40), 'rest')
                   for slot in range(48) for step in range(6)]
        profile = recovery.online_profile(history, now)
        self.assertEqual(profile['minimum'][1], 0)
        self.assertEqual(profile['suggested_at'], now + 4 * recovery.QUIET_WINDOW)
        self.assertEqual(profile['typical_online'], 7)
        self.assertIsNone(recovery.online_profile(history[-90:], now)['suggested_at'])

    def test_online_source_rejects_stale_zero_and_accepts_fresh_zero(self):
        with patch.object(recovery.xui_live, 'fresh_status', return_value={
            'online_sampled_at': 699, 'online_count': 0,
        }):
            self.assertEqual(recovery._current_online(9, {'at': 980, 'count': 15}, 1000),
                             (980, 15, 'rest'))
            self.assertEqual(recovery._current_online(9, {'at': 999, 'count': 0}, 1000),
                             (999, 0, 'rest'))

    def test_daily_restart_honors_shared_spacing_and_its_own_reservation(self):
        from contextlib import nullcontext
        from sys import modules

        server = SimpleNamespace(id=9, name='Edge', enabled=True, hidden=False,
                                 allow_insecure=False, panel_type='sanaei', host='https://panel.test')
        application = SimpleNamespace(app_context=nullcontext)
        profile = {'suggested_at': 1000, 'typical_online': 7}
        with (patch.dict(modules, {'app': SimpleNamespace(_add_health_log=Mock())}),
              patch.object(recovery, 'db') as database,
              patch.object(recovery, 'daily_servers', return_value=[9]),
              patch.object(recovery.time, 'time', return_value=1010),
              patch.object(recovery, '_recent_restart', side_effect=[True, False]),
              patch.object(recovery, '_current_online', return_value=(1008, 5, 'rest')),
              patch.object(recovery, '_reserve', return_value=False) as reserve,
              patch.object(recovery, '_restart') as restart):
            database.session.get.return_value = server
            recovery._run_daily(application, 9, profile)
            reserve.assert_not_called()
            recovery._run_daily(application, 9, profile)
            reserve.assert_called_once_with(9, {'mode': 'restart', 'cooldown': recovery.DAILY_COOLDOWN},
                                            1010, prefix=recovery.DAILY_PREFIX)
            restart.assert_not_called()

    def test_new_online_sample_is_saved_and_makes_the_daily_restart_due(self):
        from flask import Flask

        from panel.core.redis_client import GLOBAL_SERVER_DATA

        application = Flask(__name__)
        application.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        recovery.db.init_app(application)
        now = 100 * recovery.DAY + 600
        # The quiet window is the one that contains `now`, one day later.
        stored = [[at, 5 if at < now - recovery.DAY + 1200 else 40, 'rest']
                  for at in range(now - recovery.DAY - 600, now, 300)]
        key = recovery.ONLINE_PREFIX + '9'
        rows = [{'server_id': 9, 'success': True, 'online_measurement': {'at': now, 'count': 4}}]
        with (application.app_context(),
              patch.dict(GLOBAL_SERVER_DATA, {'servers_status': rows}),
              patch.object(recovery.xui_live, 'fresh_status', return_value=None)):
            recovery.SystemSetting.__table__.create(recovery.db.engine)
            recovery.db.session.add_all([
                recovery.SystemSetting(key=recovery.DAILY_KEY, value='[9]'),
                recovery.SystemSetting(key=key, value=json.dumps(stored)),
            ])
            recovery.db.session.commit()
            due = recovery._collect_online([9], now)
            recovery.db.session.rollback()
            saved = json.loads(recovery.db.session.get(recovery.SystemSetting, key).value)
        self.assertEqual(saved[-1], [now, 4, 'rest'])
        self.assertEqual(due[9]['suggested_at'], now - 600)
        self.assertEqual(due[9]['typical_online'], 5)

    def test_daily_restart_runs_every_day_although_nights_differ(self):
        # A real server: the night has a shallow minimum around 05:00 Tehran (01:30 UTC).
        shape = {-3: 62, -2: 55, -1: 54, 0: 52, 1: 49, 2: 50, 3: 51, 4: 59, 5: 64}
        levels = [1.0, 0.93, 1.08, 0.9, 1.1, 0.97, 1.05, 0.95]
        history, runs, last = [], [], 0
        for slot in range(len(levels) * 48):
            day, window = divmod(slot, 48)
            typical = shape.get(window - 2, 100)
            for step in range(6):
                now = 100 * recovery.DAY + slot * recovery.QUIET_WINDOW + step * 300
                online = round(typical * levels[day])
                history.append([now, online, 'rest'])
                if now - last >= recovery.DAILY_COOLDOWN and recovery._daily_due(
                        recovery.online_profile(history, now), online, now):
                    runs.append((day, window))
                    last = now
        self.assertEqual(runs, [(day, 3) for day in range(1, len(levels))])

    def test_daily_restart_waits_on_an_unusually_busy_night(self):
        profile = {'suggested_at': 1000, 'typical_online': 40}
        self.assertTrue(recovery._daily_due(profile, 60, 1010))
        self.assertFalse(recovery._daily_due(profile, 61, 1010))
        self.assertFalse(recovery._daily_due(profile, 10, 1000 + recovery.QUIET_WINDOW))

    def test_sustained_and_resets_after_gap_or_missing_metrics(self):
        rule = policy()
        state = {}
        for stamp in (100, 110, 120):
            state, triggered = recovery.evaluate(rule, state, (stamp, 'websocket', {'memory_percent': 95}))
            self.assertFalse(triggered)
        state, triggered = recovery.evaluate(rule, state, (130, 'rest', {'memory_percent': 95}))
        self.assertTrue(triggered)
        self.assertFalse(recovery.evaluate(rule, state, (130, 'rest', {'memory_percent': 95}))[1])
        gap, triggered = recovery.evaluate(rule, state, (160, 'rest', {'memory_percent': 95}))
        self.assertEqual((gap['since'], triggered), (160, False))
        self.assertEqual(recovery.evaluate(rule, gap, None), ({'state': 'no_data'}, False))

    def test_network_alone_only_allowed_in_observation_mode(self):
        low = {'metric': 'network_kbps', 'value': 12}
        high = {'metric': 'memory_percent', 'value': 90}
        recovery.normalize_rules([policy(conditions=[low])], {9})
        with self.assertRaisesRegex(ValueError, 'network_requires_confirmation'):
            recovery.normalize_rules([policy(mode='restart', conditions=[low])], {9})
        with self.assertRaisesRegex(ValueError, 'network_requires_confirmation'):
            recovery.normalize_rules([policy(mode='restart', join='any', conditions=[low, high])], {9})
        recovery.normalize_rules([policy(mode='restart', conditions=[low, high])], {9})

    def test_partial_and_match_is_logged_once_before_action(self):
        from contextlib import nullcontext
        from sys import modules

        server = SimpleNamespace(id=9, name='Example', enabled=True, hidden=False,
                                 allow_insecure=False, host='https://panel.test', panel_type='sanaei')
        rule = policy(conditions=[{'metric': 'memory_percent', 'value': 90},
                                  {'metric': 'cpu_percent', 'value': 85}])
        samples = [(100, 'rest', {'memory_percent': 95, 'cpu_percent': 20}),
                   (110, 'rest', {'memory_percent': 96, 'cpu_percent': 25})]
        log = Mock()
        with (patch.dict(modules, {'app': SimpleNamespace(_add_health_log=log)}),
              patch.object(recovery, 'db') as database,
              patch.object(recovery, '_sample', side_effect=samples),
              patch.object(recovery, '_persist_state')):
            database.session.get.return_value = server
            application = SimpleNamespace(app_context=nullcontext)
            state = recovery.run_check(application, rule, {})
            recovery.run_check(application, rule, state)
        log.assert_called_once()
        details = log.call_args.kwargs['details']
        self.assertEqual((details['kind'], details['newly_matched']), ('condition_matched', ['memory_percent']))
        self.assertEqual(details['checks'], [
            {'metric': 'memory_percent', 'threshold': 90, 'value': 95, 'matched': True},
            {'metric': 'cpu_percent', 'threshold': 85, 'value': 20, 'matched': False},
        ])

    def test_restart_uses_panel_endpoint_once_with_no_redirects(self):
        response = Mock(status_code=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = iter([b'{"success":true}'])
        session = Mock()
        session.post.return_value = response
        server = SimpleNamespace(host='https://panel.test:443/prefix')
        with patch.object(recovery, 'get_xui_session', return_value=(session, None)):
            self.assertEqual(recovery._restart(server), 'acknowledged')
        self.assertEqual(session.post.call_args.args[0], server.host + '/panel/api/setting/restartPanel')
        self.assertFalse(session.post.call_args.kwargs['allow_redirects'])
        session.post.assert_called_once()

    def test_fresh_websocket_with_missing_rule_metric_uses_rest(self):
        redis = Mock()
        redis.get.return_value = b'{"sampled_at": 100, "cpu_percent": 98}'
        server = SimpleNamespace(id=9, host='https://panel.test', panel_type='sanaei')
        with (patch.object(recovery, 'get_redis', return_value=redis),
              patch.object(recovery.xui_live, 'configured_servers', return_value={9}),
              patch.object(recovery, 'get_xui_session', return_value=(Mock(), None)),
              patch.object(recovery, 'fetch_server_status',
                           return_value=({'memory_percent': 92}, None, None))):
            _, source, metrics = recovery._sample(server, 101, policy()['conditions'])
        self.assertEqual((source, metrics['memory_percent']), ('rest', 92))


class RouteTrafficTests(unittest.TestCase):
    def test_counter_rates_shares_weighted_average_and_reset(self):
        rate = traffic.RouteRates()
        rate.sample('outbound', {'one': (100, 100, 'one'), 'two': (100, 100, 'two')}, 100, 'rest')
        rate.sample('outbound', {'one': (200, 200, 'one'), 'two': (200, 200, 'two')}, 110, 'rest')
        rate.sample('outbound', {'one': (500, 500, 'one'), 'two': (300, 300, 'two')}, 130, 'rest')
        rows = {row['tag']: row for row in rate.views['outbound']['rows']}
        self.assertEqual((rows['one']['up_bps'], rows['one']['share']), (120, 75))
        self.assertAlmostEqual(rows['one']['avg_up_bps'], 400 * 8 / 30)
        rate.sample('outbound', {'one': (1, 1, 'one'), 'two': (300, 300, 'two')}, 140, 'rest')
        rows = {row['tag']: row for row in rate.views['outbound']['rows']}
        self.assertNotIn('up_bps', rows['one'])
        self.assertEqual(rows['two']['up_bps'], 0)
        rate.sample('outbound', {'one': (101, 101, 'one'), 'two': (300, 300, 'two')}, 150, 'rest')
        rows = {row['tag']: row for row in rate.views['outbound']['rows']}
        self.assertEqual(rows['one']['avg_seconds'], 10)

    def test_balancer_output_omits_config_credentials(self):
        config = {'xraySetting': '{"routing":{"balancers":[{"tag":"edge","selector":["de-"]}]},'
                                 '"outbounds":[{"tag":"de-one","settings":{"password":"secret"}}]}'}
        with patch.object(traffic, '_api', side_effect=[config, {'edge': {'override': {'target': 'de-one'}}}]):
            result = traffic._balancers(object(), 'https://panel.test')
        self.assertEqual(result[0]['members'], ['de-one'])
        self.assertEqual(result[0]['override'], 'de-one')
        self.assertNotIn('secret', str(result))

    def test_v312_balancer_status(self):
        values = {'edge': {'tag': 'edge', 'running': True, 'override': 'de-one', 'selected': ['de-two']}}
        self.assertEqual(traffic._balancer_state(values, 'edge'),
                         {'available': True, 'override': 'de-one', 'preferred': ['de-two']})
        values['edge']['running'] = False
        self.assertFalse(traffic._balancer_state(values, 'edge')['available'])
