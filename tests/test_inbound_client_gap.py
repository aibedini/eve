"""3x-ui refuses a client update for an inbound that lost the client from its own list.

The answer is HTTP 200, success:false, ``inbound N: empty client ID``; the other
attached inbounds are already written. bulkAttach puts the client back.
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
UPDATE = "/panel/api/clients/update/a"
ATTACH = "/panel/api/clients/bulkAttach"


class _Response:
    status_code = 200
    headers = {}

    def __init__(self, payload):
        self.content = json.dumps(payload).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.text)


def _refused(*causes):
    lines = "".join("inbound %s\n" % cause for cause in causes)
    return {"success": False, "msg": "Something went wrong (%s)" % lines}


GAP = _refused("29: empty client ID")
DONE = {"success": True}


def _attached(**obj):
    return {"success": True,
            "obj": {"attached": None, "skipped": None, "errors": None, **obj}}


class InboundClientGapTests(unittest.TestCase):
    def _update(self, *answers):
        session = mock.Mock()
        session.post.side_effect = [_Response(answer) for answer in answers]
        server = SimpleNamespace(id=23, host=HOST, allow_insecure=False)
        with mock.patch.object(xui, "session_tls_verify", return_value=True):
            result = xui.v3_update_client_result(
                server, session, "a", {"id": "uuid", "email": "a"}, limit_hwid=0)
        calls = [(c.args[0][len(HOST):], c.kwargs["json"])
                 for c in session.post.call_args_list]
        return result, calls

    def test_restores_the_client_then_sends_the_same_update_once_more(self):
        result, calls = self._update(GAP, _attached(attached=["a"]), DONE)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([path for path, _ in calls], [UPDATE, ATTACH, UPDATE])
        self.assertEqual(calls[1][1], {"emails": ["a"], "inboundIds": [29]})
        self.assertEqual(calls[0][1], calls[2][1])

    def test_restores_every_inbound_named_in_one_message(self):
        gaps = _refused("29: empty client ID", "31: empty client ID")
        result, calls = self._update(gaps, _attached(), DONE)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(calls[1][1]["inboundIds"], [29, 31])

    def test_an_already_present_client_is_still_retried(self):
        result, calls = self._update(GAP, _attached(skipped=["a"]), DONE)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(calls), 3)

    def test_another_cause_mixed_in_is_not_repaired(self):
        for other in ("31: node is offline", "31: empty client ID\nnode is offline"):
            with self.subTest(other=other):
                result, calls = self._update(_refused("29: empty client ID", other))
                self.assertFalse(result.ok)
                self.assertTrue(result.partially_applied)
                self.assertEqual(len(calls), 1)

    def test_a_failed_restore_keeps_the_first_failure_and_sends_no_second_update(self):
        for answer in (_attached(errors=["inbound 29: port in use"]),
                       {"success": False, "msg": "inbound 29: port in use"}):
            with self.subTest(answer=answer):
                result, calls = self._update(GAP, answer)
                self.assertFalse(result.ok)
                self.assertTrue(result.partially_applied)
                self.assertIn("empty client ID", result.error)
                self.assertIn("port in use", result.error)
                self.assertEqual(len(calls), 2)

    def test_a_second_failure_stops_after_one_retry(self):
        result, calls = self._update(GAP, _attached(), GAP)
        self.assertFalse(result.ok)
        self.assertTrue(result.partially_applied)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
