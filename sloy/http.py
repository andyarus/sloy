"""Loopback-only HTTP adapter for the shared demo wallet."""

import json
import logging
import re
import socket
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .ledger import DomainError

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
}
CSP = "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'"
MAX_BODY = 4096


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate field")
    return data


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    protocol_version = "HTTP/1.0"

    def handle(self):
        self.started = time.monotonic()
        self.request_id = uuid.uuid4().hex
        self.operation = "unknown"
        try:
            self.serve()
        except ConnectionError:
            self.log_result(499, "disconnected")

    def serve(self):
        try:
            super().handle()
        except DomainError as exc:
            self.reply(exc.status, {"error": exc.code})
        except ConnectionError:
            raise
        except Exception as exc:
            code = getattr(exc, "sqlite_errorcode", 0)
            if (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.reply(503, {"error": "busy"})
            else:
                reason = getattr(exc, "sqlite_errorname", type(exc).__name__)
                self.reply(500, {"error": "internal"}, reason=reason)

    def log_error(self, *args):
        # BaseHTTPRequestHandler reports socket timeouts via log_error.
        self.log_result(408, "timeout")

    def log_message(self, *args):
        # The default logger includes the raw request line and query string.
        pass

    def log_result(self, status, reason):
        LOG.info(json.dumps({
            "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "request_id": self.request_id,
            "operation": self.operation,
            "status": status,
            "reason": reason,
            "duration_ms": round(1000 * (time.monotonic() - self.started), 2),
        }))

    def send_error(self, code, message=None, explain=None):
        # Do not echo malformed requests in HTML.
        self.request_version = self.protocol_version
        self.reply(code, {"error": "invalid"})

    def reply(self, status, data, mime="application/json", reason=None, tag=None):
        if status == 304:
            body = b""
        elif mime == "application/json":
            body = json.dumps(data, allow_nan=False).encode()
        else:
            body = data
        self.log_result(status, reason or (data["error"] if status >= 400 else None))
        self.send_response_only(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        if tag:
            self.send_header("ETag", tag)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Request-ID", self.request_id)
        if status == 503:
            self.send_header("Retry-After", "1")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def parse_request(self):
        if not super().parse_request():
            return False
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if (self.request_version not in ("HTTP/1.0", "HTTP/1.1")
                or len(hosts) != 1 or hosts[0] not in self.server.hosts
                or origins and origins != ["http://" + hosts[0]]):
            self.send_error(400)
            return False
        # BaseHTTPRequestHandler collapses leading slashes. Match the exact path.
        self.path = self.requestline.split()[1]
        return True

    def do_GET(self):
        if self.path == "/api/state":
            self.operation = "state"
            validator = self.headers.get("If-None-Match", "")
            match = re.fullmatch(r'W/"([0-9a-f]{32})-(0|[1-9][0-9]{0,8})"', validator)
            if match and match[1] == self.server.epoch:
                state = self.server.ledger.state(unchanged=int(match[2]))
                if state is None:
                    return self.reply(304, None, tag=validator)
            else:
                state = self.server.ledger.state()
            tag = 'W/"{}-{}"'.format(self.server.epoch, state["revision"]) if "revision" in state else None
            self.reply(200, state, tag=tag)
        elif self.path in ASSETS:
            self.operation = "static"
            name, mime = ASSETS[self.path]
            self.reply(200, (STATIC / name).read_bytes(), mime)
        else:
            self.reply(404, {"error": "missing"})

    def read_command(self):
        lengths = self.headers.get_all("Content-Length", [])
        types = self.headers.get_all("Content-Type", [])
        if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,4}", lengths[0])
                or len(types) != 1 or types[0].lower() != "application/json"):
            raise ValueError("invalid headers")
        size = int(lengths[0])
        if not 1 <= size <= MAX_BODY:
            raise ValueError("invalid size")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError("incomplete body")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)

    def do_POST(self):
        try:
            body = self.read_command()
        except (ValueError, RecursionError):
            return self.send_error(400)
        ledger = self.server.ledger
        payment = re.fullmatch(r"/api/payments/(pi_[0-9a-f]{32})/(succeed|fail)", self.path)
        order = re.fullmatch(r"/api/orders/([A-Z])/(pay|cancel|deliver)", self.path)
        if self.path == "/api/payments":
            self.operation = "start"
            if not isinstance(body, dict) or body.keys() != {"amount", "key"}:
                return self.send_error(400)
            result = ledger.start(body["amount"], body["key"])
        elif payment or order:
            if body != {}:
                return self.send_error(400)
            self.operation = (payment or order)[2]
            if payment:
                result = ledger.settle(*payment.groups())
            else:
                result = ledger.order(*order.groups())
        else:
            return self.reply(404, {"error": "missing"})
        self.reply(200, result)


class BusyHandler(Handler):
    """Reject excess connections on the accepting thread without executing commands."""

    timeout = 0.1

    def serve(self):
        self.command = None
        self.request_version = self.protocol_version
        self.reply(503, {"error": "busy"}, reason="capacity")
        # A client may still be sending a POST in two writes. Closing with
        # unread data can reset the connection and discard the 503 response.
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            # The peer already disconnected after receiving the 503.
            return
        deadline = time.monotonic() + self.timeout
        remaining = 65536
        while remaining and (wait := deadline - time.monotonic()) > 0:
            self.connection.settimeout(wait)
            try:
                part = self.connection.recv(remaining)
            except TimeoutError:
                break
            if not part:
                break
            remaining -= len(part)


class Server(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = False

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                BusyHandler(request, client_address, self)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_server(ledger, port=8000):
    server = Server(("127.0.0.1", port), Handler)
    server.slots = threading.BoundedSemaphore(32)
    server.epoch = uuid.uuid4().hex
    server.ledger = ledger
    server.hosts = {f"{host}:{server.server_port}" for host in ("localhost", "127.0.0.1")}
    if server.server_port == 80:
        server.hosts.update({"localhost", "127.0.0.1"})
    return server
