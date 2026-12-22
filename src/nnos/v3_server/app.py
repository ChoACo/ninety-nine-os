"""FastAPI application factory for Ninety-Nine OS v3 Server."""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from nnos.hub.auth_tokens import HubTokenRegistry
from nnos.hub.event_bus import HubEventBus
from nnos.hub.web_push import HubWebPushManager
from nnos.v3_server import __version__
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings
from nnos.v3_server.daemon_bridge import DaemonBridge
from nnos.v3_server.db import DatabaseRegistry
from nnos.v3_server.job_queue import SerialJobQueue
from nnos.v3_server.logging_setup import configure_v3_logging
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.routers import (
    admin_hub,
    ai_director,
    bunjang_up,
    channels,
    control_plane,
    events,
    executive,
    health,
    ingest,
    jobs,
    ledger,
    legacy_compat,
    ops,
    push,
    pwa_bridge,
    webapp,
)
from nnos.v3_server.scheduler import MaintenanceScheduler
from nnos.v3_server.security import AuthRateLimiter, SecurityHeadersMiddleware
from nnos.v3_server.system_guard import (
    SystemOverloadGuard,
    ensure_windows_autologon_and_daily_reboot,
    inspect_windows_boot_config,
)

_CACHE_INVALIDATING_EVENTS: frozenset[str] = frozenset(
    {
        "ledger_changed",
        "pickup_updated",
        "sale_confirmed",
        "band_sold_detected",
        "bunjang_sold_detected",
        "band_posts_synced",
        "band_updated",
        "rotation_start_price_updated",
        "rotation_publish_finished",
        "band_rotation_finished",
        "bunjang_sync_finished",
        "clockwork_finished",
        "clockwork_state_changed",
        "damine_winner_mention_finished",
        "damine_comment_permission",
        "closing_result",
        "exception_resolved",
        "optimization_updated",
        "sku_synced",
        "sku_ingested",
        "media_synced",
    }
)


def _forward_storefront_pulse_async(ev: Any) -> None:
    """Emit PII-free live activity pulse to ninety-nine-vintage when configured (fail-open)."""
    import os

    vintage_url = os.getenv("NNOS_VINTAGE_URL", "").strip()
    hmac_secret = os.getenv("OS_PULSE_HMAC_SECRET", "").strip()
    if not vintage_url or not hmac_secret:
        return
    event_map = {
        "band_sold_detected": ("CROSS_CHANNEL_SOLD", "네이버 밴드"),
        "bunjang_sold_detected": ("CROSS_CHANNEL_SOLD", "번개장터"),
        "sale_confirmed": ("CROSS_CHANNEL_SOLD", "전 채널"),
        "sku_ingested": ("NEW_DROP_BATCH", "신상 입고"),
        "optimization_updated": ("PRICE_DROP", "가격 인하"),
    }
    mapped = event_map.get(str(getattr(ev, "event_type", "") or ""))
    if mapped is None:
        return
    pulse_type, default_channel = mapped
    data = getattr(ev, "payload", None)
    if not isinstance(data, dict):
        data = {}
    title = str(data.get("title") or data.get("sku_code") or f"{default_channel} 실시간 업데이트")
    idem = str(
        data.get("idempotency_key")
        or f"{pulse_type.lower()}:{getattr(ev, 'store_id', 'nn')}:{getattr(ev, 'seq', 0)}"
    )

    def _send() -> None:
        from nnos.channels.storefront.pulse_emitter import (
            PulseOutboxStore,
            PulsePayload,
        )

        pulse = PulsePayload(
            idempotency_key=idem,
            event_type=pulse_type,
            channel_label=str(data.get("channel_label") or default_channel),
            title=title,
            brand=str(data["brand"]) if data.get("brand") else None,
            price_krw=(
                int(data["price_krw"]) if isinstance(data.get("price_krw"), int) else None
            ),
            discount_pct=(
                int(data["discount_pct"]) if isinstance(data.get("discount_pct"), int) else None
            ),
        )
        state_dir = Path(os.getenv("NNOS_STATE_DIR", "") or Path.home() / ".nnos_state")
        outbox = PulseOutboxStore(state_dir / "pulse_outbox.sqlite3")
        outbox.enqueue(pulse)
        outbox.drain_due(base_url=vintage_url, hmac_secret=hmac_secret, limit=10)

    threading.Thread(target=_send, name="nnos-pulse-emit", daemon=True).start()


def _start_cache_invalidation_listener(
    event_bus: HubEventBus,
    stop_event: threading.Event,
) -> threading.Thread:
    """Keep TtlCache synchronized with every daemon/clockwork/router mutation event."""

    def _run() -> None:
        cache = get_hub_cache()
        with event_bus.subscribe() as q:
            while not stop_event.is_set():
                try:
                    ev = q.get(timeout=0.3)
                except queue.Empty:
                    continue
                if ev.event_type in _CACHE_INVALIDATING_EVENTS:
                    sid = str(ev.store_id or "").strip()
                    if sid in {"", "all", "system", "hub"}:
                        cache.invalidate("", hard=True)
                    else:
                        cache.invalidate_store(sid, hard=True)
                    _forward_storefront_pulse_async(ev)

    t = threading.Thread(
        target=_run,
        name="nnos-cache-invalidator",
        daemon=True,
    )
    t.start()
    return t


def _resolve_master_data_dir(settings: ServerSettings) -> Path:
    nn_store = settings.stores.get("ninety_nine")
    if nn_store is not None and nn_store.data_dir.exists():
        return nn_store.data_dir
    return settings.state_dir


def _has_saved_tokens(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return bool(raw.get("tokens")) if isinstance(raw, dict) else False
    except Exception:
        return False


def _resolve_token_storage_path(settings: ServerSettings, master_dir: Path) -> Path:
    candidates = [
        master_dir / "hub_tokens.json",
        settings.state_dir / "hub_tokens_v3.json",
        Path.home() / "AppData" / "Local" / "NinetyNineOS" / "hub_tokens.json",
    ]
    for cand in candidates:
        if _has_saved_tokens(cand):
            return cand
    for cand in candidates:
        if cand.is_file():
            return cand
    return settings.state_dir / "hub_tokens_v3.json"


def create_app(
    settings: ServerSettings | None = None,
    *,
    daemon: Any | None = None,
) -> FastAPI:
    resolved = settings or ServerSettings.from_env(Path(".env.staging"))
    log_file = configure_v3_logging(resolved.state_dir)
    event_bus = HubEventBus()
    db_registry = DatabaseRegistry(resolved.stores)
    q_path = resolved.state_dir / "job_queue_v3.json" if resolved.env != "test" else None
    job_queue = SerialJobQueue(
        event_bus,
        dry_run=resolved.dry_run,
        persistence_path=q_path,
    )
    daemon_bridge = DaemonBridge(resolved, event_bus, daemon=daemon)
    daemon_bridge.register_job_handlers(job_queue)
    rate_limiter = AuthRateLimiter()
    notifications = NotificationStore(resolved.state_dir / "notifications_v3.json")

    master_dir = _resolve_master_data_dir(resolved)
    token_storage = _resolve_token_storage_path(resolved, master_dir)
    token_registry = HubTokenRegistry(
        master_token=resolved.auth_token,
        storage_path=token_storage,
    )
    push_manager = HubWebPushManager(data_dir=master_dir)
    scheduler = MaintenanceScheduler(
        resolved,
        db_registry,
        rate_limiter,
        notifications,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cache_sync_stop = threading.Event()
        _start_cache_invalidation_listener(event_bus, cache_sync_stop)
        daemon_bridge.start()
        if hasattr(push_manager, "start_event_listener"):
            push_manager.start_event_listener(event_bus)
        job_queue.start()
        scheduler.start()
        app.state.system_guard.start()
        if resolved.env != "test":
            try:
                if resolved.appliance_mode:
                    cfg = ensure_windows_autologon_and_daily_reboot("03:00")
                else:
                    cfg = inspect_windows_boot_config("03:00")
                app.state.system_guard.set_boot_config(cfg)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Failed inspecting/configuring 03:00 daily reboot: %s", exc
                )
        try:
            yield
        finally:
            cache_sync_stop.set()
            app.state.system_guard.stop()
            scheduler.stop()
            job_queue.stop()
            if hasattr(push_manager, "stop"):
                push_manager.stop()
            daemon_bridge.stop()

    app = FastAPI(
        title="Ninety-Nine OS v3 Core Server",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.started_at = time.monotonic()
    app.state.settings = resolved
    app.state.log_file = log_file
    app.state.event_bus = event_bus
    app.state.db_registry = db_registry
    app.state.job_queue = job_queue
    app.state.daemon_bridge = daemon_bridge
    app.state.rate_limiter = rate_limiter
    app.state.notifications = notifications
    app.state.token_registry = token_registry
    app.state.push_manager = push_manager
    app.state.scheduler = scheduler
    system_guard = SystemOverloadGuard(
        daemon_bridge=daemon_bridge,
        notifications=notifications,
        daily_reboot_time="03:00",
        disk_check_path=resolved.state_dir,
        disk_warn_free_gb=resolved.disk_warn_free_gb,
        heartbeat_ping_url=resolved.heartbeat_ping_url,
        enabled=(resolved.env != "test"),
    )
    app.state.system_guard = system_guard

    app.add_middleware(SecurityHeadersMiddleware, max_body_bytes=resolved.max_body_bytes)

    app.include_router(health.router)
    app.include_router(ledger.router)
    app.include_router(ai_director.router)
    app.include_router(ops.router)
    app.include_router(admin_hub.router)
    app.include_router(bunjang_up.router)
    app.include_router(executive.router)
    app.include_router(control_plane.router)
    app.include_router(channels.router)
    app.include_router(pwa_bridge.router)
    app.include_router(push.router)
    app.include_router(jobs.router)
    app.include_router(ingest.router)
    app.include_router(events.router)
    app.include_router(legacy_compat.router)
    app.include_router(webapp.router)
    return app
