"""Regression: a poll for an unchanged wallet must not copy the history."""

import tempfile
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from sloy.ledger import Ledger
from tests.test_http import LiveServer


class ConditionalReads(LiveServer):
    def poll(self, tag=None):
        headers = {"If-None-Match": tag} if tag else {}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=3)) as conn:
            conn.request("GET", "/api/state", headers=headers)
            response = conn.getresponse()
            return response.status, response.read(), response.headers.get("ETag")

    def test_validator_changes_after_write(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        ledger = Ledger(Path(folder.name) / "poll.db")
        self.start_server(ledger)
        code, data, tag = self.poll()
        self.assertEqual(code, 200)
        self.assertIsNotNone(tag)
        self.assertEqual(self.poll(tag), (304, b"", tag))
        self.assertEqual(self.poll('W/"some-other-session-0"'), (200, data, tag))
        self.request("/api/payments", '{"amount":1,"key":"poll-test"}')
        code, changed, fresh = self.poll(tag)
        self.assertEqual(code, 200)
        self.assertNotEqual(changed, data)
        self.assertNotEqual(fresh, tag)
        self.assertEqual(self.poll(fresh), (304, b"", fresh))
        self.assertIsNone(ledger.state(unchanged=1))
        self.assertEqual(ledger.state(unchanged=0), ledger.state())
