"""Large-backup download: a redirect may only be sent when nginx can serve it.

Field case: every backup above 50 MB returned HTTP 403 (nginx log: ``open()
/opt/eve-xui-manager/instance/backups/migration_full_...zip failed (13: Permission
denied)``) although the route answered 200 with an X-Accel-Redirect. nginx streams
that redirect as its own worker user (www-data), while the app dir is installed
0750 for the app user (evemgr) - so the worker could not traverse into instance/ at
all. The route now checks the permission bits the worker depends on and, when they
are missing, streams the file itself through send_file instead of naming a path
nginx will refuse to open. setup.sh grants the missing traverse bit at install and
on every update so the fast X-Accel path stays available.
"""
import base64
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_DB_FILE = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB_FILE.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _DB_FILE.name.replace(os.sep, '/'))
os.environ.setdefault('EVE_SKIP_IMPORT_MIGRATIONS', '1')
os.environ.setdefault('SESSION_SECRET', 'eve-test-session-secret')
os.environ.setdefault(
    'SERVER_PASSWORD_KEY',
    base64.urlsafe_b64encode(b'eve-test-key-32-bytes-padded-000').decode())
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'

import app as app_module  # noqa: E402
from app import Admin, app, db  # noqa: E402
from panel.routes import backups as backup_routes  # noqa: E402

BIG = 51 * 1024 * 1024  # over the 50 MB threshold that switches to X-Accel


class NginxReadabilityTests(unittest.TestCase):
    """_nginx_can_read() answers for the user nginx actually runs as ('other')."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='eve-nginx-read-')
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.app_dir = os.path.join(self.root, 'app')
        self.instance = os.path.join(self.app_dir, 'instance')
        self.backups = os.path.join(self.instance, 'backups')
        self.path = os.path.join(self.backups, 'migration_full.zip')
        self.modes = {}

    def _tree(self, *, app=0o40751, instance=0o40775, backups=0o40775,
              file=0o100644):
        self.modes = {
            os.path.abspath(self.path): file,
            os.path.abspath(self.backups): backups,
            os.path.abspath(self.instance): instance,
            os.path.abspath(self.app_dir): app,
        }
        parent = os.path.abspath(self.root)
        while parent not in self.modes:
            self.modes[parent] = 0o40755
            nxt = os.path.dirname(parent)
            if nxt == parent:
                break
            parent = nxt

    def _check(self):
        def fake_stat(path):
            key = os.path.abspath(path)
            if key not in self.modes:
                raise FileNotFoundError(key)
            return SimpleNamespace(st_mode=self.modes[key])

        with mock.patch.object(backup_routes.os, 'stat', side_effect=fake_stat):
            return backup_routes._nginx_can_read(self.path)

    def test_the_0750_app_dir_of_a_real_install_is_refused(self):
        # This is the field case: the file itself is 0644 and instance/backups is
        # 0775, but APP_DIR is 0750 -> nginx cannot traverse -> 403.
        self._tree(app=0o40750)
        self.assertFalse(self._check())

    def test_a_traversable_tree_with_a_readable_file_is_accepted(self):
        self._tree()
        self.assertTrue(self._check())

    def test_a_missing_traverse_bit_on_the_path_is_refused(self):
        for label, kwargs in (('instance', {'instance': 0o40770}),
                              ('backups', {'backups': 0o40770})):
            with self.subTest(blocked=label):
                self._tree(**kwargs)
                self.assertFalse(self._check())

    def test_a_backup_the_worker_cannot_read_is_refused(self):
        self._tree(file=0o100640)
        self.assertFalse(self._check())

    def test_a_missing_path_is_refused_rather_than_raising(self):
        self._tree()
        self.modes.pop(os.path.abspath(self.path))
        self.assertFalse(self._check())


class DownloadRouteTests(unittest.TestCase):
    """A redirect nginx cannot honour is a 403, so the route must not emit one."""

    @classmethod
    def setUpClass(cls):
        cls.ctx = app.app_context()
        cls.ctx.push()
        db.create_all()
        cls.admin = Admin(username='backup-download-admin', role='superadmin',
                          enabled=True, is_superadmin=True)
        cls.admin.set_password('StrongPassword123!')
        db.session.add(cls.admin)
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.ctx.pop()

    def setUp(self):
        self.backup_dir = tempfile.mkdtemp(prefix='eve-backup-dl-')
        self.addCleanup(shutil.rmtree, self.backup_dir, ignore_errors=True)
        self.name = 'migration_full_20270102_102513.zip'
        self.path = os.path.join(self.backup_dir, self.name)
        with open(self.path, 'wb') as handle:
            handle.truncate(BIG)  # sparse: allocates no disk
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess.update(admin_id=self.admin.id, admin_username=self.admin.username,
                        role='superadmin', is_superadmin=True)
        patcher = mock.patch.object(app_module, 'BACKUP_DIR', self.backup_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _download(self, readable):
        with mock.patch.object(backup_routes, '_nginx_can_read', return_value=readable), \
                mock.patch.object(backup_routes, 'send_file', return_value='STREAMED'):
            return self.client.get(
                '/api/backups/%s/download' % self.name,
                headers={'X-Forwarded-For': '203.0.113.7'})

    def test_a_redirect_is_sent_when_nginx_can_read_the_file(self):
        response = self._download(True)
        self.assertEqual(200, response.status_code)
        self.assertEqual('/protected-backups/%s' % self.name,
                         response.headers.get('X-Accel-Redirect'))
        self.assertEqual(str(BIG), response.headers.get('Content-Length'))

    def test_the_route_streams_the_file_when_nginx_could_not_open_it(self):
        response = self._download(False)
        self.assertEqual(200, response.status_code)
        self.assertIsNone(response.headers.get('X-Accel-Redirect'))
        self.assertEqual(b'STREAMED', response.get_data())

    def test_a_small_file_never_uses_the_redirect(self):
        small = os.path.join(self.backup_dir, 'small.zip')
        with open(small, 'wb') as handle:
            handle.write(b'PK')
        with mock.patch.object(backup_routes, '_nginx_can_read', return_value=True), \
                mock.patch.object(backup_routes, 'send_file', return_value='STREAMED'):
            response = self.client.get('/api/backups/small.zip/download',
                                       headers={'X-Forwarded-For': '203.0.113.7'})
        self.assertEqual(200, response.status_code)
        self.assertIsNone(response.headers.get('X-Accel-Redirect'))


if __name__ == '__main__':
    unittest.main()
