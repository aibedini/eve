"""Manual configuration box of the subscription page: inbound names and editable texts."""
import base64
import json
import os
import tempfile
import unittest

_DB = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
_DB.close()
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _DB.name.replace(os.sep, '/'))
os.environ.setdefault('EVE_SKIP_IMPORT_MIGRATIONS', '1')
os.environ.setdefault('SESSION_SECRET', 'eve-test-session-secret')
os.environ.setdefault('SERVER_PASSWORD_KEY',
                      base64.urlsafe_b64encode(b'eve-test-key-32-bytes-padded-000').decode())
os.environ['FLASK_ENV'] = 'development'
os.environ['DISABLE_BACKGROUND_THREADS'] = '1'

from panel.services import manual_setup  # noqa: E402
from panel.services.subscription import name_subscription_configs  # noqa: E402

EMAIL = '\U0001F984ali'


def _vless(remark, port=443):
    return 'vless://id@example.com:%s?security=tls#%s' % (port, remark)


def _inbound(remark, port=443, protocol='vless'):
    return {'remark': remark, 'port': port, 'protocol': protocol}


def _names(links, inbounds):
    return [entry['name'] for entry in name_subscription_configs(links, inbounds, EMAIL)]


class NamingTests(unittest.TestCase):
    def test_remark_containing_the_inbound_name_and_email(self):
        link = _vless('Germany-%s' % EMAIL.upper())
        result = name_subscription_configs([link], [_inbound('Germany', 1)], EMAIL)
        self.assertEqual(result, [{'name': 'Germany', 'link': link}])

    def test_vmess(self):
        link = 'vmess://' + base64.b64encode(json.dumps(
            {'ps': 'Turkey - ' + EMAIL, 'port': 80}).encode()).decode()
        self.assertEqual(_names([link], [_inbound('Turkey', 80, 'vmess')]), ['Turkey'])

    def test_port_fallback_needs_exactly_one_match(self):
        link = _vless('cdn-' + EMAIL, 8443)
        self.assertEqual(_names([link], [_inbound('Germany', 8443), _inbound('NL')]), ['Germany'])
        self.assertEqual(_names([link], [_inbound('Germany', 8443), _inbound('NL', 8443)]), ['cdn'])

    def test_longest_inbound_name_wins(self):
        inbounds = [_inbound('bplus', 1), _inbound('bplusse', 2)]
        self.assertEqual(_names([_vless('bplusse-' + EMAIL), _vless('bplus-' + EMAIL)], inbounds),
                         ['bplusse', 'bplus'])

    def test_external_proxies_of_one_inbound_use_their_own_labels(self):
        links = [_vless('DE-mci-' + EMAIL), _vless('DE-mtn-' + EMAIL)]
        self.assertEqual(_names(links, [_inbound('DE')]), ['DE-mci', 'DE-mtn'])
        self.assertEqual(_names([links[0], links[0]], [_inbound('DE')]), ['DE', 'DE'])

    def test_no_match(self):
        self.assertEqual(_names([_vless('Other-' + EMAIL, 1), _vless(EMAIL, 1)], [_inbound('DE')]),
                         ['Other', ''])


class ContentTests(unittest.TestCase):
    def test_missing_or_corrupt_values_fall_back_to_the_defaults(self):
        for stored in (None, '{bad', '[]', '{"guide_fa": 5}'):
            self.assertEqual(manual_setup.parse_content(stored), manual_setup.DEFAULTS, stored)

    def test_empty_text_is_kept(self):
        content = manual_setup.normalize_content({
            'guide_fa': '<p><br></p>', 'warning_fa': '<p>&nbsp;</p>', 'warning_en': ''})
        self.assertEqual((content['guide_fa'], content['warning_fa'], content['warning_en']), ('', '', ''))


class RouteAndPageTests(unittest.TestCase):
    URL = '/api/subscription-manual-setup'

    @classmethod
    def setUpClass(cls):
        from app import app
        from panel.extensions import db
        from panel.models import Admin
        cls.app, cls.db = app, db
        cls.context = app.app_context()
        cls.context.push()
        db.create_all()
        admin = Admin.query.filter_by(username='manual-admin').first()
        if admin is None:
            admin = Admin(username='manual-admin', password_hash='x', role='superadmin',
                          is_superadmin=True, enabled=True)
            db.session.add(admin)
            db.session.commit()
        cls.admin_id = admin.id

    @classmethod
    def tearDownClass(cls):
        cls.db.session.remove()
        cls.context.pop()

    def setUp(self):
        from panel.models import SystemConfig
        SystemConfig.query.filter_by(key=manual_setup.MANUAL_SETUP_KEY).delete()
        self.db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as browser_session:
            browser_session.update(admin_id=self.admin_id, admin_username='manual-admin',
                                   role='superadmin', is_superadmin=True)

    def _payload(self, **overrides):
        payload = {field: '' for field in manual_setup.TEXT_FIELDS}
        payload['buttons'] = []
        payload.update(overrides)
        return payload

    def _preview(self, lang='en'):
        return self.client.get('/sub-manager/template-preview?lang=' + lang).get_data(as_text=True)

    def test_save_sanitizes_and_stores(self):
        response = self.client.put(self.URL, json=self._payload(
            guide_en='<p><u>Read</u> <a href="javascript:alert(1)">bad</a>'
                     '<a href="/files/a.apk">file</a></p><script>x()</script>',
            buttons=[{'title': 'Video', 'url': 'https://example.com/v', 'palette': 'blue'}]))
        content = response.get_json()['content']
        self.assertIn('<u>Read</u>', content['guide_en'])
        self.assertIn('href="/files/a.apk"', content['guide_en'])
        self.assertNotIn('javascript:', content['guide_en'])
        self.assertNotIn('<script', content['guide_en'])
        self.assertEqual(manual_setup.load_content(), content)

    def test_save_rejects_bad_input(self):
        for payload in (
                self._payload(buttons=[{'title': 'x', 'url': 'javascript:alert(1)'}]),
                self._payload(guide_fa=None),
                self._payload(warning_en='x' * 20001)):
            response = self.client.put(self.URL, json=payload)
            # Business errors on /api/ reach the browser as 200 + X-Eve-Status.
            self.assertEqual(response.headers.get('X-Eve-Status'), '400')
        self.assertEqual(manual_setup.load_content(), manual_setup.DEFAULTS)

    def test_save_requires_permission(self):
        response = self.app.test_client().put(self.URL, json=self._payload())
        self.assertIn(response.status_code, (302, 401, 403))
        self.assertEqual(manual_setup.load_content(), manual_setup.DEFAULTS)

    def test_page_shows_names_and_default_texts(self):
        html = self._preview('fa')
        self.assertIn('<bdi>\U0001F1E9\U0001F1EA Germany</bdi>', html)
        self.assertIn('Netherlands', html)
        self.assertIn(manual_setup.DEFAULTS['guide_fa'], html)
        self.assertIn(manual_setup.DEFAULTS['warning_fa'], html)

    def test_page_escapes_names(self):
        from flask import render_template
        from panel.routes.pages import _preview_sample_client
        with self.app.test_request_context('/'):
            html = render_template(
                'subscription.html', client=_preview_sample_client(False), apps=[], faqs=[], support={},
                channels={}, announcements=[], active_online_chat_script=None, backup_configs=[],
                sub_packages=[], renewal_recommendation=None, page_lang='en', server_id=1,
                sub_id='abc', csp_nonce='n', sub_layout=None,
                manual_configs=[{'name': '<img src=x>', 'link': 'vless://a'}, {'name': '', 'link': 'vless://b'}])
        self.assertNotIn('<img src=x>', html)
        self.assertIn('&lt;img src=x&gt;', html)
        self.assertIn('<bdi>Config 2</bdi>', html)

    def test_page_shows_custom_guide_and_buttons(self):
        self.client.put(self.URL, json=self._payload(
            guide_en='<p>My own guide</p>',
            buttons=[{'title': 'Tutorial video', 'url': 'https://example.com/v'}]))
        html = self._preview()
        self.assertIn('<p>My own guide</p>', html)
        self.assertIn('<span>Tutorial video</span>', html)
        self.assertNotIn('Important Warning', html)

    def test_empty_texts_hide_the_boxes(self):
        self.client.put(self.URL, json=self._payload())
        html = self._preview()
        self.assertNotIn('Important Warning', html)
        self.assertNotIn('class="sub-rich"', html)

    def test_sub_manager_ships_the_tab(self):
        html = self.client.get('/sub-manager').get_data(as_text=True)
        self.assertIn('id="tab-manual_setup"', html)
        self.assertIn('sub-manual-setup.js', html)
        self.assertIn('id="sub-manual-data"', html)


if __name__ == '__main__':
    unittest.main()
