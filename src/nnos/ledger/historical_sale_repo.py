"""SQLite repository for imported historical sale training records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nnos.domain.entities import generate_id, kst_now_iso
from nnos.ledger.connection import LedgerDatabase


@dataclass(frozen=True, slots=True)
class HistoricalSaleRecord:
    record_id: str
    external_order_id: str
    remote_listing_id: str
    channel_code: str
    raw_title: str
    brand: str
    category: str
    size: str
    market_tier: str
    garment_season: str
    sold_price_krw: int
    sold_at: str
    sold_month: int
    days_to_sell: int | None
    views_at_sale: int | None
    likes_at_sale: int | None
    source: str
    imported_at: str


class HistoricalSaleRepository:
    """Persist immutable, idempotently imported historical sales."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def _from_row(row: Mapping[str, Any]) -> HistoricalSaleRecord:
        return HistoricalSaleRecord(
            record_id=str(row["record_id"]),
            external_order_id=str(row["external_order_id"]),
            remote_listing_id=str(row["remote_listing_id"] or ""),
            channel_code=str(row["channel_code"]),
            raw_title=str(row["raw_title"]),
            brand=str(row["brand"] or ""),
            category=str(row["category"] or ""),
            size=str(row["size"] or ""),
            market_tier=str(row["market_tier"] or "MAINSTREAM"),
            garment_season=str(row["garment_season"] or "ALL_SEASON"),
            sold_price_krw=int(row["sold_price_krw"]),
            sold_at=str(row["sold_at"]),
            sold_month=int(row["sold_month"]),
            days_to_sell=(
                int(row["days_to_sell"]) if row["days_to_sell"] is not None else None
            ),
            views_at_sale=(
                int(row["views_at_sale"])
                if row["views_at_sale"] is not None
                else None
            ),
            likes_at_sale=(
                int(row["likes_at_sale"])
                if row["likes_at_sale"] is not None
                else None
            ),
            source=str(row["source"]),
            imported_at=str(row["imported_at"]),
        )

    def insert_if_absent(
        self,
        *,
        external_order_id: str,
        raw_title: str,
        sold_price_krw: int,
        sold_at: str,
        sold_month: int,
        remote_listing_id: str = "",
        channel_code: str = "BUNJANG",
        brand: str = "",
        category: str = "",
        size: str = "",
        market_tier: str = "MAINSTREAM",
        garment_season: str = "ALL_SEASON",
        days_to_sell: int | None = None,
        views_at_sale: int | None = None,
        likes_at_sale: int | None = None,
        source: str = "BUNJANG_HISTORY_SEED",
        imported_at: str | None = None,
    ) -> bool:
        """Insert one record, returning False when its natural key already exists."""
        clean_title = raw_title.strip()
        clean_order_id = external_order_id.strip()
        if not clean_title or not clean_order_id:
            raise ValueError("external_order_id and raw_title must be non-empty")
        if sold_price_krw <= 0:
            raise ValueError("sold_price_krw must be positive")
        if not 1 <= sold_month <= 12:
            raise ValueError("sold_month must be between 1 and 12")
        for name, value in (
            ("days_to_sell", days_to_sell),
            ("views_at_sale", views_at_sale),
            ("likes_at_sale", likes_at_sale),
        ):
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative or None")

        values = (
            generate_id("hist"),
            clean_order_id,
            remote_listing_id.strip(),
            channel_code.strip().upper() or "BUNJANG",
            clean_title,
            brand.strip(),
            category.strip(),
            size.strip(),
            market_tier.strip().upper() or "MAINSTREAM",
            garment_season.strip().upper() or "ALL_SEASON",
            sold_price_krw,
            sold_at.strip(),
            sold_month,
            days_to_sell,
            views_at_sale,
            likes_at_sale,
            source.strip() or "BUNJANG_HISTORY_SEED",
            imported_at or kst_now_iso(),
        )
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO historical_sale_records (
                    record_id, external_order_id, remote_listing_id, channel_code,
                    raw_title, brand, category, size, market_tier, garment_season,
                    sold_price_krw, sold_at, sold_month, days_to_sell,
                    views_at_sale, likes_at_sale, source, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_code, external_order_id, raw_title) DO NOTHING;
                """,
                values,
            )
            if cursor.rowcount == 0 and remote_listing_id.strip():
                # A later successful shop lookup can add previously unavailable
                # public metadata without creating a duplicate sale record.
                conn.execute(
                    """
                    UPDATE historical_sale_records
                    SET remote_listing_id = ?,
                        category = CASE WHEN ? <> '' THEN ? ELSE category END,
                        days_to_sell = COALESCE(?, days_to_sell),
                        views_at_sale = COALESCE(?, views_at_sale),
                        likes_at_sale = COALESCE(?, likes_at_sale),
                        source = ?
                    WHERE channel_code = ?
                      AND external_order_id = ?
                      AND raw_title = ?
                      AND remote_listing_id = '';
                    """,
                    (
                        remote_listing_id.strip(),
                        category.strip(),
                        category.strip(),
                        days_to_sell,
                        views_at_sale,
                        likes_at_sale,
                        source.strip() or "BUNJANG_HISTORY_SEED",
                        channel_code.strip().upper() or "BUNJANG",
                        clean_order_id,
                        clean_title,
                    ),
                )
        return cursor.rowcount == 1

    def list_records(
        self,
        *,
        brand: str | None = None,
        category: str | None = None,
        market_tier: str | None = None,
        limit: int | None = None,
    ) -> list[HistoricalSaleRecord]:
        clauses: list[str] = []
        params: list[str] = []
        for column, value in (
            ("brand", brand),
            ("category", category),
            ("market_tier", market_tier),
        ):
            if value is not None and value.strip():
                clauses.append(f"lower(trim({column})) = lower(?)")
                params.append(value.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_clause = " LIMIT ?" if limit is not None else ""
        if limit is not None:
            params.append(str(max(0, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM historical_sale_records "
                f"{where} ORDER BY sold_at DESC, record_id DESC{limit_clause};",
                tuple(params),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def summary_metrics(self) -> dict[str, int | float]:
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total_count,
                       AVG(CAST(sold_price_krw AS REAL)) AS average_sold_price_krw
                FROM historical_sale_records;
                """
            ).fetchone()
        return {
            "total_count": int(row["total_count"] or 0) if row is not None else 0,
            "average_sold_price_krw": (
                float(row["average_sold_price_krw"])
                if row is not None and row["average_sold_price_krw"] is not None
                else 0.0
            ),
        }


__all__ = ["HistoricalSaleRecord", "HistoricalSaleRepository"]
