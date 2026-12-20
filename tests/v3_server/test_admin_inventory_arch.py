"""Architecture & SSOT regression tests for Admin Inventory tab."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig


def test_inventory_catalog_limit_1000_sourcing_cost_and_dirty_flag(tmp_path: Path) -> None:
    store_dir = tmp_path / "ninety_nine"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    sku_repo = SkuRepository(db)
    sku_repo.create_sku(
        sku_id="sku-cost-1",
        sku_code="NN-COST-1",
        content_uid="cu-cost-1",
        title="버버리 코트",
        category="코트",
        gender_target=GenderTarget.MEN,
        size="L",
        state=SkuState.LISTED,
        base_list_price_krw=50_000,
        sourcing_cost_krw=12_000,
    )
    with db.write_transaction() as conn:
        for i in range(320):
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, state, title, category,
                    gender_target, size, base_list_price_krw, sourcing_cost_krw,
                    lock_version, sourced_at, updated_at
                ) VALUES (?, ?, ?, 'LISTED', ?, '상의', 'UNISEX', 'L', 15000, 3000, 1,
                          '2026-12-20T00:00:00+09:00', '2026-12-20T00:00:00+09:00')
                """,
                (f"sku-bulk-{i}", f"NN-B-{i}", f"cu-bulk-{i}", f"상품 {i}"),
            )

    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": SimpleNamespace(db=db)})
    res = daemon.get_inventory_catalog("ninety_nine", state="ALL", limit=1000, include_photos=False)
    assert len(res["items"]) == 321
    by_id = {it["sku_id"]: it for it in res["items"]}
    assert by_id["sku-cost-1"]["sourcing_cost_krw"] == 12_000
    assert by_id["sku-cost-1"]["bunjang_sync_dirty"] is False
    assert by_id["sku-cost-1"]["photos"] == []


def test_patch_sku_dirty_guard_and_immutable_sku_events(tmp_path: Path) -> None:
    store_dir = tmp_path / "ninety_nine"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    sku_repo = SkuRepository(db)
    sku_repo.create_sku(
        sku_id="sku-edit-1",
        sku_code="NN-E-1",
        content_uid="cu-e-1",
        title="원래 제목",
        brand="나이키",
        size="L",
        state=SkuState.LISTED,
        base_list_price_krw=20_000,
        sourcing_cost_krw=5_000,
    )
    sku_repo.create_sku(
        sku_id="sku-sold-edit",
        sku_code="NN-E-2",
        content_uid="cu-e-2",
        title="판매완료 상품",
        brand="아디다스",
        size="M",
        state=SkuState.SOLD,
        base_list_price_krw=25_000,
        final_sold_price=25_000,
        sold_channel=ChannelCode.BAND,
        sourcing_cost_krw=5_000,
    )

    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": SimpleNamespace(db=db)})
    settings = ServerSettings(
        env="production",
        auth_token="adm-secret-token",
        state_dir=tmp_path / "logs",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="99",
                data_dir=store_dir,
            )
        },
    )
    app = create_app(settings)
    get_hub_cache().invalidate("", hard=True)

    with TestClient(app) as client:
        app.state.daemon = daemon
        if getattr(app.state, "daemon_bridge", None) is not None:
            app.state.daemon_bridge._daemon = daemon
        headers = {"Authorization": "Bearer adm-secret-token"}

        # 1) Updating only sourcing_cost_krw must NOT mark bunjang_sync_dirty
        r1 = client.patch(
            "/api/stores/ninety_nine/skus/sku-edit-1",
            headers=headers,
            json={"sourcing_cost_krw": 8_000},
        )
        assert r1.status_code == 200
        with db.read_connection() as conn:
            attrs1 = json.loads(
                conn.execute(
                    "SELECT attributes_json FROM skus WHERE sku_id='sku-edit-1'"
                ).fetchone()[0]
            )
            assert not attrs1.get("bunjang_sync_dirty")
            ev1 = conn.execute(
                "SELECT event_type, actor FROM sku_events "
                "WHERE sku_id='sku-edit-1' AND event_type='SKU_EDITED'"
            ).fetchone()
            assert ev1 is not None
            assert ev1["actor"] == "admin_pwa"

        # 2) Updating SOLD SKU must NOT mark bunjang_sync_dirty
        r2 = client.patch(
            "/api/stores/ninety_nine/skus/sku-sold-edit",
            headers=headers,
            json={"title": "수정된 판매완료"},
        )
        assert r2.status_code == 200
        with db.read_connection() as conn:
            attrs2 = json.loads(
                conn.execute(
                    "SELECT attributes_json FROM skus WHERE sku_id='sku-sold-edit'"
                ).fetchone()[0]
            )
            assert not attrs2.get("bunjang_sync_dirty")

        # 3) Updating LISTED title DOES mark bunjang_sync_dirty
        r3 = client.patch(
            "/api/stores/ninety_nine/skus/sku-edit-1",
            headers=headers,
            json={"title": "새 제목"},
        )
        assert r3.status_code == 200
        with db.read_connection() as conn:
            attrs3 = json.loads(
                conn.execute(
                    "SELECT attributes_json FROM skus WHERE sku_id='sku-edit-1'"
                ).fetchone()[0]
            )
            assert attrs3.get("bunjang_sync_dirty") is True


def test_confirm_remote_sale_surfaces_bunjang_hide_failure(tmp_path: Path) -> None:
    store_dir = tmp_path / "ninety_nine"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")

    def _fail_hide(_sku_ids: list[str]) -> dict[str, object]:
        raise RuntimeError("번장 세션 만료")

    rt = SimpleNamespace(
        db=db,
        record_manual_sale_outcome=lambda sku_id, **kw: {"sku_id": sku_id, **kw},
        hide_bunjang_skus=_fail_hide,
    )
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt})
    res = daemon.confirm_remote_sale(
        "ninety_nine",
        sku_id="sku-1",
        sold_price_krw=15_000,
        channel_code="karrot",
        hide_bunjang=True,
    )
    assert res["recorded"] is True
    assert res["bunjang_hide_failed"] is True
    assert "번장 세션 만료" in res["bunjang_hide"]["error"]
