"""Tests for shop funds snapshot storage, withdrawal deduplication, and /api/funds/* RBAC."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.main import create_app


def _make_report(
    day: str,
    shop_key: str,
    name: str,
    platform: str,
    funds: dict | None = None,
) -> dict:
    metrics: dict = {"sales": 1200.0, "orders": 12}
    if funds is not None:
        metrics["funds"] = funds
    return {
        "day": day,
        "shop_key": shop_key,
        "name": name,
        "platform": platform,
        "state": "完整",
        "metrics": metrics,
        "products": [],
        "reviews": [],
    }


def test_funds_ingest_dedup_non_clobber_and_null_handling(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "0")
    monkeypatch.setenv("COLLECTOR_API_TOKEN", "tok-funds-test")
    app = create_app(database=tmp_path / "shop.sqlite3")
    headers = {"Authorization": "Bearer tok-funds-test", "X-Collector-Node": "test-node"}

    with TestClient(app) as client:
        # 1. Day 1 PDD upload with balance + withdrawal (including raw digits to verify masking)
        r1 = client.post(
            "/api/collector/shop-reports",
            headers=headers,
            json=_make_report(
                "2026-12-25",
                "pdd:demo_1",
                "示例拼多多旗舰店",
                "拼多多",
                funds={
                    "status": "ok",
                    "account_type": "货款账户",
                    "withdrawable": 20000.0,
                    "account_balance": 24000.0,
                    "frozen": 4000.0,
                    "withdrawing": 0.0,
                    "deposit": 21000.0,
                    "marketing_withdrawable": 0.0,
                    "extra_unknown_field": "ignored_safely",
                    "withdrawals": [
                        {
                            "requested_at": "2026-12-24 09:47:20",
                            "amount": 15000,
                            "status": "处理中",
                            "account_type": "货款账户",
                            "bank_account_masked": "台州银行 6222021234567890016",
                        }
                    ],
                },
            ),
        )
        assert r1.status_code == 200, r1.text

        # 2. Day 2 PDD upload: updated withdrawable + same withdrawal transitioned to 银行受理成功
        r2 = client.post(
            "/api/collector/shop-reports",
            headers=headers,
            json=_make_report(
                "2026-12-26",
                "pdd:demo_1",
                "示例拼多多旗舰店",
                "拼多多",
                funds={
                    "status": "ok",
                    "account_type": "货款账户",
                    "withdrawable": 28081.62,
                    "account_balance": 32777.75,
                    "frozen": 4696.13,
                    "withdrawing": 0.0,
                    "deposit": 21000.0,
                    "withdrawals": [
                        {
                            "requested_at": "2026-12-24 09:47:20",
                            "completed_at": "2026-12-24 10:02:00",
                            "amount": 15000.00,
                            "status": "银行受理成功",
                            "account_type": "货款账户",
                            "bank_account_masked": "台州银行 6222021234567890016",
                        }
                    ],
                },
            ),
        )
        assert r2.status_code == 200

        # 3. Partial re-upload WITHOUT metrics.funds must NOT clobber Day 2 snapshot
        r3 = client.post(
            "/api/collector/shop-reports",
            headers=headers,
            json=_make_report("2026-12-26", "pdd:demo_1", "示例拼多多旗舰店", "拼多多", funds=None),
        )
        assert r3.status_code == 200

        # 4. Tmall Bit 8 with no_permission must store NULL balances (not 0.0)
        r4 = client.post(
            "/api/collector/shop-reports",
            headers=headers,
            json=_make_report(
                "2026-12-26",
                "tmall:demo_tmall",
                "示例天猫旗舰店",
                "天猫",
                funds={
                    "status": "no_permission",
                    "withdrawable": 0.0,
                    "note": "子账号未开通财务-资金管理查看权限",
                },
            ),
        )
        assert r4.status_code == 200

        # Verify overview
        ov = client.get("/api/funds/overview?day=2026-12-26")
        assert ov.status_code == 200
        assert ov.headers.get("cache-control") == "private, no-store"
        body = ov.json()
        assert body["summary"]["withdrawable"] == 28081.62
        assert body["summary"]["covered_shops"] == 1
        assert body["summary"]["no_permission_shops"] == 1
        by_key = {s["shop_key"]: s for s in body["stores"]}
        assert by_key["pdd:demo_1"]["delta_withdrawable"] == 8081.62
        assert by_key["tmall:demo_tmall"]["status"] == "no_permission"
        assert by_key["tmall:demo_tmall"]["withdrawable"] is None

        # Verify withdrawal dedup + status upgrade + bank masking
        wd = client.get("/api/funds/withdrawals?days=90")
        assert wd.status_code == 200
        items = wd.json()["items"]
        assert len(items) == 1
        assert items[0]["status"] == "银行受理成功"
        assert items[0]["completed_at"] == "2026-12-24 10:02:00"
        assert "622202" not in items[0]["bank_account_masked"]
        assert "0016" in items[0]["bank_account_masked"]


def test_funds_api_rbac_enforced_when_auth_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "1")
    monkeypatch.setenv("AUTH_DEFAULT_ADMIN_PASSWORD", "AdminPass123!")
    app = create_app(database=tmp_path / "shop.sqlite3")

    with TestClient(app) as client:
        # Unauthenticated -> 401
        assert client.get("/api/funds/overview").status_code == 401
        assert client.get("/api/funds/withdrawals").status_code == 401

        # Login as admin
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "AdminPass123!"},
        )
        assert login.status_code == 200
        csrf = login.cookies.get("sp_csrf") or login.json().get("csrf_token", "")

        # Admin succeeds with private, no-store
        ov_admin = client.get("/api/funds/overview")
        assert ov_admin.status_code == 200
        assert ov_admin.headers.get("cache-control") == "private, no-store"
        assert client.get("/api/funds/withdrawals").status_code == 200

        # Create non-admin operator user and verify 403
        create_op = client.post(
            "/api/auth/users",
            headers={"X-CSRFToken": csrf},
            json={
                "username": "op1",
                "display_name": "运营一号",
                "password": "OpPassword123!",
                "role": "operator",
                "must_change_password": False,
            },
        )
        assert create_op.status_code in (200, 201), create_op.text

        op_client = TestClient(app)
        op_login = op_client.post(
            "/api/auth/login",
            json={"username": "op1", "password": "OpPassword123!"},
        )
        assert op_login.status_code == 200
        assert op_client.get("/api/funds/overview").status_code == 403
        assert op_client.get("/api/funds/withdrawals").status_code == 403
