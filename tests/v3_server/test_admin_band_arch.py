"""Architecture & SSOT regression tests for Admin Naver Band tab."""

from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.domain.entities import KST
from nnos.domain.enums import SchedulerTaskStatus
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mobile_band_repo import (
    _extract_scheduled_at,
    _read_damine_closing_status,
    read_band_monitor_snapshot,
)
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig


def test_mobile_band_repo_has_zero_services_imports() -> None:
    repo_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "nnos"
        / "ledger"
        / "mobile_band_repo.py"
    )
    tree = ast.parse(repo_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("nnos.services"), (
                f"Layer DAG violation: {node.module}"
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("nnos.services"), (
                    f"Layer DAG violation: {alias.name}"
                )


def test_extract_scheduled_at_prefers_scheduled_for_kst() -> None:
    payload = {
        "scheduled_for_kst": "2026-12-21T10:00:00+09:00",
        "scheduled_at": "2026-12-21T09:00:00+09:00",
    }
    assert _extract_scheduled_at(payload, "fallback_a", "fallback_b") == "2026-12-21T10:00:00+09:00"


def test_damine_closing_status_strips_bloated_details_list(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    CheckpointRepository(db).upsert_checkpoint(
        "damine_winner_mention_2105",
        status=SchedulerTaskStatus.SUCCEEDED,
        last_planned_for_date="2026-12-20",
        last_started_at="2026-12-20T21:05:01+09:00",
        last_succeeded_at="2026-12-20T21:08:13+09:00",
        detail={
            "scanned_today_posts": 83,
            "posted": 14,
            "details": [{"post_url": f"https://band.us/p/{i}"} for i in range(83)],
            "uploader_summaries": [{"status": "DONE"}],
        },
    )
    with db.read_connection() as conn:
        status = _read_damine_closing_status(
            conn, "damine", datetime(2026, 12, 20, 22, 30, tzinfo=KST)
        )
    cp = status["checkpoints"][0]
    assert cp["detail"]["scanned_today_posts"] == 83
    assert cp["detail"]["posted"] == 14
    assert "details" not in cp["detail"]
    assert "uploader_summaries" not in cp["detail"]


def test_band_monitor_snapshot_allows_up_to_500_per_bucket(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    with db.write_transaction() as conn:
        for i in range(150):
            conn.execute(
                """
                INSERT INTO band_ledger_posts (
                    band_pid, post_uid, post_url, band_id, account_id,
                    title, list_price_krw, post_status, posted_at, updated_at
                ) VALUES (?, ?, ?, '72376285', 'default', ?, 10000, 'ACTIVE',
                          '2026-12-20T10:00:00+09:00', '2026-12-20T10:00:00+09:00')
                """,
                (f"72376285_{i}", str(i), f"https://band.us/p/{i}", f"상품 {i}"),
            )
    snap = read_band_monitor_snapshot(db, store_id="damine", limit_per_bucket=500)
    assert len(snap["active_posts"]) == 150


def test_band_permission_hard_invalidates_overview_cache(tmp_path: Path) -> None:
    store_dir = tmp_path / "damine"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    rt = SimpleNamespace(
        db=db,
        set_band_comment_permission=lambda target_label, **kw: {
            "ok": True,
            "permission": target_label,
        },
    )
    daemon = HeadlessHubDaemon(runtimes={"damine": rt})
    daemon.set_damine_band_comment_permission = lambda sid, target_label: {
        "ok": True,
        "permission": target_label,
    }
    settings = ServerSettings(
        env="production",
        auth_token="adm-secret-token",
        state_dir=tmp_path / "logs",
        stores={
            "damine": StoreConfig(
                store_id="damine",
                display_name="다미네",
                data_dir=store_dir,
                is_damine=True,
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
        # Seed cache key directly as if warmed
        get_hub_cache().get_or_set_swr(
            "band:damine:500", 60.0, 300.0, lambda: {"stale_marker": True}
        )
        res = client.post(
            "/api/stores/damine/band/permission",
            headers=headers,
            json={"target_label": "리더와 공동리더"},
        )
        assert res.status_code == 200
        # Hard invalidation removes the entry completely (warming fallback returned)
        ov = client.get("/api/stores/damine/band/overview", headers=headers)
        assert ov.status_code == 200
        assert "stale_marker" not in ov.json()


def test_shared_api_includes_band_overview_refreshed() -> None:
    api_js = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "nnos"
        / "hub"
        / "web"
        / "shared"
        / "api.js"
    ).read_text(encoding="utf-8")
    assert '"band_overview_refreshed"' in api_js
