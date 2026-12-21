import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from sloy.ledger import DomainError, Ledger


class LedgerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "store.sqlite3")
        self.wallet = Ledger(self.path)

    def rejected(self, code, command, *args):
        before = self.wallet.state()
        with self.assertRaises(DomainError) as error:
            command(*args)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(str(error.exception), code)
        expected_status = {"invalid": 400, "missing": 404}.get(code, 409)
        self.assertEqual(error.exception.status, expected_status)
        self.assertEqual(before, self.wallet.state())

    def test_abandoned_payment_and_delivery_of_duplicates(self):
        first = self.wallet.start(6000, "browser-1")
        self.assertRegex(first["id"], r"^pi_[0-9a-f]{32}\Z")
        self.assertEqual(first["status"], "processing")
        phone = Ledger(self.path)
        self.assertEqual(phone.state(), dict(self.wallet.state(), balance=0,
                                             payments=[first], entries=[], revision=1))
        self.assertEqual(first, phone.start(6000, "browser-1"))
        self.rejected("conflict", phone.start, 6001, "browser-1")
        success = phone.settle(first["id"], "succeed")
        self.assertEqual(success["status"], "succeeded")
        self.assertEqual(success, self.wallet.start(6000, "browser-1"))
        self.assertEqual(success, self.wallet.settle(first["id"], "succeed"))
        self.rejected("conflict", phone.settle, first["id"], "fail")
        state = Ledger(self.path).state()
        self.assertEqual((state["balance"], state["revision"]), (6000, 2))
        self.assertEqual([first["id"]], [e["ref"] for e in state["entries"]])

    def fund(self):
        for amount in (6000, 4000):
            payment = self.wallet.start(amount, f"fund-{amount}")
            self.wallet.settle(payment["id"], "succeed")

    def race(self, commands):
        barrier = threading.Barrier(len(commands))

        def run(command):
            barrier.wait(timeout=5)
            try:
                return "ok:" + command()["status"]
            except DomainError as exc:
                return exc.code

        with ThreadPoolExecutor(len(commands)) as pool:
            return list(pool.map(run, commands))

    def outcome(self, balance, status, movements, order="A"):
        state = self.wallet.state()
        self.assertEqual(state["balance"], balance)
        self.assertEqual(sum(e["amount"] for e in state["entries"]), balance)
        self.assertEqual([o["status"] for o in state["orders"] if o["id"] == order], [status])
        actual = [(e["kind"], e["amount"]) for e in reversed(state["entries"])
                  if e["ref"] == order]
        self.assertEqual(actual, movements)

    def test_two_distinct_orders_compete_for_one_balance(self):
        self.fund()
        second = Ledger(self.path)
        results = self.race([lambda: self.wallet.order("A", "pay"),
                             lambda: second.order("B", "pay")])
        self.assertCountEqual(results, ["ok:paid", "insufficient"])
        winner, loser = "AB" if results[0] == "ok:paid" else "BA"
        self.outcome(2000, "paid", [("debit", -8000)], winner)
        self.outcome(2000, "new", [], loser)
        self.wallet.order(winner, "pay")
        self.assertEqual(self.wallet.state()["revision"], 5)
        self.wallet.order(winner, "cancel")
        self.assertEqual(second.order(winner, "cancel")["status"], "refunded")
        self.outcome(10000, "refunded", [("debit", -8000), ("refund", 8000)], winner)
        self.rejected("refunded", second.order, winner, "pay")
        self.rejected("refunded", second.order, winner, "deliver")
        second.order(loser, "pay")
        self.outcome(2000, "paid", [("debit", -8000)], loser)

    def test_cancel_before_pay_and_fulfilment_before_cancel(self):
        self.rejected("insufficient", self.wallet.order, "A", "pay")
        self.fund()
        for command in ("cancel", "deliver"):
            self.rejected("unpaid", self.wallet.order, "A", command)
        self.wallet.order("A", "pay")
        for command in ("deliver", "deliver", "pay"):
            self.assertEqual(self.wallet.order("A", command)["status"], "delivered")
        self.rejected("delivered", self.wallet.order, "A", "cancel")
        self.outcome(2000, "delivered", [("debit", -8000)])
        self.wallet.order("C", "pay")
        self.outcome(0, "paid", [("debit", -2000)], "C")

    def test_race_pay_cancel(self):
        self.fund()
        pay, cancel = self.race([lambda: self.wallet.order("A", "pay"),
                                 lambda: self.wallet.order("A", "cancel")])
        self.assertEqual(pay, "ok:paid")
        if cancel == "unpaid":
            self.outcome(2000, "paid", [("debit", -8000)])
        else:
            self.assertEqual(cancel, "ok:refunded")
            self.outcome(10000, "refunded", [("debit", -8000), ("refund", 8000)])

    def test_only_one_terminal_action(self):
        self.fund()
        self.wallet.order("A", "pay")
        outcomes = self.race([lambda: self.wallet.order("A", "deliver"),
                              lambda: self.wallet.order("A", "cancel")])
        if outcomes == ["ok:delivered", "delivered"]:
            self.outcome(2000, "delivered", [("debit", -8000)])
        else:
            self.assertEqual(outcomes, ["refunded", "ok:refunded"])
            self.outcome(10000, "refunded", [("debit", -8000), ("refund", 8000)])

    def test_reserved_writer_allows_snapshots_but_blocks_payment(self):
        wallet = Ledger(self.path, timeout=0)
        before = wallet.state()
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(wallet.state(), before)
            with self.assertRaises(sqlite3.OperationalError) as error:
                wallet.start(8000, "retry-key")
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            writer.rollback()
        self.assertEqual(wallet.state(), before)
        payment = wallet.start(8000, "retry-key")
        self.assertEqual(wallet.state()["payments"], [payment])

    def test_reader_blocks_commit_and_retry_charges_once(self):
        self.fund()
        wallet = Ledger(self.path, timeout=0)
        before = wallet.state()
        with closing(sqlite3.connect(self.path)) as reader:
            # In rollback journal mode a shared read lock blocks commit, not BEGIN IMMEDIATE.
            reader.execute("PRAGMA journal_mode=DELETE")
            reader.execute("BEGIN")
            reader.execute("SELECT balance FROM wallet").fetchone()
            with self.assertRaises(sqlite3.OperationalError) as error:
                wallet.order("A", "pay")
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            reader.rollback()
        self.assertEqual(wallet.state(), before)
        paid = wallet.order("A", "pay")
        self.assertEqual(paid, {"id": "A", "price": 8000, "status": "paid"})
        self.assertEqual(wallet.order("A", "pay"), paid)
        self.assertEqual(wallet.state()["revision"], before["revision"] + 1)
        self.outcome(2000, "paid", [("debit", -8000)])

    def test_error_during_posting_rolls_back_status(self):
        self.fund()
        before = self.wallet.state()
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TRIGGER fault BEFORE INSERT ON entries "
                       "BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.wallet.order("A", "pay")
        self.assertEqual(before, Ledger(self.path).state())
        db.execute("DROP TRIGGER fault")
        db.close()
        self.wallet.order("A", "pay")
        self.outcome(2000, "paid", [("debit", -8000)])

    def test_decline_and_a_fresh_attempt_with_same_amount(self):
        first = self.wallet.start(1200, "checkout-1")
        for _ in range(2):
            self.assertEqual(self.wallet.settle(first["id"], "fail")["status"], "failed")
        self.rejected("conflict", self.wallet.settle, first["id"], "succeed")
        second = self.wallet.start(1200, "checkout-2")
        self.assertNotEqual(first["id"], second["id"])
        state = self.wallet.state()
        self.assertEqual((state["balance"], state["revision"], state["entries"]), (0, 3, []))
        self.assertEqual([p["status"] for p in state["payments"]], ["processing", "failed"])

    def test_parallel_retries(self):
        self.race([lambda: self.wallet.start(1, "same-key")] * 8)
        payment, = self.wallet.state()["payments"]
        self.assertEqual(self.race([lambda: self.wallet.settle(payment["id"], "succeed")] * 8),
                         ["ok:succeeded"] * 8)
        self.outcome(1, "new", [])
        self.assertEqual(self.wallet.state()["revision"], 2)

    def test_boundaries_and_bad_inputs(self):
        self.wallet.start(1_000_000, "Zz" * 40)
        for value in (True, None, "100", 1.5, 0, -1, 1_000_001, 2**100):
            self.rejected("invalid", self.wallet.start, value, "valid-key")
        for key in (2, "k" * 7, "k" * 81, "a bad key"):
            self.rejected("invalid", self.wallet.start, 1, key)
        self.rejected("invalid", self.wallet.order, "A", "unknown")
        self.rejected("invalid", self.wallet.settle, "other", "unknown")
        self.rejected("missing", self.wallet.order, "D", "pay")
        self.rejected("missing", self.wallet.settle, "other", "fail")

    def test_creation_limit_still_allows_retries(self):
        from unittest.mock import patch
        with patch.object(Ledger, "MAX_PAYMENTS", 1):
            payment = self.wallet.start(1, "same-key")
            self.rejected("limit", self.wallet.start, 1, "other-key")
            self.assertEqual(payment, self.wallet.start(1, "same-key"))
            self.wallet.settle(payment["id"], "succeed")
            self.assertEqual(self.wallet.state()["balance"], 1)
