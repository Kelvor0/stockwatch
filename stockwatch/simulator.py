"""Генератор событий: эмулирует поступление поставок и заказов внутри процесса."""
from __future__ import annotations

import math
import random
import threading

from .service import AppError, Stock

# Допустимые скорости: на сколько минут модельного времени сдвигаем часы каждую реальную секунду
TIME_SCALES = (0, 30, 120)


class Simulator:
    def __init__(self, stock: Stock, seed: int | None = None):
        self.stock = stock
        self.rng = random.Random(seed)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.time_scale = 0
        self.stats = {"orders": 0, "rejected": 0, "deliveries": 0}

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def status(self) -> dict:
        return {"running": self.running, "time_scale": self.time_scale, "stats": dict(self.stats),
                "allowed_time_scales": list(TIME_SCALES)}

    def start(self, time_scale: int = 0) -> dict:
        if time_scale not in TIME_SCALES:
            raise AppError(f"time_scale должен быть одним из {list(TIME_SCALES)}")
        self.stop()
        self.time_scale = time_scale
        self.stock.clock_speed = 1.0 + time_scale * 60
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="simulator", daemon=True)
        self._thread.start()
        return self.status()

    def stop(self) -> dict:
        self._stop.set()
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
        self.stock.clock_speed = 1.0
        return self.status()

    # ------------------------------------------------------------ внутреннее
    def _poisson(self, lam: float) -> int:
        lim, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= self.rng.random()
            if p <= lim:
                return k
            k += 1

    def _run(self):
        while not self._stop.wait(1.0):
            try:
                self.tick()
            except Exception:
                pass

    def tick(self):
        """Одна «секунда» симуляции."""
        if self.time_scale:
            self.stock.clock.advance(self.time_scale * 60.0)
            self.stock.sweep_expired()
        # ~4 заказа в модельный час; при реальном времени — заметно чаще, чтобы было что смотреть
        per_tick = 0.35 if not self.time_scale else min(6.0, 4.0 * self.time_scale / 60.0)
        for _ in range(self._poisson(per_tick)):
            self._random_order()
        deliveries_per_tick = 0.06 if not self.time_scale else min(0.6, 0.15 * self.time_scale / 30.0)
        if self.rng.random() < deliveries_per_tick:
            # поставщик чаще всего реагирует на потребность склада, иногда привозит «что-то своё»
            if self.rng.random() < 0.75 and self._supplier_delivery():
                return
            self._random_delivery()
        self.stock._notify("tick")

    def _random_order(self):
        dishes = [d for d in self.stock.list_dishes()]
        if not dishes:
            return
        # чаще заказывают то, что есть в наличии, но иногда пробуют и недоступное
        pool = [d for d in dishes if d["available_portions"] > 0] or dishes
        if self.rng.random() < 0.08:
            pool = dishes
        items = {}
        for d in self.rng.sample(pool, k=min(len(pool), self.rng.choice((1, 1, 1, 2, 3)))):
            items[d["id"]] = self.rng.choice((1, 1, 1, 2))
        try:
            self.stock.create_order({"items": [{"dish_id": k, "quantity": v} for k, v in items.items()]})
            self.stats["orders"] += 1
        except AppError:
            self.stats["rejected"] += 1

    def _supplier_delivery(self) -> bool:
        """Привозит то, что система рекомендует заказать (сначала срочное)."""
        try:
            supply = self.stock.dashboard()["supply"]
        except Exception:
            return False
        urgent = [x for x in supply if x["priority"] in ("critical", "high")] or supply
        if not urgent:
            return False
        picked = urgent[: self.rng.choice((2, 3, 4))]
        items = [{"product_id": x["product_id"], "quantity": x["suggested_qty"],
                  "shelf_life_hours": x["shelf_life_hours"] * self.rng.choice((0.6, 0.8, 1.0))}
                 for x in picked]
        try:
            self.stock.receive_delivery({"items": items})
            self.stats["deliveries"] += 1
            return True
        except AppError:
            return False

    def _random_delivery(self):
        products = self.stock.list_products()
        if not products:
            return
        chosen = self.rng.sample(products, k=min(len(products), self.rng.choice((2, 3, 4))))
        items = [{"product_id": p["id"], "quantity": p["pack_size"] * self.rng.choice((1, 1, 2, 3)),
                  "shelf_life_hours": p["default_shelf_life_hours"] * self.rng.choice((0.5, 0.75, 1.0))}
                 for p in chosen]
        try:
            self.stock.receive_delivery({"items": items})
            self.stats["deliveries"] += 1
        except AppError:
            pass
