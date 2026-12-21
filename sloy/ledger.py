"""One local wallet. Every operation owns a fresh SQLite connection."""

import re
import sqlite3
from contextlib import closing, contextmanager
from uuid import uuid4

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS wallet (
    id INTEGER PRIMARY KEY CHECK (id=1),
    balance INTEGER NOT NULL CHECK (balance>=0),
    revision INTEGER NOT NULL CHECK (revision>=0)
) STRICT;
INSERT OR IGNORE INTO wallet VALUES (1,0,0);

CREATE TABLE IF NOT EXISTS payments (
    seq INTEGER PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    request_key TEXT UNIQUE NOT NULL,
    amount INTEGER NOT NULL CHECK (amount BETWEEN 1 AND 1000000),
    status TEXT NOT NULL CHECK (status IN ('processing','succeeded','failed'))
) STRICT;

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    price INTEGER NOT NULL CHECK (price>0),
    status TEXT NOT NULL CHECK (status IN ('new','paid','refunded','delivered'))
) STRICT;
INSERT OR IGNORE INTO orders VALUES
    ('A',8000,'new'), ('B',8000,'new'), ('C',2000,'new');

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    amount INTEGER NOT NULL,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (kind, ref),
    CHECK ((kind IN ('credit','refund') AND amount>0) OR
           (kind='debit' AND amount<0))
) STRICT;

CREATE TRIGGER IF NOT EXISTS post_entry AFTER INSERT ON entries
BEGIN
    UPDATE wallet SET balance=balance+NEW.amount WHERE id=1;
END;
COMMIT;
"""


class DomainError(Exception):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.code = code
        self.status = status


class Ledger:
    """Prices and settlement results originate on the server, never in the UI."""

    MAX_PAYMENTS = 10_000

    def __init__(self, path, timeout=2.0):
        self.path = path
        self.timeout = timeout
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=self.timeout, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _transaction(self, *, write=True):
        # Acquire writer ownership before reading any decision inputs.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def state(self, *, unchanged=None):
        with self._transaction(write=False) as db:
            snapshot = dict(db.execute("SELECT revision, balance FROM wallet").fetchone())
            if snapshot["revision"] == unchanged:
                return None
            snapshot["payments"] = [dict(row) for row in db.execute(
                "SELECT id, amount, status FROM payments ORDER BY seq DESC")]
            snapshot["entries"] = [dict(row) for row in db.execute(
                "SELECT * FROM entries ORDER BY id DESC")]
            snapshot["orders"] = [dict(row) for row in db.execute(
                "SELECT * FROM orders ORDER BY id")]
            return snapshot

    def start(self, amount, key):
        if (type(amount) is not int or not 1 <= amount <= 1_000_000
                or not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", key)):
            raise DomainError("invalid", 400)
        with self._transaction() as db:
            old = db.execute(
                "SELECT id, amount, status FROM payments WHERE request_key=?", (key,)
            ).fetchone()
            if old:
                if old["amount"] != amount:
                    raise DomainError("conflict")
                return dict(old)
            # No deletions. Even at capacity a lost response remains recoverable.
            if db.execute("SELECT count(*) FROM payments").fetchone()[0] >= self.MAX_PAYMENTS:
                raise DomainError("limit")
            payment_id = "pi_" + uuid4().hex
            db.execute("INSERT INTO payments(id, request_key, amount, status) "
                       "VALUES (?, ?, ?, 'processing')", (payment_id, key, amount))
            db.execute("UPDATE wallet SET revision=revision+1")
            return dict(id=payment_id, amount=amount, status="processing")

    def settle(self, payment_id, outcome):
        """Local Stripe simulator. A final PaymentIntent cannot change outcome."""
        if outcome not in ("succeed", "fail"):
            raise DomainError("invalid", 400)
        status = "succeeded" if outcome == "succeed" else "failed"
        with self._transaction() as db:
            payment = db.execute(
                "SELECT id, amount, status FROM payments WHERE id=?", (payment_id,)
            ).fetchone()
            if not payment:
                raise DomainError("missing", 404)
            if payment["status"] == status:
                return dict(payment)
            if payment["status"] != "processing":
                raise DomainError("conflict")
            db.execute("UPDATE payments SET status=? WHERE id=?", (status, payment_id))
            if status == "succeeded":
                db.execute("INSERT INTO entries(kind, ref, amount) VALUES ('credit', ?, ?)",
                           (payment_id, payment["amount"]))
            db.execute("UPDATE wallet SET revision=revision+1")
            return dict(payment, status=status)

    def order(self, order_id, action):
        if action not in ("pay", "cancel", "deliver"):
            raise DomainError("invalid", 400)
        with self._transaction() as db:
            order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if not order:
                raise DomainError("missing", 404)
            current = order["status"]
            if current == "new" and action != "pay":
                raise DomainError("unpaid")
            if current == "delivered" and action == "cancel":
                raise DomainError("delivered")
            if current == "refunded" and action != "cancel":
                raise DomainError("refunded")

            # The order ID is the idempotency key for each successful transition.
            target = {"pay": "paid", "cancel": "refunded", "deliver": "delivered"}[action]
            if current == target or (current == "delivered" and action == "pay"):
                return dict(order)

            price = order["price"]
            if action == "pay" and db.execute("SELECT balance FROM wallet").fetchone()[0] < price:
                raise DomainError("insufficient")
            db.execute("UPDATE orders SET status=? WHERE id=?", (target, order_id))
            if action != "deliver":
                kind, amount = ("debit", -price) if action == "pay" else ("refund", price)
                db.execute("INSERT INTO entries(kind, ref, amount) VALUES (?, ?, ?)",
                           (kind, order_id, amount))
            db.execute("UPDATE wallet SET revision=revision+1")
            return dict(order, status=target)
