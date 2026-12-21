"""Сравнение двух клиентов и независимой модели. python -m qa.properties"""
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import example, given, settings, strategies as st

from qa.reconcile import check, reconcile
from sloy.ledger import DomainError, Ledger


# Столбцы — pay, cancel, deliver. Числовой код с причиной означает отказ.
TRANSITIONS = {
    "new":       ("paid", (409, "unpaid"), (409, "unpaid")),
    "paid":      ("paid", "refunded", "delivered"),
    "refunded":  ((409, "refunded"), "refunded", (409, "refunded")),
    "delivered": ("delivered", (409, "delivered"), "delivered"),
}
ACTIONS = ("pay", "cancel", "deliver")
PRICES = {"A": 8000, "B": 8000, "C": 2000}


class Model:
    def __init__(self):
        self.payments = {}
        self.orders = {ref: "new" for ref in PRICES}
        self.entries = []

    def balance(self):
        funded = sum(p["amount"] for p in self.payments.values() if p["status"] == "succeeded")
        spent = sum(PRICES[ref] for ref, s in self.orders.items() if s in ("paid", "delivered"))
        return funded - spent

    def apply(self, op, ref, arg, reply):
        if op == "start":
            if not 1 <= arg <= 1_000_000:
                return 400, "invalid"
            if ref not in self.payments:
                # Единственное значение от сервера — непрозрачный ID новой попытки.
                check(isinstance(reply, dict), f"Пополнение отклонено {reply}")
                self.payments[ref] = dict(id=reply["id"], amount=arg, status="processing")
            item = self.payments[ref]
            return item if item["amount"] == arg else (409, "conflict")
        if op == "settle":
            if ref not in self.payments:
                return 404, "missing"
            item = self.payments[ref]
            target = {"succeed": "succeeded", "fail": "failed"}[arg]
            if item["status"] == "processing":
                item["status"] = target
                if target == "succeeded":
                    self.entries.append(("credit", item["id"], item["amount"]))
            return item if item["status"] == target else (409, "conflict")

        current = self.orders[ref]
        target = TRANSITIONS[current][ACTIONS.index(arg)]
        if isinstance(target, tuple):
            return target
        price = PRICES[ref]
        if current == "new":
            if self.balance() < price:
                return 409, "insufficient"
            self.entries.append(("debit", ref, -price))
        if current == "paid" and target == "refunded":
            self.entries.append(("refund", ref, price))
        self.orders[ref] = target
        return dict(id=ref, price=price, status=target)

    def verify(self, state, previous=None):
        reconcile(state, previous)
        check(state["balance"] == self.balance(), state)
        check(state["payments"] == list(reversed(self.payments.values())), state)
        check({o["id"]: o["status"] for o in state["orders"]} == self.orders, state)
        entries = [(e["kind"], e["ref"], e["amount"]) for e in reversed(state["entries"])]
        check(entries == self.entries, (entries, self.entries))


keys = st.sampled_from(["attempt1", "attempt2", "attempt3"])
amounts = st.sampled_from([0, 1, 1999, 2000, 7999, 8000, 1_000_000, 1_000_001])
amounts |= st.integers(1, 1_000_000)
commands = st.one_of(
    st.tuples(st.just("start"), keys, amounts),
    st.tuples(st.just("settle"), keys, st.sampled_from(["succeed", "fail"])),
    st.tuples(st.just("order"), st.sampled_from(list(PRICES)), st.sampled_from(ACTIONS)),
)


@st.composite
def scenarios(draw):
    # Без префикса короткие истории почти всегда проверяют только пустой кошелёк.
    prefix = []
    if draw(st.booleans()):
        ref = draw(st.sampled_from(list(PRICES)))
        amount = draw(st.sampled_from([PRICES[ref], 10_000]) | st.integers(PRICES[ref], 1_000_000))
        prefix = [("start", "attempt1", amount), ("settle", "attempt1", "succeed"),
                  ("order", ref, "pay"), ("order", ref, draw(st.sampled_from(ACTIONS)))]
    return prefix + draw(st.lists(commands, min_size=1, max_size=26))


@settings(max_examples=100, deadline=None, derandomize=True)
@given(scenarios())
@example([("start", "attempt1", 8000), ("settle", "attempt1", "succeed"),
          ("order", "A", "pay"), ("order", "B", "pay"), ("order", "A", "cancel"),
          ("order", "A", "cancel"), ("order", "B", "pay"), ("order", "B", "deliver"),
          ("order", "B", "cancel")])
@example([("start", "attempt1", 1), ("settle", "attempt1", "fail"), ("start", "attempt1", 1),
          ("settle", "attempt1", "succeed"), ("start", "attempt2", 1),
          ("settle", "attempt2", "succeed"), ("settle", "attempt2", "succeed")])
def histories(steps):
    with TemporaryDirectory() as folder:
        writer, reader = (Ledger(Path(folder, "wallet.db")) for _ in range(2))
        model = Model()
        previous = reader.state()
        model.verify(previous)
        for op, ref, arg in steps:
            try:
                if op == "start":
                    reply = writer.start(arg, ref)
                elif op == "settle":
                    payment = model.payments.get(ref)
                    reply = writer.settle(payment["id"] if payment else "unknown", arg)
                else:
                    reply = writer.order(ref, arg)
            except DomainError as exc:
                reply = exc.status, exc.code
            expected = model.apply(op, ref, arg, reply)
            check(reply == expected, (op, ref, arg, reply, expected))
            state = reader.state()
            model.verify(state, previous)
            previous = state
            writer, reader = reader, writer


if __name__ == "__main__":
    histories()
    print("Сравнение историй с моделью прошло")
