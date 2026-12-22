"""AI CFO Service: real-time P&L, BEP tracker, cashflow acceleration & 4-sheet tax XLSX."""

from __future__ import annotations

import io
import sqlite3
from dataclasses import dataclass
from typing import Any

from openpyxl import Workbook

DEFAULT_CHANNEL_FEE_RATES: dict[str, float] = {
    "storefront": 0.0,
    "band": 0.0,
    "bunjang": 0.035,
    "fruits": 0.05,
    "karrot": 0.0,
    "offline": 0.0,
}


@dataclass(frozen=True, slots=True)
class CfoPnlReport:
    """Real-time monthly P&L, Break-Even progress, and cashflow acceleration signal."""

    store_id: str
    period_month: str
    tax_regime: str  # general | simplified
    sold_count: int
    gross_revenue_krw: int
    sourcing_cost_krw: int
    channel_fees_krw: int
    shipping_packaging_krw: int
    contribution_margin_krw: int
    monthly_fixed_cost_krw: int
    net_operating_profit_krw: int
    bep_progress_pct: float
    active_inventory_count: int
    stale_30d_count: int
    stale_30d_ratio_pct: float
    cashflow_acceleration_triggered: bool
    acceleration_reasons: tuple[str, ...]
    by_channel: dict[str, dict[str, int]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "period_month": self.period_month,
            "tax_regime": self.tax_regime,
            "sold_count": self.sold_count,
            "gross_revenue_krw": self.gross_revenue_krw,
            "sourcing_cost_krw": self.sourcing_cost_krw,
            "channel_fees_krw": self.channel_fees_krw,
            "shipping_packaging_krw": self.shipping_packaging_krw,
            "contribution_margin_krw": self.contribution_margin_krw,
            "monthly_fixed_cost_krw": self.monthly_fixed_cost_krw,
            "net_operating_profit_krw": self.net_operating_profit_krw,
            "bep_progress_pct": self.bep_progress_pct,
            "active_inventory_count": self.active_inventory_count,
            "stale_30d_count": self.stale_30d_count,
            "stale_30d_ratio_pct": self.stale_30d_ratio_pct,
            "cashflow_acceleration_triggered": self.cashflow_acceleration_triggered,
            "acceleration_reasons": list(self.acceleration_reasons),
            "by_channel": self.by_channel,
        }


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1;",
        (table_name,),
    ).fetchone()
    return row is not None


def compute_store_pnl(
    conn: sqlite3.Connection,
    *,
    store_id: str,
    period_month: str,
    monthly_fixed_cost_krw: int = 0,
    monthly_target_revenue_krw: int = 0,
    packaging_cost_per_order_krw: int = 500,
    tax_regime: str = "general",
) -> CfoPnlReport:
    """Compute SKU/channel P&L, BEP progress, and Q56 cashflow acceleration triggers."""
    month_prefix = period_month.strip()[:7]
    by_channel: dict[str, dict[str, int]] = {}
    sold_count = 0
    gross_rev = 0
    total_cost = 0
    total_fees = 0
    total_pack = 0

    if _table_exists(conn, "skus"):
        sold_rows = conn.execute(
            """
            SELECT sku_id, title, sourcing_cost_krw,
                   COALESCE(final_sold_price, base_list_price_krw, 0) AS sale_price,
                   COALESCE(sold_channel, 'bunjang') AS channel,
                   COALESCE(sold_at, updated_at, '') AS sold_ts
            FROM skus
            WHERE state IN ('SOLD', 'LIQUIDATED')
              AND substr(COALESCE(sold_at, updated_at, ''), 1, 7) = ?;
            """,
            (month_prefix,),
        ).fetchall()

        for r in sold_rows:
            price = max(0, int(r["sale_price"] or 0))
            cost = max(0, int(r["sourcing_cost_krw"] or 0))
            chan = str(r["channel"] or "bunjang").strip().lower()
            fee_rate = DEFAULT_CHANNEL_FEE_RATES.get(chan, 0.035)
            fee = int(round(price * fee_rate))
            pack = max(0, int(packaging_cost_per_order_krw))

            sold_count += 1
            gross_rev += price
            total_cost += cost
            total_fees += fee
            total_pack += pack

            bucket = by_channel.setdefault(
                chan, {"count": 0, "revenue_krw": 0, "cost_krw": 0, "fee_krw": 0, "margin_krw": 0}
            )
            bucket["count"] += 1
            bucket["revenue_krw"] += price
            bucket["cost_krw"] += cost
            bucket["fee_krw"] += fee
            bucket["margin_krw"] += price - cost - fee - pack

        inv_row = conn.execute(
            """
            SELECT
                COUNT(*) AS active_cnt,
                SUM(
                    CASE WHEN julianday('now') - julianday(COALESCE(sourced_at, updated_at)) >= 30
                    THEN 1 ELSE 0 END
                ) AS stale_cnt
            FROM skus
            WHERE state NOT IN ('SOLD', 'LIQUIDATED');
            """
        ).fetchone()
        active_cnt = int(inv_row["active_cnt"] or 0) if inv_row else 0
        stale_cnt = int(inv_row["stale_cnt"] or 0) if inv_row else 0
    else:
        active_cnt = 0
        stale_cnt = 0

    contribution = gross_rev - total_cost - total_fees - total_pack
    fixed = max(0, int(monthly_fixed_cost_krw))
    net_profit = contribution - fixed
    bep_pct = round((contribution / fixed) * 100.0, 1) if fixed > 0 else 100.0
    stale_ratio = round((stale_cnt / active_cnt) * 100.0, 1) if active_cnt > 0 else 0.0

    reasons: list[str] = []
    if stale_ratio > 35.0:
        reasons.append(f"stale_30d_ratio_{stale_ratio:.1f}pct_exceeds_35pct")
    if monthly_target_revenue_krw > 0 and gross_rev < int(monthly_target_revenue_krw * 0.80):
        reasons.append("revenue_behind_target_by_over_20pct")

    return CfoPnlReport(
        store_id=store_id,
        period_month=month_prefix,
        tax_regime=tax_regime if tax_regime in {"general", "simplified"} else "general",
        sold_count=sold_count,
        gross_revenue_krw=gross_rev,
        sourcing_cost_krw=total_cost,
        channel_fees_krw=total_fees,
        shipping_packaging_krw=total_pack,
        contribution_margin_krw=contribution,
        monthly_fixed_cost_krw=fixed,
        net_operating_profit_krw=net_profit,
        bep_progress_pct=bep_pct,
        active_inventory_count=active_cnt,
        stale_30d_count=stale_cnt,
        stale_30d_ratio_pct=stale_ratio,
        cashflow_acceleration_triggered=bool(reasons),
        acceleration_reasons=tuple(reasons),
        by_channel=by_channel,
    )


def build_tax_accountant_xlsx(
    conn: sqlite3.Connection,
    *,
    store_id: str,
    period_month: str,
    tax_regime: str = "general",
) -> bytes:
    """Build Korean sole-proprietor 4-sheet tax workbook for accountant handoff (Q54/Q55)."""
    report = compute_store_pnl(
        conn, store_id=store_id, period_month=period_month, tax_regime=tax_regime
    )
    wb = Workbook()

    # Sheet 1: 채널별_월간매출집계
    ws1 = wb.active
    assert ws1 is not None
    ws1.title = "채널별_월간매출집계"
    ws1.append(
        [
            "기간",
            "스토어",
            "과세유형",
            "채널",
            "판매건수",
            "총매출(원)",
            "공급가액(원)",
            "부가세(원)",
            "수수료(원)",
            "공헌이익(원)",
        ]
    )
    for chan, stats in sorted(report.by_channel.items()):
        rev = stats["revenue_krw"]
        if report.tax_regime == "general":
            supply = int(round(rev / 1.1))
            vat = rev - supply
        else:
            supply = rev
            vat = 0
        ws1.append(
            [
                report.period_month,
                store_id,
                "일반과세" if report.tax_regime == "general" else "간이과세",
                chan,
                stats["count"],
                rev,
                supply,
                vat,
                stats["fee_krw"],
                stats["margin_krw"],
            ]
        )

    # Sheet 2: 판매건별_상세원장
    ws2 = wb.create_sheet("판매건별_상세원장")
    ws2.append(
        [
            "판매일시",
            "SKU코드",
            "상품명",
            "채널",
            "총판매가(원)",
            "공급가액(원)",
            "부가세(원)",
            "사입원가(원)",
            "수수료(원)",
        ]
    )
    if _table_exists(conn, "skus"):
        rows = conn.execute(
            """
            SELECT sku_code, title, sourcing_cost_krw,
                   COALESCE(final_sold_price, base_list_price_krw, 0) AS sale_price,
                   COALESCE(sold_channel, 'bunjang') AS channel,
                   COALESCE(sold_at, updated_at, '') AS sold_ts
            FROM skus
            WHERE state IN ('SOLD', 'LIQUIDATED')
              AND substr(COALESCE(sold_at, updated_at, ''), 1, 7) = ?
            ORDER BY sold_ts ASC;
            """,
            (report.period_month,),
        ).fetchall()
        for r in rows:
            rev = max(0, int(r["sale_price"] or 0))
            supply = int(round(rev / 1.1)) if report.tax_regime == "general" else rev
            vat = rev - supply
            chan = str(r["channel"] or "bunjang").lower()
            fee = int(round(rev * DEFAULT_CHANNEL_FEE_RATES.get(chan, 0.035)))
            ws2.append(
                [
                    str(r["sold_ts"]),
                    str(r["sku_code"]),
                    str(r["title"]),
                    chan,
                    rev,
                    supply,
                    vat,
                    int(r["sourcing_cost_krw"] or 0),
                    fee,
                ]
            )

    # Sheet 3: 취소_환불_역분개내역
    ws3 = wb.create_sheet("취소_환불_역분개내역")
    ws3.append(["발생일시", "SKU코드", "사유", "환불금액(원)", "비고"])

    # Sheet 4: 사입_매입배치내역 (단일 사입처 1kg = 5,000원 기준 집계)
    ws4 = wb.create_sheet("사입_매입배치내역")
    ws4.append(["기간", "매입처", "단가기준", "입고건수", "총사입원가(원)"])
    ws4.append(
        [
            report.period_month,
            "단일 도매 사입처",
            "1kg당 5,000원 (로스율 반영)",
            report.sold_count + report.active_inventory_count,
            report.sourcing_cost_krw,
        ]
    )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
