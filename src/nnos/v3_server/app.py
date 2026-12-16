"""FastAPI application factory for Ninety-Nine OS v3 Server."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from nnos.hub.auth_tokens import HubTokenRegistry
from nnos.hub.event_bus import HubEventBus
from nnos.hub.web_push import HubWebPushManager
from nnos.v3_server import __version__
from nnos.v3_server.config import ServerSettings
from nnos.v3_server.daemon_bridge import DaemonBridge
from nnos.v3_server.db import DatabaseRegistry
from nnos.v3_server.job_queue import SerialJobQueue
from nnos.v3_server.logging_setup import configure_v3_logging
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.routers import (
    admin_hub,
    channels,
    events,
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


def create_app(
    settings: ServerSettings | None = None,
    *,
    daemon: Any | None = None,
) -> FastAPI:
    resolved = settings or ServerSettings.from_env(Path(".env.staging"))
    log_file = configure_v3_logging(resolved.state_dir)
    event_bus = HubEventBus()
    db_registry = DatabaseRegistry(resolved.stores)
    job_queue = SerialJobQueue(event_bus, dry_run=resolved.dry_run)
    daemon_bridge = DaemonBridge(resolved, event_bus, daemon=daemon)
    daemon_bridge.register_job_handlers(job_queue)
    rate_limiter = AuthRateLimiter()
    notifications = NotificationStore(resolved.state_dir / "notifications_v3.json")
    token_registry = HubTokenRegistry(
        master_token=resolved.auth_token,
        storage_path=resolved.state_dir / "hub_tokens_v3.json",
    )
    push_manager = HubWebPushManager(data_dir=resolved.state_dir)
    scheduler = MaintenanceScheduler(
        resolved,
        db_registry,
        rate_limiter,
        notifications,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        daemon_bridge.start()
        job_queue.start()
        scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()
            job_queue.stop()
            daemon_bridge.stop()

    app = FastAPI(
        title="Ninety-Nine OS v3 Core Server",
        version=__version__,
        lifespan=lifespan,
    )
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

    app.add_middleware(SecurityHeadersMiddleware, max_body_bytes=resolved.max_body_bytes)

    app.include_router(health.router)
    app.include_router(ledger.router)
    app.include_router(ops.router)
    app.include_router(admin_hub.router)
    app.include_router(channels.router)
    app.include_router(pwa_bridge.router)
    app.include_router(push.router)
    app.include_router(jobs.router)
    app.include_router(ingest.router)
    app.include_router(events.router)
    app.include_router(legacy_compat.router)
    app.include_router(webapp.router)
    return app