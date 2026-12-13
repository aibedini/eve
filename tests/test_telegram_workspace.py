import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

with patch.dict(os.environ, {
    'FLASK_ENV': 'development',
    'DATABASE_URL': 'sqlite:///:memory:',
    'EVE_SKIP_IMPORT_MIGRATIONS': '1',
}):
    import telegram_bot_worker as worker

from panel.routes import auth, pages
from panel.models import SystemSetting
from panel.services import telegram_recovery, telegram_workspace, xui_recovery


def admin(role, actor_id='actor'):
    return SimpleNamespace(id=actor_id, role=role, is_superadmin=role == 'superadmin', enabled=True)


class TelegramWorkspaceTests(unittest.TestCase):
    def test_menu_respects_role_and_permission_overrides(self):
        with patch.object(telegram_workspace, 'permissions_for', return_value={'finance.read'}):
            reseller = telegram_workspace.available_sections(admin('reseller'))
            support = telegram_workspace.available_sections(admin('support'))
        self.assertIn('/my-packages', [link[2] for link in reseller['services'][2]])
        self.assertNotIn('infra', reseller)
        self.assertIn('/support', [link[2] for link in support['support'][2]])
        self.assertNotIn('/admins', [link[2] for section in reseller.values() for link in section[2]])

    def test_workspace_entry_preserves_login_and_rechecks_permissions(self):
        from flask import session

        with (worker.app.test_request_context('/telegram-workspace/settings/2'),
              patch.object(pages, 'current_admin', return_value=None)):
            response = pages.telegram_workspace_entry('settings', 2)
            self.assertEqual(response.location, '/login')
            self.assertEqual(session['telegram_workspace_destination'], ['settings', 2])
        with (worker.app.test_request_context('/telegram-workspace/settings/2'),
              patch.object(pages, 'current_admin', return_value=admin('reseller')),
              patch.object(telegram_workspace, 'permissions_for', return_value=set())):
            self.assertEqual(pages.telegram_workspace_entry('settings', 2)[1], 403)
        with (worker.app.test_request_context('/telegram-workspace/settings/2'),
              patch.object(pages, 'current_admin', return_value=admin('superadmin'))):
            self.assertEqual(pages.telegram_workspace_entry('settings', 2).location, '/settings#tab-backups')

    def test_login_session_rotation_preserves_the_workspace_destination(self):
        from flask import session

        operator = admin('superadmin')
        operator.username = 'operator'
        with (worker.app.test_request_context('/login'),
              patch.object(auth, 'create_session', return_value=('new-session', object()))):
            session['telegram_workspace_destination'] = ['settings', 2]
            session['old_value'] = 'cleared'
            auth._establish_session(operator, mfa_verified=False, commit=False)
            self.assertEqual(session['telegram_workspace_destination'], ['settings', 2])
            self.assertNotIn('old_value', session)

    def test_operator_menu_does_not_expose_health_to_non_superadmin(self):
        api = Mock()
        operator = admin('admin')
        with (patch.object(telegram_workspace, 'operator_for', return_value=operator),
              patch.object(telegram_workspace, 'available_sections', return_value={}),
              patch.object(worker, 'has_permission', return_value=True),
              patch.object(worker, '_send_operator_server_health') as server_health):
            worker._send_operator_workspace(api, object(), 100, 100, 'en', 'server-34')
        server_health.assert_not_called()
        self.assertNotIn('workspace:health', str(api.send_message.call_args))

    def test_workspace_requires_private_actor_and_https(self):
        api = Mock()
        with patch.object(telegram_workspace, 'operator_for') as find:
            worker._send_operator_workspace(api, object(), -100, 100, 'en')
        find.assert_not_called()
        api.send_message.assert_not_called()
        self.assertEqual(telegram_workspace.workspace_base_url('https://eve.test/'), 'https://eve.test')
        self.assertEqual(telegram_workspace.workspace_base_url('http://eve.test/'), '')
        self.assertEqual(telegram_workspace.workspace_base_url('https://user@eve.test/'), '')

    def test_workspace_rejects_duplicate_ids_and_unrelated_bot_owners(self):
        operator = admin('superadmin')
        query = Mock()
        match = query.filter_by.return_value.limit.return_value
        with (patch.object(telegram_workspace, 'Admin', SimpleNamespace(query=query)),
              patch.object(telegram_workspace, 'profile_for', return_value=None)):
            match.all.return_value = [operator, admin('reseller', 'other')]
            self.assertIsNone(telegram_workspace.operator_for(101, SimpleNamespace(owner_admin_id=None)))
            match.all.return_value = [operator]
            self.assertIsNone(telegram_workspace.operator_for(101, SimpleNamespace(owner_admin_id='other')))
            self.assertIs(telegram_workspace.operator_for(101, SimpleNamespace(owner_admin_id=None)), operator)

    def test_customer_device_slots_are_scoped_to_owned_service(self):
        api = Mock()
        ownership = SimpleNamespace(server_id=7, server=SimpleNamespace(enabled=True))
        with (patch.object(worker, '_owned_service', return_value=(None, ownership)) as owned,
              patch.object(worker, '_cached_owned_service_location',
                           return_value=({'email': 'demo', 'raw_client': {'subId': 'sample'}}, 1)) as location,
              patch.object(worker, 'current_app', Mock()),
              patch.object(worker.subscription_details, 'read_or_schedule',
                           return_value={'devices': {'active': True, 'registered': 2, 'limit': 3, 'remaining': 1}}) as read):
            worker._send_service_insights(api, 101, 101, 'en', 55, 'devices')
        owned.assert_called_once_with(101, 55)
        location.assert_called_once_with(ownership, strict_uuid=True)
        self.assertEqual(read.call_args.args[1:4], (7, 'sample', 'demo'))
        self.assertIn('Registered 2 of 3', api.send_message.call_args.args[1])

    def test_customer_cannot_read_an_unowned_service(self):
        api = Mock()
        with (patch.object(worker, '_owned_service', return_value=(None, None)),
              patch.object(worker, '_cached_owned_service_location') as location):
            worker._send_service_insights(api, 101, 101, 'en', 55, 'month')
        location.assert_not_called()
        api.send_message.assert_called_once()

    def test_backup_create_deduplicates_clicks_while_job_is_active(self):
        api = Mock()
        job = Mock()
        job.done.return_value = False
        with (patch.object(worker, '_telegram_backup_job', None),
              patch.object(worker, '_telegram_backup_started', float('-inf')),
              patch.object(worker, '_telegram_backup_pool', Mock()) as pool,
              patch.object(worker, 'current_app', Mock()),
              patch.object(worker, '_public_base_url', return_value=''),
              patch('panel.services.backup._get_system_setting_value', return_value='daily')):
            pool.submit.return_value = job
            worker._send_operator_backups(api, 101, admin('superadmin'), False, 'create')
            worker._send_operator_backups(api, 101, admin('superadmin'), False, 'create')
        pool.submit.assert_called_once()
        self.assertIn('Backup is in progress', api.send_message.call_args.args[1])


class TelegramRecoveryTests(unittest.TestCase):
    def test_native_rule_review_requires_different_operator_and_applies_once(self):
        bot = SimpleNamespace(id=22, owner_admin_id=None)
        operator = lambda _bot, user_id: admin('superadmin', user_id)
        rule = telegram_recovery.parse_rule('1 restart all 180 3600 backup cpu=95,ram=92')
        with (worker.app.app_context(), patch.object(telegram_recovery, 'operator', side_effect=operator),
              patch.object(telegram_recovery, '_server_ids', return_value={1}),
              patch.object(telegram_recovery.audit, 'record') as record):
            SystemSetting.__table__.create(worker.db.engine, checkfirst=True)
            draft = telegram_recovery.create_draft(bot, 100, rule, now=10)
            self.assertEqual(xui_recovery.rules(), [])
            self.assertEqual(telegram_recovery.apply_draft(bot, 100, 100, draft['nonce'], now=11),
                             'second_admin_required')
            self.assertEqual(telegram_recovery.apply_draft(bot, 200, 100, draft['nonce'], now=11), 'saved')
            self.assertEqual(xui_recovery.rules()[0]['conditions'], rule['conditions'])
            self.assertEqual(telegram_recovery.apply_draft(bot, 200, 100, draft['nonce'], now=12), 'draft_expired')
            record.assert_called_once()
            worker.db.session.query(SystemSetting).filter_by(key=xui_recovery.RULES_KEY).delete()
            worker.db.session.commit()

    def test_rejects_rule_with_unknown_metric(self):
        with self.assertRaisesRegex(ValueError, 'invalid_rule'):
            telegram_recovery.parse_rule('1 restart all 180 3600 backup bogus=90')

    def test_approval_rejects_a_rule_replaced_by_another_operator(self):
        import json

        bot = SimpleNamespace(id=23, owner_admin_id=None)
        rule = telegram_recovery.parse_rule('1 observe all 180 3600 backup cpu=95')
        with (worker.app.app_context(),
              patch.object(telegram_recovery, 'operator', side_effect=lambda _, identity: admin('superadmin', identity)),
              patch.object(telegram_recovery, '_server_ids', return_value={1})):
            SystemSetting.__table__.create(worker.db.engine, checkfirst=True)
            original = SystemSetting(key=xui_recovery.RULES_KEY, value='[]')
            worker.db.session.add(original)
            worker.db.session.commit()
            draft = telegram_recovery.create_draft(bot, 100, rule, now=10)
            independent = {**rule, 'duration': 300}
            original.value = json.dumps([independent])
            worker.db.session.commit()
            self.assertEqual(telegram_recovery.apply_draft(bot, 200, 100, draft['nonce'], now=11), 'rule_changed')
            self.assertEqual(xui_recovery.rules(), [independent])
            self.assertTrue(telegram_recovery.cancel_draft(bot, 100, draft['nonce']))
            worker.db.session.delete(original)
            worker.db.session.commit()
