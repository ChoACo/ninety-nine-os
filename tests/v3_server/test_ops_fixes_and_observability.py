"""Unit tests for headless default=0, bunjang_hidden clockwork, exceptions, and rotation."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mission_control_repo import MissionControlReadRepository
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine
from nnos.transports.chrome_guard import (
    automation_chrome_flags,
    is_band_chrome_headless_enabled,
)
from nnos.transports.web_cdp import build_chrome_launch_arguments
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa.mission_control import router as mc_router
from nnos.v3_server.security import verify_admin_token

KST = timezone(timedelta(hours=9))


def test_band_chrome_headless_default_zero_and_no_images_disabled(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BAND_CHROME_HEADLESS", raising=False)
    assert is_band_chrome_headless_enabled() is False
    flags = automation_chrome_flags()
    assert "--headless=new" not in flags
    assert "--blink-settings=imagesEnabled=false" not in flags

    args = build_chrome_launch_arguments(
        chrome_executable=Path("chrome.exe"),
        profile_dir=tmp_path / "prof",
        target_url="https://stagemall.bunjang.co.kr",
        background=True,
    )
    assert "--headless=new" not in args
    assert "--blink-settings=imagesEnabled=false" not in args

    monkeypatch.setenv("BAND_CHROME_HEADLESS", "1")
    assert is_band_chrome_headless_enabled() is True
    assert "--headless=new" in automation_chrome_flags()


def test_clockwork_find_band_sold_unhidden_uses_bunjang_hidden_key(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "cw.sqlite3")
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    with db.write_transaction() as conn:
        for idx, (hidden_val, payload) in enumerate(
            [
                (False, {"bunjang_hidden": False}),
                (True, {"bunjang_hidden": True}),
            ],
            start=1,
        ):
            sid = f"sku-{idx}"
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, title, brand, category, state,
                    base_list_price_krw, sourcing_cost_krw, final_sold_price, sold_channel,
                    attributes_json, sourced_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'SOLD', 30000, 5000, 30000, 'band', ?, ?, ?);
                """,
                (
                    sid,
                    f"NN-{idx}",
                    f"uid-{idx}",
                    f"Item {idx}",
                    "NIKE",
                    "OUTER",
                    json.dumps({"bunjang_hidden": hidden_val}),
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id, remote_listing_id,
                    listing_status, listed_price_krw, channel_payload_json, updated_at
                ) VALUES (?, ?, 'bunjang', 'default', ?, 'ACTIVE', 30000, ?, ?);
                """,
                (f"lst-{idx}", sid, f"900{idx}", json.dumps(payload), now_iso),
            )

    engine = AutonomousClockworkEngine(db, runtime=None, store_profile_id="ninety_nine")
    pending = engine._find_band_sold_unhidden_bunjang_skus()
    db.close()
    assert pending == ["sku-1"]


def test_exception_hide_and_dismiss_and_cache_invalidation(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "exc.sqlite3")
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    with db.write_transaction() as conn:
        for idx in (1, 2):
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, title, brand, category, state,
                    base_list_price_krw, sourcing_cost_krw, attributes_json, sourced_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'LISTED', 25000, 5000, '{}', ?, ?);
                """,
                (
                    f"sku-{idx}",
                    f"NN-{idx}",
                    f"uid-{idx}",
                    f"Exc {idx}",
                    "NIKE",
                    "TOP",
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id, remote_listing_id,
                    listing_status, listed_price_krw, error_detail, channel_payload_json, updated_at
                ) VALUES (
                    ?, ?, 'bunjang', 'default', ?, 'RECONCILE_REQUIRED', 25000, 'err', '{}', ?
                );
                """,
                (f"lst-{idx}", f"sku-{idx}", f"700{idx}", now_iso),
            )

    hidden_calls: list[list[str]] = []
    rt = SimpleNamespace(
        db=db,
        hide_bunjang_skus=lambda ids: hidden_calls.append(list(ids)) or {"hidden_count": len(ids)},
    )
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = __import__("threading").RLock()
    daemon._runtimes = {"ninety_nine": rt}
    daemon._event_bus = HubEventBus()

    cache = get_hub_cache()
    cache.get_or_set("mc:ninety_nine", 60.0, lambda: {"stale": True})

    app = FastAPI()
    app.include_router(mc_router)
    app.dependency_overrides[verify_admin_token] = lambda: "ok"
    app.state.daemon_bridge = SimpleNamespace(is_attached=True, daemon=daemon)
    app.state.settings = SimpleNamespace(env="test")
    client = TestClient(app)

    excs = MissionControlReadRepository(db).read_exceptions_only()
    assert len(excs) == 2

    r1 = client.post(
        "/api/stores/ninety_nine/exceptions/action",
        json={"item_id": excs[0].item_id, "action": "hide"},
    )
    assert r1.status_code == 200
    assert hidden_calls == [[excs[0].sku_id]]
    assert cache.get_or_set("mc:ninety_nine", 60.0, lambda: {"fresh": True}) == {"fresh": True}

    r2 = client.post(
        "/api/stores/ninety_nine/exceptions/action",
        json={"item_id": excs[1].item_id, "action": "dismiss"},
    )
    assert r2.status_code == 200
    assert MissionControlReadRepository(db).read_exceptions_only() == ()
    db.close()


def test_rotation_publish_propagates_skipped_ineligible_as_failed(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "rot.sqlite3")
    rt = SimpleNamespace(
        db=db,
        enqueue_band_channeling_reservations=lambda ids, **kwargs: {
            "queued_count": 0,
            "failed_count": 0,
            "skipped_ineligible": [{"sku_id": ids[0], "reason": "최소 노출 가격 미달"}],
            "blocked": [],
        },
    )
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = __import__("threading").RLock()
    daemon._runtimes = {"ninety_nine": rt}
    daemon._rotation_jobs = {}
    daemon._event_bus = HubEventBus()

    daemon.start_rotation_publish("ninety_nine", sku_ids=["sku-1"])
    deadline = time.monotonic() + 3.0
    st = {}
    while time.monotonic() < deadline:
        st = daemon.get_rotation_publish_status("ninety_nine")
        if st.get("status") != "RUNNING":
            break
        time.sleep(0.05)
    db.close()

    assert st["status"] == "FAILED"
    assert "최소 노출 가격 미달" in st["error"]
    assert "최소 노출 가격 미달" in st["message"]
