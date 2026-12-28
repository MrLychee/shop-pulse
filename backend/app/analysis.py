"""金额统一到分求和；缺数和零值分开。"""

from decimal import ROUND_HALF_UP, Decimal

from .auth_api import shop_in_scope
from .shop_ingest import BASELINE_SHOP_KEYS


def money(x):
    return float(Decimal(str(x)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP))


def total(rows, key):
    values = [Decimal(str(r[key])) for r in rows if r.get(key) is not None]
    return money(sum(values)) if values else None


def divide(a, b):
    return a / b if a is not None and b else None


def growth(a, b):
    return 100 * (a - b) / b if a is not None and b else None


def _buyer_pair(shop):
    if (shop.get("buyerBefore") or 0) > 0 and (shop.get("buyers") or 0) > 0:
        return shop["buyerBefore"], shop["buyers"]
    if (shop.get("orderBefore") or 0) > 0 and (shop.get("orders") or 0) > 0:
        return shop["orderBefore"], shop["orders"]
    return None


def attribution(shops):
    base_fields = ("visitBefore", "before", "visitors", "sales")
    comparable = []
    for s in shops:
        if not all((s.get(k) or 0) > 0 for k in base_fields):
            continue
        pair = _buyer_pair(s)
        if pair is None:
            continue
        comparable.append((s, pair[0], pair[1]))
    if not comparable:
        return []
    comp_shops = [s for s, _, _ in comparable]
    v0 = Decimal(str(total(comp_shops, "visitBefore")))
    a0 = Decimal(str(total(comp_shops, "before")))
    v = Decimal(str(total(comp_shops, "visitors")))
    a = Decimal(str(total(comp_shops, "sales")))
    b0 = Decimal(str(money(sum(Decimal(str(b0_val)) for _, b0_val, _ in comparable))))
    b = Decimal(str(money(sum(Decimal(str(b_val)) for _, _, b_val in comparable))))
    if not (v0 and b0 and a0 and v and b and a):
        return []
    traffic = Decimal(str(money((v - v0) * a0 / v0)))
    conversion = Decimal(str(money((b - v * b0 / v0) * a0 / b0)))
    basket = Decimal(str(money(a - a0 - traffic - conversion)))
    v0_f, b0_f, a0_f, v_f, b_f, a_f = map(float, (v0, b0, a0, v, b, a))
    if not (v0_f and b0_f and a0_f and v_f and b_f and a_f):
        return []
    covered, total_shops = len(comparable), len(shops)
    return [
        {
            "key": k,
            "previous": p,
            "current": c,
            "change": growth(c, p),
            "impact": m,
            "covered": covered,
            "total": total_shops,
        }
        for k, p, c, m in [
            ("访客数", v0_f, v_f, float(traffic)),
            ("转化率", b0_f / v0_f, b_f / v_f, float(conversion)),
            ("客单价", a0_f / b0_f, a_f / b_f, float(basket)),
        ]
    ]


def rank(store, all_shops):
    def metrics(s):
        return [
            s["sales"],
            s["visitors"],
            s["adRevenue"] / s["ad"],
            -s["refRate"],
            float(s["score"].split()[0]),
        ]

    peers = [
        s
        for s in all_shops
        if s["p"] == store["p"]
        and s["state"] == "完整"
        and s.get("ad")
        and all(
            s.get(k) is not None for k in ("adRevenue", "refRate", "visitors", "score")
        )
    ]
    if len(peers) < 3 or store not in peers:
        return None
    parts = []
    for i, (value, weight) in enumerate(zip(metrics(store), (30, 15, 20, 20, 15))):
        values = [metrics(other)[i] for other in peers]
        parts.append(
            weight
            * (sum(x < value for x in values) + (values.count(value) - 1) / 2)
            / (len(values) - 1)
        )
    return {
        "score": round(sum(parts), 2),
        "peers": len(peers),
        "parts": [round(p, 2) for p in parts],
    }


def decline_rule(p):
    if p.get("change") is None or p.get("value") is None:
        return "缺可比数据"
    if p.get("prior") is None:
        return "基数待核"
    if p.get("age") is not None and p["age"] < 7:
        return "上架不足 7 天"
    if p["prior"] < 100 or (p.get("buyerBefore") is not None and p["buyerBefore"] < 3):
        return "前日低基数"
    return "可比"


def consecutive(values):
    days = 0
    for x, y in zip(values[::-1], values[-2::-1]):
        if x is None or y is None or x >= y:
            break
        days += 1
    return days


def product(p):
    rule = decline_rule(p)
    return dict(
        p, rule=rule, streak=consecutive(p.get("hist", [])) if rule == "可比" else 0
    )


def dashboard(store, mode, day, platform="", team="", *, allowed_shops=None):
    data = store.dataset(mode, day)
    scoped_all = []
    for s in data["shops"]:
        s_key = s.get("shop_key") or BASELINE_SHOP_KEYS.get((s.get("p", ""), s.get("name", "")), "")
        if not shop_in_scope(
            shop_key=s_key,
            shop_id=str(s.get("id") or ""),
            shop_name=str(s.get("name") or ""),
            allowed_shops=allowed_shops,
        ):
            continue
        scoped_all.append(s)

    shops = []
    for s in scoped_all:
        if (platform and s["p"] != platform) or (team and s["team"] != team):
            continue
        shops.append(
            dict(
                s,
                rank=rank(s, scoped_all),
                prod=[product(p) for p in s["prod"]],
                streak=consecutive(s.get("series", {}).get("成交", [])),
            )
        )
    indices = {s["idx"] for s in shops}
    active = [s for s in shops if s["sales"] is not None]
    paid = [s for s in active if s.get("baseMoney") and s.get("paidRefund") is not None]
    ad = [s for s in active if s.get("ad") and s.get("adRevenue") is not None]
    issues = [t for t in store.issues(mode, day) if t["shop"] in indices]
    opened = [x for x in issues if x["phase"] != 3]
    reviews = []
    for r in data["reviews"]:
        if r["shop"] not in indices:
            continue
        link = next(
            (t for t in issues if t["action"] == "case:" + str(r.get("index"))), None
        )
        reviews.append(dict(r, pending=link["phase"] != 3 if link else None))
    base, ref = total(paid, "baseMoney"), total(paid, "paidRefund")
    bad = sum(r.get("level") in (1, 2) for r in reviews)
    rated = (
        int(total(active, "reviews") or 0)
        if mode == "demo"
        else sum(r.get("level") is not None for r in reviews)
    )
    summary = {
        "sales": total(active, "sales"),
        "orders": total(active, "orders"),
        "ad": total(active, "ad"),
        "refund": total(active, "refund"),
        "net": money(base - ref) if paid else None,
        "paidCount": len(paid),
        "roi": divide(total(ad, "adRevenue"), total(ad, "ad")),
        "adCount": len(ad),
        "refundRate": divide(ref, base),
        "bad": bad if rated or not reviews else None,
        "reviewRate": divide(bad, rated),
        "rated": rated,
        "unknown": sum(r.get("level") is None for r in reviews),
        "active": len(active),
        "affected": len({x["shop"] for x in opened}),
        "open": len(opened),
    }
    return {
        "day": day,
        "mode": mode,
        "summary": summary,
        "shops": shops,
        "issues": issues,
        "reviews": reviews,
        "people": data.get("people")
        if mode == "real" and any(s["p"] == "天猫" for s in active)
        else None,
        "channels": data.get("channels")
        if mode == "real" and any(s["p"] == "抖音" for s in active)
        else None,
        "effects": attribution(active),
        "history": data.get("history")
        if any(s["p"] == "拼多多" for s in active)
        else None,
        "platforms": sorted({s["p"] for s in scoped_all}),
        "teams": sorted({s["team"] for s in scoped_all if s["team"]}),
    }
