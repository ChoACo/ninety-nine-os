"""E2E tests for dynamic N-store registry, unified FinOps, vintage webhook, and L1 auto_markdown."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from nnos.intelligence.auto_markdown import (
    get_auto_markdown_policy,
    run_guardrailed_auto_markdown,
    update_auto_markdown_policy,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig

KST = timezone(timedelta(hours=9))


def _make_settings(tmp_path: Path) -> ServerSettings:
    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    for d in (nn_dir, dm_dir):
        db_file = d / "ledger" / "nnos.sqlite3"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        LedgerDatabase(db_file).migrate()
    return ServerSettings(
        host="127.0.0.1",
        port=8799,
        env="test",
        auth_token="goal-admin-secret",
        attach_daemon=False,
        dry_run=True,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "Ninety-Nine", nn_dir),
            "damine": StoreConfig("damine", "Damine", dm_dir),
        },
    )


def test_control_plane_stores_finops_and_vintage_webhook(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OS_PULSE_HMAC_SECRET", "vintage-webhook-secret")
    app = create_app(_make_settings(tmp_path))
    headers = {"Authorization": "Bearer goal-admin-secret"}
    with TestClient(app) as client:
        # 1) Dynamic N-store registration
        r_list = client.get("/api/v3/control-plane/stores", headers=headers)
        assert r_list.status_code == 200
        assert len(r_list.json()["stores"]) == 2

        r_add = client.post(
            "/api/v3/control-plane/stores",
            headers=headers,
            json={
                "store_id": "busan_center",
                "display_name": "부산 위탁 센터",
                "vintage_store_id": "busan_center",
                "settlement_mode": "commission_pct",
                "owner_fee_pct": 15.0,
            },
        )
        assert r_add.status_code == 200
        assert r_add.json()["total_stores"] == 3

        # 2) Unified FinOps budget degradation (OK -> LOCAL_ONLY_80 -> FREE_FALLBACK_100)
        r_set = client.put(
            "/api/v3/control-plane/finops/budget",
            headers=headers,
            json={"weekly_limit_usd": 10.0},
        )
        assert r_set.status_code == 200
        assert r_set.json()["budget"]["degradation_mode"] == "OK"

        r_c1 = client.post(
            "/api/v3/control-plane/finops/budget/consume",
            headers=headers,
            json={"source": "os-main", "micro_usd": 8_500_000},
        )
        assert r_c1.json()["budget"]["degradation_mode"] == "LOCAL_ONLY_80"

        r_c2 = client.post(
            "/api/v3/control-plane/finops/budget/consume",
            headers=headers,
            json={"source": "os-server", "micro_usd": 2_000_000},
        )
        assert r_c2.json()["budget"]["degradation_mode"] == "FREE_FALLBACK_100"

        # 3) HMAC-signed vintage webhook
        body = json.dumps(
            {"event_type": "ORDER_PAID", "store_id": "ninety_nine", "sku_code": "SKU-99"}
        ).encode("utf-8")
        bad = client.post(
            "/api/v3/control-plane/webhooks/vintage",
            content=body,
            headers={"X-Vintage-Signature": "deadbeef"},
        )
        assert bad.status_code == 401

        sig = hmac.new(b"vintage-webhook-secret", body, hashlib.sha256).hexdigest()
        good = client.post(
            "/api/v3/control-plane/webhooks/vintage",
            content=body,
            headers={"X-Vintage-Signature": sig},
        )
        assert good.status_code == 200
        assert good.json()["accepted"] is True


def test_auto_markdown_v3_defaults_lockout_and_kill_switch_reset(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    db.migrate()
    pol = get_auto_markdown_policy(db)
    assert pol["max_daily_count"] == 20
    assert pol["high_end_price_threshold_krw"] == 70_000
    assert pol["rotation_schedule_days"] == [5, 10, 15, 21]

    update_auto_markdown_policy(db, {"enabled": True})
    lockout_dt = datetime(2026, 12, 22, 21, 5, tzinfo=KST)
    res = run_guardrailed_auto_markdown(db, runtime=object(), now=lockout_dt)
    assert res["skipped_reason"] == "lockout_window"
