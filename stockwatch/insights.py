"""Чистые функции аналитики: стоп-лист, горячие предложения, прогнозы, поставки.

Все функции работают над «снимком» состояния склада (словари), не обращаются
к базе данных и поэтому легко тестируются.

Формат снимка:
    products = {pid: {id, name, unit, min_stock, pack_size, default_shelf_life_hours,
                      batches: [{id, quantity, expires_at, ...}]}}
    dishes   = {did: {id, name, price, ingredients: [(pid, quantity), ...]}}
Время везде — секунды Unix (float).
"""
from __future__ import annotations

import math
from collections import defaultdict

HOUR = 3600.0
EPS = 1e-9

# Пороги статуса партии по оставшемуся времени хранения (часы)
CRITICAL_HOURS = 12.0
WARNING_HOURS = 48.0


# ---------------------------------------------------------------- форматирование
def fmt_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    minutes = sec // 60
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} д {hours} ч" if hours else f"{days} д"
    if hours:
        return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"
    return f"{minutes} мин"


def fmt_qty(q: float) -> str:
    q = round(float(q), 2)
    return str(int(q)) if q == int(q) else str(q)


def batch_status(seconds_left: float) -> str:
    if seconds_left <= 0:
        return "expired"
    if seconds_left <= CRITICAL_HOURS * HOUR:
        return "critical"
    if seconds_left <= WARNING_HOURS * HOUR:
        return "warning"
    return "ok"


# ---------------------------------------------------------------- остатки
def usable_batches(product: dict, now: float) -> list[dict]:
    """Партии, из которых ещё можно списывать (есть остаток и срок не истёк)."""
    return [b for b in product["batches"] if b["quantity"] > EPS and b["expires_at"] > now]


def stock_of(product: dict | None, now: float) -> float:
    if not product:
        return 0.0
    return sum(b["quantity"] for b in usable_batches(product, now))


def portions(dish: dict, products: dict, now: float) -> tuple[int, int | None]:
    """Сколько порций блюда можно приготовить и какой ингредиент лимитирует."""
    best: int | None = None
    limiting = None
    for pid, qty in dish["ingredients"]:
        have = stock_of(products.get(pid), now)
        k = int(math.floor(have / qty + 1e-9))
        if best is None or k < best:
            best, limiting = k, pid
    return (best or 0), limiting


def stoplist(dishes: dict, products: dict, now: float) -> list[dict]:
    """Блюда, которые нельзя заказать прямо сейчас, и чего именно не хватает."""
    result = []
    for did, dish in dishes.items():
        n, _ = portions(dish, products, now)
        if n >= 1:
            continue
        missing = []
        for pid, qty in dish["ingredients"]:
            p = products.get(pid)
            have = stock_of(p, now)
            if have + EPS < qty:
                missing.append({
                    "product_id": pid,
                    "name": p["name"] if p else str(pid),
                    "unit": p["unit"] if p else "",
                    "need": qty,
                    "have": round(have, 6),
                })
        result.append({"dish_id": did, "name": dish["name"], "missing": missing})
    result.sort(key=lambda x: x["name"])
    return result


# ---------------------------------------------------------------- прогноз
def timeline(batches: list[dict], rate_per_h: float, now: float,
             horizon_h: float = 48.0, step_h: float = 0.5):
    """Моделирует расход по принципу FEFO с постоянной скоростью и протухание партий.

    Возвращает (точки, суммарное_ожидаемое_списание_по_сроку).
    Точка: {t, hours, stock, wasted} — остаток на конец шага и сколько протухло за шаг.
    """
    bs = sorted(([b["expires_at"], b["quantity"]] for b in batches
                 if b["quantity"] > EPS and b["expires_at"] > now), key=lambda x: x[0])
    steps = int(round(horizon_h / step_h))
    points = []
    waste_total = 0.0
    for k in range(steps):
        start = now + k * step_h * HOUR
        end = start + step_h * HOUR
        need = rate_per_h * step_h
        for b in bs:
            if need <= EPS:
                break
            if b[0] > start and b[1] > EPS:
                take = min(b[1], need)
                b[1] -= take
                need -= take
        wasted = 0.0
        for b in bs:
            if b[0] <= end and b[1] > EPS:
                wasted += b[1]
                b[1] = 0.0
        waste_total += wasted
        points.append({"t": end, "hours": (k + 1) * step_h,
                       "stock": sum(b[1] for b in bs), "wasted": wasted})
    return points, waste_total


def forecast_stoplist(dishes: dict, products: dict, rates: dict, now: float,
                      horizon_h: float = 48.0) -> list[dict]:
    """Когда доступные сейчас блюда попадут в стоп-лист при текущем темпе продаж."""
    tl = {pid: timeline(p["batches"], rates.get(pid, 0.0), now, horizon_h)[0]
          for pid, p in products.items()}
    stopped = {s["dish_id"] for s in stoplist(dishes, products, now)}
    result = []
    for did, dish in dishes.items():
        if did in stopped:
            continue
        eta = None
        for pid, qty in dish["ingredients"]:
            for pt in tl.get(pid, []):
                if pt["stock"] < qty - EPS:
                    cand = (pt["hours"], "expiry" if pt["wasted"] > EPS else "consumption", pid)
                    if eta is None or cand[0] < eta[0]:
                        eta = cand
                    break
        if eta:
            p = products[eta[2]]
            result.append({
                "dish_id": did, "name": dish["name"], "eta_hours": eta[0],
                "eta_at": now + eta[0] * HOUR, "cause": eta[1],
                "product_id": eta[2], "product": p["name"],
                "rate_per_hour": round(rates.get(eta[2], 0.0), 4),
            })
    result.sort(key=lambda x: x["eta_hours"])
    return result


# ---------------------------------------------------------------- горячие предложения
def hot_offers(dishes: dict, products: dict, now: float,
               horizon_h: float = 72.0, limit: int = 10) -> list[dict]:
    """Блюда, продажу которых стоит стимулировать.

    Для каждого ингредиента блюда считается «вклад» s:
        urgency   = 1 / (1 + h/24), h — часов до окончания самой ранней партии
                    (ближе срок — выше срочность);
        weight    = 0.5 + 0.5 * sqrt(min(1, q / R)), q — расход в одной порции,
                    R — количество продукта в партиях, истекающих в горизонте
                    (чем заметнее порция «съедает» рискованный запас, тем лучше);
        outlet    = 1 / sqrt(N), N — число доступных блюд, где можно применить продукт
                    (если продукт можно пристроить в нескольких блюдах, приоритет
                    делится между ними);
        s = urgency * weight * outlet.
    Итоговый приоритет блюда = 100 * (1 - Π(1 - s_i)): растёт при каждом
    «горящем» ингредиенте и всегда лежит в диапазоне 0..100.
    В список попадают только блюда, которые сейчас можно приготовить.
    """
    avail = {did: portions(d, products, now)[0] for did, d in dishes.items()}
    users: dict[int, int] = defaultdict(int)
    for did, d in dishes.items():
        if avail[did] >= 1:
            for pid, _ in d["ingredients"]:
                users[pid] += 1

    risk = {}
    for pid, p in products.items():
        bs = sorted(usable_batches(p, now), key=lambda b: (b["expires_at"], b["id"]))
        near = [b for b in bs if (b["expires_at"] - now) / HOUR <= horizon_h]
        if not near:
            continue
        h = (near[0]["expires_at"] - now) / HOUR
        risk[pid] = {"hours": h, "batch_id": near[0]["id"],
                     "qty": sum(b["quantity"] for b in near),
                     "urgency": 1.0 / (1.0 + h / 24.0)}

    out = []
    for did, d in dishes.items():
        if avail[did] < 1:
            continue
        parts = []
        for pid, qty in d["ingredients"]:
            r = risk.get(pid)
            if not r:
                continue
            impact = min(1.0, qty / r["qty"])
            weight = 0.5 + 0.5 * math.sqrt(impact)
            outlet = 1.0 / math.sqrt(max(1, users[pid]))
            s = r["urgency"] * weight * outlet
            p = products[pid]
            parts.append({
                "product_id": pid, "name": p["name"], "unit": p["unit"],
                "score": round(s, 4), "hours_left": round(r["hours"], 2),
                "batch_id": r["batch_id"], "at_risk_qty": round(r["qty"], 3),
                "qty_in_dish": qty, "dishes_using": users[pid],
            })
        if not parts:
            continue
        parts.sort(key=lambda x: -x["score"])
        prod = 1.0
        for x in parts:
            prod *= (1.0 - x["score"])
        priority = round(100 * (1.0 - prod))
        reasons = []
        for x in parts:
            txt = (f"{x['name']}: партия №{x['batch_id']} истекает через "
                   f"{fmt_duration(x['hours_left'] * HOUR)}; всего истекает в ближайшие {int(horizon_h // 24)} дн. "
                   f"{fmt_qty(x['at_risk_qty'])} {x['unit']}, в порции {fmt_qty(x['qty_in_dish'])} {x['unit']}")
            if x["dishes_using"] > 1:
                txt += f"; продукт можно пустить ещё в {x['dishes_using'] - 1} блюд(а)"
            else:
                txt += "; это единственное блюдо, где его можно применить"
            reasons.append(txt)
        level = "urgent" if priority >= 60 else "recommended" if priority >= 35 else "optional"
        out.append({
            "dish_id": did, "name": d["name"], "price": d.get("price"),
            "priority": priority, "level": level, "max_portions": avail[did],
            "reasons": reasons, "ingredients": parts,
        })
    out.sort(key=lambda x: (-x["priority"], x["name"]))
    return out[:limit]


# ---------------------------------------------------------------- поставки
_PRIO_RANK = {"critical": 0, "high": 1, "normal": 2}


def supply_suggestions(products: dict, dishes: dict, rates: dict, now: float,
                       cover_h: float = 72.0) -> list[dict]:
    """Какие продукты и в каком количестве стоит заказать.

    Цель: к концу горизонта cover_h остаток не меньше min_stock с учётом того,
    что часть партий протухнет раньше, чем будет использована.
    Количество округляется вверх до кратного размера упаковки.
    """
    blocked_by: dict[int, list[str]] = defaultdict(list)
    blocked_qty: dict[int, float] = defaultdict(float)
    for s in stoplist(dishes, products, now):
        for m in s["missing"]:
            blocked_by[m["product_id"]].append(s["name"])
            blocked_qty[m["product_id"]] = max(blocked_qty[m["product_id"]], m["need"])

    out = []
    for pid, p in products.items():
        rate = rates.get(pid, 0.0)
        have = stock_of(p, now)
        pts, waste = timeline(p["batches"], rate, now, cover_h)
        demand = rate * cover_h
        runs_out = None
        if have > EPS or rate > 0:
            for pt in pts:
                if pt["stock"] <= EPS:
                    runs_out = pt["hours"]
                    break
        if have <= EPS:
            runs_out = 0.0
        if rate > EPS:
            suggested = max(0.0, demand + p["min_stock"] - (have - waste))
        else:
            # истории расхода нет: порча «от безделья» не повод докупать, только восполняем минимум
            suggested = max(0.0, p["min_stock"] - have)
        if pid in blocked_by:
            suggested = max(suggested, 10 * blocked_qty[pid] - (have - waste))
        if suggested <= EPS:
            continue
        pack = p.get("pack_size") or 1.0
        suggested = math.ceil(suggested / pack - 1e-9) * pack

        reasons = []
        if pid in blocked_by:
            reasons.append("блюда в стоп-листе: " + ", ".join(sorted(set(blocked_by[pid]))))
        if runs_out is not None and runs_out < cover_h and (rate > 0 or have <= EPS):
            if have <= EPS:
                reasons.append("на складе нет годного запаса")
            else:
                reasons.append(f"запас закончится через ~{fmt_duration(runs_out * HOUR)}"
                               f" при расходе {fmt_qty(rate)} {p['unit']}/ч")
        if waste > EPS:
            reasons.append(f"к {int(cover_h)} ч спишется по сроку ~{fmt_qty(waste)} {p['unit']}")
        if have + EPS < p["min_stock"]:
            reasons.append(f"остаток {fmt_qty(have)} ниже минимального {fmt_qty(p['min_stock'])} {p['unit']}")
        if not reasons:
            reasons.append(f"поддержать остаток не ниже {fmt_qty(p['min_stock'])} {p['unit']}")

        if pid in blocked_by or (runs_out is not None and runs_out <= 6):
            prio = "critical"
        elif (runs_out is not None and runs_out <= 24) or have + EPS < p["min_stock"]:
            prio = "high"
        else:
            prio = "normal"
        out.append({
            "product_id": pid, "name": p["name"], "unit": p["unit"],
            "suggested_qty": round(suggested, 3), "in_stock": round(have, 3),
            "rate_per_hour": round(rate, 4), "runs_out_hours": runs_out,
            "expected_waste": round(waste, 3), "priority": prio, "reasons": reasons,
            "shelf_life_hours": p["default_shelf_life_hours"], "pack_size": pack,
        })
    out.sort(key=lambda x: (_PRIO_RANK[x["priority"]],
                            x["runs_out_hours"] if x["runs_out_hours"] is not None else 1e9,
                            x["name"]))
    return out
