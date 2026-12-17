#!/usr/bin/env python3
"""Внешний генератор событий: шлёт поставки и заказы в работающий сервис по HTTP API.

    python scripts/simulate.py --url http://127.0.0.1:8080 --interval 2 [--api-key KEY]

Работает только на стандартной библиотеке. Останавливается по Ctrl+C.
"""
import argparse
import json
import random
import time
import urllib.error
import urllib.request


def call(base, method, path, body=None, key=None):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(base + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "null")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--interval", type=float, default=2.0, help="пауза между событиями, с")
    ap.add_argument("--delivery-share", type=float, default=0.15, help="доля поставок среди событий")
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--count", type=int, default=0, help="сколько событий отправить (0 — бесконечно)")
    args = ap.parse_args()
    base = args.url.rstrip("/")
    rng = random.Random()

    sent = 0
    while not args.count or sent < args.count:
        sent += 1
        if rng.random() < args.delivery_share:
            _, supply = call(base, "GET", "/api/supply-suggestions")
            if supply:
                picked = supply[: rng.choice((2, 3, 4))]
                items = [{"product_id": s["product_id"], "quantity": s["suggested_qty"],
                          "shelf_life_hours": s["shelf_life_hours"] * rng.choice((0.6, 0.8, 1.0))} for s in picked]
            else:
                _, prods = call(base, "GET", "/api/products")
                items = [{"product_id": p["id"], "quantity": p["pack_size"],
                          "shelf_life_hours": p["default_shelf_life_hours"]} for p in rng.sample(prods, 2)]
            st, res = call(base, "POST", "/api/deliveries", {"items": items}, args.api_key)
            print(f"[поставка] {st} {res.get('number', res)}")
        else:
            _, dishes = call(base, "GET", "/api/dishes")
            pool = [d for d in dishes if d["available_portions"] > 0] or dishes
            chosen = rng.sample(pool, k=min(len(pool), rng.choice((1, 1, 2, 3))))
            st, res = call(base, "POST", "/api/orders",
                           {"items": [{"dish_id": d["id"], "quantity": rng.choice((1, 1, 2))} for d in chosen]},
                           args.api_key)
            if st == 201:
                print("[заказ] принят:", ", ".join(i["name"] for i in res["items"]))
            else:
                print("[заказ] отказ:", res["error"]["message"])
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
