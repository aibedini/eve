import base64
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

_database = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_database.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _database.name.replace(os.sep, '/'))
os.environ.setdefault('SESSION_SECRET', 'royalty-followup-test')
os.environ.setdefault('SERVER_PASSWORD_KEY', base64.urlsafe_b64encode(b'0' * 32).decode())
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'
os.environ['EVE_SKIP_IMPORT_MIGRATIONS'] = '1'

from app import app, db
from panel.models import Admin, RenewalEvent, Server, ServiceNotificationEvent, ServiceObservedState, SmsSendLog
from panel.services import royalty_followup as followup


class RoyaltyFollowupTests(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        db.create_all()
        for model in (RenewalEvent, ServiceNotificationEvent, ServiceObservedState, SmsSendLog, Server, Admin):
            model.query.delete()
        server = Server(name='ECO4', host='https://panel.test', username='fixture', password='')
        admin = Admin(username='royalty-admin', password_hash='x', role='superadmin', is_superadmin=True)
        db.session.add_all([server, admin])
        db.session.commit()
        self.sid = server.id
        self.admin_id = admin.id
        self.now = datetime(2026, 12, 12, 16)

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def sent(self, email, *, days=0, state='expired', status='sent', text=None):
        row = SmsSendLog(email=email, server_id=self.sid, state=state, status=status,
                         created_at=self.now - timedelta(days=days, hours=1), message_text=text)
        db.session.add(row)
        db.session.commit()
        return row

    def test_groups_successful_sms_excludes_verified_renewals_and_counts_messages(self):
        self.sent('time-user', days=2)
        self.sent('time-user', text='Renew your account')
        self.sent('volume-user', state='ended')
        self.sent('failed-user', status='failed')
        self.sent('renewed-user')
        db.session.add(RenewalEvent(server_id=self.sid, sub_id='renewed', client_email_snapshot='renewed-user',
                                    renewed_at=self.now, event_type='renewal', verified=True))
        db.session.add(RenewalEvent(server_id=self.sid, sub_id='volume', client_email_snapshot='volume-user',
                                    renewed_at=self.now, event_type='inferred_reset', verified=False))
        db.session.commit()
        result = followup.list_cases(7, 1, '', 'all', self.now)
        self.assertEqual((result['total'], result['time_count'], result['volume_count']), (2, 1, 1))
        row = next(item for item in result['items'] if item['email'] == 'time-user')
        self.assertEqual(row['sms_count'], 2)
        log = db.session.get(SmsSendLog, row['id'])
        history = followup.message_history(log, page=1, now=self.now)['items']
        self.assertEqual([item['text'] for item in history], ['Renew your account', None])

    def test_window_uses_known_expiry_instead_of_sms_date(self):
        log = self.sent('time-user', days=8, state='near_expiry')
        log.service_key = f'eve:{self.sid}:fixture'
        db.session.add(ServiceObservedState(service_key=log.service_key, server_id=self.sid,
                                             last_expiry_ms=followup._ms(self.now - timedelta(hours=2))))
        db.session.commit()
        self.assertEqual(followup.list_cases(1, 1, '', 'all', self.now)['total'], 1)

    def test_followup_requires_superadmin_and_post_never_sends_inline(self):
        log = self.sent('time-user')
        client = app.test_client()
        self.assertEqual(client.get('/api/royalty/follow-up').status_code, 401)
        with client.session_transaction() as session:
            session['admin_id'] = self.admin_id
        with patch.object(followup, 'get_case', return_value=(log, None, None, None)), \
             patch.object(followup, 'queue_sms', return_value='queued') as queue:
            response = client.post(f'/api/royalty/follow-up/{log.id}/sms', json={})
        self.assertEqual(response.status_code, 202)
        queue.assert_called_once()

    def test_followup_queues_one_durable_event_per_sent_reminder(self):
        log = self.sent('time-user')
        snapshot = {'inbounds': [{'id': 5, 'server_id': self.sid,
                                  'clients': [{'email': 'time-user', 'id': 'customer-uuid', 'comment': ''}]}]}
        with patch.object(followup, 'GLOBAL_SERVER_DATA', snapshot), \
             patch('panel.jobs.messaging._account_has_reseller_owner', return_value=False), \
             patch('panel.jobs.messaging._get_sms_runtime_settings', return_value={'enabled': True}), \
             patch('panel.jobs.messaging._classify_cached_client_state', return_value='expired'), \
             patch('panel.jobs.messaging._sms_depletion_state_still_valid', return_value=(True, None)):
            case = followup.get_case(log.id)
            self.assertEqual(followup.queue_sms(case, self.now), 'queued')
            self.assertEqual(followup.queue_sms(case, self.now), 'already_queued')
        event = ServiceNotificationEvent.query.one()
        self.assertEqual((event.source, event.status, event.notification_kind), ('royalty_followup', 'pending', 'expired'))
