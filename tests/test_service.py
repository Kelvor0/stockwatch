import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stockwatch.insights import HOUR  # noqa: E402
from stockwatch.service import (Conflict, ShortageError, SimClock, Stock,  # noqa: E402
                                ValidationError)


class FakeClock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t
        self.offset = 0.0

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds

    def reset(self):
        pass


def make():
    clock = FakeClock()
    s = Stock(":memory:", clock=clock)
    flour = s.create_product({"name": "Мука", "unit": "г", "pack_size": 100})["id"]
    cheese = s.create_product({"name": "Сыр", "unit": "г", "default_shelf_life_hours": 48})["id"]
    pizza = s.create_dish({"name": "Пицца", "price": 400,
                           "ingredients": [{"product_id": flour, "quantity": 100},
                                           {"product_id": cheese, "quantity": 50}]})["id"]
    bread = s.create_dish({"name": "Хлеб", "price": 50,
                           "ingredients": [{"product_id": flour, "quantity": 30}]})["id"]
    return s, clock, flour, cheese, pizza, bread


def stop_names(s):
    return {x["name"] for x in s.dashboard()["stoplist"]}


class DeliveryTests(unittest.TestCase):
    def test_delivery_registers_batches_with_expiry(self):
        s, clock, flour, cheese, *_ = make()
        d = s.receive_delivery({"number": "A-1", "items": [
            {"product_id": flour, "quantity": 500, "shelf_life_hours": 10},
            {"product_id": flour, "quantity": 300, "shelf_life_days": 2}]})
        self.assertEqual(d["number"], "A-1")
        self.assertEqual(len(d["items"]), 2)
        batches = s.batches(flour)
        self.assertEqual([round(b["seconds_left"] / HOUR) for b in batches], [10, 48])
        self.assertEqual(sum(b["quantity"] for b in batches), 800)

    def test_default_shelf_life_and_auto_number(self):
        s, clock, flour, cheese, *_ = make()
        d = s.receive_delivery({"items": [{"product_id": cheese, "quantity": 10}]})
        self.assertTrue(d["number"].startswith("SUP-"))
        self.assertAlmostEqual(s.batches(cheese)[0]["seconds_left"] / HOUR, 48, places=1)

    def test_duplicate_number_rejected(self):
        s, clock, flour, *_ = make()
        s.receive_delivery({"number": "X", "items": [{"product_id": flour, "quantity": 1}]})
        with self.assertRaises(Conflict):
            s.receive_delivery({"number": "X", "items": [{"product_id": flour, "quantity": 1}]})
        self.assertEqual(s.dashboard()["stock"][0]["total"] + s.dashboard()["stock"][1]["total"], 1)

    def test_validation(self):
        s, clock, flour, *_ = make()
        for bad in ({"items": []}, {"items": [{"product_id": flour, "quantity": -1}]},
                    {"items": [{"product_id": flour, "quantity": "abc"}]},
                    {"items": [{"product_id": 999, "quantity": 1}]},
                    {"items": [{"product_id": flour, "quantity": float("inf")}]},
                    {"items": [{"product_id": flour, "quantity": 1, "shelf_life_hours": 0}]}):
            with self.assertRaises(ValidationError, msg=str(bad)):
                s.receive_delivery(bad)

    def test_already_expired_delivery_rejected_and_rolled_back(self):
        s, clock, flour, *_ = make()
        with self.assertRaises(ValidationError):
            s.receive_delivery({"created_at": clock.t - 10 * HOUR, "items": [
                {"product_id": flour, "quantity": 5, "shelf_life_hours": 100},
                {"product_id": flour, "quantity": 5, "shelf_life_hours": 1}]})
        self.assertEqual(s.list_deliveries(), [])
        self.assertEqual(s.batches(), [])


class OrderTests(unittest.TestCase):
    def test_fefo_takes_earliest_batch_first(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 100, "shelf_life_hours": 100},
                                      {"product_id": cheese, "quantity": 500}]})
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 100, "shelf_life_hours": 5}]})
        order = s.create_order({"items": [{"dish_id": bread, "quantity": 2}]})  # 60 г муки
        flour_alloc = [a for a in order["allocations"] if a["product_id"] == flour]
        self.assertEqual(len(flour_alloc), 1)
        early = [b for b in s.batches(flour) if b["seconds_left"] < 6 * HOUR][0]
        late = [b for b in s.batches(flour) if b["seconds_left"] > 6 * HOUR][0]
        self.assertEqual(early["quantity"], 40)   # списано из партии с ранним сроком
        self.assertEqual(late["quantity"], 100)

    def test_order_spans_multiple_batches(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 60, "shelf_life_hours": 5},
                                      {"product_id": flour, "quantity": 60, "shelf_life_hours": 50},
                                      {"product_id": cheese, "quantity": 500}]})
        s.create_order({"items": [{"dish_id": pizza, "quantity": 1}]})   # 100 г муки
        left = sorted(b["quantity"] for b in s.batches(flour))
        self.assertEqual(left, [20])  # первая партия опустошена, вторая — частично

    def test_insufficient_stock_rejects_and_changes_nothing(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 150},
                                      {"product_id": cheese, "quantity": 60}]})
        with self.assertRaises(ShortageError) as cm:
            s.create_order({"items": [{"dish_id": pizza, "quantity": 2}]})  # 200 муки, 100 сыра
        names = {m["name"]: m for m in cm.exception.extra["missing"]}
        self.assertEqual(names["Мука"]["missing"], 50)
        self.assertEqual(names["Сыр"]["missing"], 40)
        self.assertEqual({p["name"]: p["total"] for p in s.dashboard()["stock"]}, {"Мука": 150, "Сыр": 60})
        self.assertEqual(s.list_orders(), [])
        self.assertEqual(s.analytics()["orders_rejected"], 1)

    def test_aggregate_check_across_dishes_in_one_order(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 120},
                                      {"product_id": cheese, "quantity": 500}]})
        # по отдельности хватает (100 и 30), вместе — нет (130 > 120)
        with self.assertRaises(ShortageError):
            s.create_order({"items": [{"dish_id": pizza, "quantity": 1}, {"dish_id": bread, "quantity": 1}]})

    def test_stoplist_appears_and_disappears(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 100},
                                      {"product_id": cheese, "quantity": 500}]})
        self.assertEqual(stop_names(s), set())
        s.create_order({"items": [{"dish_id": bread, "quantity": 1}]})   # осталось 70 муки
        self.assertEqual(stop_names(s), {"Пицца"})                       # пицце нужно 100
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 100}]})
        self.assertEqual(stop_names(s), set())
        kinds = [e["kind"] for e in s.dashboard()["events"]]
        self.assertIn("stoplist", kinds)
        self.assertIn("stoplist_off", kinds)

    def test_invalid_orders(self):
        s, clock, flour, cheese, pizza, bread = make()
        for bad in ({"items": []}, {"items": [{"dish_id": pizza, "quantity": 0}]},
                    {"items": [{"dish_id": pizza, "quantity": 1.5}]},
                    {"items": [{"dish_id": pizza, "quantity": 1000}]}):
            with self.assertRaises(ValidationError, msg=str(bad)):
                s.create_order(bad)


class ExpiryTests(unittest.TestCase):
    def test_expired_batch_is_written_off_automatically(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 100, "shelf_life_hours": 5},
                                      {"product_id": flour, "quantity": 100, "shelf_life_hours": 50},
                                      {"product_id": cheese, "quantity": 500}]})
        s.advance_time(6)
        self.assertEqual(s.sweep_expired() + 0, 0)  # уже списано при advance_time
        flour_total = [p for p in s.dashboard()["stock"] if p["id"] == flour][0]["total"]
        self.assertEqual(flour_total, 100)
        a = s.analytics()
        self.assertEqual(a["expired"][0]["name"], "Мука")
        self.assertEqual(a["expired"][0]["quantity"], 100)

    def test_expired_stock_not_used_by_orders(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 100, "shelf_life_hours": 1},
                                      {"product_id": cheese, "quantity": 500}]})
        clock.advance(2 * HOUR)  # без sweep: заказ сам должен не увидеть просрочку
        with self.assertRaises(ShortageError):
            s.create_order({"items": [{"dish_id": bread, "quantity": 1}]})

    def test_expiring_signal_and_statuses(self):
        s, clock, flour, cheese, pizza, bread = make()
        s.receive_delivery({"items": [{"product_id": flour, "quantity": 10, "shelf_life_hours": 3},
                                      {"product_id": flour, "quantity": 10, "shelf_life_hours": 30},
                                      {"product_id": flour, "quantity": 10, "shelf_life_hours": 300}]})
        statuses = [b["status"] for b in s.batches(flour)]
        self.assertEqual(statuses, ["critical", "warning", "ok"])
        exp = s.dashboard()["expiring"]
        self.assertEqual([b["status"] for b in exp], ["critical", "warning"])
        self.assertEqual(s.dashboard()["kpi"]["critical_batches"], 1)


class InsightTests(unittest.TestCase):
    def setUp(self):
        s = Stock(":memory:", clock=FakeClock())
        self.s = s
        self.p = {n: s.create_product({"name": n, "unit": "г", "min_stock": 0, "pack_size": 100})["id"]
                  for n in ("Рыба", "Рис", "Сыр", "Тесто")}
        mk = lambda name, ing: s.create_dish({"name": name, "price": 1, "ingredients": [
            {"product_id": self.p[k], "quantity": v} for k, v in ing.items()]})
        mk("Рыба с рисом", {"Рыба": 100, "Рис": 100})
        mk("Рис отварной", {"Рис": 100})
        mk("Пицца", {"Тесто": 100, "Сыр": 50})
        s.receive_delivery({"items": [
            {"product_id": self.p["Рыба"], "quantity": 1000, "shelf_life_hours": 4},   # горит
            {"product_id": self.p["Рис"], "quantity": 5000, "shelf_life_hours": 4000},
            {"product_id": self.p["Сыр"], "quantity": 1000, "shelf_life_hours": 200},
            {"product_id": self.p["Тесто"], "quantity": 1000, "shelf_life_hours": 200}]})

    def test_hot_offers_prefer_dish_with_soonest_expiry(self):
        hot = self.s.dashboard()["hot_offers"]
        self.assertEqual(hot[0]["name"], "Рыба с рисом")
        self.assertEqual([h["name"] for h in hot], ["Рыба с рисом"])  # остальные ничем не рискуют
        self.assertIn("Рыба", hot[0]["reasons"][0])
        self.assertGreater(hot[0]["priority"], 40)

    def test_hot_offer_priority_grows_as_deadline_nears(self):
        before = self.s.dashboard()["hot_offers"][0]["priority"]
        self.s.clock.advance(3 * HOUR)
        after = self.s.dashboard()["hot_offers"][0]["priority"]
        self.assertGreater(after, before)

    def test_hot_offers_disappear_when_stock_used_up(self):
        for _ in range(10):
            self.s.create_order({"items": [{"dish_id": [d["id"] for d in self.s.list_dishes()
                                                       if d["name"] == "Рыба с рисом"][0], "quantity": 1}]})
        self.assertEqual(self.s.dashboard()["hot_offers"], [])
        self.assertIn("Рыба с рисом", stop_names(self.s))

    def test_shared_product_priority_is_split(self):
        s = Stock(":memory:", clock=FakeClock())
        a = s.create_product({"name": "A", "unit": "г"})["id"]
        b = s.create_product({"name": "B", "unit": "г"})["id"]
        for name, pid in (("d1", a), ("d2", a), ("d3", b)):
            s.create_dish({"name": name, "ingredients": [{"product_id": pid, "quantity": 10}]})
        s.receive_delivery({"items": [{"product_id": a, "quantity": 100, "shelf_life_hours": 10},
                                      {"product_id": b, "quantity": 100, "shelf_life_hours": 10}]})
        prio = {h["name"]: h["priority"] for h in s.dashboard()["hot_offers"]}
        self.assertGreater(prio["d3"], prio["d1"])  # d3 — единственный выход для B
        self.assertEqual(prio["d1"], prio["d2"])

    def test_forecast_and_supply_after_sales(self):
        s, p = self.s, self.p
        dish = [d["id"] for d in s.list_dishes() if d["name"] == "Пицца"][0]
        for _ in range(4):
            s.create_order({"items": [{"dish_id": dish, "quantity": 1}]})
            s.clock.advance(0.25 * HOUR)
        d = s.dashboard()
        pizza_fc = [f for f in d["forecast"] if f["name"] == "Пицца"]
        self.assertTrue(pizza_fc, "должен быть прогноз стоп-листа для пиццы")
        self.assertEqual(pizza_fc[0]["cause"], "consumption")
        sup = {x["name"]: x for x in d["supply"]}
        self.assertIn("Тесто", sup)
        self.assertEqual(sup["Тесто"]["suggested_qty"] % 100, 0)  # кратно упаковке
        # рыба скоро протухнет, но спроса и минимального остатка нет — докупать её не нужно
        self.assertNotIn("Рыба", sup)

    def test_supply_marks_blocking_products_critical(self):
        s = self.s
        dish = [d["id"] for d in s.list_dishes() if d["name"] == "Рис отварной"][0]
        for _ in range(50):
            s.create_order({"items": [{"dish_id": dish, "quantity": 1}]})
        self.assertIn("Рис отварной", stop_names(s))
        sup = [x for x in s.dashboard()["supply"] if x["name"] == "Рис"][0]
        self.assertEqual(sup["priority"], "critical")
        self.assertTrue(any("стоп-лист" in r for r in sup["reasons"]))


class RealClockTests(unittest.TestCase):
    def test_sim_clock_advance(self):
        s = Stock(":memory:", clock=SimClock())
        t0 = s.clock.now()
        s.advance_time(2)
        self.assertGreaterEqual(s.clock.now() - t0, 2 * HOUR)
        s.reset_time()
        self.assertLess(s.clock.now() - t0, 5)


if __name__ == "__main__":
    unittest.main()
