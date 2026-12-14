import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock


_DB_FILE = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB_FILE.close()
os.environ.setdefault('DATABASE_URL', f"sqlite:///{_DB_FILE.name.replace(os.sep, '/')}")
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'

import app as app_module  # noqa: E402
import panel.adapters.xui as xui_adapter  # noqa: E402
import panel.core.redis_client as redis_cache  # noqa: E402
import panel.jobs.refresh as refresh_jobs  # noqa: E402
import panel.routes.clients as clients_module  # noqa: E402
import panel.routes.packages as packages_module  # noqa: E402
from panel.services import panel_capabilities  # noqa: E402
from app import (  # noqa: E402
    GLOBAL_SERVER_DATA,
    Admin,
    ClientOperation,
    Server,
    SystemConfig,
    Transaction,
    app,
    db,
)

DAY_MS = 86400000
GB = 1024 ** 3


def _raw_client(email='bob', expiry=0, total=0, enable=True, **overrides):
    raw = {
        'id': 'uuid-bob-1',
        'email': email,
        'comment': '',
        'enable': enable,
        'expiryTime': expiry,
        'totalGB': total,
        'subId': 'subidbob1234567',
        'limitIp': 0,
        'flow': '',
        'tgId': '',
        'reset': 0,
    }
    raw.update(overrides)
    return raw


def _cached_inbound(server_id, clients):
    return {'server_id': server_id, 'id': 1, 'protocol': 'vless', 'clients': clients}


def _cached_client_row(server_id, raw, up=0, down=0):
    return {
        'server_id': server_id,
        'inbound_id': 1,
        'email': raw.get('email'),
        'id': raw.get('id'),
        'up': up,
        'down': down,
        'totalGB': raw.get('totalGB'),
        'expiryTimestamp': raw.get('expiryTime'),
        'raw_client': raw,
    }


def _panel_inbounds(raw, server_id):
    """Shape find_client() expects: settings JSON with the clients list."""
    return [{'id': 1, 'settings': json.dumps({'clients': [raw]})}]


class V3EnableAdapterTests(unittest.TestCase):
    def test_uses_bulk_enable_when_supported(self):
        server = mock.Mock()
        session_obj = mock.Mock()
        client = _raw_client(enable=False)
        with (
            mock.patch.object(xui_adapter, '_v3_fix_spaced_email', return_value='bob'),
            mock.patch.object(
                xui_adapter, '_v3_post', return_value=(True, {'success': True}, None),
            ) as post,
        ):
            ok, _result, error = xui_adapter.v3_enable_client(
                server, session_obj, 'bob', client,
            )

        self.assertTrue(ok)
        self.assertIsNone(error)
        post.assert_called_once_with(
            server, session_obj, '/panel/api/clients/bulkEnable',
            {'emails': ['bob']},
        )

    def test_falls_back_to_update_when_bulk_enable_is_unavailable(self):
        server = mock.Mock()
        session_obj = mock.Mock()
        client = _raw_client(enable=False)
        with (
            mock.patch.object(xui_adapter, '_v3_fix_spaced_email', return_value='bob'),
            # The fallback re-issues a full client update, and upstream writes
            # limitHwid unconditionally (an absent key becomes 0). The fallback
            # must therefore consult the authoritative record first and echo the
            # device limit, so it is stubbed here rather than left to a bare Mock.
            mock.patch.object(
                xui_adapter, 'read_authoritative_client_settings',
                return_value=(True, {'email': 'bob', 'limitHwid': 2}),
            ) as read_settings,
            mock.patch.object(
                xui_adapter, '_v3_post',
                side_effect=[
                    (False, None, 'Non-JSON response (status 404, content-type text/html)'),
                    (True, {'success': True}, None),
                ],
            ) as post,
        ):
            ok, _result, error = xui_adapter.v3_enable_client(
                server, session_obj, 'bob', client,
            )

        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertEqual(post.call_count, 2)
        fallback_path = post.call_args_list[1].args[2]
        fallback_payload = post.call_args_list[1].args[3]
        self.assertEqual(fallback_path, '/panel/api/clients/update/bob')
        self.assertTrue(fallback_payload['enable'])
        # The device limit survives the fallback (the 3.7/3.8 corruption fix).
        self.assertEqual(fallback_payload['limitHwid'], 2)
        read_settings.assert_called_once()

    def test_fallback_refuses_when_the_device_limit_cannot_be_read(self):
        """Fail closed: sending the update without the field is what clears it."""
        server = mock.Mock()
        session_obj = mock.Mock()
        client = _raw_client(enable=False)
        with (
            mock.patch.object(xui_adapter, '_v3_fix_spaced_email', return_value='bob'),
            mock.patch.object(
                xui_adapter, 'read_authoritative_client_settings',
                return_value=(False, None),
            ),
            mock.patch.object(
                xui_adapter, '_v3_post',
                side_effect=[
                    (False, None, 'Non-JSON response (status 404, content-type text/html)'),
                    (True, {'success': True}, None),
                ],
            ) as post,
        ):
            ok, _result, error = xui_adapter.v3_enable_client(
                server, session_obj, 'bob', client,
            )

        self.assertFalse(ok)
        self.assertIn('device limit', str(error))
        # Only the bulkEnable attempt happened; the destructive fallback was not sent.
        self.assertEqual(post.call_count, 1)

    def test_bulk_enable_success_with_skipped_client_is_failure(self):
        server = mock.Mock()
        session_obj = mock.Mock()
        client = _raw_client(enable=False)
        result = {
            'success': True,
            'obj': {'changed': 0, 'skipped': [
                {'email': 'bob', 'reason': 'client not found'},
            ]},
        }
        with (
            mock.patch.object(xui_adapter, '_v3_fix_spaced_email', return_value='bob'),
            mock.patch.object(xui_adapter, '_v3_post', return_value=(True, result, None)),
        ):
            ok, _result, error = xui_adapter.v3_enable_client(
                server, session_obj, 'bob', client,
            )

        self.assertFalse(ok)
        self.assertEqual(error, 'client not found')


class RenewEnableTests(unittest.TestCase):
    """Renewal must always re-enable the client (manual or panel auto-disable)
    and must not extend an already-expired timestamp in the past."""

    @classmethod
    def setUpClass(cls):
        cls.ctx = app.app_context()
        cls.ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.ctx.pop()

    def setUp(self):
        ClientOperation.query.delete()
        Transaction.query.delete()
        Server.query.delete()
        Admin.query.delete()
        db.session.commit()

        self.admin = Admin(username='renew-owner', password_hash='x',
                           role='superadmin', is_superadmin=True)
        self.server = Server(
            name='panel-renew', host='https://panel.example:8443/base',
            username='u', password='p', sub_path='/sub/', panel_type='auto',
        )
        db.session.add_all([self.admin, self.server])
        db.session.commit()

        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess['admin_id'] = self.admin.id
            sess['admin_username'] = self.admin.username
            sess['role'] = self.admin.role
            sess['is_superadmin'] = True

        self._orig_snapshot = {
            key: GLOBAL_SERVER_DATA.get(key)
            for key in ('inbounds', 'stats', 'servers_status', 'last_update')
        }
        GLOBAL_SERVER_DATA['inbounds'] = []

        self.session_obj = mock.Mock()
        self.v3_update = mock.Mock(return_value=(True, {}, None))
        self.v3_enable = mock.Mock(return_value=(True, {}, None))
        self.postcheck = mock.Mock()
        # The renewal path asks the capability planner (not a boolean) which API family
        # this panel is; a fixture that leaves that unanswered models an unclassifiable
        # panel, which the route now refuses to mutate. Tests may override this.
        self.capabilities_override = None
        self.node_pending = False

        def fetch_confirmed(*_args, **_kwargs):
            if not self.v3_update.call_args:
                return [], 'not updated', '3x-ui'
            sent = dict(self.v3_update.call_args[0][3])
            sent['enable'] = True
            return _panel_inbounds(sent, self.server.id), None, '3x-ui'

        self._patches = [
            mock.patch.object(app_module, 'get_xui_session',
                              return_value=(self.session_obj, None)),
            mock.patch.object(app_module, 'server_is_v3', return_value=True),
            mock.patch.object(panel_capabilities, 'capabilities_for',
                              side_effect=self._capabilities),
            mock.patch.object(app_module, 'v3_update_client', self.v3_update),
            mock.patch.object(xui_adapter, 'v3_update_client_result',
                              side_effect=self._panel_write_result),
            mock.patch.object(app_module, 'v3_enable_client', self.v3_enable),
            mock.patch.object(app_module, 'v3_reset_client',
                              return_value=(True, {}, None)),
            # The layered verification reads the client record (with its membership
            # list) and the traffic row separately from the aggregate read.
            mock.patch.object(xui_adapter, 'v3_get_client_details',
                              side_effect=self._client_details),
            mock.patch.object(xui_adapter, 'v3_client_traffic',
                              return_value={'available': False,
                                            'reason': 'not modelled by this fixture'}),
            mock.patch.object(app_module, 'fetch_inbounds', side_effect=fetch_confirmed),
            mock.patch.object(app_module, '_fire_automation_sms'),
            mock.patch.object(app_module, '_fire_cancel_stale_account_sms'),
            mock.patch.object(app_module, '_notify_customer_telegram'),
            mock.patch.object(clients_module, '_fire_renew_whatsapp'),
            mock.patch.object(clients_module, '_fire_renew_postcheck',
                              self.postcheck),
            mock.patch('time.sleep'),
        ]
        for p in self._patches:
            p.start()

    def _capabilities(self, *_args, **_kwargs):
        """The capability answer this fixture's panel gives."""
        if self.capabilities_override is not None:
            return self.capabilities_override
        caps = panel_capabilities.PanelClientCapabilities(
            client_api_family=panel_capabilities.CLIENT_API_FIRST_CLASS,
            client_get=True, client_update=True, client_traffic=True,
            client_reset_traffic=True, bulk_adjust=True, bulk_enable=True,
            node_pending_response=True, limit_hwid=True, scoped_tokens=True,
            version='3.8.5', version_family=(3, 8), profile='xui_3_8',
            probe_state=panel_capabilities.PROBE_SUPPORTED,
            evidence={'fixture': 'v3.8 panel'})
        return caps, None

    def _panel_write_result(self, server, session, email, client, **_kwargs):
        """Structured result for the route, recording the write on the legacy mock."""
        self.v3_update(server, session, email, client)
        return xui_adapter.PanelMutationResult(
            transport_ok=True, panel_success=True,
            node_pending=bool(self.node_pending))

    def _client_details(self, server, session, email, *_args, **_kwargs):
        """GET /clients/get/{email}: the client record plus its membership list.

        The record is taken from whatever this fixture models as the panel's current
        client: an explicit ``_v3_get_client`` patch when a test sets one (the Re-check
        tests do), else the config the last write carried - which is what a real v3
        client-level read reflects, and why the route prefers it for config fields.
        """
        client = None
        try:
            client = app_module._v3_get_client(server, session, email)
        except Exception:
            client = None
        if not isinstance(client, dict):
            if not self.v3_update.call_args:
                return {'ok': False, 'client': None, 'inbound_ids': [], 'raw': None,
                        'error': 'client not found'}
            inbounds = _panel_inbounds(dict(self.v3_update.call_args[0][3]),
                                       self.server.id)
            client = json.loads(inbounds[0]['settings'])['clients'][0]
            client['enable'] = True
        return {'ok': True, 'client': client, 'inbound_ids': [1],
                'raw': {'client': client, 'inboundIds': [1]}, 'error': None}

    def tearDown(self):
        for p in self._patches:
            p.stop()
        GLOBAL_SERVER_DATA.update(self._orig_snapshot)
        db.session.rollback()
        db.session.remove()

    def _seed_cache(self, raw):
        """Seed the shared snapshot as a FRESH read.

        The snapshot's age is what the renewal's baseline gate reads. Without a stamp
        the row inherits whatever ``last_update`` the previous test (or module) left
        behind, so the same fixture passed in isolation and failed in the full suite
        with ``cache_baseline_rejected`` + "Failed to fetch inbounds" - a
        time-dependent fixture, not a product bug. Stamping both the row and the
        snapshot to "now" makes the seeded state mean what it says.
        """
        row = _cached_client_row(self.server.id, raw)
        now_iso = datetime.utcnow().isoformat()
        row['telemetry_updated_at'] = now_iso
        row['config_updated_at'] = now_iso
        GLOBAL_SERVER_DATA['inbounds'] = [
            _cached_inbound(self.server.id, [row]),
        ]
        GLOBAL_SERVER_DATA['last_update'] = now_iso

    def _renew(self, email='bob', **payload):
        return self.client.post(
            f'/api/client/{self.server.id}/1/{email}/renew', json=payload)

    def test_expired_disabled_client_renewed_from_now_and_enabled(self):
        past = int(time.time() * 1000) - 10 * DAY_MS
        raw = _raw_client(expiry=past, total=5 * GB, enable=False)
        self._seed_cache(raw)

        resp = self._renew(mode='custom', days=30, volume=10, free=True)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        payload = resp.get_json()
        self.assertTrue(payload['success'], payload)

        # Panel update carries enable=True and an expiry based on NOW
        # (not on the 10-days-ago timestamp, which would stay expired).
        self.assertEqual(self.v3_update.call_count, 1)
        _srv, _sess, _email, sent = self.v3_update.call_args[0]
        self.assertTrue(sent['enable'])
        self.v3_enable.assert_called_once()
        self.assertEqual(self.v3_enable.call_args[0][2], 'bob')
        expected = int(time.time() * 1000) + 30 * DAY_MS
        self.assertLess(abs(sent['expiryTime'] - expected), 120000)
        self.assertEqual(sent['totalGB'], 15 * GB)

        # Success is returned only after a real read-back from 3x-ui.
        self.assertTrue(payload['verify']['attempted'])
        self.assertTrue(payload['verify']['ok'])
        self.assertTrue(payload['verify']['observed']['enable'])
        self.postcheck.assert_not_called()

        # Cookie-authenticated v3 panels have no API token, so the capability decision
        # must be made from the live authenticated session - the planner receives it.
        capability_calls = panel_capabilities.capabilities_for.call_args_list
        self.assertTrue(capability_calls, 'the capability planner was never consulted')
        self.assertIs(capability_calls[-1][0][1], self.session_obj)

    def test_volume_ended_renew_propagates_without_a_manual_refresh(self):
        """Phase 1 regression: the reported "subscription new / dashboard old" bug.

        A 25GB account that has used all 25GB is renewed by +10GB; without any full
        refresh the mutation response, the shared cache, the delta the dashboard and
        the search index consume, and a plain reload must all show 35GB/active.
        """
        from panel.core import snapshot_delta

        past = int(time.time() * 1000) - DAY_MS
        raw = _raw_client(expiry=past, total=25 * GB, enable=False)
        row = _cached_client_row(self.server.id, raw, up=25 * GB, down=0)
        GLOBAL_SERVER_DATA['inbounds'] = [_cached_inbound(self.server.id, [row])]
        snapshot_delta.sync(GLOBAL_SERVER_DATA, force=True)
        revision_before = snapshot_delta.current_revision(GLOBAL_SERVER_DATA)

        refresh_jobs._recompute_cached_client(row)
        self.assertEqual(row['remaining_bytes'], 0)
        self.assertEqual(row['volume_status'], 'suspended')

        with mock.patch.object(refresh_jobs, 'enqueue_refresh_job') as repair:
            resp = self._renew(mode='custom', days=30, volume=10, free=True)
        payload = resp.get_json()
        self.assertEqual(resp.status_code, 200, payload)

        # 1. The mutation response is authoritative: the panel was read back.
        self.assertTrue(payload['success'], payload)
        self.assertTrue(payload['verify']['ok'], payload['verify'])
        self.assertEqual(payload['verify']['observed']['totalGB'], 35 * GB)

        # 1b. Phase 2: the response carries the canonical state and revision, so the
        # browser can patch its card and search index without waiting for a poll.
        self.assertTrue(payload['mutation']['verified'], payload['mutation'])
        self.assertEqual(payload['mutation']['operation'], 'renew')
        self.assertGreaterEqual(payload['mutation']['snapshot_revision'], 1,
                                'the browser needs the snapshot revision as its cursor')
        state = payload['client_state']
        self.assertIsNotNone(state, payload)
        self.assertEqual(state['email'], 'bob')
        self.assertEqual(state['uuid'], 'uuid-bob-1')
        self.assertEqual(state['total_bytes'], 35 * GB)
        self.assertEqual(state['used_up'], 25 * GB)
        self.assertEqual(state['remaining_bytes'], 10 * GB)
        self.assertTrue(state['enable'])
        self.assertEqual(state['inbound_id'], 1)
        self.assertIsNotNone(state['service_state'])

        # 2. The shared cache holds the new state immediately.
        cached = GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]
        self.assertEqual(cached['totalGB'], 35 * GB)
        self.assertTrue(cached['raw_client']['enable'])
        self.assertEqual(cached['remaining_bytes'], 10 * GB)
        self.assertNotEqual(cached['volume_status'], 'suspended')

        # 3/4/5. The delta that the dashboard and the search index consume carries it.
        delta = self.client.get(f'/api/refresh?since={revision_before}').get_json()
        self.assertEqual(delta['sync']['mode'], 'delta', delta.get('sync'))
        renewed = next(c for ib in delta['inbounds'] for c in ib.get('clients', [])
                       if c.get('email') == 'bob')
        self.assertEqual(renewed['totalGB'], 35 * GB)
        self.assertTrue(renewed['raw_client']['enable'])
        self.assertNotEqual(renewed['volume_status'], 'suspended')

        # 6. The write-through hit, so nothing waited on a repair fetch.
        repair.assert_not_called()

        # 7. A page reload (a full read) sees the same state.
        full = self.client.get('/api/refresh').get_json()
        reloaded = next(c for ib in full['inbounds'] for c in ib.get('clients', [])
                        if c.get('email') == 'bob')
        self.assertEqual(reloaded['totalGB'], 35 * GB)
        self.assertNotEqual(reloaded['volume_status'], 'suspended')

    def test_a_cold_cache_renew_still_returns_the_new_state_and_queues_a_repair(self):
        """Phase 4, worst case: nothing cached at all.

        The panel read-back still travels with the response, so the card updates
        immediately, while a targeted repair is queued for consistency.
        """
        from panel.services.client_state import normalize_client_state  # noqa: F401

        past = int(time.time() * 1000) - DAY_MS
        panel_client = _raw_client(expiry=past, total=25 * GB, enable=False)
        GLOBAL_SERVER_DATA['inbounds'] = []  # cold cache: no row to patch

        def with_stats(raw):
            inbound = _panel_inbounds(raw, self.server.id)[0]
            inbound['clientStats'] = [{'email': raw['email'], 'up': 25 * GB, 'down': 0}]
            return [inbound]

        def cold_fetch(*_args, **_kwargs):
            if not self.v3_update.call_args:
                return with_stats(panel_client), None, '3x-ui'
            sent = dict(self.v3_update.call_args[0][3])
            sent['enable'] = True
            return with_stats(sent), None, '3x-ui'

        with mock.patch.object(app_module, 'fetch_inbounds', side_effect=cold_fetch), \
                mock.patch.object(refresh_jobs, 'enqueue_refresh_job') as repair:
            resp = self._renew(mode='custom', days=30, volume=10, free=True)
        payload = resp.get_json()
        self.assertEqual(resp.status_code, 200, payload)
        self.assertTrue(payload['success'], payload)

        # User-visible layer: the response carries the verified canonical state even
        # though this worker had no cached row to patch.
        self.assertEqual(payload['mutation']['changed'], False, payload['mutation'])
        self.assertTrue(payload['mutation']['verified'], payload['mutation'])
        state = payload['client_state']
        self.assertIsNotNone(state, payload)
        self.assertEqual(state['total_bytes'], 35 * GB)
        self.assertEqual(state['remaining_bytes'], 10 * GB)
        self.assertTrue(state['enable'])

        # Consistency layer: a targeted repair for that server only.
        repair.assert_called_once_with(mode='full', server_id=self.server.id, force=True)

    def test_completed_renew_operation_replays_without_second_panel_write(self):
        future = int(time.time() * 1000) + DAY_MS
        self._seed_cache(_raw_client(expiry=future, total=5 * GB, enable=True))
        request_payload = {
            'mode': 'custom', 'days': 30, 'volume': 10, 'free': True,
            'operation_id': 'renew-replay-once',
        }
        first = self._renew(**request_payload)
        second = self._renew(**request_payload)

        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertTrue(second.get_json()['idempotent_replay'])
        self.assertEqual(self.v3_update.call_count, 1)

    def test_not_started_client_stays_pending(self):
        raw = _raw_client(expiry=-5 * DAY_MS, total=0, enable=True)
        self._seed_cache(raw)

        resp = self._renew(mode='custom', days=30, volume=0, free=True)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()['success'])
        sent = self.v3_update.call_args[0][3]
        self.assertEqual(sent['expiryTime'], -35 * DAY_MS)

    def test_fractional_days_and_volume_are_preserved(self):
        future = int(time.time() * 1000) + 2 * DAY_MS
        raw = _raw_client(email='fractional', expiry=future, total=5 * GB, enable=True)
        self._seed_cache(raw)

        resp = self._renew(email='fractional', mode='custom', days=0.5,
                           volume=0.5, free=True)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()['success'])

        sent = self.v3_update.call_args[0][3]
        self.assertEqual(sent['expiryTime'], future + (DAY_MS // 2))
        self.assertEqual(sent['totalGB'], 5 * GB + (GB // 2))

        transaction = Transaction.query.filter_by(
            client_email='fractional', type='renew'
        ).order_by(Transaction.id.desc()).first()
        self.assertIsNotNone(transaction)
        self.assertEqual(transaction.days, 0.5)
        self.assertEqual(transaction.volume_gb, 0.5)

    def test_fractional_units_are_included_in_minimum_price(self):
        db.session.merge(SystemConfig(key='cost_per_gb', value='1000'))
        db.session.merge(SystemConfig(key='cost_per_day', value='2000'))
        db.session.commit()

        with mock.patch.object(packages_module, '_get_applicable_price_tier',
                               return_value=None):
            price, _cpg, _cpd, _tier = packages_module._calculate_minimum_price(
                0.5, 0.5
            )

        self.assertEqual(price, 1500)

    def test_inline_verify_reasserts_enable_until_panel_confirms(self):
        future = int(time.time() * 1000) + 5 * DAY_MS
        raw = _raw_client(expiry=future, total=5 * GB, enable=False)
        self._seed_cache(raw)

        still_disabled = dict(raw)
        still_disabled['expiryTime'] = future + 30 * DAY_MS
        still_disabled['totalGB'] = 15 * GB
        reenabled = dict(still_disabled)
        reenabled['enable'] = True

        fetch = mock.Mock(side_effect=[
            (_panel_inbounds(still_disabled, self.server.id), None, '3x-ui'),
            (_panel_inbounds(reenabled, self.server.id), None, '3x-ui'),
        ])
        with mock.patch.object(app_module, 'fetch_inbounds', fetch):
            resp = self._renew(mode='custom', days=30, volume=10, free=True,
                               verify_inline=True)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        payload = resp.get_json()
        self.assertTrue(payload['success'], payload)

        # Explicit enable once immediately and once more after disabled read-back.
        self.assertEqual(self.v3_update.call_count, 1)
        self.assertEqual(self.v3_enable.call_count, 2,
                         'verify=%r' % (payload.get('verify'),))
        sent = self.v3_enable.call_args[0][3]
        self.assertTrue(sent['enable'])
        verify = payload.get('verify') or {}
        self.assertTrue(verify.get('re_enabled'))
        self.assertTrue(verify.get('ok'))
        self.assertTrue((verify.get('observed') or {}).get('enable'))

    def test_enable_timeout_does_not_skip_reset_or_finalization(self):
        future = int(time.time() * 1000) + 5 * DAY_MS
        self._seed_cache(_raw_client(expiry=future, total=5 * GB, enable=False))
        calls = []

        def reset(*args):
            calls.append('reset')
            return True, {}, None

        def enable(*args, **kwargs):
            calls.append('enable')
            return False, None, 'Read timed out'

        self.v3_enable.side_effect = enable
        with mock.patch.object(app_module, 'v3_reset_client', side_effect=reset):
            response = self._renew(mode='custom', days=30, volume=10, free=True, reset_traffic=True)

        self.assertEqual(calls[:2], ['reset', 'enable'])
        payload = response.get_json()
        self.assertTrue(payload['config_applied'], payload)
        self.assertTrue(payload['business_finalized'], payload)
        self.assertEqual(self.v3_update.call_count, 1)

    def test_an_applied_renewal_with_a_disabled_client_is_pending_not_a_failure(self):
        """The panel accepted the config, the client is still disabled: PENDING.

        This used to be reported as a 409 "not verified" with no transaction at all,
        which is the production bug the operator hit: the panel showed the new expiry
        and volume while EVE said the renewal was unconfirmed, so nobody knew whether
        to charge, to message the customer, or to renew again.
        """
        future = int(time.time() * 1000) + 5 * DAY_MS
        raw = _raw_client(expiry=future, total=5 * GB, enable=False)
        self._seed_cache(raw)

        still_disabled = dict(raw)
        still_disabled['expiryTime'] = future + 30 * DAY_MS
        still_disabled['totalGB'] = 15 * GB
        with mock.patch.object(
            app_module, 'fetch_inbounds',
            return_value=(_panel_inbounds(still_disabled, self.server.id), None, '3x-ui'),
        ):
            resp = self._renew(mode='custom', days=30, volume=10, free=True)

        payload = resp.get_json()
        self.assertTrue(payload['success'], payload)
        self.assertEqual(payload['final_state'], 'CONFIG_APPLIED_ACTIVATION_PENDING')
        self.assertEqual(payload['message_key'], 'renew_activation_pending')
        self.assertTrue(payload['config_applied'])
        self.assertFalse(payload['activation_config_converged'])
        self.assertFalse(payload['verify']['observed']['enable'])
        # The financial and factual side IS recorded: the panel holds the new
        # expiry/quota, so the renewal happened.
        self.assertTrue(payload['business_finalized'])
        self.assertEqual(Transaction.query.filter_by(client_email='bob').count(), 1)
        self.assertEqual(ClientOperation.query.filter_by(
            client_email='bob', state='activation_pending').count(), 1)
        # ...but the customer is NOT told the account is ready while it is not.
        self.assertTrue(payload['whatsapp']['withheld_until_active'])
        self.assertEqual(
            resp.headers.get('X-Eve-Status'), None,
            'an applied-but-pending renewal must not be a business error')

    def test_recheck_reports_each_partially_applied_field(self):
        expected_expiry = int(time.time() * 1000) + 30 * DAY_MS
        expected_total = 15 * GB
        observed = _raw_client(
            expiry=expected_expiry, total=5 * GB, enable=False,
        )
        completed = {
            'state': 'pending',
            'verify': {'expected': {
                'expiryTime': expected_expiry,
                'totalGB': expected_total,
                'enable': True,
            }},
        }
        with (
            mock.patch.object(
                app_module, 'fetch_inbounds',
                return_value=(_panel_inbounds(observed, self.server.id), None, '3x-ui'),
            ),
            mock.patch.object(clients_module, '_load_renew_result', return_value=completed),
        ):
            resp = self.client.post(
                f'/api/client/{self.server.id}/1/bob/renew/verify',
                json={'awaiting_result': True},
            )

        self.assertEqual(resp.status_code, 200, resp.get_json())
        verify = resp.get_json()['verify']
        self.assertFalse(verify['ok'])
        self.assertEqual(verify['state'], 'partially_applied')
        self.assertTrue(verify['checks']['expiryTime']['matches'])
        self.assertFalse(verify['checks']['totalGB']['matches'])
        self.assertFalse(verify['checks']['enable']['matches'])
        self.assertEqual(verify['checks']['totalGB']['observed'], 5 * GB)

    def test_recheck_prefers_fresh_v3_client_over_stale_inbound_list(self):
        expected_expiry = int(time.time() * 1000) + 30 * DAY_MS
        expected_total = 15 * GB
        stale = _raw_client(expiry=DAY_MS, total=5 * GB, enable=True)
        fresh = _raw_client(
            expiry=expected_expiry, total=expected_total, enable=True,
        )
        completed = {'verify': {'expected': {
            'expiryTime': expected_expiry,
            'totalGB': expected_total,
            'enable': True,
        }}}
        with (
            mock.patch.object(
                app_module, 'fetch_inbounds',
                return_value=(_panel_inbounds(stale, self.server.id), None, '3x-ui'),
            ) as fetch,
            mock.patch.object(app_module, '_v3_get_client', return_value=fresh),
            mock.patch.object(clients_module, '_load_renew_result', return_value=completed),
        ):
            resp = self.client.post(
                f'/api/client/{self.server.id}/1/bob/renew/verify',
                json={'awaiting_result': True},
            )

        payload = resp.get_json()
        self.assertTrue(payload['verify']['ok'], payload)
        self.assertEqual(payload['verify']['observed']['expiryTime'], expected_expiry)
        self.assertTrue(fetch.call_args.kwargs['force_fresh'])

    def test_recheck_repairs_disabled_v3_client(self):
        expected_expiry = int(time.time() * 1000) + 30 * DAY_MS
        expected_total = 15 * GB
        disabled = _raw_client(
            expiry=expected_expiry, total=expected_total, enable=False,
        )
        enabled = dict(disabled, enable=True)
        completed = {'verify': {'expected': {
            'expiryTime': expected_expiry,
            'totalGB': expected_total,
            'enable': True,
        }}}
        with (
            # The repair is modelled as a real panel: the SECOND read shows the client
            # enabled in the inbound membership as well as in the client record. The
            # old fixture flipped only the client-level read, which is exactly the
            # collapse this change removes - a globally enabled client whose inbound
            # row is still disabled must NOT verify as an applied renewal.
            mock.patch.object(
                app_module, 'fetch_inbounds',
                side_effect=[
                    (_panel_inbounds(disabled, self.server.id), None, '3x-ui'),
                    (_panel_inbounds(enabled, self.server.id), None, '3x-ui'),
                ],
            ),
            mock.patch.object(
                app_module, '_v3_get_client', side_effect=[disabled, enabled],
            ),
            mock.patch.object(clients_module, '_load_renew_result', return_value=completed),
        ):
            resp = self.client.post(
                f'/api/client/{self.server.id}/1/bob/renew/verify',
                json={'awaiting_result': True},
            )

        payload = resp.get_json()
        self.assertTrue(payload['verify']['ok'], payload)
        self.assertTrue(payload['verify']['re_enabled'])
        self.assertTrue(self.v3_enable.call_args[0][3]['enable'])

    def test_recheck_without_saved_expectation_returns_observed_state(self):
        observed = _raw_client(expiry=7 * DAY_MS, total=3 * GB, enable=True)
        with (
            mock.patch.object(
                app_module, 'fetch_inbounds',
                return_value=(_panel_inbounds(observed, self.server.id), None, '3x-ui'),
            ),
            mock.patch.object(clients_module, '_load_renew_result', return_value=None),
        ):
            resp = self.client.post(
                f'/api/client/{self.server.id}/1/bob/renew/verify',
                json={'awaiting_result': True},
            )

        verify = resp.get_json()['verify']
        self.assertEqual(verify['error'], 'renew_result_unavailable')
        self.assertEqual(verify['state'], 'observed_without_expected')
        self.assertEqual(verify['observed']['totalGB'], 3 * GB)
        self.assertTrue(verify['observed']['enable'])

    def test_successful_recheck_repairs_shared_cache_and_stats(self):
        old = _raw_client(expiry=DAY_MS, total=5 * GB, enable=False)
        self._seed_cache(old)
        expected_expiry = int(time.time() * 1000) + 30 * DAY_MS
        expected_total = 15 * GB
        observed = _raw_client(
            expiry=expected_expiry, total=expected_total, enable=True,
        )
        GLOBAL_SERVER_DATA['servers_status'] = [{
            'server_id': self.server.id,
            'success': True,
            'stats': {},
        }]
        completed = {
            'state': 'complete',
            'verify': {'expected': {
                'expiryTime': expected_expiry,
                'totalGB': expected_total,
                'enable': True,
            }},
        }
        with (
            mock.patch.object(
                app_module, 'fetch_inbounds',
                return_value=(_panel_inbounds(observed, self.server.id), None, '3x-ui'),
            ),
            mock.patch.object(app_module, '_v3_get_client', return_value=observed),
            mock.patch.object(clients_module, '_load_renew_result', return_value=completed),
        ):
            resp = self.client.post(
                f'/api/client/{self.server.id}/1/bob/renew/verify',
                json={'awaiting_result': True},
            )

        payload = resp.get_json()
        self.assertTrue(payload['verify']['ok'], payload)
        self.assertTrue(payload['cache_sync'], payload)
        cached = GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]
        self.assertEqual(cached['expiryTimestamp'], expected_expiry)
        self.assertEqual(cached['totalGB'], expected_total)
        self.assertTrue(cached['enable'])
        server_stats = GLOBAL_SERVER_DATA['servers_status'][0]['stats']
        self.assertEqual(server_stats['active_clients'], 1)
        self.assertEqual(server_stats['inactive_clients'], 0)

    def test_dashboard_refresh_hydrates_shared_snapshot_before_read(self):
        GLOBAL_SERVER_DATA['inbounds'] = [{
            'server_id': self.server.id, 'id': 1, 'clients': [], 'enable': True,
        }]
        GLOBAL_SERVER_DATA['servers_status'] = [{
            'server_id': self.server.id, 'success': True, 'stats': {},
        }]
        GLOBAL_SERVER_DATA['last_update'] = '2026-08-30T00:00:00'
        with mock.patch.object(app_module, 'load_snapshot_from_redis', return_value=False) as load:
            resp = self.client.get('/api/refresh?mode=cache&enqueue=0')

        self.assertEqual(resp.status_code, 200, resp.get_json())
        load.assert_called_once_with()

    def test_legacy_panel_update_carries_enable(self):
        # A genuinely legacy panel: the capability planner answers LEGACY_INBOUND (the
        # same answer a v3.0.x panel gets), so the mutation must use updateClient.
        self.capabilities_override = (
            panel_capabilities.PanelClientCapabilities(
                client_api_family=panel_capabilities.CLIENT_API_LEGACY,
                version='3.0.0', version_family=(3, 0), profile='baseline_v3',
                probe_state=panel_capabilities.PROBE_ROUTE_MISSING,
                evidence={'fixture': 'legacy panel (v3.0 semantics)'}),
            None)

        future = int(time.time() * 1000) + 5 * DAY_MS
        raw = _raw_client(expiry=future, total=5 * GB, enable=False)
        self._seed_cache(raw)

        resp_ok = mock.Mock(status_code=200)
        resp_ok.json.return_value = {'success': True}
        self.session_obj.post.return_value = resp_ok

        observed = dict(raw)
        observed['expiryTime'] = future + 30 * DAY_MS
        observed['totalGB'] = 15 * GB
        observed['enable'] = True
        fetch = mock.Mock(return_value=(
            _panel_inbounds(observed, self.server.id), None, '3x-ui'))
        with mock.patch.object(app_module, 'fetch_inbounds', fetch):
            resp = self._renew(mode='custom', days=30, volume=10, free=True)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()['success'])

        # The legacy updateClient POST carries settings with enable=True.
        posted = None
        for call in self.session_obj.post.call_args_list:
            body = call[1].get('json') or {}
            settings = body.get('settings')
            if settings:
                posted = json.loads(settings)['clients'][0]
                break
        self.assertIsNotNone(posted, 'no updateClient POST observed')
        self.assertTrue(posted['enable'])
        self.assertEqual(posted['expiryTime'], future + 30 * DAY_MS)


class RedisSnapshotRevisionTests(unittest.TestCase):
    def test_cache_patch_bumps_revision_even_when_local_row_is_missing(self):
        with (
            mock.patch.object(refresh_jobs, 'bump_server_revision') as bump,
            mock.patch.object(refresh_jobs, 'get_server_revision', return_value=4),
            mock.patch.object(refresh_jobs, 'enqueue_refresh_job') as repair,
            mock.patch.object(refresh_jobs, 'serialized_server_snapshot_write') as serialized,
            mock.patch.object(app_module, '_get_dashboard_status_thresholds', return_value={}),
            mock.patch.object(app_module, '_get_panel_ui_lang', return_value='en'),
        ):
            serialized.return_value = redis_cache.contextmanager(lambda: (yield))()
            with app_module.app.app_context():
                changed = refresh_jobs.patch_cached_client(77, 'missing@example', enable=True,
                                                           client_uuid='uuid-9')

        self.assertFalse(changed)
        bump.assert_called_once_with(77)
        repair.assert_called_once_with(mode='full', server_id=77, force=True)

    def test_a_write_through_miss_is_reported_and_requests_a_targeted_repair(self):
        """The panel write is authoritative; a cache miss must converge, not stall."""
        _revisions = iter([4])
        with (
            mock.patch.object(refresh_jobs, 'bump_server_revision', return_value=5),
            # 4 before the bump, then 5 afterwards (extra calls keep returning 5).
            mock.patch.object(refresh_jobs, 'get_server_revision',
                              side_effect=lambda *_: next(_revisions, 5)),
            mock.patch.object(refresh_jobs, 'enqueue_refresh_job') as repair,
            mock.patch.object(refresh_jobs, 'serialized_server_snapshot_write') as serialized,
            mock.patch.object(app_module, '_get_dashboard_status_thresholds', return_value={}),
            mock.patch.object(app_module, '_get_panel_ui_lang', return_value='en'),
        ):
            serialized.return_value = redis_cache.contextmanager(lambda: (yield))()
            with app_module.app.app_context():
                with self.assertLogs('eve.cache', level='INFO') as logs:
                    changed = refresh_jobs.patch_cached_client(
                        77, 'ended@example', client_uuid='uuid-9', total_gb_bytes=35 * 1024 ** 3)

        self.assertFalse(changed)
        repair.assert_called_once_with(mode='full', server_id=77, force=True)
        patch_lines = [line for line in logs.output if 'cache_patch=' in line]
        self.assertTrue(patch_lines, logs.output)
        self.assertIn('cache_patch=miss', patch_lines[0])
        self.assertIn('server_id=77', patch_lines[0])
        self.assertIn('email=ended@example', patch_lines[0])
        self.assertIn('client_uuid=uuid-9', patch_lines[0])
        self.assertIn('old_revision=4', patch_lines[0])
        self.assertIn('new_revision=5', patch_lines[0])
        # Never a credential, token or cookie, even on the reporting path.
        for line in logs.output:
            self.assertNotIn('token', line.lower())
            self.assertNotIn('password', line.lower())

    def test_a_write_through_miss_still_returns_the_verified_state(self):
        """Phase 4: the two layers. The caller can update the UI from the result, and
        the snapshot is repaired in the background for everything else."""
        from panel.services.client_state import normalize_client_state

        verified = normalize_client_state(
            raw={'id': 'uuid-bob-1', 'email': 'bob', 'enable': True, 'totalGB': 35 * GB,
                 'expiryTime': 1_800_000_000_000},
            used_up=25 * GB, used_down=0, inbound_id=1, service_state='active')

        _revisions = iter([])
        with (
            mock.patch.object(refresh_jobs, 'bump_server_revision', return_value=5),
            mock.patch.object(refresh_jobs, 'get_server_revision',
                              side_effect=lambda *_: next(_revisions, 5)),
            mock.patch.object(refresh_jobs, 'enqueue_refresh_job') as repair,
            mock.patch.object(refresh_jobs, 'serialized_server_snapshot_write') as serialized,
            mock.patch.object(app_module, '_get_dashboard_status_thresholds', return_value={}),
            mock.patch.object(app_module, '_get_panel_ui_lang', return_value='en'),
        ):
            serialized.return_value = redis_cache.contextmanager(lambda: (yield))()
            with app_module.app.app_context():
                result = refresh_jobs.patch_cached_client(
                    77, 'bob', operation='renew', verified_state=verified, inbound_id=1)

        self.assertFalse(bool(result), 'the cache missed')
        repair.assert_called_once_with(mode='full', server_id=77, force=True)
        payload = result.to_payload()
        self.assertFalse(payload['changed'])
        self.assertTrue(payload['verified'])
        self.assertEqual(payload['operation'], 'renew')
        self.assertEqual(payload['client_state']['total_bytes'], 35 * GB)
        self.assertEqual(payload['client_state']['remaining_bytes'], 10 * GB)
        self.assertTrue(payload['client_state']['enable'])

    def test_cache_patch_enters_serialized_server_write_cycle(self):
        original = dict(redis_cache.GLOBAL_SERVER_DATA)
        latest = {
            'server_id': 7,
            'id': 1,
            'clients': [{
                'email': 'alice', 'id': 'u1', 'up': 0, 'down': 0,
                'raw_client': {'email': 'alice', 'id': 'u1', 'enable': False},
            }],
        }

        class LatestSnapshotContext:
            def __enter__(self):
                redis_cache.GLOBAL_SERVER_DATA['inbounds'] = [latest]

            def __exit__(self, *_args):
                return False

        try:
            redis_cache.GLOBAL_SERVER_DATA.update({
                'inbounds': [], 'servers_status': [], 'stats': {}, 'last_update': None,
            })
            with (
                mock.patch.object(refresh_jobs, 'bump_server_revision'),
                mock.patch.object(refresh_jobs, 'get_server_revision', return_value=0),
                mock.patch.object(refresh_jobs, 'enqueue_refresh_job') as repair,
                mock.patch.object(refresh_jobs, 'serialized_server_snapshot_write',
                                  return_value=LatestSnapshotContext()) as serialized,
                mock.patch.object(refresh_jobs, 'publish_snapshot_to_redis', return_value=True),
                mock.patch.object(app_module, '_get_dashboard_status_thresholds', return_value={}),
                mock.patch.object(app_module, '_get_panel_ui_lang', return_value='en'),
            ):
                with app_module.app.app_context():
                    changed = refresh_jobs.patch_cached_client(7, 'alice', enable=True)
        finally:
            redis_cache.GLOBAL_SERVER_DATA.clear()
            redis_cache.GLOBAL_SERVER_DATA.update(original)

        self.assertTrue(changed)
        serialized.assert_called_once_with(7)
        self.assertTrue(latest['clients'][0]['raw_client']['enable'])
        # A hit needs no repair fetch: the browser gets the new revision immediately.
        repair.assert_not_called()

    def test_publish_discards_refresh_result_when_server_revision_changed(self):
        client = mock.Mock()
        pipe = mock.Mock()
        client.pipeline.return_value = pipe
        # The refresh started at revision 4, but a renew bumped it to 5.
        pipe.get.side_effect = lambda key: (
            b'5' if key.endswith(':7') else None
        )
        original = dict(redis_cache.GLOBAL_SERVER_DATA)
        redis_cache.GLOBAL_SERVER_DATA.update({
            'inbounds': [{'server_id': 7, 'id': 1, 'clients': []}],
            'servers_status': [{'server_id': 7, 'success': True, 'stats': {}}],
            'stats': {},
            'last_update': 'now',
        })
        try:
            with mock.patch.object(redis_cache, 'get_redis', return_value=client):
                published = redis_cache.publish_snapshot_to_redis(
                    [7], expected_server_revisions={7: 4},
                )
        finally:
            redis_cache.GLOBAL_SERVER_DATA.clear()
            redis_cache.GLOBAL_SERVER_DATA.update(original)

        self.assertFalse(published)
        pipe.unwatch.assert_called_once_with()
        pipe.execute.assert_not_called()


if __name__ == '__main__':
    unittest.main()
