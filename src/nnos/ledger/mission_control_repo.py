"""PR-85: Read-only SQLite repository for Mission Control & Mobile Command snapshots."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from nnos.domain.entities import KST, kst_week_key
from nnos.domain.enums import BudgetBucket, BudgetMode, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.dashboard_telemetry_repo import (
    DailyPlatformSalesRow,
    PlatformStatusSnapshot,
    read_daily_platform_sales,
    read_karrot_month_sales,
    read_offline_month_sales,
    read_ops_health_summary,
    read_other_channel_month_sales,
    read_platform_status_snapshots,
)

CHECKPOINT_KEYS: tuple[str, ...] = (
    "SYNC_SOLD_ALL",
    "LIQUIDATE_14D",
    "PRICE_MARKDOWN",
    "BAND_NEXT_DAY_10AM_RESERVE",
    "IDLE_MAINTENANCE",
)
INVENTORY_STATES: tuple[SkuState, ...] = tuple(SkuState)
WEEKLY_BUCKET_LIMIT_MICRO_USD = 5_000_000


@dataclass(frozen=True, slots=True)
class InventorySnapshot:
    counts: tuple[tuple[str, int], ...]
    revenue_krw: int
    cost_krw: int
    net_margin_krw: int

    def count(self, state: str | SkuState) -> int:
        key = state.value if isinstance(state, SkuState) else state
        return dict(self.counts).get(key, 0)


@dataclass(frozen=True, slots=True)
class BudgetBucketSnapshot:
    bucket: str
    committed_micro_usd: int
    limit_micro_usd: int
    mode: str

    @property
    def spent_usd(self) -> float:
        return self.committed_micro_usd / 1_000_000

    @property
    def limit_usd(self) -> float:
        return self.limit_micro_usd / 1_000_000

    @property
    def utilization_percent(self) -> int:
        if self.limit_micro_usd == 0:
            return 0
        return min(100, self.committed_micro_usd * 100 // self.limit_micro_usd)


@dataclass(frozen=True, slots=True)
class CheckpointSnapshot:
    task_key: str
    status: str
    succeeded: bool
    last_planned_for_date: str | None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ExceptionItem:
    item_id: str
    kind: str
    title: str
    sku_id: str
    sku_code: str
    listing_id: str | None = None
    job_id: str | None = None
    channel_code: str | None = None
    price_krw: int | None = None
    evidence: str = ""
    error_reason: str = ""
    reconcile_required: bool = False


@dataclass(frozen=True, slots=True)
class ChannelHealthSnapshot:
    channel_code: str
    status: str
    active_count: int = 0
    synced_count: int = 0
    pending_count: int = 0
    error_count: int = 0


@dataclass(frozen=True, slots=True)
class BusinessKpiSnapshot:
    """Practical operating KPIs computed in one SQLite aggregate statement."""

    inventory_count: int = 0
    inventory_value_krw: int = 0
    visible_count: int = 0
    hidden_count: int = 0
    recent_revenue_krw: int = 0
    recent_sale_count: int = 0
    daily_revenue_krw: int = 0
    average_ticket_krw: int = 0
    learned_sale_count: int = 0
    average_days_to_sell: float | None = None
    synced_count: int = 0
    dirty_count: int = 0
    sync_error_count: int = 0
    optimization_pending_count: int = 0
    peak_count: int = 0
    shoulder_count: int = 0
    off_season_count: int = 0
    unlisted_count: int = 0
    platform_count: int = 0
    platform_selling_count: int = 0
    platform_hidden_count: int = 0
    platform_dirty_count: int = 0
    platform_sold_count: int = 0


@dataclass(frozen=True, slots=True)
class PortfolioTierSnapshot:
    market_tier: str
    inventory_count: int
    inventory_value_krw: int
    value_share_percent: float


@dataclass(frozen=True, slots=True)
class ActionSkuSnapshot:
    sku_id: str
    title: str
    pid: str
    age_days: int
    views: int
    price_krw: int
    brand: str = ""



@dataclass(frozen=True, slots=True)
class MissionControlLedgerData:
    """Pure ledger-layer snapshot payload produced inside a single WAL read transaction."""

    captured_at: datetime
    inventory: InventorySnapshot
    budgets: tuple[BudgetBucketSnapshot, ...]
    checkpoints: tuple[CheckpointSnapshot, ...]
    next_day_10am_reserved: bool
    exceptions: tuple[ExceptionItem, ...]
    channel_health: tuple[ChannelHealthSnapshot, ...]
    business: BusinessKpiSnapshot
    portfolio: tuple[PortfolioTierSnapshot, ...]
    stale_inventory: tuple[ActionSkuSnapshot, ...]
    high_view_inventory: tuple[ActionSkuSnapshot, ...]
    dirty_inventory: tuple[ActionSkuSnapshot, ...]
    market_warehouse_total: int
    market_warehouse_sold: int
    bunjang_status: PlatformStatusSnapshot
    band_status: PlatformStatusSnapshot
    daily_platform_sales: tuple[DailyPlatformSalesRow, ...]
    other_month_sold_count: int
    other_month_revenue_krw: int
    karrot_month_sold_count: int
    karrot_month_revenue_krw: int
    offline_month_sold_count: int
    offline_month_revenue_krw: int
    ops_need_hide_count: int
    ops_grace_7d_ready_count: int
    ops_double_sale_warning_count: int


class MissionControlReadRepository:
    """Read-only SQLite aggregate queries for desktop HUD and mobile web control."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._db = db

    def read_exceptions_only(self) -> tuple[ExceptionItem, ...]:
        """Read only actionable exceptions in a single lightweight WAL read connection."""
        with self._db.read_connection() as conn:
            return self._read_exceptions(conn)

    def read_ledger_data(self, captured_at: datetime) -> MissionControlLedgerData:
        """Read all Mission Control aggregates in a single non-blocking WAL read connection."""
        if captured_at.tzinfo is None:
            captured_at = captured_at.replace(tzinfo=KST)
        else:
            captured_at = captured_at.astimezone(KST)
        week_key = kst_week_key(captured_at)

        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS count FROM skus GROUP BY state;"
            ).fetchall()
            counts_by_state = {str(row["state"]): int(row["count"]) for row in rows}
            from nnos.domain.garment_weight import estimate_garment_weight_kg

            sold_rows = conn.execute(
                """
                SELECT category, title, final_sold_price, sourcing_cost_krw
                FROM skus WHERE state = 'SOLD';
                """
            ).fetchall()
            sold_revenue = 0
            sold_cost = 0
            for s_row in sold_rows:
                sold_revenue += int(s_row["final_sold_price"] or 0)
                explicit_cost = int(s_row["sourcing_cost_krw"] or 0)
                if explicit_cost > 0:
                    sold_cost += explicit_cost
                else:
                    w_kg = estimate_garment_weight_kg(
                        str(s_row["category"] or ""), str(s_row["title"] or "")
                    )
                    sold_cost += int(round(w_kg * 5_000))

            # Include standalone Band SOLD posts not linked to a SOLD SKU
            try:
                band_sold_rows = conn.execute(
                    """
                    SELECT category, title,
                           COALESCE(NULLIF(sold_price_krw, 0), list_price_krw, 0) AS price_krw
                    FROM band_ledger_posts
                    WHERE UPPER(post_status) = 'SOLD'
                      AND NOT EXISTS (
                          SELECT 1 FROM cross_channel_links AS ccl
                          JOIN skus AS s ON s.sku_id = ccl.sku_id
                          WHERE ccl.remote_pid = band_ledger_posts.band_pid
                            AND UPPER(ccl.channel_code) = 'BAND'
                            AND s.state = 'SOLD'
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM channel_listings AS cl
                          JOIN skus AS s ON s.sku_id = cl.sku_id
                          WHERE UPPER(cl.channel_code) = 'BAND'
                            AND cl.remote_listing_id = band_ledger_posts.band_pid
                            AND s.state = 'SOLD'
                      );
                    """
                ).fetchall()
                for b_row in band_sold_rows:
                    sold_revenue += int(b_row["price_krw"] or 0)
                    w_kg = estimate_garment_weight_kg(
                        str(b_row["category"] or ""), str(b_row["title"] or "")
                    )
                    sold_cost += int(round(w_kg * 5_000))
            except sqlite3.OperationalError:
                pass
            inventory = InventorySnapshot(
                counts=tuple(
                    (state.value, counts_by_state.get(state.value, 0)) for state in INVENTORY_STATES
                ),
                revenue_krw=sold_revenue,
                cost_krw=sold_cost,
                net_margin_krw=sold_revenue - sold_cost,
            )
            budget_rows = conn.execute(
                """
                SELECT bucket,
                    COALESCE(SUM(CASE WHEN settlement_status = 'SETTLED'
                                      THEN actual_micro_usd ELSE 0 END), 0)
                  + COALESCE(SUM(CASE WHEN settlement_status = 'RESERVED'
                                      THEN reserved_micro_usd ELSE 0 END), 0) AS committed
                FROM api_usage_log
                WHERE week_key_kst = ?
                GROUP BY bucket;
                """,
                (week_key,),
            ).fetchall()
            committed_by_bucket = {str(row["bucket"]): int(row["committed"]) for row in budget_rows}
            budgets = tuple(
                self._budget_snapshot(bucket.value, committed_by_bucket.get(bucket.value, 0))
                for bucket in (BudgetBucket.INTAKE, BudgetBucket.OPS)
            )
            checkpoint_rows = conn.execute(
                """
                SELECT task_key, status, last_planned_for_date, detail_json
                FROM scheduler_checkpoints;
                """
            ).fetchall()
            checkpoint_by_key = {str(row["task_key"]): row for row in checkpoint_rows}
            checkpoints = tuple(
                CheckpointSnapshot(
                    task_key=key,
                    status=(
                        str(checkpoint_by_key[key]["status"])
                        if key in checkpoint_by_key
                        else "IDLE"
                    ),
                    succeeded=(
                        key in checkpoint_by_key
                        and str(checkpoint_by_key[key]["status"]) == "SUCCEEDED"
                    ),
                    last_planned_for_date=(
                        str(checkpoint_by_key[key]["last_planned_for_date"])
                        if key in checkpoint_by_key
                        and checkpoint_by_key[key]["last_planned_for_date"] is not None
                        else None
                    ),
                    detail=self._checkpoint_error_detail(checkpoint_by_key.get(key)),
                )
                for key in CHECKPOINT_KEYS
            )
            reservation = checkpoint_by_key.get("BAND_NEXT_DAY_10AM_RESERVE")
            next_day_reserved = bool(
                reservation is not None
                and str(reservation["status"]) == "SUCCEEDED"
                and reservation["last_planned_for_date"]
            )
            exceptions = self._read_exceptions(conn)
            channel_health = self._read_channel_health(conn)
            business = self._read_business_kpis(conn, captured_at)
            portfolio = self._read_portfolio(conn)
            stale_inventory, high_view_inventory, dirty_inventory = self._read_action_inventory(
                conn, captured_at
            )
            warehouse = conn.execute(
                "SELECT COUNT(*) AS total, SUM(status = 'SOLD') AS sold "
                "FROM market_warehouse_listings;"
            ).fetchone()
            bunjang_status, band_status = read_platform_status_snapshots(conn, captured_at)
            daily_platform_sales = read_daily_platform_sales(
                conn, captured_at, days=captured_at.day
            )
            other_month_cnt, other_month_rev = read_other_channel_month_sales(
                conn, captured_at.date().isoformat()
            )
            karrot_month_cnt, karrot_month_rev = read_karrot_month_sales(
                conn, captured_at.date().isoformat()
            )
            offline_month_cnt, offline_month_rev = read_offline_month_sales(
                conn, captured_at.date().isoformat()
            )
            ops_health = read_ops_health_summary(
                conn, captured_at.date().isoformat()
            )


        return MissionControlLedgerData(
            captured_at=captured_at,
            inventory=inventory,
            budgets=budgets,
            checkpoints=checkpoints,
            next_day_10am_reserved=next_day_reserved,
            exceptions=exceptions,
            channel_health=channel_health,
            business=business,
            portfolio=portfolio,
            stale_inventory=stale_inventory,
            high_view_inventory=high_view_inventory,
            dirty_inventory=dirty_inventory,
            market_warehouse_total=int(warehouse["total"] or 0),
            market_warehouse_sold=int(warehouse["sold"] or 0),
            bunjang_status=bunjang_status,
            band_status=band_status,
            daily_platform_sales=daily_platform_sales,
            other_month_sold_count=other_month_cnt,
            other_month_revenue_krw=other_month_rev,
            karrot_month_sold_count=karrot_month_cnt,
            karrot_month_revenue_krw=karrot_month_rev,
            offline_month_sold_count=offline_month_cnt,
            offline_month_revenue_krw=offline_month_rev,
            ops_need_hide_count=ops_health["need_hide_count"],
            ops_grace_7d_ready_count=ops_health["grace_7d_ready_count"],
            ops_double_sale_warning_count=ops_health["double_sale_warning_count"],
        )

    @staticmethod
    def _read_business_kpis(conn: sqlite3.Connection, captured_at: datetime) -> BusinessKpiSnapshot:
        """Return all headline business and lifecycle metrics in one single-pass query."""
        month = captured_at.month
        row = conn.execute(
            """
            WITH sku_parsed AS (
                SELECT s.sku_id,
                       s.state,
                       s.base_list_price_krw,
                       json_extract(s.attributes_json, '$.bunjang_hidden') AS attr_hidden,
                       CASE WHEN COALESCE(
                                     json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0
                                 ) = 1
                              OR COALESCE(
                                     json_array_length(
                                         json_extract(s.attributes_json, '$.bunjang_dirty_fields')
                                     ),
                                     0
                                 ) > 0
                            THEN 1 ELSE 0 END AS attr_dirty,
                       upper(
                           COALESCE(
                               json_extract(s.attributes_json, '$.garment_season'),
                               'ALL_SEASON'
                           )
                       ) AS season
                FROM skus AS s
            ), bunjang_agg AS (
                SELECT l.sku_id,
                       MAX(CASE WHEN COALESCE(l.remote_listing_id, '') != ''
                                  OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE')
                                THEN 1 ELSE 0 END) AS registered,
                       MAX(CASE WHEN l.listing_status = 'ACTIVE'
                                 AND COALESCE(
                                         sp.attr_hidden,
                                         json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                         0
                                     ) = 0
                                THEN 1 ELSE 0 END) AS visible,
                       MAX(CASE WHEN l.listing_status = 'DELISTED'
                                  OR COALESCE(
                                         sp.attr_hidden,
                                         json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                         0
                                     ) = 1
                                THEN 1 ELSE 0 END) AS hidden,
                       MAX(CASE WHEN l.last_synced_at IS NOT NULL AND l.error_detail = ''
                                 AND sp.attr_dirty = 0
                                THEN 1 ELSE 0 END) AS synced,
                       MAX(CASE WHEN sp.attr_dirty = 1 OR l.last_synced_at IS NULL
                                THEN 1 ELSE 0 END) AS dirty,
                       MAX(CASE WHEN l.error_detail != ''
                                  OR l.listing_status = 'RECONCILE_REQUIRED'
                                THEN 1 ELSE 0 END) AS sync_error,
                       MAX(CASE WHEN l.listing_status = 'SOLD_HERE'
                                THEN 1 ELSE 0 END) AS has_sold_here,
                       MAX(CASE WHEN l.last_synced_at IS NULL THEN 1 ELSE 0 END) AS has_unsynced
                FROM channel_listings AS l
                JOIN sku_parsed AS sp ON sp.sku_id = l.sku_id
                WHERE l.channel_code = 'bunjang'
                GROUP BY l.sku_id
            ), combined AS (
                SELECT sp.sku_id,
                       sp.state,
                       sp.base_list_price_krw AS value_krw,
                       sp.season,
                       COALESCE(ba.registered, 0) AS registered,
                       COALESCE(ba.visible, 0) AS visible,
                       CASE WHEN COALESCE(ba.visible, 0) = 1 THEN 0
                            ELSE COALESCE(ba.hidden, 0) END AS hidden,
                       COALESCE(ba.hidden, 0) AS raw_hidden,
                       CASE WHEN COALESCE(ba.sync_error, 0) = 1
                                  OR COALESCE(ba.dirty, 0) = 1 THEN 0
                            ELSE COALESCE(ba.synced, 0) END AS synced,
                       CASE WHEN COALESCE(ba.sync_error, 0) = 1 THEN 0
                            ELSE COALESCE(ba.dirty, 1) END AS dirty,
                       COALESCE(ba.sync_error, 0) AS sync_error,
                       CASE WHEN sp.attr_dirty = 1 OR COALESCE(ba.has_unsynced, 0) = 1
                            THEN 1 ELSE 0 END AS lifecycle_dirty,
                       COALESCE(ba.has_sold_here, 0) AS has_sold_here,
                       CASE
                         WHEN (sp.season = 'WINTER' AND ? IN (12, 1, 2))
                           OR (sp.season = 'SUMMER' AND ? IN (6, 7, 8))
                           OR (sp.season = 'SPRING_FALL' AND ? IN (3, 4, 9, 10))
                           THEN 'PEAK'
                         WHEN (sp.season = 'WINTER' AND ? IN (3, 11))
                           OR (sp.season = 'SUMMER' AND ? IN (5, 9))
                           OR (sp.season = 'SPRING_FALL' AND ? IN (2, 5, 8, 11))
                           THEN 'SHOULDER'
                         WHEN sp.season IN ('WINTER', 'SUMMER', 'SPRING_FALL')
                           THEN 'OFF_SEASON'
                         ELSE 'SHOULDER'
                       END AS season_status
                FROM sku_parsed AS sp
                LEFT JOIN bunjang_agg AS ba ON ba.sku_id = sp.sku_id
            ), sold_records AS (
                SELECT final_sold_price_krw AS sold_price, days_to_sell, sold_at
                FROM sale_outcomes
                UNION ALL
                SELECT sold_price_krw AS sold_price, days_to_sell, sold_at
                FROM historical_sale_records
            ), recent_sales AS (
                SELECT sold_price FROM sold_records
                WHERE date(sold_at) >= date(?, '-30 day')
            ), daily_sales AS (
                SELECT sold_price FROM sold_records
                WHERE date(sold_at) = date(?)
            ), learned AS (
                SELECT days_to_sell FROM sold_records
                WHERE days_to_sell IS NOT NULL
            )
            SELECT
                SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                         THEN 1 ELSE 0 END) AS inventory_count,
                COALESCE(SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN value_krw ELSE 0 END), 0) AS inventory_value,
                COALESCE(SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN visible ELSE 0 END), 0) AS visible_count,
                COALESCE(SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN hidden ELSE 0 END), 0) AS hidden_count,
                COALESCE(SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN synced ELSE 0 END), 0) AS synced_count,
                COALESCE(SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN dirty ELSE 0 END), 0) AS dirty_count,
                COALESCE(SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN sync_error ELSE 0 END), 0) AS sync_error_count,
                SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                          AND season_status = 'PEAK' THEN 1 ELSE 0 END) AS peak_count,
                SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                          AND season_status = 'SHOULDER' THEN 1 ELSE 0 END) AS shoulder_count,
                SUM(CASE WHEN state NOT IN ('SOLD', 'LIQUIDATED')
                          AND season_status = 'OFF_SEASON' THEN 1 ELSE 0 END) AS off_season_count,
                SUM(CASE WHEN state IN ('SOURCED', 'PHOTOGRAPHED', 'ANALYZED')
                          AND registered = 0 THEN 1 ELSE 0 END) AS unlisted_count,
                SUM(CASE WHEN registered = 1 AND state NOT IN ('SOLD', 'LIQUIDATED')
                         THEN 1 ELSE 0 END) AS platform_count,
                COALESCE(SUM(CASE WHEN registered = 1 AND state NOT IN ('SOLD', 'LIQUIDATED')
                                  THEN value_krw ELSE 0 END), 0) AS platform_value_krw,
                SUM(CASE WHEN registered = 1 AND state != 'SOLD' AND visible = 1
                          AND raw_hidden = 0 AND sync_error = 0
                         THEN 1 ELSE 0 END) AS selling_count,
                SUM(CASE WHEN registered = 1 AND raw_hidden = 1 AND state != 'SOLD'
                         THEN 1 ELSE 0 END) AS platform_hidden_count,
                SUM(CASE WHEN registered = 1 AND lifecycle_dirty = 1 AND sync_error = 0
                          AND state != 'SOLD' THEN 1 ELSE 0 END) AS platform_dirty_count,
                SUM(CASE WHEN registered = 1 AND (state = 'SOLD' OR has_sold_here = 1)
                         THEN 1 ELSE 0 END) AS platform_sold_count,
                (SELECT COALESCE(SUM(sold_price), 0) FROM recent_sales) AS recent_revenue,
                (SELECT COUNT(*) FROM recent_sales) AS recent_sale_count,
                (SELECT COALESCE(SUM(sold_price), 0) FROM daily_sales) AS daily_revenue,
                (SELECT COALESCE(ROUND(AVG(sold_price)), 0)
                 FROM recent_sales) AS average_ticket,
                (SELECT COUNT(*) FROM sale_outcomes)
                    + (SELECT COUNT(*) FROM historical_sale_records) AS learned_count,
                (SELECT AVG(days_to_sell) FROM learned) AS average_days,
                (SELECT COUNT(*) FROM optimization_proposals
                 WHERE status = 'PENDING') AS pending_count
            FROM combined;
            """,
            (
                month,
                month,
                month,
                month,
                month,
                month,
                captured_at.isoformat(),
                captured_at.date().isoformat(),
            ),
        ).fetchone()
        average_days = row["average_days"]
        platform_count = int(row["platform_count"] or 0)
        return BusinessKpiSnapshot(
            inventory_count=int(row["inventory_count"] or 0),
            inventory_value_krw=int(
                row["platform_value_krw"]
                if platform_count > 0
                else (row["inventory_value"] or 0)
            ),
            visible_count=int(row["visible_count"] or 0),
            hidden_count=int(row["hidden_count"] or 0),
            recent_revenue_krw=int(row["recent_revenue"] or 0),
            recent_sale_count=int(row["recent_sale_count"] or 0),
            daily_revenue_krw=int(row["daily_revenue"] or 0),
            average_ticket_krw=int(row["average_ticket"] or 0),
            learned_sale_count=int(row["learned_count"] or 0),
            average_days_to_sell=float(average_days) if average_days is not None else None,
            synced_count=int(row["synced_count"] or 0),
            dirty_count=int(row["dirty_count"] or 0),
            sync_error_count=int(row["sync_error_count"] or 0),
            optimization_pending_count=int(row["pending_count"] or 0),
            peak_count=int(row["peak_count"] or 0),
            shoulder_count=int(row["shoulder_count"] or 0),
            off_season_count=int(row["off_season_count"] or 0),
            unlisted_count=int(row["unlisted_count"] or 0),
            platform_count=platform_count,
            platform_selling_count=int(row["selling_count"] or 0),
            platform_hidden_count=int(row["platform_hidden_count"] or 0),
            platform_dirty_count=int(row["platform_dirty_count"] or 0),
            platform_sold_count=int(row["platform_sold_count"] or 0),
        )

    @staticmethod
    def _read_portfolio(conn: sqlite3.Connection) -> tuple[PortfolioTierSnapshot, ...]:
        rows = conn.execute(
            """
            WITH tagged AS (
                SELECT upper(COALESCE(json_extract(attributes_json,
                    '$.market_tier'), 'MAINSTREAM')) AS tier,
                    base_list_price_krw
                FROM skus
                WHERE state NOT IN ('SOLD', 'LIQUIDATED')
            ), tiers AS (
                SELECT tier, COUNT(*) AS inventory_count,
                       COALESCE(SUM(base_list_price_krw), 0) AS value_krw
                FROM tagged GROUP BY tier
            )
            SELECT tier, inventory_count, value_krw,
                   CASE WHEN SUM(value_krw) OVER () > 0
                        THEN 100.0 * value_krw / SUM(value_krw) OVER () ELSE 0 END AS value_share
            FROM tiers ORDER BY CASE tier WHEN 'NON_MAINSTREAM' THEN 0
                                              WHEN 'MAINSTREAM' THEN 1
                                              WHEN 'HIGH_END' THEN 2 ELSE 3 END;
            """
        ).fetchall()
        return tuple(
            PortfolioTierSnapshot(
                market_tier=str(row["tier"]),
                inventory_count=int(row["inventory_count"]),
                inventory_value_krw=int(row["value_krw"]),
                value_share_percent=float(row["value_share"]),
            )
            for row in rows
        )

    @staticmethod
    def _read_action_inventory(
        conn: sqlite3.Connection, captured_at: datetime
    ) -> tuple[
        tuple[ActionSkuSnapshot, ...],
        tuple[ActionSkuSnapshot, ...],
        tuple[ActionSkuSnapshot, ...],
    ]:
        rows = conn.execute(
            """
            WITH ranked_listing AS (
                SELECT l.*, ROW_NUMBER() OVER (
                    PARTITION BY sku_id
                    ORDER BY CASE listing_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                        updated_at DESC, listing_id
                ) AS row_number
                FROM channel_listings AS l WHERE channel_code = 'bunjang'
            ), base AS (
                SELECT s.sku_id, s.title, s.brand, s.base_list_price_krw,
                       COALESCE(l.remote_listing_id, '') AS pid,
                       COALESCE(
                           CAST(json_extract(s.attributes_json,
                               '$.bunjang_views') AS INTEGER),
                           CAST(json_extract(l.channel_payload_json,
                               '$.bunjang_views') AS INTEGER), 0
                       ) AS views,
                        CAST(MAX(0, julianday(?) - julianday(COALESCE(
                           json_extract(l.channel_payload_json,
                               '$.bunjang_registered_at'),
                           json_extract(s.attributes_json,
                               '$.bunjang_registered_at'),
                            l.published_at, s.first_listed_at))) AS INTEGER) AS age_days,
                        CASE WHEN COALESCE(l.error_detail, '') = ''
                                  AND l.listing_status != 'RECONCILE_REQUIRED'
                                  AND (COALESCE(json_extract(s.attributes_json,
                                      '$.bunjang_sync_dirty'), 0) = 1
                                  OR COALESCE(json_array_length(json_extract(s.attributes_json,
                                      '$.bunjang_dirty_fields')), 0) > 0
                                  OR l.last_synced_at IS NULL) THEN 1 ELSE 0 END AS dirty
                 FROM skus AS s LEFT JOIN ranked_listing AS l
                     ON l.sku_id = s.sku_id AND l.row_number = 1
                 WHERE s.state NOT IN ('SOLD', 'LIQUIDATED')
                   AND (COALESCE(l.remote_listing_id, '') != ''
                        OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE'))
            ), stale AS (
                SELECT 'STALE' AS kind, * FROM base WHERE age_days > 0
                ORDER BY age_days DESC, sku_id LIMIT 5
            ), high_views AS (
                SELECT 'VIEWS' AS kind, * FROM base WHERE views > 0
                ORDER BY views DESC, age_days DESC, sku_id LIMIT 5
            ), dirty AS (
                SELECT 'DIRTY' AS kind, * FROM base WHERE dirty = 1
                ORDER BY age_days DESC, sku_id LIMIT 5
            )
            SELECT * FROM stale UNION ALL SELECT * FROM high_views
            UNION ALL SELECT * FROM dirty;
            """,
            (captured_at.isoformat(),),
        ).fetchall()
        stale: list[ActionSkuSnapshot] = []
        views: list[ActionSkuSnapshot] = []
        dirty_items: list[ActionSkuSnapshot] = []
        for row in rows:
            item = ActionSkuSnapshot(
                sku_id=str(row["sku_id"]),
                title=str(row["title"] or ""),
                pid=str(row["pid"] or ""),
                age_days=int(row["age_days"] or 0),
                views=int(row["views"] or 0),
                price_krw=int(row["base_list_price_krw"] or 0),
                brand=str(row["brand"] or ""),
            )
            target = (
                stale
                if row["kind"] == "STALE"
                else views
                if row["kind"] == "VIEWS"
                else dirty_items
            )
            target.append(item)
        return tuple(stale), tuple(views), tuple(dirty_items)

    @staticmethod
    def _read_channel_health(
        conn: sqlite3.Connection,
    ) -> tuple[ChannelHealthSnapshot, ...]:
        """Summarize persisted channel sync state for the three master-bar lights."""
        rows = conn.execute(
            """
            SELECT channel_code,
                   SUM(CASE WHEN listing_status = 'ACTIVE' THEN 1 ELSE 0 END) AS active_count,
                   SUM(CASE WHEN listing_status = 'ACTIVE' AND last_synced_at IS NOT NULL
                            THEN 1 ELSE 0 END) AS synced_count,
                   SUM(CASE WHEN listing_status = 'DELIST_QUEUED'
                            THEN 1 ELSE 0 END) AS pending_count,
                   SUM(CASE WHEN listing_status = 'RECONCILE_REQUIRED'
                                  OR error_detail != '' THEN 1 ELSE 0 END) AS error_count
            FROM channel_listings
            GROUP BY channel_code;
            """
        ).fetchall()
        grouped = {str(row["channel_code"]).casefold(): row for row in rows}
        band_ledger_count = 0
        try:
            band_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM band_ledger_posts;"
            ).fetchone()
            if band_row is not None:
                band_ledger_count = int(band_row["cnt"] or 0)
        except sqlite3.OperationalError:
            band_ledger_count = 0

        snapshots: list[ChannelHealthSnapshot] = []
        for code in ("bunjang", "fruits", "band"):
            row = grouped.get(code)
            if row is None:
                if code == "band" and band_ledger_count > 0:
                    snapshots.append(
                        ChannelHealthSnapshot(
                            channel_code="band",
                            status="success",
                            active_count=band_ledger_count,
                            synced_count=band_ledger_count,
                        )
                    )
                    continue
                snapshots.append(ChannelHealthSnapshot(channel_code=code, status="idle"))
                continue
            active_count = int(row["active_count"] or 0)
            synced_count = int(row["synced_count"] or 0)
            pending_count = int(row["pending_count"] or 0)
            error_count = int(row["error_count"] or 0)
            if code == "band" and band_ledger_count > 0:
                active_count = max(active_count, band_ledger_count)
                synced_count = max(synced_count, band_ledger_count)
            status = (
                "error"
                if error_count
                else "warning"
                if pending_count
                else "success"
                if active_count and synced_count == active_count
                else "idle"
            )
            snapshots.append(
                ChannelHealthSnapshot(
                    channel_code=code,
                    status=status,
                    active_count=active_count,
                    synced_count=synced_count,
                    pending_count=pending_count,
                    error_count=error_count,
                )
            )
        return tuple(snapshots)

    @staticmethod
    def _checkpoint_error_detail(row: sqlite3.Row | None) -> str:
        if row is None or str(row["status"]) != "FAILED":
            return ""
        try:
            detail = json.loads(str(row["detail_json"]))
        except (TypeError, ValueError):
            return ""
        if not isinstance(detail, dict):
            return ""
        return str(detail.get("error") or detail.get("message") or "").strip()

    @staticmethod
    def _budget_snapshot(bucket: str, committed: int) -> BudgetBucketSnapshot:
        if committed >= WEEKLY_BUCKET_LIMIT_MICRO_USD:
            mode = BudgetMode.BLOCKED_100.value
        elif committed >= WEEKLY_BUCKET_LIMIT_MICRO_USD * 80 // 100:
            mode = BudgetMode.DEGRADED_80.value
        else:
            mode = BudgetMode.NORMAL.value
        return BudgetBucketSnapshot(
            bucket=bucket,
            committed_micro_usd=committed,
            limit_micro_usd=WEEKLY_BUCKET_LIMIT_MICRO_USD,
            mode=mode,
        )

    @staticmethod
    def _read_exceptions(conn: sqlite3.Connection) -> tuple[ExceptionItem, ...]:
        # ``conn`` is a sqlite3 connection; keeping query construction here makes the
        # read-only boundary explicit and prevents repositories from performing writes.
        listing_rows = conn.execute(
            """
            SELECT l.listing_id, l.sku_id, l.channel_code, l.listed_price_krw,
                   l.listing_status,
                   l.error_detail, l.channel_payload_json, l.remote_listing_id,
                   s.sku_code, s.title
            FROM channel_listings AS l JOIN skus AS s ON s.sku_id = l.sku_id
            WHERE l.listing_status = 'RECONCILE_REQUIRED'
               OR (l.error_detail != '' AND l.listing_status NOT IN ('SOLD_HERE', 'DELISTED')
                   AND NOT EXISTS (
                     SELECT 1 FROM outbox_jobs AS publish_job
                     WHERE publish_job.listing_id = l.listing_id
                       AND publish_job.job_type = 'PUBLISH'
                   ))
            ORDER BY l.updated_at DESC;
            """
        ).fetchall()
        outbox_rows = conn.execute(
            """
            SELECT o.job_id, o.sku_id, o.listing_id, o.channel_code, o.job_type,
                   o.status,
                   o.last_error, l.remote_listing_id, s.sku_code, s.title
            FROM outbox_jobs AS o JOIN skus AS s ON s.sku_id = o.sku_id
            LEFT JOIN channel_listings AS l ON l.listing_id = o.listing_id
            WHERE (o.job_type IN ('DELIST', 'LIQUIDATE_DELIST')
                   AND (o.status = 'RECONCILE_REQUIRED' OR o.status = 'DEAD'
                        OR o.last_error != ''))
               OR (o.job_type = 'PUBLISH' AND o.status = 'RECONCILE_REQUIRED')
            ORDER BY o.updated_at DESC;
            """
        ).fetchall()
        bid_rows = conn.execute(
            """
            SELECT b.sku_id, b.highest_bid_krw, b.winning_bidder_name,
                   b.winning_comment_text, b.winning_post_url, s.sku_code, s.title
            FROM band_rotation_state AS b JOIN skus AS s ON s.sku_id = b.sku_id
            WHERE b.highest_bid_krw IS NOT NULL
              AND s.state NOT IN ('SOLD', 'LIQUIDATED')
            ORDER BY b.updated_at DESC;
            """
        ).fetchall()
        items: list[ExceptionItem] = []
        for row in listing_rows:
            try:
                payload = json.loads(str(row["channel_payload_json"]))
            except (TypeError, ValueError):
                payload = {}
            evidence = (
                str(payload.get("winning_comment_text", "")) if isinstance(payload, dict) else ""
            )
            sku_code = str(row["sku_code"])
            title = str(row["title"] or "").strip()
            operator_code = (
                str(row["remote_listing_id"] or sku_code)
                if str(row["channel_code"]) == "bunjang"
                else sku_code
            )
            display_title = (
                f"PID {operator_code} · {title}"
                if str(row["channel_code"]) == "bunjang"
                else f"{operator_code} · {title}"
            ).strip(" ·")
            items.append(
                ExceptionItem(
                    item_id=f"listing:{row['listing_id']}",
                    kind="listing",
                    title=f"{display_title} · {row['channel_code']} listing",
                    sku_id=str(row["sku_id"]),
                    sku_code=str(row["sku_code"]),
                    listing_id=str(row["listing_id"]),
                    channel_code=str(row["channel_code"]),
                    price_krw=int(row["listed_price_krw"]),
                    evidence=evidence,
                    error_reason=str(row["error_detail"]),
                    reconcile_required=(str(row["listing_status"]) == "RECONCILE_REQUIRED"),
                )
            )
        for row in outbox_rows:
            title = str(row["title"] or "").strip()
            code = str(row["sku_code"])
            if str(row["channel_code"]) == "bunjang":
                code = str(row["remote_listing_id"] or code)
                display_title = f"PID {code} · {title}" if title else f"PID {code}"
            else:
                display_title = f"{code} · {title}" if title else code
            items.append(
                ExceptionItem(
                    item_id=f"outbox:{row['job_id']}",
                    kind="outbox",
                    title=f"{display_title} · {row['job_type']} job",
                    sku_id=str(row["sku_id"]),
                    sku_code=str(row["sku_code"]),
                    listing_id=(str(row["listing_id"]) if row["listing_id"] is not None else None),
                    job_id=str(row["job_id"]),
                    channel_code=str(row["channel_code"]),
                    error_reason=str(row["last_error"]),
                    reconcile_required=(
                        str(row["status"]) == "RECONCILE_REQUIRED"
                        and str(row["job_type"]) == "PUBLISH"
                    ),
                )
            )
        for row in bid_rows:
            bidder = str(row["winning_bidder_name"] or "")
            comment = str(row["winning_comment_text"] or "")
            post_url = str(row["winning_post_url"] or "")
            evidence = "\n".join(part for part in (bidder, comment, post_url) if part)
            title = str(row["title"] or "").strip()
            code = str(row["sku_code"])
            display_title = f"{code} · {title}" if title else code
            items.append(
                ExceptionItem(
                    item_id=f"bid:{row['sku_id']}",
                    kind="bid",
                    title=f"{display_title} · 미확정 밴드 입찰",
                    sku_id=str(row["sku_id"]),
                    sku_code=str(row["sku_code"]),
                    channel_code="band",
                    price_krw=int(row["highest_bid_krw"]),
                    evidence=evidence,
                )
            )
        return tuple(items)


__all__ = [
    "CHECKPOINT_KEYS",
    "INVENTORY_STATES",
    "WEEKLY_BUCKET_LIMIT_MICRO_USD",
    "ActionSkuSnapshot",
    "BudgetBucketSnapshot",
    "BusinessKpiSnapshot",
    "ChannelHealthSnapshot",
    "CheckpointSnapshot",
    "ExceptionItem",
    "InventorySnapshot",
    "MissionControlLedgerData",
    "MissionControlReadRepository",
    "PortfolioTierSnapshot",
]
