"""Regression tests for Server PC stabilization fixes and Patch 23 safe re-integration."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.gpu.visual_embedder import (
    FALLBACK_VISUAL_MODEL,
    LocalSiglipVisualEmbedder,
    is_local_siglip_disabled,
    is_server_learning_disabled,
)
from nnos.hub.event_bus import HubEventBus
from nnos.intelligence.band_market_learner import BandHistoryCollector
from nnos.intelligence.band_sold_matcher import BandSoldMatcher
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_pickup_repo import list_sold_pickup_items
from nnos.ledger.mobile_rotation_repo import list_bunjang_rotation_candidates
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import TtlCache
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.job_queue import SerialJobQueue
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.routers.admin.diagnostics import (
    _build_fast_store_health,
    _detect_mirror_dir,
)
from nnos.v3_server.routers.pwa._helpers import enrich_v3_live_ops
from nnos.v3_server.system.overload_guard import SystemOverloadGuard


def test_siglip_and_learning_guard_when_headless(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NNOS_SERVER_HEADLESS_HUB", "1")
    monkeypatch.delenv("NNOS_DISABLE_LOCAL_SIGLIP", raising=False)
    monkeypatch.delenv("NNOS_DISABLE_LEARNING_LOOP", raising=False)

    assert is_local_siglip_disabled() is True
    assert is_server_learning_disabled() is True

    embedder = LocalSiglipVisualEmbedder()
    assert embedder._load_model() is False
    assert embedder.model_id == FALLBACK_VISUAL_MODEL

    db_path = tmp_path / "ledger" / "nnos.sqlite3"
    with LedgerDatabase(db_path, auto_migrate=True) as db:
        collector = BandHistoryCollector(db, thumb_root=tmp_path / "thumbs")
        assert collector.collect_band_feed(days=7) == []
        matcher = BandSoldMatcher(db, collector=collector)
        assert matcher._safe_visual_vectors() == {}
        assert matcher._safe_sku_vectors([]) == {}


def test_swr_cache_and_single_flight() -> None:
    cache = TtlCache()
    calls = 0
    gate = threading.Event()

    def slow_loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        gate.wait(timeout=1.0)
        return {"n": calls}

    gate.set()
    v1 = cache.get_or_set_swr("k1", fresh_ttl_sec=0.05, stale_ttl_sec=5.0, loader=slow_loader)
    assert v1 == {"n": 1}
    assert calls == 1

    # Fresh hit
    v2 = cache.get_or_set_swr("k1", fresh_ttl_sec=0.05, stale_ttl_sec=5.0, loader=slow_loader)
    assert v2 == {"n": 1}
    assert calls == 1

    # Expired fresh TTL -> immediate stale return + background refresh
    time.sleep(0.08)
    v3 = cache.get_or_set_swr("k1", fresh_ttl_sec=5.0, stale_ttl_sec=5.0, loader=slow_loader)
    assert v3 == {"n": 1}
    time.sleep(0.08)
    v4 = cache.get_or_set_swr("k1", fresh_ttl_sec=5.0, stale_ttl_sec=5.0, loader=slow_loader)
    assert v4 == {"n": 2}
    assert calls == 2


def test_sqlite_cache_size_configurable(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("NNOS_SQLITE_CACHE_KB", raising=False)
    with LedgerDatabase(tmp_path / "default.sqlite3", auto_migrate=False) as db:
        with db.read_connection() as conn:
            assert int(conn.execute("PRAGMA cache_size;").fetchone()[0]) == -8000

    monkeypatch.setenv("NNOS_SQLITE_CACHE_KB", "12000")
    with LedgerDatabase(tmp_path / "custom.sqlite3", auto_migrate=False) as db:
        with db.read_connection() as conn:
            assert int(conn.execute("PRAGMA cache_size;").fetchone()[0]) == -12000


def test_overload_guard_calls_real_methods(tmp_path: Path) -> None:
    class _FakeDaemon:
        cleaned = False

        def cleanup_stale_chrome(self) -> None:
            self.cleaned = True

    class _FakeBridge:
        is_attached = True

        def __init__(self) -> None:
            self.daemon = _FakeDaemon()

    notifs = NotificationStore(tmp_path / "notifs.json")
    bridge = _FakeBridge()
    guard = SystemOverloadGuard(
        daemon_bridge=bridge,
        notifications=notifs,
        cpu_threshold=80.0,
        ram_threshold=80.0,
        sustained_ticks=1,
        enabled=False,
    )
    assert guard.evaluate_sample({"cpu_pct": 95.0, "ram_used_pct": 50.0}, now_mono=10.0) is True
    assert bridge.daemon.cleaned is True
    assert notifs.unread_count() == 1
    assert notifs.list_items(limit=1)[0]["category"] == "system_guard"


def test_diagnostics_mirror_permission_error_and_backup_summary(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("NNOS_BACKUP_MIRROR_DIR", str(tmp_path / "blocked_mirror"))

    orig_exists = Path.exists

    def _boom_exists(self: Path) -> bool:
        if "blocked_mirror" in str(self) or "NinetyNineOS_Backups" in str(self):
            raise PermissionError("WinError 5 mock")
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", _boom_exists)
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="tok",
        stores={"ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False)},
    )
    mirror_dir, mirror_ok = _detect_mirror_dir(settings)
    assert mirror_ok is False
    assert "blocked_mirror" in mirror_dir

    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=settings,
                scheduler=SimpleNamespace(
                    status=lambda: {
                        "last_backup_summary": {
                            "ok": True,
                            "stores": {"ninety_nine": {"ok": True}},
                        }
                    }
                ),
            )
        )
    )
    sh = _build_fast_store_health(req)  # type: ignore[arg-type]
    assert sh["ninety_nine"]["backup_ok"] is True
    assert sh["ninety_nine"]["backup_fk_ok"] is True


def test_security_trusted_proxy_rate_limit_and_live_ops_jobs(tmp_path: Path) -> None:
    app = create_app(
        ServerSettings(
            env="test",
            dry_run=True,
            auth_token="real-secret",
            stores={
                "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False)
            },
        )
    )
    with TestClient(app) as client:
        # 10 failed attempts from IP 1.2.3.4 via CF tunnel header
        for _ in range(10):
            r = client.get(
                "/api/hub/tokens",
                headers={"Authorization": "Bearer wrong", "CF-Connecting-IP": "1.2.3.4"},
            )
            assert r.status_code == 401
        # 1.2.3.4 is blocked (429), while another client behind tunnel is NOT blocked
        assert (
            client.get(
                "/api/hub/tokens",
                headers={"Authorization": "Bearer wrong", "CF-Connecting-IP": "1.2.3.4"},
            ).status_code
            == 429
        )
        assert (
            client.get(
                "/api/hub/tokens",
                headers={"Authorization": "Bearer real-secret", "CF-Connecting-IP": "5.6.7.8"},
            ).status_code
            == 200
        )

    # Check enrich_v3_live_ops calls list_recent without error
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                started_at=time.monotonic() - 10.0,
                job_queue=SerialJobQueue(HubEventBus(), dry_run=True),
            )
        )
    )
    enriched = enrich_v3_live_ops(req, "ninety_nine", {"live_feed": []})  # type: ignore[arg-type]
    assert enriched["v3_server"]["mode"] == "server_first"


def test_create_app_default_settings_no_attribute_error() -> None:
    app = create_app()
    assert app.state.settings is not None


def test_patch23_cancel_sale_persistence_and_web_fixes(tmp_path: Path) -> None:
    db_file = tmp_path / "data" / "ledger" / "nnos.sqlite3"
    with LedgerDatabase(db_file, auto_migrate=True) as ldb:
        now = datetime.now(UTC).isoformat()
        with ldb.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, state, lock_version, title, brand, size,
                    category, gender_target, base_list_price_krw, band_list_price_krw,
                    final_sold_price, sold_channel, sourced_at, updated_at
                ) VALUES (
                    'sku-1', 'S001', 'cu-1', 'SOLD', 1, 'Burberry Coat', 'BURBERRY', '100',
                    '아우터', 'MEN', 50000, 25000, 25000, 'band', ?, ?
                );
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO band_ledger_posts (
                    band_pid, post_uid, post_url, account_id, title, list_price_krw,
                    sold_price_krw, post_status, comment_count, winning_comment,
                    buyer_name, posted_at, last_synced_at, updated_at
                ) VALUES (
                    'bp-1', 'u-1', 'https://www.band.us/band/1/post/bp-1', 'default',
                    'Burberry Coat', 25000, 25000, 'SOLD', 1, '낙찰 홍길동',
                    '홍길동', ?, ?, ?
                );
                """,
                (now, now, now),
            )
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id, remote_listing_id,
                    listed_price_krw, listing_status, updated_at
                ) VALUES ('l-1', 'sku-1', 'bunjang', 'default', '999888', 50000, 'ACTIVE', ?);
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, state, lock_version, title, brand, size,
                    category, gender_target, base_list_price_krw, band_list_price_krw,
                    sourced_at, updated_at
                ) VALUES (
                    'sku-2', 'S002', 'cu-2', 'LISTED', 1, 'Ralph Coat', 'RALPH LAUREN', 'L',
                    '아우터', 'MEN', 40000, 20000, ?, ?
                );
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id, remote_listing_id,
                    listed_price_krw, listing_status, updated_at
                ) VALUES ('l-2', 'sku-2', 'bunjang', 'default', '777666', 40000, 'ACTIVE', ?);
                """,
                (now,),
            )

        # Rotation candidates must support sort_by='oldest' and return reason + bunjang_pid
        rot = list_bunjang_rotation_candidates(
            ldb, store_id="ninety_nine", sort_by="oldest", search="ralph"
        )
        assert rot["total_count"] == 1
        assert rot["items"][0]["bunjang_pid"] == "777666"
        assert rot["items"][0]["bunjang_active"] is True
        assert rot["items"][0]["reason"]

    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="admin-tok",
        stores={"ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False)},
    )
    app = create_app(settings)
    headers = {"Authorization": "Bearer admin-tok"}
    with TestClient(app) as client:
        cancel = client.post(
            "/api/stores/ninety_nine/pickup/cancel-sale",
            json={
                "channel_code": "band",
                "item_key": "bp-1",
                "sku_id": "sku-1",
                "reason": "노쇼",
            },
            headers=headers,
        )
        assert cancel.status_code == 200
        assert cancel.json()["cancelled"] is True

        # Verify pickup_actions.js imports formatKrw and exports cancelSale
        pa = client.get("/pickup/modules/pickup_actions.js")
        assert pa.status_code == 200
        assert "import { escapeHtml, formatKrw, photoOrigUrls }" in pa.text
        assert "export async function cancelSale" in pa.text

        # Verify rotation.js uses search= and system_ops.js passes subtitle:
        rot_js = client.get("/admin/tabs/rotation.js")
        assert rot_js.status_code == 200
        assert "&search=" in rot_js.text

        sys_ops = client.get("/admin/tabs/system_ops.js")
        assert sys_ops.status_code == 200
        assert "subtitle:" in sys_ops.text

    # Reload via list_sold_pickup_items preserves cancelled flag
    with LedgerDatabase(db_file, auto_migrate=False) as ldb:
        snap = list_sold_pickup_items(ldb, store_id="ninety_nine", channel="band", period="7d")
        matched = [x for x in snap["items"] if x["item_key"] == "bp-1"]
        assert len(matched) == 1
        assert matched[0]["cancelled"] is True
        assert matched[0]["cancel_reason"] == "노쇼"
        with ldb.read_connection() as conn:
            row = conn.execute("SELECT state FROM skus WHERE sku_id = 'sku-1';").fetchone()
            assert row["state"] == "LISTED"
