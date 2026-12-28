"""Shop funds snapshots and deduplicated withdrawal history store (shared shop.sqlite3)."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .shop_ingest import ShopFundsPayload

_LONG_DIGITS_RE = re.compile(r"\d{10,}")


def mask_bank_account(raw: str | None) -> str:
    """Keep bank label and masked tail digits; never retain raw full card/account numbers."""
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text:
        return ""
    return _LONG_DIGITS_RE.sub(lambda m: f"尾号{m.group(0)[-4:]}", text)[:120]


def ensure_funds_tables(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS shop_funds_snapshots(
            day TEXT NOT NULL,
            shop_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            shop_name TEXT NOT NULL,
            account_type TEXT NOT NULL DEFAULT '',
            withdrawable REAL,
            account_balance REAL,
            frozen REAL,
            withdrawing REAL,
            deposit REAL,
            marketing_withdrawable REAL,
            status TEXT NOT NULL DEFAULT 'ok',
            note TEXT NOT NULL DEFAULT '',
            captured_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY(day, shop_key)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS shop_withdrawals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            shop_name TEXT NOT NULL,
            record_key TEXT NOT NULL,
            requested_at TEXT NOT NULL DEFAULT '',
            completed_at TEXT NOT NULL DEFAULT '',
            amount REAL NOT NULL,
            status TEXT NOT NULL DEFAULT '',
            account_type TEXT NOT NULL DEFAULT '',
            bank_account_masked TEXT NOT NULL DEFAULT '',
            reference_no TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(shop_key, record_key)
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_shop_withdrawals_shop_req
           ON shop_withdrawals(shop_key, requested_at DESC)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_shop_funds_day
           ON shop_funds_snapshots(day DESC, shop_key)"""
    )


def _num_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return round(num, 2)


def _build_record_key(
    *,
    reference_no: str,
    account_type: str,
    requested_at: str,
    amount: float,
    bank_account_masked: str,
) -> str:
    ref = reference_no.strip()
    if ref:
        return f"ref:{ref[:80]}"
    seed = f"{account_type.strip()}|{requested_at.strip()}|{amount:.2f}|{bank_account_masked.strip()}"
    return "sig:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def upsert_shop_funds(
    db: sqlite3.Connection,
    *,
    day: str,
    shop_key: str,
    platform: str,
    shop_name: str,
    funds: ShopFundsPayload | dict[str, Any] | None,
) -> None:
    """Project optional metrics.funds into shop_funds_snapshots and shop_withdrawals using active db conn."""
    if funds is None:
        return
    data = funds.model_dump(mode="json") if isinstance(funds, ShopFundsPayload) else dict(funds)
    if not data:
        return

    status = str(data.get("status") or "ok").strip().lower()
    if status not in ("ok", "no_permission", "unavailable", "error"):
        status = "unavailable"
    now = datetime.now(UTC).isoformat(timespec="seconds")

    # Never downgrade an existing same-day 'ok' snapshot with a transient 'error'/'unavailable'
    existing = db.execute(
        "SELECT status FROM shop_funds_snapshots WHERE day=? AND shop_key=?",
        (day, shop_key),
    ).fetchone()
    if existing and existing["status"] == "ok" and status in ("error", "unavailable"):
        return

    is_ok = status == "ok"
    withdrawable = _num_or_none(data.get("withdrawable")) if is_ok else None
    account_balance = _num_or_none(data.get("account_balance")) if is_ok else None
    frozen = _num_or_none(data.get("frozen")) if is_ok else None
    withdrawing = _num_or_none(data.get("withdrawing")) if is_ok else None
    deposit = _num_or_none(data.get("deposit")) if is_ok else None
    marketing_withdrawable = _num_or_none(data.get("marketing_withdrawable")) if is_ok else None
    account_type = str(data.get("account_type") or "").strip()[:80]
    note = str(data.get("note") or "").strip()[:300]
    captured_at = str(data.get("captured_at") or now).strip()[:40]

    db.execute(
        """INSERT INTO shop_funds_snapshots(
               day, shop_key, platform, shop_name, account_type,
               withdrawable, account_balance, frozen, withdrawing, deposit, marketing_withdrawable,
               status, note, captured_at, updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(day, shop_key) DO UPDATE SET
             platform=excluded.platform,
             shop_name=excluded.shop_name,
             account_type=excluded.account_type,
             withdrawable=excluded.withdrawable,
             account_balance=excluded.account_balance,
             frozen=excluded.frozen,
             withdrawing=excluded.withdrawing,
             deposit=excluded.deposit,
             marketing_withdrawable=excluded.marketing_withdrawable,
             status=excluded.status,
             note=excluded.note,
             captured_at=excluded.captured_at,
             updated_at=excluded.updated_at""",
        (
            day,
            shop_key,
            platform,
            shop_name,
            account_type,
            withdrawable,
            account_balance,
            frozen,
            withdrawing,
            deposit,
            marketing_withdrawable,
            status,
            note,
            captured_at,
            now,
        ),
    )

    withdrawals = data.get("withdrawals") or []
    if not isinstance(withdrawals, list):
        return
    for item in withdrawals:
        if not isinstance(item, dict):
            continue
        amount = _num_or_none(item.get("amount"))
        if amount is None or amount < 0:
            continue
        requested_at = str(item.get("requested_at") or "").strip()[:40]
        completed_at = str(item.get("completed_at") or "").strip()[:40]
        w_status = str(item.get("status") or "").strip()[:60]
        w_account = str(item.get("account_type") or account_type).strip()[:80]
        bank_masked = mask_bank_account(item.get("bank_account_masked"))
        ref_no = str(item.get("reference_no") or "").strip()[:80]
        w_note = str(item.get("note") or "").strip()[:240]
        if not requested_at and not ref_no:
            continue
        record_key = _build_record_key(
            reference_no=ref_no,
            account_type=w_account,
            requested_at=requested_at,
            amount=amount,
            bank_account_masked=bank_masked,
        )
        db.execute(
            """INSERT INTO shop_withdrawals(
                   shop_key, platform, shop_name, record_key,
                   requested_at, completed_at, amount, status,
                   account_type, bank_account_masked, reference_no, note,
                   first_seen_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(shop_key, record_key) DO UPDATE SET
                 platform=excluded.platform,
                 shop_name=excluded.shop_name,
                 completed_at=CASE WHEN excluded.completed_at != '' THEN excluded.completed_at ELSE shop_withdrawals.completed_at END,
                 status=CASE WHEN excluded.status != '' THEN excluded.status ELSE shop_withdrawals.status END,
                 bank_account_masked=CASE WHEN excluded.bank_account_masked != '' THEN excluded.bank_account_masked ELSE shop_withdrawals.bank_account_masked END,
                 note=CASE WHEN excluded.note != '' THEN excluded.note ELSE shop_withdrawals.note END,
                 updated_at=excluded.updated_at""",
            (
                shop_key,
                platform,
                shop_name,
                record_key,
                requested_at,
                completed_at,
                amount,
                w_status,
                w_account,
                bank_masked,
                ref_no,
                w_note,
                now,
                now,
            ),
        )


def _in_scope(shop_key: str, shop_name: str, allowed_shops: set[str] | None) -> bool:
    if allowed_shops is None:
        return True
    return shop_key in allowed_shops or shop_name in allowed_shops


def query_funds_overview(
    db: sqlite3.Connection,
    *,
    day: str | None = None,
    platform: str | None = None,
    allowed_shops: set[str] | None = None,
) -> dict[str, Any]:
    plat_filter = (platform or "").strip()

    available_days = [
        r["day"]
        for r in db.execute(
            "SELECT DISTINCT day FROM shop_funds_snapshots ORDER BY day DESC LIMIT 60"
        ).fetchall()
    ]
    target_day = (day or "").strip()
    if not target_day:
        target_day = available_days[0] if available_days else date.today().isoformat()

    # Dynamic shop roster from shop_registry (ordered by stable idx)
    reg_rows = db.execute(
        "SELECT shop_key, idx, platform, name, team FROM shop_registry ORDER BY idx ASC"
    ).fetchall()
    roster: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for r in reg_rows:
        if plat_filter and r["platform"] != plat_filter:
            continue
        if not _in_scope(r["shop_key"], r["name"], allowed_shops):
            continue
        roster.append(dict(r))
        seen_keys.add(r["shop_key"])

    # Also include any snapshot shops not yet in shop_registry (defensive)
    extra_snaps = db.execute(
        "SELECT DISTINCT shop_key, platform, shop_name FROM shop_funds_snapshots ORDER BY shop_key"
    ).fetchall()
    for r in extra_snaps:
        if r["shop_key"] in seen_keys:
            continue
        if plat_filter and r["platform"] != plat_filter:
            continue
        if not _in_scope(r["shop_key"], r["shop_name"], allowed_shops):
            continue
        roster.append(
            {
                "shop_key": r["shop_key"],
                "idx": 9999,
                "platform": r["platform"],
                "name": r["shop_name"],
                "team": "",
            }
        )
        seen_keys.add(r["shop_key"])

    # Fetch snapshots up to target_day (or latest available) to compute current + prior delta per shop
    snap_rows = db.execute(
        """SELECT * FROM shop_funds_snapshots
           WHERE day <= ?
           ORDER BY day DESC""",
        (target_day,),
    ).fetchall()
    snaps_by_shop: dict[str, list[dict[str, Any]]] = {}
    for r in snap_rows:
        snaps_by_shop.setdefault(r["shop_key"], []).append(dict(r))

    # Recent withdrawal counts per shop (last 30 days)
    cutoff_30d = (date.today() - timedelta(days=30)).isoformat()
    wd_stats: dict[str, dict[str, Any]] = {}
    for r in db.execute(
        """SELECT shop_key, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total, MAX(requested_at) AS last_at
           FROM shop_withdrawals
           WHERE requested_at >= ?
           GROUP BY shop_key""",
        (cutoff_30d,),
    ).fetchall():
        wd_stats[r["shop_key"]] = {
            "count_30d": int(r["cnt"]),
            "amount_30d": round(float(r["total"]), 2),
            "last_withdrawal_at": str(r["last_at"] or ""),
        }

    stores: list[dict[str, Any]] = []
    totals = {
        "withdrawable": 0.0,
        "account_balance": 0.0,
        "frozen": 0.0,
        "withdrawing": 0.0,
        "deposit": 0.0,
        "marketing_withdrawable": 0.0,
        "covered_shops": 0,
        "no_permission_shops": 0,
        "total_shops": len(roster),
    }

    for shop in roster:
        sk = shop["shop_key"]
        hist = snaps_by_shop.get(sk) or []
        cur = hist[0] if hist else None
        prev_ok = next((h for h in hist[1:] if h["status"] == "ok" and h["withdrawable"] is not None), None)
        ws = wd_stats.get(sk) or {"count_30d": 0, "amount_30d": 0.0, "last_withdrawal_at": ""}

        if cur is None:
            stores.append(
                {
                    "shop_key": sk,
                    "shop_name": shop["name"],
                    "platform": shop["platform"],
                    "team": shop.get("team") or "",
                    "day": "",
                    "account_type": "",
                    "withdrawable": None,
                    "account_balance": None,
                    "frozen": None,
                    "withdrawing": None,
                    "deposit": None,
                    "marketing_withdrawable": None,
                    "delta_withdrawable": None,
                    "status": "not_collected",
                    "note": "暂未采集资金快照",
                    "captured_at": "",
                    **ws,
                }
            )
            continue

        st = cur["status"]
        if st == "ok":
            totals["covered_shops"] += 1
            for field in (
                "withdrawable",
                "account_balance",
                "frozen",
                "withdrawing",
                "deposit",
                "marketing_withdrawable",
            ):
                if cur[field] is not None:
                    totals[field] = round(totals[field] + float(cur[field]), 2)
        elif st == "no_permission":
            totals["no_permission_shops"] += 1

        delta = None
        if st == "ok" and cur["withdrawable"] is not None and prev_ok is not None:
            delta = round(float(cur["withdrawable"]) - float(prev_ok["withdrawable"]), 2)

        stores.append(
            {
                "shop_key": sk,
                "shop_name": cur["shop_name"] or shop["name"],
                "platform": cur["platform"] or shop["platform"],
                "team": shop.get("team") or "",
                "day": cur["day"],
                "account_type": cur["account_type"] or "",
                "withdrawable": cur["withdrawable"],
                "account_balance": cur["account_balance"],
                "frozen": cur["frozen"],
                "withdrawing": cur["withdrawing"],
                "deposit": cur["deposit"],
                "marketing_withdrawable": cur["marketing_withdrawable"],
                "delta_withdrawable": delta,
                "status": st,
                "note": cur["note"] or "",
                "captured_at": cur["captured_at"] or "",
                **ws,
            }
        )

    # Sort: ok with highest withdrawable first, then no_permission, then not_collected
    order_rank = {"ok": 0, "no_permission": 1, "unavailable": 2, "error": 2, "not_collected": 3}
    stores.sort(
        key=lambda x: (
            order_rank.get(x["status"], 9),
            -(float(x["withdrawable"]) if x["withdrawable"] is not None else -1.0),
            x["shop_name"],
        )
    )

    # 7-day trend (latest up to 7 snapshot days <= target_day)
    trend_days = [d for d in available_days if d <= target_day][:7]
    trend_days.reverse()
    trend: list[dict[str, Any]] = []
    for td in trend_days:
        rows_td = db.execute(
            "SELECT shop_key, platform, shop_name, withdrawable, frozen, deposit, status FROM shop_funds_snapshots WHERE day=?",
            (td,),
        ).fetchall()
        w_sum = 0.0
        f_sum = 0.0
        d_sum = 0.0
        cov = 0
        for r in rows_td:
            if plat_filter and r["platform"] != plat_filter:
                continue
            if not _in_scope(r["shop_key"], r["shop_name"], allowed_shops):
                continue
            if r["status"] == "ok":
                cov += 1
                if r["withdrawable"] is not None:
                    w_sum += float(r["withdrawable"])
                if r["frozen"] is not None:
                    f_sum += float(r["frozen"])
                if r["deposit"] is not None:
                    d_sum += float(r["deposit"])
        trend.append(
            {
                "day": td,
                "withdrawable": round(w_sum, 2),
                "frozen": round(f_sum, 2),
                "deposit": round(d_sum, 2),
                "covered_shops": cov,
            }
        )

    return {
        "day": target_day,
        "available_days": available_days,
        "platform": plat_filter,
        "summary": totals,
        "stores": stores,
        "trend": trend,
    }


def query_funds_withdrawals(
    db: sqlite3.Connection,
    *,
    shop_key: str | None = None,
    platform: str | None = None,
    status: str | None = None,
    days: int = 90,
    limit: int = 200,
    allowed_shops: set[str] | None = None,
) -> dict[str, Any]:
    sk_filter = (shop_key or "").strip()
    plat_filter = (platform or "").strip()
    st_filter = (status or "").strip()
    days_clamped = max(1, min(365, int(days or 90)))
    limit_clamped = max(1, min(500, int(limit or 200)))
    cutoff = (date.today() - timedelta(days=days_clamped)).isoformat()

    clauses = ["(requested_at = '' OR requested_at >= ?)"]
    params: list[Any] = [cutoff]
    if sk_filter:
        clauses.append("shop_key = ?")
        params.append(sk_filter)
    if plat_filter:
        clauses.append("platform = ?")
        params.append(plat_filter)
    if st_filter:
        clauses.append("status LIKE ?")
        params.append(f"%{st_filter}%")

    rows = db.execute(
        f"""SELECT id, shop_key, platform, shop_name, requested_at, completed_at,
                   amount, status, account_type, bank_account_masked, reference_no, note, updated_at
            FROM shop_withdrawals
            WHERE {' AND '.join(clauses)}
            ORDER BY requested_at DESC, id DESC
            LIMIT ?""",
        (*params, limit_clamped * 2),
    ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        if not _in_scope(r["shop_key"], r["shop_name"], allowed_shops):
            continue
        items.append(dict(r))
        if len(items) >= limit_clamped:
            break

    cutoff_30d = (date.today() - timedelta(days=30)).isoformat()
    withdrawn_30d = 0.0
    count_30d = 0
    withdrawing_count = 0
    for item in items:
        req = str(item.get("requested_at") or "")
        st = str(item.get("status") or "")
        if "处理中" in st or "提现中" in st or "受理中" in st:
            withdrawing_count += 1
        if req >= cutoff_30d and "失败" not in st and "退回" not in st:
            withdrawn_30d += float(item["amount"])
            count_30d += 1

    return {
        "days": days_clamped,
        "summary": {
            "total_records": len(items),
            "withdrawn_30d": round(withdrawn_30d, 2),
            "count_30d": count_30d,
            "withdrawing_count": withdrawing_count,
        },
        "items": items,
    }
