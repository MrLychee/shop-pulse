"""Tests for deterministic 6-module shop insights, chat_qc linkage, and cached AI briefings."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.chat_store import ChatStore
from app.main import create_app
from app.shop_ingest import (
    ShopDailyReportPayload,
    ShopMetricsPayload,
    ShopProductPayload,
    ShopReviewPayload,
)
from app.storage import Store

DAY = "2026-12-25"
PREV_DAY = "2026-12-24"
TWO_DAYS_AGO = "2026-12-23"


def _seed_real_store(db_path: Path, data_dir: Path) -> Store:
    store = Store(db_path, data_dir, include_demo=True)
    store.initialize()

    # Day 1 (2026-12-23)
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=TWO_DAYS_AGO,
            shop_key="pdd:1",
            shop_id="1",
            name="泡澡桶一号店",
            platform="拼多多",
            team="一组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=5000.0,
                orders=50,
                buyers=48,
                visitors=1000,
                ad=800.0,
                adRevenue=3200.0,
                refund=500.0,
                score="4.8 / 5",
                score_value=4.8,
            ),
            products=[
                ShopProductPayload(id="p100", title="加厚折叠泡澡桶", value=1200.0, qty=12, uv=300),
            ],
        ),
        node_id="test-node",
    )
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=TWO_DAYS_AGO,
            shop_key="tmall:2",
            shop_id="2",
            name="天猫旗舰二号店",
            platform="天猫",
            team="二组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=4000.0,
                orders=40,
                buyers=38,
                visitors=800,
                ad=500.0,
                adRevenue=2500.0,
                refund=300.0,
                score="4.9 / 5",
                score_value=4.9,
            ),
        ),
        node_id="test-node",
    )

    # Day 2 (2026-12-24) - includes intentional score glitch on douyin:3 (score=5 -> 84)
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=PREV_DAY,
            shop_key="pdd:1",
            shop_id="1",
            name="泡澡桶一号店",
            platform="拼多多",
            team="一组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=6000.0,
                orders=60,
                buyers=58,
                visitors=1200,
                ad=1000.0,
                adRevenue=3500.0,
                refund=600.0,
                score="4.8 / 5",
                score_value=4.8,
            ),
            products=[
                ShopProductPayload(id="p100", title="加厚折叠泡澡桶", value=1000.0, qty=10, uv=280),
                ShopProductPayload(id="p101", title="保温浴桶大号", value=600.0, qty=6, uv=200),
            ],
        ),
        node_id="test-node",
    )
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=PREV_DAY,
            shop_key="tmall:2",
            shop_id="2",
            name="天猫旗舰二号店",
            platform="天猫",
            team="二组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=3500.0,
                orders=35,
                buyers=34,
                visitors=700,
                ad=400.0,
                adRevenue=2200.0,
                refund=280.0,
                score="4.9 / 5",
                score_value=4.9,
            ),
        ),
        node_id="test-node",
    )
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=PREV_DAY,
            shop_key="douyin:3",
            shop_id="3",
            name="抖音卫浴三号店",
            platform="抖音",
            team="一组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=1000.0,
                orders=10,
                buyers=10,
                visitors=200,
                ad=100.0,
                adRevenue=500.0,
                refund=100.0,
                score="5 / 100",
                score_value=5.0,
            ),
        ),
        node_id="test-node",
    )

    # Day 3 (2026-12-25) - rich metrics + partial missing shop (partial:4)
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=DAY,
            shop_key="pdd:1",
            shop_id="1",
            name="泡澡桶一号店",
            platform="拼多多",
            team="一组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=3000.0,  # -50% sharp drop, high-sales pressured
                orders=30,
                buyers=28,
                visitors=1100,
                ad=1200.0,
                adRevenue=2400.0,
                refund=1100.0,  # 36.7% refund rate vs 10% prev day
                score="4.5 / 5",
                score_value=4.5,
                adDetail=[
                    # high ROI >= 4: cost 100, net 500 -> ROI 5.0
                    {"id": "p100", "title": "高ROI爆款计划", "cost": 100.0, "net": 500.0, "gross": 600.0, "click": 200},
                    # solid 2 <= ROI < 4: cost 200, net 600 -> ROI 3.0
                    {"id": "p101", "title": "达标稳投计划", "cost": 200.0, "net": 600.0, "gross": 700.0, "click": 180},
                    # low ROI 0 < ROI < 2: cost 300, net 450 -> ROI 1.5
                    {"id": "p102", "title": "低效预警计划", "cost": 300.0, "net": 450.0, "gross": 500.0, "click": 150},
                    # zero net burn: cost 400, net 0
                    {"id": "p103", "title": "空烧零成交计划", "cost": 400.0, "net": 0.0, "gross": 0.0, "click": 90},
                    # missing cost row (should be ignored for cost tiers)
                    {"id": "p104", "title": "无花费汇总", "cost": None, "net": 300.0, "gross": 300.0, "click": 50},
                ],
            ),
            products=[
                ShopProductPayload(id="p100", title="加厚折叠泡澡桶", value=1400.0, qty=14, uv=320, age=30),
                ShopProductPayload(id="p101", title="保温浴桶大号", value=250.0, qty=2, uv=150, age=20),  # drop -58%
                ShopProductPayload(id="p102", title="高流低转漏水款", value=0.0, qty=0, uv=180, age=15),
                ShopProductPayload(id="p103", title="付费拖累款", value=100.0, qty=1, uv=60, spend=220.0, adNet=0.0, age=15),
            ],
            reviews=[
                ShopReviewPayload(
                    at=f"{DAY} 10:00:00",
                    title="加厚折叠泡澡桶",
                    id="p100",
                    text="收到货有刺鼻异味，而且边角有点漏水，联系13812345678没回应",
                    level=1,
                ),
                ShopReviewPayload(
                    at=f"{DAY} 12:00:00",
                    title="保温浴桶大号",
                    id="p101",
                    text="质量不错",
                    level=5,
                ),
            ],
        ),
        node_id="test-node",
    )
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=DAY,
            shop_key="tmall:2",
            shop_id="2",
            name="天猫旗舰二号店",
            platform="天猫",
            team="二组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=5250.0,  # +50% grower
                orders=50,
                buyers=48,
                visitors=1050,
                ad=500.0,
                adRevenue=2600.0,
                refund=260.0,  # 5%
                score="4.9 / 5",
                score_value=4.9,
                adDetail=[
                    {"id": "tmall-total-ad", "title": "天猫全店推广汇总", "cost": 150.0, "net": 750.0, "gross": 900.0, "click": 400},
                ],
            ),
            products=[
                ShopProductPayload(id="t200", title="婴儿折叠浴盆", value=2000.0, qty=20, uv=400, age=25),
            ],
            reviews=[
                ShopReviewPayload(
                    at=f"{DAY} 11:00:00",
                    title="婴儿折叠浴盆",
                    id="t200",
                    text="星级待核",
                    level=None,
                ),
            ],
        ),
        node_id="test-node",
    )
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=DAY,
            shop_key="douyin:3",
            shop_id="3",
            name="抖音卫浴三号店",
            platform="抖音",
            team="一组",
            state="完整",
            metrics=ShopMetricsPayload(
                sales=1200.0,
                orders=12,
                buyers=12,
                visitors=240,
                ad=100.0,
                adRevenue=150.0,  # ROI 1.5
                refund=120.0,
                score="84 / 100",
                score_value=84.0,  # glitch jump from 5 -> 84 (+79)
            ),
        ),
        node_id="test-node",
    )
    # Shop with mostly missing fields (must not crash any module!)
    store.upsert_shop_report(
        ShopDailyReportPayload(
            day=DAY,
            shop_key="pdd:4",
            shop_id="4",
            name="待采四号店",
            platform="拼多多",
            team="二组",
            state="部分",
            status_note="部分模块缺字段",
            metrics=ShopMetricsPayload(sales=None, orders=None, ad=None, refund=None),
        ),
        node_id="test-node",
    )
    return store


def _seed_chat_store(chat_db_path: Path) -> ChatStore:
    cs = ChatStore(chat_db_path)
    cs.initialize()
    payloads = [
        # 2026-12-23 pdd:1 buyer pain: 漏水 + 异味 + phone + address PII
        {
            "shop_key": "pdd:1",
            "platform": "pdd",
            "shop_name": "泡澡桶一号店",
            "business_day": TWO_DAYS_AGO,
            "conversations": [
                {
                    "conversation_id": "c1",
                    "agent_nicks": ["客服小李"],
                    "messages": [
                        {
                            "msg_id": "m1",
                            "raw_role": "buyer",
                            "display_text": "这个桶拆开有刺鼻异味，加水还漏水！我电话13900139000",
                        },
                        {
                            "msg_id": "m2",
                            "raw_role": "buyer",
                            "display_text": "收件人: 张三 手机号码: 13800138000 详细地址: 浙江省杭州市西湖区文三路99号A座101室 不要放驿站否则投诉",
                        },
                        {
                            "msg_id": "m3",
                            "raw_role": "agent",
                            "display_text": "不好意思我这边没办法处理",
                        },
                    ],
                },
            ],
        },
        # 2026-12-25 pdd:1 buyer pain: 漏水 + P0 complaint
        {
            "shop_key": "pdd:1",
            "platform": "pdd",
            "shop_name": "泡澡桶一号店",
            "business_day": DAY,
            "conversations": [
                {
                    "conversation_id": "c2",
                    "agent_nicks": ["客服小张"],
                    "messages": [
                        {
                            "msg_id": "m1",
                            "raw_role": "buyer",
                            "display_text": "又漏水了我要投诉你们，退货退款！",
                        },
                    ],
                },
            ],
        },
        # 2026-12-24 tmall:2 buyer pain: 色差错发 + P1
        {
            "shop_key": "tmall:2",
            "platform": "tmall",
            "shop_name": "天猫旗舰二号店",
            "business_day": PREV_DAY,
            "conversations": [
                {
                    "conversation_id": "c3",
                    "agent_nicks": ["客服王芳"],
                    "messages": [
                        {
                            "msg_id": "m1",
                            "raw_role": "buyer",
                            "display_text": "发错颜色了，而且少件，怎么处理？",
                        },
                    ],
                },
            ],
        },
        # 2026-12-20 (outside 3-day window 12-23..12-25, must NOT be counted!)
        {
            "shop_key": "pdd:1",
            "platform": "pdd",
            "shop_name": "泡澡桶一号店",
            "business_day": "2026-12-20",
            "conversations": [
                {
                    "conversation_id": "c_old",
                    "agent_nicks": ["客服老王"],
                    "messages": [
                        {
                            "msg_id": "m1",
                            "raw_role": "buyer",
                            "display_text": "严重破损异味漏水",
                        },
                    ],
                },
            ],
        },
    ]
    from app.chat_store import ChatSessionsUploadPayload

    for p in payloads:
        cs.upsert_sessions(ChatSessionsUploadPayload.model_validate(p))

    convs = cs.load_conversations_with_messages()
    by_cid = {c["conversation_id"]: c["id"] for c in convs}
    cs.upsert_analyses(
        [
            {
                "conversation_pk": by_cid["c1"],
                "risk_level": "P1",
                "issue_tags": ["裸拒/无效拒绝"],
                "summary": "买家反映异味漏水，客服裸拒未跟进",
                "buyer_quote": "这个桶拆开有刺鼻异味，加水还漏水！我电话13900139000",
                "engine": "ai",
            },
            {
                "conversation_pk": by_cid["c2"],
                "risk_level": "P0",
                "issue_tags": ["情绪升级/投诉风险", "态度不当/不当引导"],
                "summary": "漏水引发投诉退货升级",
                "buyer_quote": "又漏水了我要投诉你们，退货退款！",
                "engine": "ai",
            },
            {
                "conversation_pk": by_cid["c3"],
                "risk_level": "P1",
                "issue_tags": ["答非所问/乱回复"],
                "summary": "发错颜色少件未及时核实",
                "buyer_quote": "发错颜色了，而且少件，怎么处理？",
                "engine": "ai",
            },
            {
                "conversation_pk": by_cid["c_old"],
                "risk_level": "P0",
                "issue_tags": ["态度不当/不当引导"],
                "summary": "窗口外历史会话",
                "buyer_quote": "严重破损异味漏水",
                "engine": "ai",
            },
        ],
        preserve_ai=False,
    )
    return cs


@pytest.fixture()
def env(tmp_path):
    data_dir = Path(__file__).resolve().parents[1] / "data"
    store = _seed_real_store(tmp_path / "shop.sqlite3", data_dir)
    chat_store = _seed_chat_store(tmp_path / "chat_qc.sqlite3")
    return store, chat_store, tmp_path


MODULES = ("stores", "products", "ads", "refunds", "reputation", "tasks")


@pytest.mark.parametrize("module", MODULES)
def test_all_six_modules_schema_and_partial_missing(env, module):
    from app.shop_insights import get_module_insights

    store, chat_store, _ = env
    res = get_module_insights(
        store, chat_store, mode="real", day=DAY, module=module, trigger_ai=False
    )
    for key in (
        "module",
        "day",
        "mode",
        "scope_label",
        "headline",
        "cards",
        "breakdown",
        "chat_signals",
        "actions",
        "ai",
    ):
        assert key in res
    assert res["module"] == module
    assert res["day"] == DAY
    assert res["mode"] == "real"
    assert isinstance(res["headline"], str) and res["headline"]
    assert isinstance(res["cards"], list) and len(res["cards"]) >= 1
    assert isinstance(res["breakdown"], dict) and "items" in res["breakdown"]
    assert isinstance(res["chat_signals"], list)
    assert isinstance(res["actions"], list) and len(res["actions"]) >= 1
    assert res["ai"]["status"] == "unavailable"
    # Ensure every card has stable card_id and actions have action_id
    assert all(c.get("card_id") for c in res["cards"])
    assert all(a.get("action_id") for a in res["actions"])


def test_ads_four_tiers_and_stop_loss_saving(env):
    from app.shop_insights import get_module_insights

    store, chat_store, _ = env
    res = get_module_insights(
        store, chat_store, mode="real", day=DAY, module="ads", trigger_ai=False
    )
    bd = res["breakdown"]
    by_label = {item["label"]: item for item in bd["items"]}
    # pdd:1 has 4 cost>0 plans + tmall:2 has 1 cost>0 plan (ROI 5.0)
    assert by_label["高 ROI 可加投"]["count"] == 2
    assert by_label["高 ROI 可加投"]["amount"] == pytest.approx(250.0)
    assert by_label["达标稳投"]["count"] == 1
    assert by_label["达标稳投"]["amount"] == pytest.approx(200.0)
    assert by_label["低效预警"]["count"] == 1
    assert by_label["低效预警"]["amount"] == pytest.approx(300.0)
    assert by_label["零净成交空烧"]["count"] == 1
    assert by_label["零净成交空烧"]["amount"] == pytest.approx(400.0)
    # Recoverable waste = zero-net (400) + low-ROI (300) = 700
    assert bd["zero_net_cost"] == pytest.approx(400.0)
    assert bd["low_roi_cost"] == pytest.approx(300.0)
    assert bd["stop_loss_saving"] == pytest.approx(700.0)
    # Action references ads tab 2 and states ¥700
    assert any(
        a.get("target") == {"type": "ads", "tab": 2} and "700" in a["text"]
        for a in res["actions"]
    )


def test_refunds_and_reputation_chat_qc_three_day_and_glitch_filter(env):
    from app.shop_insights import get_module_insights

    store, chat_store, _ = env
    # Full scope sees pdd:1 (漏水 x2, 异味 x1) and tmall:2 (色差错发 x1), excludes 2026-12-20
    refunds = get_module_insights(
        store, chat_store, mode="real", day=DAY, module="refunds", trigger_ai=False
    )
    themes = {s["theme"]: s for s in refunds["chat_signals"]}
    assert "漏水" in themes and themes["漏水"]["count"] == 2
    assert "异味" in themes and themes["异味"]["count"] == 1
    assert "破损" not in themes  # only in 2026-12-20 outside 3-day window!
    assert "色差错发" in themes and themes["色差错发"]["count"] == 1
    assert themes["漏水"]["chats_url"].startswith("/chats?risk=high&q=")
    # Check refund anomaly detected on pdd:1 (36.7% vs 10%)
    assert any("泡澡桶一号店" in c["title"] for c in refunds["cards"])

    # Scoped to pdd:1 -> excludes tmall:2 themes
    pdd_refunds = get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="refunds",
        allowed_shops={"pdd:1"},
        trigger_ai=False,
    )
    pdd_themes = {s["theme"] for s in pdd_refunds["chat_signals"]}
    assert "漏水" in pdd_themes and "异味" in pdd_themes
    assert "色差错发" not in pdd_themes

    # Reputation: score glitch on douyin:3 (5 -> 84) MUST be ignored; P0/P1 counts strictly scoped
    rep = get_module_insights(
        store, chat_store, mode="real", day=DAY, module="reputation", trigger_ai=False
    )
    assert all("抖音卫浴三号店" not in c["title"] for c in rep["cards"])
    assert any("泡澡桶一号店" in c["title"] for c in rep["cards"])
    # pdd:1 has 1 P0 + 1 P1, tmall:2 has 1 P1 (excludes 2026-12-20 P0)
    assert rep["chat_signals"]
    assert any("P0" in c["detail"] or "P1" in c["detail"] or "风险" in c["title"] for c in rep["cards"])


def test_allowed_shops_cache_isolation(env):
    from app.shop_insights import refresh_module_insights

    store, chat_store, _ = env
    calls: list[dict] = []

    def fake_llm(digest: dict) -> str:
        calls.append(digest)
        names = [s["name"] for s in digest["shops"]]
        return json.dumps(
            {
                "verdict": f"仅分析:{','.join(names)}",
                "findings": [
                    {
                        "kind": "negative",
                        "title": f"发现-{','.join(names)}",
                        "metric": "1",
                        "detail": "ok",
                        "ref_card_id": digest["cards"][0]["card_id"],
                    }
                ],
                "priorities": [
                    {
                        "priority": "P0",
                        "text": f"动作-{','.join(names)}",
                        "ref_action_id": digest["actions"][0]["action_id"],
                    }
                ],
            },
            ensure_ascii=False,
        )

    res_a = refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="refunds",
        allowed_shops={"pdd:1"},
        llm_caller=fake_llm,
    )
    res_b = refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="refunds",
        allowed_shops={"tmall:2"},
        llm_caller=fake_llm,
    )
    assert len(calls) == 2
    assert "泡澡桶一号店" in res_a["ai"]["verdict"]
    assert "天猫旗舰二号店" not in res_a["ai"]["verdict"]
    assert "天猫旗舰二号店" in res_b["ai"]["verdict"]
    assert "泡澡桶一号店" not in res_b["ai"]["verdict"]

    with sqlite3.connect(store.path) as conn:
        rows = conn.execute("SELECT cache_key, scope_hash FROM shop_insight_cache").fetchall()
    assert len(rows) == 2
    assert rows[0][0] != rows[1][0]
    assert rows[0][1] != rows[1][1]

    # Cache hit for operator A does NOT call LLM again and does NOT bleed operator B
    from app.shop_insights import get_module_insights

    hit_a = get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="refunds",
        allowed_shops={"pdd:1"},
        llm_caller=fake_llm,
    )
    assert len(calls) == 2
    assert hit_a["ai"]["status"] == "ready"
    assert "泡澡桶一号店" in hit_a["ai"]["verdict"]
    assert "天猫旗舰二号店" not in hit_a["ai"]["verdict"]


def test_ai_target_whitelist_pii_scrubbing_and_malformed_fallback(env):
    from app.shop_insights import get_module_insights, refresh_module_insights

    store, chat_store, _ = env
    captured_digests: list[str] = []

    def llm_with_mixed_targets(digest: dict) -> str:
        raw_digest = json.dumps(digest, ensure_ascii=False)
        captured_digests.append(raw_digest)
        item_card = next(
            c for c in digest["cards"] if c.get("target", {}).get("type") == "item"
        )
        return json.dumps(
            {
                "verdict": "重点优化高流低转与付费拖累商品",
                "findings": [
                    {
                        "kind": "warning",
                        "title": "合法引用单品卡",
                        "metric": "0",
                        "detail": "保留 item target",
                        "ref_card_id": item_card["card_id"],
                    },
                    {
                        "kind": "negative",
                        "title": "非法卡片和越界店铺",
                        "metric": "99",
                        "detail": "target 应降级为 None",
                        "ref_card_id": "nonexistent_card",
                        "shop_idx": 9999,
                    },
                ],
                "priorities": [
                    {
                        "priority": "P0",
                        "text": "合法动作引用",
                        "ref_action_id": digest["actions"][0]["action_id"],
                    },
                    {
                        "priority": "P1",
                        "text": "非法动作引用",
                        "ref_action_id": "bad_action_id",
                        "shop_idx": 8888,
                    },
                ],
            },
            ensure_ascii=False,
        )

    res = refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="products",
        llm_caller=llm_with_mixed_targets,
    )
    assert res["ai"]["status"] == "ready"
    # Verify PII scrubbing in digest sent to LLM
    joined = "\n".join(captured_digests)
    assert "13812345678" not in joined
    assert "13900139000" not in joined
    assert "13800138000" not in joined
    assert "文三路99号" not in joined
    # Verify whitelist target resolution
    f0, f1 = res["ai"]["findings"]
    assert f0["target"]["type"] == "item"
    assert f1["target"] is None
    p0, p1 = res["ai"]["priorities"]
    assert p0["target"] is not None
    assert p1["target"] is None

    # Verify malformed LLM JSON falls back gracefully without overwriting valid cache
    bad = refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="products",
        llm_caller=lambda _d: "not valid json {{{",
    )
    assert bad["ai"]["status"] == "unavailable"
    assert bad["ai"]["verdict"] == ""
    cached = get_module_insights(
        store, chat_store, mode="real", day=DAY, module="products", trigger_ai=False
    )
    assert cached["ai"]["status"] == "ready"
    assert cached["ai"]["verdict"] == "重点优化高流低转与付费拖累商品"


def test_demo_mode_never_reads_chat_qc_or_calls_llm(env, monkeypatch):
    from app.shop_insights import get_module_insights, refresh_module_insights

    store, chat_store, _ = env
    called = False

    def fail_llm(_d):
        nonlocal called
        called = True
        return "{}"

    # Make chat_store explode if anything tries to access it in demo mode
    class ExplodingChatStore:
        @property
        def db_path(self):
            raise AssertionError("demo mode MUST NOT access chat_qc.sqlite3")

    res_get = get_module_insights(
        store,
        ExplodingChatStore(),
        mode="demo",
        day="2026-12-15",
        module="refunds",
        trigger_ai=True,
        llm_caller=fail_llm,
    )
    res_ref = refresh_module_insights(
        store,
        ExplodingChatStore(),
        mode="demo",
        day="2026-12-15",
        module="reputation",
        llm_caller=fail_llm,
    )
    assert not called
    assert res_get["ai"]["status"] == "unavailable"
    assert res_get["chat_signals"] == []
    assert res_ref["ai"]["status"] == "unavailable"
    assert res_ref["chat_signals"] == []


def test_get_non_blocking_background_generation(env):
    from app.shop_insights import get_module_insights

    store, chat_store, _ = env
    gate = threading.Event()
    started = threading.Event()

    def slow_llm(digest: dict) -> str:
        started.set()
        gate.wait(timeout=3)
        return json.dumps(
            {
                "verdict": "后台线程研判完成",
                "findings": [],
                "priorities": [],
            },
            ensure_ascii=False,
        )

    t0 = time.monotonic()
    first = get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="stores",
        trigger_ai=True,
        llm_caller=slow_llm,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert first["ai"]["status"] == "generating"
    assert started.wait(timeout=2)
    gate.set()

    # Wait briefly for background write to finish and verify cache hit
    deadline = time.monotonic() + 3
    final = None
    while time.monotonic() < deadline:
        final = get_module_insights(
            store,
            chat_store,
            mode="real",
            day=DAY,
            module="stores",
            trigger_ai=False,
        )
        if final["ai"]["status"] == "ready":
            break
        time.sleep(0.05)
    assert final is not None and final["ai"]["status"] == "ready"
    assert final["ai"]["verdict"] == "后台线程研判完成"


def test_http_endpoints_get_and_refresh(tmp_path):
    data_dir = Path(__file__).resolve().parents[1] / "data"
    db_path = tmp_path / "shop.sqlite3"
    _seed_real_store(db_path, data_dir)
    _seed_chat_store(tmp_path / "chat_qc.sqlite3")

    app = create_app(db_path, data_dir=data_dir, auth_enabled=False)
    app.state.insight_llm_caller = lambda digest: json.dumps(
        {
            "verdict": f"接口研判-{digest['module']}",
            "findings": [
                {
                    "kind": "negative",
                    "title": "接口发现",
                    "metric": "¥700",
                    "detail": "止损",
                    "ref_card_id": digest["cards"][0]["card_id"],
                }
            ],
            "priorities": [
                {
                    "priority": "P0",
                    "text": "接口动作",
                    "ref_action_id": digest["actions"][0]["action_id"],
                }
            ],
        },
        ensure_ascii=False,
    )

    with TestClient(app) as client:
        # Refresh endpoint executes synchronously and populates cache
        r_ref = client.post(
            f"/api/real/{DAY}/insights/refresh",
            json={"module": "ads", "platform": "", "team": ""},
        )
        assert r_ref.status_code == 200
        body = r_ref.json()
        assert body["module"] == "ads"
        assert body["ai"]["status"] == "ready"
        assert body["ai"]["verdict"] == "接口研判-ads"
        assert body["breakdown"]["stop_loss_saving"] == pytest.approx(700.0)

        # GET endpoint hits cache immediately
        r_get = client.get(f"/api/real/{DAY}/insights", params={"module": "ads"})
        assert r_get.status_code == 200
        assert r_get.json()["ai"]["status"] == "ready"
        assert r_get.json()["ai"]["verdict"] == "接口研判-ads"

        # Invalid module returns 422
        assert (
            client.get(f"/api/real/{DAY}/insights", params={"module": "invalid"}).status_code
            == 422
        )
        # Demo GET returns unavailable and empty chat_signals
        r_demo = client.get(
            "/api/demo/2026-12-15/insights", params={"module": "refunds"}
        )
        assert r_demo.status_code == 200
        assert r_demo.json()["ai"]["status"] == "unavailable"
        assert r_demo.json()["chat_signals"] == []


def test_fit_digest_json_preserves_valid_json_under_limit():
    from app.shop_insights import _fit_digest_json

    huge_digest = {
        "module": "stores",
        "day": DAY,
        "scope_label": "全平台 · 全部组",
        "headline": "大盘波动说明" * 30,
        "cards": [
            {
                "card_id": f"c_{i}",
                "kind": "negative",
                "title": f"卡片标题{i}-" + ("长文本" * 15),
                "metric": f"-{i}%",
                "detail": "详细归因内容" * 25,
                "target": {"type": "store", "key": i},
            }
            for i in range(3)
        ],
        "actions": [
            {
                "action_id": f"a_{i}",
                "priority": "P0",
                "text": f"动作建议{i}-" + ("执行步骤" * 20),
            }
            for i in range(3)
        ],
        "chat_signals": [
            {
                "theme": f"痛点{i}",
                "count": 10 + i,
                "shops": [f"店铺名{j}" for j in range(6)],
                "chats_url": f"/chats?risk=high&q=t{i}",
            }
            for i in range(6)
        ],
        "sample_chat_quotes": ["买家反馈原话内容" * 12 for _ in range(5)],
        "shops": [
            {
                "shop_idx": i,
                "name": f"测试长名称旗舰店铺第{i}号店",
                "platform": "拼多多",
                "sales": 12345.67,
                "change": -12.3,
                "ad": 1234.56,
                "refund": 345.67,
                "score": "4.8 / 5",
            }
            for i in range(15)
        ],
    }
    fitted = _fit_digest_json(huge_digest, 3000)
    assert len(fitted) <= 3000
    parsed = json.loads(fitted)
    assert parsed["module"] == "stores"
    assert [c["card_id"] for c in parsed["cards"]] == ["c_0", "c_1", "c_2"]
    assert [a["action_id"] for a in parsed["actions"]] == ["a_0", "a_1", "a_2"]
    # Input digest must not be mutated
    assert len(huge_digest["sample_chat_quotes"]) == 5


def test_read_cache_is_read_only_and_degrades_on_sqlite_error(tmp_path):
    from app.shop_insights import _read_cache

    db_path = tmp_path / "shop.sqlite3"
    data_dir = Path(__file__).resolve().parents[1] / "data"
    store = _seed_real_store(db_path, data_dir)

    # Table already exists after Store.initialize()
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='shop_insight_cache'"
        ).fetchone()
    assert row is not None

    # Hold an exclusive write lock on a separate connection; _read_cache must NOT open a write txn
    # and on locked/missing table must degrade cleanly to None instead of raising OperationalError.
    lock_conn = sqlite3.connect(db_path, timeout=0.1, isolation_level=None)
    lock_conn.execute("BEGIN EXCLUSIVE")
    try:
        assert _read_cache(store, "missing_key") is None
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()

    # Missing table also degrades cleanly to None
    empty_db = tmp_path / "empty.sqlite3"
    empty_store = Store(empty_db, data_dir, include_demo=False)
    with sqlite3.connect(empty_db) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER)")
    assert _read_cache(empty_store, "any_key") is None


def test_pii_scrubbing_extended_variants_and_sample_quotes(tmp_path):
    from app.chat_store import ChatSessionsUploadPayload
    from app.shop_insights import _query_chat_signals, _scrub_pii

    # Country-code concatenated phone numbers, spaced addresses, town/village addresses
    assert "8613812345678" not in _scrub_pii("联系8613812345678催发货")
    assert "138 1234 5678" not in _scrub_pii("电话+86 138 1234 5678")
    spaced = _scrub_pii("请寄到浙江省杭州市西湖区 文三路 99号 101室，不要放驿站")
    assert "文三路" not in spaced and "101室" not in spaced and "不要放驿站" in spaced
    town = _scrub_pii("广东省东莞市长安镇乌沙社区振安路12号3栋201室谢谢")
    assert "振安路" not in town and "201室" not in town

    # sample_quotes skips address paste blocks even if labeled in buyer_quote
    cs = ChatStore(tmp_path / "chat_pii.sqlite3")
    cs.initialize()
    cs.upsert_sessions(
        ChatSessionsUploadPayload.model_validate(
            {
                "shop_key": "pdd:1",
                "platform": "pdd",
                "shop_name": "泡澡桶一号店",
                "business_day": DAY,
                "conversations": [
                    {
                        "conversation_id": "c_addr",
                        "messages": [{"msg_id": "m1", "raw_role": "buyer", "display_text": "发货"}],
                    },
                    {
                        "conversation_id": "c_clean",
                        "messages": [{"msg_id": "m1", "raw_role": "buyer", "display_text": "漏水"}],
                    },
                ],
            }
        )
    )
    by_cid = {c["conversation_id"]: c["id"] for c in cs.load_conversations_with_messages()}
    cs.upsert_analyses(
        [
            {
                "conversation_pk": by_cid["c_addr"],
                "risk_level": "P1",
                "issue_tags": ["情绪升级/投诉风险"],
                "summary": "地址粘贴",
                "buyer_quote": "收件人: 李四; 手机号码: 8613912345678; 浙江省杭州市西湖区 文三路 88号\n王五家3栋402",
                "engine": "ai",
            },
            {
                "conversation_pk": by_cid["c_clean"],
                "risk_level": "P1",
                "issue_tags": ["情绪升级/投诉风险"],
                "summary": "质量问题",
                "buyer_quote": "桶底漏水了请帮我8613712345678核实",
                "engine": "ai",
            },
        ],
        preserve_ai=False,
    )
    ctx = _query_chat_signals(cs, DAY, ["pdd:1"], {"pdd:1": "泡澡桶一号店"})
    joined = "\n".join(ctx["sample_quotes"])
    assert "王五家" not in joined
    assert "李四" not in joined
    assert "8613712345678" not in joined
    assert "桶底漏水了" in joined


def test_bg_worker_failure_cooldown_and_refresh_clears(env):
    from app.shop_insights import (
        _FAILED_UNTIL,
        _INFLIGHT_LOCK,
        get_module_insights,
        refresh_module_insights,
    )

    store, chat_store, _ = env
    with _INFLIGHT_LOCK:
        _FAILED_UNTIL.clear()

    attempts = 0
    done = threading.Event()

    def failing_llm(_digest: dict) -> str:
        nonlocal attempts
        attempts += 1
        done.set()
        return "not json"

    # First GET spawns background worker
    r1 = get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="tasks",
        trigger_ai=True,
        llm_caller=failing_llm,
    )
    assert r1["ai"]["status"] == "generating"
    assert done.wait(timeout=2)

    # Wait briefly until cooldown is recorded
    deadline = time.monotonic() + 2
    r2 = None
    while time.monotonic() < deadline:
        r2 = get_module_insights(
            store,
            chat_store,
            mode="real",
            day=DAY,
            module="tasks",
            trigger_ai=True,
            llm_caller=failing_llm,
        )
        if r2["ai"]["status"] == "unavailable":
            break
        time.sleep(0.02)
    assert r2 is not None and r2["ai"]["status"] == "unavailable"
    assert attempts == 1  # Cooldown suppressed immediate retry!

    # Explicit refresh bypasses cooldown and clears it on success
    r_ok = refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="tasks",
        llm_caller=lambda _d: json.dumps(
            {"verdict": "恢复正常", "findings": [], "priorities": []}, ensure_ascii=False
        ),
    )
    assert r_ok["ai"]["status"] == "ready"
    assert r_ok["ai"]["verdict"] == "恢复正常"
    with _INFLIGHT_LOCK:
        assert not _FAILED_UNTIL


def test_refunds_rate_drop_wording(env):
    from app.shop_insights import _build_refunds_insight, _empty_chat_ctx

    store, _, _ = env
    dash = {
        "summary": {"refund": 600.0, "sales": 2000.0},
        "shops": [
            {
                "idx": 1,
                "name": "回落测试店",
                "sales": 2000.0,
                "refund": 600.0,  # 30% (>= 25% anomaly), prev 37% -> -7.0pct
                "series": {"成交": [1000.0, 2000.0], "退款": [370.0, 600.0]},
            }
        ],
    }
    res = _build_refunds_insight(dash, _empty_chat_ctx())
    anom_card = next(c for c in res["cards"] if c["card_id"] == "ref_anom_1")
    assert "下降 7.0pct" in anom_card["detail"]
    assert "上涨 -" not in anom_card["detail"]


def test_http_auth_rbac_and_csrf(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DEFAULT_ADMIN_PASSWORD", "AdminPass123!")
    data_dir = Path(__file__).resolve().parents[1] / "data"
    db_path = tmp_path / "shop.sqlite3"
    _seed_real_store(db_path, data_dir)
    _seed_chat_store(tmp_path / "chat_qc.sqlite3")

    app = create_app(db_path, data_dir=data_dir, auth_enabled=True)
    app.state.insight_llm_caller = lambda digest: json.dumps(
        {
            "verdict": f"店铺范围:{','.join(s['name'] for s in digest['shops'])}",
            "findings": [
                {
                    "kind": "warning",
                    "title": "范围核验",
                    "metric": str(len(digest["shops"])),
                    "detail": "ok",
                    "ref_card_id": digest["cards"][0]["card_id"],
                }
            ],
            "priorities": [
                {
                    "priority": "P1",
                    "text": "跟进",
                    "ref_action_id": digest["actions"][0]["action_id"],
                }
            ],
        },
        ensure_ascii=False,
    )

    with TestClient(app) as anon:
        assert (
            anon.get(f"/api/real/{DAY}/insights", params={"module": "ads"}).status_code
            == 401
        )
        assert (
            anon.post(
                f"/api/real/{DAY}/insights/refresh", json={"module": "ads"}
            ).status_code
            == 401
        )

    # Admin login + missing/wrong CSRF checks + user provisioning
    with TestClient(app) as admin:
        login = admin.post(
            "/api/auth/login",
            json={"username": "admin", "password": "AdminPass123!"},
        )
        assert login.status_code == 200
        a_csrf = login.json()["csrf_token"]

        assert (
            admin.post(
                f"/api/real/{DAY}/insights/refresh", json={"module": "ads"}
            ).status_code
            == 403
        )
        assert (
            admin.post(
                f"/api/real/{DAY}/insights/refresh",
                headers={"X-CSRFToken": "wrong-csrf-token"},
                json={"module": "ads"},
            ).status_code
            == 403
        )

        # Create viewer + operator
        for uname, role in (("viewer_ins", "viewer"), ("op_ins", "operator")):
            r = admin.post(
                "/api/auth/users",
                headers={"X-CSRFToken": a_csrf},
                json={
                    "username": uname,
                    "display_name": uname,
                    "password": "Password123",
                    "role": role,
                    "allowed_apps": ["shop_monitor"],
                    "must_change_password": False,
                },
            )
            assert r.status_code == 200, r.text

    # Viewer gets 403 on refresh even with valid CSRF, 200 on read
    with TestClient(app) as viewer:
        v_login = viewer.post(
            "/api/auth/login",
            json={"username": "viewer_ins", "password": "Password123"},
        )
        assert v_login.status_code == 200
        v_csrf = v_login.json()["csrf_token"]
        assert (
            viewer.get(f"/api/real/{DAY}/insights", params={"module": "refunds"}).status_code
            == 200
        )
        assert (
            viewer.post(
                f"/api/real/{DAY}/insights/refresh",
                headers={"X-CSRFToken": v_csrf},
                json={"module": "refunds"},
            ).status_code
            == 403
        )

    # Operator succeeds on refresh with valid CSRF and subsequent read hits cache
    with TestClient(app) as op:
        op_login = op.post(
            "/api/auth/login",
            json={"username": "op_ins", "password": "Password123"},
        )
        assert op_login.status_code == 200
        op_csrf = op_login.json()["csrf_token"]
        ref = op.post(
            f"/api/real/{DAY}/insights/refresh",
            headers={"X-CSRFToken": op_csrf},
            json={"module": "refunds"},
        )
        assert ref.status_code == 200
        assert ref.json()["ai"]["status"] == "ready"
        got = op.get(f"/api/real/{DAY}/insights", params={"module": "refunds"})
        assert got.status_code == 200
        assert got.json()["ai"]["status"] == "ready"


def test_call_deepseek_briefing_real_http_paths(monkeypatch):
    from urllib.error import HTTPError, URLError

    from app import shop_insights

    monkeypatch.setenv("QC_AI_BASE_URL", "https://llm.example.invalid/v1")
    monkeypatch.setenv("QC_AI_API_KEY", "sk-test-key")
    monkeypatch.setenv("QC_AI_MODEL", "deepseek-chat")

    digest = {
        "module": "ads",
        "day": DAY,
        "scope_label": "全平台 · 全部组",
        "headline": "测试",
        "cards": [{"card_id": "c1", "title": "空烧"}],
        "actions": [{"action_id": "a1", "text": "止损"}],
    }
    captured_reqs: list = []

    class FakeResp:
        def __init__(self, content: str):
            self._payload = json.dumps(
                {"choices": [{"message": {"content": content}}]}, ensure_ascii=False
            ).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    # 1. Valid JSON response
    def fake_urlopen_ok(req, timeout=0):
        captured_reqs.append((req, timeout))
        return FakeResp('{"verdict":"核心结论","findings":[],"priorities":[]}')

    monkeypatch.setattr(shop_insights, "urlopen", fake_urlopen_ok)
    out_ok = shop_insights._call_deepseek_briefing(digest)
    assert out_ok == {"verdict": "核心结论", "findings": [], "priorities": []}
    req, timeout = captured_reqs[0]
    assert req.full_url == "https://llm.example.invalid/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer sk-test-key"
    assert req.get_header("Content-type") == "application/json"
    assert timeout == 25
    sent_body = json.loads(req.data.decode("utf-8"))
    assert sent_body["model"] == "deepseek-chat"

    # 2. Markdown-fenced JSON response
    monkeypatch.setattr(
        shop_insights,
        "urlopen",
        lambda _req, timeout=0: FakeResp(
            '```json\n{"verdict":"代码块结论","findings":[],"priorities":[]}\n```'
        ),
    )
    out_fenced = shop_insights._call_deepseek_briefing(digest)
    assert out_fenced == {"verdict": "代码块结论", "findings": [], "priorities": []}

    # 3. HTTPError fallback
    def fake_http_err(_req, timeout=0):
        raise HTTPError(
            "https://llm.example.invalid/v1/chat/completions",
            502,
            "Bad Gateway",
            {},
            None,
        )

    monkeypatch.setattr(shop_insights, "urlopen", fake_http_err)
    assert shop_insights._call_deepseek_briefing(digest) is None

    # 4. URLError fallback
    def fake_url_err(_req, timeout=0):
        raise URLError("network down")

    monkeypatch.setattr(shop_insights, "urlopen", fake_url_err)
    assert shop_insights._call_deepseek_briefing(digest) is None


def test_generation_race_guard_and_cooldown_configured_flag(env, monkeypatch):
    from app import shop_insights

    store, chat_store, _ = env
    monkeypatch.setenv("QC_AI_BASE_URL", "https://llm.example.invalid/v1")
    monkeypatch.setenv("QC_AI_API_KEY", "sk-test-key")
    monkeypatch.setenv("QC_AI_MODEL", "deepseek-chat")

    with shop_insights._INFLIGHT_LOCK:
        shop_insights._FAILED_UNTIL.clear()
        shop_insights._GENERATIONS.clear()
        shop_insights._INFLIGHT.clear()

    bg_started = threading.Event()
    bg_release = threading.Event()

    def stale_bg_llm(_digest: dict) -> str:
        bg_started.set()
        bg_release.wait(timeout=3)
        return json.dumps(
            {"verdict": "旧后台结果-不应覆盖", "findings": [], "priorities": []},
            ensure_ascii=False,
        )

    # Spawn slow background worker (gen 0)
    r_gen = shop_insights.get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="stores",
        trigger_ai=True,
        llm_caller=stale_bg_llm,
    )
    assert r_gen["ai"]["status"] == "generating"
    assert r_gen["ai"]["configured"] is True
    assert bg_started.wait(timeout=2)

    # Foreground refresh increments generation and writes newer briefing
    r_new = shop_insights.refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="stores",
        llm_caller=lambda _d: json.dumps(
            {"verdict": "最新手动研判", "findings": [], "priorities": []},
            ensure_ascii=False,
        ),
    )
    assert r_new["ai"]["status"] == "ready"
    assert r_new["ai"]["verdict"] == "最新手动研判"
    assert r_new["ai"]["configured"] is True

    # Release stale bg worker; it must skip writing cache AND skip setting cooldown
    bg_release.set()
    cache_key, _ = shop_insights._scope_keys(
        mode="real",
        day=DAY,
        module="stores",
        platform="",
        team="",
        allowed_shops=None,
    )
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with shop_insights._INFLIGHT_LOCK:
            if cache_key not in shop_insights._INFLIGHT:
                break
        time.sleep(0.02)

    cached = shop_insights.get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="stores",
        trigger_ai=False,
    )
    assert cached["ai"]["status"] == "ready"
    assert cached["ai"]["verdict"] == "最新手动研判"
    assert cached["ai"]["configured"] is True
    with shop_insights._INFLIGHT_LOCK:
        assert cache_key not in shop_insights._FAILED_UNTIL

    # During failure cooldown, configured stays True so UI keeps "重新研判" button
    ref_key, _ = shop_insights._scope_keys(
        mode="real",
        day=DAY,
        module="refunds",
        platform="",
        team="",
        allowed_shops=None,
    )
    with shop_insights._INFLIGHT_LOCK:
        shop_insights._FAILED_UNTIL[ref_key] = time.monotonic() + 60.0
    try:
        cool = shop_insights.get_module_insights(
            store,
            chat_store,
            mode="real",
            day=DAY,
            module="refunds",
            trigger_ai=True,
        )
        assert cool["ai"]["status"] == "unavailable"
        assert cool["ai"]["configured"] is True
    finally:
        with shop_insights._INFLIGHT_LOCK:
            shop_insights._FAILED_UNTIL.pop(ref_key, None)

    # Genuinely unconfigured -> configured is False
    monkeypatch.delenv("QC_AI_API_KEY", raising=False)
    unconf = shop_insights.get_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="refunds",
        trigger_ai=True,
    )
    assert unconf["ai"]["status"] == "unavailable"
    assert unconf["ai"]["configured"] is False


def test_pain_themes_tightened_scope_keys_and_write_cache_sqlite_error(env, monkeypatch):
    from app import shop_insights
    from app.chat_store import ChatSessionsUploadPayload

    store, chat_store, tmp_path = env

    # Benign pre-sales questions must not trigger 漏水 or 退换纠纷
    benign_cs = ChatStore(tmp_path / "chat_benign.sqlite3")
    benign_cs.initialize()
    benign_cs.upsert_sessions(
        ChatSessionsUploadPayload.model_validate(
            {
                "shop_key": "pdd:1",
                "platform": "pdd",
                "shop_name": "泡澡桶一号店",
                "business_day": DAY,
                "conversations": [
                    {
                        "conversation_id": "c_benign",
                        "messages": [
                            {
                                "msg_id": "m1",
                                "raw_role": "buyer",
                                "display_text": "请问怎么出水？有运费险吗？",
                            }
                        ],
                    }
                ],
            }
        )
    )
    ctx = shop_insights._query_chat_signals(
        benign_cs, DAY, ["pdd:1"], {"pdd:1": "泡澡桶一号店"}
    )
    assert {s["theme"] for s in ctx["pain_signals"]} == set()

    # Delimiter collision inputs must produce distinct scope_hash & cache_key
    k1, h1 = shop_insights._scope_keys(
        mode="real",
        day=DAY,
        module="ads",
        platform="a|b",
        team="c",
        allowed_shops={"pdd:1"},
    )
    k2, h2 = shop_insights._scope_keys(
        mode="real",
        day=DAY,
        module="ads",
        platform="a",
        team="b|c",
        allowed_shops={"pdd:1"},
    )
    assert k1 != k2 and h1 != h2

    # Transient sqlite3.OperationalError during _write_cache degrades gracefully
    def busy_write(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(shop_insights, "_write_cache", busy_write)
    res = shop_insights.refresh_module_insights(
        store,
        chat_store,
        mode="real",
        day=DAY,
        module="ads",
        llm_caller=lambda _d: json.dumps(
            {"verdict": "ok", "findings": [], "priorities": []}, ensure_ascii=False
        ),
    )
    assert res["ai"]["status"] == "unavailable"
    assert res["ai"]["configured"] is True
    assert res["headline"]


