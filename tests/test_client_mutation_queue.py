import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from json import dumps, loads
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import patch

_DB = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(_DB.name, 'queue.db').replace(os.sep, '/')
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'
os.environ['EVE_SKIP_IMPORT_MIGRATIONS'] = '1'

from flask import g, jsonify, request, session  # noqa: E402
import sqlalchemy as sa  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from alembic.operations import Operations  # noqa: E402
from app import app, db  # noqa: E402
from panel.extensions import limiter  # noqa: E402
from panel.models import Admin, ClientOperation, ClientOwnership, RenewalEvent, Server  # noqa: E402
from panel.services import client_mutation_queue as queue  # noqa: E402


class ClientMutationQueueTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.engine.dispose()
        _DB.cleanup()

    def setUp(self):
        with app.app_context():
            db.create_all()
            queue.Job.query.delete()
            ClientOperation.query.delete()
            if db.session.get(Server, 7) is None:
                db.session.add(Server(id=7, name='queue-test', host='https://example.invalid',
                                      username='unused', password='unused'))
            if not Admin.query.filter_by(username='queue-admin-0').first():
                db.session.add_all(Admin(username=f'queue-admin-{n}', password_hash='unused', role='superadmin',
                                         enabled=True, is_superadmin=True) for n in range(10))
            db.session.commit()
            self.actors = [a.id for a in Admin.query.filter(Admin.username.like('queue-admin-%'))
                           .order_by(Admin.id).all()]
        self.clients = [self.login(admin_id) for admin_id in self.actors]

    def login(self, admin_id):
        client = app.test_client()
        with client.session_transaction() as login:
            login['admin_id'] = admin_id
        return client

    def enqueue(self, number, email, *, actor=0, action='renew', payload=None):
        path = f'/api/client/7/1/{email}/{action}' if action != 'add' else '/api/client/7/1/add'
        return self.clients[actor].post(path, json=payload if payload is not None else {'days': 30},
                                        headers={'X-Eve-Client-Job': f'client-operation-{number}'})

    def test_ten_browsers_can_queue_and_run_different_accounts_together(self):
        for i in range(10):
            response = self.enqueue(i, f'user{i}', actor=i)
            self.assertEqual(response.status_code, 202, response.get_json())
        start = threading.Barrier(10, timeout=12)

        def renew(server_id, inbound_id, email):
            actor = session['admin_id']
            start.wait()
            return jsonify(success=True, email=email, actor=actor)

        with app.app_context(), patch.dict(app.view_functions, {'clients.renew_client': renew}):
            claims = []
            queue.xui_compat.resolve_compatibility(7, '3.11.0')
            try:
                with patch('panel.routes.clients._acquire_renew_lock', return_value='lock'):
                    with ThreadPoolExecutor(10) as workers:
                        for i in range(10):
                            claims.append(queue._claim_job(set(), {7} if i else set()))
                        self.assertTrue(all(claim and not claim[2] for claim in claims))
                        jobs = [workers.submit(queue._run_job, app, claim[0]) for claim in claims]
                        for job in jobs:
                            job.result(timeout=15)
            finally:
                queue.xui_compat.invalidate_compatibility(7)
        for i, client in enumerate(self.clients):
            result = client.get(f'/api/client-jobs/client-operation-{i}').get_json()
            self.assertEqual(result['result']['body'], {
                'success': True, 'email': f'user{i}', 'actor': self.actors[i],
            })
        denied = self.clients[1].get('/api/client-jobs/client-operation-0')
        self.assertEqual(denied.status_code, 404)

    def test_busy_account_stays_in_fifo_queue_and_retries_do_not_duplicate(self):
        self.assertEqual(self.enqueue(1, 'same').status_code, 202)
        self.assertEqual(self.enqueue(1, 'same').status_code, 202)
        conflict = self.enqueue(1, 'another')
        self.assertEqual(int(conflict.headers.get('X-Eve-Status', conflict.status_code)), 409)
        self.assertEqual(self.enqueue(2, 'SAME', actor=1).status_code, 202)
        self.assertEqual(self.enqueue(3, 'different', actor=1).status_code, 202)
        with app.app_context():
            first = queue._claim_job(set(), set())
            with patch('panel.routes.clients._acquire_renew_lock', return_value=None):
                queue._execute(app, first[0])
            self.assertEqual(db.session.get(queue.Job, first[0]).state, 'queued')
            self.assertEqual(queue.Job.query.count(), 3)
            self.assertIsNotNone(queue._claim_job(set(), set()))
            self.assertIsNone(queue._claim_job(set(), set()))
            db.session.get(queue.Job, first[0]).ready_at = queue._now() - timedelta(seconds=1)
            db.session.commit()
            self.assertEqual(queue._claim_job(set(), set())[0], first[0])

    def test_activity_shows_only_the_current_actors_active_and_finished_jobs(self):
        for number, action, actor in [(1, 'renew', 0), (2, 'edit', 0), (3, 'edit', 1)]:
            self.assertEqual(self.enqueue(number, f'user{number}', action=action, actor=actor).status_code, 202)
        url = '/api/client-operations/renewals'
        active = self.clients[0].get(url).get_json()
        self.assertEqual([job['action'] for job in active['active_jobs']], ['renew', 'edit'])
        self.assertEqual(active['finished_jobs'], [])
        with app.app_context():
            for job in queue.Job.query.all():
                queue._complete(job, 200, {'success': True, 'copy_text': 'private'})
        finished = self.clients[0].get(url).get_json()
        self.assertEqual(finished['active_jobs'], [])
        self.assertEqual(len(finished['finished_jobs']), 2)
        self.assertEqual(finished['finished_jobs'][0]['email'], 'user2')
        self.assertEqual(finished['finished_jobs'][0]['state'], 'done')
        self.assertNotIn('private', str(finished))

    def test_reseller_reads_but_cannot_control_admin_jobs_on_owned_accounts(self):
        with app.app_context():
            reseller = Admin(username='queue-shop', password_hash='unused', role='reseller',
                             enabled=True, created_at=queue._now() - timedelta(days=2))
            db.session.add(reseller)
            db.session.commit()
            reseller_id = reseller.id
            db.session.add(ClientOwnership(reseller_id=reseller_id, server_id=7, inbound_id=1,
                                           client_email='Owned',
                                           created_at=queue._now() - timedelta(days=1)))
            db.session.add(ClientOperation(
                idempotency_key='purchase-for-shop', request_hash='unused', action='add_client',
                admin_id=self.actors[0], billing_admin_id=reseller_id, server_id=7, inbound_id=1,
                client_email='owned', state='completed', amount=50))
            db.session.commit()
        shop = self.login(reseller_id)
        url = '/api/client-operations/renewals'
        try:
            self.assertEqual(self.enqueue(1, 'owned', action='edit').status_code, 202)
            self.assertEqual(self.enqueue(2, 'unowned', action='edit').status_code, 202)
            self.assertEqual(self.enqueue(3, 'owned').status_code, 202)
            self.assertEqual(self.enqueue(4, 'owned', action='add',
                                          payload={'email': 'owned'}).status_code, 202)
            data = shop.get(url).get_json()
            self.assertEqual(sorted((job['job_id'], job['mine']) for job in data['active_jobs']),
                             [('client-operation-1', False), ('client-operation-3', False)])
            self.assertEqual([(job['job_id'], job['mine'], job['revocable'])
                              for job in data['finished_jobs']], [('purchase-for-shop', False, False)])
            self.assertEqual(shop.get('/api/client-jobs').get_json()['jobs'], [])
            for path, method in (('/api/client-jobs/client-operation-3/cancel', shop.post),
                                 ('/api/client-jobs/client-operation-3', shop.get),
                                 ('/api/client-operations/purchase-for-shop/revoke', shop.post)):
                response = method(path)
                self.assertEqual(int(response.headers.get('X-Eve-Status', response.status_code)), 404, path)
            with app.app_context():
                for job in queue.Job.query.all():
                    queue._complete(job, 200, {'success': True, 'copy_text': 'private'})
            finished = shop.get(url).get_json()['finished_jobs']
            self.assertEqual(sorted((job['job_id'], job['mine']) for job in finished),
                             [('client-operation-1', False), ('client-operation-3', False),
                              ('purchase-for-shop', False)])
            self.assertNotIn('private', str(finished))
            boss = self.clients[0].get(url).get_json()['finished_jobs']
            self.assertEqual(len(boss), 5)
            self.assertTrue(all(job['mine'] for job in boss))
        finally:
            with app.app_context():
                ClientOwnership.query.filter_by(reseller_id=reseller_id).delete()
                Admin.query.filter_by(id=reseller_id).delete()
                db.session.commit()

    def test_owner_can_cancel_queued_add_but_cannot_cancel_running_renewal(self):
        self.assertEqual(self.enqueue(1, 'new', action='add', payload={'email': 'new'}).status_code, 202)
        self.assertEqual(self.enqueue(2, 'existing').status_code, 202)
        url = '/api/client-jobs/client-operation-1'
        self.assertEqual(self.clients[1].post(url + '/cancel').status_code, 404)
        for _ in range(2):
            self.assertEqual(self.clients[0].post(url + '/cancel').get_json(),
                             {'success': True, 'state': 'cancelled'})
        self.assertEqual(self.clients[0].get(url).get_json()['state'], 'cancelled')
        with app.app_context():
            claim = queue._claim_job(set(), set())
            self.assertEqual(db.session.get(queue.Job, claim[0]).public_id, 'client-operation-2')
            self.assertIsNone(queue.Job.query.filter_by(public_id='client-operation-1').one().request_data)
        running = self.clients[0].post('/api/client-jobs/client-operation-2/cancel')
        self.assertEqual(int(running.headers.get('X-Eve-Status', running.status_code)), 409)

    def test_completed_renewal_can_restore_terms_and_refund_once(self):
        before = dict(expiryTime=12345, totalGB=100, enable=False, status='ok')
        current = dict(id='original', subId='subscription', expiryTime=67890, totalGB=200, enable=True)
        with app.app_context():
            actor = db.session.get(Admin, self.actors[0])
            actor.credit = 20
            db.session.add(ClientOperation(
                idempotency_key='test-reverse-renew', request_hash='unused', action='renew',
                admin_id=actor.id, server_id=7, inbound_id=1, client_email='existing', state='completed',
                credit_reserved=True, amount=50,
                expected_json=dumps({'expected': current, 'context': {
                    'before_evidence': before, 'reversal_client_uuid': 'original',
                }}),
            ))
            db.session.commit()
        url = '/api/client-operations/test-reverse-renew/revoke'
        self.assertEqual(self.clients[1].post(url).status_code, 404)
        with patch('panel.services.client_reversal.xui.get_xui_session', return_value=(object(), None)), \
                patch('panel.services.client_reversal.xui.server_is_v3', return_value=False), \
                patch('panel.services.client_reversal._live', side_effect=[
                    (True, dict(current, id='replacement'), {}),
                    (True, current, {}), (True, dict(before, id='original'), {}),
                ]), patch('panel.services.client_reversal._write_terms') as write, \
                patch('app.patch_cached_client'):
            denied = self.clients[0].post(url)
            self.assertEqual(int(denied.headers.get('X-Eve-Status', denied.status_code)), 409)
            self.assertTrue(self.clients[0].post(url).get_json()['success'])
            self.assertTrue(self.clients[0].post(url).get_json()['success'])
            write.assert_called_once()
            self.assertEqual(write.call_args.args[-1], before)
        with app.app_context():
            self.assertEqual(db.session.get(Admin, self.actors[0]).credit, 70)
            self.assertEqual(ClientOperation.query.one().state, 'revoked')
            self.assertIsNotNone(RenewalEvent.query.filter_by(client_uuid='original').first())

    def test_completed_purchase_stays_unrefunded_until_deletion_is_verified(self):
        with app.app_context():
            actor = db.session.get(Admin, self.actors[0])
            actor.credit = 20
            db.session.add(ClientOperation(
                idempotency_key='test-reverse-purchase', request_hash='unused', action='add_client',
                admin_id=actor.id, server_id=7, inbound_id=1, client_email='new', state='completed',
                credit_reserved=True, amount=50,
                expected_json=dumps({'expected': {'client_uuid': 'original'}}),
            ))
            db.session.commit()
        url = '/api/client-operations/test-reverse-purchase/revoke'
        with patch('panel.services.client_reversal.xui.get_xui_session', return_value=(object(), None)), \
                patch('panel.services.client_reversal.xui.server_is_v3', return_value=False), \
                patch('panel.services.client_reversal._live', side_effect=[
                    (True, {'id': 'original'}, {}), (False, None, None), (True, None, None),
                ]), patch('app._delete_client_core') as delete, patch('app.remove_cached_client'):
            unverified = self.clients[0].post(url)
            self.assertEqual(int(unverified.headers.get('X-Eve-Status', unverified.status_code)), 409)
            with app.app_context():
                self.assertEqual(db.session.get(Admin, self.actors[0]).credit, 20)
                self.assertEqual(ClientOperation.query.one().state, 'revoking')
            self.assertTrue(self.clients[0].post(url).get_json()['success'])
            self.assertTrue(self.clients[0].post(url).get_json()['success'])
            delete.assert_called_once()
            self.assertEqual(delete.call_args.kwargs['expected_uuid'], 'original')
        with app.app_context():
            self.assertEqual(db.session.get(Admin, self.actors[0]).credit, 70)

    def test_edit_membership_and_fields_run_in_order_for_the_same_job(self):
        response = self.enqueue(4, 'old', action='edit', payload={
            'new_email': 'new', 'membership': {'mode': 'set', 'inbound_ids': [9]},
        })
        self.assertEqual(response.status_code, 202)
        calls = []

        def membership(server_id, email):
            calls.append(('membership', email, request.json['inbound_ids']))
            return jsonify(success=True)

        def edit(server_id, inbound_id, email):
            calls.append(('edit', email, inbound_id))
            return jsonify(success=True)

        with app.app_context(), patch.dict(app.view_functions, {
            'clients.set_client_inbounds': membership, 'clients.edit_client': edit,
        }), patch('panel.routes.clients._acquire_renew_lock', return_value='lock'):
            job_id, _, _ = queue._claim_job(set(), set())
            queue._execute(app, job_id)
        self.assertEqual(calls, [('membership', 'old', [9]), ('edit', 'old', 9)])
        result = self.clients[0].get('/api/client-jobs/client-operation-4').get_json()
        self.assertEqual(result['result']['body'], {'success': True, 'inbound_id': 9})

    def test_migration_can_run_after_create_all_or_on_an_existing_database(self):
        path = os.path.join(app.root_path, 'alembic', 'versions', '19d49347f3c2_client_mutation_queue.py')
        migration = run_path(path)
        engine = sa.create_engine('sqlite://')
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql('CREATE TABLE admins (id INTEGER PRIMARY KEY)')
                with Operations.context(MigrationContext.configure(connection)):
                    migration['upgrade']()
                    migration['upgrade']()
                indexes = sa.inspect(connection).get_indexes(queue.Job.__tablename__)
                self.assertEqual({item['name'] for item in indexes},
                                 {'ix_client_mutation_jobs_ready', 'ix_client_mutation_jobs_server'})
        finally:
            engine.dispose()

    def test_follow_up_work_runs_after_the_job_is_stored_and_cannot_change_it(self):
        seen = []

        def renew(server_id, inbound_id, email):
            def follow_up():
                job = db.session.get(queue.Job, job_id)
                seen.append((job.state, queue.mutation_running()))
                raise RuntimeError('cache write failed')

            g.after_job_stored.append(follow_up)
            return jsonify(success=True)

        self.assertEqual(self.enqueue(1, 'later').status_code, 202)
        with app.app_context():
            job_id = queue._claim_job(set(), set())[0]
        with patch.dict(app.view_functions, {'clients.renew_client': renew}):
            queue._run_job(app, job_id)
        self.assertEqual(seen, [('done', True)])
        with app.app_context():
            job = db.session.get(queue.Job, job_id)
            self.assertEqual(job.state, 'done')
            self.assertTrue(loads(job.result_data)['body']['success'])

    def test_queue_wait_is_measured_from_the_first_enqueue(self):
        seen = []

        def renew(server_id, inbound_id, email):
            seen.append(g.get('queue_wait_ms'))
            return jsonify(success=True)

        with patch.object(queue, "time", SimpleNamespace(time=lambda: 1000.0)):
            self.assertEqual(self.enqueue(1, 'waits').status_code, 202)
        with patch.object(queue, "time", SimpleNamespace(time=lambda: 1001.0)):
            # queued_at is not part of the fingerprint: the same id still matches.
            self.assertEqual(self.enqueue(1, 'waits').status_code, 202)
        with app.app_context(), patch.dict(app.view_functions, {'clients.renew_client': renew}):
            job_id = queue.Job.query.one().id
            with patch('panel.routes.clients._acquire_renew_lock', return_value=None):
                queue._execute(app, job_id)
            with patch.object(queue, "time", SimpleNamespace(time=lambda: 1003.5)), \
                    patch('panel.routes.clients._acquire_renew_lock', return_value='lock'):
                queue._execute(app, job_id)
        self.assertEqual(seen, [3500])

    def test_queue_wait_is_unknown_for_old_jobs_and_never_negative(self):
        seen = []

        def renew(server_id, inbound_id, email):
            seen.append(g.get('queue_wait_ms'))
            return jsonify(success=True)

        for number in (1, 2):
            self.assertEqual(self.enqueue(number, f'old{number}').status_code, 202)
        with app.app_context(), patch.dict(app.view_functions, {'clients.renew_client': renew}), \
                patch('panel.routes.clients._acquire_renew_lock', return_value='lock'):
            for number, queued_at in ((1, None), (2, 4e12)):
                job = queue.Job.query.filter_by(public_id=f'client-operation-{number}').one()
                data = loads(job.request_data)
                data.pop('queued_at')
                if queued_at:
                    data['queued_at'] = queued_at
                job.request_data = dumps(data)
                db.session.commit()
                queue._execute(app, job.id)
        self.assertEqual(seen, [None, 0])

    def test_slow_renew_log_counts_the_queue_wait_and_hides_the_account(self):
        with patch.object(queue, "time", SimpleNamespace(time=lambda: 1000.0)):
            self.assertEqual(self.enqueue(1, 'secretaccount').status_code, 202)
        with app.app_context(), patch.object(queue, "time", SimpleNamespace(time=lambda: 1005.0)), \
                patch('app.get_xui_session', return_value=(None, 'panel down')), \
                self.assertLogs(app.logger, 'INFO') as logs:
            queue._execute(app, queue.Job.query.one().id)
            body = loads(queue.Job.query.one().result_data)['body']
        self.assertEqual(body['timing']['queue_wait_ms'], 5000)
        lines = [line for line in logs.output if 'Renew timing' in line]
        self.assertEqual(len(lines), 1, logs.output)
        self.assertNotIn('secretaccount', lines[0])

    def test_enqueue_wakes_the_dispatcher_process_without_account_data(self):
        published = []
        fake = SimpleNamespace(publish=lambda channel, data: published.append((channel, data)))
        with patch.object(queue, 'get_redis', return_value=fake):
            self.assertEqual(self.enqueue(1, 'secretaccount').status_code, 202)
        self.assertEqual(published, [(queue.WAKE_CHANNEL, '1')])

    def test_enqueue_succeeds_without_redis_or_when_publishing_fails(self):
        def boom(*_args):
            raise ConnectionError('redis down')

        for number, fake in ((1, None), (2, SimpleNamespace(publish=boom))):
            with patch.object(queue, 'get_redis', return_value=fake):
                self.assertEqual(self.enqueue(number, f'calm{number}').status_code, 202)

    def test_one_listener_wakes_the_dispatcher_and_survives_a_lost_connection(self):
        woken, finish, closed, subscribed, backoffs = (
            threading.Event(), threading.Event(), [], [], [])

        class PubSub:
            def subscribe(self, channel):
                subscribed.append(channel)
                if len(subscribed) == 1:
                    raise ConnectionError('lost')

            def get_message(self, timeout):
                if not woken.is_set():
                    return {'type': 'message', 'data': '1'}
                finish.wait(5)
                raise SystemExit  # ends the daemon thread quietly

            def close(self):
                closed.append(True)

        class Wake:
            def set(self):
                woken.set()

        fake = SimpleNamespace(pubsub=lambda **_kwargs: PubSub())
        clock = SimpleNamespace(sleep=backoffs.append, time=time.time)
        with patch.object(queue, 'get_redis', return_value=fake), \
                patch.object(queue, '_WAKE', Wake()), patch.object(queue, 'time', clock), \
                patch.object(queue, '_wake_listener', None):
            queue._start_wake_listener()
            thread = queue._wake_listener
            self.assertTrue(woken.wait(5))
            queue._start_wake_listener()
            self.assertIs(queue._wake_listener, thread, 'a second start must not add a thread')
            finish.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(subscribed, [queue.WAKE_CHANNEL] * 2)
        self.assertEqual((len(backoffs), len(closed)), (1, 2))

    def test_listener_is_not_started_without_redis(self):
        with patch.object(queue, 'get_redis', return_value=None), \
                patch.object(queue, '_wake_listener', None):
            queue._start_wake_listener()
            self.assertIsNone(queue._wake_listener)

    def test_job_status_polling_outlasts_the_default_hourly_limit(self):
        limiter.reset()
        self.addCleanup(limiter.reset)
        self.assertEqual(self.enqueue(1, 'polled').status_code, 202)
        statuses = {self.clients[0].get('/api/client-jobs/client-operation-1').status_code
                    for _ in range(501)}
        self.assertEqual(statuses, {200})
        limits = limiter.limit_manager.decorated_limits('panel.routes.clients.client_job.client_job')
        self.assertEqual(sorted(str(item.limit) for item in limits),
                         ['40000 per 1 day', '6000 per 1 hour'])

    def test_job_does_not_run_if_its_panel_address_changes(self):
        self.assertEqual(self.enqueue(9, 'account').status_code, 202)
        with app.app_context():
            panel = db.session.get(Server, 7)
            original_host = panel.host
            panel.host = 'https://replacement.invalid'
            db.session.commit()
            try:
                job_id, _, _ = queue._claim_job(set(), set())
                with patch.dict(app.view_functions, {'clients.renew_client': self.fail}):
                    queue._execute(app, job_id)
            finally:
                panel.host = original_host
                db.session.commit()
        job = self.clients[0].get('/api/client-jobs/client-operation-9').get_json()
        self.assertEqual(job['result']['status'], 409)


class MutationRunningTests(unittest.TestCase):
    """The in-process flag the refresh scheduler reads."""

    def test_it_is_set_while_a_job_runs_and_released_when_the_job_fails(self):
        seen = []

        def execute(_app, _job_id):
            seen.append(queue.mutation_running())

        def fail(_app, _job_id):
            execute(_app, _job_id)
            raise RuntimeError('boom')

        self.assertFalse(queue.mutation_running())
        with patch.object(queue, '_execute', execute):
            queue._run_job(app, 'none')
        self.assertFalse(queue.mutation_running())
        with patch.object(queue, '_execute', fail), \
                patch.object(queue, '_mark_interrupted'):
            queue._run_job(app, 'none')
        self.assertEqual(seen, [True, True])
        self.assertFalse(queue.mutation_running())
