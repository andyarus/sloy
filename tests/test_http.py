import json
import sqlite3
import subprocess
import socket
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from sloy.http import make_server
from sloy.ledger import Ledger


class LiveServer(unittest.TestCase):
    def start_server(self, ledger):
        self.server = make_server(ledger, port=0)
        self.port = self.server.server_port
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            if body is not None:
                headers.setdefault("Content-Type", "application/json")
            conn.request("GET" if body is None else "POST", path, body, headers)
            response = conn.getresponse()
            self.assertEqual(response.version, 10)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            self.assertTrue(response.headers["X-Request-ID"])
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
            if response.status == 503:
                self.assertEqual(response.headers["Retry-After"], "1")
            return response.status, json.load(response), response.headers["X-Request-ID"]
        finally:
            conn.close()


class HttpTest(LiveServer):
    def setUp(self):
        self.ledger = Mock()
        self.start_server(self.ledger)

    def test_local_access_only(self):
        self.assertEqual(self.server.server_address, ("127.0.0.1", self.port))
        for headers in [
            {"Host": f"foreign.test:{self.port}"},
            {"Host": "localhost:1"},
            {"Host": f"localhost:{self.port}", "host": "foreign.test"},
            {"Origin": f"http://127.0.0.1:{self.port}", "origin": "null"},
            {"Origin": "https://foreign.test"},
            {"Origin": "null"},
            {"Origin": f"http://localhost:{self.port}"},
        ]:
            with self.subTest(headers=headers):
                response = self.request("/api/orders/A/pay", "{}", **headers)
                self.assertEqual(response[:2], (400, {"error": "invalid"}))
        self.ledger.order.assert_not_called()
        host = f"localhost:{self.port}"
        self.ledger.state.return_value = {"balance": 0}
        self.assertEqual(self.request("/api/state", Host=host, Origin=f"http://{host}")[:2],
                         (200, {"balance": 0}))

    def test_malformed_commands_never_reach_ledger(self):
        valid = '{"amount":6000,"key":"payment_1"}'
        for body, headers in [
            (valid, {"Content-Type": "text/plain"}),
            (valid, {"Transfer-Encoding": "chunked"}),
            (valid, {"Content-Encoding": "gzip"}),
            (valid, {"Content-Type": "application/json", "content-type": "text/plain"}),
            (valid, {"Content-Length": str(len(valid)), "content-length": "1"}),
            (valid, {"Content-Length": "-1"}),
            ("", {}), (b"\xff", {}), ("{", {}), ("null", {}), ("[]", {}),
            ("{}", {}), ('{"amount":6000}', {}), (valid + " " * 4096, {}),
            ('{"amount":6000,"key":"payment_1","extra":1}', {}),
            ('{"amount":6000,"key":"payment_1","amount":1}', {}),
            ("[" * 1200 + "]" * 1200, {}),
        ]:
            with self.subTest(prefix=body[:50], headers=headers):
                response = self.request("/api/payments", body, **headers)
                self.assertEqual(response[:2], (400, {"error": "invalid"}))
        self.assertEqual(self.request("/api/orders/A/pay", valid)[0], 400)
        self.assertFalse(self.ledger.mock_calls)

    def test_no_dynamic_paths_or_client_prices(self):
        for path in ["/../ledger.py", "/static/../ledger.py", "/api/state?key=secret"]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[:2], (404, {"error": "missing"}))
        for path in ["/api/orders/A/refund", "/api/orders/A/pay/x",
                     "//api/orders/A/pay", "/api/payments/A/pay"]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path, "{}")[:2], (404, {"error": "missing"}))
        self.assertFalse(self.ledger.mock_calls)

    def test_only_named_files_can_be_served(self):
        with tempfile.TemporaryDirectory() as root, patch("sloy.http.STATIC", Path(root)):
            Path(root, "private").write_text("secret")
            self.assertEqual(self.request("/private")[0], 404)
            for path, name, mime in [("/", "index.html", "text/html"),
                                     ("/app.js", "app.js", "text/javascript"),
                                     ("/style.css", "style.css", "text/css")]:
                Path(root, name).write_bytes(b"sample")
                conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    conn.request("GET", path)
                    response = conn.getresponse()
                    self.assertEqual(response.headers.get_content_type(), mime)
                    self.assertEqual(response.read(), b"sample")
                finally:
                    conn.close()

    def test_trace_without_user_data(self):
        self.ledger.start.return_value = {"id": "pi_" + "a" * 32, "status": "processing"}
        with self.assertLogs("sloy.http", level="INFO") as logs:
            response = self.request("/api/payments", '{"amount":6000,"key":"secret_1"}')
            unknown = self.request("/secret_2")
        self.assertEqual(response[:2], (200, self.ledger.start.return_value))
        self.ledger.start.assert_called_once_with(6000, "secret_1")
        self.assertNotEqual(response[2], unknown[2])
        self.assertNotIn("secret", str(logs.output))
        row = json.loads(logs.records[0].getMessage())
        self.assertEqual(row["request_id"], response[2])
        self.assertEqual(row["status"], 200)
        self.assertGreaterEqual(row["duration_ms"], 0)

    def test_database_failures_are_distinct_and_recoverable(self):
        busy = sqlite3.OperationalError("secret")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        broken = sqlite3.OperationalError("secret")
        broken.sqlite_errorcode = sqlite3.SQLITE_IOERR
        self.ledger.state.side_effect = [busy, broken, {"balance": 0}]
        with self.assertLogs("sloy.http", level="INFO") as logs:
            responses = [self.request("/api/state")[:2] for _ in range(3)]
        self.assertEqual(responses, [
            (503, {"error": "busy"}),
            (500, {"error": "internal"}),
            (200, {"balance": 0}),
        ])
        self.assertNotIn("secret", str(logs.output))

    def test_server_refuses_excess_work_and_releases_slots(self):
        ready = threading.Barrier(33, timeout=5)
        release = threading.Event()

        def block():
            ready.wait()
            release.wait(timeout=5)
            return {"balance": 0}

        self.ledger.state.side_effect = block
        held = []
        try:
            for _ in range(32):
                conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
                held.append(conn)
                conn.request("GET", "/api/state")
            ready.wait()
            self.assertEqual(self.request("/api/state")[:2], (503, {"error": "busy"}))
            excess = self.request("/api/orders/A/pay", "{}")
            self.assertEqual(excess[:2], (503, {"error": "busy"}))
            # The server can announce overload while the client still sends
            # headers and payload separately. Both writes must remain possible.
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=3)) as split:
                split.connect()
                self.assertTrue(split.sock.recv(1, socket.MSG_PEEK))
                split.request("POST", "/api/orders/A/pay", "{}")
                self.assertEqual(split.getresponse().status, 503)
            self.ledger.order.assert_not_called()
        finally:
            release.set()
            for conn in held:
                try:
                    conn.getresponse().read()
                finally:
                    conn.close()
        self.ledger.state.side_effect = None
        self.ledger.state.return_value = {"balance": 0}
        self.assertEqual(self.request("/api/state")[:2], (200, {"balance": 0}))


class WalletApiTest(LiveServer):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "test.sqlite3")
        self.start_server(Ledger(self.path, timeout=0.05))

    def test_write_lock_retry_and_order_lifecycle(self):
        body = '{"amount":8000,"key":"payment_1"}'
        db = sqlite3.connect(self.path)
        try:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.request("/api/payments", body)[:2], (503, {"error": "busy"}))
        finally:
            db.close()
        self.assertEqual(self.request("/api/state")[1]["payments"], [])
        status, pending, _ = self.request("/api/payments", body)
        self.assertEqual((status, pending["status"]), (200, "processing"))
        self.assertEqual(self.request("/api/payments", body)[1], pending)
        self.assertNotIn("key", pending)
        settle = f"/api/payments/{pending['id']}/succeed"
        self.assertEqual(self.request(settle, "{}")[1]["status"], "succeeded")
        self.assertEqual(self.request("/api/orders/A/pay", "{}")[1]["status"], "paid")
        self.assertEqual(self.request("/api/orders/B/pay", "{}")[:2],
                         (409, {"error": "insufficient"}))
        self.assertEqual(self.request("/api/orders/A/cancel", "{}")[1]["status"], "refunded")
        self.assertEqual(self.request("/api/orders/B/pay", "{}")[1]["status"], "paid")
        self.assertEqual(self.request("/api/orders/B/deliver", "{}")[1]["status"], "delivered")
        state = self.request("/api/state")[1]
        self.assertEqual(state["balance"], 0)
        amounts = [entry["amount"] for entry in state["entries"]]
        self.assertEqual(amounts, [-8000, 8000, -8000, 8000])

    def test_types_and_payment_conflict(self):
        for amount in [None, -1, True, 1.5, "100", [2], 1000001]:
            with self.subTest(amount=amount):
                body = json.dumps({"amount": amount, "key": "payment_1"})
                response = self.request("/api/payments", body)
                self.assertEqual(response[:2], (400, {"error": "invalid"}))
        payment = self.request("/api/payments", '{"amount":100,"key":"payment_1"}')[1]
        path = f"/api/payments/{payment['id']}"
        self.assertEqual(self.request(path + "/fail", "{}")[1]["status"], "failed")
        self.assertEqual(self.request(path + "/succeed", "{}")[:2], (409, {"error": "conflict"}))
        self.assertEqual(self.request("/api/state")[1]["balance"], 0)


class RestartTest(LiveServer):
    def test_lost_response_after_commit(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name, "restart.sqlite3")
        ledger = Ledger(path)
        intent = ledger.start(10000, "restart_1")
        ledger.settle(intent["id"], "succeed")
        # Exit between the committed transaction and the very first response byte.
        child = """
import os, sys
from sloy.http import make_server
from sloy.ledger import Ledger

class Interrupted(Ledger):
    def order(self, order_id, action):
        super().order(order_id, action)
        os._exit(42)

with make_server(Interrupted(sys.argv[1]), port=0) as server:
    print(server.server_port, flush=True)
    server.handle_request()
"""
        command = [sys.executable, "-c", child, str(path)]
        root = Path(__file__).resolve().parents[1]
        with subprocess.Popen(command, stdout=subprocess.PIPE, cwd=root) as proc:
            try:
                port = int(proc.stdout.readline())
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    headers = {"Content-Type": "application/json"}
                    conn.request("POST", "/api/orders/A/pay", "{}", headers)
                    with self.assertRaises(ConnectionResetError):
                        conn.getresponse()
                finally:
                    conn.close()
                self.assertEqual(proc.wait(timeout=5), 42)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.start_server(Ledger(path))
        initial = self.request("/api/state")[1]
        self.assertEqual(initial["balance"], 2000)
        self.assertEqual([e["amount"] for e in initial["entries"]], [-8000, 10000])
        self.assertEqual(self.request("/api/orders/A/pay", "{}")[1]["status"], "paid")
        self.assertEqual(self.request("/api/state")[1], initial)
