#!/usr/bin/env python3
"""Запуск сервиса: python run.py [--port 8080] [--db stockwatch.db] [--no-seed] [--simulate]"""
import argparse
import os
import signal

from stockwatch.http_app import App, make_server
from stockwatch.seed import is_empty, seed_demo
from stockwatch.service import Stock


def main():
    ap = argparse.ArgumentParser(description="Мониторинг остатков, сроков годности и стоп-листов")
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    ap.add_argument("--db", default=os.environ.get("DB_PATH", "stockwatch.db"),
                    help="файл SQLite (':memory:' — без сохранения)")
    ap.add_argument("--no-seed", action="store_true", help="не заполнять демо-данными пустую базу")
    ap.add_argument("--simulate", type=int, nargs="?", const=0, default=None, metavar="TIME_SCALE",
                    help="сразу включить генератор событий (0 — реальное время, 30 или 120 — ускорение)")
    args = ap.parse_args()

    stock = Stock(args.db)
    if not args.no_seed and is_empty(stock):
        seed_demo(stock)
        print("База пуста — загружены демонстрационные данные.")

    app = App(stock, token=os.environ.get("API_TOKEN"))
    app.start_background()
    if args.simulate is not None:
        app.sim.start(args.simulate)
    server = make_server(app, args.host, args.port)

    def shutdown(*_):
        app.stop()
        import threading
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    print(f"Сервис запущен: http://{args.host}:{args.port}  (Ctrl+C — остановить)")
    if app.token:
        print("Запись защищена: нужен заголовок X-API-Key.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        server.server_close()


if __name__ == "__main__":
    main()
