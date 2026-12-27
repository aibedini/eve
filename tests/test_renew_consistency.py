"""Renewal consistency end to end: baseline, panel write, read-back, cache, fence.

A renewal is a read-modify-write against a remote panel whose state Eve keeps in a
shared in-memory snapshot:

    baseline -> new cap/expiry -> panel write -> read-back -> write-through -> fence

Every step can answer with a DIFFERENT value, and each mismatch has been a real bug
in this area, so each scenario below pins the number, not just "it did not raise":

* a cached row older than ``EVE_RENEW_BASELINE_MAX_AGE_SECONDS`` used as the
  baseline is a WRONG baseline, not a slow one: the panel is told a smaller
  ``up``/``down`` than it holds (free traffic for the customer) and the operator's
  message quotes a remaining volume the account never had;
* a read-back that loses to the cached row makes the response and the dashboard
  report pre-mutation telemetry right after a renewal;
* a background read whose aggregate inbound list predates (or lags) the write
  republishes the old counters, so the renewal looks like it undid itself, and the
  aggregate view and the client-level view of the same panel disagree.

The renew route and the single-server read path are the real ones; only the 3x-ui
adapter calls are stubbed. No network and no Redis: the in-process fence fallback is
part of the contract on a single-process install.

Run it with:

    $env:EVE_SKIP_IMPORT_MIGRATIONS='1'; .\.venv\Scripts\python.exe -m unittest tests.test_renew_consistency -v
"""
import copy
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest import mock

_DB_FILE = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB_FILE.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _DB_FILE.name.replace(os.sep, '/'))
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'

import app as app_module  # noqa: E402
from app import (  # noqa: E402
    Admin,
    ClientOperation,
    ClientOwnership,
    GLOBAL_SERVER_DATA,
    Package,
    Server,
    Transaction,
    app,
    db,
)
from panel.core import client_events, refresh_policy, snapshot_delta  # noqa: E402
from panel.core.redis_client import GLOBAL_REFRESH_LOCK  # noqa: E402
from panel.adapters import xui as xui_adapter  # noqa: E402
from panel.jobs import refresh as refresh_jobs  # noqa: E402
from panel.models import RenewalEvent  # noqa: E402
from panel.routes import clients as clients_module  # noqa: E402
from panel.services import client_mutation_queue as queue_service  # noqa: E402
from panel.services import panel_capabilities  # noqa: E402
from panel.services import renew_finalization  # noqa: E402
from panel.services import subscription as subscription_service  # noqa: E402

GB = 1024 ** 3
INBOUND_ID = 1
EMAIL = 'bob'


def _gb(value):
    """Bytes as GB. Only used where a float comparison is the honest one."""
    return int(value) / float(GB)


def _gb_bytes(value):
    """Whole bytes for a GB figure a test names declaratively (2.71 GB)."""
    return int(float(value) * GB)


def _raw_client(email=EMAIL, *, cap, up=0, down=0, expiry=0, enable=True, uuid=None):
    """One X-UI client object, in the shape the panel and the cache both use."""
    return {
        'id': uuid or ('uuid-' + email), 'email': email, 'subId': 'sub-' + email,
        'comment': '', 'enable': enable, 'expiryTime': expiry, 'totalGB': cap,
        'limitIp': 0, 'flow': '', 'tgId': '', 'reset': 0, 'up': up, 'down': down,
    }


class PanelState:
    """The panel's own truth for one client, plus the two views a read can get.

    ``aggregate_inbounds()`` is the inbound list; the panel's traffic counters reach
    Eve through its ``clientStats``, which is why the aggregate list is the view that
    can lag a write. ``direct_client()`` is the v3 client-level read, which reflects
    a write immediately. Keeping the two views apart is the point: the route reads
    both and they may disagree for a poll.
    """

    def __init__(self, server_id, email=EMAIL, *, cap=0, up=0, down=0, expiry=0,
                 enable=True):
        self.server_id = server_id
        self.email = email
        self.cap = cap
        self.up = up
        self.down = down
        self.expiry = expiry
        self.enable = enable
        #: The client dict of the last write. A panel applies a write to its client
        #: record immediately; a view that has not caught up keeps the old config.
        self.applied = None
        self.lag_config = False
        #: The client-level read, or None when that endpoint is unavailable.
        self.direct = None

    def _config(self, key, fallback):
        """One configuration field, from the applied write unless this view lags."""
        if self.applied and not self.lag_config and key in self.applied:
            return self.applied[key]
        return fallback

    def aggregate_inbounds(self, *, cap=None, up=None, down=None):
        """The inbound list a read returns. Overrides model a partly caught-up view."""
        client = _raw_client(
            self.email,
            cap=self._config('totalGB', self.cap) if cap is None else cap,
            expiry=self._config('expiryTime', self.expiry),
            enable=bool(self._config('enable', self.enable)),
            up=self.up if up is None else up,
            down=self.down if down is None else down,
        )
        return [{
            'id': INBOUND_ID, 'server_id': self.server_id, 'remark': 'in',
            'protocol': 'vless', 'enable': True,
            'settings': json.dumps({'clients': [client]}),
            'clientStats': [{
                'email': self.email,
                'up': self.up if up is None else up,
                'down': self.down if down is None else down,
            }],
        }]

    def direct_client(self):
        """The client-level read, or None. Fresh by construction when a test sets it."""
        return copy.deepcopy(self.direct) if isinstance(self.direct, dict) else None


class RenewConsistencyTests(unittest.TestCase):
    """One panel, one account, the real renew route and the real read path."""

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
        client_events.reset()
        snapshot_delta.reset_state()
        refresh_policy.reset_state()
        refresh_jobs.REFRESH_BACKOFF.clear()
        Transaction.query.delete()
        ClientOperation.query.delete()
        ClientOwnership.query.delete()
        Package.query.delete()
        Server.query.delete()
        Admin.query.delete()
        db.session.commit()

        self.admin = Admin(username='consistency', password_hash='x',
                           role='superadmin', is_superadmin=True)
        self.server = Server(name='panel-consistency',
                             host='https://panel.example:8443/base',
                             username='u', password='p', sub_path='/sub/',
                             panel_type='auto', enabled=True)
        db.session.add_all([self.admin, self.server])
        db.session.commit()

        self.http = app.test_client()
        with self.http.session_transaction() as sess:
            sess['admin_id'] = self.admin.id
            sess['admin_username'] = self.admin.username
            sess['role'] = self.admin.role
            sess['is_superadmin'] = True

        self._saved_snapshot = {key: value for key, value in GLOBAL_SERVER_DATA.items()}
        GLOBAL_SERVER_DATA.clear()
        GLOBAL_SERVER_DATA.update({'inbounds': [], 'stats': {}, 'servers_status': [],
                                   'last_update': None})

        self.panel = PanelState(self.server.id)
        #: Tracked notification hooks, so a test can assert that a customer message was
        #: WITHHELD while activation had not converged.
        self.sms_fire = mock.Mock()
        self.stale_sms_cancel = mock.Mock()
        #: Optional overrides for the capability answer and the panel's nodePending
        #: flag, so a test can model an older v3 panel or a node that is still syncing.
        self.capabilities_override = None
        self.node_pending = False
        #: A v3 panel may convert a delayed-start expiry (negative = "N days after the
        #: first connection") into an absolute deadline when it applies the write. That
        #: is a REAL panel behaviour, and comparing the two forms numerically is what
        #: reported a correctly applied renewal as an expiry mismatch.
        self.convert_pending_expiry = False
        #: Membership modelling for the multi-inbound divergence tests: the panel's own
        #: inboundIds, plus a per-inbound enable flag for the extra inbounds.
        self.membership_ids = [INBOUND_ID]
        self.membership_enable = {}
        #: Answers the background read path gets, in order. A test that models a read
        #: which STARTED before the mutation parks the pre-mutation list here.
        self.background_answers = []
        self.route_fetch_modes = []
        self.session_obj = mock.Mock()
        self.v3_update = mock.Mock(side_effect=self._panel_write)

        self.route_fetch = mock.Mock(side_effect=self._route_fetch)
        self.background_fetch = mock.Mock(side_effect=self._background_fetch)
        self._patches = [
            # -- the renew route's adapter calls ------------------------------
            mock.patch.object(app_module, 'get_xui_session',
                              return_value=(self.session_obj, None)),
            mock.patch.object(app_module, 'server_is_v3', return_value=True),
            # The renewal path asks the capability planner which API family this
            # panel is, instead of a boolean. This fixture models a v3.8 panel: the
            # first-class family with bulkEnable and nodePending available.
            mock.patch.object(panel_capabilities, 'capabilities_for',
                              side_effect=self._capabilities),
            mock.patch.object(app_module, 'v3_update_client', self.v3_update),
            mock.patch.object(xui_adapter, 'v3_update_client_result',
                              side_effect=self._panel_write_result),
            mock.patch.object(app_module, 'v3_enable_client',
                              return_value=(True, {}, None)),
            mock.patch.object(app_module, 'v3_reset_client',
                              return_value=(True, {}, None)),
            mock.patch.object(app_module, '_v3_get_client',
                              side_effect=lambda *_a, **_k: self.panel.direct_client()),
            # The layered verification reads the client record (with its membership
            # list) and the traffic row separately. This panel exposes the client
            # record and has no traffic endpoint, which is a real v3 shape.
            mock.patch.object(xui_adapter, 'v3_get_client_details',
                              side_effect=self._client_details),
            mock.patch.object(xui_adapter, 'v3_client_traffic',
                              return_value={'available': False,
                                            'reason': 'not modelled by this fixture'}),
            mock.patch.object(app_module, 'fetch_inbounds', self.route_fetch),
            mock.patch.object(app_module, '_fire_automation_sms', self.sms_fire),
            mock.patch.object(app_module, '_fire_cancel_stale_account_sms',
                              self.stale_sms_cancel),
            mock.patch.object(app_module, '_notify_customer_telegram'),
            mock.patch.object(clients_module, '_fire_renew_whatsapp'),
            mock.patch.object(clients_module, '_fire_renew_postcheck'),
            # -- the single-server read path's adapter calls ------------------
            mock.patch.object(refresh_jobs, 'get_xui_session',
                              return_value=(self.session_obj, None)),
            mock.patch.object(refresh_jobs, 'fetch_inbounds', self.background_fetch),
            mock.patch.object(refresh_jobs, 'fetch_onlines', return_value=({}, None)),
            mock.patch.object(refresh_jobs, 'fetch_server_status',
                              return_value=({}, None, None)),
            mock.patch.object(refresh_jobs, 'resolve_server_compatibility'),
            mock.patch.object(refresh_jobs, 'fetch_subscription_profile_metadata'),
            mock.patch.object(refresh_jobs, 'persist_detected_panel_type',
                              return_value=False),
            # Pre-warming public subscription responses is a side effect of a read,
            # not the guard under test; it would otherwise try to reach a panel.
            mock.patch.object(subscription_service, 'warm_subscription_cache',
                              return_value=0),
            mock.patch('time.sleep'),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(self._restore)

    def _restore(self):
        for patch in reversed(self._patches):
            patch.stop()
        GLOBAL_SERVER_DATA.clear()
        GLOBAL_SERVER_DATA.update(self._saved_snapshot)
        refresh_policy.reset_state()
        db.session.rollback()
        db.session.remove()

    # -- the stubbed panel ----------------------------------------------------

    def _panel_write(self, _server, _session, _email, client):
        """The v3 update by email: the panel applied the config it was sent."""
        written = copy.deepcopy(client)
        if self.convert_pending_expiry and int(written.get('expiryTime') or 0) < 0:
            # The panel turned "31 days after first use" into a real deadline, anchored
            # on the moment it applied the write.
            written['expiryTime'] = (int(time.time() * 1000)
                                     + abs(int(written['expiryTime'])))
        self.panel.applied = written
        return True, {}, None

    def _capabilities(self, *_args, **_kwargs):
        """This fixture's panel: v3.8, first-class, bulkEnable + nodePending available."""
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

    def _panel_write_result(self, _server, _session, email, client, **_kwargs):
        """The structured result the route now consumes (nodePending included).

        The legacy mock is invoked first so the existing call assertions
        (``self.v3_update.call_args`` / ``call_count``) keep recording the write.
        """
        self.v3_update(_server, _session, email, client)
        return xui_adapter.PanelMutationResult(
            transport_ok=True, panel_success=True,
            node_pending=bool(self.node_pending))

    def _client_details(self, _server, _session, email, *_args, **_kwargs):
        """GET /clients/get/{email}: the client record plus its membership list.

        When a test does not set ``panel.direct`` explicitly, the client-level read is
        modelled as reflecting the applied write - which is what a real v3 panel does,
        and what makes this view the fresh one in the divergence tests.
        """
        client = self.panel.direct_client()
        if client is None:
            aggregate = self.panel.aggregate_inbounds()
            parsed = json.loads(aggregate[0]['settings'])
            client = parsed['clients'][0]
        return {'ok': True, 'client': client, 'inbound_ids': list(self.membership_ids),
                'raw': {'client': client, 'inboundIds': list(self.membership_ids)},
                'error': None}

    def _route_fetch(self, *_args, **_kwargs):
        """What the route's fetch_inbounds returns: the aggregate inbound list."""
        self.route_fetch_modes.append(bool(_kwargs.get('force_fresh')))
        inbounds = copy.deepcopy(self.panel.aggregate_inbounds())
        for inbound_id in self.membership_ids:
            if inbound_id == INBOUND_ID:
                continue
            enabled = bool(self.membership_enable.get(inbound_id, True))
            extra = copy.deepcopy(self.panel.aggregate_inbounds())[0]
            extra['id'] = inbound_id
            settings = json.loads(extra['settings'])
            for client in settings['clients']:
                client['enable'] = enabled
            extra['settings'] = json.dumps(settings)
            inbounds.append(extra)
        return inbounds, None, '3x-ui'

    def _background_fetch(self, *_args, **_kwargs):
        """What the background read returns: a parked older list, else the live one."""
        if self.background_answers:
            answer = self.background_answers.pop(0)
        else:
            answer = self.panel.aggregate_inbounds()
        return copy.deepcopy(answer), None, '3x-ui'

    # -- helpers --------------------------------------------------------------

    def _seed_cache(self, *, cap, up=0, down=0, expiry=0, enable=True,
                    age_seconds=None):
        """Seed the shared snapshot's single row for EMAIL; returns (row, revision).

        ``age_seconds`` writes the row's own per-layer telemetry stamp, which is what
        the renewal's baseline gate reads; None leaves it unstamped so the snapshot's
        ``last_update`` (fresh here) is the bound.
        """
        raw = _raw_client(EMAIL, cap=cap, expiry=expiry, enable=enable)
        row = {
            'server_id': self.server.id, 'inbound_id': INBOUND_ID, 'email': EMAIL,
            'id': raw['id'], 'up': up, 'down': down,
            'up_formatted': app_module.format_bytes(up),
            'down_formatted': app_module.format_bytes(down),
            'raw_client': copy.deepcopy(raw),
        }
        if age_seconds is not None:
            row['telemetry_updated_at'] = (
                datetime.utcnow() - timedelta(seconds=age_seconds)).isoformat()
        GLOBAL_SERVER_DATA['inbounds'] = [{
            'server_id': self.server.id, 'id': INBOUND_ID, 'remark': 'in',
            'protocol': 'vless', 'enable': True, 'clients': [row],
            'client_count': 1, 'active_count': 1 if enable else 0,
        }]
        GLOBAL_SERVER_DATA['servers_status'] = [
            {'server_id': self.server.id, 'success': True, 'reachable': True,
             'stats': {}}]
        GLOBAL_SERVER_DATA['stats'] = {}
        GLOBAL_SERVER_DATA['last_update'] = datetime.utcnow().isoformat()
        refresh_jobs._recompute_cached_client(row)
        snapshot_delta.reset_state()
        return row, snapshot_delta.current_revision(GLOBAL_SERVER_DATA, force=True)

    def _cached_row(self):
        for inbound in GLOBAL_SERVER_DATA.get('inbounds') or []:
            for row in inbound.get('clients') or []:
                if (row.get('email') or '').lower() == EMAIL:
                    return row
        return None

    def _renew(self, **payload):
        """Drive the real renew route and return the body of a successful renewal."""
        body = {'mode': 'custom', 'days': 0, 'free': True}
        body.update(payload)
        response = self.http.post(
            '/api/client/%d/%d/%s/renew' % (self.server.id, INBOUND_ID, EMAIL),
            json=body)
        result = response.get_json()
        self.assertEqual(response.status_code, 200, result)
        self.assertTrue(result.get('success'), result)
        return result

    def _background_read(self):
        """Run the real single-server read path (what the scheduler polls with)."""
        return refresh_jobs._fetch_and_update_server_data_inner(self.server.id)

    def _fence(self, *, now=None):
        return refresh_policy.client_fences(self.server.id, now=now).get(EMAIL)

    def _client_state(self, payload):
        state = payload.get('client_state')
        self.assertIsNotNone(state, payload)
        return state

    def sms_fired(self):
        """Whether the customer renewal SMS was dispatched."""
        return bool(self.sms_fire.called)

    def test_subscription_warm_up_does_not_hold_the_snapshot_lock(self):
        """Every cache writer in the process waits on this lock; warm-up reads panels."""
        free, events = [], []
        own = threading.get_ident()

        def warm(server):
            if threading.get_ident() != own:
                return
            def probe():
                got = GLOBAL_REFRESH_LOCK.acquire(blocking=False)
                free.append(got)
                if got:
                    GLOBAL_REFRESH_LOCK.release()
            thread = threading.Thread(target=probe)
            thread.start()
            thread.join(5)
            committed = [ib for ib in GLOBAL_SERVER_DATA['inbounds']
                         if ib.get('server_id') == self.server.id]
            free.append(bool(committed))
            raise RuntimeError('a failing warm-up never breaks the read')

        GLOBAL_SERVER_DATA['inbounds'] = []
        subscription_service.warm_subscription_cache.side_effect = warm
        with mock.patch.object(refresh_policy, 'sync_event',
                               side_effect=lambda name, **kw: events.append((name, kw))):
            result = self._background_read()
        self.assertEqual(result['server_id'], self.server.id)
        self.assertEqual(free, [True, True], 'lock free, and the new block committed')
        stages = [kw for name, kw in events if name == 'sync.server.stages']
        self.assertIn('subscription_warm_ms', stages[0])

    def test_only_a_process_that_serves_requests_warms_subscriptions(self):
        warm = subscription_service.warm_subscription_cache
        # A refresh thread left by another module shares this mock: count only our read.
        own, seen = threading.get_ident(), []
        warm.side_effect = lambda server: seen.append(threading.get_ident())
        for role, calls in (('background', 0), ('combined', 1), ('web', 1)):
            seen.clear()
            with mock.patch.object(app_module, 'PROCESS_ROLE', role):
                self._background_read()
            self.assertEqual(seen.count(own), calls, role)

    # -- A. the stale cache must not be the baseline --------------------------

    def test_a_a_stale_cache_row_is_rejected_as_the_renewal_baseline(self):
        """Cache says 2.71 GB left, the panel says 0, the renewal grants 20 GB.

        Why: the new cap and the ledger's "previous" figures are derived from the
        pre-mutation traffic state, so taking it from a row that is older than
        ``EVE_RENEW_BASELINE_MAX_AGE_SECONDS`` tells the panel LESS usage than it
        holds (the customer quietly gains the difference on every renewal) and
        quotes a remaining volume the account never had. The age gate must send the
        route to the panel, and the panel's numbers must survive to the cache, the
        response and the operator's copy.
        """
        stale_seconds = max(600.0, 10 * refresh_policy.baseline_max_age_seconds())
        # The stale row is optimistic in BOTH directions: an older cap AND older
        # counters, so either one alone is enough to expose a fast path that reused it.
        cached_cap = 25 * GB
        cached_used = cached_cap - _gb_bytes(2.71)
        row, _revision = self._seed_cache(cap=cached_cap, up=cached_used, down=0,
                                          age_seconds=stale_seconds)
        self.assertEqual(row['remaining_bytes'], _gb_bytes(2.71))

        # The panel's own state: a 20 GB cap, fully used, so 0 GB is left.
        self.panel.cap = 20 * GB
        self.panel.up = 20 * GB
        self.panel.down = 0

        payload = self._renew(volume=20, reset_traffic=False)

        # 1. The decision itself travels with the response.
        timing = payload['timing']
        self.assertEqual(timing['baseline_source'], 'panel')
        self.assertTrue(timing['cache_baseline_rejected'])
        self.assertFalse(timing['used_cache_client'])
        self.assertGreater(timing['cache_baseline_age_seconds'],
                           refresh_policy.baseline_max_age_seconds())
        # A baseline read BEFORE the write and the read-back AFTER it: two panel
        # reads, where the fast path would have made one.
        self.assertEqual(len(self.route_fetch.call_args_list), 2)
        self.assertEqual(self.route_fetch_modes, [False, True])

        # 2. The panel is told the cap and the traffic it really holds (a 20 GB cap
        #    at 20 GB used, not the cached 25 GB at 22.29 GB), and the new cap is the
        #    PANEL's baseline cap plus the grant.
        sent = self.v3_update.call_args.args[3]
        self.assertEqual(sent['up'], 20 * GB)
        self.assertEqual(sent['down'], 0)
        self.assertEqual(sent['totalGB'], 40 * GB)

        # 3. The read-back is what the cache and the response adopt.
        self.assertTrue(payload['verify']['ok'], payload['verify'])
        self.assertEqual(payload['verify']['observed']['totalGB'], 40 * GB)
        row = self._cached_row()
        self.assertEqual(row['raw_client']['totalGB'], 40 * GB)
        self.assertEqual(row['up'], 20 * GB)
        self.assertEqual(row['remaining_bytes'], 20 * GB)
        state = self._client_state(payload)
        self.assertEqual(state['total_bytes'], 40 * GB)
        self.assertEqual(state['used_up'], 20 * GB)
        self.assertEqual(state['remaining_bytes'], 20 * GB)
        # The write-through hit, so nothing is left waiting for a repair fetch.
        self.assertTrue(payload['cache_sync'], payload)
        # The operator's copy quotes the truth: 20 GB free, not 2.71 + 20 = 22.71.
        self.assertEqual(payload['tpl_vars']['volume_label'], '20.00GB')
        self.assertEqual(payload['tpl_vars']['volume'], 20)
        # The figures only the panel could have supplied, asserted as counter examples:
        # a cache-based baseline sends a 45 GB cap at 22.29 GB used and quotes
        # "22.71GB" on this same request (probed by disabling the age gate).
        self.assertNotEqual(row['raw_client']['totalGB'], cached_cap + 20 * GB)
        self.assertNotEqual(row['remaining_bytes'], _gb_bytes(22.71))

    # -- B. the fresh fast path must stay exact -------------------------------

    def test_b_a_fresh_cache_baseline_keeps_panel_cache_and_response_agreeing(self):
        """Panel and cache agree on 2.71 GB free; the renewal grants 20 GB.

        Why: refusing every cached row would be correct but slow, and reusing a row
        is safe only while it still describes the panel's present. When it does, the
        same number has to come out of the panel write, the read-back, the cached row
        and the response -- a fast path that disagrees with the panel is the bug the
        gate exists for, not a performance trade.
        """
        cap = _gb_bytes(2.71)
        row, _revision = self._seed_cache(cap=cap, up=0, down=0, age_seconds=0)
        self.assertEqual(row['remaining_bytes'], cap)
        self.panel.cap = cap
        self.panel.up = 0
        self.panel.down = 0

        payload = self._renew(volume=20, reset_traffic=False)

        expected_cap = cap + 20 * GB
        timing = payload['timing']
        self.assertEqual(timing['baseline_source'], 'cache')
        self.assertTrue(timing['used_cache_client'])
        self.assertNotIn('cache_baseline_rejected', timing)
        self.assertLessEqual(timing['cache_baseline_age_seconds'],
                             refresh_policy.baseline_max_age_seconds())
        # No baseline panel read: only the read-back after the write.
        self.assertEqual(len(self.route_fetch.call_args_list), 1)
        self.assertEqual(self.route_fetch_modes, [True])
        self.assertEqual(self.v3_update.call_args.args[3]['totalGB'], expected_cap)

        self.assertTrue(payload['verify']['ok'], payload['verify'])
        self.assertEqual(payload['verify']['observed']['totalGB'], expected_cap)
        row = self._cached_row()
        self.assertEqual(row['raw_client']['totalGB'], expected_cap)
        self.assertEqual(row['remaining_bytes'], expected_cap)
        state = self._client_state(payload)
        self.assertEqual(state['total_bytes'], expected_cap)
        self.assertEqual(state['remaining_bytes'], expected_cap)
        # 2.71 + 20 = 22.71 GB, asserted in GB to two places.
        self.assertAlmostEqual(_gb(row['raw_client']['totalGB']), 22.71, places=2)
        self.assertAlmostEqual(_gb(state['total_bytes']), 22.71, places=2)
        # The cache and the response are the same number, not two roundings of it.
        self.assertEqual(state['total_bytes'], row['raw_client']['totalGB'])
        self.assertEqual(state['remaining_bytes'], row['remaining_bytes'])

    # -- C. the verified counters win over the cached row ---------------------

    def test_c_verified_counters_beat_the_stale_cached_ones(self):
        """The cached row says 1 GB used; the panel's read-back says 4 GB and 1 GB.

        Why: adopting the row instead of the read-back is how a renewal reported the
        pre-mutation traffic -- the card, the response and the event for the other tab
        all showed numbers the panel had already replaced.
        """
        cached_up, cached_down = 1 * GB, 0
        panel_up, panel_down = 4 * GB, 1 * GB
        row, revision_before = self._seed_cache(cap=10 * GB, up=cached_up,
                                                down=cached_down, age_seconds=0)
        self.assertEqual(row['up'], cached_up)
        self.panel.cap = 10 * GB
        self.panel.up = panel_up
        self.panel.down = panel_down

        payload = self._renew(volume=5, reset_traffic=False)

        expected_cap = 15 * GB
        self.assertTrue(payload['verify']['ok'], payload['verify'])
        self.assertEqual(payload['verify']['observed']['up'], panel_up)
        self.assertEqual(payload['verify']['observed']['down'], panel_down)
        self.assertEqual(payload['verify']['observed']['totalGB'], expected_cap)

        row = self._cached_row()
        self.assertEqual(row['up'], panel_up)
        self.assertEqual(row['down'], panel_down)
        self.assertEqual(row['raw_client']['totalGB'], expected_cap)
        self.assertEqual(row['remaining_bytes'], 10 * GB)

        state = self._client_state(payload)
        self.assertEqual(state['used_up'], panel_up)
        self.assertEqual(state['used_down'], panel_down)
        self.assertEqual(state['total_bytes'], expected_cap)
        self.assertEqual(state['remaining_bytes'], 10 * GB)

        # The response's mutation block is the browser's cursor update, so it has to
        # describe the same write-through the cache just took.
        self.assertTrue(payload['cache_sync'], payload)
        mutation = payload['mutation']
        self.assertEqual(mutation['operation'], 'renew')
        self.assertTrue(mutation['verified'])
        self.assertTrue(mutation['changed'])
        self.assertGreater(mutation['snapshot_revision'], revision_before)

        # The other tab patches one card from the recorded event, so it needs the
        # verified counters too.
        events = [event for event in client_events.since(revision_before)
                  if event.get('email') == EMAIL]
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]['operation'], 'renew')
        event_state = events[0]['client_state']
        self.assertIsNotNone(event_state, events[0])
        self.assertEqual(event_state['used_up'], panel_up)
        self.assertEqual(event_state['used_down'], panel_down)
        self.assertEqual(event_state['total_bytes'], expected_cap)

        # Nowhere is the pre-mutation figure left behind.
        self.assertNotEqual(row['up'], cached_up)
        self.assertNotEqual(state['used_up'], cached_up)
        self.assertNotEqual(event_state['used_up'], cached_up)

    # -- D. a read that predates the renewal cannot revert the counters -------

    def test_d_a_background_read_predating_the_renewal_cannot_revert_counters(self):
        """A poll that read the panel BEFORE the renewal finishes after it.

        Why: the aggregate inbound list propagates a write more slowly than the
        client-level endpoint, so the next poll republishes the pre-mutation counters
        and the renewal appears to undo itself. The fence has to hold the verified
        counters against that read, and release them as soon as a read comes back at
        or above them so it can never pin a value the panel genuinely changed.
        """
        _row, _revision = self._seed_cache(cap=10 * GB, up=1 * GB, down=0,
                                           age_seconds=0)
        self.panel.cap = 10 * GB
        self.panel.up = 1 * GB
        self.panel.down = 0

        # The read already in flight: the panel answered before the renewal.
        started_before = copy.deepcopy(self.panel.aggregate_inbounds())
        self.assertEqual(started_before[0]['clientStats'][0]['up'], 1 * GB)

        # The account kept using traffic while the renewal was in flight, which is
        # exactly why the older read is not the present state.
        self.panel.up = 2 * GB
        revision_before = refresh_jobs.get_server_revision(self.server.id)
        payload = self._renew(volume=20, reset_traffic=False)

        expected_cap = 30 * GB
        self.assertTrue(payload['verify']['ok'], payload['verify'])
        self.assertEqual(payload['verify']['observed']['up'], 2 * GB)
        # The panel write carried the cached baseline (1 GB); the read-back is what
        # corrects the counters, so the cache must end up with 2 GB.
        self.assertEqual(self.v3_update.call_args.args[3]['up'], 1 * GB)
        row = self._cached_row()
        self.assertEqual(row['up'], 2 * GB)
        self.assertEqual(row['raw_client']['totalGB'], expected_cap)
        self.assertEqual(self._client_state(payload)['used_up'], 2 * GB)

        # The verified state left a fence for the background reads.
        fence = self._fence()
        self.assertIsNotNone(fence, 'no read-your-writes fence was recorded')
        self.assertEqual(fence['used_up'], 2 * GB)
        self.assertEqual(fence['used_down'], 0)
        self.assertEqual(fence['total_bytes'], expected_cap)
        # A fence must not outlive the propagation delay it covers.
        self.assertEqual(fence['expires_at'] - fence['verified_at'],
                         refresh_policy.client_fence_seconds())

        # The in-flight read finishes: it has the write's CONFIG (applied to the
        # client record immediately) but its traffic aggregation still says 1 GB.
        self.background_answers = [self.panel.aggregate_inbounds(up=1 * GB)]
        result = self._background_read()

        committed = GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]
        self.assertEqual(committed['up'], 2 * GB)
        self.assertEqual(committed['down'], 0)
        self.assertEqual(committed['up_formatted'], app_module.format_bytes(2 * GB))
        self.assertEqual(committed['down_formatted'], app_module.format_bytes(0))
        self.assertEqual(committed['raw_client']['totalGB'], expected_cap)
        self.assertEqual(committed['remaining_bytes'], 28 * GB)
        self.assertEqual(result['block'][0]['clients'][0]['up'], 2 * GB)
        # The mutation moved this server's revision, so a cycle that recorded the
        # older one is discarded instead of published (the fan-out's own guard).
        self.assertGreater(refresh_jobs.get_server_revision(self.server.id),
                           revision_before)
        # Still fenced: the panel has not caught up yet.
        self.assertIsNotNone(self._fence(now=fence['verified_at'] + 1))

        # The panel catches up: the same read now reports the traffic the renewal
        # saw. The fence has done its job and must be gone.
        self.background_answers = [self.panel.aggregate_inbounds(up=2 * GB)]
        self._background_read()
        self.assertEqual(GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]['up'], 2 * GB)
        self.assertIsNone(self._fence(now=fence['verified_at'] + 1))

    # -- E. the client-level read supplies what the aggregate lacks -----------

    def test_e_the_client_level_read_supplies_the_state_the_aggregate_lacks(self):
        """The v3 client read has the new state; the aggregate list is still old.

        Why: the two endpoints do not propagate a write at the same speed, so an
        aggregate-only read-back reports the pre-mutation cap and the response
        describes an account the operator does not have. The route reads the
        client-level endpoint for the authoritative fields, keeps the LARGER of the
        two counter readings (a lagging aggregate may then only ever add usage, never
        hide it), and the fence keeps that verified state against the lagging list.
        """
        cap = 5 * GB
        _row, _revision = self._seed_cache(cap=cap, up=0, down=0, age_seconds=0)
        self.panel.cap = cap
        self.panel.up = 0
        self.panel.down = 0
        # The aggregate list has not picked the write up; the client read has.
        self.panel.lag_config = True
        self.panel.direct = _raw_client(EMAIL, cap=25 * GB, up=4 * GB, down=1 * GB)

        payload = self._renew(volume=20, reset_traffic=False)

        expected_cap = 25 * GB
        self.assertTrue(payload['verify']['ok'], payload['verify'])
        observed = payload['verify']['observed']
        self.assertEqual(observed['totalGB'], expected_cap)
        self.assertEqual(observed['expiryTime'], 0)
        self.assertTrue(observed['enable'])
        # max(direct, aggregate): the direct read is 4/1, the lagging list 0/0.
        self.assertEqual(observed['up'], 4 * GB)
        self.assertEqual(observed['down'], 1 * GB)

        row = self._cached_row()
        self.assertEqual(row['raw_client']['totalGB'], expected_cap)
        self.assertEqual(row['up'], 4 * GB)
        self.assertEqual(row['down'], 1 * GB)
        self.assertEqual(row['remaining_bytes'], 20 * GB)
        state = self._client_state(payload)
        self.assertEqual(state['total_bytes'], expected_cap)
        self.assertEqual(state['used_up'], 4 * GB)
        self.assertEqual(state['used_down'], 1 * GB)
        self.assertEqual(state['remaining_bytes'], 20 * GB)

        fence = self._fence()
        self.assertIsNotNone(fence, 'no read-your-writes fence was recorded')
        self.assertEqual(fence['used_up'], 4 * GB)
        self.assertEqual(fence['used_down'], 1 * GB)
        self.assertEqual(fence['total_bytes'], expected_cap)

        # A background read whose aggregate has the write's config but not yet its
        # traffic must not take the counters back to 0/0.
        self.background_answers = [
            self.panel.aggregate_inbounds(cap=expected_cap, up=0, down=0)]
        self._background_read()
        committed = GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]
        self.assertEqual(committed['up'], 4 * GB)
        self.assertEqual(committed['down'], 1 * GB)
        self.assertEqual(committed['raw_client']['totalGB'], expected_cap)
        self.assertEqual(committed['remaining_bytes'], 20 * GB)
        self.assertIsNotNone(self._fence(now=fence['verified_at'] + 1))

        # Once the aggregate reports the verified counters the fence is released, so
        # it can never pin a value the panel really changed.
        self.background_answers = [
            self.panel.aggregate_inbounds(cap=expected_cap, up=4 * GB, down=1 * GB)]
        self._background_read()
        self.assertEqual(GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]['up'], 4 * GB)
        self.assertIsNone(self._fence(now=fence['verified_at'] + 1))

    # -- F. membership divergence and node pending are not success ------------

    def _renew_response(self, **payload):
        """Drive the route and return (business_status, body).

        The app rewrites API 4xx business errors to HTTP 200 and keeps the real code
        in ``X-Eve-Status`` (app.add_security_headers' downgrade, asserted in
        tests/test_renew_enable.py), so that header IS the status contract here.
        """
        body = {'mode': 'custom', 'days': 0, 'free': True}
        body.update(payload)
        response = self.http.post(
            '/api/client/%d/%d/%s/renew' % (self.server.id, INBOUND_ID, EMAIL),
            json=body)
        return (response.headers.get('X-Eve-Status') or response.status_code,
                response.get_json())

    def test_f_a_disabled_membership_is_applied_but_not_reported_active(self):
        """Global client enabled, the SECOND inbound disabled: applied, NOT active.

        This is the mandatory regression for the reported bug. The old verification
        read the requested inbound, then let the global client record overwrite it, so
        this exact shape reported `ok=true` and sent the renewal SMS while the account
        was still inactive in the inbound it actually uses.

        The corrected behaviour is NOT "fail everything": the panel really does hold
        the new expiry and quota, so the renewal's business facts are recorded (one
        transaction, one renewal event, a customer text) - but the final state is
        ACTIVATION_PENDING, SMS dispatch runs independently, and the
        operation stays resumable by the activation reconciler.
        """
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.membership_ids = [INBOUND_ID, 24]
        self.membership_enable = {24: False}

        status, payload = self._renew_response(volume=20, reset_traffic=False,
                                               operation_id='renew-op-pending')

        self.assertTrue(payload.get('success'), payload)
        self.assertEqual(payload.get('operation_id'), 'renew-op-pending')
        self.assertEqual(payload.get('final_state'),
                         'CONFIG_APPLIED_ACTIVATION_PENDING')
        self.assertEqual(payload.get('message_key'), 'renew_activation_pending')
        self.assertTrue(payload.get('config_applied'))
        self.assertFalse(payload.get('activation_config_converged'))
        self.assertTrue(payload.get('business_finalized'))
        # Text is durable and dispatch does not wait for activation convergence.
        self.assertTrue(payload.get('copy_text'))
        self.assertTrue(self.sms_fired(), 'SMS dispatch must run independently of activation')
        # Business facts recorded exactly once, activation pending on the operation.
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 1)
        self.assertEqual(RenewalEvent.query.filter_by(
            operation_id='renew-op-pending').count(), 1)
        operation = ClientOperation.query.filter_by(
            idempotency_key='renew-op-pending').one()
        self.assertEqual(operation.state, 'activation_pending')
        self.assertTrue(operation.response_json)
        # The membership layer is reported separately and is NOT overwritten by the
        # global one, which is the whole point of the fix.
        self.assertFalse(payload['verify']['observed']['enable'])
        self.assertEqual(payload['verify']['memberships']['disabled_ids'], [24])
        self.assertEqual(payload['verify']['memberships']['missing_ids'], [])
        self.assertEqual(payload['verify']['global']['enable'], True)
        # No internal code is the operator copy.
        self.assertNotIn('error', {k: v for k, v in payload.items() if k == 'error'})

    def test_duplicate_request_does_not_overwrite_the_running_operations_result(self):
        self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        key = 'renew-duplicate-readonly'
        self._renew(volume=20, operation_id=key)
        operation = ClientOperation.query.filter_by(idempotency_key=key).one()
        operation.state = 'prepared'
        db.session.commit()
        original = operation.response_json
        status, payload = self._renew_response(volume=20, operation_id=key)
        self.assertEqual(payload['code'], 'renew_in_progress')
        db.session.refresh(operation)
        self.assertEqual(operation.response_json, original)
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 1)

    def test_inline_activation_repairs_once_without_blocking_sleep(self):
        self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.membership_ids = [INBOUND_ID, 24]
        self.membership_enable = {INBOUND_ID: True, 24: False}
        with mock.patch('panel.routes.clients.time.sleep', side_effect=AssertionError('inline sleep')):
            status, payload = self._renew_response(
                volume=20, reset_traffic=False, operation_id='renew-fast-pending')
        self.assertTrue(payload.get('config_applied'), payload)
        self.assertEqual(payload['final_state'], 'CONFIG_APPLIED_ACTIVATION_PENDING')
        self.assertEqual(payload['verify']['repair_attempts'], 1)
        self.assertIsInstance(payload['timing']['converge_ms'], int)
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 1)
        self.assertTrue(self.sms_fired())

    def test_initial_dispatch_has_started_before_the_first_verification_read(self):
        self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        original = self.panel.aggregate_inbounds
        observed = []
        def read(*args, **kwargs):
            if self.panel.applied is not None:
                observed.append(self.sms_fire.call_count)
            return original(*args, **kwargs)
        with mock.patch.object(self.panel, 'aggregate_inbounds', side_effect=read):
            self._renew(volume=20, operation_id='renew-sms-parallel')
        self.assertTrue(observed)
        self.assertTrue(all(count == 1 for count in observed), observed)
        self.assertEqual(self.sms_fire.call_count, 1)

    def test_g_node_pending_keeps_the_renewal_applied_and_waits(self):
        """nodePending: the panel committed the config, its node has not caught up."""
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.node_pending = True

        status, payload = self._renew_response(volume=20, reset_traffic=False,
                                               operation_id='renew-op-node')

        self.assertTrue(payload.get('success'), payload)
        self.assertEqual(payload.get('final_state'),
                         'CONFIG_APPLIED_ACTIVATION_PENDING')
        self.assertEqual(payload['verify']['node_pending'], True)
        self.assertEqual(payload.get('runtime_sync_state'), 'pending')
        self.assertTrue(payload.get('config_applied'))
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 1)
        self.assertTrue(self.sms_fired(), 'node synchronization must not delay dispatch')

    def _renew_pending_with_usage(self, *, cap=5 * GB, **payload):
        """A 5 GB account with 1+1 GB used, renewed while activation stays pending."""
        expiry = int(time.time() * 1000) + 5 * 86400000
        self._seed_cache(cap=cap, up=GB, down=GB, expiry=expiry, age_seconds=0)
        self.panel.cap, self.panel.up, self.panel.down = cap, GB, GB
        self.panel.expiry = expiry
        _status, result = self._renew_response(volume=20, days=30, reset_traffic=False,
                                               **payload)
        self.assertTrue(result.get('success'), result)
        self.assertEqual(result.get('final_state'), 'CONFIG_APPLIED_ACTIVATION_PENDING')
        return result, expiry + 30 * 86400000

    def _assert_cached_numbers(self, *, total, expiry):
        row = self._cached_row()
        self.assertEqual(row['raw_client']['totalGB'], total)
        self.assertEqual(row['raw_client']['expiryTime'], expiry)
        self.assertEqual((row['up'], row['down']), (GB, GB))

    def test_g2_a_node_pending_renewal_writes_the_read_back_numbers(self):
        """Pending is not unknown: the cache must not turn into Unlimited/0 usage."""
        self.node_pending = True

        payload, expiry = self._renew_pending_with_usage(operation_id='renew-op-node-cache')

        self._assert_cached_numbers(total=25 * GB, expiry=expiry)
        state = self._client_state(payload)
        self.assertEqual(state['total_bytes'], 25 * GB)
        self.assertEqual(state['expiry_time'], expiry)
        self.assertEqual((state['used_up'], state['used_down']), (GB, GB))

    def test_g3_a_disabled_membership_renewal_is_cached_as_disabled(self):
        self.membership_ids = [INBOUND_ID, 24]
        self.membership_enable = {24: False}

        payload, expiry = self._renew_pending_with_usage(operation_id='renew-op-member-cache')

        self._assert_cached_numbers(total=25 * GB, expiry=expiry)
        self.assertFalse(self._cached_row()['raw_client']['enable'])
        state = self._client_state(payload)
        self.assertFalse(state['enable'])
        self.assertNotEqual(state['service_state'], 'active')

    def test_g4_a_pending_unlimited_renewal_still_writes_zero(self):
        self.node_pending = True

        payload, expiry = self._renew_pending_with_usage(cap=0,
                                                         operation_id='renew-op-unlimited')

        self._assert_cached_numbers(total=0, expiry=expiry)
        self.assertEqual(self._client_state(payload)['total_bytes'], 0)

    def test_h_a_fully_converged_renewal_still_succeeds(self):
        """The control: every layer agreeing must still renew, charge and return 200."""
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.membership_ids = [INBOUND_ID, 24]

        payload = self._renew(volume=20, reset_traffic=False)

        verify = payload['verify']
        self.assertEqual(payload['final_state'], 'APPLIED_ACTIVE')
        self.assertEqual(payload['message_key'], 'renew_applied_active')
        self.assertTrue(verify['config_applied'])
        self.assertTrue(verify['activation_config_converged'])
        self.assertEqual(payload['client_state']['total_bytes'], 25 * GB)
        self.assertIsInstance(payload['timing']['cache_patch_ms'], int)
        self.assertIsNone(payload['timing']['queue_wait_ms'])
        for stage in ('prepare_ms', 'verify_total_ms', 'finish_ms'):
            self.assertIsInstance(payload['timing'][stage], int, stage)
        self.assertIsNone(payload['timing']['converge_ms'], 'nothing to converge')

    # -- I. the durable operation ledger (the screenshot bug) -----------------

    def test_i_recheck_uses_the_durable_operation_when_redis_has_nothing(self):
        """The exact production bug: Re-check said `renew_result_unavailable`.

        The expected values were persisted on the operation row BEFORE the panel
        write, so losing the 180-second Redis cache (expiry, restart, another worker,
        a browser that dropped the values) can no longer make EVE forget what it
        asked the panel for.
        """
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.membership_ids = [INBOUND_ID, 24]
        self.membership_enable = {24: False}

        # 1) the renewal is applied, activation pending, and Redis is wiped afterwards.
        _status, first = self._renew_response(volume=20, reset_traffic=False,
                                              operation_id='renew-op-durable')
        self.assertEqual(first['final_state'], 'CONFIG_APPLIED_ACTIVATION_PENDING')
        with mock.patch.object(clients_module, '_load_renew_result', return_value=None):
            # 2) Re-check posts ONLY the operation id - no expected values at all.
            resp = self.http.post(
                '/api/client/%d/%d/%s/renew/verify' % (self.server.id, INBOUND_ID, EMAIL),
                json={'operation_id': 'renew-op-durable', 'awaiting_result': True})
        payload = resp.get_json()

        self.assertTrue(payload.get('success'), payload)
        self.assertEqual(payload.get('operation_id'), 'renew-op-durable')
        self.assertNotEqual(payload['verify'].get('error'), 'renew_result_unavailable')
        checks = payload['verify']['checks']
        # Deterministic badges: expected values are known, so `?` cannot appear.
        self.assertEqual(checks['expiryTime']['expected'], int(first['verify']['expected']['expiryTime']))
        self.assertEqual(checks['totalGB']['expected'], int(first['verify']['expected']['totalGB']))
        self.assertEqual(checks['expiryTime']['matches'], True)
        self.assertEqual(checks['totalGB']['matches'], True)
        self.assertEqual(checks['enable']['matches'], False)
        self.assertEqual(payload['final_state'], 'CONFIG_APPLIED_ACTIVATION_PENDING')
        self.assertTrue(payload['config_applied'])
        self.assertTrue(payload['business_finalized'])
        # The durable customer text is returned even though the cache is gone.
        self.assertTrue(payload.get('copy_text'))

    def test_j_recheck_rejects_an_operation_that_belongs_to_another_account(self):
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self._renew_response(volume=20, reset_traffic=False, operation_id='renew-op-scoped')

        other = ClientOperation(
            idempotency_key='renew-op-other', request_hash='x', action='renew',
            admin_id=self.admin.id, server_id=self.server.id, inbound_id=INBOUND_ID,
            client_email='somebody-else@example.com', amount=0, state='prepared')
        db.session.add(other)
        db.session.commit()

        resp = self.http.post(
            '/api/client/%d/%d/%s/renew/verify' % (self.server.id, INBOUND_ID, EMAIL),
            json={'operation_id': 'renew-op-other'})
        payload = resp.get_json()
        self.assertFalse(payload.get('success'))
        self.assertEqual(payload.get('code'), 'operation_not_found')

    def test_k_the_finalizer_runs_once_however_often_it_is_called(self):
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.membership_ids = [INBOUND_ID, 24]
        self.membership_enable = {24: False}
        self._renew_response(volume=20, reset_traffic=False, operation_id='renew-op-once')

        operation = ClientOperation.query.filter_by(
            idempotency_key='renew-op-once').one()
        built = {'calls': 0}

        def _build():
            built['calls'] += 1
            return {'copy_text': 'second build', 'transaction_id': 999}

        for _ in range(3):
            payload, already = renew_finalization.finalize_renewal_business_once(
                operation, _build)
            self.assertTrue(payload.get('business_finalized'))
            self.assertTrue(already)

        self.assertEqual(built['calls'], 0, 'a finalized operation must not be rebuilt')
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 1)
        self.assertEqual(RenewalEvent.query.filter_by(
            operation_id='renew-op-once').count(), 1)
        stored = renew_finalization.public_business_view(operation)
        self.assertTrue(stored.get('copy_text'))
        self.assertTrue(stored.get('business_finalized'))

    def test_l_a_replayed_request_does_not_charge_twice(self):
        """The same operation id twice: one transaction, one event, same answer."""
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        _status, first = self._renew_response(volume=20, reset_traffic=False,
                                              operation_id='renew-op-replay')
        writes_after_first = self.v3_update.call_count

        _status2, second = self._renew_response(volume=20, reset_traffic=False,
                                                operation_id='renew-op-replay')

        self.assertTrue(second.get('idempotent_replay'), second)
        self.assertEqual(self.v3_update.call_count, writes_after_first,
                         'a replayed renewal wrote to the panel again')
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 1)
        self.assertEqual(RenewalEvent.query.filter_by(
            operation_id='renew-op-replay').count(), 1)
        self.assertEqual(second.get('copy_text'), first.get('copy_text'))

    def test_m_a_config_that_did_not_land_is_not_finalized(self):
        """The panel kept the OLD config: no transaction, no event, needs a human.

        The distinction that matters: "applied but not active" records the business
        facts, "not applied" must not - otherwise EVE would charge for a renewal the
        panel never accepted.
        """
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        # The client-level read still reports the pre-renewal cap and no expiry.
        self.panel.direct = _raw_client(EMAIL, cap=5 * GB, expiry=0, up=0, down=0)

        status, payload = self._renew_response(volume=20, reset_traffic=False,
                                               operation_id='renew-op-unapplied')

        self.assertEqual(str(status), '409', payload)
        self.assertFalse(payload.get('success'))
        self.assertIn(payload.get('final_state'),
                      ('UNKNOWN', 'NOT_APPLIED', 'PARTIALLY_APPLIED'))
        self.assertFalse(payload.get('config_applied'))
        self.assertFalse(payload.get('business_finalized'))
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 0)
        self.assertEqual(RenewalEvent.query.filter_by(
            operation_id='renew-op-unapplied').count(), 0)
        # A failed write that may have partially landed must be reconciled by a human,
        # never silently retried as a fresh renewal.
        operation = ClientOperation.query.filter_by(
            idempotency_key='renew-op-unapplied').one()
        self.assertIn(operation.state, ('needs_reconciliation', 'failed', 'panel_applied'))
        self.assertEqual(self.sms_fire.call_count, 1)

    def _reseller_renewal_with_a_failed_write(self, failure, key, *, lang='en'):
        """A paid reseller renewal whose panel update comes back as ``failure``."""
        reseller = Admin(username='shop', password_hash='x', role='reseller',
                         credit=1000, enabled=True)
        package = Package(name='month', days=30, volume=20, price=400,
                          reseller_price=400, reseller_cost_mode='manual')
        db.session.add_all([reseller, package])
        db.session.commit()
        db.session.add(ClientOwnership(reseller_id=reseller.id, server_id=self.server.id,
                                       inbound_id=INBOUND_ID, client_email=EMAIL))
        db.session.commit()
        with self.http.session_transaction() as sess:
            sess.update(admin_id=reseller.id, role='reseller', is_superadmin=False)
        self._seed_cache(cap=5 * GB, age_seconds=0)
        self.panel.cap = 5 * GB

        with mock.patch.object(xui_adapter, 'v3_update_client_result',
                               return_value=failure), \
                mock.patch.object(app_module, '_get_panel_ui_lang', return_value=lang):
            status, payload = self._renew_response(
                mode='package', package_id=package.id, free=False, operation_id=key)

        db.session.expire_all()
        operation = ClientOperation.query.filter_by(idempotency_key=key).one()
        return str(status), payload, operation, db.session.get(Admin, reseller.id).credit

    def test_a_refused_write_fails_the_operation_and_returns_the_credit(self):
        refusal = xui_adapter.classify_mutation_result(
            False, {'success': False, '_eve_http_status': 403},
            'Empty response (status 403)', may_be_partial=True)
        for lang, wording in (('en', 'nothing was applied'), ('fa', 'چیزی اعمال نشد')):
            with self.subTest(lang=lang):
                if lang == 'fa':
                    self.doCleanups()
                    self.setUp()
                status, payload, operation, credit = self._reseller_renewal_with_a_failed_write(
                    refusal, 'renew-op-refused-' + lang, lang=lang)
                self.assertEqual(status, '400', payload)
                self.assertIn(wording, payload['error'])
                self.assertIn('HTTP 403', payload['error'])
                self.assertIn('Empty response (status 403)', payload['error'])
                self.assertEqual(operation.state, 'failed')
                self.assertEqual(credit, 1000)
                self.assertEqual(Transaction.query.count(), 0)

    def test_a_write_with_an_unknown_outcome_keeps_the_credit_reserved(self):
        lost = xui_adapter.classify_mutation_result(
            False, None, 'read timed out', may_be_partial=True)
        _status, payload, operation, credit = self._reseller_renewal_with_a_failed_write(
            lost, 'renew-op-lost')
        self.assertEqual(operation.state, 'needs_reconciliation', payload)
        self.assertEqual(credit, 600)
        self.assertEqual(Transaction.query.count(), 0)

    def test_a_client_missing_from_one_inbound_is_explained_and_stays_uncertain(self):
        gap = xui_adapter.classify_mutation_result(
            False, {'success': False, '_eve_http_status': 200},
            'Something went wrong (inbound 29: empty client ID\n)', may_be_partial=True)
        for lang, wording in (('en', 'do not renew again'), ('fa', 'دوباره تمدید نکنید')):
            with self.subTest(lang=lang):
                if lang == 'fa':
                    self.doCleanups()
                    self.setUp()
                status, payload, operation, credit = self._reseller_renewal_with_a_failed_write(
                    gap, 'renew-op-gap-' + lang, lang=lang)
                self.assertEqual(status, '400', payload)
                self.assertIn('empty client ID', payload['error'])
                self.assertIn(wording, payload['error'])
                self.assertEqual(operation.state, 'needs_reconciliation')
                self.assertEqual(credit, 600)

    def test_recheck_recovery_does_not_repeat_business_or_panel_mutations(self):
        self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self.panel.direct = _raw_client(EMAIL, cap=5 * GB, expiry=0, up=0, down=0)
        _, mismatch = self._renew_response(volume=20, reset_traffic=False,
                                           operation_id='renew-evidence-recovery')
        self.assertFalse(mismatch['business_finalized'])
        self.panel.direct = None
        writes, resets, sms = self.v3_update.call_count, app_module.v3_reset_client.call_count, self.sms_fire.call_count
        for _ in range(2):
            response = self.http.post('/api/client/%d/%d/%s/renew/verify' %
                (self.server.id, INBOUND_ID, EMAIL), json={'operation_id': 'renew-evidence-recovery'})
            result = response.get_json()
            self.assertEqual(result['operation_id'], 'renew-evidence-recovery')
            self.assertEqual(result['final_state'], 'APPLIED_ACTIVE')
            self.assertFalse(result['sending_allowed'])
        self.assertEqual((self.v3_update.call_count, app_module.v3_reset_client.call_count, self.sms_fire.call_count),
                         (writes, resets, sms))
        self.assertEqual(Transaction.query.filter_by(client_email=EMAIL).count(), 0)
        self.assertEqual(RenewalEvent.query.filter_by(operation_id='renew-evidence-recovery').count(), 0)

    def test_o_a_delayed_start_the_panel_converted_verifies_as_applied(self):
        """A 31-day "after first use" renewal the panel turned into a deadline.

        The production report was ``EXPIRY_MISMATCH`` with expected ``-2678400000`` and
        observed ``1795080448277`` - the SAME 31 days, in the other representation. The
        comparison must recognise the conversion and confirm the renewal, otherwise a
        healthy renewal looks unverified and the customer message is withheld.
        """
        self.convert_pending_expiry = True
        payload = self._renew(days=31, start_after_first_use=True, volume=0)

        verify = payload['verify']
        self.assertTrue(verify['ok'], verify)
        self.assertEqual(payload['final_state'], 'APPLIED_ACTIVE')
        self.assertNotIn('EXPIRY_MISMATCH', verify['reason_codes'])
        expiry = verify['evidence']['expiry']
        self.assertEqual(expiry['mode'], 'converted')
        self.assertTrue(expiry['matched'])
        self.assertEqual(expiry['expected_ms'], -31 * 86400000)
        self.assertGreater(expiry['observed_ms'], 0)
        # What the operator reads is the deadline the panel really holds.
        self.assertEqual(verify['observed']['expiryTime'], expiry['observed_ms'])
        # Activation converged, so the confirmation is no longer withheld.
        self.assertTrue(self.sms_fired())

    def test_o2_the_same_renewal_is_still_unconfirmed_when_the_deadline_is_wrong(self):
        """The conversion tolerance must not turn a wrong expiry into a success."""
        self.convert_pending_expiry = True
        payload = self._renew(days=31, start_after_first_use=True, volume=0)
        self.assertEqual(payload['final_state'], 'APPLIED_ACTIVE')

        # Move the panel's deadline a week out from what the renewal asked for: a new
        # Re-check must report the mismatch instead of trusting the earlier verdict.
        self.panel.applied['expiryTime'] = int(self.panel.applied['expiryTime']) - 7 * 86400000
        self.panel.direct = dict(self.panel.applied)
        response = self.http.post(
            '/api/client/%d/%d/%s/renew/verify' % (self.server.id, INBOUND_ID, EMAIL),
            json={'operation_id': payload['operation_id']})
        verify = response.get_json()['verify']
        self.assertIn('EXPIRY_MISMATCH', verify['reason_codes'])
        self.assertNotEqual(verify.get('final_state'), 'APPLIED_ACTIVE')

    def test_n_recheck_picks_the_operation_id_it_was_given(self):
        """Two renewals of the same account: the id decides, not (server, email)."""
        _row, _revision = self._seed_cache(cap=5 * GB, up=0, down=0, age_seconds=0)
        self.panel.cap = 5 * GB
        self._renew_response(volume=20, reset_traffic=False, operation_id='renew-old')
        self._renew_response(volume=5, reset_traffic=False, operation_id='renew-new')

        with mock.patch.object(clients_module, '_load_renew_result', return_value=None):
            resp = self.http.post(
                '/api/client/%d/%d/%s/renew/verify' % (self.server.id, INBOUND_ID, EMAIL),
                json={'operation_id': 'renew-old'})
        payload = resp.get_json()
        self.assertEqual(payload.get('operation_id'), 'renew-old')
        old = ClientOperation.query.filter_by(idempotency_key='renew-old').one()
        expected = renew_finalization.public_business_view(old).get('expected') or {}
        self.assertEqual(payload['verify']['checks']['totalGB']['expected'],
                         int(expected['totalGB']))


    def test_edit_history_records_confirmed_terms_without_opening_a_renewal_cycle(self):
        from panel.services.usage_intelligence.events import latest_cycle_boundary

        before = {**_raw_client(EMAIL, cap=20 * GB, expiry=-31 * 86400000),
                  'subId': 'terms-correction-test'}
        after = {**before, 'totalGB': 25 * GB, 'expiryTime': 0}
        edit_url = '/api/client/%d/%d/%s/edit' % (self.server.id, INBOUND_ID, EMAIL)
        with mock.patch.object(xui_adapter, 'read_authoritative_client_settings',
                               side_effect=[(True, before), (True, before), (True, after), (True, after)]):
            response = self.http.post(edit_url, json={'new_email': EMAIL, 'comment': 'updated'})
            self.assertTrue(response.get_json()['success'], response.get_json())
            self.assertEqual(self.panel.applied['totalGB'], before['totalGB'])
            self.assertEqual(self.panel.applied['expiryTime'], before['expiryTime'])
            for _ in range(2):
                response = self.http.post(edit_url, json={
                    'new_email': EMAIL, 'totalGB': 25, 'expiryTime': 0,
                })
                self.assertTrue(response.get_json()['success'], response.get_json())

        correction = RenewalEvent.query.filter_by(
            server_id=self.server.id, sub_id=before['subId'], event_type='terms_correction',
        ).one()
        self.assertTrue(correction.verified)
        self.assertIsNone(latest_cycle_boundary(self.server.id, before['subId']))
        db.session.add(RenewalEvent(
            server_id=self.server.id, sub_id=before['subId'], event_type='inferred_reset',
            volume_bytes=20 * GB, verified=False,
        ))
        db.session.commit()
        data = self.http.get(f"/sub/history/{self.server.id}/{before['subId']}").get_json()
        self.assertEqual(data['renewals'], [])
        self.assertEqual(data['corrections'], [{
            'changed_at': correction.renewed_at.isoformat() + 'Z',
            'previous_volume_limit_bytes': 20 * GB, 'new_volume_limit_bytes': 25 * GB,
            'previous_expiry_ms': -31 * 86400000, 'new_expiry_ms': 0,
        }])
        other = self.http.get(f'/sub/history/{self.server.id}/other-account').get_json()
        self.assertEqual(other['corrections'], [])

    # -- a queued renewal is answered before the cached block is rewritten ----

    def _queue_setup(self):
        queue_service.Job.query.delete()
        db.session.commit()
        self._seed_cache(cap=10 * GB)
        self.panel.cap = 10 * GB
        self.real_write = refresh_jobs.serialized_server_snapshot_write
        patcher = mock.patch.object(refresh_jobs, '_request_targeted_cache_repair')
        self.repair = patcher.start()
        self.addCleanup(patcher.stop)

    def _run_queued_renew(self, during_apply=None):
        """Queue one renewal and run it; returns (job body, calls seen by the cache write)."""
        self._queue_setup()
        response = self.http.post(
            '/api/client/%d/%d/%s/renew' % (self.server.id, INBOUND_ID, EMAIL),
            json={'mode': 'custom', 'days': 0, 'volume': 5, 'free': True},
            headers={'X-Eve-Client-Job': 'client-operation-%d' % time.time_ns()})
        self.assertEqual(response.status_code, 202, response.get_json())
        job_id = queue_service._claim_job(set(), set())[0]
        calls, released = [], []
        patcher = mock.patch.object(clients_module, '_release_renew_lock',
                                    side_effect=lambda *_args: released.append(True))
        patcher.start()
        self.addCleanup(patcher.stop)

        @contextmanager
        def write(sid, **kwargs):
            job = db.session.get(queue_service.Job, job_id)
            calls.append({
                'state': job.state, 'running': queue_service.mutation_running(),
                'total': self._cached_row()['raw_client'].get('totalGB'),
                'released': bool(released),
                'kwargs': kwargs,
                'result': json.loads(job.result_data or '{}').get('body'),
            })
            if during_apply:
                during_apply()
            with self.real_write(sid):
                yield

        with mock.patch.object(refresh_jobs, 'serialized_server_snapshot_write', write):
            queue_service._run_job(app, job_id)
        db.session.expire_all()
        job = db.session.get(queue_service.Job, job_id)
        self.assertEqual(job.state, 'done')
        body = json.loads(job.result_data)['body']
        self.assertTrue(body.get('success'), body)
        return body, calls

    def test_the_job_is_done_with_verified_numbers_before_the_cache_is_written(self):
        body, calls = self._run_queued_renew()
        self.assertEqual(len(calls), 1)
        seen = calls[0]
        self.assertEqual(seen['state'], 'done')
        self.assertEqual(seen['total'], 10 * GB)
        self.assertEqual(seen['result']['client_state']['total_bytes'], 15 * GB)
        self.assertIs(seen['result']['cache_sync'], False)
        self.assertIs(seen['result']['cache_pending'], True)
        self.assertFalse(seen['result']['mutation']['snapshot_revision'])
        self.assertTrue(seen['running'])
        self.assertFalse(seen['released'], 'the account lock is held until the apply ends')
        self.assertEqual(seen['kwargs'], {'wait_seconds': 30.0})
        self.assertEqual(self._cached_row()['raw_client']['totalGB'], 15 * GB)
        self.assertFalse(queue_service.mutation_running())
        self.repair.assert_not_called()

    def test_a_failing_apply_leaves_the_job_done_and_queues_a_repair(self):
        def fail():
            raise TimeoutError('timed out waiting for server snapshot write lock')

        self._run_queued_renew(during_apply=fail)
        self.repair.assert_called_once_with(self.server.id, EMAIL)

    def test_a_newer_change_is_not_overwritten_by_the_deferred_values(self):
        def disable():
            with mock.patch.object(refresh_jobs, 'serialized_server_snapshot_write',
                                   self.real_write):
                refresh_jobs.patch_cached_client(
                    self.server.id, EMAIL, total_gb_bytes=99 * GB, enable=False)

        self._run_queued_renew(during_apply=disable)
        raw = self._cached_row()['raw_client']
        self.assertEqual((raw['totalGB'], raw['enable']), (99 * GB, False))
        self.repair.assert_called_once_with(self.server.id, EMAIL)

    def test_a_direct_renewal_still_writes_the_cache_before_answering(self):
        self._seed_cache(cap=10 * GB)
        self.panel.cap = 10 * GB
        body = self._renew(volume=5)
        self.assertIs(body['cache_sync'], True)
        self.assertNotIn('cache_pending', body)
        self.assertEqual(self._cached_row()['raw_client']['totalGB'], 15 * GB)


if __name__ == '__main__':
    unittest.main()
