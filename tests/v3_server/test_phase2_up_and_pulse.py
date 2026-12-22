"""Unit tests for Phase 2 Bunjang UP credits scheduler and Breathing Storefront pulse emitter."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from nnos.channels.bunjang.up_scheduler import BunjangUpCreditStore, UpCandidate
from nnos.channels.storefront.pulse_emitter import (
    PulsePayload,
    resolve_storefront_sale_mode,
    sanitize_pulse_title,
    sign_pulse_payload,
)

KST = timezone(timedelta(hours=9))


def test_bunjang_free_5_and_paid_credits_management(tmp_path: Path) -> None:
    store = BunjangUpCreditStore(tmp_path / "up_state.json")
    now = datetime(2026, 12, 22, 10, 0, tzinfo=KST)

    st = store.set_paid_credits(paid_credits_remaining=12, auto_use_paid_enabled=False, now=now)
    assert st["free_daily_limit"] == 5
    assert st["free_remaining_today"] == 5
    assert st["paid_credits_remaining"] == 12

    candidates = [
        UpCandidate(f"sku-{i}", f"Item {i}", 25_000, 15_000, age_days=7, recent_72h_interest=i)
        for i in range(8)
    ]
    plan = store.plan_up_batch(candidates, now=now)
    assert len(plan.free_sku_ids) == 5
    assert plan.free_sku_ids[0] == "sku-7"
    assert len(plan.paid_sku_ids) == 3
    assert plan.requires_l2_approval_for_paid is True

    after = store.record_consumption(free_used=5, paid_used=2, now=now)
    assert after["free_remaining_today"] == 0
    assert after["paid_credits_remaining"] == 10

    # Next day resets free quota to 5 while preserving remaining paid credits (10)
    next_day = now + timedelta(days=1)
    st_next = store.get_state(now=next_day)
    assert st_next["free_remaining_today"] == 5
    assert st_next["paid_credits_remaining"] == 10


def test_storefront_q89_direct_buy_and_pulse_signing() -> None:
    assert resolve_storefront_sale_mode(brand="Stone Island", price_krw=180_000) == "fixed"
    assert resolve_storefront_sale_mode(brand="Uniqlo", explicit_direct_buy=True) == "fixed"
    # Normal items NEVER default to 'fixed' (/shop); channeled to auction (/bidding) + Band
    assert resolve_storefront_sale_mode(brand="Nike", price_krw=29_000) == "auction"
    assert (
        resolve_storefront_sale_mode(brand="Nike", price_krw=29_000, band_only=True) == "band_only"
    )

    p = PulsePayload(
        idempotency_key="sold-1",
        event_type="CROSS_CHANNEL_SOLD",
        channel_label="번개장터",
        title="[당일발송] 랄프로렌 셔츠 당일 발송",
        price_krw=29_000,
    )
    d = p.to_dict()
    assert "당일발송" not in d["title"]
    assert "당일 발송" not in d["title"]
    assert sanitize_pulse_title("오늘출발 셔츠") == "셔츠"

    sig1 = sign_pulse_payload(b'{"ok":true}', "secret-key")
    sig2 = sign_pulse_payload(b'{"ok":true}', "secret-key")
    assert len(sig1) == 64 and sig1 == sig2


def test_bunjang_up_credits_fastapi_routes(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from nnos.v3_server.app import create_app
    from nnos.v3_server.config import ServerSettings, StoreConfig

    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    nn_dir.mkdir(parents=True, exist_ok=True)
    dm_dir.mkdir(parents=True, exist_ok=True)
    settings = ServerSettings(
        host="127.0.0.1",
        port=8799,
        env="test",
        auth_token="phase2-admin-secret",
        attach_daemon=False,
        dry_run=True,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "Ninety-Nine", nn_dir),
            "damine": StoreConfig("damine", "Damine", dm_dir),
        },
    )
    app = create_app(settings)
    headers = {"Authorization": "Bearer phase2-admin-secret"}
    with TestClient(app) as client:
        r_unauth = client.get("/api/v3/bunjang/up-credits")
        assert r_unauth.status_code == 401

        r_get = client.get("/api/v3/bunjang/up-credits", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["credits"]["free_remaining_today"] == 5

        r_put = client.put(
            "/api/v3/bunjang/up-credits",
            headers=headers,
            json={
                "paid_credits_remaining": 25,
                "auto_use_paid_enabled": True,
                "auto_paid_daily_cap": 5,
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["credits"]["paid_credits_remaining"] == 25

        r_consume = client.post(
            "/api/v3/bunjang/up-credits/consume",
            headers=headers,
            json={"free_used": 2, "paid_used": 3},
        )
        assert r_consume.status_code == 200
        credits = r_consume.json()["credits"]
        assert credits["free_remaining_today"] == 3
        assert credits["paid_credits_remaining"] == 22
