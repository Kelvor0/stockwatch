"""HTTP-слой: JSON API, SSE-поток и раздача статики (только стандартная библиотека)."""
from __future__ import annotations

import hmac
import json
import mimetypes
import os
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .seed import seed_demo
from .service import AppError, NotFound, Stock, ValidationError
from .simulator import Simulator

MAX_BODY = 256 * 1024
WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")


class Hub:
    """Рассылка событий подписчикам SSE."""

    def __init__(self):
        self._subs: set[queue.Queue] = set()
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def publish(self, kind: str, **info):
        msg = (kind, info)
        with self._lock:
            for q in list(self._subs):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass

    @property
    def count(self) -> int:
        return len(self._subs)


class App:
    def __init__(self, stock: Stock, token: str | None = None, sweep_interval: float = 1.0):
        self.stock = stock
        self.hub = Hub()
        self.token = token or None
        self.sim = Simulator(stock)
        self.sweep_interval = sweep_interval
        self._stop = threading.Event()
        stock.on_change = lambda kind, **info: self.hub.publish("changed", reason=kind, **info)

    def start_background(self):
        def sweeper():
            while not self._stop.wait(self.sweep_interval):
                try:
                    self.stock.sweep_expired()
                except Exception:
                    pass
        threading.Thread(target=sweeper, name="expiry-sweeper", daemon=True).start()

    def stop(self):
        self._stop.set()
        self.sim.stop()


class Handler(BaseHTTPRequestHandler):
    server_version = "StockWatch/1.0"
    protocol_version = "HTTP/1.1"
    app: App  # назначается в make_server

    # ------------------------------------------------------------ утилиты
    def log_message(self, fmt, *args):  # тише в консоли
        if os.environ.get("STOCKWATCH_LOG"):
            super().log_message(fmt, *args)

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload):
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def _error(self, e: AppError):
        self._json(e.status, {"error": {"code": e.code, "message": e.message, **e.extra}})

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValidationError("Некорректный Content-Length")
        if length > MAX_BODY:
            raise ValidationError("Слишком большое тело запроса")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValidationError("Тело запроса должно быть корректным JSON")
        if not isinstance(data, dict):
            raise ValidationError("Ожидается JSON-объект")
        return data

    def _authorized(self) -> bool:
        token = self.app.token
        if not token:
            return True
        given = self.headers.get("X-API-Key", "")
        return hmac.compare_digest(given.encode(), token.encode())

    # ------------------------------------------------------------ маршрутизация
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str):
        url = urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if path.startswith("/api/"):
                if method == "POST" and not self._authorized():
                    return self._json(401, {"error": {"code": "unauthorized",
                                                       "message": "Нужен заголовок X-API-Key"}})
                return self._api(method, path, query)
            if method in ("GET", "HEAD"):
                return self._static(path)
            self._json(405, {"error": {"code": "method_not_allowed", "message": "Метод не поддерживается"}})
        except AppError as e:
            self._error(e)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:  # не отдаём внутренности наружу
            if os.environ.get("STOCKWATCH_LOG"):
                import traceback
                traceback.print_exc()
            self._json(500, {"error": {"code": "internal_error", "message": "Внутренняя ошибка сервера"}})

    def _api(self, method, path, q):
        s = self.app.stock
        sim = self.app.sim
        get = {
            "/api/health": lambda: {"status": "ok", "now": s.clock.now(), "subscribers": self.app.hub.count},
            "/api/products": s.list_products,
            "/api/dishes": s.list_dishes,
            "/api/dashboard": s.dashboard,
            "/api/stock": lambda: s.dashboard()["stock"],
            "/api/batches": lambda: s.batches(self._int(q, "product_id")),
            "/api/expiring": lambda: s.batches(only_expiring=True),
            "/api/stoplist": lambda: {"stoplist": s.dashboard()["stoplist"], "forecast": s.dashboard()["forecast"]},
            "/api/hot-offers": lambda: s.dashboard()["hot_offers"],
            "/api/supply-suggestions": lambda: s.dashboard()["supply"],
            "/api/analytics": lambda: s.analytics(self._int(q, "days", 7, 1, 365)),
            "/api/deliveries": lambda: s.list_deliveries(self._int(q, "limit", 20, 1, 200)),
            "/api/orders": lambda: s.list_orders(self._int(q, "limit", 20, 1, 200)),
            "/api/generator": sim.status,
        }
        if method == "GET" and path == "/api/events":
            return self._sse()
        if method == "GET" and path in get:
            return self._json(200, get[path]())
        if method == "POST":
            body = self._body()
            if path == "/api/products":
                return self._json(201, s.create_product(body))
            if path == "/api/dishes":
                return self._json(201, s.create_dish(body))
            if path == "/api/deliveries":
                return self._json(201, s.receive_delivery(body))
            if path == "/api/orders":
                return self._json(201, s.create_order(body))
            if path == "/api/time/advance":
                return self._json(200, s.advance_time(body.get("hours")))
            if path == "/api/time/reset":
                return self._json(200, s.reset_time())
            if path == "/api/demo/reset":
                sim.stop()
                s.wipe()
                seed_demo(s)
                s._notify("reset")
                return self._json(200, {"status": "ok", "now": s.clock.now()})
            if path == "/api/generator/start":
                return self._json(200, sim.start(int(body.get("time_scale", 0) or 0)))
            if path == "/api/generator/stop":
                return self._json(200, sim.stop())
        raise NotFound("Неизвестный метод API")

    @staticmethod
    def _int(q, name, default=None, lo=None, hi=None):
        if name not in q:
            return default
        try:
            v = int(q[name])
        except ValueError:
            raise ValidationError(f"{name}: ожидается целое число")
        if lo is not None and v < lo or hi is not None and v > hi:
            raise ValidationError(f"{name}: допустимо от {lo} до {hi}")
        return v

    # ------------------------------------------------------------ статика
    def _static(self, path):
        name = "index.html" if path == "/" else os.path.basename(path)
        full = os.path.realpath(os.path.join(WEB_DIR, name))
        if not full.startswith(os.path.realpath(WEB_DIR) + os.sep) or not os.path.isfile(full):
            raise NotFound("Файл не найден")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            body = f.read()
        self._send(200, body, ctype, {"Cache-Control": "no-cache"})

    # ------------------------------------------------------------ SSE
    def _sse(self):
        hub = self.app.hub
        q = hub.subscribe()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"retry: 2000\n\nevent: hello\ndata: {}\n\n")
            self.wfile.flush()
            while not self.app._stop.is_set():
                try:
                    kind, info = q.get(timeout=15)
                    # склеиваем пачку одинаковых уведомлений в одно
                    while True:
                        try:
                            kind, info = q.get_nowait()
                        except queue.Empty:
                            break
                    payload = f"event: {kind}\ndata: {json.dumps(info, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    payload = ": ping\n\n"
                self.wfile.write(payload.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            hub.unsubscribe(q)


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(app: App, host="127.0.0.1", port=8080) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    return QuietServer((host, port), handler)
