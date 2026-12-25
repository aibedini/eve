"""GET /api/servers falls back to the shared snapshot for the client API generation."""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

_DB_FILE = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB_FILE.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _DB_FILE.name.replace(os.sep, '/'))
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'

from app import app, db, Admin, Server, GLOBAL_SERVER_DATA  # noqa: E402
from panel.adapters.xui import XUI_CAPABILITY_CACHE  # noqa: E402


class GetServersGenerationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.context = app.app_context()
        cls.context.push()
        db.create_all()
        admin = Admin(username='get-servers-v3-admin', password_hash='x',
                      role='superadmin', is_superadmin=True)
        server = Server(name='Cookie panel', host='https://cookie.example',
                        username='test', password='test')
        db.session.add_all([admin, server])
        db.session.commit()
        cls.admin_id, cls.server_id = admin.id, server.id

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.context.pop()

    def _supports_v3(self, snapshot, local=None):
        cache = {}
        if local is not None:
            cache[self.server_id] = {'v3_clients': local, 'expiry': time.time() + 60}
        statuses = [{'server_id': self.server_id, 'client_api_generation': snapshot}]
        client = app.test_client()
        with client.session_transaction() as session:
            session['admin_id'] = self.admin_id
            session['role'] = 'superadmin'
        with patch.dict(XUI_CAPABILITY_CACHE, cache, clear=True), \
                patch.dict(GLOBAL_SERVER_DATA, {'servers_status': statuses}):
            response = client.get('/api/servers')
        self.assertEqual(response.status_code, 200)
        row = next(r for r in response.get_json() if r['id'] == self.server_id)
        return row['supports_v3_clients']

    def test_snapshot_v3_is_used_when_this_process_has_no_evidence(self):
        self.assertTrue(self._supports_v3('v3'))

    def test_unknown_snapshot_stays_false(self):
        self.assertFalse(self._supports_v3('unknown'))

    def test_local_evidence_stays_authoritative(self):
        self.assertFalse(self._supports_v3('v3', local=False))
        self.assertTrue(self._supports_v3('legacy', local=True))


if __name__ == '__main__':
    unittest.main()
