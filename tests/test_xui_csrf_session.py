"""3x-ui >= 3.12.0 clears the session on login, so the pre-login CSRF token dies.

The fake panel below behaves like that: it issues a new session token on login and
answers every POST carrying any other token with an empty 403.
"""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_DB_FILE = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_DB_FILE.close()
os.environ.setdefault("DATABASE_URL", "sqlite:///" + _DB_FILE.name.replace(os.sep, "/"))
os.environ["FLASK_ENV"] = "development"
os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

import app as app_module  # noqa: E402,F401
from panel.adapters import xui  # noqa: E402

HOST = "https://panel.example.com"


class _Response:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self.content = b"" if payload is None else json.dumps(payload).encode()
        self.text = self.content.decode()
        self.headers = {}

    def json(self):
        return json.loads(self.text)


class _Panel:
    def __init__(self, csrf=True):
        self.csrf = csrf
        self.token = "before-login"

    def get(self, url):
        if self.csrf and url.endswith("/csrf-token"):
            return _Response(200, {"success": True, "obj": self.token})
        return _Response(404)

    def post(self, session, url):
        if self.csrf and session.headers.get("X-CSRF-Token") != self.token:
            return _Response(403)
        if url.endswith("/login"):
            self.token = "after-login"
        return _Response(200, {"success": True})


class CsrfRotationTests(unittest.TestCase):
    def setUp(self):
        xui.XUI_SESSION_CACHE.clear()
        xui.XUI_COOKIE_SESSION_CACHE.clear()

    def _serve(self, panel):
        for name, handler in (
                ("get", lambda session, url, **_k: panel.get(url)),
                ("post", lambda session, url, **_k: panel.post(session, url))):
            patcher = mock.patch.object(xui.requests.Session, name, handler)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _server_session(self, panel, probe=lambda *_a, **_k: None):
        self._serve(panel)
        server = SimpleNamespace(id=21, host=HOST, username="u", password="p",
                                 api_token=None, allow_insecure=False, panel_type="auto")
        with mock.patch.object(xui, "_probe_v3_client_api", probe):
            session, error = xui.get_xui_session(server)
        self.assertIsNone(error)
        return session, session.post(HOST + "/panel/api/clients/update/a")

    def test_server_session_pins_the_post_login_token(self):
        at_probe = []
        session, later = self._server_session(
            _Panel(), lambda _server, s, **_k: at_probe.append(s.headers.get("X-CSRF-Token")))
        self.assertEqual(session.headers.get("X-CSRF-Token"), "after-login")
        self.assertEqual(at_probe, ["after-login"])
        self.assertEqual(later.status_code, 200)

    def test_cookie_session_pins_the_post_login_token(self):
        for cache in (True, False):
            with self.subTest(cache=cache):
                xui.XUI_COOKIE_SESSION_CACHE.clear()
                self._serve(_Panel())
                session = xui.get_xui_cookie_session(HOST, "u", "p", cache=cache)
                self.assertEqual(session.headers.get("X-CSRF-Token"), "after-login")
                self.assertEqual(
                    session.post(HOST + "/panel/inbound/onlines").status_code, 200)

    def test_a_panel_without_the_csrf_route_still_logs_in(self):
        session, later = self._server_session(_Panel(csrf=False))
        self.assertNotIn("X-CSRF-Token", session.headers)
        self.assertEqual(later.status_code, 200)


class RefusedWriteClassificationTests(unittest.TestCase):
    def _update(self, status):
        session = mock.Mock()
        session.post.return_value = _Response(status)
        server = SimpleNamespace(id=22, host=HOST, allow_insecure=False)
        with mock.patch.object(xui, "session_tls_verify", return_value=True):
            return xui.v3_update_client_result(
                server, session, "a", {"id": "uuid", "email": "a"}, limit_hwid=0)

    def test_an_empty_403_is_a_refusal_that_wrote_nothing(self):
        result = self._update(403)
        self.assertFalse(result.ok)
        self.assertTrue(result.transport_ok)
        self.assertFalse(result.panel_success)
        self.assertFalse(result.partially_applied)
        self.assertEqual(result.http_status, 403)
        self.assertEqual(result.error, "Empty response (status 403)")

    def test_other_unreadable_answers_stay_unknown(self):
        for status in (200, 502):
            with self.subTest(status=status):
                result = self._update(status)
                self.assertFalse(result.transport_ok)
                self.assertTrue(result.partially_applied)
                self.assertIsNone(result.http_status)


if __name__ == "__main__":
    unittest.main()
