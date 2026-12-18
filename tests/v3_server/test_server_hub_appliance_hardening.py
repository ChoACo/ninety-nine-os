"""Verification tests for Server PC Hub hardening, ETag cache busting, and ASGI middleware."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nnos.hub.event_bus import HubEventBus
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.db import DatabaseRegistry, StoreDatabase
from nnos.v3_server.job_queue import PRIORITY_LOCKOUT, PRIORITY_NORMAL, SerialJobQueue
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.routers.admin.diagnostics import router as diag_router
from nnos.v3_server.routers.webapp import router as webapp_router
from nnos.v3_server.scheduler import MaintenanceScheduler
from nnos.v3_server.security import AuthRateLimiter, SecurityHeadersMiddleware, verify_admin_token
from nnos.v3_server.system.overload_guard import SystemOverloadGuard
from nnos.v3_server.system.windows_boot import inspect_windows_boot_config

KST = timezone(timedelta(hours=9))


def test_web_assets_version_340_no_cw_and_etag_304() -> None:
    web_root = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hub" / "web"
    stale_refs: list[str] = []
    for p in list(web_root.rglob("*.js")) + list(web_root.rglob("*.html")):
        txt = p.read_text(encoding="utf-8")
        for m in re.finditer(r"\?v=(\d+)", txt):
            if m.group(1) != "340":
                stale_refs.append(f"{p.name}:?v={m.group(1)}")
    assert not stale_refs, f"Stale asset versions found: {stale_refs}"

    ctrl_txt = (web_root / "admin" / "tabs" / "control.js").read_text(encoding="utf-8")
    assert re.search(r"\bcw\b", ctrl_txt) is None

    app = FastAPI()
    app.include_router(webapp_router)
    client = TestClient(app)

    res = client.get("/admin/tabs/control.js?v=340")
    assert res.status_code == 200
    assert "must-revalidate" in res.headers.get("cache-control", "")
    etag = res.headers.get("etag", "")
    assert etag.startswith('"') and etag.endswith('"')

    res_304 = client.get("/admin/tabs/control.js?v=340", headers={"If-None-Match": etag})
    assert res_304.status_code == 304
    assert res_304.headers.get("etag") == etag


def test_pure_asgi_security_headers_body_limit_and_slow_log(caplog) -> None:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware, max_body_bytes=1200)

    @app.post("/echo")
    async def echo() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/slow")
    def slow() -> dict[str, bool]:
        time.sleep(1.05)
        return {"ok": True}

    client = TestClient(app)
    ok_res = client.post("/echo", content=b"x" * 100)
    assert ok_res.status_code == 200
    assert ok_res.headers.get("x-content-type-options") == "nosniff"
    assert ok_res.headers.get("x-frame-options") == "SAMEORIGIN"

    big_res = client.post("/echo", content=b"x" * 2048)
    assert big_res.status_code == 413

    with caplog.at_level(logging.WARNING, logger="nnos.v3_server.access"):
        slow_res = client.get("/slow")
        assert slow_res.status_code == 200
    assert any("GET /slow -> 200" in rec.message for rec in caplog.records)


def test_store_db_checkpoint_and_scheduler_state_persistence(tmp_path: Path) -> None:
    cfg = StoreConfig(store_id="ninety_nine", display_name="99", data_dir=tmp_path)
    sdb = StoreDatabase(cfg)
    sdb.run_write(
        lambda conn: conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY);")
    )
    with sdb.read_conn() as c1, sdb.read_conn() as c2:
        assert c1 is c2
    ck = sdb.checkpoint_and_optimize()
    assert ck["ok"] is True

    settings = ServerSettings(
        env="test",
        dry_run=True,
        state_dir=tmp_path / "state",
        stores={"ninety_nine": cfg},
    )
    reg = DatabaseRegistry(settings.stores)
    notifs = NotificationStore(settings.state_dir / "notifications.json")
    sched1 = MaintenanceScheduler(settings, reg, AuthRateLimiter(), notifs)
    summary = sched1.run_all_backups_now()
    assert summary["ok"] is True
    assert sched1.status()["last_backup_date"] is not None

    sched2 = MaintenanceScheduler(settings, reg, AuthRateLimiter(), notifs)
    assert sched2.status()["last_backup_date"] == sched1.status()["last_backup_date"]
    assert sched2.status()["last_backup_summary"] is not None


def test_serial_job_queue_persistence_and_lockout_condition(tmp_path: Path) -> None:
    q_path = tmp_path / "job_queue.json"
    bus = HubEventBus()
    def lock_now() -> datetime:
        return datetime(2026, 12, 19, 21, 0, 0, tzinfo=KST)

    jq1 = SerialJobQueue(bus, dry_run=True, now_fn=lock_now, persistence_path=q_path)
    stale_job = jq1.enqueue(
        store_id="ninety_nine", job_type="noop", priority=PRIORITY_LOCKOUT
    )
    stale_job.status = "running"
    with jq1._lock:
        jq1._save_persisted_unlocked()

    def free_now() -> datetime:
        return datetime(2026, 12, 19, 12, 0, 0, tzinfo=KST)

    jq2 = SerialJobQueue(bus, dry_run=True, now_fn=free_now, persistence_path=q_path)
    assert jq2.get(stale_job.job_id) is not None
    assert jq2.get(stale_job.job_id).status == "failed"

    ran: list[str] = []
    jq2.register_handler("demo", lambda rec: {"ran": ran.append(rec.job_id) or True})
    job = jq2.enqueue(store_id="ninety_nine", job_type="demo", priority=PRIORITY_NORMAL)
    jq2.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and jq2.get(job.job_id).status != "completed":
            time.sleep(0.05)
        assert jq2.get(job.job_id).status == "completed"
    finally:
        jq2.stop()


def test_appliance_mode_opt_in_disk_guard_and_live_diagnostics(tmp_path: Path) -> None:
    boot_ro = inspect_windows_boot_config("03:00", dry_run=True)
    assert boot_ro["appliance_mode"] is False
    assert boot_ro["ok"] is True

    notifs = NotificationStore(tmp_path / "notifs.json")
    guard = SystemOverloadGuard(
        notifications=notifs,
        disk_check_path=tmp_path,
        disk_warn_free_gb=999_999.0,
        enabled=False,
    )
    guard._check_disk_headroom()
    assert notifs.unread_count() == 1

    app = create_app(
        ServerSettings(
            env="test",
            dry_run=True,
            appliance_mode=False,
            state_dir=tmp_path / "state",
            stores={"ninety_nine": StoreConfig("ninety_nine", "99", tmp_path)},
        )
    )
    assert app.state.settings.appliance_mode is False

    # Verify diagnostics overlays live uptime_sec even on SWR cache hits
    get_hub_cache().invalidate("diag:", hard=True)
    d_app = FastAPI()
    d_app.include_router(diag_router)
    d_app.state.started_at = time.monotonic() - 10.0
    d_app.state.settings = SimpleNamespace(
        env="production",
        state_dir=tmp_path,
        backup_mirror_dir=None,
        stores={"ninety_nine": StoreConfig("ninety_nine", "99", tmp_path)},
    )
    d_app.state.daemon_bridge = SimpleNamespace(
        is_attached=False, status_snapshot=lambda: {"attached": False}
    )
    d_app.state.event_bus = HubEventBus()
    d_app.state.notifications = notifs
    d_app.state.scheduler = SimpleNamespace(status=lambda: {"running": True})
    d_app.state.db_registry = DatabaseRegistry(d_app.state.settings.stores)
    d_app.state.system_guard = guard
    d_app.dependency_overrides[verify_admin_token] = lambda: None

    d_client = TestClient(d_app)
    d_client.get("/api/hub/diagnostics?refresh=true")
    deadline = time.monotonic() + 3.0
    r1_json: dict = {}
    while time.monotonic() < deadline:
        r1 = d_client.get("/api/hub/diagnostics")
        assert r1.status_code == 200
        r1_json = r1.json()
        if "uptime_sec" in r1_json:
            break
        time.sleep(0.05)
    u1 = r1_json["uptime_sec"]
    time.sleep(0.15)
    r2 = d_client.get("/api/hub/diagnostics")
    assert r2.status_code == 200
    assert r2.json()["uptime_sec"] > u1
