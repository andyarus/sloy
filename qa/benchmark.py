"""Cost of reading a synthetic local wallet. Run with python -m qa.benchmark."""

import cProfile
import json
import pstats
import sqlite3
import statistics
import tempfile
import time
import tracemalloc
from contextlib import closing
from pathlib import Path

from qa.reconcile import reconcile
from sloy.ledger import Ledger


def seed(db, previous, size):
    # Populate the fixture in one transaction. Never time fixture generation.
    with db:
        for i in range(previous, size):
            ref = f"pi_{i:032x}"
            db.execute("INSERT INTO payments(id,request_key,amount,status) "
                       "VALUES (?,?,100,'succeeded')", (ref, f"profile-{i}"))
            db.execute("INSERT INTO entries(kind,ref,amount) VALUES ('credit',?,100)", (ref,))
        db.execute("UPDATE wallet SET revision=?", (2 * size,))


def measure(size, name, operation):
    durations = []
    for _ in range(15):
        start = time.perf_counter()
        operation()
        durations.append(1000 * (time.perf_counter() - start))
    tracemalloc.start()
    try:
        result = operation()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    print(f"{size:5} {name:12} median={statistics.median(durations):.2f} ms "
          f"peak={peak // 1024} KiB body={len(result or b'')} B")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "benchmark.db"
        wallet = Ledger(path)

        def encode():
            return json.dumps(wallet.state()).encode()

        previous = 0
        with closing(sqlite3.connect(path)) as db:
            for size in (10, 1_000, 10_000):
                seed(db, previous, size)
                previous = size
                reconcile(wallet.state())
                measure(size, "read+json", encode)
                measure(size, "unchanged", lambda: wallet.state(unchanged=2 * size))
        with cProfile.Profile() as profile:
            for _ in range(5):
                encode()
        pstats.Stats(profile).strip_dirs().sort_stats("tottime").print_stats(8)


if __name__ == "__main__":
    main()
