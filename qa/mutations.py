"""Направленная проверка тестов ядра в рабочей копии. python -m qa.mutations"""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
SUITE = "tests.test_ledger"
RETRY = "test_abandoned_payment_and_delivery_of_duplicates"
DECLINE = "test_decline_and_a_fresh_attempt_with_same_amount"
BUY = "test_two_distinct_orders_compete_for_one_balance"
DELIVERY = "test_cancel_before_pay_and_fulfilment_before_cancel"
INPUT = "test_boundaries_and_bad_inputs"

# Каждая замена применяется отдельно. Для каждой указываем тест-свидетель.
MUTATIONS = [
    ("boolean-amount", INPUT, "type(amount) is not int", "not isinstance(amount, int)"),
    ("short-key", INPUT, "{8,80}", "{7,80}"),
    ("limit-off-by-one", "test_creation_limit_still_allows_retries",
     ">= self.MAX_PAYMENTS", "> self.MAX_PAYMENTS"),
    ("stale-start", RETRY, "return dict(old)", 'return dict(old, status="processing")'),
    ("stale-settlement", RETRY, "return dict(payment, status=status)", "return dict(payment)"),
    ("ignore-outcome-conflict", RETRY,
     'if payment["status"] != "processing":\n                raise DomainError("conflict")',
     'if payment["status"] != "processing":\n                return dict(payment)'),
    ("credit-declines", DECLINE, 'if status == "succeeded":', 'if status != "processing":'),
    ("credit-extra-cent", RETRY,
     'payment_id, payment["amount"]))', 'payment_id, payment["amount"]+1))'),
    ("oldest-attempt-first", DECLINE, "ORDER BY seq DESC", "ORDER BY seq ASC"),
    ("oldest-entry-first", BUY, "ORDER BY id DESC", "ORDER BY id ASC"),
    ("refund-unpaid", DELIVERY,
     'current == "new" and action != "pay"', 'current == "new" and action == "deliver"'),
    ("deliver-refunded", BUY,
     'current == "refunded" and action != "cancel"', 'current == "refunded" and action == "pay"'),
    ("accept-late-cancel", DELIVERY, 'raise DomainError("delivered")', "return dict(order)"),
    ("undercharge", BUY, '("debit", -price)', '("debit", -price+1)'),
    ("partial-refund", BUY, '("refund", price)', '("refund", price-1)'),
    ("commit-before-entry", "test_error_during_posting_rolls_back_status",
     'if action != "deliver":', 'db.commit()\n            if action != "deliver":'),
]


def run(folder, source, target):
    path = folder / "sloy/ledger.py"
    compile(source, str(path), "exec")
    path.write_text(source, encoding="utf-8")
    # Новый интерпретатор без кэша байткода и сторонних путей импорта.
    return subprocess.run(
        [sys.executable, "-E", "-S", "-B", "-m", "unittest", target],
        cwd=folder, env=dict(os.environ, TMPDIR=str(folder)), timeout=30,
        capture_output=True, text=True,
    )


def main():
    source = (ROOT / "sloy/ledger.py").read_text(encoding="utf-8")
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        for name in ("sloy/__init__.py", "tests/__init__.py", "tests/test_ledger.py"):
            (folder / name).parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / name, folder / name)

        baseline = run(folder, source, SUITE)
        if baseline.returncode or "Ran 0 tests" in baseline.stderr:
            raise SystemExit(baseline.stderr or "Не прошёл исходный набор")
        print(baseline.stderr.strip())
        detected = 0
        for name, test, old, new in MUTATIONS:
            if source.count(old) != 1 or old == new:
                raise SystemExit(f"Проверьте подстановку {name}")
            result = run(folder, source.replace(old, new), f"{SUITE}.LedgerTest.{test}")
            if result.returncode == 1 and f"FAIL: {test} (" in result.stderr:
                detected += 1
                print(f"Обнаружено {name} — {test}")
            elif not result.returncode:
                print(f"Пропущено {name} — {test}")
            else:
                # Ошибки окружения, импорта и выполнения не засчитываются.
                raise SystemExit(result.stderr or f"Ошибка запуска {name}")
        print(f"Обнаружено {detected}/{len(MUTATIONS)}")
        return int(detected != len(MUTATIONS))


if __name__ == "__main__":
    sys.exit(main())
