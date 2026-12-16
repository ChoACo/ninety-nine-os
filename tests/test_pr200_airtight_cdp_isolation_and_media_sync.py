"""PR-200 tests: airtight Main PC CDP isolation, late-binding, and FK-safe media sync."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.hub.sync_client import RemoteCdpCommandDelegate
from nnos.ledger.hub_sync_repo import register_synced_media
from nnos.services.bunjang.publish_mixin import BunjangPublishMixin

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_hud_app_uses_late_binding_for_delegated_cdp_commands() -> None:
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    for name in (
        "publish_bunjang_batch",
        "publish_bunjang_instant",
        "hide_bunjang_skus",
        "push_bunjang_updates",
        "set_bunjang_hidden_batch",
        "enqueue_band_solo_reservations",
        "open_channel_login",
        "apply_approved_optimization_proposals",
        "approve_band_disposal_reservations",
    ):
        assert f'_late_rt("{name}")' in app_src, f"Missing late-binding for {name}"


def test_remote_cdp_delegate_blocks_local_channel_registry_and_syncs_before_publish() -> None:
    call_order: list[str] = []

    class _FakeRegistry:
        def get(self, channel, account_id="default"):
            return f"local:{channel}:{account_id}"

    runtime = SimpleNamespace(
        channel_registry=_FakeRegistry(),
        publish_bunjang_batch=lambda *a, **kw: "local-batch",
        enqueue_band_solo_reservations=lambda *a, **kw: "local-band-solo",
        apply_approved_optimization_proposals=lambda *a, **kw: "local-opt",
        approve_band_disposal_reservations=lambda *a, **kw: "local-disp",
    )
    coordinator = SimpleNamespace(
        sync_skus_and_media_for_publish=lambda sid, ids: (
            call_order.append(f"sync:{sid}:{','.join(ids)}") or {"skus": len(ids), "media": 1}
        )
    )
    client = SimpleNamespace(
        start_bunjang_publish=lambda sid, ids, **kw: (
            call_order.append(f"publish:{sid}:{','.join(ids)}") or {"status": "RUNNING"}
        ),
        get_bunjang_publish_status=lambda sid: {
            "status": "COMPLETED",
            "result_summary": "서버 PC 일괄 등록 완료",
        },
        run_bunjang_action=lambda sid, act, payload=None: {
            "ok": True,
            "action": act,
            "result": f"remote:{act}",
        },
    )

    RemoteCdpCommandDelegate.attach(
        runtime,
        client,  # type: ignore[arg-type]
        "ninety_nine",
        coordinator=coordinator,
        poll_interval_sec=0.01,
    )

    # Local Chrome CDP access must be blocked immediately
    with pytest.raises(RuntimeError, match="로컬 Chrome CDP 차단됨"):
        runtime.channel_registry.get("BUNJANG")
    with pytest.raises(RuntimeError, match="로컬 Chrome CDP 차단됨"):
        runtime.channel_registry.get("BAND")

    # Remote publish must sync SKUs & media BEFORE starting Server PC publish
    res = runtime.publish_bunjang_batch(["sku-1", "sku-2"])
    assert "완료" in res
    assert call_order == [
        "sync:ninety_nine:sku-1,sku-2",
        "publish:ninety_nine:sku-1,sku-2",
    ]

    # Newly delegated Band/optimization actions must hit Server PC
    assert runtime.enqueue_band_solo_reservations(["sku-1"])["result"] == "remote:enqueue_band_solo"
    assert (
        runtime.apply_approved_optimization_proposals()["result"]
        == "remote:apply_optimization_proposals"
    )
    assert runtime.approve_band_disposal_reservations()["result"] == "remote:approve_band_disposal"

    # Detach cleanly restores local channel_registry
    RemoteCdpCommandDelegate.detach(runtime)
    assert runtime.channel_registry.get("BUNJANG") == "local:BUNJANG:default"


def test_register_synced_media_defers_missing_parent_sku_without_fk_crash(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("CREATE TABLE skus (sku_id TEXT PRIMARY KEY);")
    conn.execute(
        """
        CREATE TABLE sku_media (
            media_id TEXT PRIMARY KEY,
            sku_id TEXT NOT NULL REFERENCES skus(sku_id),
            sort_order INTEGER NOT NULL,
            shot_type TEXT NOT NULL,
            media_role TEXT NOT NULL,
            original_path TEXT NOT NULL,
            original_sha256 TEXT NOT NULL,
            studio_path TEXT,
            studio_sha256 TEXT,
            is_primary INTEGER NOT NULL,
            storage_tier TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(sku_id, media_role, original_sha256)
        );
        """
    )
    conn.commit()
    conn.close()

    class _MiniDB:
        def write_connection(self):
            c = sqlite3.connect(str(db_file))
            c.execute("PRAGMA foreign_keys = ON;")
            return c

    res = register_synced_media(
        _MiniDB(),  # type: ignore[arg-type]
        sku_id="missing-sku-999",
        media_id="m-1",
        file_path=str(tmp_path / "photo.jpg"),
        sha256_hex="abc123",
    )
    assert res["deferred_fk"] is True


def test_publish_mixin_resolves_server_synced_media_fallback(tmp_path: Path) -> None:
    store_root = tmp_path / "store"
    sync_file = store_root / "synced_media" / "sku_1" / "front_01_deadbeef12.jpg"
    sync_file.parent.mkdir(parents=True)
    sync_file.write_bytes(b"jpg-bytes")

    mixin = BunjangPublishMixin()
    mixin.storage = SimpleNamespace(store_root=store_root)  # type: ignore[attr-defined]
    mixin.db = SimpleNamespace(db_path=store_root / "nnos.sqlite3")  # type: ignore[attr-defined]

    resolved = mixin._resolve_publish_media_path(
        r"D:\MainPC\NonExistent\front_01.jpg",
        "sku_1",
    )
    assert resolved == sync_file
