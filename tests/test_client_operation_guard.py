"""The response guard says when an abandoned operation may exist on the panel."""
import os
import tempfile
import unittest
from unittest.mock import patch

_DB = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(_DB.name, 'guard.db').replace(os.sep, '/')
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'
os.environ['EVE_SKIP_IMPORT_MIGRATIONS'] = '1'

from app import app, db  # noqa: E402
from panel.models import Admin, ClientOperation, Server  # noqa: E402


class ResponseGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with app.app_context():
            db.create_all()
            if db.session.get(Server, 7) is None:
                db.session.add(Server(id=7, name='guard-test', host='https://example.invalid',
                                      username='unused', password='unused'))
            admin = Admin(username='guard-admin', password_hash='unused', role='superadmin',
                          enabled=True, is_superadmin=True)
            db.session.add(admin)
            db.session.commit()
            cls.admin_id = admin.id

    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.engine.dispose()
        _DB.cleanup()

    def add(self, key, *, panel_accepts):
        client = app.test_client()
        with client.session_transaction() as login:
            login['admin_id'] = self.admin_id
        panel = (True, {}, None) if panel_accepts else (False, None, 'Unable to connect to panel')
        with patch('app.get_xui_session', return_value=(object(), None)), \
                patch('app.server_is_v3', return_value=True), \
                patch('app.v3_add_client', return_value=panel), \
                patch('app.log_transaction', side_effect=RuntimeError('ledger write failed')):
            return client.post('/api/client/7/1/add', json={
                'email': key, 'mode': 'custom', 'days': 1, 'volume': 1,
                'free': True, 'operation_id': key,
            })

    def operation(self, key):
        with app.app_context():
            row = ClientOperation.query.filter_by(idempotency_key=key).one()
            return row.state, row.response_json

    def test_failure_after_the_panel_write_is_marked_unknown_and_stays_so(self):
        response = self.add('guard-applied', panel_accepts=True)
        body = response.get_json()
        self.assertEqual(body, {'success': False, 'error': 'ledger write failed',
                                'outcome_unknown': True})
        self.assertEqual(response.content_length, len(response.get_data()))
        state, stored = self.operation('guard-applied')
        self.assertEqual(state, 'needs_reconciliation')
        self.assertTrue(app.json.loads(stored)['outcome_unknown'])
        # The same id is never run again, and the stored verdict is kept.
        replay = self.add('guard-applied', panel_accepts=True)
        self.assertEqual(replay.get_json()['code'], 'operation_in_progress')
        self.assertEqual(self.operation('guard-applied'), (state, stored))

    def test_failure_before_the_panel_write_is_definitive(self):
        response = self.add('guard-refused', panel_accepts=False)
        self.assertNotIn('outcome_unknown', response.get_json())
        state, stored = self.operation('guard-refused')
        self.assertEqual(state, 'failed')
        self.assertNotIn('outcome_unknown', stored)


if __name__ == '__main__':
    unittest.main()
