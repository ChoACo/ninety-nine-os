"""SQLite repository for actual SKU sale prices and time-to-sale outcomes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from nnos.domain.entities import generate_id
from nnos.ledger.connection import LedgerDatabase

SaleChannel = Literal[
    "BUNJANG", "DIRECT_CHAT", "DIRECT", "OFFLINE", "FRUITS", "BAND", "KARROT", "OTHER"
]
SaleSource = Literal["BUNJANG_SYNC", "MANUAL_CONFIRM"]

_SALE_CHANNELS = frozenset(
    {"BUNJANG", "DIRECT_CHAT", "DIRECT", "OFFLINE", "FRUITS", "BAND", "KARROT", "OTHER"}
)
_SALE_SOURCES = frozenset({"BUNJANG_SYNC", "MANUAL_CONFIRM"})


@dataclass(frozen=True, slots=True)
class SaleOutcome:
    outcome_id: str
    sku_id: str
    channel_code: SaleChannel
    brand: str
    category: str
    size: str
    gender_target: str
    market_tier: str
    visual_condition_grade: str
    garment_season: str
    initial_list_price_krw: int
    final_sold_price_krw: int
    days_to_sell: int | None
    views_at_sale: int | None
    likes_at_sale: int | None
    sold_at: str
    source: SaleSource
    notes: str


class SaleOutcomeRepository:
    """Store one correctable realized-sale outcome per SKU."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def _from_row(row: Mapping[str, Any]) -> SaleOutcome:
        return SaleOutcome(
            outcome_id=str(row["outcome_id"]),
            sku_id=str(row["sku_id"]),
            channel_code=cast(SaleChannel, str(row["channel_code"])),
            brand=str(row["brand"] or ""),
            category=str(row["category"] or ""),
            size=str(row["size"] or ""),
            gender_target=str(row["gender_target"] or ""),
            market_tier=str(row["market_tier"] or "MAINSTREAM"),
            visual_condition_grade=str(row["visual_condition_grade"] or "A"),
            garment_season=str(row["garment_season"] or "ALL_SEASON"),
            initial_list_price_krw=int(row["initial_list_price_krw"]),
            final_sold_price_krw=int(row["final_sold_price_krw"]),
            days_to_sell=(int(row["days_to_sell"]) if row["days_to_sell"] is not None else None),
            views_at_sale=(int(row["views_at_sale"]) if row["views_at_sale"] is not None else None),
            likes_at_sale=(int(row["likes_at_sale"]) if row["likes_at_sale"] is not None else None),
            sold_at=str(row["sold_at"]),
            source=cast(SaleSource, str(row["source"])),
            notes=str(row["notes"] or ""),
        )

    def upsert_sale_outcome(
        self,
        *,
        sku_id: str,
        channel_code: str,
        initial_list_price_krw: int,
        final_sold_price_krw: int,
        sold_at: str,
        source: str,
        brand: str = "",
        category: str = "",
        size: str = "",
        gender_target: str = "",
        market_tier: str = "MAINSTREAM",
        visual_condition_grade: str = "A",
        garment_season: str = "ALL_SEASON",
        days_to_sell: int | None = None,
        views_at_sale: int | None = None,
        likes_at_sale: int | None = None,
        notes: str = "",
    ) -> SaleOutcome:
        normalized_channel = channel_code.strip().upper()
        normalized_source = source.strip().upper()
        if normalized_channel not in _SALE_CHANNELS:
            raise ValueError(f"Unsupported sale channel: {channel_code}")
        if normalized_source not in _SALE_SOURCES:
            raise ValueError(f"Unsupported sale outcome source: {source}")
        for price_field, price_value in (
            ("initial_list_price_krw", initial_list_price_krw),
            ("final_sold_price_krw", final_sold_price_krw),
        ):
            if (
                isinstance(price_value, bool)
                or not isinstance(price_value, int)
                or price_value <= 0
            ):
                raise ValueError(f"{price_field} must be a positive integer")
        for optional_field, optional_value in (
            ("days_to_sell", days_to_sell),
            ("views_at_sale", views_at_sale),
            ("likes_at_sale", likes_at_sale),
        ):
            if optional_value is not None and (
                isinstance(optional_value, bool)
                or not isinstance(optional_value, int)
                or optional_value < 0
            ):
                raise ValueError(
                    f"{optional_field} must be a non-negative integer or None"
                )
        if not sold_at.strip():
            raise ValueError("sold_at must be non-empty")

        outcome_id = generate_id("sale")
        values = (
            outcome_id,
            sku_id,
            normalized_channel,
            brand.strip(),
            category.strip(),
            size.strip(),
            gender_target.strip(),
            market_tier.strip().upper() or "MAINSTREAM",
            visual_condition_grade.strip().upper() or "A",
            garment_season.strip().upper() or "ALL_SEASON",
            initial_list_price_krw,
            final_sold_price_krw,
            days_to_sell,
            views_at_sale,
            likes_at_sale,
            sold_at.strip(),
            normalized_source,
            notes.strip(),
        )
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO sale_outcomes (
                    outcome_id, sku_id, channel_code, brand, category, size,
                    gender_target, market_tier, visual_condition_grade, garment_season,
                    initial_list_price_krw, final_sold_price_krw, days_to_sell,
                    views_at_sale, likes_at_sale, sold_at, source, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_id) DO UPDATE SET
                    channel_code = excluded.channel_code,
                    brand = excluded.brand,
                    category = excluded.category,
                    size = excluded.size,
                    gender_target = excluded.gender_target,
                    market_tier = excluded.market_tier,
                    visual_condition_grade = excluded.visual_condition_grade,
                    garment_season = excluded.garment_season,
                    initial_list_price_krw = excluded.initial_list_price_krw,
                    final_sold_price_krw = excluded.final_sold_price_krw,
                    days_to_sell = excluded.days_to_sell,
                    views_at_sale = excluded.views_at_sale,
                    likes_at_sale = excluded.likes_at_sale,
                    sold_at = excluded.sold_at,
                    source = excluded.source,
                    notes = excluded.notes;
                """,
                values,
            )
            row = conn.execute(
                "SELECT * FROM sale_outcomes WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
            assert row is not None
            return self._from_row(row)

    def get_for_sku(self, sku_id: str) -> SaleOutcome | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sale_outcomes WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_sale_outcomes(
        self,
        *,
        channel_code: str | None = None,
        market_tier: str | None = None,
        limit: int | None = None,
    ) -> list[SaleOutcome]:
        clauses: list[str] = []
        params: list[object] = []
        if channel_code is not None:
            normalized_channel = channel_code.strip().upper()
            if normalized_channel not in _SALE_CHANNELS:
                raise ValueError(f"Unsupported sale channel: {channel_code}")
            clauses.append("channel_code = ?")
            params.append(normalized_channel)
        if market_tier is not None:
            clauses.append("market_tier = ?")
            params.append(market_tier.strip().upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ?"
            params.append(max(0, int(limit)))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sale_outcomes "
                f"{where} ORDER BY sold_at DESC, outcome_id DESC{limit_sql};",
                params,
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def summary_metrics(self) -> dict[str, int | float]:
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total_count,
                       AVG(days_to_sell) AS average_days_to_sell,
                       AVG(CAST(final_sold_price_krw AS REAL) /
                           NULLIF(initial_list_price_krw, 0)) AS average_realization_ratio
                FROM sale_outcomes;
                """
            ).fetchone()
        return {
            "total_count": int(row["total_count"] or 0) if row is not None else 0,
            "average_days_to_sell": (
                float(row["average_days_to_sell"])
                if row is not None and row["average_days_to_sell"] is not None
                else 0.0
            ),
            "average_realization_ratio": (
                float(row["average_realization_ratio"])
                if row is not None and row["average_realization_ratio"] is not None
                else 0.0
            ),
        }


__all__ = ["SaleChannel", "SaleOutcome", "SaleOutcomeRepository", "SaleSource"]
