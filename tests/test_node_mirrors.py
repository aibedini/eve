"""Clients seen through a node shared by several panels are listed on their home only."""
import base64
import json
import os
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
os.environ.setdefault('DISABLE_BACKGROUND_THREADS', '1')

from panel.core.node_mirrors import mirrored_emails  # noqa: E402

HOME, MIRROR, THIRD = 1, 2, 3
GUID = 'node-guid'


def client(email, sub_id='sub-a'):
    return {'email': email, 'subId': sub_id, 'id': 'uuid-' + email, 'enable': True,
            'totalGB': 0, 'expiryTime': 0}


def local(*clients, **extra):
    return dict({'id': 1, 'enable': True, 'originNodeGuid': 'own-guid',
                 'settings': {'clients': list(clients)}}, **extra)


def shared(*clients, **extra):
    return dict({'id': 2, 'enable': True, 'nodeId': 5, 'originNodeGuid': GUID,
                 'settings': {'clients': list(clients)}}, **extra)


def blocks(server_id, *inbounds):
    return [{'id': row['id'], 'server_id': server_id, 'node_id': row.get('nodeId'),
             'origin_node_guid': row.get('originNodeGuid'),
             'clients': row['settings']['clients']} for row in inbounds]


class MirroredEmailsTests(unittest.TestCase):
    def setUp(self):
        self.home = blocks(HOME, local(client('a@x')), shared(client('a@x')))

    def test_mirror_is_hidden(self):
        self.assertEqual(
            mirrored_emails([shared(client(' A@X '))], MIRROR, self.home), {'a@x'})

    def test_settings_as_string(self):
        row = shared(client('a@x'))
        row['settings'] = json.dumps(row['settings'])
        self.assertEqual(mirrored_emails([row], MIRROR, self.home), {'a@x'})

    def test_home_is_kept(self):
        snapshot = self.home + blocks(MIRROR, shared(client('a@x')))
        self.assertEqual(mirrored_emails(
            [local(client('a@x')), shared(client('a@x'))], HOME, snapshot), set())

    def test_disabled_local_inbound_still_counts(self):
        self.assertEqual(mirrored_emails(
            [local(client('a@x'), enable=False), shared(client('a@x'))],
            MIRROR, self.home), set())

    def test_unproven_copies_are_kept(self):
        cases = {
            'different subId': [shared(client('a@x', 'other'))],
            'empty subId': [shared(client('a@x', ''))],
            'different guid': [shared(client('a@x'), originNodeGuid='another')],
            'missing guid': [shared(client('a@x'), originNodeGuid=None)],
            'one membership unproven': [
                shared(client('a@x')), shared(client('a@x'), originNodeGuid='another')],
        }
        for name, inbounds in cases.items():
            with self.subTest(name):
                self.assertEqual(mirrored_emails(inbounds, MIRROR, self.home), set())

    def test_same_email_without_the_shared_node_is_kept(self):
        snapshot = blocks(HOME, local(client('a@x')))
        self.assertEqual(
            mirrored_emails([shared(client('a@x'))], MIRROR, snapshot), set())

    def test_home_absent_from_snapshot(self):
        own = blocks(MIRROR, local(client('a@x')), shared(client('a@x')))
        self.assertEqual(mirrored_emails([shared(client('a@x'))], MIRROR, own), set())

    def test_node_only_client_is_kept_everywhere(self):
        snapshot = blocks(HOME, shared(client('a@x'))) + blocks(THIRD, shared(client('a@x')))
        self.assertEqual(
            mirrored_emails([shared(client('a@x'))], MIRROR, snapshot), set())

    def test_local_on_two_servers(self):
        both = [local(client('a@x')), shared(client('a@x'))]
        snapshot = blocks(HOME, *both) + blocks(MIRROR, *both)
        self.assertEqual(mirrored_emails(both, HOME, snapshot), set())
        self.assertEqual(mirrored_emails(both, MIRROR, snapshot), set())
        self.assertEqual(
            mirrored_emails([shared(client('a@x'))], THIRD, snapshot), {'a@x'})

    def test_malformed_rows(self):
        inbounds = [None, {'nodeId': 5, 'originNodeGuid': GUID, 'settings': '{'},
                    shared(None, {'email': None}, client('a@x'))]
        snapshot = [None, {'server_id': THIRD, 'clients': None}] + self.home
        self.assertEqual(mirrored_emails(inbounds, MIRROR, snapshot), {'a@x'})

    def test_snapshot_is_not_read_without_candidates(self):
        def explode():
            raise AssertionError('snapshot scanned')
            yield
        self.assertEqual(mirrored_emails([local(client('a@x'))], HOME, explode()), set())


class ProcessInboundsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app, db
        cls.context = app.app_context()
        cls.context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        from app import db
        db.session.remove()
        cls.context.pop()

    def _process(self, server_id, inbounds, snapshot):
        import app as app_module
        server = SimpleNamespace(
            id=server_id, name='s%d' % server_id, host='https://panel.example',
            panel_type='sanaei', sub_port=None, sub_path='/sub/', json_path='/json/')
        user = SimpleNamespace(role='superadmin', id=1, is_superadmin=True)
        with mock.patch.dict(app_module.GLOBAL_SERVER_DATA, {'inbounds': snapshot}):
            return app_module.process_inbounds(
                inbounds, server, user, app_base_url='https://eve.example')

    def test_mirror_excludes_the_client_and_home_is_unchanged(self):
        home_raw = [local(client('a@x')), shared(client('a@x'))]
        mirror_raw = [shared(client('a@x'), client('own@x', 'sub-b'))]
        home, home_stats = self._process(HOME, home_raw, [])
        mirror, mirror_stats = self._process(MIRROR, mirror_raw, home)
        home_again, again_stats = self._process(HOME, home_raw, home + mirror)

        self.assertEqual([c['email'] for c in mirror[0]['clients']], ['own@x'])
        self.assertEqual(mirror[0]['client_count'], 1)
        self.assertEqual(mirror[0]['active_count'], 1)
        self.assertEqual(mirror_stats['total_clients'], 1)
        self.assertEqual((mirror[0]['node_id'], mirror[0]['origin_node_guid']), (5, GUID))
        self.assertEqual([row['client_count'] for row in home_again], [1, 1])
        self.assertEqual(again_stats, home_stats)


if __name__ == '__main__':
    unittest.main()
