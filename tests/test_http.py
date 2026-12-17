import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stockwatch.http_app import App, make_server  # noqa: E402
from stockwatch.seed import seed_demo  # noqa: E402
from stockwatch.service import Stock  # noqa: E402


class HttpTests(unittest.TestCase):
    token = None

    @classmethod
    def setUpClass(cls):
        cls.stock = Stock(":memory:")
        seed_demo(cls.stock)
        cls.app = App(cls.stock, token=cls.token)
        cls.server = make_server(cls.app, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.app.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode() or "null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "null")


class ApiTests(HttpTests):
    def test_dashboard_has_all_sections(self):
        st, d = self.call("GET", "/api/dashboard")
        self.assertEqual(st, 200)
        for key in ("kpi", "stock", "menu", "stoplist", "forecast", "hot_offers", "expiring",
                    "supply", "analytics", "events", "now"):
            self.assertIn(key, d)
        self.assertTrue(d["hot_offers"], "в демо-данных должны быть горячие предложения")
        self.assertTrue(d["expiring"], "в демо-данных должны быть истекающие партии")

    def test_order_and_rejection_flow(self):
        _, menu = self.call("GET", "/api/dishes")
        dish = menu[0]["id"]
        st, order = self.call("POST", "/api/orders", {"items": [{"dish_id": dish, "quantity": 1}]})
        self.assertEqual(st, 201)
        self.assertTrue(order["allocations"])
        st, err = self.call("POST", "/api/orders", {"items": [{"dish_id": dish, "quantity": 100}]})
        self.assertEqual(st, 409)
        self.assertEqual(err["error"]["code"], "insufficient_stock")
        self.assertTrue(err["error"]["missing"])

    def test_delivery_roundtrip(self):
        _, prods = self.call("GET", "/api/products")
        pid = prods[0]["id"]
        st, d = self.call("POST", "/api/deliveries",
                          {"number": "HTTP-1", "items": [{"product_id": pid, "quantity": 10, "shelf_life_days": 1}]})
        self.assertEqual(st, 201)
        self.assertEqual(d["number"], "HTTP-1")
        st, _ = self.call("POST", "/api/deliveries", {"number": "HTTP-1", "items": [{"product_id": pid, "quantity": 1}]})
        self.assertEqual(st, 409)

    def test_bad_requests(self):
        self.assertEqual(self.call("POST", "/api/orders", {"items": "x"})[0], 400)
        self.assertEqual(self.call("GET", "/api/nope")[0], 404)
        self.assertEqual(self.call("GET", "/api/analytics?days=abc")[0], 400)
        self.assertEqual(self.call("POST", "/api/time/advance", {"hours": -5})[0], 400)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/orders", data=b"{bad", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 400)

    def test_static_and_path_traversal(self):
        for path in ("/", "/app.js", "/style.css"):
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
                self.assertEqual(r.status, 200)
        for bad in ("/../run.py", "/..%2Frun.py", "/static/../../run.py"):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}{bad}", timeout=5)
                self.fail("traversal succeeded: " + bad)
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 404)

    def test_sse_receives_change_event(self):
        r = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/events", timeout=5)
        self.assertIn(b"hello", r.readline() + r.readline() + r.readline())
        _, menu = self.call("GET", "/api/dishes")
        threading.Timer(0.2, lambda: self.call("POST", "/api/orders",
                                               {"items": [{"dish_id": menu[-1]["id"], "quantity": 1}]})).start()
        buf = b""
        deadline = time.time() + 4
        while time.time() < deadline and b"event: changed" not in buf:
            buf += r.readline()
        r.close()
        self.assertIn(b"event: changed", buf)

    def test_demo_reset_restores_expired_stock(self):
        self.call("POST", "/api/time/advance", {"hours": 24 * 30})
        _, d = self.call("GET", "/api/dashboard")
        self.assertGreater(d["kpi"]["stoplist"], 0)          # всё протухло
        st, _ = self.call("POST", "/api/demo/reset", {})
        self.assertEqual(st, 200)
        _, d = self.call("GET", "/api/dashboard")
        self.assertEqual(d["kpi"]["stoplist"], 0)
        self.assertGreater(d["kpi"]["positions"], 10)
        self.assertEqual(d["analytics"]["orders_accepted"], 0)

    def test_generator_start_stop(self):
        st, s = self.call("POST", "/api/generator/start", {"time_scale": 120})
        self.assertEqual(st, 200)
        self.assertTrue(s["running"])
        time.sleep(1.5)
        st, s = self.call("POST", "/api/generator/stop", {})
        self.assertFalse(s["running"])
        self.assertGreater(s["stats"]["orders"] + s["stats"]["rejected"] + s["stats"]["deliveries"], 0)
        self.assertEqual(self.call("POST", "/api/generator/start", {"time_scale": 7})[0], 400)
        self.call("POST", "/api/time/reset", {})


class AuthTests(HttpTests):
    token = "secret"

    def test_write_requires_token_read_does_not(self):
        self.assertEqual(self.call("GET", "/api/dashboard")[0], 200)
        _, menu = self.call("GET", "/api/dishes")
        body = {"items": [{"dish_id": menu[0]["id"], "quantity": 1}]}
        self.assertEqual(self.call("POST", "/api/orders", body)[0], 401)
        self.assertEqual(self.call("POST", "/api/orders", body, {"X-API-Key": "wrong"})[0], 401)
        self.assertEqual(self.call("POST", "/api/orders", body, {"X-API-Key": "secret"})[0], 201)


if __name__ == "__main__":
    unittest.main()
