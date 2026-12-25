import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import event

_DB_FILE = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB_FILE.close()
os.environ['DATABASE_URL'] = f"sqlite:///{_DB_FILE.name.replace(os.sep, '/')}"
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'
os.environ['EVE_SKIP_IMPORT_MIGRATIONS'] = '1'

from app import (  # noqa: E402
    Admin, AdminPermission, Announcement, AnnouncementDelivery, ClientOwnership, Server, SmsSendLog,
    app, db,
)
from panel.core.redis_client import GLOBAL_SERVER_DATA  # noqa: E402
from panel.jobs.messaging import (  # noqa: E402
    _announcement_campaign_recipients,
    _estimate_sms_campaign_duration,
    _queue_announcement_campaign,
    _refresh_pending_sms_statuses,
    _run_announcement_campaign_batch,
)
from panel.routes.content import _parse_announcement_payload  # noqa: E402


class AnnouncementCampaignTests(unittest.TestCase):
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
        try:
            os.unlink(_DB_FILE.name)
        except OSError:
            pass

    def setUp(self):
        self.previous_inbounds = GLOBAL_SERVER_DATA.get('inbounds')
        self.admin = Admin(username='campaign-admin', role='superadmin', enabled=True, is_superadmin=True)
        self.admin.set_password('StrongPassword123!')
        self.server = Server(name='Campaign server', host='https://campaign.test', username='u', password='p')
        db.session.add_all([self.admin, self.server])
        db.session.commit()
        GLOBAL_SERVER_DATA['inbounds'] = [{
            'id': 11, 'server_id': self.server.id, 'server_name': self.server.name,
            'clients': [
                {'email': 'first', 'comment': '09121234567', 'expiryTimestamp': 0,
                 'remaining_formatted': '10 GB', 'subId': 'sub-a'},
                {'email': 'duplicate', 'comment': '+989121234567', 'expiryTimestamp': 0,
                 'remaining_formatted': '8 GB', 'subId': 'sub-b'},
                {'email': 'optout', 'comment': '09120000000 #nosms', 'expiryTimestamp': 0,
                 'remaining_formatted': '4 GB', 'subId': 'sub-c'},
                {'email': 'missing', 'comment': '', 'expiryTimestamp': 0,
                 'remaining_formatted': '2 GB', 'subId': 'sub-d'},
            ],
        }]

    def tearDown(self):
        GLOBAL_SERVER_DATA['inbounds'] = self.previous_inbounds or []
        db.session.rollback()
        AnnouncementDelivery.query.delete()
        Announcement.query.delete()
        SmsSendLog.query.delete()
        ClientOwnership.query.delete()
        Server.query.delete()
        AdminPermission.query.delete()
        Admin.query.delete()
        db.session.commit()

    def test_outbound_payload_does_not_require_subscription_window(self):
        payload, error = _parse_announcement_payload({
            'channel': 'sms', 'message': 'Hello {account_name}', 'targets': '*',
            'delivery_mode': 'daily', 'daily_limit': 25,
        })
        self.assertIsNone(error)
        self.assertEqual('sms', payload['channel'])
        self.assertEqual('daily', payload['delivery_mode'])
        self.assertEqual(25, payload['daily_limit'])
        self.assertGreater(payload['end_at'], payload['start_at'])

    def test_sub_manager_renders_campaign_controls(self):
        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = self.admin.id
            session_data['admin_username'] = self.admin.username
            session_data['role'] = 'superadmin'
            session_data['is_superadmin'] = True
        response = client.get('/sub-manager')
        self.assertEqual(200, response.status_code)
        html = response.get_data(as_text=True)
        self.assertIn('id="announcement-channel"', html)
        self.assertIn('id="announcement-recipient-preview"', html)
        self.assertIn('id="announcement-count-recipients"', html)
        self.assertIn('annRenderRecipientPreview(data)', html)
        self.assertIn('class="ann-preview-table"', html)
        self.assertIn('Excluded or cleaned up', html)
        self.assertIn('Estimated duration', html)
        self.assertIn('id="announcement-owner-filters"', html)
        self.assertIn('id="announcement-status-filters"', html)
        self.assertIn('id="announcement-failures-modal"', html)
        self.assertIn('resendSelectedAnnouncementFailures', html)
        self.assertIn("['remaining_volume', _t('Remaining volume')]", html)

    def test_sms_eta_uses_daily_segment_cap_and_send_pace(self):
        estimate = _estimate_sms_campaign_duration(
            450, 450, cfg={
                'daily_limit': 200, 'send_pace_seconds': 3,
                'quiet_enabled': False,
            })
        self.assertEqual(200, estimate['recipients_per_day'])
        self.assertEqual('SMS daily segment limit', estimate['bottleneck'])
        self.assertGreater(estimate['seconds'], 2 * 86400)

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_sms_preview_deduplicates_numbers_and_honors_opt_out(self, load_snapshot):
        recipients, stats = _announcement_campaign_recipients('sms', '*')
        self.assertEqual(1, len(recipients))
        self.assertEqual('+989121234567', recipients[0]['recipient'])
        self.assertEqual(1, stats['duplicates'])
        self.assertEqual(1, stats['opted_out'])
        self.assertEqual(1, stats['missing_contact'])

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_preview_api_estimates_rendered_sms_segments(self, load_snapshot):
        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = self.admin.id
            session_data['role'] = 'superadmin'
            session_data['is_superadmin'] = True
        response = client.post('/api/announcements/preview', json={
            'channel': 'sms', 'targets': '*', 'message': 'Hello {account_name}',
        })
        data = response.get_json()
        self.assertEqual(200, response.status_code)
        self.assertTrue(data['success'])
        self.assertEqual(1, data['unique'])
        self.assertEqual(1, data['sms']['estimated_total_segments'])
        self.assertGreater(data['eta']['seconds'], 0)

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_sms_audience_filters_owner_and_multiselect_state(self, load_snapshot):
        reseller = Admin(username='reseller-owner', role='reseller', enabled=True)
        reseller.set_password('StrongPassword123!')
        db.session.add(reseller)
        db.session.flush()
        db.session.add(ClientOwnership(
            reseller_id=reseller.id, server_id=self.server.id, inbound_id=11,
            client_email='first',
        ))
        db.session.commit()
        GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]['service_state'] = 'expired'
        GLOBAL_SERVER_DATA['inbounds'][0]['clients'][1]['service_state'] = 'volume_low'

        recipients, stats = _announcement_campaign_recipients(
            'sms', '*', ['reseller'], ['expired'])

        self.assertEqual(['first'], [row['email'] for row in recipients])
        self.assertGreaterEqual(stats['owner_filtered'], 1)
        self.assertEqual('reseller', recipients[0]['context']['owner_type'])

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_inactive_account_is_not_treated_as_active_other(self, load_snapshot):
        GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]['service_state'] = 'inactive'

        recipients, stats = _announcement_campaign_recipients(
            'sms', '*', ['system', 'unowned'], ['other'])

        self.assertNotIn('first', [row['email'] for row in recipients])
        self.assertGreaterEqual(stats['status_filtered'], 1)

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_saved_campaign_persists_recipient_estimate(self, load_snapshot):
        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = self.admin.id
            session_data['role'] = 'superadmin'
            session_data['is_superadmin'] = True

        response = client.post('/api/announcements', json={
            'channel': 'sms', 'message': 'Hello {account_name}', 'targets': '*',
            'delivery_mode': 'all',
            'audience_owner_types': ['system', 'unowned'],
            'audience_statuses': ['other'],
        })

        self.assertEqual(200, response.status_code)
        data = response.get_json()['announcement']
        self.assertEqual(1, data['recipient_estimate']['unique'])
        self.assertIsNotNone(data['recipient_estimated_at'])
        self.assertIn('estimated_total_segments', data['recipient_estimate']['sms'])

        db.session.expire_all()
        saved = db.session.get(Announcement, data['id'])
        self.assertEqual(1, json.loads(saved.recipient_estimate)['unique'])

    @mock.patch('panel.jobs.messaging._send_sms_via_gmweb')
    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_queued_inactive_account_is_skipped_before_send(self, load_snapshot, send_sms):
        GLOBAL_SERVER_DATA['inbounds'][0]['clients'][0]['service_state'] = 'inactive'
        row = Announcement(
            message='Hello', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='queued', total_count=1,
            audience_owner_types='["system","unowned"]',
            audience_statuses='["other"]', created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        delivery = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989121234567',
            recipient='+989121234567', email='first', server_id=self.server.id,
            inbound_id=11, context_json='{"account_name":"first"}', status='pending',
        )
        db.session.add(delivery)
        db.session.commit()

        with mock.patch('panel.jobs.messaging._get_gmweb_send_capacity', return_value={
                'ok': True,
                'announcement': {'available': 10, 'recommended_batch_size': 10},
        }):
            processed = _run_announcement_campaign_batch(batch_size=1)

        db.session.refresh(delivery)
        self.assertEqual(1, processed)
        self.assertEqual('skipped', delivery.status)
        self.assertEqual('audience_changed', delivery.last_error)
        send_sms.assert_not_called()

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    def test_edit_running_campaign_keeps_sent_rows_and_adds_only_new_recipient(self, load_snapshot):
        row = Announcement(
            message='Old {account_name}', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='completed', total_count=1, sent_count=1,
            created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        db.session.add(AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989121234567',
            recipient='+989121234567', email='first', server_id=self.server.id,
            inbound_id=11, context_json='{"account_name":"first"}', status='sent',
            sent_at=datetime.utcnow(), processed_at=datetime.utcnow(),
        ))
        GLOBAL_SERVER_DATA['inbounds'][0]['clients'].append({
            'email': 'new-user', 'comment': '09123334455', 'expiryTimestamp': 0,
            'remaining_formatted': '6 GB', 'service_state': 'active', 'subId': 'sub-new',
        })
        db.session.commit()

        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = self.admin.id
            session_data['role'] = 'superadmin'
            session_data['is_superadmin'] = True
        response = client.put(f'/api/announcements/{row.id}', json={
            'channel': 'sms', 'message': 'Edited {account_name}', 'targets': '*',
            'delivery_mode': 'all',
            'audience_owner_types': ['system', 'unowned'],
            'audience_statuses': ['other'],
        })

        self.assertEqual(200, response.status_code)
        db.session.refresh(row)
        deliveries = AnnouncementDelivery.query.filter_by(announcement_id=row.id).all()
        self.assertEqual(2, len(deliveries))
        self.assertEqual(1, sum(delivery.status == 'sent' for delivery in deliveries))
        self.assertEqual(1, sum(delivery.status == 'pending' for delivery in deliveries))
        self.assertEqual('queued', row.status)
        self.assertEqual('Edited {account_name}', row.message)

    @mock.patch('panel.jobs.messaging.load_snapshot_from_redis')
    @mock.patch('panel.jobs.messaging._get_sms_runtime_settings')
    def test_queue_materializes_unique_delivery_rows(self, runtime, load_snapshot):
        runtime.return_value = {'enabled': True, 'base_url': 'https://sms.test', 'api_key': 'secret'}
        row = Announcement(
            message='Hello {account_name}', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='draft', created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.commit()
        _queue_announcement_campaign(row)
        db.session.commit()
        self.assertEqual('queued', row.status)
        self.assertEqual(1, row.total_count)
        self.assertEqual(1, AnnouncementDelivery.query.filter_by(announcement_id=row.id).count())

    @mock.patch('panel.jobs.messaging._sms_account_opted_out', return_value=False)
    @mock.patch('panel.jobs.messaging._sms_in_quiet_hours', return_value=False)
    @mock.patch('panel.jobs.messaging._get_sms_runtime_settings', return_value={'enabled': True})
    @mock.patch('panel.jobs.messaging._send_sms_via_gmweb')
    def test_worker_renders_personal_variables_and_finishes(self, send_sms, runtime, quiet, opted_out):
        send_sms.return_value = {
            'sent': True, 'accepted': True, 'terminal': False,
            'reason': None, 'request_id': 'request-1', 'status': 'queued',
            'priority': 'announcement', 'priority_level': 10,
        }
        row = Announcement(
            message='Hello {account_name} on {server_name}', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='queued', total_count=1, created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        db.session.add(AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:989121234567', recipient='989121234567',
            email='first', server_id=self.server.id, inbound_id=11,
            context_json='{"account_name":"first","server_name":"Campaign server"}',
        ))
        db.session.commit()

        with mock.patch('panel.jobs.messaging._get_gmweb_send_capacity', return_value={
                'ok': True,
                'announcement': {'available': 10, 'recommended_batch_size': 10},
        }):
            self.assertEqual(1, _run_announcement_campaign_batch())
        db.session.refresh(row)
        self.assertEqual('sending', row.status)
        self.assertEqual(0, row.sent_count)
        self.assertEqual('Hello first on Campaign server', send_sms.call_args.args[1])
        delivery = AnnouncementDelivery.query.filter_by(announcement_id=row.id).one()
        self.assertEqual('request-1', delivery.gateway_request_id)
        self.assertEqual('queued', delivery.status)
        self.assertEqual('announcement', send_sms.call_args.kwargs['priority'])
        self.assertTrue(send_sms.call_args.kwargs['idempotency_key'].endswith('-r0'))

    def test_failed_report_and_selected_resend_preserve_sent_rows(self):
        row = Announcement(
            message='Retry me', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='completed', total_count=3, sent_count=1,
            failed_count=2, created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        sent = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989120000001',
            recipient='+989120000001', email='sent', status='sent',
            context_json='{"account_name":"sent"}', sent_at=datetime.utcnow(),
            processed_at=datetime.utcnow(),
        )
        failed_gmweb = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989120000002',
            recipient='+989120000002', email='gateway-user', status='failed', attempts=5,
            context_json='{"account_name":"gateway-user","server_name":"Campaign server"}',
            last_error='provider rejected destination', last_error_source='gmweb',
            gateway_request_id='failed-request', gateway_state='failed',
            processed_at=datetime.utcnow(),
        )
        failed_panel = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989120000003',
            recipient='+989120000003', email='panel-user', status='failed', attempts=5,
            context_json='{"account_name":"panel-user"}',
            last_error='connection timeout', last_error_source='panel',
            processed_at=datetime.utcnow(),
        )
        db.session.add_all([sent, failed_gmweb, failed_panel])
        db.session.commit()

        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = self.admin.id
            session_data['role'] = 'superadmin'
            session_data['is_superadmin'] = True

        report = client.get(f'/api/announcements/{row.id}/failures').get_json()
        self.assertEqual(2, report['total'])
        by_email = {item['email']: item for item in report['failures']}
        self.assertEqual('gmweb', by_email['gateway-user']['source'])
        self.assertEqual('provider rejected destination', by_email['gateway-user']['reason'])
        self.assertEqual('panel', by_email['panel-user']['source'])

        response = client.post(
            f'/api/announcements/{row.id}/failures/resend',
            json={'delivery_ids': [failed_gmweb.id]},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual(1, response.get_json()['resent_count'])
        db.session.refresh(row)
        db.session.refresh(sent)
        db.session.refresh(failed_gmweb)
        db.session.refresh(failed_panel)
        self.assertEqual('sent', sent.status)
        self.assertEqual('retry', failed_gmweb.status)
        self.assertEqual(1, failed_gmweb.resend_count)
        self.assertIsNone(failed_gmweb.last_error)
        self.assertIsNone(failed_gmweb.gateway_request_id)
        self.assertEqual('failed', failed_panel.status)
        self.assertEqual('queued', row.status)

        bulk_response = client.post(
            f'/api/announcements/{row.id}/failures/resend', json={})
        self.assertEqual(200, bulk_response.status_code)
        self.assertEqual(1, bulk_response.get_json()['resent_count'])
        db.session.refresh(sent)
        db.session.refresh(failed_panel)
        self.assertEqual('sent', sent.status)
        self.assertEqual('retry', failed_panel.status)
        self.assertEqual(1, failed_panel.resend_count)

    @mock.patch('panel.jobs.messaging.requests.get')
    @mock.patch('panel.jobs.messaging._get_sms_runtime_settings')
    def test_terminal_gmweb_failure_updates_campaign_delivery(self, runtime, get_status):
        runtime.return_value = {
            'base_url': 'https://sms.test', 'api_key': 'secret', 'timeout_seconds': 5,
        }
        response = mock.Mock(status_code=200)
        response.json.return_value = {
            'status': 'failed', 'state': 'failed', 'stage': 'provider',
            'terminal': True, 'successful': False,
            'failedReason': 'operator rejected message',
        }
        get_status.return_value = response
        row = Announcement(
            message='Hello', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='completed', total_count=1, sent_count=1,
            created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        delivery = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989120000004',
            recipient='+989120000004', email='later-failed', status='sent',
            context_json='{}', gateway_request_id='request-later-failed',
            sent_at=datetime.utcnow(), processed_at=datetime.utcnow(),
        )
        log = SmsSendLog(
            email='later-failed', server_id=0, state='announcement',
            recipient='0912***0004', status='queued', request_id='request-later-failed',
            terminal=False,
        )
        db.session.add_all([delivery, log])
        db.session.commit()

        self.assertEqual(1, _refresh_pending_sms_statuses())
        db.session.refresh(row)
        db.session.refresh(delivery)
        self.assertEqual('failed', delivery.status)
        self.assertEqual('operator rejected message', delivery.last_error)
        self.assertEqual('gmweb', delivery.last_error_source)
        self.assertEqual(1, row.failed_count)
        self.assertEqual(0, row.sent_count)

    def test_unverified_is_terminal_manual_review_and_cannot_be_resent(self):
        row = Announcement(
            message='Review', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='sending', total_count=1,
            created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        delivery = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989121111111',
            recipient='+989121111111', email='review-user', server_id=self.server.id,
            inbound_id=11, context_json='{}', status='queued', attempts=1,
            gateway_request_id='send_unverified', gateway_state='queued',
        )
        log = SmsSendLog(
            email='review-user', server_id=self.server.id, server_name=self.server.name,
            state='announcement', recipient='9891***111', status='queued',
            request_id='send_unverified', terminal=False,
        )
        db.session.add_all([delivery, log])
        db.session.commit()

        response = mock.Mock(status_code=200)
        response.json.return_value = {
            'requestId': 'send_unverified', 'jobId': '99',
            'status': 'unverified', 'state': 'unverified',
            'terminal': True, 'successful': False,
            'priority': 'announcement', 'priorityLevel': 10,
            'stage': 'unverified_manual_review', 'submittedOnce': True,
            'verificationStatus': 'manual_review_required',
            'verificationAttempts': 3,
            'requestedTo': '+989121111111', 'sentTo': '+989121111111',
            'recipientEvidence': {'source': 'outgoing_bubble'},
        }
        with mock.patch('panel.jobs.messaging._get_sms_runtime_settings', return_value={
                'base_url': 'https://sms.test', 'api_key': 'secret', 'timeout_seconds': 5,
        }), mock.patch('panel.jobs.messaging.requests.get', return_value=response):
            self.assertEqual(1, _refresh_pending_sms_statuses())

        db.session.refresh(delivery)
        db.session.refresh(log)
        db.session.refresh(row)
        self.assertEqual('manual_review', delivery.status)
        self.assertEqual('unverified_manual_review', delivery.last_error)
        self.assertEqual('manual_review', log.status)
        self.assertTrue(log.submitted_once)
        self.assertEqual('manual_review_required', log.verification_status)
        self.assertEqual('announcement', log.priority)
        self.assertEqual('completed', row.status)

        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = self.admin.id
            session_data['role'] = 'superadmin'
            session_data['is_superadmin'] = True
        failures = client.get(f'/api/announcements/{row.id}/failures').get_json()
        self.assertFalse(failures['failures'][0]['can_resend'])
        resend = client.post(
            f'/api/announcements/{row.id}/failures/resend',
            json={'delivery_ids': [delivery.id]},
        )
        self.assertEqual(200, resend.status_code)
        self.assertEqual('409', resend.headers.get('X-Eve-Status'))
        self.assertFalse(resend.get_json()['success'])

    @mock.patch('panel.jobs.messaging._sms_account_opted_out', return_value=False)
    @mock.patch('panel.jobs.messaging._sms_in_quiet_hours', return_value=False)
    @mock.patch('panel.jobs.messaging._get_sms_runtime_settings', return_value={'enabled': True})
    @mock.patch('panel.jobs.messaging._send_sms_via_gmweb')
    def test_announcement_queue_full_releases_delivery_for_retry(
            self, send_sms, runtime, quiet, opted_out):
        send_sms.return_value = {
            'sent': False, 'accepted': False, 'status_code': 429,
            'error_code': 'announcement_queue_full',
            'reason': 'http_429: announcement_queue_full',
            'retry_after_seconds': 60, 'priority': 'announcement',
            'priority_level': 10,
        }
        row = Announcement(
            message='Bulk', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='all', status='queued', total_count=1,
            created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        delivery = AnnouncementDelivery(
            announcement_id=row.id, recipient_key='sms:+989122222222',
            recipient='+989122222222', email='queue-user', server_id=self.server.id,
            inbound_id=11, context_json='{}', status='pending',
        )
        db.session.add(delivery)
        db.session.commit()

        with mock.patch('panel.jobs.messaging._get_gmweb_send_capacity', return_value={
                'ok': True,
                'announcement': {'available': 1, 'recommended_batch_size': 50},
        }):
            self.assertEqual(1, _run_announcement_campaign_batch())

        db.session.refresh(delivery)
        db.session.refresh(row)
        self.assertEqual('retry', delivery.status)
        self.assertEqual('queued', row.status)
        self.assertEqual('gmweb', delivery.last_error_source)
        self.assertIsNotNone(delivery.next_attempt_at)
        self.assertEqual('announcement', send_sms.call_args.kwargs['priority'])

    @mock.patch('panel.jobs.messaging._sms_account_opted_out', return_value=False)
    @mock.patch('panel.jobs.messaging._sms_in_quiet_hours', return_value=False)
    @mock.patch('panel.jobs.messaging._get_sms_runtime_settings', return_value={'enabled': True})
    @mock.patch('panel.jobs.messaging._send_sms_via_gmweb', return_value={'sent': True, 'reason': None})
    def test_daily_mode_stops_at_campaign_recipient_limit(self, send_sms, runtime, quiet, opted_out):
        row = Announcement(
            message='Hello {account_name}', channel='sms', targets='*', all_servers=True,
            start_at=datetime.utcnow(), end_at=datetime.utcnow() + timedelta(days=1),
            delivery_mode='daily', daily_limit=1, status='queued', total_count=2,
            created_by='campaign-admin',
        )
        db.session.add(row)
        db.session.flush()
        for index in (1, 2):
            db.session.add(AnnouncementDelivery(
                announcement_id=row.id, recipient_key=f'sms:+98912000000{index}',
                recipient=f'+98912000000{index}', email=f'user-{index}', server_id=self.server.id,
                inbound_id=11, context_json=f'{{"account_name":"user-{index}"}}',
            ))
        db.session.commit()

        capacity = {
            'ok': True,
            'announcement': {'available': 10, 'recommended_batch_size': 10},
        }
        with mock.patch('panel.jobs.messaging._get_gmweb_send_capacity', return_value=capacity):
            self.assertEqual(1, _run_announcement_campaign_batch(batch_size=25))
        self.assertEqual(1, send_sms.call_count)
        self.assertEqual(1, AnnouncementDelivery.query.filter_by(
            announcement_id=row.id, status='pending').count())
        with mock.patch('panel.jobs.messaging._get_gmweb_send_capacity', return_value=capacity):
            self.assertEqual(0, _run_announcement_campaign_batch(batch_size=25))
        db.session.refresh(row)
        self.assertEqual('queued', row.status)


    def _client(self, admin=None):
        admin = admin or self.admin
        client = app.test_client()
        with client.session_transaction() as session_data:
            session_data['admin_id'] = admin.id
            session_data['admin_username'] = admin.username
            session_data['role'] = admin.role
            session_data['is_superadmin'] = admin.is_superadmin
        return client

    def _reseller(self, **kwargs):
        reseller = Admin(username='campaign-reseller', role='reseller', enabled=True, **kwargs)
        reseller.set_password('StrongPassword123!')
        db.session.add(reseller)
        db.session.commit()
        return reseller

    def _campaign(self, delivery_statuses=(), **kwargs):
        now = datetime.utcnow()
        values = {'message': 'hello', 'channel': 'sms', 'status': 'paused',
                  'start_at': now, 'end_at': now + timedelta(days=1), **kwargs}
        announcement = Announcement(**values)
        db.session.add(announcement)
        db.session.flush()
        for index, (status, error, segments) in enumerate(delivery_statuses):
            db.session.add(AnnouncementDelivery(
                announcement_id=announcement.id, recipient_key=f'key-{index}',
                recipient=f'+98912000{index:04d}', status=status, last_error=error,
                segment_count=segments))
        db.session.commit()
        return announcement

    @mock.patch('panel.adapters.xui.fetch_inbounds')
    @mock.patch('app.enqueue_refresh_job')
    @mock.patch('app.load_snapshot_from_redis')
    def test_targets_lists_servers_and_inbounds_without_clients_or_panel_calls(
            self, load_snapshot, enqueue, fetch_panel):
        GLOBAL_SERVER_DATA['inbounds'][0].update(remark='Main', protocol='vless', port=443)
        response = self._client().get('/api/announcements/targets')

        self.assertEqual(200, response.status_code)
        self.assertEqual('no-store', response.headers['Cache-Control'])
        self.assertEqual({'success': True, 'servers': [{
            'id': self.server.id, 'name': 'Campaign server', 'host': 'https://campaign.test',
            'enabled': True,
            'inbounds': [{'id': 11, 'remark': 'Main', 'protocol': 'vless', 'port': 443}],
        }]}, response.get_json())
        load_snapshot.assert_called_once_with()
        enqueue.assert_not_called()
        fetch_panel.assert_not_called()

    def test_targets_requires_content_permission(self):
        response = self._client(self._reseller()).get('/api/announcements/targets')
        self.assertEqual(403, response.status_code)

    @mock.patch('app.load_snapshot_from_redis')
    def test_targets_follows_reseller_server_and_inbound_access(self, load_snapshot):
        hidden_server = Server(name='Other', host='https://other.test', username='u', password='p')
        db.session.add(hidden_server)
        db.session.commit()
        reseller = self._reseller(allowed_servers=json.dumps(
            [{'server_id': self.server.id, 'inbounds': [11]}]))
        db.session.add(AdminPermission(
            admin_id=reseller.id, permission='content.manage', allowed=True))
        db.session.commit()
        GLOBAL_SERVER_DATA['inbounds'] += [
            {'id': 12, 'server_id': self.server.id, 'clients': []},
            {'id': 21, 'server_id': hidden_server.id, 'clients': []},
        ]

        servers = self._client(reseller).get('/api/announcements/targets').get_json()['servers']

        self.assertEqual([self.server.id], [server['id'] for server in servers])
        self.assertEqual([11], [inbound['id'] for inbound in servers[0]['inbounds']])

    def _list_with_query_count(self):
        client = self._client()   # read the admin id before the session is dropped
        statements = []

        def record(*args):
            statements.append(args[2])

        db.session.remove()
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            response = client.get('/api/announcements')
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(200, response.status_code)
        return {item['id']: item for item in response.get_json()}, len(statements)

    def test_list_counts_per_campaign_with_a_fixed_number_of_queries(self):
        first = self._campaign([
            ('retry', 'quiet_hours', 2), ('skipped', 'daily_limit_reached', 5),
            ('retry', 'gateway timeout', 3), ('pending', None, 4), ('sent', 'quiet_hours', 7),
        ], total_count=5, sent_count=1).id
        draft = self._campaign([('pending', None, 1)], status='draft').id
        items, baseline = self._list_with_query_count()

        self.assertEqual(2, items[first]['blocked_count'])
        self.assertEqual(9, items[first]['eta']['remaining_segments'])
        self.assertEqual(0, items[draft]['blocked_count'])
        self.assertIsNone(items[draft]['eta'])

        added = [self._campaign([('retry', 'pace_gated', 1)], total_count=1).id for _ in range(4)]
        items, count = self._list_with_query_count()

        self.assertEqual([1] * 4, [items[pk]['blocked_count'] for pk in added])
        self.assertEqual([1] * 4, [items[pk]['eta']['remaining_segments'] for pk in added])
        self.assertEqual(baseline, count)

    def test_delete_removes_only_that_campaigns_deliveries_in_one_statement(self):
        rows = [('sent', None, 1)] * 3
        doomed, kept = self._campaign(rows).id, self._campaign(rows).id
        client = self._client()
        deletes = []

        def record(conn, cursor, statement, *args):
            if statement.startswith('DELETE FROM announcement_deliveries'):
                deletes.append(statement)

        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            response = client.delete(f'/api/announcements/{doomed}')
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)

        self.assertEqual(200, response.status_code)
        self.assertEqual(1, len(deletes))
        self.assertIsNone(db.session.get(Announcement, doomed))
        self.assertEqual(0, AnnouncementDelivery.query.filter_by(announcement_id=doomed).count())
        self.assertEqual(3, AnnouncementDelivery.query.filter_by(announcement_id=kept).count())


if __name__ == '__main__':
    unittest.main()
