"""Tests for PDD/Tmall/Douyin funds adapter syntax and normalizer projection."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from collector.config import ShopConfig
from collector.shops.normalizers import normalize_shop_output

ROOT = Path(__file__).resolve().parents[2]


def test_funds_adapter_js_syntax():
    for rel in (
        "collector/shops/adapters/pdd/browser.mjs",
        "collector/shops/adapters/pdd/daily.mjs",
        "collector/shops/adapters/tmall/collect.mjs",
        "collector/shops/adapters/douyin/collect.mjs",
    ):
        proc = subprocess.run(["node", "--check", str(ROOT / rel)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{rel}: {proc.stderr}"


def test_pdd_normalizer_projects_funds_and_masks_bank(tmp_path):
    (tmp_path / "首页.json").write_text(
        json.dumps({"数据": {"昨日经营": {"成交金额": "5000", "成交订单数": "50"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "资金.json").write_text(
        json.dumps(
            {
                "数据": {
                    "资金概况": {
                        "状态": "ok",
                        "账户类型": "货款账户",
                        "可提现余额": 28081.62,
                        "账户余额": 32777.75,
                        "冻结金额": 4696.13,
                        "提现中金额": 0,
                        "保证金": 21000.0,
                        "营销可提现": 0,
                        "说明": "资金限制中",
                        "采集时间": "2026-12-27 13:20:00",
                    },
                    "提现记录": [
                        {
                            "资金账户": "货款账户",
                            "创建时间": "2026-12-15 09:47:20",
                            "提现金额": "27,000.00",
                            "提现状态": "银行受理成功",
                            "收款账户": "台州银行 6222021234567890016",
                        }
                    ],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "任务.json").write_text(
        json.dumps({"任务": {"首页": {"状态": "已读取"}, "资金": {"状态": "已读取"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    shop = ShopConfig(shop_key="pdd:demo_1", platform="pdd", name="示例拼多多旗舰店", bit_seq=1)
    payload = normalize_shop_output(shop, day="2026-12-26", output_dir=tmp_path)
    assert payload["state"] == "完整"
    funds = payload["metrics"]["funds"]
    assert funds["status"] == "ok"
    assert funds["withdrawable"] == 28081.62
    assert funds["frozen"] == 4696.13
    assert funds["deposit"] == 21000.0
    assert len(funds["withdrawals"]) == 1
    assert funds["withdrawals"][0]["amount"] == 27000.0
    assert "622202" not in funds["withdrawals"][0]["bank_account_masked"]
    assert "0016" in funds["withdrawals"][0]["bank_account_masked"]


def test_tmall_no_permission_keeps_complete_state(tmp_path):
    (tmp_path / "生意参谋.json").write_text(
        json.dumps({"数据": {"数据概览": {"支付金额": "12000", "支付子订单数": "120"}, "增长因子": {}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "资金.json").write_text(
        json.dumps(
            {
                "数据": {
                    "状态": "no_permission",
                    "账户类型": "聚合结算账户",
                    "说明": "子账号未开通财务-资金管理查看权限",
                    "提现记录": [],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "任务.json").write_text(
        json.dumps({"任务": {"生意参谋": {"状态": "已读取"}, "资金": {"状态": "已读取"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    shop = ShopConfig(shop_key="tmall:demo_tmall", platform="tmall", name="示例天猫旗舰店", bit_seq=8)
    payload = normalize_shop_output(shop, day="2026-12-26", output_dir=tmp_path)
    assert payload["state"] == "完整"
    funds = payload["metrics"]["funds"]
    assert funds["status"] == "no_permission"
    assert funds["withdrawable"] is None


def test_douyin_missing_funds_keeps_complete_state(tmp_path):
    (tmp_path / "罗盘.json").write_text(
        json.dumps({"数据": {"经营": {"成交金额": "8000", "成交订单数": "80"}, "收支": {}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "任务.json").write_text(
        json.dumps({"任务": {"罗盘": {"状态": "已读取"}, "资金": {"状态": "待补采", "说明": ["无权限"]}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    shop = ShopConfig(shop_key="douyin:demo_dy", platform="douyin", name="示例抖音家居专卖店", bit_seq=9)
    payload = normalize_shop_output(shop, day="2026-12-26", output_dir=tmp_path)
    assert payload["state"] == "完整"
    assert payload["metrics"]["funds"]["status"] == "no_permission"


def test_douyin_and_tmall_review_level_normalization(tmp_path):
    dy_dir = tmp_path / "dy"
    dy_dir.mkdir()
    (dy_dir / "罗盘.json").write_text(
        json.dumps({"数据": {"经营": {"成交金额": "5000", "成交订单数": "50"}, "收支": {}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (dy_dir / "商品.json").write_text(
        json.dumps({"数据": {"明细": [{"商品ID": "1001", "商品": "折叠泡澡桶", "成交金额": "1200", "成交件数": "10", "商品点击人数": "200"}]}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (dy_dir / "评价.json").write_text(
        json.dumps(
            {
                "数据": {
                    "明细": [
                        {"时间": "2026/12/26 21:00:00", "等级": "差评", "商品ID": "1001"},
                        {"时间": "2026/12/26 20:00:00", "等级": "好评", "商品ID": "1001"},
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (dy_dir / "任务.json").write_text(json.dumps({"任务": {"罗盘": {"状态": "已读取"}}}, ensure_ascii=False), encoding="utf-8")
    dy_shop = ShopConfig(shop_key="douyin:test", platform="douyin", name="测试抖店", bit_seq=12)
    dy_payload = normalize_shop_output(dy_shop, day="2026-12-26", output_dir=dy_dir)
    assert [r["level"] for r in dy_payload["reviews"]] == [1, 5]
    assert dy_payload["reviews"][0]["title"] == "折叠泡澡桶"
    assert dy_payload["products"][0]["rated"] == 2
    assert dy_payload["products"][0]["negative"] == 1

    tm_dir = tmp_path / "tm"
    tm_dir.mkdir()
    (tm_dir / "生意参谋.json").write_text(
        json.dumps({"数据": {"数据概览": {"支付金额": "5000", "支付子订单数": "50"}, "增长因子": {}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tm_dir / "主评.json").write_text(
        json.dumps(
            {
                "数据": {
                    "昨日待处理负面主评": "0",
                    "明细": [{"时间": "2026-12-26 10:00:00", "商品ID": "2001", "商品": "浴盆", "星级": None}],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tm_dir / "任务.json").write_text(json.dumps({"任务": {"生意参谋": {"状态": "已读取"}}}, ensure_ascii=False), encoding="utf-8")
    tm_shop = ShopConfig(shop_key="tmall:test", platform="tmall", name="测试天猫", bit_seq=8)
    tm_payload = normalize_shop_output(tm_shop, day="2026-12-26", output_dir=tm_dir)
    assert tm_payload["reviews"][0]["level"] == 5
