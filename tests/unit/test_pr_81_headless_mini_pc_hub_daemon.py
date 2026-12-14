"""PR-81 (v2.5): End-to-end tests for zero-Qt Headless Mini-PC Hub Daemon & HTTP/SSE API."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, SkuState
from nnos.hub import HeadlessHubDaemon, HubApiServer
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository


def _make_fake_runtime(tmp_path: Path) -> SimpleNamespace:
    db = LedgerDatabase(tmp_path / "hub.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    with db.write_transaction() as conn:
        sku = sku_repo.create_sku(
            sku_code="NN-HUB-1",
            content_uid="uid-hub-1",
            title="[L] Hub Test Jacket",
            base_list_price_krw=60_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BUNJANG,
            final_sold_price=60_000,
        )
        conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code,
                initial_list_price_krw, final_sold_price_krw, sold_at, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            ("out-hub-1", sku.sku_id, "BUNJANG", 60_000, 60_000, kst_now_iso(), "MANUAL_CONFIRM"),
        )

    recorded: list[dict[str, object]] = []
    hidden: list[list[str]] = []

    def record_sale_outcome(
        sku_id: str,
        *,
        final_sold_price_krw: int,
        channel_code: str,
    ) -> dict[str, object]:
        entry = {
            "sku_id": sku_id,
            "final_sold_price_krw": final_sold_price_krw,
            "channel_code": channel_code,
        }
        recorded.append(entry)
        return entry

    def hide_bunjang_skus(sku_ids: list[str]) -> dict[str, object]:
        hidden.append(list(sku_ids))
        return {"hidden_count": len(sku_ids), "failed_count": 0}

    return SimpleNamespace(
        db=db,
        record_sale_outcome=record_sale_outcome,
        hide_bunjang_skus=hide_bunjang_skus,
        _recorded=recorded,
        _hidden=hidden,
    )


def test_headless_hub_rest_api_auth_summary_clockwork_and_sse(tmp_path: Path) -> None:
    assert "PyQt6" not in sys.modules

    rt_nn = _make_fake_runtime(tmp_path / "nn")
    rt_dm = _make_fake_runtime(tmp_path / "dm")
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": rt_nn, "damine": rt_dm},
        tick_interval_sec=60.0,
    )
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token="hub-secret-99")
    host, port = server.start()
    base = f"http://{host}:{port}"
    auth = {"Authorization": "Bearer hub-secret-99"}

    try:
        with httpx.Client(base_url=base, timeout=5.0) as client:
            # 1. /health works without auth
            health_res = client.get("/health")
            assert health_res.status_code == 200
            health = health_res.json()
            assert health["ok"] is True
            assert set(health["stores"].keys()) == {"ninety_nine", "damine"}

            # 2. Protected endpoints reject missing/wrong bearer token
            assert client.get("/api/stores").status_code == 401
            assert (
                client.get("/api/stores", headers={"Authorization": "Bearer wrong"}).status_code
                == 401
            )

            # 3. Authenticated /api/stores and /api/stores/ninety_nine/summary
            stores_res = client.get("/api/stores", headers=auth)
            assert stores_res.status_code == 200
            assert stores_res.json()["stores"] == ["ninety_nine", "damine"]

            summary_res = client.get("/api/stores/ninety_nine/summary", headers=auth)
            assert summary_res.status_code == 200
            summary = summary_res.json()
            assert summary["store_id"] == "ninety_nine"
            assert summary["bunjang"]["sold_30d_revenue_krw"] == 60_000
            assert summary["combined_month_revenue_krw"] == 60_000
            assert "ops_health" in summary

            # 4. Remote sale confirm (mobile/어머니 PC) triggers Bunjang hide + SSE
            with daemon.event_bus.subscribe() as sub_q:
                sale_res = client.post(
                    "/api/stores/ninety_nine/sales/confirm",
                    headers=auth,
                    json={
                        "sku_id": "sku-karrot-77",
                        "sold_price_krw": 55_000,
                        "channel_code": "karrot",
                        "hide_bunjang": True,
                    },
                )
                assert sale_res.status_code == 200
                sale_data = sale_res.json()
                assert sale_data["recorded"] is True
                assert sale_data["bunjang_hide"]["hidden_count"] == 1
                assert rt_nn._hidden == [["sku-karrot-77"]]

                ev = sub_q.get(timeout=2.0)
                assert ev.event_type == "sale_confirmed"
                assert ev.store_id == "ninety_nine"
                assert b"event: sale_confirmed\n" in ev.to_sse_frame()
    finally:
        server.stop()
        daemon.stop()
