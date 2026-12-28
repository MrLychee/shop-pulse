"""Deterministic 6-module shop insights, cross-chat_qc correlation, and cached AI briefing."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .analysis import dashboard, money
from .chat_analyzer import ai_configured
from .shop_ingest import BASELINE_SHOP_KEYS

InsightModule = Literal["stores", "products", "ads", "refunds", "reputation", "tasks"]
VALID_MODULES: tuple[InsightModule, ...] = (
    "stores",
    "products",
    "ads",
    "refunds",
    "reputation",
    "tasks",
)

_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[ \t-]?)?1[3-9]\d(?:[ \t-]?\d{4}){2}(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_ADDRESS_FIELD_RE = re.compile(
    r"(?:收件人|联系人|收货人|手机号码?|联系电话|电话|所在地区|详细地址|收货地址|地址)\s*[:：]\s*[^\n;；。]*"
)
_ADDRESS_BLOCK_CHECK_RE = re.compile(
    r"(?:收件人\s*[:：]|手机号码\s*[:：]|所在地区\s*[:：]|详细地址\s*[:：]|收货地址\s*[:：])"
)
_CN_ADDR_RE = re.compile(
    r"[\u4e00-\u9fff]{2,8}(?:省|自治区|市)"
    r"[ \t]*[\u4e00-\u9fff]{0,8}(?:市|区|县|旗|镇|乡)"
    r"(?:[ \t]*[\u4e00-\u9fffA-Za-z0-9\-]{1,20}(?:路|街|道|巷|弄|号|小区|栋|座|单元|室|村|镇|乡))+"
)
_MONEY_TEXT_RE = re.compile(r"¥\s*([\d,]+(?:\.\d+)?)")

# (theme_label, query_keyword_for_chats, regex_pattern)
_PAIN_THEMES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("漏水", "漏水", re.compile(r"漏水|渗水|积水|开裂漏|漏液")),
    ("破损", "破损", re.compile(r"破损|破了|裂了|坏了|漏气|压痕|鼓包|掉漆|断了|损坏")),
    ("异味", "异味", re.compile(r"异味|味道|气味|臭|刺鼻|胶味|塑料味")),
    ("色差错发", "发错", re.compile(r"色差|发错|错发|少件|漏发|少发|颜色不对|款式不对")),
    ("尺寸不合", "尺寸", re.compile(r"尺寸|大小|太大|太小|偏小|偏大|放不下|不合适|高度不够|短了")),
    ("发货物流", "发货", re.compile(r"没发货|还没发|太慢|催发|物流|快递|没收到|延误|停滞")),
    (
        "退换纠纷",
        "退款",
        re.compile(
            r"退货|退款|退钱|换货|补发|退货运费|运费谁出|运费太贵|不包运费|运费纠纷|退款纠纷|退货纠纷|拒绝退款|退不了|拒绝|差评|投诉|12315|骗人|假货"
        ),
    ),
)
_PRODUCT_PAIN_NAMES = {"漏水", "破损", "异味", "色差错发", "尺寸不合"}

_log = logging.getLogger(__name__)
_INFLIGHT: set[str] = set()
_FAILED_UNTIL: dict[str, float] = {}
_GENERATIONS: dict[str, int] = {}
_FAILURE_COOLDOWN_SECONDS = 60.0
_INFLIGHT_LOCK = threading.Lock()
_CACHE_WRITE_LOCK = threading.Lock()


def ensure_insight_cache_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shop_insight_cache (
            cache_key TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            day TEXT NOT NULL,
            module TEXT NOT NULL,
            scope_hash TEXT NOT NULL,
            data_fingerprint TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_money(value: float | None) -> str:
    if value is None:
        return "—"
    abs_val = abs(value)
    if abs_val >= 100:
        return f"¥{value:,.0f}"
    return f"¥{value:,.2f}"


def _short(text: str, limit: int = 18) -> str:
    cleaned = (text or "").strip()
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def _shop_key(shop: dict[str, Any]) -> str:
    return str(
        shop.get("shop_key")
        or BASELINE_SHOP_KEYS.get((shop.get("p", ""), shop.get("name", "")), "")
    ).strip()


def _scope_label(platform: str, team: str) -> str:
    plat = platform.strip() or "全平台"
    grp = team.strip() or "全部组"
    return f"{plat} · {grp}"


def _scope_keys(
    *,
    mode: str,
    day: str,
    module: str,
    platform: str,
    team: str,
    allowed_shops: set[str] | None,
) -> tuple[str, str]:
    sorted_shops = (
        sorted({s.strip() for s in allowed_shops if s and s.strip()})
        if allowed_shops is not None
        else None
    )
    scope_raw = json.dumps(
        [platform, team, sorted_shops], ensure_ascii=False, separators=(",", ":")
    )
    cache_raw = json.dumps(
        [mode, day, module, platform, team, sorted_shops],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    scope_hash = hashlib.sha256(scope_raw.encode("utf-8")).hexdigest()[:16]
    cache_key = hashlib.sha256(cache_raw.encode("utf-8")).hexdigest()[:32]
    return cache_key, scope_hash


def _scrub_pii(text: str) -> str:
    if not text:
        return ""
    out = _ADDRESS_FIELD_RE.sub("[地址信息已脱敏]", str(text))
    out = _CN_ADDR_RE.sub("[地址已脱敏]", out)
    out = _PHONE_RE.sub("[手机号已脱敏]", out)
    out = _ID_CARD_RE.sub("[证件号已脱敏]", out)
    return out.strip()


def _scrub_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _scrub_pii(obj)
    if isinstance(obj, list):
        return [_scrub_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub_obj(v) for k, v in obj.items()}
    return obj


def _unavailable_ai(*, configured: bool = False) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "configured": configured,
        "model": "",
        "updated_at": "",
        "verdict": "",
        "findings": [],
        "priorities": [],
    }


def _generating_ai() -> dict[str, Any]:
    return {
        "status": "generating",
        "configured": True,
        "model": (os.getenv("QC_AI_MODEL") or os.getenv("CHAT_AI_MODEL") or "").strip(),
        "updated_at": "",
        "verdict": "",
        "findings": [],
        "priorities": [],
    }


def _empty_chat_ctx() -> dict[str, Any]:
    return {
        "pain_signals": [],
        "service_signals": [],
        "by_shop": {},
        "p0_count": 0,
        "p1_count": 0,
        "total_conversations": 0,
        "sample_quotes": [],
    }


def _query_chat_signals(
    chat_store: Any,
    day: str,
    allowed_shop_keys: list[str],
    shop_names: dict[str, str],
) -> dict[str, Any]:
    if not allowed_shop_keys or chat_store is None:
        return _empty_chat_ctx()
    db_path = getattr(chat_store, "db_path", None)
    if not db_path or not os.path.isfile(db_path):
        return _empty_chat_ctx()

    try:
        end_date = date.fromisoformat(day)
    except ValueError:
        return _empty_chat_ctx()
    start_day = (end_date - timedelta(days=2)).isoformat()
    placeholders = ",".join("?" for _ in allowed_shop_keys)

    try:
        db_uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(db_uri, uri=True, timeout=6.0)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""
                SELECT c.id, c.shop_key, c.shop_name, c.business_day,
                       a.risk_level, a.issue_tags_json, a.summary, a.buyer_quote
                FROM chat_conversations c
                LEFT JOIN chat_analyses a ON a.conversation_pk = c.id
                WHERE c.business_day BETWEEN ? AND ?
                  AND c.shop_key IN ({placeholders})
                """,
                [start_day, day, *allowed_shop_keys],
            ).fetchall()
            if not rows:
                return _empty_chat_ctx()

            pks = [str(r["id"]) for r in rows]
            buyer_texts: dict[str, list[str]] = {}
            for i in range(0, len(pks), 400):
                batch = pks[i : i + 400]
                ph = ",".join("?" for _ in batch)
                msg_rows = conn.execute(
                    f"""
                    SELECT conversation_pk, display_text, content
                    FROM chat_messages
                    WHERE raw_role = 'buyer' AND conversation_pk IN ({ph})
                    """,
                    batch,
                ).fetchall()
                for mr in msg_rows:
                    txt = (mr["display_text"] or mr["content"] or "").strip()
                    if not txt or _ADDRESS_BLOCK_CHECK_RE.search(txt):
                        continue
                    buyer_texts.setdefault(str(mr["conversation_pk"]), []).append(txt)
    except (sqlite3.Error, OSError):
        return _empty_chat_ctx()

    pain_agg: dict[str, dict[str, Any]] = {}
    service_agg: dict[str, dict[str, Any]] = {}
    by_shop: dict[str, dict[str, Any]] = {}
    p0_total = 0
    p1_total = 0
    sample_quotes: list[str] = []

    for r in rows:
        cid = str(r["id"])
        sk = str(r["shop_key"])
        s_name = shop_names.get(sk) or str(r["shop_name"] or sk)
        risk = str(r["risk_level"] or "ok")
        ss = by_shop.setdefault(
            sk, {"conversations": 0, "p0": 0, "p1": 0, "risk": 0, "themes": {}}
        )
        ss["conversations"] += 1
        if risk == "P0":
            ss["p0"] += 1
            ss["risk"] += 1
            p0_total += 1
        elif risk == "P1":
            ss["p1"] += 1
            ss["risk"] += 1
            p1_total += 1
        elif risk == "P2":
            ss["risk"] += 1

        # Match buyer pain themes across non-address buyer messages + buyer_quote + summary
        combined_parts = list(buyer_texts.get(cid, []))
        quote_raw = str(r["buyer_quote"] or "").strip()
        if quote_raw and not _ADDRESS_BLOCK_CHECK_RE.search(quote_raw):
            combined_parts.append(quote_raw)
        if r["summary"]:
            combined_parts.append(str(r["summary"]))
        combined = " ".join(combined_parts)

        for theme, kw, pattern in _PAIN_THEMES:
            if pattern.search(combined):
                entry = pain_agg.setdefault(
                    theme,
                    {"theme": theme, "kw": kw, "count": 0, "shops": set(), "p0": 0, "p1": 0},
                )
                entry["count"] += 1
                entry["shops"].add(s_name)
                if risk == "P0":
                    entry["p0"] += 1
                elif risk == "P1":
                    entry["p1"] += 1
                ss["themes"][theme] = ss["themes"].get(theme, 0) + 1

        # Aggregate P0/P1 service risk tags
        if risk in ("P0", "P1"):
            try:
                tags = json.loads(r["issue_tags_json"] or "[]")
            except ValueError:
                tags = []
            for tag in tags:
                t_str = str(tag).strip()
                if not t_str:
                    continue
                q_kw = t_str.split("/")[0]
                s_entry = service_agg.setdefault(
                    t_str,
                    {"theme": t_str, "kw": q_kw, "count": 0, "shops": set(), "p0": 0, "p1": 0},
                )
                s_entry["count"] += 1
                s_entry["shops"].add(s_name)
                if risk == "P0":
                    s_entry["p0"] += 1
                else:
                    s_entry["p1"] += 1
            if quote_raw and not _ADDRESS_BLOCK_CHECK_RE.search(quote_raw) and len(sample_quotes) < 6:
                scrubbed = _scrub_pii(quote_raw)[:80]
                if scrubbed and scrubbed not in sample_quotes:
                    sample_quotes.append(scrubbed)

    def _serialize(agg: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        ordered = sorted(
            agg.values(),
            key=lambda x: (x["p0"] * 3 + x["p1"] * 2 + x["count"], x["count"]),
            reverse=True,
        )
        return [
            {
                "theme": item["theme"],
                "count": item["count"],
                "shops": sorted(item["shops"]),
                "p0_count": item["p0"],
                "p1_count": item["p1"],
                "chats_url": f"/chats?risk=high&q={quote(item['kw'])}",
            }
            for item in ordered[:8]
        ]

    return {
        "pain_signals": _serialize(pain_agg),
        "service_signals": _serialize(service_agg),
        "by_shop": by_shop,
        "p0_count": p0_total,
        "p1_count": p1_total,
        "total_conversations": len(rows),
        "sample_quotes": sample_quotes,
    }


def _valid_score_delta(shop: dict[str, Any]) -> float | None:
    delta = _num(shop.get("delta"))
    if delta is None or delta == 0:
        return None
    raw_score = str(shop.get("score") or "").strip()
    head = raw_score.split("/")[0].strip() if raw_score else ""
    score_val = _num(head) if head else None
    is_hundred = "/ 100" in raw_score or "/100" in raw_score or (score_val is not None and score_val > 10)
    if is_hundred:
        if abs(delta) > 30:
            return None
        if score_val is not None and (score_val - delta) < 10:
            return None
    else:
        if abs(delta) > 2.0:
            return None
        if score_val is not None and (score_val - delta) < 0.5:
            return None
    return delta


def _shop_refund_rate_pair(shop: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    sales = _num(shop.get("sales"))
    refund = _num(shop.get("refund"))
    cur_rate = (refund / sales) if (sales and sales > 0 and refund is not None) else None
    series = shop.get("series") or {}
    s_vals = series.get("成交") or []
    r_vals = series.get("退款") or []
    prev_rate = None
    if len(s_vals) >= 2 and len(r_vals) >= 2:
        ps, pr = _num(s_vals[-2]), _num(r_vals[-2])
        if ps and ps > 0 and pr is not None:
            prev_rate = pr / ps
    delta_pp = (cur_rate - prev_rate) * 100 if (cur_rate is not None and prev_rate is not None) else None
    return cur_rate, prev_rate, delta_pp


def _build_stores_insight(dash: dict[str, Any], chat_ctx: dict[str, Any]) -> dict[str, Any]:
    shops = dash["shops"]
    active = [s for s in shops if _num(s.get("sales")) is not None]
    total_sales = _num(dash["summary"].get("sales"))
    avg_sales = (sum(float(s["sales"]) for s in active) / len(active)) if active else 0.0
    effects = dash.get("effects") or []
    dom_effect = max(effects, key=lambda e: abs(float(e.get("impact") or 0)), default=None)

    grow_shops: list[dict[str, Any]] = []
    pressured_shops: list[dict[str, Any]] = []
    steady_shops: list[dict[str, Any]] = []
    tail_shops: list[dict[str, Any]] = []

    for s in active:
        sales = float(s["sales"])
        chg = _num(s.get("change"))
        if chg is not None and chg >= 10:
            grow_shops.append(s)
        elif sales >= avg_sales and chg is not None and chg <= -10:
            pressured_shops.append(s)
        elif sales >= avg_sales * 0.5:
            steady_shops.append(s)
        else:
            tail_shops.append(s)

    by_shop_chat = chat_ctx["by_shop"]
    double_warn = [
        s
        for s in pressured_shops
        if (by_shop_chat.get(_shop_key(s), {}).get("p0", 0)
            + by_shop_chat.get(_shop_key(s), {}).get("p1", 0)) > 0
    ]
    decliners = sorted(
        [s for s in active if _num(s.get("before")) is not None and _num(s.get("before")) > float(s["sales"])],
        key=lambda s: float(s["before"]) - float(s["sales"]),
        reverse=True,
    )
    growers = sorted(
        [s for s in active if _num(s.get("before")) is not None and float(s["sales"]) > float(s["before"])],
        key=lambda s: float(s["sales"]) - float(s["before"]),
        reverse=True,
    )
    streaks = sorted([s for s in active if (s.get("streak") or 0) >= 2], key=lambda s: s["streak"], reverse=True)

    cards: list[dict[str, Any]] = []
    if decliners:
        d0 = decliners[0]
        diff = float(d0["before"]) - float(d0["sales"])
        chg = _num(d0.get("change"))
        cs = by_shop_chat.get(_shop_key(d0), {})
        risk_n = cs.get("p0", 0) + cs.get("p1", 0)
        extra = f"，且近 3 日有 {risk_n} 通 P0/P1 客服风险会话" if risk_n else ""
        factor_note = (
            f"；大盘主拖累因子为{dom_effect['key']}（{_fmt_money(dom_effect['impact'])}）"
            if dom_effect and float(dom_effect.get("impact") or 0) < 0
            else ""
        )
        cards.append(
            {
                "card_id": f"store_drop_{d0['idx']}",
                "kind": "negative",
                "title": f"{_short(d0['name'], 14)}成交回落（-{_fmt_money(diff)}）",
                "metric": f"{chg:.1f}%" if chg is not None else f"-{_fmt_money(diff)}",
                "detail": f"当日 {_fmt_money(float(d0['sales']))}，前日 {_fmt_money(float(d0['before']))}{extra}{factor_note}。",
                "target": {"type": "store", "key": d0["idx"]},
            }
        )
    if growers:
        g0 = growers[0]
        diff = float(g0["sales"]) - float(g0["before"])
        chg = _num(g0.get("change"))
        cards.append(
            {
                "card_id": f"store_grow_{g0['idx']}",
                "kind": "positive",
                "title": f"{_short(g0['name'], 14)}放量增长（+{_fmt_money(diff)}）",
                "metric": f"+{chg:.1f}%" if chg is not None else f"+{_fmt_money(diff)}",
                "detail": f"当日 {_fmt_money(float(g0['sales']))}，拉升大盘成交表现。",
                "target": {"type": "store", "key": g0["idx"]},
            }
        )
    if streaks:
        st0 = streaks[0]
        cards.append(
            {
                "card_id": f"store_streak_{st0['idx']}",
                "kind": "warning",
                "title": f"{_short(st0['name'], 14)}连续下滑 {st0['streak']} 天",
                "metric": f"连跌 {st0['streak']} 日",
                "detail": f"当日成交 {_fmt_money(float(st0['sales']))}，需核查流量、转化与评价变化。",
                "target": {"type": "store", "key": st0["idx"]},
            }
        )
    elif dom_effect:
        imp = float(dom_effect["impact"])
        cards.append(
            {
                "card_id": "store_factor_dom",
                "kind": "positive" if imp >= 0 else "warning",
                "title": f"GMV 三因子主导：{dom_effect['key']}",
                "metric": f"{'+' if imp >= 0 else ''}{_fmt_money(imp)}",
                "detail": f"覆盖 {dom_effect.get('covered', 0)}/{dom_effect.get('total', len(shops))} 家可比店铺（{dom_effect['key']}变化 {float(dom_effect.get('change') or 0):+.1f}%）。",
                "target": {"type": "stores", "tab": 0},
            }
        )
    if not cards and active:
        top = max(active, key=lambda s: float(s["sales"]))
        cards.append(
            {
                "card_id": f"store_top_{top['idx']}",
                "kind": "neutral",
                "title": f"{_short(top['name'], 14)}领跑成交",
                "metric": _fmt_money(float(top["sales"])),
                "detail": "当前范围暂无前日可比基数，持续积累多日数据后自动拆解波动。",
                "target": {"type": "store", "key": top["idx"]},
            }
        )
    if not cards:
        cards.append(
            {
                "card_id": "store_empty",
                "kind": "neutral",
                "title": "当前范围暂无有效成交店铺",
                "metric": "0 家",
                "detail": "请检查筛选条件或等待本地采集器上报当日数据。",
                "target": {"type": "stores", "tab": 0},
            }
        )

    actions: list[dict[str, Any]] = []
    if decliners:
        d0 = decliners[0]
        actions.append(
            {
                "action_id": f"act_store_drop_{d0['idx']}",
                "priority": "P0",
                "text": f"优先排查 {d0['name']} 成交下滑原因，核对访客、转化与主推商品评价",
                "target": {"type": "store", "key": d0["idx"]},
            }
        )
    if double_warn:
        dw = double_warn[0]
        cs = by_shop_chat.get(_shop_key(dw), {})
        actions.append(
            {
                "action_id": f"act_store_chat_{dw['idx']}",
                "priority": "P0",
                "text": f"{dw['name']} 属高销承压 + 客服高风险双预警（{cs.get('p0', 0)} P0 / {cs.get('p1', 0)} P1），立即复核客服对话",
                "target": {"type": "chats", "url": "/chats?risk=high"},
            }
        )
    if growers:
        g0 = growers[0]
        actions.append(
            {
                "action_id": f"act_store_grow_{g0['idx']}",
                "priority": "P1",
                "text": f"跟进 {g0['name']} 放量节奏，评估高转化商品加投空间",
                "target": {"type": "store", "key": g0["idx"]},
            }
        )
    if not actions:
        actions.append(
            {
                "action_id": "act_store_review",
                "priority": "P2",
                "text": "关注各店当日成交与采集完整性，补齐缺失字段以解锁完整归因",
                "target": {"type": "stores", "tab": 0},
            }
        )

    prev_total = sum(float(s["before"]) for s in active if _num(s.get("before")) is not None)
    cur_comp_total = sum(float(s["sales"]) for s in active if _num(s.get("before")) is not None)
    tot_chg = ((cur_comp_total - prev_total) / prev_total * 100) if prev_total > 0 else None
    chg_txt = f"（较前日 {tot_chg:+.1f}%）" if tot_chg is not None else ""
    headline = f"当日大盘成交 {_fmt_money(total_sales)}{chg_txt}，放量增长 {len(grow_shops)} 家 / 高销承压 {len(pressured_shops)} 家"
    if double_warn:
        headline += f"，{double_warn[0]['name']} 出现高销承压+客服风险双预警"

    return {
        "headline": headline,
        "cards": cards[:3],
        "breakdown": {
            "title": "店铺健康分层",
            "items": [
                {"label": "放量增长", "count": len(grow_shops), "amount": money(sum(float(s["sales"]) for s in grow_shops)), "tone": "positive"},
                {"label": "高销承压", "count": len(pressured_shops), "amount": money(sum(float(s["sales"]) for s in pressured_shops)), "tone": "warning"},
                {"label": "稳态经营", "count": len(steady_shops), "amount": money(sum(float(s["sales"]) for s in steady_shops)), "tone": "neutral"},
                {"label": "尾部低销", "count": len(tail_shops), "amount": money(sum(float(s["sales"]) for s in tail_shops)), "tone": "neutral"},
            ],
        },
        "chat_signals": chat_ctx["pain_signals"],
        "actions": actions[:3],
    }


def _build_products_insight(dash: dict[str, Any], chat_ctx: dict[str, Any]) -> dict[str, Any]:
    drain: list[tuple[dict[str, Any], dict[str, Any]]] = []
    drops: list[tuple[dict[str, Any], dict[str, Any]]] = []
    leaks: list[tuple[dict[str, Any], dict[str, Any]]] = []
    stars: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for s in dash["shops"]:
        for p in s.get("prod") or []:
            val = _num(p.get("value")) or 0.0
            prior = _num(p.get("prior")) or 0.0
            chg = _num(p.get("change"))
            uv = _num(p.get("uv")) or 0.0
            qty = _num(p.get("qty")) or 0.0
            spend = _num(p.get("spend"))
            ad_net = _num(p.get("adNet")) or 0.0
            if spend is not None and spend > 0 and ad_net < spend:
                drain.append((s, p))
            elif chg is not None and chg <= -25 and prior >= 200:
                drops.append((s, p))
            elif uv >= 50 and (val <= 0 or (uv >= 100 and qty == 0)):
                leaks.append((s, p))
            elif val > 0 and ((chg is not None and chg >= 0) or (chg is None and val >= 200)):
                stars.append((s, p))

    drain.sort(key=lambda sp: (_num(sp[1].get("spend")) or 0.0) - (_num(sp[1].get("adNet")) or 0.0), reverse=True)
    drops.sort(key=lambda sp: (_num(sp[1].get("prior")) or 0.0) - (_num(sp[1].get("value")) or 0.0), reverse=True)
    leaks.sort(key=lambda sp: _num(sp[1].get("uv")) or 0.0, reverse=True)
    stars.sort(key=lambda sp: _num(sp[1].get("value")) or 0.0, reverse=True)

    cards: list[dict[str, Any]] = []
    if drain:
        s, p = drain[0]
        gap = (_num(p.get("spend")) or 0.0) - (_num(p.get("adNet")) or 0.0)
        cards.append(
            {
                "card_id": f"prod_drain_{s['idx']}_{p['id']}",
                "kind": "negative",
                "title": f"{_short(p['title'], 14)} 付费亏投",
                "metric": f"-{_fmt_money(gap)}",
                "detail": f"{s['name']} · 消耗 {_fmt_money(_num(p.get('spend')))}，净成交 {_fmt_money(_num(p.get('adNet')) or 0.0)}。",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if leaks:
        s, p = leaks[0]
        uv = int(_num(p.get("uv")) or 0)
        cards.append(
            {
                "card_id": f"prod_leak_{s['idx']}_{p['id']}",
                "kind": "warning",
                "title": f"{_short(p['title'], 14)} 高流低转",
                "metric": f"{uv} 访客",
                "detail": f"{s['name']} · 零成交，建议核查详情卖点、价格与评价痛点。",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if drops:
        s, p = drops[0]
        chg = float(p["change"])
        cards.append(
            {
                "card_id": f"prod_drop_{s['idx']}_{p['id']}",
                "kind": "warning",
                "title": f"{_short(p['title'], 14)} 环比骤降",
                "metric": f"{chg:.1f}%",
                "detail": f"{s['name']} · 当日 {_fmt_money(_num(p.get('value')))}（前日 {_fmt_money(_num(p.get('prior')))}）。",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if len(cards) < 3 and stars:
        s, p = stars[0]
        cards.append(
            {
                "card_id": f"prod_star_{s['idx']}_{p['id']}",
                "kind": "positive",
                "title": f"{_short(p['title'], 14)} 放量主力",
                "metric": _fmt_money(_num(p.get("value"))),
                "detail": f"{s['name']} · 保持库存与主图优势，评估放量机会。",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if not cards:
        cards.append(
            {
                "card_id": "prod_empty",
                "kind": "neutral",
                "title": "暂无明显商品异动",
                "metric": "0 款",
                "detail": "当前筛选范围缺少商品明细或未命中异动阈值。",
                "target": {"type": "products", "tab": 4},
            }
        )

    pain_cues = [sig for sig in chat_ctx["pain_signals"] if sig["theme"] in _PRODUCT_PAIN_NAMES]
    actions: list[dict[str, Any]] = []
    if drain:
        s, p = drain[0]
        actions.append(
            {
                "action_id": f"act_prod_drain_{p['id']}",
                "priority": "P0",
                "text": f"控投排查 {s['name']}「{_short(p['title'], 14)}」，消耗高于净成交",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if leaks:
        s, p = leaks[0]
        actions.append(
            {
                "action_id": f"act_prod_leak_{p['id']}",
                "priority": "P1",
                "text": f"优化「{_short(p['title'], 14)}」承接转化（{int(_num(p.get('uv')) or 0)} 访客未成交）",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if pain_cues:
        top_cue = pain_cues[0]
        actions.append(
            {
                "action_id": f"act_prod_chat_{top_cue['theme']}",
                "priority": "P1",
                "text": f"近 3 日客服集中吐槽「{top_cue['theme']}」{top_cue['count']} 次，核查对应商品品控与详情说明",
                "target": {"type": "chats", "url": top_cue["chats_url"]},
            }
        )
    elif drops:
        s, p = drops[0]
        actions.append(
            {
                "action_id": f"act_prod_drop_{p['id']}",
                "priority": "P1",
                "text": f"复盘「{_short(p['title'], 14)}」环比骤降（{float(p['change']):.1f}%）",
                "target": {"type": "item", "key": f"{s['idx']}~{p['id']}"},
            }
        )
    if not actions:
        actions.append(
            {
                "action_id": "act_prod_check",
                "priority": "P2",
                "text": "巡检各店主力款库存与评价反馈",
                "target": {"type": "products", "tab": 4},
            }
        )

    headline = (
        f"商品四层扫描：放量主力 {len(stars)} 款 / 高流低转 {len(leaks)} 款 / "
        f"环比骤降 {len(drops)} 款 / 付费拖累 {len(drain)} 款"
    )
    return {
        "headline": headline,
        "cards": cards[:3],
        "breakdown": {
            "title": "商品经营分层",
            "items": [
                {"label": "放量主力", "count": len(stars), "amount": money(sum(_num(p.get("value")) or 0.0 for _, p in stars)), "tone": "positive"},
                {"label": "高流低转漏水款", "count": len(leaks), "amount": money(sum(_num(p.get("uv")) or 0.0 for _, p in leaks)), "tone": "warning"},
                {"label": "环比骤降款", "count": len(drops), "amount": money(sum(_num(p.get("value")) or 0.0 for _, p in drops)), "tone": "warning"},
                {"label": "付费拖累款", "count": len(drain), "amount": money(sum(_num(p.get("spend")) or 0.0 for _, p in drain)), "tone": "negative"},
            ],
        },
        "chat_signals": pain_cues or chat_ctx["pain_signals"],
        "actions": actions[:3],
    }


def _build_ads_insight(dash: dict[str, Any], chat_ctx: dict[str, Any]) -> dict[str, Any]:
    high_roi: list[dict[str, Any]] = []
    solid_roi: list[dict[str, Any]] = []
    low_roi: list[dict[str, Any]] = []
    zero_net: list[dict[str, Any]] = []

    has_detail_cost = False
    for s in dash["shops"]:
        prod_ids = {str(p.get("id")) for p in (s.get("prod") or []) if p.get("id")}
        for ad in s.get("adDetail") or []:
            cost = _num(ad.get("cost"))
            if cost is None or cost <= 0:
                continue
            has_detail_cost = True
            net = _num(ad.get("net"))
            roi = (net / cost) if (net is not None and net > 0) else 0.0
            ad_id = str(ad.get("id") or "")
            tgt = (
                {"type": "item", "key": f"{s['idx']}~{ad_id}"}
                if ad_id and ad_id in prod_ids
                else {"type": "store", "key": s["idx"]}
            )
            row = {
                "shop": s,
                "id": ad_id,
                "title": str(ad.get("title") or ad_id or s["name"]),
                "cost": cost,
                "net": net or 0.0,
                "roi": roi,
                "target": tgt,
            }
            if net is None or net <= 0:
                zero_net.append(row)
            elif roi >= 4.0:
                high_roi.append(row)
            elif roi >= 2.0:
                solid_roi.append(row)
            else:
                low_roi.append(row)

    # Fallback to shop-level ad/adRevenue only if no shop supplied cost>0 adDetail rows
    if not has_detail_cost:
        for s in dash["shops"]:
            cost = _num(s.get("ad"))
            if cost is None or cost <= 0:
                continue
            net = _num(s.get("adRevenue"))
            roi = (net / cost) if (net is not None and net > 0) else 0.0
            row = {
                "shop": s,
                "id": str(s["idx"]),
                "title": f"{s['name']} 整店推广",
                "cost": cost,
                "net": net or 0.0,
                "roi": roi,
                "target": {"type": "store", "key": s["idx"]},
            }
            if net is None or net <= 0:
                zero_net.append(row)
            elif roi >= 4.0:
                high_roi.append(row)
            elif roi >= 2.0:
                solid_roi.append(row)
            else:
                low_roi.append(row)

    zero_net.sort(key=lambda r: r["cost"], reverse=True)
    low_roi.sort(key=lambda r: r["cost"], reverse=True)
    high_roi.sort(key=lambda r: (r["roi"], r["net"]), reverse=True)

    high_cost = money(sum(r["cost"] for r in high_roi))
    solid_cost = money(sum(r["cost"] for r in solid_roi))
    low_cost = money(sum(r["cost"] for r in low_roi))
    zero_cost = money(sum(r["cost"] for r in zero_net))
    stop_loss_saving = money(zero_cost + low_cost)

    cards: list[dict[str, Any]] = []
    if zero_net:
        z0 = zero_net[0]
        cards.append(
            {
                "card_id": f"ads_zero_{z0['shop']['idx']}_{z0['id']}",
                "kind": "negative",
                "title": f"零净成交空烧 {len(zero_net)} 条（{_fmt_money(zero_cost)}）",
                "metric": _fmt_money(zero_cost),
                "detail": f"最高单条：{z0['shop']['name']}「{_short(z0['title'], 14)}」消耗 {_fmt_money(z0['cost'])}。",
                "target": {"type": "ads", "tab": 2},
            }
        )
    if low_roi:
        l0 = low_roi[0]
        cards.append(
            {
                "card_id": f"ads_low_{l0['shop']['idx']}_{l0['id']}",
                "kind": "warning",
                "title": f"低效预警 {len(low_roi)} 条（ROI < 2）",
                "metric": f"ROI {l0['roi']:.2f}",
                "detail": f"最高消耗：{l0['shop']['name']}「{_short(l0['title'], 14)}」消耗 {_fmt_money(l0['cost'])}，净成交 {_fmt_money(l0['net'])}。",
                "target": l0["target"],
            }
        )
    if high_roi:
        h0 = high_roi[0]
        cards.append(
            {
                "card_id": f"ads_high_{h0['shop']['idx']}_{h0['id']}",
                "kind": "positive",
                "title": f"高 ROI 可加投：{len(high_roi)} 条（ROI ≥ 4）",
                "metric": f"ROI {h0['roi']:.2f}",
                "detail": f"领跑计划：{h0['shop']['name']}「{_short(h0['title'], 14)}」消耗 {_fmt_money(h0['cost'])}。",
                "target": h0["target"],
            }
        )
    high_ratio_shops = sorted(
        [
            (s, float(s["ad"]) / float(s["sales"]))
            for s in dash["shops"]
            if (_num(s.get("sales")) or 0) > 0 and (_num(s.get("ad")) or 0) > 0
        ],
        key=lambda x: x[1],
        reverse=True,
    )
    if len(cards) < 3 and high_ratio_shops:
        hs, hr = high_ratio_shops[0]
        cards.append(
            {
                "card_id": f"ads_ratio_{hs['idx']}",
                "kind": "warning" if hr >= 0.25 else "neutral",
                "title": f"{_short(hs['name'], 14)} 推广费比最高",
                "metric": f"{hr * 100:.1f}%",
                "detail": f"推广 {_fmt_money(_num(hs.get('ad')))} / 成交 {_fmt_money(_num(hs.get('sales')))}。",
                "target": {"type": "store", "key": hs["idx"]},
            }
        )
    if not cards:
        cards.append(
            {
                "card_id": "ads_empty",
                "kind": "neutral",
                "title": "当前范围暂无有效推广消耗",
                "metric": "¥0",
                "detail": "待采集到有花费的推广计划后自动分档。",
                "target": {"type": "ads", "tab": 0},
            }
        )

    actions: list[dict[str, Any]] = []
    if stop_loss_saving > 0:
        waste_cnt = len(zero_net) + len(low_roi)
        actions.append(
            {
                "action_id": "act_ads_waste",
                "priority": "P0",
                "text": f"立即核查 {waste_cnt} 条零净成交及低效推广计划，预计单日可止损 {_fmt_money(stop_loss_saving)}",
                "target": {"type": "ads", "tab": 2},
            }
        )
    if high_roi:
        h0 = high_roi[0]
        actions.append(
            {
                "action_id": f"act_ads_scale_{h0['id']}",
                "priority": "P1",
                "text": f"优先评估加投 {h0['shop']['name']}「{_short(h0['title'], 14)}」（ROI {h0['roi']:.2f}）",
                "target": h0["target"],
            }
        )
    if not actions:
        actions.append(
            {
                "action_id": "act_ads_monitor",
                "priority": "P2",
                "text": "继续监控推广整体 ROI 与费比波动",
                "target": {"type": "ads", "tab": 0},
            }
        )

    roi_val = _num(dash["summary"].get("roi"))
    roi_txt = f"{roi_val:.2f}" if roi_val is not None else "—"
    headline = f"推广整体 ROI {roi_txt}，空烧 {len(zero_net)} 条 + 低效 {len(low_roi)} 条合计可止损 {_fmt_money(stop_loss_saving)}"
    return {
        "headline": headline,
        "cards": cards[:3],
        "breakdown": {
            "title": "推广计划四档 ROI 分层",
            "stop_loss_saving": stop_loss_saving,
            "zero_net_cost": zero_cost,
            "low_roi_cost": low_cost,
            "high_roi_cost": high_cost,
            "items": [
                {"label": "高 ROI 可加投", "count": len(high_roi), "amount": high_cost, "tone": "positive"},
                {"label": "达标稳投", "count": len(solid_roi), "amount": solid_cost, "tone": "neutral"},
                {"label": "低效预警", "count": len(low_roi), "amount": low_cost, "tone": "warning"},
                {"label": "零净成交空烧", "count": len(zero_net), "amount": zero_cost, "tone": "negative"},
            ],
        },
        "chat_signals": [],
        "actions": actions[:3],
    }


def _build_refunds_insight(dash: dict[str, Any], chat_ctx: dict[str, Any]) -> dict[str, Any]:
    shops = dash["shops"]
    refund_shops = sorted(
        [s for s in shops if _num(s.get("refund")) is not None],
        key=lambda s: float(s["refund"]),
        reverse=True,
    )
    total_refund = _num(dash["summary"].get("refund")) or 0.0
    total_sales = _num(dash["summary"].get("sales")) or 0.0
    erosion = (total_refund / total_sales * 100) if total_sales > 0 else None
    top3_share = (
        sum(float(s["refund"]) for s in refund_shops[:3]) / total_refund * 100
        if total_refund > 0
        else None
    )

    anomalies: list[tuple[dict[str, Any], float, float | None, float | None]] = []
    elevated: list[dict[str, Any]] = []
    normal: list[dict[str, Any]] = []
    for s in shops:
        sales = _num(s.get("sales")) or 0.0
        cur_rate, prev_rate, delta_pp = _shop_refund_rate_pair(s)
        if cur_rate is None:
            continue
        is_anomaly = sales >= 200 and (
            cur_rate >= 0.25 or (delta_pp is not None and delta_pp >= 5.0)
        )
        if is_anomaly:
            anomalies.append((s, cur_rate, prev_rate, delta_pp))
        elif cur_rate >= 0.15:
            elevated.append(s)
        else:
            normal.append(s)
    anomalies.sort(key=lambda x: (x[3] if x[3] is not None else 0.0, x[1]), reverse=True)

    cards: list[dict[str, Any]] = []
    if anomalies:
        s, cur_r, prev_r, d_pp = anomalies[0]
        prev_txt = (
            f"，较前日 {prev_r * 100:.1f}% {'上涨' if d_pp >= 0 else '下降'} {abs(d_pp):.1f}pct"
            if (prev_r is not None and d_pp is not None)
            else ""
        )
        cards.append(
            {
                "card_id": f"ref_anom_{s['idx']}",
                "kind": "negative",
                "title": f"{_short(s['name'], 14)} 退款率异动",
                "metric": f"{cur_r * 100:.1f}%",
                "detail": f"当日退款 {_fmt_money(_num(s.get('refund')))}{prev_txt}。",
                "target": {"type": "refund", "tab": 3},
            }
        )
    if refund_shops:
        r0 = refund_shops[0]
        share = (float(r0["refund"]) / total_refund * 100) if total_refund > 0 else 0.0
        cards.append(
            {
                "card_id": f"ref_top_{r0['idx']}",
                "kind": "warning",
                "title": f"退款额最高：{_short(r0['name'], 14)}",
                "metric": _fmt_money(float(r0["refund"])),
                "detail": f"占大盘退款 {share:.1f}%，前三店集中度 {top3_share:.1f}%。" if top3_share is not None else f"当日退款 {_fmt_money(float(r0['refund']))}。",
                "target": {"type": "store", "key": r0["idx"]},
            }
        )
    pain_signals = chat_ctx["pain_signals"]
    if pain_signals:
        p0 = pain_signals[0]
        cards.append(
            {
                "card_id": f"ref_chat_{p0['theme']}",
                "kind": "warning",
                "title": f"客服高频痛点：{p0['theme']}",
                "metric": f"{p0['count']} 通",
                "detail": f"涉及 {'、'.join(p0['shops'][:2])}（P0 {p0['p0_count']} / P1 {p0['p1_count']}）。",
                "target": {"type": "chats", "url": p0["chats_url"]},
            }
        )
    if not cards:
        cards.append(
            {
                "card_id": "ref_empty",
                "kind": "neutral",
                "title": "当前范围暂无退款数据",
                "metric": "¥0",
                "detail": "请检查筛选条件或等待店铺日报同步。",
                "target": {"type": "refund", "tab": 1},
            }
        )

    actions: list[dict[str, Any]] = []
    if anomalies:
        s, cur_r, _, _ = anomalies[0]
        actions.append(
            {
                "action_id": f"act_ref_anom_{s['idx']}",
                "priority": "P0",
                "text": f"立即核查 {s['name']} 退款率异动（{cur_r * 100:.1f}%），拆解高退商品原因",
                "target": {"type": "refund", "tab": 3},
            }
        )
    if pain_signals:
        p0 = pain_signals[0]
        actions.append(
            {
                "action_id": f"act_ref_chat_{p0['theme']}",
                "priority": "P0",
                "text": f"排查近 3 日「{p0['theme']}」关联客服会话（{p0['count']} 通），定位品质或发货短板",
                "target": {"type": "chats", "url": p0["chats_url"]},
            }
        )
    if refund_shops:
        r0 = refund_shops[0]
        actions.append(
            {
                "action_id": f"act_ref_top_{r0['idx']}",
                "priority": "P1",
                "text": f"复核退款额 Top1 店铺 {r0['name']}（{_fmt_money(float(r0['refund']))}）售后趋势",
                "target": {"type": "store", "key": r0["idx"]},
            }
        )
    if not actions:
        actions.append(
            {
                "action_id": "act_ref_watch",
                "priority": "P2",
                "text": "持续跟踪 7 日退款率与客服痛点词频",
                "target": {"type": "refund", "tab": 1},
            }
        )

    erosion_txt = f"（占成交 {erosion:.1f}%）" if erosion is not None else ""
    headline = f"当日总退款 {_fmt_money(total_refund)}{erosion_txt}，识别 {len(anomalies)} 家店铺退款率异动"
    if pain_signals:
        headline += f"，近 3 日客服集中痛点：{pain_signals[0]['theme']}（{pain_signals[0]['count']} 通）"

    return {
        "headline": headline,
        "cards": cards[:3],
        "breakdown": {
            "title": "店铺退款率分层",
            "items": [
                {"label": "退款率异动", "count": len(anomalies), "amount": money(sum(_num(s.get("refund")) or 0.0 for s, _, _, _ in anomalies)), "tone": "negative"},
                {"label": "偏高关注", "count": len(elevated), "amount": money(sum(_num(s.get("refund")) or 0.0 for s in elevated)), "tone": "warning"},
                {"label": "常规可控", "count": len(normal), "amount": money(sum(_num(s.get("refund")) or 0.0 for s in normal)), "tone": "positive"},
            ],
        },
        "chat_signals": pain_signals,
        "actions": actions[:3],
    }


def _build_reputation_insight(dash: dict[str, Any], chat_ctx: dict[str, Any]) -> dict[str, Any]:
    shops = dash["shops"]
    valid_drops: list[tuple[dict[str, Any], float]] = []
    valid_ups: list[tuple[dict[str, Any], float]] = []
    for s in shops:
        delta = _valid_score_delta(s)
        if delta is None:
            continue
        if delta < 0:
            valid_drops.append((s, delta))
        elif delta > 0:
            valid_ups.append((s, delta))
    valid_drops.sort(key=lambda x: x[1])
    valid_ups.sort(key=lambda x: x[1], reverse=True)

    reviews = dash.get("reviews") or []
    bad_reviews = [r for r in reviews if r.get("level") in (1, 2)]
    unknown_reviews = [r for r in reviews if r.get("level") is None]
    rev_theme_counts: dict[str, int] = {}
    for rv in bad_reviews:
        txt = str(rv.get("text") or "")
        for theme, _, pat in _PAIN_THEMES:
            if pat.search(txt):
                rev_theme_counts[theme] = rev_theme_counts.get(theme, 0) + 1
    top_rev_theme = max(rev_theme_counts.items(), key=lambda kv: kv[1], default=None)

    service_signals = chat_ctx["service_signals"]
    merged_signals = list(service_signals)
    seen_themes = {s["theme"] for s in merged_signals}
    for sig in chat_ctx["pain_signals"]:
        if sig["theme"] not in seen_themes:
            merged_signals.append(sig)
    merged_signals = merged_signals[:8]

    cards: list[dict[str, Any]] = []
    if valid_drops:
        s, delta = valid_drops[0]
        cards.append(
            {
                "card_id": f"rep_drop_{s['idx']}",
                "kind": "negative",
                "title": f"{_short(s['name'], 14)} 评分下滑",
                "metric": f"{delta:+.2f}",
                "detail": f"当前评分 {s.get('score') or '—'}，需核查近期差评与履约体验。",
                "target": {"type": "scores", "tab": 2},
            }
        )
    if bad_reviews:
        theme_note = f"，集中在「{top_rev_theme[0]}」" if top_rev_theme else ""
        cards.append(
            {
                "card_id": "rep_bad_reviews",
                "kind": "negative",
                "title": f"确认差评 {len(bad_reviews)} 条",
                "metric": f"{len(bad_reviews)} 条",
                "detail": f"另星级待核 {len(unknown_reviews)} 条{theme_note}。",
                "target": {"type": "reviews", "tab": 0, "key": "确认差评"},
            }
        )
    if chat_ctx["p0_count"] + chat_ctx["p1_count"] > 0:
        cards.append(
            {
                "card_id": "rep_chat_risk",
                "kind": "warning",
                "title": "潜在差评炸弹（客服 P0/P1）",
                "metric": f"{chat_ctx['p0_count']} P0 / {chat_ctx['p1_count']} P1",
                "detail": f"近 3 日检测到 P0 {chat_ctx['p0_count']} 通、P1 {chat_ctx['p1_count']} 通高风险会话，优先安抚闭环。",
                "target": {"type": "chats", "url": "/chats?risk=high"},
            }
        )
    if not cards:
        cards.append(
            {
                "card_id": "rep_stable",
                "kind": "positive",
                "title": "当前范围口碑与评分稳定",
                "metric": f"{len(valid_ups)} 家上升",
                "detail": "未检测到异常评分跳水或确认差评。",
                "target": {"type": "reviews", "tab": 0, "key": "全部"},
            }
        )

    actions: list[dict[str, Any]] = []
    if chat_ctx["p0_count"] + chat_ctx["p1_count"] > 0:
        actions.append(
            {
                "action_id": "act_rep_chat_risk",
                "priority": "P0",
                "text": f"优先回访近 3 日 {chat_ctx['p0_count'] + chat_ctx['p1_count']} 通 P0/P1 风险会话，防止升级为差评投诉",
                "target": {"type": "chats", "url": "/chats?risk=high"},
            }
        )
    if bad_reviews:
        actions.append(
            {
                "action_id": "act_rep_bad_rev",
                "priority": "P0",
                "text": f"跟进 {len(bad_reviews)} 条确认差评原因并安排售后回访",
                "target": {"type": "reviews", "tab": 0, "key": "确认差评"},
            }
        )
    if valid_drops:
        s, delta = valid_drops[0]
        actions.append(
            {
                "action_id": f"act_rep_drop_{s['idx']}",
                "priority": "P1",
                "text": f"排查 {s['name']} 评分下滑（{delta:+.2f}）涉及的服务分项",
                "target": {"type": "scores", "tab": 2},
            }
        )
    if not actions:
        actions.append(
            {
                "action_id": "act_rep_watch",
                "priority": "P2",
                "text": "持续监测星级待核评价及评分走势",
                "target": {"type": "reviews", "tab": 0, "key": "星级待核"},
            }
        )

    headline = (
        f"确认差评 {len(bad_reviews)} 条，评分下降 {len(valid_drops)} 家 / 上升 {len(valid_ups)} 家"
        f"，近 3 日客服风险 P0 {chat_ctx['p0_count']} / P1 {chat_ctx['p1_count']} 通"
    )
    return {
        "headline": headline,
        "cards": cards[:3],
        "breakdown": {
            "title": "口碑与评分状态",
            "items": [
                {"label": "评分下降", "count": len(valid_drops), "amount": None, "tone": "negative"},
                {"label": "评分上升", "count": len(valid_ups), "amount": None, "tone": "positive"},
                {"label": "确认差评", "count": len(bad_reviews), "amount": None, "tone": "negative"},
                {"label": "星级待核", "count": len(unknown_reviews), "amount": None, "tone": "warning"},
            ],
        },
        "chat_signals": merged_signals,
        "actions": actions[:3],
    }


def _estimate_issue_impact(issue: dict[str, Any], shop_map: dict[int, dict[str, Any]]) -> float:
    m = _MONEY_TEXT_RE.search(str(issue.get("why") or ""))
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            pass
    shop = shop_map.get(int(issue.get("shop", -1)), {})
    itype = str(issue.get("type") or "")
    if itype == "退款":
        return _num(shop.get("refund")) or 300.0
    if itype == "推广":
        return _num(shop.get("ad")) or 200.0
    if itype == "采集":
        return max(300.0, (_num(shop.get("sales")) or 0.0) * 0.2)
    if itype == "差评":
        return 300.0
    return 100.0


def _build_tasks_insight(dash: dict[str, Any], chat_ctx: dict[str, Any]) -> dict[str, Any]:
    shop_map = {int(s["idx"]): s for s in dash["shops"]}
    open_issues = [t for t in (dash.get("issues") or []) if t.get("phase") != 3]
    by_shop_chat = chat_ctx["by_shop"]

    scored: list[tuple[float, float, dict[str, Any], str]] = []
    by_shop_cnt: dict[int, int] = {}
    type_bonus = {"差评": 400.0, "退款": 300.0, "推广": 250.0, "采集": 200.0}
    for issue in open_issues:
        s_idx = int(issue.get("shop", -1))
        by_shop_cnt[s_idx] = by_shop_cnt.get(s_idx, 0) + 1
        shop = shop_map.get(s_idx, {})
        impact = _estimate_issue_impact(issue, shop_map)
        cs = by_shop_chat.get(_shop_key(shop), {})
        chat_risk = cs.get("p0", 0) + cs.get("p1", 0)
        score = (
            impact
            + type_bonus.get(str(issue.get("type") or ""), 100.0)
            + (150.0 if issue.get("phase") == 0 else 0.0)
            + (200.0 if chat_risk > 0 else 0.0)
        )
        prio = "P0" if score >= 800 else ("P1" if score >= 450 else "P2")
        scored.append((score, impact, issue, prio))
    scored.sort(key=lambda x: x[0], reverse=True)

    p0_items = [x for x in scored if x[3] == "P0"]
    p1_items = [x for x in scored if x[3] == "P1"]
    p2_items = [x for x in scored if x[3] == "P2"]

    cards: list[dict[str, Any]] = []
    for score, impact, issue, prio in scored[:2]:
        s = shop_map.get(int(issue.get("shop", -1)), {})
        cs = by_shop_chat.get(_shop_key(s), {})
        chat_n = cs.get("p0", 0) + cs.get("p1", 0)
        chat_txt = f"；关联客服 P0/P1 {chat_n} 通" if chat_n else ""
        cards.append(
            {
                "card_id": f"task_{issue['id']}",
                "kind": "negative" if prio == "P0" else "warning",
                "title": f"{prio} · {_short(issue.get('label') or issue.get('type') or '异常', 16)}",
                "metric": _fmt_money(impact),
                "detail": f"{s.get('name', '未知店铺')} · {str(issue.get('why') or '')[:40]}{chat_txt}",
                "target": {"type": "queue", "tab": 4},
            }
        )
    if by_shop_cnt:
        top_idx, top_cnt = max(by_shop_cnt.items(), key=lambda kv: kv[1])
        top_shop = shop_map.get(top_idx, {})
        cards.append(
            {
                "card_id": f"task_shop_{top_idx}",
                "kind": "warning" if top_cnt >= 2 else "neutral",
                "title": f"异常最集中：{_short(top_shop.get('name', '店铺'), 14)}",
                "metric": f"{top_cnt} 项",
                "detail": f"建议合并排查该店未闭环事项与近期客服风险。",
                "target": {"type": "store", "key": top_idx},
            }
        )
    if not cards:
        cards.append(
            {
                "card_id": "task_clear",
                "kind": "positive",
                "title": "当前范围暂无未关闭异常",
                "metric": "0 项",
                "detail": "所有待办事项均已闭环。",
                "target": {"type": "queue", "tab": 4},
            }
        )

    actions: list[dict[str, Any]] = []
    for _, impact, issue, prio in scored[:3]:
        actions.append(
            {
                "action_id": f"act_task_{issue['id']}",
                "priority": prio,
                "text": f"处理「{_short(issue.get('label') or issue.get('type') or '异常', 18)}」（估算影响 {_fmt_money(impact)}）",
                "target": {"type": "queue", "tab": 4},
            }
        )
    if not actions:
        actions.append(
            {
                "action_id": "act_task_keep",
                "priority": "P2",
                "text": "保持每日巡检，关注新增预警与客服风险",
                "target": {"type": "queue", "tab": 4},
            }
        )

    merged_signals = list(chat_ctx["service_signals"])
    seen = {s["theme"] for s in merged_signals}
    for sig in chat_ctx["pain_signals"]:
        if sig["theme"] not in seen:
            merged_signals.append(sig)
    headline = (
        f"未关闭异常 {len(open_issues)} 项（P0 急办 {len(p0_items)} / P1 重点 {len(p1_items)}），"
        f"近 3 日关联客服 P0/P1 风险 {chat_ctx['p0_count'] + chat_ctx['p1_count']} 通"
    )
    return {
        "headline": headline,
        "cards": cards[:3],
        "breakdown": {
            "title": "异常影响优先级分布",
            "items": [
                {"label": "P0 急办", "count": len(p0_items), "amount": money(sum(x[1] for x in p0_items)), "tone": "negative"},
                {"label": "P1 重点", "count": len(p1_items), "amount": money(sum(x[1] for x in p1_items)), "tone": "warning"},
                {"label": "P2 常规", "count": len(p2_items), "amount": money(sum(x[1] for x in p2_items)), "tone": "neutral"},
            ],
        },
        "chat_signals": merged_signals[:8],
        "actions": actions[:3],
    }


_BUILDERS = {
    "stores": _build_stores_insight,
    "products": _build_products_insight,
    "ads": _build_ads_insight,
    "refunds": _build_refunds_insight,
    "reputation": _build_reputation_insight,
    "tasks": _build_tasks_insight,
}


def _build_ai_digest(
    *,
    module: InsightModule,
    day: str,
    scope_label: str,
    det: dict[str, Any],
    dash: dict[str, Any],
    chat_ctx: dict[str, Any],
) -> dict[str, Any]:
    shops_brief = [
        {
            "shop_idx": s["idx"],
            "name": s["name"],
            "platform": s["p"],
            "sales": _num(s.get("sales")),
            "change": _num(s.get("change")),
            "ad": _num(s.get("ad")),
            "refund": _num(s.get("refund")),
            "score": s.get("score") or "",
        }
        for s in dash["shops"][:15]
    ]
    raw_digest = {
        "module": module,
        "day": day,
        "scope_label": scope_label,
        "headline": det["headline"],
        "breakdown": det["breakdown"],
        "cards": [
            {
                "card_id": c["card_id"],
                "kind": c["kind"],
                "title": c["title"],
                "metric": c["metric"],
                "detail": c["detail"],
                "target": c.get("target"),
            }
            for c in det["cards"]
        ],
        "actions": [
            {
                "action_id": a["action_id"],
                "priority": a["priority"],
                "text": a["text"],
            }
            for a in det["actions"]
        ],
        "chat_signals": det["chat_signals"][:6],
        "sample_chat_quotes": chat_ctx["sample_quotes"][:5],
        "shops": shops_brief,
    }
    return _scrub_obj(raw_digest)


def _fit_digest_json(digest: dict[str, Any], max_chars: int = 3000) -> str:
    """Serialize digest to valid JSON <= max_chars by trimming low-priority context first."""
    trimmed = copy.deepcopy(digest)
    serialized = json.dumps(trimmed, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return serialized

    # 1. Drop sample chat quotes from the tail
    quotes = list(trimmed.get("sample_chat_quotes") or [])
    while quotes and len(serialized) > max_chars:
        quotes.pop()
        trimmed["sample_chat_quotes"] = quotes
        serialized = json.dumps(trimmed, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return serialized

    # 2. Shorten shop lists inside chat_signals, then trim trailing chat_signals
    signals = list(trimmed.get("chat_signals") or [])
    for sig in signals:
        if isinstance(sig, dict) and isinstance(sig.get("shops"), list):
            sig["shops"] = sig["shops"][:2]
    trimmed["chat_signals"] = signals
    serialized = json.dumps(trimmed, ensure_ascii=False)
    while signals and len(serialized) > max_chars:
        signals.pop()
        trimmed["chat_signals"] = signals
        serialized = json.dumps(trimmed, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return serialized

    # 3. Trim unreferenced trailing shops while preserving card/action IDs
    referenced_idxs = {
        c["target"]["key"]
        for c in (trimmed.get("cards") or [])
        if isinstance(c, dict)
        and isinstance(c.get("target"), dict)
        and c["target"].get("type") == "store"
        and isinstance(c["target"].get("key"), int)
    }
    shops = list(trimmed.get("shops") or [])
    for i in range(len(shops) - 1, -1, -1):
        if len(serialized) <= max_chars:
            break
        if shops[i].get("shop_idx") not in referenced_idxs:
            shops.pop(i)
            trimmed["shops"] = shops
            serialized = json.dumps(trimmed, ensure_ascii=False)
    while shops and len(serialized) > max_chars:
        shops.pop()
        trimmed["shops"] = shops
        serialized = json.dumps(trimmed, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return serialized

    # 4. Shorten verbose prose fields while keeping card_id/action_id/target intact
    for limit in (60, 30):
        trimmed["headline"] = str(trimmed.get("headline") or "")[: limit * 2]
        for c in trimmed.get("cards") or []:
            if isinstance(c, dict):
                c["title"] = str(c.get("title") or "")[:limit]
                c["detail"] = str(c.get("detail") or "")[:limit]
        for a in trimmed.get("actions") or []:
            if isinstance(a, dict):
                a["text"] = str(a.get("text") or "")[:limit]
        serialized = json.dumps(trimmed, ensure_ascii=False)
        if len(serialized) <= max_chars:
            return serialized

    # 5. Final minimal valid JSON fallback
    minimal = {
        "module": trimmed.get("module"),
        "day": trimmed.get("day"),
        "scope_label": str(trimmed.get("scope_label") or "")[:40],
        "headline": str(trimmed.get("headline") or "")[:120],
        "cards": [
            {"card_id": c.get("card_id"), "title": str(c.get("title") or "")[:30]}
            for c in (trimmed.get("cards") or [])[:3]
            if isinstance(c, dict)
        ],
        "actions": [
            {"action_id": a.get("action_id"), "text": str(a.get("text") or "")[:30]}
            for a in (trimmed.get("actions") or [])[:3]
            if isinstance(a, dict)
        ],
    }
    return json.dumps(minimal, ensure_ascii=False)


def _call_deepseek_briefing(
    digest: dict[str, Any],
    *,
    llm_caller: Callable[[dict[str, Any]], dict[str, Any] | str] | None = None,
) -> dict[str, Any] | None:
    try:
        if llm_caller is not None:
            raw_out = llm_caller(digest)
            if isinstance(raw_out, dict):
                return raw_out
            content = str(raw_out or "").strip()
        else:
            base_url = (os.getenv("QC_AI_BASE_URL") or os.getenv("CHAT_AI_API_URL") or "").strip().rstrip("/")
            api_key = (os.getenv("QC_AI_API_KEY") or os.getenv("CHAT_AI_API_KEY") or "").strip()
            model = (os.getenv("QC_AI_MODEL") or os.getenv("CHAT_AI_MODEL") or "").strip()
            if not (base_url and api_key and model):
                return None
            digest_text = _fit_digest_json(digest, 3000)
            prompt = (
                "你是电商运营总监，请基于以下脱敏后的经营归因摘要与客服痛点，输出可直接指导今日行动的中文深度研判。\n"
                "严格要求：\n"
                "1. 每条判断必须引用输入中的真实店名、商品或数字，严禁编造或输出空洞套话。\n"
                "2. findings 每项尽量通过 ref_card_id 引用输入 cards 中的 card_id（或用 shop_idx 引用 shops 中的 shop_idx）。\n"
                "3. priorities 每项尽量通过 ref_action_id 引用输入 actions 中的 action_id（或用 shop_idx）。\n"
                "4. 只输出严格 JSON（不要 Markdown 代码块）：\n"
                '{"verdict":"一句话核心研判","findings":[{"kind":"negative|warning|positive|neutral","title":"短标题","metric":"关键数字","detail":"一句话归因","ref_card_id":"...","shop_idx":null}],'
                '"priorities":[{"priority":"P0|P1|P2","text":"可执行动作","ref_action_id":"...","shop_idx":null}]}\n\n'
                f"经营摘要：\n{digest_text}"
            )
            body = json.dumps(
                {
                    "model": model,
                    "temperature": 0.2,
                    "messages": [
                        {
                            "role": "system",
                            "content": "你是精准务实的电商经营分析专家，只输出严格 JSON。",
                        },
                        {"role": "user", "content": prompt},
                    ],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            endpoint = (
                base_url
                if base_url.endswith("/chat/completions")
                else f"{base_url}/chat/completions"
            )
            req = Request(
                endpoint,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                method="POST",
            )
            with urlopen(req, timeout=25) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            content = str(raw["choices"][0]["message"]["content"] or "").strip()

        if content.startswith("```"):
            content = re.sub(
                r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE
            ).strip()
        parsed = json.loads(content)
        return parsed if isinstance(parsed, dict) else None
    except (HTTPError, URLError, ValueError, TimeoutError, OSError, KeyError, IndexError, TypeError):
        return None


def _resolve_ai_targets(
    parsed: dict[str, Any],
    cards: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    valid_shop_idxs: set[int],
) -> dict[str, Any] | None:
    if not isinstance(parsed, dict):
        return None
    verdict = _scrub_pii(str(parsed.get("verdict") or ""))[:260]
    raw_findings = parsed.get("findings") if isinstance(parsed.get("findings"), list) else []
    raw_priorities = parsed.get("priorities") if isinstance(parsed.get("priorities"), list) else []
    if not verdict and not raw_findings:
        return None

    card_targets = {
        str(c["card_id"]): c.get("target") for c in cards if c.get("card_id")
    }
    action_targets = {
        str(a["action_id"]): a.get("target") for a in actions if a.get("action_id")
    }
    valid_kinds = {"negative", "warning", "positive", "neutral"}
    valid_prios = {"P0", "P1", "P2"}

    findings: list[dict[str, Any]] = []
    for item in raw_findings[:4]:
        if not isinstance(item, dict):
            continue
        title = _scrub_pii(str(item.get("title") or ""))[:80]
        if not title:
            continue
        ref_card_id = item.get("ref_card_id")
        shop_idx = item.get("shop_idx")
        target: dict[str, Any] | None = None
        if isinstance(ref_card_id, str) and ref_card_id in card_targets:
            target = copy.deepcopy(card_targets[ref_card_id])
        elif isinstance(shop_idx, int) and not isinstance(shop_idx, bool) and shop_idx in valid_shop_idxs:
            target = {"type": "store", "key": shop_idx}
        kind = str(item.get("kind") or "neutral")
        findings.append(
            {
                "kind": kind if kind in valid_kinds else "neutral",
                "title": title,
                "metric": _scrub_pii(str(item.get("metric") or ""))[:32],
                "detail": _scrub_pii(str(item.get("detail") or ""))[:180],
                "target": target,
            }
        )

    priorities: list[dict[str, Any]] = []
    for item in raw_priorities[:4]:
        if not isinstance(item, dict):
            continue
        text = _scrub_pii(str(item.get("text") or ""))[:180]
        if not text:
            continue
        ref_action_id = item.get("ref_action_id")
        ref_card_id = item.get("ref_card_id")
        shop_idx = item.get("shop_idx")
        target = None
        if isinstance(ref_action_id, str) and ref_action_id in action_targets:
            target = copy.deepcopy(action_targets[ref_action_id])
        elif isinstance(ref_card_id, str) and ref_card_id in card_targets:
            target = copy.deepcopy(card_targets[ref_card_id])
        elif isinstance(shop_idx, int) and not isinstance(shop_idx, bool) and shop_idx in valid_shop_idxs:
            target = {"type": "store", "key": shop_idx}
        prio = str(item.get("priority") or "P1")
        priorities.append(
            {
                "priority": prio if prio in valid_prios else "P1",
                "text": text,
                "target": target,
            }
        )

    return {"verdict": verdict, "findings": findings, "priorities": priorities}


def _read_cache(store: Any, cache_key: str) -> dict[str, Any] | None:
    try:
        with closing(store.connect()) as db:
            row = db.execute(
                "SELECT * FROM shop_insight_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        return dict(row) if row else None
    except sqlite3.Error:
        return None


def _write_cache(
    store: Any,
    *,
    cache_key: str,
    mode: str,
    day: str,
    module: str,
    scope_hash: str,
    data_fingerprint: str,
    model: str,
    payload: dict[str, Any],
) -> str:
    now = _now_iso()
    with closing(store.connect()) as db, db:
        ensure_insight_cache_table(db)
        db.execute(
            """
            INSERT INTO shop_insight_cache(
                cache_key, mode, day, module, scope_hash,
                data_fingerprint, model, payload_json, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(cache_key) DO UPDATE SET
                scope_hash=excluded.scope_hash,
                data_fingerprint=excluded.data_fingerprint,
                model=excluded.model,
                payload_json=excluded.payload_json,
                updated_at=excluded.updated_at
            """,
            (
                cache_key,
                mode,
                day,
                module,
                scope_hash,
                data_fingerprint,
                model,
                json.dumps(payload, ensure_ascii=False),
                now,
                now,
            ),
        )
    return now


def _compute_deterministic(
    store: Any,
    chat_store: Any,
    *,
    mode: str,
    day: str,
    module: InsightModule,
    platform: str,
    team: str,
    allowed_shops: set[str] | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    dash = dashboard(store, mode, day, platform, team, allowed_shops=allowed_shops)
    if mode == "real":
        shop_names = {_shop_key(s): str(s.get("name") or "") for s in dash["shops"] if _shop_key(s)}
        chat_ctx = _query_chat_signals(
            chat_store, day, sorted(shop_names.keys()), shop_names
        )
    else:
        chat_ctx = _empty_chat_ctx()
    det = _BUILDERS[module](dash, chat_ctx)
    return dash, chat_ctx, det


def _fingerprint(det: dict[str, Any]) -> str:
    raw = json.dumps(
        {
            "headline": det["headline"],
            "cards": det["cards"],
            "breakdown": det["breakdown"],
            "chat_signals": det["chat_signals"],
            "actions": det["actions"],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _compose_response(
    *,
    module: InsightModule,
    day: str,
    mode: str,
    scope_label: str,
    det: dict[str, Any],
    ai: dict[str, Any],
) -> dict[str, Any]:
    return {
        "module": module,
        "day": day,
        "mode": mode,
        "scope_label": scope_label,
        "headline": det["headline"],
        "cards": det["cards"],
        "breakdown": det["breakdown"],
        "chat_signals": det["chat_signals"],
        "actions": det["actions"],
        "ai": ai,
    }


def _generate_and_cache_ai(
    store: Any,
    *,
    cache_key: str,
    mode: str,
    day: str,
    module: InsightModule,
    scope_hash: str,
    scope_label: str,
    data_fp: str,
    det: dict[str, Any],
    dash: dict[str, Any],
    chat_ctx: dict[str, Any],
    llm_caller: Callable[[dict[str, Any]], dict[str, Any] | str] | None,
    configured: bool,
    expected_gen: int | None = None,
) -> dict[str, Any]:
    digest = _build_ai_digest(
        module=module,
        day=day,
        scope_label=scope_label,
        det=det,
        dash=dash,
        chat_ctx=chat_ctx,
    )
    parsed = _call_deepseek_briefing(digest, llm_caller=llm_caller)
    if parsed is None:
        return _unavailable_ai(configured=configured)
    valid_idxs = {int(s["idx"]) for s in dash["shops"]}
    resolved = _resolve_ai_targets(parsed, det["cards"], det["actions"], valid_idxs)
    if resolved is None:
        return _unavailable_ai(configured=configured)
    model_name = (
        (os.getenv("QC_AI_MODEL") or os.getenv("CHAT_AI_MODEL") or "").strip()
        or ("custom" if llm_caller else "deepseek-chat")
    )
    # Lock order: always _CACHE_WRITE_LOCK -> _INFLIGHT_LOCK so stale workers
    # never overwrite a newer generation's cache row.
    with _CACHE_WRITE_LOCK:
        if expected_gen is not None:
            with _INFLIGHT_LOCK:
                if _GENERATIONS.get(cache_key, 0) != expected_gen:
                    return _unavailable_ai(configured=configured)
        try:
            updated_at = _write_cache(
                store,
                cache_key=cache_key,
                mode=mode,
                day=day,
                module=module,
                scope_hash=scope_hash,
                data_fingerprint=data_fp,
                model=model_name,
                payload=resolved,
            )
        except sqlite3.Error:
            _log.warning(
                "Failed to persist insight cache for %s/%s/%s",
                mode,
                day,
                module,
                exc_info=True,
            )
            return _unavailable_ai(configured=configured)
    return {
        "status": "ready",
        "configured": configured,
        "model": model_name,
        "updated_at": updated_at,
        **resolved,
    }


def get_module_insights(
    store: Any,
    chat_store: Any,
    *,
    mode: str,
    day: str,
    module: InsightModule,
    platform: str = "",
    team: str = "",
    allowed_shops: set[str] | None = None,
    trigger_ai: bool = True,
    llm_caller: Callable[[dict[str, Any]], dict[str, Any] | str] | None = None,
) -> dict[str, Any]:
    scope_lbl = _scope_label(platform, team)
    dash, chat_ctx, det = _compute_deterministic(
        store,
        chat_store,
        mode=mode,
        day=day,
        module=module,
        platform=platform,
        team=team,
        allowed_shops=allowed_shops,
    )
    if mode != "real":
        return _compose_response(
            module=module,
            day=day,
            mode=mode,
            scope_label=scope_lbl,
            det=det,
            ai=_unavailable_ai(configured=False),
        )

    configured = bool(llm_caller is not None or ai_configured())
    cache_key, scope_hash = _scope_keys(
        mode=mode,
        day=day,
        module=module,
        platform=platform,
        team=team,
        allowed_shops=allowed_shops,
    )
    data_fp = _fingerprint(det)
    cached = _read_cache(store, cache_key)
    if cached and cached.get("data_fingerprint") == data_fp:
        try:
            raw_payload = json.loads(cached["payload_json"])
            valid_idxs = {int(s["idx"]) for s in dash["shops"]}
            resolved = _resolve_ai_targets(raw_payload, det["cards"], det["actions"], valid_idxs)
            if resolved is not None:
                return _compose_response(
                    module=module,
                    day=day,
                    mode=mode,
                    scope_label=scope_lbl,
                    det=det,
                    ai={
                        "status": "ready",
                        "configured": configured,
                        "model": cached.get("model") or "",
                        "updated_at": cached.get("updated_at") or "",
                        **resolved,
                    },
                )
        except ValueError:
            pass

    if trigger_ai and configured:
        now_mono = time.monotonic()
        should_start = False
        in_cooldown = False
        gen = 0
        with _INFLIGHT_LOCK:
            if cache_key in _INFLIGHT:
                should_start = False
            elif _FAILED_UNTIL.get(cache_key, 0.0) > now_mono:
                in_cooldown = True
            else:
                gen = _GENERATIONS.get(cache_key, 0)
                _INFLIGHT.add(cache_key)
                should_start = True
        if in_cooldown:
            return _compose_response(
                module=module,
                day=day,
                mode=mode,
                scope_label=scope_lbl,
                det=det,
                ai=_unavailable_ai(configured=True),
            )
        if should_start:
            def _bg_worker(worker_gen: int = gen) -> None:
                ok = False
                try:
                    ai_res = _generate_and_cache_ai(
                        store,
                        cache_key=cache_key,
                        mode=mode,
                        day=day,
                        module=module,
                        scope_hash=scope_hash,
                        scope_label=scope_lbl,
                        data_fp=data_fp,
                        det=det,
                        dash=dash,
                        chat_ctx=chat_ctx,
                        llm_caller=llm_caller,
                        configured=configured,
                        expected_gen=worker_gen,
                    )
                    ok = ai_res.get("status") == "ready"
                except Exception:
                    _log.warning(
                        "Background insight generation failed for %s/%s/%s",
                        mode,
                        day,
                        module,
                        exc_info=True,
                    )
                    ok = False
                finally:
                    with _INFLIGHT_LOCK:
                        if _GENERATIONS.get(cache_key, 0) == worker_gen:
                            if ok:
                                _FAILED_UNTIL.pop(cache_key, None)
                            else:
                                _FAILED_UNTIL[cache_key] = (
                                    time.monotonic() + _FAILURE_COOLDOWN_SECONDS
                                )
                        _INFLIGHT.discard(cache_key)

            threading.Thread(target=_bg_worker, daemon=True).start()
        return _compose_response(
            module=module,
            day=day,
            mode=mode,
            scope_label=scope_lbl,
            det=det,
            ai=_generating_ai(),
        )

    return _compose_response(
        module=module,
        day=day,
        mode=mode,
        scope_label=scope_lbl,
        det=det,
        ai=_unavailable_ai(configured=configured),
    )


def refresh_module_insights(
    store: Any,
    chat_store: Any,
    *,
    mode: str,
    day: str,
    module: InsightModule,
    platform: str = "",
    team: str = "",
    allowed_shops: set[str] | None = None,
    llm_caller: Callable[[dict[str, Any]], dict[str, Any] | str] | None = None,
) -> dict[str, Any]:
    scope_lbl = _scope_label(platform, team)
    dash, chat_ctx, det = _compute_deterministic(
        store,
        chat_store,
        mode=mode,
        day=day,
        module=module,
        platform=platform,
        team=team,
        allowed_shops=allowed_shops,
    )
    configured = bool(mode == "real" and (llm_caller is not None or ai_configured()))
    if not configured:
        return _compose_response(
            module=module,
            day=day,
            mode=mode,
            scope_label=scope_lbl,
            det=det,
            ai=_unavailable_ai(configured=False),
        )

    cache_key, scope_hash = _scope_keys(
        mode=mode,
        day=day,
        module=module,
        platform=platform,
        team=team,
        allowed_shops=allowed_shops,
    )
    with _INFLIGHT_LOCK:
        refresh_gen = _GENERATIONS.get(cache_key, 0) + 1
        _GENERATIONS[cache_key] = refresh_gen
    data_fp = _fingerprint(det)
    ai = _generate_and_cache_ai(
        store,
        cache_key=cache_key,
        mode=mode,
        day=day,
        module=module,
        scope_hash=scope_hash,
        scope_label=scope_lbl,
        data_fp=data_fp,
        det=det,
        dash=dash,
        chat_ctx=chat_ctx,
        llm_caller=llm_caller,
        configured=True,
        expected_gen=refresh_gen,
    )
    if ai.get("status") == "ready":
        with _INFLIGHT_LOCK:
            if _GENERATIONS.get(cache_key, 0) == refresh_gen:
                _FAILED_UNTIL.pop(cache_key, None)
    return _compose_response(
        module=module,
        day=day,
        mode=mode,
        scope_label=scope_lbl,
        det=det,
        ai=ai,
    )
