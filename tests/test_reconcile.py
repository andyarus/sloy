"""Испорченные снимки без участия самой реализации кошелька."""
import unittest
from copy import deepcopy
from unittest.mock import patch

from qa.load import Client, percentiles
from qa.reconcile import reconcile


def snapshot():
    payments = [
        {"id": "pi_" + digit * 32, "status": status, "amount": 10000}
        for digit, status in zip("321", ("processing", "failed", "succeeded"))
    ]
    moves = [
        ("credit", payments[-1]["id"], 10000),
        ("debit", "A", -8000), ("refund", "A", 8000),
        ("debit", "B", -8000), ("debit", "C", -2000),
    ]
    return {
        "revision": 10, "balance": 0, "payments": payments,
        "orders": [
            {"id": "A", "price": 8000, "status": "refunded"},
            {"id": "B", "price": 8000, "status": "delivered"},
            {"id": "C", "price": 2000, "status": "paid"},
        ],
        "entries": [
            {"id": i * 2, "kind": kind, "ref": ref, "amount": amount,
             "at": "2026-12-22T10:00:00Z"}
            for i, (kind, ref, amount) in reversed(list(enumerate(moves, 1)))
        ],
    }


class ReconcileTests(unittest.TestCase):
    def test_valid_snapshots_can_skip_revisions(self):
        before = snapshot()
        before.update(entries=[], payments=[], revision=0)
        for order in before["orders"]:
            order["status"] = "new"
        reconcile(before)
        reconcile(snapshot(), before)
        reconcile(snapshot(), snapshot())

    def test_consistent_total_does_not_prove_consistency(self):
        for group, index, changes in [
            ("orders", 0, {"status": "new"}),
            ("orders", 1, {"id": "A"}),
            ("orders", 2, {"price": 20}),
            ("orders", 2, {"status": "invoiced"}),
            ("payments", 0, {"amount": 0}),
            ("payments", 0, {"amount": True}),
            ("payments", 0, {"id": "pi_" + "2" * 32}),
            ("payments", 1, {"status": "succeeded"}),
            ("payments", 2, {"status": "processing"}),
            ("payments", 2, {"amount": 9999}),
            ("entries", 0, {"id": 8}),
            ("entries", 0, {"id": 7}),
            ("entries", 0, {"amount": -2000.0}),
            ("entries", 0, {"at": "вчера"}),
            ("entries", 0, {"at": "2026-12-22"}),
            ("entries", 0, {"at": "2026-12-22T10:00:00"}),
            ("entries", 2, {"ref": "B"}),
            ("entries", 4, {"ref": "pi_" + "2" * 32}),
        ]:
            with self.subTest(group=group, index=index, changes=changes):
                state = snapshot()
                state[group][index].update(changes)
                with self.assertRaises(AssertionError):
                    reconcile(state)

    def test_wrong_debit_and_refund_cancel_each_other_out(self):
        state = snapshot()
        state["entries"][3]["amount"] = -7500
        state["entries"][2]["amount"] = 7500
        with self.assertRaises(AssertionError):
            reconcile(state)

    def test_wrong_totals_and_revision(self):
        for changes in ({"revision": 11}, {"balance": 1}, {"balance": False}):
            with self.subTest(changes=changes):
                state = snapshot()
                state.update(changes)
                with self.assertRaises(AssertionError):
                    reconcile(state)

    def test_invalid_prefixes_even_if_every_move_and_total_match(self):
        for i, j in ((4, 3), (3, 2)):  # Сначала долг или возврат перед покупкой.
            with self.subTest(i=i, j=j):
                state = snapshot()
                rows = state["entries"]
                rows[i], rows[j] = rows[j], rows[i]
                rows[i]["id"], rows[j]["id"] = rows[j]["id"], rows[i]["id"]
                with self.assertRaises(AssertionError):
                    reconcile(state)

    def test_attempt_limit_includes_pending_payments(self):
        state = snapshot()
        state["payments"] += [
            {"id": f"pi_{i:032x}", "amount": 1, "status": "processing"}
            for i in range(9998)
        ]
        state["revision"] += 9998
        with self.assertRaises(AssertionError):
            reconcile(state)

    def test_repeated_credit_with_matching_total(self):
        state = snapshot()
        state["entries"].insert(0, dict(state["entries"][-1], id=12))
        state.update(revision=11, balance=10000)
        with self.assertRaises(AssertionError):
            reconcile(state)

    def test_settlement_and_delivery_between_reads(self):
        before = snapshot()
        before["payments"][1]["status"] = "processing"
        before["orders"][1]["status"] = "paid"
        before["revision"] -= 2
        reconcile(before)
        reconcile(snapshot(), before)
        with self.assertRaises(AssertionError):
            reconcile(before, snapshot())

    def test_old_history_must_be_preserved_between_reads(self):
        before = snapshot()
        for field in ("payments", "entries", "status"):
            with self.subTest(field=field):
                after = deepcopy(before)
                payments = after["payments"]
                payments.insert(0, dict(payments[0], id="pi_" + "4" * 32))
                after["revision"] += 1
                if field == "payments":
                    payments.reverse()
                elif field == "entries":
                    after["entries"][0]["id"] += 1
                else:
                    payments[2]["status"] = "processing"
                    after["revision"] -= 1
                reconcile(after)
                with self.assertRaises(AssertionError):
                    reconcile(after, before)


class LoadTests(unittest.TestCase):
    def test_nearest_rank(self):
        self.assertEqual(percentiles([9, 2]), (2, 9, 9))
        self.assertEqual(percentiles(range(100, 0, -1)), (50, 95, 99))

    def test_conflict_instead_of_success_fails_load_run(self):
        with patch("qa.load.HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 409
            response.read.return_value = b'{"error":"insufficient"}'
            with self.assertRaisesRegex(AssertionError, "409"):
                Client(1).request("pay", "orders/A/pay", {})

    def test_stale_read_even_if_all_invariants_hold(self):
        # Удалим единственную, последнюю покупку C, сохранив целостность.
        state = snapshot()
        state["entries"].pop(0)
        state["orders"][2]["status"] = "new"
        state.update(balance=2000, revision=9)
        reconcile(state)
        with patch.object(Client, "request", return_value=state):
            with self.assertRaisesRegex(AssertionError, "оплата C"):
                Client(1).read(paid_ref="C")

    def test_busy_retry_is_counted_and_preserves_command_identity(self):
        with patch("qa.load.HTTPConnection") as connection, patch("time.sleep") as sleep:
            client = Client(1)
            command = {"key": "same-request", "amount": 1200}
            response = connection.return_value.getresponse.return_value
            response.status = 503
            response.headers = {"Retry-After": "1"}
            response.read.return_value = b'{"error":"busy"}'
            with self.assertRaisesRegex(AssertionError, "503"):
                client.request("start", "payments", command)
            post = connection.return_value.request
            self.assertEqual(post.call_count, 3)
            self.assertEqual(post.call_args_list, [post.call_args] * 3)
            self.assertEqual(sleep.call_count, 2)
            sleep.assert_called_with(1)
            self.assertEqual([name for name, _ in client.samples], ["503 start"] * 3)
