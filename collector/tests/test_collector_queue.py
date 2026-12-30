from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

from collector.config import CollectorConfig, ShopConfig
from collector.scheduler import CollectorEngine


def test_manual_queue_executes_serially_and_deduplicates(tmp_path: Path):
    cfg = CollectorConfig(
        shops=[
            ShopConfig(
                shop_key="tmall:demo",
                platform="tmall",
                name="示例天猫店",
                bit_seq=7,
                credential_ref="tmall_7",
                enabled=True,
                chat_enabled=False,
            )
        ]
    )
    cfg.schedule.shop_stagger_seconds = 0
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False), encoding="utf-8")

    ran: list[tuple[str, bool]] = []
    done_ev = threading.Event()

    def fake_shop_exec(shop_item, day, force=False):
        ran.append((shop_item.shop_key, bool(force)))
        done_ev.set()
        return {"shop_key": shop_item.shop_key, "state": "完整", "uploaded": True, "message": "ok"}

    engine = CollectorEngine(
        config_path=cfg_path,
        secrets_path=tmp_path / "secrets.json",
        runtime_dir=tmp_path / "runtime",
        shop_executor=fake_shop_exec,
    )

    # Simulate an active chat collection holding _chat_lock
    engine._chat_lock.acquire()
    engine.running_chat_task = "chat:other:2026-12-29"
    try:
        r1 = engine.enqueue_manual_task(
            "run_once", run_shops=True, run_industry=False, shop_key="tmall:demo", day="2026-12-29", force=True
        )
        assert r1["ok"] is True
        assert r1["queued"] is True
        assert r1["duplicate"] is False
        assert r1["position"] == 1

        # Duplicate click while queued should not enqueue a second copy
        r2 = engine.enqueue_manual_task(
            "run_once", run_shops=True, run_industry=False, shop_key="tmall:demo", day="2026-12-29", force=True
        )
        assert r2["ok"] is True
        assert r2["queued"] is True
        assert r2["duplicate"] is True
        assert r2["position"] == 1

        snap = engine.status_snapshot()
        assert len(snap["queued_tasks"]) == 1
        assert snap["queued_tasks"][0]["shop_key"] == "tmall:demo"
        assert ran == []
    finally:
        engine.running_chat_task = ""
        engine._chat_lock.release()

    assert done_ev.wait(timeout=5.0), "queued manual task did not execute after lock released"
    time.sleep(0.1)
    assert ran == [("tmall:demo", True)]
    assert engine.status_snapshot()["queued_tasks"] == []
    engine.stop()


def test_adapters_syntax_and_force_collect_flag():
    root = Path(__file__).resolve().parents[1] / "shops" / "adapters"
    for rel in ("tmall/collect.mjs", "douyin/collect.mjs", "pdd/run.mjs"):
        p = root / rel
        assert "FORCE_COLLECT" in p.read_text(encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{rel}: {proc.stderr}"
