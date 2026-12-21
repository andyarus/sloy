"""Запуск локального учебного магазина."""

import argparse
import logging
import sqlite3

from .http import make_server
from .ledger import Ledger


def main():
    parser = argparse.ArgumentParser(prog="python -m sloy", description=__doc__)
    parser.add_argument("--db", default="sloy.sqlite3",
                        help="файл SQLite (по умолчанию %(default)s)")
    parser.add_argument("--port", default=8000, type=int,
                        help="порт (%(default)s, 0 для автоматического выбора)")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("порт должен быть от 0 до 65535")
    if not args.db or args.db == ":memory:":
        parser.error("нужен файл SQLite на диске")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        server = make_server(Ledger(args.db), args.port)
    except (OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    with server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
