from pathlib import Path
import sys

import pytest

# Allow validating directly against server ShopDailyReportPayload schema
BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.shop_ingest import ShopDailyReportPayload
from collector.config import ShopConfig
from collector.shops.normalizers import (
    SUPPORTED_PLATFORMS,
    build_status_payload,
    normalize_shop_output,
)

def test_supported_platforms_registry():
    assert {"pdd", "tmall", "taobao", "douyin", "jd"}.issubset(SUPPORTED_PLATFORMS)


def test_build_status_payload_validates_for_server():
    shop = ShopConfig(
        shop_key="tmall:demo_shop",
        platform="tmall",
        name="示例居家日用旗舰店",
        bit_seq=4,
    )
    payload = build_status_payload(
        shop,
        day="2026-12-18",
        state="待人工验证",
        status_note="Bit 4 号触发滑块验证，请人工处理",
    )
    model = ShopDailyReportPayload.model_validate(payload)
    assert model.state == "待人工验证"
    assert model.platform == "天猫"
    assert model.metrics.sales is None


def test_normalize_pdd_score_snapshot_and_jd(tmp_path: Path):
    import json

    pdd_dir = tmp_path / "pdd"
    pdd_dir.mkdir()
    (pdd_dir / "首页.json").write_text(
        json.dumps(
            {
                "数据": {
                    "昨日经营": {"成交金额": "1200.50", "成交订单数": "20", "推广花费": "100.00", "商品访客数": "500"},
                    "评分快照": {"综合体验星级": "4.8", "服务体验分": "3.6", "商品体检分": "98", "店铺评价分排名": "40.11%"},
                }
            },
            ensure_ascii=False,
        )
    )
    pdd_model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="pdd:999", platform="pdd", name="测试拼多多", shop_id="999", bit_seq=7),
            day="2026-12-18",
            output_dir=pdd_dir,
        )
    )
    assert pdd_model.metrics.score == "4.8 / 5"
    assert pdd_model.metrics.score_value == 4.8
    assert len(pdd_model.metrics.score_items) == 3

    jd_dir = tmp_path / "jd"
    jd_dir.mkdir()
    (jd_dir / "京麦.json").write_text(
        json.dumps(
            {
                "数据": {
                    "昨日经营": {
                        "成交金额": "2580.00",
                        "成交订单数": "31",
                        "成交买家数": "29",
                        "访客数": "820",
                        "退款金额": "120.00",
                        "推广花费": "210.00",
                        "店铺星级": "4.6",
                    }
                }
            },
            ensure_ascii=False,
        )
    )
    (jd_dir / "任务.json").write_text(
        json.dumps({"任务": {"京麦": {"状态": "已读取", "完成": True}}, "结束时间": "2026-12-19 10:12:00"}, ensure_ascii=False)
    )
    jd_model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="jd:888", platform="jd", name="京东测试旗舰店", shop_id="888", bit_seq=8),
            day="2026-12-18",
            output_dir=jd_dir,
        )
    )
    assert jd_model.platform == "京东"
    assert jd_model.metrics.sales == 2580.0
    assert jd_model.metrics.score_value == 4.6
    assert jd_model.state == "完整"


def test_normalize_douyin_refund_fallback_from_finance(tmp_path: Path):
    import json

    dy_dir = tmp_path / "dy"
    dy_dir.mkdir()
    (dy_dir / "罗盘.json").write_text(
        json.dumps(
            {
                "数据": {
                    "经营": {"成交金额": "10563.06", "成交订单数": "153", "成交人数": "149", "商品点击人数": "2202"},
                    "收支": {"投放消耗（店铺被投）": "1571.09", "退款金额": "1476.80", "结算金额": "9086.26"},
                }
            },
            ensure_ascii=False,
        )
    )
    (dy_dir / "任务.json").write_text(
        json.dumps({"任务": {"罗盘": {"状态": "已读取", "完成": True}}, "结束时间": "2026-12-23 10:00:00"}, ensure_ascii=False)
    )
    dy_model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="douyin:test_fb", platform="douyin", name="抖店测试", bit_seq=10),
            day="2026-12-22",
            output_dir=dy_dir,
        )
    )
    assert dy_model.metrics.refund == 1476.80
    assert dy_model.metrics.paidRefund == 1476.80


def test_normalize_douyin_orders_buyers_visitors_fallback_from_goods(tmp_path: Path):
    import json

    dy_dir = tmp_path / "dy_custom"
    dy_dir.mkdir()
    (dy_dir / "罗盘.json").write_text(
        json.dumps(
            {
                "数据": {
                    "经营": {"成交金额": "2847.10", "客单价": "97.63", "退款金额（退款时间）": "2194.92"},
                    "收支": {"投放消耗（店铺被投）": "490.64", "结算金额": "2094.80"},
                }
            },
            ensure_ascii=False,
        )
    )
    (dy_dir / "商品.json").write_text(
        json.dumps(
            {
                "数据": {
                    "明细": [
                        {"商品ID": "1", "商品": "A", "成交金额": "2000", "成交订单数": "20", "成交人数": "20", "商品点击人数": "300"},
                        {"商品ID": "2", "商品": "B", "成交金额": "847.10", "成交订单数": "9", "成交人数": "9", "商品点击人数": "227"},
                    ]
                }
            },
            ensure_ascii=False,
        )
    )
    (dy_dir / "任务.json").write_text(
        json.dumps({"任务": {"罗盘": {"状态": "已读取", "完成": True}}, "结束时间": "2026-12-23 10:00:00"}, ensure_ascii=False)
    )
    dy_model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="douyin:test_custom", platform="douyin", name="抖店自定义卡片", bit_seq=11),
            day="2026-12-22",
            output_dir=dy_dir,
        )
    )
    assert dy_model.metrics.orders == 29
    assert dy_model.metrics.buyers == 29
    assert dy_model.metrics.visitors == 527


def test_normalize_historical_pdd_and_tmall_without_home_module(tmp_path: Path):
    import json

    # Historical PDD: no 首页.json, core metrics come from 交易 + 售后 + 推广
    pdd_dir = tmp_path / "pdd_hist"
    pdd_dir.mkdir()
    (pdd_dir / "交易.json").write_text(
        json.dumps(
            {
                "数据": {
                    "页面识别": {
                        "成交金额": "3120.45",
                        "成交订单数": "42",
                        "成交买家数": "39",
                        "估算访客数": "1200",
                        "成交转化率": "3.25%",
                        "成功退款金额": "410.20",
                        "成功退款订单数": "6",
                    }
                }
            },
            ensure_ascii=False,
        )
    )
    (pdd_dir / "推广.json").write_text(
        json.dumps(
            {
                "数据": {
                    "商品推广合计": {
                        "花费(元)": "512.30",
                        "交易额(元)": "2400.00",
                        "净交易额(元)": "1980.00",
                        "实际投产比": "4.68",
                        "净实际投产比": "3.86",
                    },
                    "分商品": [
                        {
                            "商品ID": "1001",
                            "商品": "泡澡桶",
                            "花费(元)": "512.30",
                            "交易额(元)": "2400.00",
                            "净交易额(元)": "1980.00",
                            "点击量": "820",
                            "净成交笔数": "24",
                        }
                    ],
                }
            },
            ensure_ascii=False,
        )
    )
    (pdd_dir / "任务.json").write_text(
        json.dumps(
            {
                "任务": {
                    "交易": {"状态": "已读取", "完成": True},
                    "推广": {"状态": "已读取", "完成": True},
                },
                "结束时间": "2026-12-23 16:00:00",
            },
            ensure_ascii=False,
        )
    )
    pdd_model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="pdd:demo_1", platform="pdd", name="示例拼多多旗舰店", shop_id="100001", bit_seq=1),
            day="2026-12-21",
            output_dir=pdd_dir,
        )
    )
    assert pdd_model.state == "完整"
    assert pdd_model.metrics.sales == 3120.45
    assert pdd_model.metrics.orders == 42
    assert pdd_model.metrics.buyers == 39
    assert pdd_model.metrics.visitors == 1200
    assert pdd_model.metrics.ad == 512.30
    assert pdd_model.metrics.refund == 410.20
    assert pdd_model.metrics.orderRefund == 6

    # Historical Tmall: no 千牛.json, core metrics come from 生意参谋 + 商品排行
    tm_dir = tmp_path / "tm_hist"
    tm_dir.mkdir()
    (tm_dir / "生意参谋.json").write_text(
        json.dumps(
            {
                "数据": {
                    "数据概览": {
                        "支付金额": "3907.58",
                        "支付买家数": "58",
                        "访客数": "4120",
                        "净支付金额": "3200.00",
                        "退款金额（完结时间）": "812.40",
                        "支付转化率": "1.41%",
                    },
                    "增长因子": {
                        "总推广花费": "409.33",
                        "广告引导成交金额": "1650.00",
                        "点击量": "980",
                        "总ROI": "4.03",
                    },
                }
            },
            ensure_ascii=False,
        )
    )
    (tm_dir / "商品排行.json").write_text(
        json.dumps(
            {
                "数据": {
                    "明细": [
                        {"商品ID": "7001", "商品": "测试款", "支付金额": "3907.58", "支付件数": "64", "商品访客数": "2100", "成功退款金额": "200.00"}
                    ]
                }
            },
            ensure_ascii=False,
        )
    )
    (tm_dir / "任务.json").write_text(
        json.dumps(
            {
                "任务": {
                    "生意参谋": {"状态": "已读取", "完成": True},
                    "商品排行": {"状态": "已读取", "完成": True},
                },
                "结束时间": "2026-12-23 16:00:00",
            },
            ensure_ascii=False,
        )
    )
    tm_model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="tmall:demo_shop", platform="tmall", name="示例居家日用旗舰店", bit_seq=7),
            day="2026-12-21",
            output_dir=tm_dir,
        )
    )
    assert tm_model.state == "完整"
    assert tm_model.metrics.sales == 3907.58
    assert tm_model.metrics.orders == 64
    assert tm_model.metrics.ad == 409.33
    assert tm_model.metrics.refund == 812.40


def test_normalize_pdd_zero_refund_and_net_pay(tmp_path: Path):
    import json

    pdd_dir = tmp_path / "pdd_zero_ref"
    pdd_dir.mkdir()
    (pdd_dir / "首页.json").write_text(
        json.dumps(
            {
                "数据": {
                    "昨日经营": {"成交金额": "129.79", "成交订单数": "3", "推广花费": "0.00"},
                }
            },
            ensure_ascii=False,
        )
    )
    (pdd_dir / "售后.json").write_text(
        json.dumps(
            {
                "数据": {
                    "退款": {"成功退款订单数": "0", "成功退款金额": "0.00"},
                }
            },
            ensure_ascii=False,
        )
    )
    (pdd_dir / "任务.json").write_text(
        json.dumps({"任务": {"首页": {"状态": "已读取", "完成": True}}, "结束时间": "2026-12-27 08:05:00"}, ensure_ascii=False)
    )
    model = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="pdd:demo_shop_4", platform="pdd", name="示例专卖店", bit_seq=4),
            day="2026-12-26",
            output_dir=pdd_dir,
        )
    )
    assert model.metrics.refund == 0.0
    assert model.metrics.orderRefund == 0
    assert model.metrics.baseMoney == 129.79
    assert model.metrics.paidRefund == 0.0
    assert model.metrics.netPay == 129.79
    assert model.metrics.refRate == 0.0
    assert model.metrics.extra.get("退款口径") == "按成功退款日统计"

    # Also verify non-zero refund calculates netPay and refRate
    (pdd_dir / "售后.json").write_text(
        json.dumps(
            {
                "数据": {
                    "退款": {"成功退款订单数": "2", "成功退款金额": "29.79"},
                }
            },
            ensure_ascii=False,
        )
    )
    model2 = ShopDailyReportPayload.model_validate(
        normalize_shop_output(
            ShopConfig(shop_key="pdd:demo_shop_4", platform="pdd", name="示例专卖店", bit_seq=4),
            day="2026-12-26",
            output_dir=pdd_dir,
        )
    )
    assert model2.metrics.baseMoney == 129.79
    assert model2.metrics.paidRefund == 29.79
    assert model2.metrics.netPay == 100.0
    assert round(model2.metrics.refRate or 0, 4) == round(29.79 / 129.79, 4)
