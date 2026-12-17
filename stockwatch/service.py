"""Бизнес-логика склада: поставки, партии, заказы, списания, мониторинг."""
from __future__ import annotations

import datetime as dt
import math
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

from . import insights
from .insights import HOUR, EPS
from .schema import SCHEMA


# ---------------------------------------------------------------- ошибки
class AppError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra


class ValidationError(AppError):
    status = 400
    code = "validation_error"


class NotFound(AppError):
    status = 404
    code = "not_found"


class Conflict(AppError):
    status = 409
    code = "conflict"


class ShortageError(Conflict):
    code = "insufficient_stock"


# ---------------------------------------------------------------- часы
class SimClock:
    """Часы приложения. Смещение позволяет «перематывать» время для демонстрации."""

    def __init__(self, time_fn=time.time):
        self._time_fn = time_fn
        self.offset = 0.0

    def now(self) -> float:
        return self._time_fn() + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds

    def reset(self) -> None:
        self.offset = 0.0


# ---------------------------------------------------------------- валидация
def _num(value, name, *, minimum=0.0, maximum=1e9, integer=False, allow_zero=False):
    if isinstance(value, bool) or value is None:
        raise ValidationError(f"{name}: ожидается число")
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name}: ожидается число")
    if not math.isfinite(x):
        raise ValidationError(f"{name}: некорректное число")
    if integer and x != int(x):
        raise ValidationError(f"{name}: ожидается целое число")
    if x < minimum or (x == minimum and not allow_zero and minimum == 0.0):
        raise ValidationError(f"{name}: значение должно быть больше {minimum:g}" if minimum == 0.0
                              else f"{name}: значение не меньше {minimum:g}")
    if x > maximum:
        raise ValidationError(f"{name}: слишком большое значение")
    return int(x) if integer else x


def _text(value, name, *, maxlen=120, required=True):
    if value is None or value == "":
        if required:
            raise ValidationError(f"{name}: обязательное поле")
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{name}: ожидается строка")
    v = value.strip()
    if required and not v:
        raise ValidationError(f"{name}: обязательное поле")
    if len(v) > maxlen:
        raise ValidationError(f"{name}: не длиннее {maxlen} символов")
    return v


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_time(value, name) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValidationError(f"{name}: ожидается дата ISO 8601")
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    raise ValidationError(f"{name}: ожидается дата ISO 8601 или Unix-время")


# ---------------------------------------------------------------- сервис
class Stock:
    def __init__(self, path: str = ":memory:", clock=None):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.clock = clock or SimClock()
        self.clock_speed = 1.0          # для интерфейса: сколько секунд модели в секунду реального времени
        self.on_change = lambda kind, **info: None
        row = self.conn.execute("SELECT value FROM meta WHERE key='clock_offset'").fetchone()
        if row and hasattr(self.clock, "offset"):
            self.clock.offset = float(row["value"])

    # ------------------------------------------------------------ инфраструктура
    @contextmanager
    def _tx(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def _notify(self, kind: str, **info):
        try:
            self.on_change(kind, **info)
        except Exception:  # подписчики не должны ломать бизнес-логику
            pass

    def _event(self, c, now, kind, message):
        c.execute("INSERT INTO events(created_at, kind, message) VALUES(?,?,?)", (now, kind, message))
        c.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 500")

    def _snapshot(self, c, now):
        products = {}
        for r in c.execute("SELECT * FROM products"):
            products[r["id"]] = dict(r, batches=[])
        for b in c.execute(
                "SELECT b.*, d.number AS delivery_number FROM batches b "
                "JOIN deliveries d ON d.id=b.delivery_id "
                "WHERE b.quantity > 0 ORDER BY b.expires_at, b.id"):
            products[b["product_id"]]["batches"].append(dict(b))
        dishes = {}
        for d in c.execute("SELECT * FROM dishes WHERE active=1"):
            dishes[d["id"]] = dict(d, ingredients=[])
        for r in c.execute("SELECT di.* FROM dish_ingredients di "
                           "JOIN dishes d ON d.id=di.dish_id WHERE d.active=1"):
            dishes[r["dish_id"]]["ingredients"].append((r["product_id"], r["quantity"]))
        return products, dishes

    def _stop_names(self, c, now) -> dict[int, str]:
        products, dishes = self._snapshot(c, now)
        return {s["dish_id"]: s["name"] for s in insights.stoplist(dishes, products, now)}

    def _log_stop_diff(self, c, now, before: dict[int, str]):
        after = self._stop_names(c, now)
        for did, name in after.items():
            if did not in before:
                self._event(c, now, "stoplist", f"«{name}» ушло в стоп-лист")
        for did, name in before.items():
            if did not in after:
                self._event(c, now, "stoplist_off", f"«{name}» снова доступно")

    def _rates(self, c, now) -> dict[int, float]:
        """Средний расход продукта в час по заказам за последние ≤24 ч."""
        first = c.execute("SELECT MIN(created_at) AS t FROM writeoffs WHERE reason='order'").fetchone()["t"]
        if first is None:
            return {}
        window_h = min(24.0, max(1.0, (now - first) / HOUR))
        since = now - window_h * HOUR
        rates = {}
        for r in c.execute("SELECT product_id, SUM(quantity) AS q FROM writeoffs "
                           "WHERE reason='order' AND created_at>? AND created_at<=? GROUP BY product_id",
                           (since, now)):
            rates[r["product_id"]] = r["q"] / window_h
        return rates

    # ------------------------------------------------------------ справочники
    def list_products(self):
        with self.lock:
            return [dict(r) for r in self.conn.execute("SELECT * FROM products ORDER BY name")]

    def create_product(self, data: dict) -> dict:
        name = _text(data.get("name"), "name")
        unit = _text(data.get("unit"), "unit", maxlen=16)
        shelf = _num(data.get("default_shelf_life_hours", 72), "default_shelf_life_hours", maximum=1e6)
        min_stock = _num(data.get("min_stock", 0), "min_stock", allow_zero=True)
        pack = _num(data.get("pack_size", 1), "pack_size")
        with self._tx() as c:
            try:
                cur = c.execute("INSERT INTO products(name, unit, default_shelf_life_hours, min_stock, pack_size) "
                                "VALUES(?,?,?,?,?)", (name, unit, shelf, min_stock, pack))
            except sqlite3.IntegrityError:
                raise Conflict(f"Продукт «{name}» уже существует")
            row = dict(c.execute("SELECT * FROM products WHERE id=?", (cur.lastrowid,)).fetchone())
        self._notify("catalog")
        return row

    def list_dishes(self):
        with self.lock:
            products, dishes = self._snapshot(self.conn, self.clock.now())
            now = self.clock.now()
            out = []
            for d in sorted(dishes.values(), key=lambda x: x["name"]):
                n, _ = insights.portions(d, products, now)
                out.append({
                    "id": d["id"], "name": d["name"], "price": d["price"], "available_portions": n,
                    "ingredients": [{"product_id": pid, "name": products[pid]["name"],
                                     "unit": products[pid]["unit"], "quantity": q}
                                    for pid, q in d["ingredients"]],
                })
            return out

    def create_dish(self, data: dict) -> dict:
        name = _text(data.get("name"), "name")
        price = _num(data.get("price", 0), "price", allow_zero=True, maximum=1e7)
        ings = data.get("ingredients")
        if not isinstance(ings, list) or not (1 <= len(ings) <= 50):
            raise ValidationError("ingredients: нужен список из 1–50 позиций")
        parsed = {}
        for i, it in enumerate(ings):
            if not isinstance(it, dict):
                raise ValidationError(f"ingredients[{i}]: ожидается объект")
            pid = _num(it.get("product_id"), f"ingredients[{i}].product_id", integer=True)
            parsed[pid] = _num(it.get("quantity"), f"ingredients[{i}].quantity")
        with self._tx() as c:
            for pid in parsed:
                if not c.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
                    raise ValidationError(f"Продукт {pid} не найден")
            try:
                cur = c.execute("INSERT INTO dishes(name, price) VALUES(?,?)", (name, price))
            except sqlite3.IntegrityError:
                raise Conflict(f"Блюдо «{name}» уже существует")
            for pid, q in parsed.items():
                c.execute("INSERT INTO dish_ingredients(dish_id, product_id, quantity) VALUES(?,?,?)",
                          (cur.lastrowid, pid, q))
            did = cur.lastrowid
        self._notify("catalog")
        return {"id": did, "name": name, "price": price}

    # ------------------------------------------------------------ поставки
    def _resolve_product(self, c, item, idx):
        if item.get("product_id") is not None:
            pid = _num(item["product_id"], f"items[{idx}].product_id", integer=True)
            row = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        elif item.get("name"):
            row = c.execute("SELECT * FROM products WHERE name=?",
                            (_text(item["name"], f"items[{idx}].name"),)).fetchone()
        else:
            raise ValidationError(f"items[{idx}]: укажите product_id или name")
        if not row:
            raise ValidationError(f"items[{idx}]: продукт не найден")
        return row

    def receive_delivery(self, data: dict) -> dict:
        items = data.get("items")
        if not isinstance(items, list) or not (1 <= len(items) <= 200):
            raise ValidationError("items: нужен список из 1–200 позиций")
        number = _text(data.get("number"), "number", maxlen=40, required=False)
        with self._tx() as c:
            now = self.clock.now()
            created = now
            if data.get("created_at") is not None:
                created = _parse_time(data["created_at"], "created_at")
                if created > now + 60:
                    raise ValidationError("created_at: дата поставки в будущем")
            if number:
                ex = c.execute("SELECT id FROM deliveries WHERE number=?", (number,)).fetchone()
                if ex:
                    raise Conflict(f"Поставка с номером {number} уже зарегистрирована", delivery_id=ex["id"])
            else:
                n = c.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"] + 1
                while c.execute("SELECT 1 FROM deliveries WHERE number=?", (f"SUP-{n:04d}",)).fetchone():
                    n += 1
                number = f"SUP-{n:04d}"
            before = self._stop_names(c, now)
            delivery_id = str(uuid.uuid4())
            c.execute("INSERT INTO deliveries(id, number, created_at) VALUES(?,?,?)",
                      (delivery_id, number, created))
            out_items = []
            for idx, it in enumerate(items):
                if not isinstance(it, dict):
                    raise ValidationError(f"items[{idx}]: ожидается объект")
                p = self._resolve_product(c, it, idx)
                qty = _num(it.get("quantity"), f"items[{idx}].quantity")
                if it.get("shelf_life_hours") is not None:
                    shelf = _num(it["shelf_life_hours"], f"items[{idx}].shelf_life_hours", maximum=1e6)
                elif it.get("shelf_life_days") is not None:
                    shelf = _num(it["shelf_life_days"], f"items[{idx}].shelf_life_days", maximum=1e5) * 24
                else:
                    shelf = p["default_shelf_life_hours"]
                expires = created + shelf * HOUR
                if expires <= now:
                    raise ValidationError(f"items[{idx}]: срок годности уже истёк")
                cur = c.execute(
                    "INSERT INTO batches(delivery_id, product_id, quantity_initial, quantity, "
                    "shelf_life_hours, received_at, expires_at) VALUES(?,?,?,?,?,?,?)",
                    (delivery_id, p["id"], qty, qty, shelf, created, expires))
                out_items.append({"batch_id": cur.lastrowid, "product_id": p["id"], "name": p["name"],
                                  "unit": p["unit"], "quantity": qty, "shelf_life_hours": shelf,
                                  "expires_at": iso(expires)})
            self._event(c, now, "delivery",
                        f"Поставка {number}: " + ", ".join(
                            f"{i['name']} {insights.fmt_qty(i['quantity'])} {i['unit']}" for i in out_items[:4])
                        + (f" и ещё {len(out_items) - 4}" if len(out_items) > 4 else ""))
            self._log_stop_diff(c, now, before)
        self._notify("delivery", number=number)
        return {"id": delivery_id, "number": number, "created_at": iso(created), "items": out_items}

    def list_deliveries(self, limit=20):
        with self.lock:
            res = []
            for d in self.conn.execute("SELECT * FROM deliveries ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                       (limit,)):
                items = [dict(r) for r in self.conn.execute(
                    "SELECT b.id AS batch_id, b.product_id, p.name, p.unit, b.quantity_initial AS quantity, "
                    "b.quantity AS remaining, b.expires_at FROM batches b JOIN products p ON p.id=b.product_id "
                    "WHERE b.delivery_id=?", (d["id"],))]
                for i in items:
                    i["expires_at"] = iso(i["expires_at"])
                res.append({"id": d["id"], "number": d["number"], "created_at": iso(d["created_at"]),
                            "items": items})
            return res

    # ------------------------------------------------------------ заказы
    def create_order(self, data: dict) -> dict:
        items = data.get("items")
        if not isinstance(items, list) or not (1 <= len(items) <= 50):
            raise ValidationError("items: нужен список из 1–50 блюд")
        wanted: dict[int, int] = {}
        for i, it in enumerate(items):
            if not isinstance(it, dict):
                raise ValidationError(f"items[{i}]: ожидается объект")
            did = _num(it.get("dish_id"), f"items[{i}].dish_id", integer=True)
            q = _num(it.get("quantity", 1), f"items[{i}].quantity", integer=True, maximum=100)
            wanted[did] = wanted.get(did, 0) + q

        err = None
        result = None
        with self._tx() as c:
            now = self.clock.now()
            self._sweep(c, now)
            products, dishes = self._snapshot(c, now)
            for did in wanted:
                if did not in dishes:
                    raise NotFound(f"Блюдо {did} не найдено или снято с меню")
            before = {s["dish_id"]: s["name"] for s in insights.stoplist(dishes, products, now)}

            need: dict[int, float] = {}
            users: dict[int, set] = {}
            for did, qty in wanted.items():
                for pid, q in dishes[did]["ingredients"]:
                    need[pid] = need.get(pid, 0.0) + q * qty
                    users.setdefault(pid, set()).add(dishes[did]["name"])
            missing = []
            for pid, n in need.items():
                have = insights.stock_of(products[pid], now)
                if have + EPS < n:
                    p = products[pid]
                    missing.append({"product_id": pid, "name": p["name"], "unit": p["unit"],
                                    "need": round(n, 6), "have": round(have, 6),
                                    "missing": round(n - have, 6), "dishes": sorted(users[pid])})
            if missing:
                rid = str(uuid.uuid4())
                for m in missing:
                    c.execute("INSERT INTO shortages(rejection_id, product_id, missing, created_at) VALUES(?,?,?,?)",
                              (rid, m["product_id"], m["missing"], now))
                self._event(c, now, "rejected", "Отказ в заказе: не хватает " + ", ".join(
                    f"{m['name']} ({insights.fmt_qty(m['missing'])} {m['unit']})" for m in missing[:3]))
                err = ShortageError("Недостаточно ингредиентов для заказа", missing=missing)
            else:
                order_id = str(uuid.uuid4())
                total = sum(dishes[d]["price"] * q for d, q in wanted.items())
                c.execute("INSERT INTO orders(id, created_at, total) VALUES(?,?,?)", (order_id, now, total))
                for did, q in wanted.items():
                    c.execute("INSERT INTO order_items(order_id, dish_id, quantity) VALUES(?,?,?)",
                              (order_id, did, q))
                allocations = []
                for pid, n in need.items():
                    left = n
                    rows = c.execute("SELECT id, quantity, expires_at FROM batches "
                                     "WHERE product_id=? AND quantity>0 AND expires_at>? "
                                     "ORDER BY expires_at, id", (pid, now)).fetchall()
                    for b in rows:  # FEFO: первым уходит то, что раньше испортится
                        if left <= EPS:
                            break
                        take = min(b["quantity"], left)
                        new_q = round(b["quantity"] - take, 6)
                        if new_q < 1e-6:
                            new_q = 0.0
                        c.execute("UPDATE batches SET quantity=? WHERE id=?", (new_q, b["id"]))
                        c.execute("INSERT INTO writeoffs(batch_id, product_id, quantity, reason, order_id, created_at) "
                                  "VALUES(?,?,?,?,?,?)", (b["id"], pid, take, "order", order_id, now))
                        allocations.append({"product_id": pid, "name": products[pid]["name"],
                                            "unit": products[pid]["unit"], "batch_id": b["id"],
                                            "quantity": round(take, 6), "expires_at": iso(b["expires_at"])})
                        left -= take
                self._event(c, now, "order", "Заказ: " + ", ".join(
                    f"{dishes[d]['name']} ×{q}" for d, q in wanted.items()))
                self._log_stop_diff(c, now, before)
                result = {"id": order_id, "created_at": iso(now), "total": total,
                          "items": [{"dish_id": d, "name": dishes[d]["name"], "quantity": q}
                                    for d, q in wanted.items()],
                          "allocations": allocations}
        if err:
            self._notify("rejected")
            raise err
        self._notify("order")
        return result

    def list_orders(self, limit=20):
        with self.lock:
            res = []
            for o in self.conn.execute("SELECT * FROM orders ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)):
                items = [dict(r) for r in self.conn.execute(
                    "SELECT oi.dish_id, d.name, oi.quantity FROM order_items oi "
                    "JOIN dishes d ON d.id=oi.dish_id WHERE oi.order_id=?", (o["id"],))]
                res.append({"id": o["id"], "created_at": iso(o["created_at"]), "total": o["total"], "items": items})
            return res

    # ------------------------------------------------------------ сроки годности
    def _sweep(self, c, now) -> int:
        rows = c.execute("SELECT b.id, b.product_id, b.quantity, b.expires_at, p.name, p.unit FROM batches b "
                         "JOIN products p ON p.id=b.product_id "
                         "WHERE b.quantity>0 AND b.expires_at<=?", (now,)).fetchall()
        if not rows:
            return 0
        # Стоп-лист «как был» — на момент прямо перед протуханием самой ранней партии
        before = self._stop_names(c, min(b["expires_at"] for b in rows) - 0.001)
        for b in rows:
            c.execute("INSERT INTO writeoffs(batch_id, product_id, quantity, reason, created_at) "
                      "VALUES(?,?,?,?,?)", (b["id"], b["product_id"], b["quantity"], "expired", now))
            c.execute("UPDATE batches SET quantity=0 WHERE id=?", (b["id"],))
            self._event(c, now, "expired",
                        f"Списано по сроку: {b['name']} {insights.fmt_qty(b['quantity'])} {b['unit']} "
                        f"(партия №{b['id']})")
        self._log_stop_diff(c, now, before)
        return len(rows)

    def sweep_expired(self) -> int:
        """Автоматически списывает просроченные партии. Возвращает число списанных партий."""
        with self._tx() as c:
            n = self._sweep(c, self.clock.now())
        if n:
            self._notify("expired", count=n)
        return n

    # ------------------------------------------------------------ чтение / мониторинг
    def _batch_view(self, b, product, now):
        left = b["expires_at"] - now
        total = max(b["expires_at"] - b["received_at"], 1.0)
        return {
            "id": b["id"], "delivery_id": b["delivery_id"], "delivery_number": b.get("delivery_number"),
            "product_id": product["id"], "product": product["name"], "unit": product["unit"],
            "quantity": round(b["quantity"], 6), "quantity_initial": b["quantity_initial"],
            "received_at": iso(b["received_at"]), "expires_at": iso(b["expires_at"]),
            "expires_ts": b["expires_at"], "seconds_left": round(left, 1),
            "fraction_left": max(0.0, min(1.0, left / total)),
            "status": insights.batch_status(left),
        }

    def batches(self, product_id=None, only_expiring=False):
        self.sweep_expired()
        with self.lock:
            now = self.clock.now()
            products, _ = self._snapshot(self.conn, now)
            out = []
            for p in products.values():
                if product_id is not None and p["id"] != product_id:
                    continue
                for b in p["batches"]:
                    v = self._batch_view(b, p, now)
                    if only_expiring and v["status"] not in ("warning", "critical"):
                        continue
                    out.append(v)
            out.sort(key=lambda v: (v["expires_ts"], v["id"]))
            return out

    def dashboard(self) -> dict:
        self.sweep_expired()
        with self.lock:
            c = self.conn
            now = self.clock.now()
            products, dishes = self._snapshot(c, now)
            rates = self._rates(c, now)
            stop = insights.stoplist(dishes, products, now)
            hot = insights.hot_offers(dishes, products, now)
            forecast = insights.forecast_stoplist(dishes, products, rates, now)
            supply = insights.supply_suggestions(products, dishes, rates, now)

            dishes_by_product: dict[int, list[str]] = {}
            for d in dishes.values():
                if insights.portions(d, products, now)[0] >= 1:
                    for pid, _ in d["ingredients"]:
                        dishes_by_product.setdefault(pid, []).append(d["name"])

            stock, expiring = [], []
            for p in sorted(products.values(), key=lambda x: x["name"]):
                views = [self._batch_view(b, p, now) for b in p["batches"] if b["expires_at"] > now]
                total = sum(v["quantity"] for v in views)
                rate = rates.get(p["id"], 0.0)
                nearest = views[0] if views else None
                stock.append({
                    "id": p["id"], "name": p["name"], "unit": p["unit"], "total": round(total, 6),
                    "min_stock": p["min_stock"], "low": total + EPS < p["min_stock"],
                    "rate_per_hour": round(rate, 4),
                    "hours_cover": round(total / rate, 1) if rate > 0 and total > 0 else None,
                    "status": nearest["status"] if nearest else "empty",
                    "nearest_expires_ts": nearest["expires_ts"] if nearest else None,
                    "batches": views,
                })
                for v in views:
                    if v["status"] in ("warning", "critical"):
                        v = dict(v, dishes=dishes_by_product.get(p["id"], []))
                        expiring.append(v)
            expiring.sort(key=lambda v: (v["expires_ts"], v["id"]))

            menu = []
            for d in sorted(dishes.values(), key=lambda x: x["name"]):
                n, lim = insights.portions(d, products, now)
                menu.append({"id": d["id"], "name": d["name"], "price": d["price"], "available_portions": n,
                             "limiting": products[lim]["name"] if lim in products else None,
                             "ingredients": [{"product_id": pid, "name": products[pid]["name"],
                                              "unit": products[pid]["unit"], "quantity": q}
                                             for pid, q in d["ingredients"]]})

            events = [{"id": r["id"], "at": iso(r["created_at"]), "ts": r["created_at"],
                       "kind": r["kind"], "message": r["message"]}
                      for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 40")]
            day_ago = now - 24 * HOUR
            expired_24h = c.execute("SELECT COUNT(*) AS n FROM writeoffs WHERE reason='expired' AND created_at>?",
                                    (day_ago,)).fetchone()["n"]
            kpi = {
                "positions": sum(1 for s in stock if s["total"] > EPS),
                "active_batches": sum(len(s["batches"]) for s in stock),
                "expiring_batches": len(expiring),
                "critical_batches": sum(1 for v in expiring if v["status"] == "critical"),
                "stoplist": len(stop), "dishes": len(dishes),
                "expired_24h": expired_24h,
                "hot_offers": len(hot),
            }
            return {
                "now": iso(now), "now_ts": now, "clock_speed": self.clock_speed,
                "clock_offset_seconds": getattr(self.clock, "offset", 0.0),
                "kpi": kpi, "stock": stock, "menu": menu, "stoplist": stop,
                "forecast": [dict(f, eta_at=iso(f["eta_at"])) for f in forecast],
                "hot_offers": hot, "expiring": expiring, "supply": supply,
                "analytics": self._analytics(c, now, 7, products, dishes, stop),
                "events": events,
            }

    def analytics(self, days: int = 7) -> dict:
        self.sweep_expired()
        with self.lock:
            now = self.clock.now()
            products, dishes = self._snapshot(self.conn, now)
            stop = insights.stoplist(dishes, products, now)
            return self._analytics(self.conn, now, days, products, dishes, stop)

    def _analytics(self, c, now, days, products, dishes, stop) -> dict:
        since = now - days * 24 * HOUR
        consumed = {r["product_id"]: r["q"] for r in c.execute(
            "SELECT product_id, SUM(quantity) AS q FROM writeoffs WHERE reason='order' AND created_at>? "
            "GROUP BY product_id", (since,))}
        written = []
        for r in c.execute("SELECT product_id, SUM(quantity) AS q, COUNT(*) AS n FROM writeoffs "
                           "WHERE reason='expired' AND created_at>? GROUP BY product_id ORDER BY q DESC",
                           (since,)):
            p = products[r["product_id"]]
            used = consumed.get(r["product_id"], 0.0)
            written.append({"product_id": p["id"], "name": p["name"], "unit": p["unit"],
                            "quantity": round(r["q"], 3), "batches": r["n"],
                            "waste_share": round(r["q"] / (r["q"] + used), 3) if (r["q"] + used) > 0 else 0.0})
        by_day = []
        for r in c.execute("SELECT CAST(created_at / 86400 AS INTEGER) AS d, COUNT(*) AS n FROM writeoffs "
                           "WHERE reason='expired' AND created_at>? GROUP BY d ORDER BY d", (since,)):
            by_day.append({"date": dt.datetime.fromtimestamp(r["d"] * 86400, dt.timezone.utc).strftime("%Y-%m-%d"),
                           "batches": r["n"]})
        blocked: dict[int, int] = {}
        for s in stop:
            for m in s["missing"]:
                blocked[m["product_id"]] = blocked.get(m["product_id"], 0) + 1
        rejected = {r["product_id"]: r["n"] for r in c.execute(
            "SELECT product_id, COUNT(*) AS n FROM shortages WHERE created_at>? GROUP BY product_id", (since,))}
        deficits = []
        for pid in set(blocked) | set(rejected):
            p = products[pid]
            deficits.append({"product_id": pid, "name": p["name"], "unit": p["unit"],
                             "rejected_orders": rejected.get(pid, 0), "blocked_dishes": blocked.get(pid, 0),
                             "score": rejected.get(pid, 0) + 2 * blocked.get(pid, 0)})
        deficits.sort(key=lambda x: (-x["score"], x["name"]))
        orders_ok = c.execute("SELECT COUNT(*) AS n FROM orders WHERE created_at>?", (since,)).fetchone()["n"]
        orders_rej = c.execute("SELECT COUNT(DISTINCT rejection_id) AS n FROM shortages WHERE created_at>?",
                               (since,)).fetchone()["n"]
        return {"days": days, "expired": written, "expired_by_day": by_day, "deficits": deficits[:8],
                "orders_accepted": orders_ok, "orders_rejected": orders_rej}

    # ------------------------------------------------------------ управление временем (демо)
    def advance_time(self, hours: float) -> dict:
        h = _num(hours, "hours", minimum=-1e9, maximum=24 * 365, allow_zero=True)
        if h < 0:
            raise ValidationError("hours: время можно только перематывать вперёд")
        if not hasattr(self.clock, "advance"):
            raise Conflict("Часы не поддерживают перемотку")
        with self.lock:
            self.clock.advance(h * HOUR)
            self._save_offset()
        self.sweep_expired()
        self._notify("time")
        return {"now": iso(self.clock.now())}

    def reset_time(self) -> dict:
        with self.lock:
            self.clock.reset()
            self._save_offset()
        self._notify("time")
        return {"now": iso(self.clock.now())}

    def wipe(self) -> None:
        """Полностью очищает данные и возвращает реальное время (для сброса демонстрации)."""
        with self._tx() as c:
            for table in ("writeoffs", "shortages", "order_items", "orders", "batches", "deliveries",
                          "dish_ingredients", "dishes", "products", "events", "meta"):
                c.execute(f"DELETE FROM {table}")
            c.execute("DELETE FROM sqlite_sequence")
        if hasattr(self.clock, "reset"):
            self.clock.reset()

    def _save_offset(self):
        self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('clock_offset', ?)",
                          (str(getattr(self.clock, "offset", 0.0)),))
