"""Zero-Qt 24/7 Headless Hub Daemon for Mini-PC deployment (v2.5)."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict
from typing import Any

from nnos.domain.entities import kst_now
from nnos.hub.event_bus import HubEventBus
from nnos.hud.viewmodels.dashboard_telemetry import (
    read_daily_platform_sales,
    read_ops_health_summary,
    read_other_channel_month_sales,
    read_platform_status_snapshots,
)
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine

logger = logging.getLogger(__name__)


class HeadlessHubDaemon:
    """Runs multi-store AutonomousClockworkEngines headlessly without PyQt6.

    Designed for 24/7 operation on an N100 mini-PC (home/store Korean IP),
    sharing the exact SQLite WAL ledger and telemetry queries used by the desktop HUD.
    """

    def __init__(
        self,
        *,
        runtimes: dict[str, Any],
        engines: dict[str, AutonomousClockworkEngine] | None = None,
        event_bus: HubEventBus | None = None,
        tick_interval_sec: float = 5.0,
    ) -> None:
        if not runtimes:
            raise ValueError("HeadlessHubDaemon requires at least one store runtime")
        self._runtimes: dict[str, Any] = dict(runtimes)
        self._engines: dict[str, AutonomousClockworkEngine] = (
            dict(engines)
            if engines is not None
            else {
                store_id: AutonomousClockworkEngine(
                    rt.db,
                    rt,
                    store_profile_id=store_id,
                    startup_grace_sec=90 if store_id == "ninety_nine" else 135,
                )
                for store_id, rt in self._runtimes.items()
            }
        )
        self._event_bus = event_bus or HubEventBus()
        self._tick_interval_sec = max(0.2, float(tick_interval_sec))
        self._started_at = time.monotonic()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def event_bus(self) -> HubEventBus:
        return self._event_bus

    @property
    def store_ids(self) -> tuple[str, ...]:
        return tuple(self._runtimes.keys())

    @property
    def uptime_sec(self) -> float:
        return round(max(0.0, time.monotonic() - self._started_at), 1)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="nnos-headless-hub",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout_sec: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_sec)
        self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            for store_id in self.store_ids:
                if self._stop_event.is_set():
                    break
                self.tick_store_once(store_id)
            self._stop_event.wait(self._tick_interval_sec)

    def tick_store_once(self, store_id: str) -> dict[str, Any] | None:
        engine = self._engines.get(store_id)
        if engine is None:
            return None
        gear = engine.pick_next_due_gear()
        if gear is None:
            return None
        result = engine.run_gear(gear)
        payload = {
            "gear_id": result.gear_id,
            "label": result.label,
            "status": result.status,
            "detail": result.detail,
            "changed_count": result.changed_count,
        }
        self._event_bus.publish("clockwork_finished", store_id, payload)
        if result.changed_count > 0:
            self._event_bus.publish("ledger_changed", store_id, payload)
        return payload

    def trigger_gear(self, store_id: str, gear_id: str | None = None) -> dict[str, Any]:
        engine = self._engines.get(store_id)
        if engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        gear = None
        gears = tuple(getattr(engine, "_gears", ()))
        if gear_id:
            for candidate in gears:
                if candidate.gear_id == gear_id:
                    gear = candidate
                    break
            if gear is None:
                raise KeyError(f"Unknown gear_id: {gear_id}")
        else:
            gear = engine.pick_next_due_gear() or (gears[0] if gears else None)
        if gear is None:
            return {"executed": False, "detail": "No gear available"}
        result = engine.run_gear(gear)
        payload = {
            "executed": True,
            "gear_id": result.gear_id,
            "label": result.label,
            "status": result.status,
            "detail": result.detail,
            "changed_count": result.changed_count,
        }
        self._event_bus.publish("clockwork_finished", store_id, payload)
        return payload

    def health_snapshot(self) -> dict[str, Any]:
        stores_info: dict[str, Any] = {}
        for store_id, engine in self._engines.items():
            stores_info[store_id] = dict(engine.telemetry_status())
        return {
            "ok": True,
            "mode": "headless_hub_v2_5",
            "uptime_sec": self.uptime_sec,
            "subscribers": self._event_bus.subscriber_count,
            "stores": stores_info,
        }

    def get_store_summary(self, store_id: str) -> dict[str, Any]:
        runtime = self._runtimes.get(store_id)
        engine = self._engines.get(store_id)
        if runtime is None or engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")

        now = kst_now()
        today_str = now.date().isoformat()
        with runtime.db.read_connection() as conn:
            bj, bd = read_platform_status_snapshots(conn, now)
            daily = read_daily_platform_sales(conn, now, days=14)
            other_cnt, other_rev = read_other_channel_month_sales(conn, today_str)
            ops_health = read_ops_health_summary(conn, today_str)

        clockwork_status = dict(engine.telemetry_status())
        clockwork_status["recent_activity"] = [
            asdict(item) for item in engine.recent_activity(limit=12)
        ]
        return {
            "store_id": store_id,
            "month": now.month,
            "bunjang": asdict(bj),
            "band": asdict(bd),
            "other_channels": {"sold_count": other_cnt, "revenue_krw": other_rev},
            "combined_month_revenue_krw": (
                bj.sold_30d_revenue_krw + bd.sold_30d_revenue_krw + other_rev
            ),
            "daily_sales_14d": [asdict(row) for row in daily],
            "ops_health": ops_health,
            "clockwork": clockwork_status,
        }

    def confirm_remote_sale(
        self,
        store_id: str,
        *,
        sku_id: str,
        sold_price_krw: int,
        channel_code: str = "karrot",
        hide_bunjang: bool = True,
    ) -> dict[str, Any]:
        runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        if isinstance(sold_price_krw, bool) or not isinstance(sold_price_krw, int):
            raise TypeError("sold_price_krw must be an integer KRW amount")
        if sold_price_krw < 0:
            raise ValueError("sold_price_krw must be >= 0")

        record_fn = getattr(runtime, "record_sale_outcome", None)
        if not callable(record_fn):
            raise RuntimeError("Runtime does not expose record_sale_outcome")

        result = record_fn(
            sku_id,
            final_sold_price_krw=sold_price_krw,
            channel_code=channel_code,
        )
        hide_summary: dict[str, Any] = {}
        if hide_bunjang and str(channel_code).lower() != "bunjang":
            hide_fn = getattr(runtime, "hide_bunjang_skus", None)
            if callable(hide_fn):
                try:
                    raw_hide = hide_fn([sku_id])
                    if isinstance(raw_hide, dict):
                        hide_summary = dict(raw_hide)
                except Exception as exc:
                    hide_summary = {"error": str(exc)}

        payload = {
            "sku_id": sku_id,
            "sold_price_krw": sold_price_krw,
            "channel_code": channel_code,
            "bunjang_hide": hide_summary,
            "recorded": bool(result is not None),
        }
        self._event_bus.publish("sale_confirmed", store_id, payload)
        self._event_bus.publish("ledger_changed", store_id, payload)
        return payload


__all__ = ["HeadlessHubDaemon"]
