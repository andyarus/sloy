"""python -m qa.load — три фазы на одной временной дисковой базе через HTTP."""
import json
import sqlite3
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from time import perf_counter

from .reconcile import PRICES, check, reconcile

ROUNDS = 16
PHASES = [
    ("Обычная нагрузка", 2, "A", "cancel"),
    ("Всплеск", 12, "B", "deliver"),
    ("Восстановление", 2, "C", "cancel"),
]


class Client:
    def __init__(self, port, previous=None):
        self.port = port
        self.previous = previous
        self.samples = []
        self.receipts = []

    def request(self, operation, path, body=None, expected=200):
        payload = None if body is None else json.dumps(body)
        method = "GET" if body is None else "POST"
        for attempt in range(3):
            started = perf_counter()
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
                conn.request(method, "/api/" + path, payload, {"Content-Type": "application/json"})
                response = conn.getresponse()
                data = response.read()
                busy = response.status == 503
                label = "503 " + operation if busy else operation
                self.samples.append((label, 1000 * (perf_counter() - started)))
            if not busy or attempt == 2:
                break
            check(response.headers.get("Retry-After") == "1" and
                  json.loads(data) == {"error": "busy"}, "Некорректный ответ на перегрузку")
            time.sleep(1)
        check(response.status == expected, f"{path} HTTP {response.status} {data[:160]!r}")
        return json.loads(data)

    def read(self, *, paid_ref=None):
        state = self.request("state", "state")
        reconcile(state, self.previous)
        if paid_ref is not None:
            check(any(o["id"] == paid_ref and o["status"] == "paid" for o in state["orders"]),
                  f"Не видна подтверждённая оплата {paid_ref}")
        self.previous = state
        return state

    def order(self, ref, action, status):
        result = self.request(action, f"orders/{ref}/{action}", {})
        check(result == {"id": ref, "price": PRICES[ref], "status": status}, result)

    def top_up(self, key, amount, fail):
        body = {"key": key, "amount": amount}
        payment = self.request("start", "payments", body)
        ref = payment["id"]
        check(payment == {"id": ref, "amount": amount, "status": "processing"}, payment)
        check(self.request("repeat start", "payments", body) == payment, f"Повтор {key}")
        action = "fail" if fail else "succeed"
        path = f"payments/{ref}/{action}"
        receipt = dict(payment, status="failed" if fail else "succeeded")
        for label in (action, "repeat " + action):
            response = self.request(label, path, {})
            check(response == receipt, f"{label} {response}, ожидалось {receipt}")
        self.receipts.append(receipt)


def percentiles(samples):
    ordered = sorted(samples)
    return tuple(ordered[ceil(len(ordered) * p / 100) - 1] for p in (50, 95, 99))


def report(name, clients, elapsed, final):
    times = defaultdict(list)
    for client in clients:
        for label, ms in client.samples:
            times[label].append(ms)
    n = sum(map(len, times.values()))
    print(f"\n{name}, клиентов {len(clients)}, HTTP-запросов {n} за {elapsed:.2f} с "
          f"({n / elapsed:.1f} запр./с), ревизия {final['revision']}, {final['balance']} центов")
    print(f"{'HTTP, мс':<16}{'n':>6}{'p50':>10}{'p95':>10}{'p99':>10}")
    for label, values in sorted(times.items()):
        p50, p95, p99 = percentiles(values)
        print(f"{label:<16}{len(values):6}{p50:10.2f}{p95:10.2f}{p99:10.2f}")


def phase(observer, name, count, ref, action):
    before = observer.previous
    clients = [Client(observer.port, before) for _ in range(count)]
    ready = Barrier(count)
    terminal = "refunded" if action == "cancel" else "delivered"

    def work(index):
        client = clients[index]
        ready.wait(timeout=5)
        for i in range(ROUNDS):
            key = f"load-{ref}-{index}-{i}"
            client.top_up(key, 10000 + i, fail=(i % 4 == 3))
            if i == 0:
                client.order(ref, "pay", "paid")
            state = client.read(paid_ref=ref)
            check(client.receipts[-1] in state["payments"], f"Не виден результат {key}")

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=count) as pool:
        list(pool.map(work, range(count)))
        # Только когда каждый увидел успешную оплату, закрываем один и тот же заказ.
        list(pool.map(lambda client: client.order(ref, action, terminal), clients))
    elapsed = perf_counter() - started

    final = observer.read()
    expected = list(before["payments"])
    for client in clients:
        reconcile(final, client.previous)
        expected.extend(client.receipts)
    check(len(final["payments"]) == len(expected) and
          {p["id"]: p for p in final["payments"]} == {p["id"]: p for p in expected},
          "Набор платежей расходится с ответами на запросы")
    orders = [dict(o, status=terminal) if o["id"] == ref else o for o in before["orders"]]
    check(final["orders"] == orders, f"Ожидались заказы {orders}")
    report(name, clients, elapsed, final)


def main():
    from sloy.http import make_server
    from sloy.ledger import Ledger

    print(f"Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}, "
          f"циклов на клиента {ROUNDS}")
    with TemporaryDirectory() as tmp, make_server(Ledger(Path(tmp) / "load.db"), 0) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            observer = Client(server.server_port)
            initial = observer.read()
            check(initial["revision"] == 0, "База не пуста")
            result = observer.request("pay", "orders/A/pay", {}, expected=409)
            check(result == {"error": "insufficient"}, result)
            check(observer.read() == initial, "Отклонённая оплата изменила кошелёк")
            for config in PHASES:
                phase(observer, *config)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
