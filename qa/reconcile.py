"""Сверка публичного снимка кошелька без обращения к коду сервиса и БД."""
import re
from datetime import datetime

PRICES = {"A": 8000, "B": 8000, "C": 2000}


def check(condition, message):
    # Проверки работают и при python -O.
    if not condition:
        raise AssertionError(message)


def _fields(row, **types):
    if (type(row) is not dict or row.keys() != types.keys()
            or any(type(row[key]) is not cls for key, cls in types.items())):
        raise AssertionError(f"Неверные поля или типы {row!r}")


def _progress(old, new):
    # Оба списка от новых к старым. Между чтениями могут пройти несколько команд.
    check(new["revision"] >= old["revision"], "Вернулась старая ревизия")
    if new["revision"] == old["revision"]:
        check(old == new, "Снимок изменился без смены ревизии")
        return
    entries = old["entries"]
    check(not entries or new["entries"][-len(entries):] == entries,
          "Переписана история проводок")
    payments = old["payments"]
    check(len(new["payments"]) >= len(payments), "Потеряна попытка оплаты")
    for before, after in zip(reversed(payments), reversed(new["payments"])):
        if before["status"] == "processing":
            before = dict(before, status=after["status"])
        check(before == after, f"Изменена попытка или её позиция {before!r}")
    for before, after in zip(old["orders"], new["orders"]):
        if before["status"] in ("refunded", "delivered"):
            check(before == after, f"Изменён закрытый заказ {before!r}")


def reconcile(state, previous=None):
    """Проверить снимок и при наличии ранее проверенного снимка сравнить их."""
    _fields(state, revision=int, balance=int, orders=list, payments=list, entries=list)
    check(len(state["payments"]) <= 10_000, "Превышен лимит попыток")
    expected = set()
    # Отдельно учитываем создание платежа и каждую проводку. У отказа
    # и выдачи проводки нет, но они тоже продвигают ревизию.
    changes = len(state["payments"]) + len(state["entries"])
    seen = set()
    for payment in state["payments"]:
        _fields(payment, id=str, amount=int, status=str)
        ref, amount = payment["id"], payment["amount"]
        check(re.fullmatch(r"pi_[a-f0-9]{32}", ref) and ref not in seen, f"ID платежа {ref}")
        seen.add(ref)
        check(1 <= amount <= 1_000_000, f"Сумма платежа {payment}")
        check(payment["status"] in ("succeeded", "failed", "processing"), payment)
        if payment["status"] == "succeeded":
            expected.add(("credit", ref, amount))
        elif payment["status"] == "failed":
            changes += 1

    check(len(state["orders"]) == len(PRICES), "Неверное число заказов")
    for order, (ref, price) in zip(state["orders"], PRICES.items()):
        _fields(order, id=str, price=int, status=str)
        check(order["id"] == ref and order["price"] == price, f"Карточка заказа {order}")
        status = order["status"]
        check(status in ("new", "paid", "delivered", "refunded"), order)
        if status != "new":
            expected.add(("debit", ref, -price))
        if status == "refunded":
            expected.add(("refund", ref, price))
        elif status == "delivered":
            changes += 1

    balance = last = 0
    for entry in reversed(state["entries"]):
        _fields(entry, id=int, kind=str, ref=str, amount=int, at=str)
        check(entry["id"] > last, f"Нарушен порядок проводок {entry}")
        last = entry["id"]
        try:
            datetime.strptime(entry["at"], "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as error:
            raise AssertionError(f"Дата проводки {entry}") from error
        kind, ref, amount = entry["kind"], entry["ref"], entry["amount"]
        check((kind, ref, amount) in expected, f"Лишняя или неверная проводка {entry}")
        expected.remove((kind, ref, amount))
        if kind == "refund":
            check(("debit", ref, -amount) not in expected, f"Возврат до оплаты {entry}")
        balance += amount
        check(balance >= 0, f"Отрицательный остаток после {entry}")

    check(not expected, f"Нет проводок {expected}")
    check(balance == state["balance"], f"Баланс {state['balance']}, ожидался {balance}")
    check(changes == state["revision"], f"Ревизия {state['revision']}, ожидалась {changes}")
    if previous is not None:
        _progress(previous, state)
