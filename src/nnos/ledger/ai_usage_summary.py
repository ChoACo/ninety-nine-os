"""Daily/7d/30d AI token & cost telemetry reader over api_usage_log and AI caches (PR-197)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

_KST = timezone(timedelta(hours=9))
DEFAULT_USD_TO_KRW = 1400.0


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _aggregate_window(
    conn: sqlite3.Connection,
    start_date_iso: str,
    *,
    usd_to_krw: float,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_calls,
            COALESCE(SUM(CASE WHEN budget_mode = 'CACHE_HIT' THEN 1 ELSE 0 END), 0) AS cache_hits,
            COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
            COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
            COALESCE(
                SUM(
                    CASE
                        WHEN settlement_status = 'SETTLED' THEN actual_micro_usd
                        WHEN settlement_status = 'RESERVED' THEN reserved_micro_usd
                        ELSE 0
                    END
                ),
                0
            ) AS micro_usd
        FROM api_usage_log
        WHERE substr(created_at, 1, 10) >= ?
        """,
        (start_date_iso,),
    ).fetchone()
    calls = int(row[0] or 0) if row else 0
    cache_hits = int(row[1] or 0) if row else 0
    prompt_tokens = int(row[2] or 0) if row else 0
    completion_tokens = int(row[3] or 0) if row else 0
    micro_usd = int(row[4] or 0) if row else 0
    cost_usd = round(micro_usd / 1_000_000.0, 4)
    cost_krw = round(cost_usd * usd_to_krw)
    return {
        "calls": calls,
        "cache_hits": cache_hits,
        "cache_hit_pct": round((cache_hits / calls) * 100.0, 1) if calls > 0 else 0.0,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cost_usd": cost_usd,
        "cost_krw": cost_krw,
    }


def read_ai_usage_summary(
    conn: sqlite3.Connection,
    *,
    now_kst: datetime | None = None,
    usd_to_krw: float = DEFAULT_USD_TO_KRW,
) -> dict[str, Any]:
    """Return today/7d/30d AI token, KRW cost, model breakdown, and cache stats."""
    now = now_kst or datetime.now(_KST)
    today_iso = now.strftime("%Y-%m-%d")
    d7_iso = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    d30_iso = (now - timedelta(days=29)).strftime("%Y-%m-%d")

    empty_win = {
        "calls": 0,
        "cache_hits": 0,
        "cache_hit_pct": 0.0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "cost_krw": 0,
    }
    if not _table_exists(conn, "api_usage_log"):
        return {
            "captured_at": now.isoformat(timespec="seconds"),
            "usd_to_krw": usd_to_krw,
            "today": dict(empty_win),
            "last_7d": dict(empty_win),
            "last_30d": dict(empty_win),
            "cache_stats": {
                "response_cache_entries": 0,
                "response_cache_hits": 0,
                "vision_cache_entries": 0,
            },
            "top_models_7d": [],
            "daily_trend_7d": [],
        }

    today = _aggregate_window(conn, today_iso, usd_to_krw=usd_to_krw)
    last_7d = _aggregate_window(conn, d7_iso, usd_to_krw=usd_to_krw)
    last_30d = _aggregate_window(conn, d30_iso, usd_to_krw=usd_to_krw)

    model_rows = conn.execute(
        """
        SELECT
            COALESCE(NULLIF(actual_model, ''), requested_model) AS model,
            COUNT(*) AS calls,
            COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens,
            COALESCE(
                SUM(
                    CASE
                        WHEN settlement_status = 'SETTLED' THEN actual_micro_usd
                        WHEN settlement_status = 'RESERVED' THEN reserved_micro_usd
                        ELSE 0
                    END
                ),
                0
            ) AS micro_usd
        FROM api_usage_log
        WHERE substr(created_at, 1, 10) >= ?
        GROUP BY model
        ORDER BY micro_usd DESC, calls DESC
        LIMIT 5
        """,
        (d7_iso,),
    ).fetchall()
    top_models_7d = [
        {
            "model": str(r[0] or "unknown"),
            "calls": int(r[1] or 0),
            "total_tokens": int(r[2] or 0),
            "cost_usd": round(int(r[3] or 0) / 1_000_000.0, 4),
            "cost_krw": round((int(r[3] or 0) / 1_000_000.0) * usd_to_krw),
        }
        for r in model_rows
    ]

    trend_rows = conn.execute(
        """
        SELECT
            substr(created_at, 1, 10) AS day,
            COUNT(*) AS calls,
            COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens,
            COALESCE(
                SUM(
                    CASE
                        WHEN settlement_status = 'SETTLED' THEN actual_micro_usd
                        WHEN settlement_status = 'RESERVED' THEN reserved_micro_usd
                        ELSE 0
                    END
                ),
                0
            ) AS micro_usd
        FROM api_usage_log
        WHERE substr(created_at, 1, 10) >= ?
        GROUP BY day
        ORDER BY day ASC
        """,
        (d7_iso,),
    ).fetchall()
    daily_trend_7d = [
        {
            "date": str(r[0] or ""),
            "calls": int(r[1] or 0),
            "total_tokens": int(r[2] or 0),
            "cost_krw": round((int(r[3] or 0) / 1_000_000.0) * usd_to_krw),
        }
        for r in trend_rows
    ]

    resp_entries = 0
    resp_hits = 0
    if _table_exists(conn, "ai_response_cache"):
        rc = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(hit_count), 0) FROM ai_response_cache"
        ).fetchone()
        if rc:
            resp_entries = int(rc[0] or 0)
            resp_hits = int(rc[1] or 0)

    vision_entries = 0
    if _table_exists(conn, "vision_analysis_cache"):
        vc = conn.execute("SELECT COUNT(*) FROM vision_analysis_cache").fetchone()
        if vc:
            vision_entries = int(vc[0] or 0)

    return {
        "captured_at": now.isoformat(timespec="seconds"),
        "usd_to_krw": usd_to_krw,
        "today": today,
        "last_7d": last_7d,
        "last_30d": last_30d,
        "cache_stats": {
            "response_cache_entries": resp_entries,
            "response_cache_hits": resp_hits,
            "vision_cache_entries": vision_entries,
        },
        "top_models_7d": top_models_7d,
        "daily_trend_7d": daily_trend_7d,
    }


__all__ = [
    "DEFAULT_USD_TO_KRW",
    "read_ai_usage_summary",
]
