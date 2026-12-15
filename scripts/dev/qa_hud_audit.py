#!/usr/bin/env python3
"""Read-only production HUD QA audit using an isolated SQLite snapshot.

The production ledger is only opened through SQLite's read-only URI and
``Connection.backup``. Runtime/UI work is redirected to a temporary copy and
temporary storage root; no channel actions or browser automation are invoked.
"""

from __future__ import annotations

import argparse
import collections
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

VIEW_SPECS: tuple[dict[str, Any], ...] = (
    {"stack": 0, "tab": 0, "name": "dashboard_overview", "title": "관제 대시보드 > 운영 개요"},
    {"stack": 0, "tab": 1, "name": "dashboard_exceptions", "title": "관제 대시보드 > 예외 승인함"},
    {"stack": 1, "tab": None, "name": "ledger_studio", "title": "원장 작업실"},
    {"stack": 2, "tab": 0, "name": "inventory_all", "title": "통합 관리 > 전체 재고"},
    {
        "stack": 2,
        "tab": 1,
        "name": "inventory_reconcile",
        "title": "통합 관리 > 판매완료 · 숨김 대조",
    },
    {"stack": 3, "tab": 0, "name": "bunjang_workspace", "title": "번개장터 > 번장 작업실"},
    {"stack": 3, "tab": 1, "name": "bunjang_sync", "title": "번개장터 > 상품 · 동기화"},
    {
        "stack": 3,
        "tab": 2,
        "name": "bunjang_optimization",
        "title": "번개장터 > 가격 · 노출 최적화",
    },
    {"stack": 3, "tab": 3, "name": "bunjang_recovery", "title": "번개장터 > 번장 급매 · 복구"},
    {"stack": 4, "tab": 0, "name": "band_workspace", "title": "네이버밴드 > 밴드 작업실"},
    {"stack": 4, "tab": 1, "name": "band_sold", "title": "네이버밴드 > 30일 게시 · 판매확정"},
    {"stack": 4, "tab": 2, "name": "band_rotation", "title": "네이버밴드 > 예약 · 로테이션"},
    {
        "stack": 4,
        "tab": 3,
        "name": "band_nine_close",
        "title": "네이버밴드 > 9시 마감 · 권한",
        "damine_only": True,
    },
    {"stack": 5, "tab": None, "name": "settings", "title": "설정 · 로그인"},
)

_FORBIDDEN_TEXT = ("원격 삭제", "자동 동기화", "후루츠")
_CHANNEL_PROFILES = {
    "bunjang": ("profiles/bunjang/default", "profiles/bunjang/slot2"),
    "fruits": ("profiles/fruits/default", "profiles/fruits/slot2"),
    "band": ("band/default", "band/slot2"),
}


def create_snapshot(source_path: Path, destination_path: Path) -> None:
    """Copy a live SQLite database consistently without opening it for writes."""
    source = source_path.expanduser().resolve(strict=True)
    destination = destination_path.expanduser().resolve(strict=False)
    if source == destination:
        raise ValueError("snapshot destination must differ from the source database")
    destination.parent.mkdir(parents=True, exist_ok=True)
    uri = f"{source.as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=30) as source_conn:
        with sqlite3.connect(str(destination), timeout=30) as destination_conn:
            source_conn.backup(destination_conn)


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
    }


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    if table not in _tables(connection):
        return set()
    return {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}");')}


def _count_by(connection: sqlite3.Connection, table: str, column: str) -> dict[str, int]:
    if not {table, column}.issubset({table} | _columns(connection, table)):
        return {}
    return {
        str(row[0] if row[0] is not None else "(NULL)"): int(row[1])
        for row in connection.execute(
            f'SELECT "{column}", COUNT(*) FROM "{table}" GROUP BY "{column}" ORDER BY "{column}";'
        )
    }


def _fetch_dicts(connection: sqlite3.Connection, query: str) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(query).fetchall()]


def audit_database(db_path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Run SELECT-only ledger and channel-consistency checks against a DB copy."""
    current = now or datetime.now().astimezone()
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON;")
    try:
        table_names = _tables(connection)
        state_counts = _count_by(connection, "skus", "state")
        total_skus = sum(state_counts.values())
        sold_in_inventory = state_counts.get("SOLD", 0)
        missing_photos: list[dict[str, str]] = []
        photo_zero_count = 0
        if {"skus", "sku_media"}.issubset(table_names):
            rows = _fetch_dicts(
                connection,
                """SELECT s.sku_id, s.sku_code, s.title
                   FROM skus s LEFT JOIN sku_media m ON m.sku_id = s.sku_id
                   GROUP BY s.sku_id HAVING COUNT(m.media_id) = 0
                   ORDER BY s.sku_code LIMIT 10;""",
            )
            photo_zero_count = int(
                connection.execute(
                    """SELECT COUNT(*) FROM skus s WHERE NOT EXISTS
                       (SELECT 1 FROM sku_media m WHERE m.sku_id = s.sku_id);"""
                ).fetchone()[0]
            )
            missing_photos = [
                {"pid": str(row["sku_code"] or row["sku_id"]), "title": str(row["title"])}
                for row in rows
            ]

        listing_columns = _columns(connection, "channel_listings")
        bunjang: dict[str, Any] = {
            "listed_without_active": 0,
            "sold_with_active_double_sale_risk": 0,
            "hidden_flag_status_mismatch": 0,
            "duplicate_remote_listing_ids": [],
            "unlinked_listing_count": 0,
        }
        if {"skus", "channel_listings"}.issubset(table_names):
            if "channel_payload_json" in listing_columns:
                hidden_expr = (
                    "COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), "
                    "json_extract(l.channel_payload_json, '$.bunjang_hidden'), 0)"
                )
            else:
                hidden_expr = "COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), 0)"
            bunjang["listed_without_active"] = int(
                connection.execute(
                    """SELECT COUNT(*) FROM skus s WHERE s.state = 'LISTED'
                       AND NOT EXISTS (SELECT 1 FROM channel_listings l
                         WHERE l.sku_id = s.sku_id AND l.channel_code = 'bunjang'
                           AND l.listing_status = 'ACTIVE');"""
                ).fetchone()[0]
            )
            bunjang["sold_with_active_double_sale_risk"] = int(
                connection.execute(
                    """SELECT COUNT(DISTINCT s.sku_id) FROM skus s JOIN channel_listings l
                       ON l.sku_id = s.sku_id WHERE s.state = 'SOLD'
                       AND l.channel_code = 'bunjang' AND l.listing_status = 'ACTIVE';"""
                ).fetchone()[0]
            )
            bunjang["hidden_flag_status_mismatch"] = int(
                connection.execute(
                    f"""SELECT COUNT(DISTINCT s.sku_id) FROM skus s JOIN channel_listings l
                        ON l.sku_id = s.sku_id WHERE l.channel_code = 'bunjang'
                        AND (({hidden_expr} = 1 AND l.listing_status = 'ACTIVE')
                          OR ({hidden_expr} = 0 AND l.listing_status = 'DELISTED'));"""
                ).fetchone()[0]
            )
            bunjang["unlinked_listing_count"] = int(
                connection.execute(
                    """SELECT COUNT(*) FROM channel_listings l LEFT JOIN skus s
                       ON s.sku_id = l.sku_id WHERE l.channel_code = 'bunjang'
                       AND s.sku_id IS NULL;"""
                ).fetchone()[0]
            )
            bunjang["duplicate_remote_listing_ids"] = _fetch_dicts(
                connection,
                """SELECT remote_listing_id, COUNT(*) AS count
                   FROM channel_listings WHERE channel_code = 'bunjang'
                     AND COALESCE(remote_listing_id, '') != ''
                   GROUP BY remote_listing_id HAVING COUNT(*) > 1
                   ORDER BY count DESC, remote_listing_id;""",
            )

        band: dict[str, Any] = {
            "own_posts": {"total": 0, "within_30_days": 0, "older_than_30_days": 0},
            "unlinked_own_posts": 0,
            "unlinked_basis": "",
            "suspected_brand_mismatches": [],
            "schedule_status_counts": {},
            "stale_scheduled_count": 0,
            "queue_health": {"pending_count": 0, "failed_count": 0, "stale_count": 0},
        }
        if "band_market_posts" in table_names:
            post_cols = _columns(connection, "band_market_posts")
            if "is_own_post" in post_cols and "posted_at" in post_cols:
                own = connection.execute(
                    "SELECT COUNT(*) FROM band_market_posts WHERE is_own_post = 1;"
                ).fetchone()[0]
                cutoff = (current - timedelta(days=30)).isoformat()
                recent = connection.execute(
                    """SELECT COUNT(*) FROM band_market_posts
                       WHERE is_own_post = 1 AND posted_at >= ?;""",
                    (cutoff,),
                ).fetchone()[0]
                band["own_posts"] = {
                    "total": int(own),
                    "within_30_days": int(recent),
                    "older_than_30_days": max(0, int(own) - int(recent)),
                }
                if "sku_id" not in post_cols:
                    band["unlinked_own_posts"] = int(own)
                    band["unlinked_basis"] = (
                        "band_market_posts schema has no sku_id; "
                        "no explicit own-post/SKU link is stored"
                    )
                else:
                    band["unlinked_own_posts"] = int(
                        connection.execute(
                            """SELECT COUNT(*) FROM band_market_posts p LEFT JOIN skus s
                               ON s.sku_id = p.sku_id
                               WHERE p.is_own_post = 1 AND s.sku_id IS NULL;"""
                        ).fetchone()[0]
                    )
                    band["unlinked_basis"] = "explicit sku_id relation"
                if {"brand", "body_text"}.issubset(post_cols) and "skus" in table_names:
                    post_rows = _fetch_dicts(
                        connection,
                        """SELECT p.post_uid, p.brand AS post_brand, p.body_text, p.posted_at
                           FROM band_market_posts p WHERE p.is_own_post = 1
                           AND TRIM(COALESCE(p.brand, '')) != '' ORDER BY p.posted_at DESC;""",
                    )
                    skus = _fetch_dicts(
                        connection,
                        """SELECT sku_id, sku_code, title, brand FROM skus
                           WHERE TRIM(COALESCE(brand, '')) != '';""",
                    )
                    for post in post_rows:
                        text = str(post["body_text"] or "").casefold()
                        match = next(
                            (
                                sku
                                for sku in skus
                                if str(sku["sku_code"]).casefold() in text
                                or (
                                    str(sku["title"]).strip()
                                    and str(sku["title"]).casefold() in text
                                )
                            ),
                            None,
                        )
                        if (
                            match
                            and str(post["post_brand"]).casefold()
                            not in str(match["brand"]).casefold()
                        ):
                            band["suspected_brand_mismatches"].append(
                                {
                                    "post_uid": str(post["post_uid"]),
                                    "post_brand": str(post["post_brand"]),
                                    "sku_id": str(match["sku_id"]),
                                    "sku_brand": str(match["brand"]),
                                    "title": str(match["title"]),
                                }
                            )
                            if len(band["suspected_brand_mismatches"]) >= 10:
                                break
        if "band_schedule_queue" in table_names:
            band["schedule_status_counts"] = _count_by(connection, "band_schedule_queue", "status")
            status_counts = band["schedule_status_counts"]
            band["queue_health"]["pending_count"] = sum(
                count
                for status, count in status_counts.items()
                if any(
                    word in status.casefold() for word in ("pending", "queued", "scheduled", "wait")
                )
            )
            band["queue_health"]["failed_count"] = sum(
                count
                for status, count in status_counts.items()
                if any(word in status.casefold() for word in ("fail", "error", "dead"))
            )
            queue_cols = _columns(connection, "band_schedule_queue")
            age_column = next(
                (
                    name
                    for name in ("updated_at", "created_at", "scheduled_at")
                    if name in queue_cols
                ),
                None,
            )
            if age_column:
                stale_cutoff = (current - timedelta(days=1)).isoformat()
                band["queue_health"]["stale_count"] = int(
                    connection.execute(
                        f'SELECT COUNT(*) FROM band_schedule_queue WHERE "{age_column}" < ?;',
                        (stale_cutoff,),
                    ).fetchone()[0]
                )
        elif "band_rotation_state" in table_names:
            band["schedule_status_counts"] = _count_by(
                connection, "band_rotation_state", "rotation_status"
            )
            rotation_counts = band["schedule_status_counts"]
            band["queue_health"]["pending_count"] = rotation_counts.get("SCHEDULED", 0)
            band["queue_health"]["failed_count"] = rotation_counts.get("EXPIRED_14D", 0)
            rotation_cols = _columns(connection, "band_rotation_state")
            if {"rotation_status", "last_posted_at"}.issubset(rotation_cols):
                stale_cutoff = (current - timedelta(days=14)).isoformat()
                band["stale_scheduled_count"] = int(
                    connection.execute(
                        """SELECT COUNT(*) FROM band_rotation_state
                           WHERE rotation_status = 'SCHEDULED' AND last_posted_at < ?;""",
                        (stale_cutoff,),
                    ).fetchone()[0]
                )
                band["queue_health"]["stale_count"] = band["stale_scheduled_count"]

        exceptions: dict[str, Any] = {"unprocessed_count": 0, "by_type": {}}
        if {"channel_listings", "outbox_jobs", "skus", "band_rotation_state"}.issubset(table_names):
            exception_query = """SELECT kind, COUNT(*) AS count FROM (
                 SELECT 'listing' AS kind FROM channel_listings l JOIN skus s ON s.sku_id = l.sku_id
                   WHERE l.listing_status = 'RECONCILE_REQUIRED'
                     OR (l.error_detail != '' AND l.listing_status NOT IN ('SOLD_HERE', 'DELISTED')
                       AND NOT EXISTS (
                         SELECT 1 FROM outbox_jobs p
                         WHERE p.listing_id=l.listing_id AND p.job_type='PUBLISH'))
                 UNION ALL
                 SELECT 'outbox' AS kind FROM outbox_jobs o JOIN skus s ON s.sku_id=o.sku_id
                   WHERE (o.job_type IN ('DELIST','LIQUIDATE_DELIST')
                     AND (o.status IN ('RECONCILE_REQUIRED','DEAD') OR o.last_error != ''))
                      OR (o.job_type='PUBLISH' AND o.status='RECONCILE_REQUIRED')
                 UNION ALL
                 SELECT 'bid' AS kind FROM band_rotation_state b JOIN skus s ON s.sku_id=b.sku_id
                   WHERE b.highest_bid_krw IS NOT NULL AND s.state NOT IN ('SOLD','LIQUIDATED')
               ) GROUP BY kind;"""
            exceptions["by_type"] = {
                str(row["kind"]): int(row["count"])
                for row in _fetch_dicts(connection, exception_query)
            }
            exceptions["unprocessed_count"] = sum(exceptions["by_type"].values())
        elif "exception_queue" in table_names:
            exceptions["by_type"] = _count_by(connection, "exception_queue", "status")
            exceptions["unprocessed_count"] = sum(exceptions["by_type"].values())

        integrity: dict[str, Any] = {"quick_check": "unavailable", "foreign_key_violations": 0}
        try:
            integrity["quick_check"] = str(connection.execute("PRAGMA quick_check;").fetchone()[0])
            integrity["foreign_key_violations"] = len(
                connection.execute("PRAGMA foreign_key_check;").fetchall()
            )
        except sqlite3.Error as exc:
            integrity["error"] = f"{type(exc).__name__}: {exc}"
        return {
            "sku_state_counts": state_counts,
            "sku_total": total_skus,
            "inventory_sold_mixed_in_count": sold_in_inventory,
            "missing_photo_sku_count": photo_zero_count,
            "missing_photo_samples": missing_photos,
            "bunjang": bunjang,
            "band": band,
            "exceptions": exceptions,
            "integrity": integrity,
            "available_tables": sorted(table_names),
        }
    finally:
        connection.close()


def audit_static_code(views_root: Path) -> dict[str, Any]:
    """Count raw SQLite references and identify oversized HUD view modules."""
    raw_sql: list[dict[str, Any]] = []
    god_files: list[dict[str, Any]] = []
    for path in sorted(views_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        sqlite_count = len(re.findall(r"\bsqlite3\b", text))
        execute_count = len(re.findall(r"\.execute\s*\(", text))
        if sqlite_count or execute_count:
            raw_sql.append(
                {
                    "file": path.relative_to(views_root).as_posix(),
                    "sqlite3_references": sqlite_count,
                    "execute_calls": execute_count,
                }
            )
        lines = len(text.splitlines())
        if lines > 1500:
            god_files.append({"file": path.relative_to(views_root).as_posix(), "lines": lines})
    return {
        "raw_sql_files": raw_sql,
        "sqlite3_reference_count": sum(item["sqlite3_references"] for item in raw_sql),
        "execute_call_count": sum(item["execute_calls"] for item in raw_sql),
        "god_files_over_1500_lines": god_files,
    }


def inspect_widget_tree(root: Any) -> dict[str, Any]:
    """Extract visible buttons, tables, clipping risks, and forbidden copy."""
    from PyQt6.QtWidgets import (
        QAbstractSpinBox,
        QComboBox,
        QLineEdit,
        QPlainTextEdit,
        QPushButton,
        QTableView,
        QTextEdit,
        QWidget,
    )

    widgets = [root, *root.findChildren(QWidget)]
    visible = [widget for widget in widgets if widget.isVisible()]
    buttons: list[str] = []
    clipped: list[dict[str, Any]] = []
    table_data: list[dict[str, Any]] = []
    pagination = False
    copy_matches: list[dict[str, str]] = []

    for widget in visible:
        text = ""
        for getter in ("text", "placeholderText", "toPlainText", "windowTitle"):
            method = getattr(widget, getter, None)
            if callable(method):
                try:
                    value = method()
                except (RuntimeError, TypeError):
                    continue
                if isinstance(value, str):
                    text += " " + value
        for forbidden in _FORBIDDEN_TEXT:
            if forbidden.casefold() in text.casefold():
                copy_matches.append(
                    {"text": forbidden, "widget": widget.objectName() or type(widget).__name__}
                )

        if isinstance(widget, QPushButton):
            label = widget.text().strip()
            if label:
                buttons.append(label)
        if isinstance(
            widget,
            (QPushButton, QLineEdit, QComboBox, QAbstractSpinBox, QPlainTextEdit, QTextEdit),
        ):
            hint = widget.sizeHint().width()
            width = widget.width()
            if width <= 0 or (hint > 0 and width < hint * 0.75):
                clipped.append(
                    {
                        "widget": widget.objectName() or type(widget).__name__,
                        "text": text.strip()[:100],
                        "width": width,
                        "size_hint_width": hint,
                    }
                )
        if isinstance(widget, QTableView):
            model = widget.model()
            if model is None:
                continue
            headers = [
                str(model.headerData(index, widget.horizontalHeader().orientation()) or "")
                for index in range(model.columnCount())
            ]
            widths = [widget.columnWidth(index) for index in range(model.columnCount())]
            header_metrics = widget.horizontalHeader().fontMetrics()
            risky = [
                {
                    "header": header,
                    "width": widths[index],
                    "min_expected_width": max(
                        24,
                        header_metrics.horizontalAdvance(header) + 12,
                        len(header) * 12,
                    ),
                }
                for index, header in enumerate(headers)
                if widths[index] <= 0
                or widths[index]
                < max(
                    24,
                    header_metrics.horizontalAdvance(header) + 12,
                    len(header) * 12,
                )
                * 0.85
            ]
            table_data.append(
                {
                    "widget": widget.objectName() or type(widget).__name__,
                    "headers": headers,
                    "rows": model.rowCount(),
                    "sorting_enabled": bool(getattr(widget, "isSortingEnabled", lambda: False)()),
                    "pagination_controls_present": any(
                        ("page" in (child.objectName() or "").casefold())
                        or ("페이지" in getattr(child, "text", lambda: "")())
                        for child in visible
                    ),
                    "truncated_columns": risky,
                }
            )
        name = (widget.objectName() or "").casefold()
        if any(word in name for word in ("page", "pagination", "prev", "next")):
            pagination = True
    for table in table_data:
        table["pagination_controls_present"] = bool(
            table["pagination_controls_present"] or pagination
        )
    return {
        "visible_buttons": buttons,
        "tables": table_data,
        "truncated_controls": clipped,
        "forbidden_copy_matches": copy_matches,
    }


def duplicate_buttons(view_results: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Return labels visible in more than one view."""
    locations: dict[str, list[str]] = collections.defaultdict(list)
    for view_name, details in view_results.items():
        for label in set(details.get("visible_buttons", [])):
            locations[label].append(view_name)
    return {label: screens for label, screens in sorted(locations.items()) if len(screens) > 1}


def _profile_storage(store: str, source_storage: Any, temporary_root: Path) -> tuple[Any, Path]:
    from nnos.config.paths import StorageConfig
    from nnos.config.store_profiles import get_store_profiles

    profiles = {profile.profile_id: profile for profile in get_store_profiles(source_storage)}
    source_root = profiles[store].app_root
    source_db = (
        source_storage.ledger_db_path
        if store == "ninety_nine"
        else source_root / "ledger" / "nnos.sqlite3"
    )
    snapshot = temporary_root / "snapshot" / "nnos.sqlite3"
    create_snapshot(source_db, snapshot)
    app_root = temporary_root / "app"
    storage = StorageConfig.load(
        app_root=app_root,
        ledger_db_path=snapshot,
        model_cache_root=temporary_root / "models",
        hot_media_root=temporary_root / "hot_media",
        cold_archive_root=temporary_root / "cold_archive",
        forensics_root=temporary_root / "forensics",
        environ={},
    )
    storage.ensure_directories()
    secret_path = app_root / "security" / "secrets.json"
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    secret_path.write_text(
        json.dumps({"version": 1, "values": {"db_backup_enabled": "false"}}),
        encoding="utf-8",
    )
    return storage, snapshot


def _connection_diagnostics(
    store_root: Path,
    db_report: dict[str, Any],
    *,
    shared_secrets_path: Path | None = None,
    model_root: Path | None = None,
) -> dict[str, Any]:
    secrets_path = store_root / "security" / "secrets.json"
    keys_configured = {"openrouter_api_key": False, "fal_api_key": False}
    for candidate in (secrets_path, shared_secrets_path):
        if candidate is None or not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            values = payload.get("values", {}) if isinstance(payload, dict) else {}
            for key in keys_configured:
                keys_configured[key] |= bool(isinstance(values, dict) and values.get(key))
        except (OSError, ValueError, TypeError):
            continue

    channel_states: dict[str, Any] = {}
    listing_summary: dict[str, dict[str, Any]] = {}
    db_path = db_report.get("_snapshot_path")
    if db_path:
        connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            if "channel_listings" in _tables(connection):
                rows = _fetch_dicts(
                    connection,
                    """SELECT channel_code, COUNT(*) AS total,
                       MAX(last_synced_at) AS last_sync,
                       SUM(CASE WHEN COALESCE(error_detail, '') != '' THEN 1 ELSE 0 END) AS errors
                       FROM channel_listings GROUP BY channel_code;""",
                )
                listing_summary = {
                    str(row["channel_code"]): {
                        "listing_count": int(row["total"]),
                        "last_sync_at": row["last_sync"],
                        "recent_error_count": int(row["errors"] or 0),
                        "recent_error_samples": [],
                    }
                    for row in rows
                }
                for channel in listing_summary:
                    errors = [
                        dict(row)
                        for row in connection.execute(
                            """SELECT error_detail FROM channel_listings
                               WHERE channel_code = ? AND COALESCE(error_detail, '') != ''
                               ORDER BY updated_at DESC LIMIT 3;""",
                            (channel,),
                        ).fetchall()
                    ]
                    listing_summary[channel]["recent_error_samples"] = [
                        str(row["error_detail"])[:240] for row in errors
                    ]
        finally:
            connection.close()
    for channel, relative_roots in _CHANNEL_PROFILES.items():
        sessions = [store_root / item for item in relative_roots]
        summary = listing_summary.get(channel, {})
        errors = int(summary.get("recent_error_count", 0))
        channel_states[channel] = {
            "indicator_status": "error"
            if errors
            else "success"
            if summary.get("last_sync_at")
            else "idle",
            "session_profile_exists": any(path.is_dir() for path in sessions),
            "session_profile_paths_exist": [path.is_dir() for path in sessions],
            **summary,
        }
    model_root = model_root or store_root / "models"
    backups = (
        [path for path in (store_root / "backups").glob("**/*") if path.is_file()]
        if (store_root / "backups").is_dir()
        else []
    )
    latest_backup = max(backups, key=lambda path: path.stat().st_mtime, default=None)
    return {
        "channel_indicators": channel_states,
        "secrets_file_exists": secrets_path.is_file(),
        "api_key_configured": keys_configured,
        "model_folder_exists": model_root.is_dir(),
        "model_folder_path": str(model_root),
        "latest_local_backup": (
            {
                "path": str(latest_backup),
                "modified_at": datetime.fromtimestamp(latest_backup.stat().st_mtime)
                .astimezone()
                .isoformat(),
            }
            if latest_backup
            else None
        ),
    }


class _AuditLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


def _measure_ui(
    store: str,
    storage: Any,
    runtime: Any,
    width: int,
    height: int,
    output_dir: Path,
) -> tuple[dict[str, Any], int, Any, float]:
    from PyQt6.QtWidgets import QApplication

    from nnos.hud.app import MissionControlWindow
    from nnos.hud.theme import DARK_MONOCHROME_QSS

    app = QApplication.instance() or QApplication(["qa_hud_audit"])
    app.setStyleSheet(DARK_MONOCHROME_QSS)
    handler = _AuditLogHandler()
    logging.getLogger().addHandler(handler)
    view_reports: dict[str, Any] = {}
    images = 0
    window: Any = None
    init_start = time.perf_counter()
    specs = [spec for spec in VIEW_SPECS if not spec.get("damine_only") or store == "damine"]
    try:
        window = MissionControlWindow(
            runtime.db,
            runtime=None,
            storage=storage,
            show_intake_tab=False,
            prewarm_cdp=False,
            store_profile_id=store,
        )
        window.resize(width, height)
        window.show()
        app.processEvents()
        time.sleep(0.08)
        app.processEvents()
        window_init_ms = round((time.perf_counter() - init_start) * 1000, 3)
        image_dir = output_dir / "screenshots"
        image_dir.mkdir(parents=True, exist_ok=True)
        for index, spec in enumerate(specs, 1):
            elapsed: list[float] = []
            errors: list[str] = []
            for _attempt in range(2):
                start = time.perf_counter()
                try:
                    if spec["tab"] is None:
                        window._select_view(spec["stack"]) if spec[
                            "name"
                        ] != "settings" else window.stack.setCurrentIndex(spec["stack"])
                    else:
                        window._open_workspace_tab(spec["stack"], spec["tab"])
                    app.processEvents()
                    time.sleep(0.04)
                    app.processEvents()
                except Exception as exc:  # record view-level failures and continue the audit
                    errors.append(f"{type(exc).__name__}: {exc}")
                elapsed.append(round((time.perf_counter() - start) * 1000, 3))
            window._sync_sidebar_selection(spec["stack"])
            app.processEvents()
            ui = inspect_widget_tree(window)
            view_reports[str(spec["name"])] = {
                "title": spec["title"],
                "first_load_ms": elapsed[0],
                "second_switch_ms": elapsed[1],
                "exceptions": errors,
                "warnings": list(handler.records),
                **ui,
            }
            screenshot_name = f"{index:02d}_{spec['name']}.png"
            if window.grab().save(str(image_dir / screenshot_name)):
                images += 1
            else:
                view_reports[str(spec["name"])].setdefault("exceptions", []).append(
                    f"screenshot save failed: {screenshot_name}"
                )
    finally:
        logging.getLogger().removeHandler(handler)
    return view_reports, images, window, window_init_ms


def _status_summary(
    db: dict[str, Any], ui: dict[str, Any], connection: dict[str, Any]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    integrity = db["integrity"]
    bunjang = db["bunjang"]
    band = db["band"]
    criteria = [
        {
            "criterion": "UI/UX 렌더링·잘림·금지 문구",
            "status": "FAIL"
            if any(v["forbidden_copy_matches"] for v in ui.values())
            else "WARN"
            if any(
                v["truncated_controls"] or any(t["truncated_columns"] for t in v["tables"])
                for v in ui.values()
            )
            else "PASS",
        },
        {
            "criterion": "성능·화면 초기화",
            "status": "WARN" if any(v["exceptions"] for v in ui.values()) else "PASS",
        },
        {
            "criterion": "원장 무결성·재고 정합성",
            "status": "FAIL"
            if integrity.get("quick_check") != "ok" or integrity.get("foreign_key_violations", 0)
            else "WARN"
            if db["missing_photo_sku_count"]
            else "PASS",
        },
        {
            "criterion": "번장↔밴드 채널링 연결성",
            "status": "FAIL"
            if bunjang["sold_with_active_double_sale_risk"]
            or bunjang["duplicate_remote_listing_ids"]
            else "WARN"
            if bunjang["listed_without_active"]
            or bunjang["hidden_flag_status_mismatch"]
            or band["unlinked_own_posts"]
            else "PASS",
        },
        {
            "criterion": "운영 관리성·작업환경",
            "status": "WARN"
            if not connection["model_folder_exists"]
            or any(
                not data["session_profile_exists"]
                for data in connection["channel_indicators"].values()
            )
            else "PASS",
        },
    ]
    issues: list[dict[str, str]] = []

    def add(priority: str, title: str, detail: object) -> None:
        if detail:
            issues.append({"priority": priority, "title": title, "detail": str(detail)})

    add("P0", "번장 이중판매 위험", bunjang["sold_with_active_double_sale_risk"])
    add("P1", "번장 remote_listing_id 중복", len(bunjang["duplicate_remote_listing_ids"]))
    add("P1", "예외 승인함 미처리", db["exceptions"]["unprocessed_count"])
    add(
        "P1",
        "DB 무결성 검사",
        integrity.get("quick_check")
        if integrity.get("quick_check") != "ok"
        else integrity.get("foreign_key_violations"),
    )
    add("P2", "LISTED인데 ACTIVE 리스팅 없음", bunjang["listed_without_active"])
    add("P2", "사진 없는 SKU", db["missing_photo_sku_count"])
    add("P2", "밴드 게시물 SKU 미연결", band["unlinked_own_posts"])
    add(
        "P2",
        "UI 잘림 위험 컨트롤",
        sum(
            len(v["truncated_controls"]) + sum(len(t["truncated_columns"]) for t in v["tables"])
            for v in ui.values()
        ),
    )
    add(
        "P3",
        "God-File (>1,500줄)",
        len(db.get("static_code", {}).get("god_files_over_1500_lines", [])),
    )
    issues.sort(key=lambda issue: (issue["priority"], issue["title"]))
    return criteria, issues


def write_reports(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "audit_report.json"
    md_path = output_dir / "audit_summary.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    criteria = report["summary"]["criteria"]
    issues = report["summary"]["priority_issues"]
    lines = [
        "# HUD 운영 QA 감사 요약",
        "",
        f"- 스토어: `{report['store']}`",
        f"- 실행 시각: `{report['generated_at']}`",
        f"- 출력 폴더: `{output_dir}`",
        "- 안전 경계: 운영 DB는 SQLite backup() 소스로만 읽었고, UI/runtime은 임시 스냅샷과 "
        "임시 저장소를 사용했습니다. Chrome 클릭 및 원격 API 쓰기는 수행하지 않았습니다.",
        "",
        "## OS 개편 목표 5대 기준",
        "",
        "| 기준 | 결과 |",
        "|---|---|",
    ]
    lines.extend(f"| {item['criterion']} | **{item['status']}** |" for item in criteria)
    lines.extend(["", "## 우선순위별 문제", ""])
    if issues:
        lines.extend(
            f"- **{item['priority']} · {item['title']}** — {item['detail']}" for item in issues
        )
    else:
        lines.append("- 확인된 우선순위 문제 없음")
    perf = report["performance"]
    lines.extend(
        [
            "",
            "## 핵심 지표",
            "",
            f"- bootstrap: {perf['bootstrap_ms']} ms / window init: "
            f"{perf['window_init_ms']} ms / shutdown: {perf['shutdown_ms']} ms",
            f"- SKU: {report['database']['sku_total']} / 사진 없는 SKU: "
            f"{report['database']['missing_photo_sku_count']} / 예외 승인함: "
            f"{report['database']['exceptions']['unprocessed_count']}",
            f"- 화면: {len(report['views'])} / 스크린샷: {perf['screenshot_count']} / "
            f"FAIL 기준: {report['summary']['fail_count']}",
            "",
            "상세 수치, 화면별 위젯/테이블 검사, 오류 샘플은 `audit_report.json`을 참조하세요.",
            "",
        ]
    )
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite 스냅샷 기반 HUD 읽기 전용 운영 QA 감사")
    parser.add_argument("--store", choices=("ninety_nine", "damine"), default="ninety_nine")
    parser.add_argument("--output", type=Path, help="보고서 출력 디렉터리")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--offscreen", action="store_true", help="Qt offscreen 플랫폼 사용")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.width < 1 or args.height < 1:
        raise SystemExit("--width와 --height는 양수여야 합니다.")
    if args.offscreen:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from nnos.bootstrap import build_runtime
    from nnos.config.paths import StorageConfig
    from nnos.config.store_profiles import get_store_profiles

    source_storage = StorageConfig.load()
    source_profile = {
        profile.profile_id: profile for profile in get_store_profiles(source_storage)
    }[args.store]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_dir = (
        (args.output or source_profile.app_root / "qa_audit" / timestamp).expanduser().resolve()
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_context = tempfile.TemporaryDirectory(prefix="nnos-qa-hud-")
    temp_root = Path(temp_context.name)
    env_before = {key: os.environ.get(key) for key in source_storage.model_cache_env_map()}
    runtime: Any = None
    window: Any = None
    view_reports: dict[str, Any] = {}
    screenshots = 0
    startup_begin = time.perf_counter()
    bootstrap_ms = 0.0
    window_init_ms = 0.0
    shutdown_ms = 0.0
    try:
        isolated_storage, snapshot = _profile_storage(args.store, source_storage, temp_root)
        # Real runtime construction is profiled, but all configured paths point
        # into temp_root and no runtime command or transport is invoked.
        bootstrap_start = time.perf_counter()
        runtime = build_runtime(isolated_storage, store_id=args.store)
        bootstrap_ms = round((time.perf_counter() - bootstrap_start) * 1000, 3)
        db_report = audit_database(snapshot)
        view_reports, screenshots, window, window_init_ms = _measure_ui(
            args.store, isolated_storage, runtime, args.width, args.height, output_dir
        )
        db_report["_snapshot_path"] = str(snapshot)
        connection_report = _connection_diagnostics(
            source_profile.app_root,
            db_report,
            shared_secrets_path=source_profile.shared_secrets_path,
            model_root=source_profile.model_cache_root,
        )
        static = audit_static_code(ROOT / "src" / "nnos" / "hud" / "views")
        db_report.pop("_snapshot_path", None)
        db_report["static_code"] = static
        duplicates = duplicate_buttons(view_reports)
        for details in view_reports.values():
            details["warnings"] = sorted(set(details["warnings"]))
        fail_count_before = 0
        report = {
            "store": args.store,
            "generated_at": datetime.now().astimezone().isoformat(),
            "read_only_guarantees": {
                "production_db_opened_read_only": True,
                "snapshot_created_with_sqlite_backup": True,
                "ui_runtime_data_root_is_temporary": True,
                "browser_clicks_or_remote_writes_performed": False,
            },
            "paths": {
                "source_db": str(
                    source_storage.ledger_db_path
                    if args.store == "ninety_nine"
                    else source_profile.app_root / "ledger" / "nnos.sqlite3"
                ),
                "output_dir": str(output_dir),
            },
            "performance": {
                "bootstrap_ms": bootstrap_ms,
                "window_init_ms": window_init_ms,
                "shutdown_ms": shutdown_ms,
                "screenshot_count": screenshots,
                "total_audit_ms": round((time.perf_counter() - startup_begin) * 1000, 3),
            },
            "views": view_reports,
            "duplicate_buttons_across_views": duplicates,
            "database": db_report,
            "connectivity_and_environment": connection_report,
        }
        criteria, issues = _status_summary(db_report, view_reports, connection_report)
        fail_count_before = sum(item["status"] == "FAIL" for item in criteria)
        report["summary"] = {
            "criteria": criteria,
            "priority_issues": issues,
            "fail_count": fail_count_before,
        }
        write_reports(report, output_dir)
    finally:
        if window is not None:
            close_start = time.perf_counter()
            try:
                window.close()
                from PyQt6.QtWidgets import QApplication

                QApplication.processEvents()
            except Exception:
                pass
            shutdown_ms += (time.perf_counter() - close_start) * 1000
        if runtime is not None:
            close_start = time.perf_counter()
            try:
                runtime.shutdown(close_transports=False)
            except Exception:
                try:
                    runtime.db.close()
                except Exception:
                    pass
            shutdown_ms += (time.perf_counter() - close_start) * 1000
        shutdown_ms = round(shutdown_ms, 3)
        for key, value in env_before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        temp_context.cleanup()
        # Persist the measured shutdown time after normal close/shutdown.
        report_path = output_dir / "audit_report.json"
        if report_path.is_file():
            try:
                completed = json.loads(report_path.read_text(encoding="utf-8"))
                completed["performance"]["shutdown_ms"] = shutdown_ms
                completed["performance"]["total_audit_ms"] = round(
                    (time.perf_counter() - startup_begin) * 1000, 3
                )
                write_reports(completed, output_dir)
            except (OSError, ValueError, KeyError, TypeError):
                pass
    report_path = output_dir / "audit_report.json"
    if not report_path.is_file():
        print(f"감사 실패: 보고서를 만들지 못했습니다: {output_dir}", file=sys.stderr)
        return 2
    final_report = json.loads(report_path.read_text(encoding="utf-8"))
    print(
        f"감사 완료: {output_dir}\n"
        f"bootstrap {final_report['performance']['bootstrap_ms']} ms / "
        f"shutdown {final_report['performance']['shutdown_ms']} ms / "
        f"FAIL {final_report['summary']['fail_count']} / "
        f"스크린샷 {final_report['performance']['screenshot_count']}장"
    )
    return 1 if final_report["summary"]["fail_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
