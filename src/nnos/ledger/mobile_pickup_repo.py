"""Zero-Qt SQLite repository for mobile store pickup of sold Band & Bunjang items (PR-90)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from nnos.domain.band_nickname import extract_winner_nickname
from nnos.domain.entities import kst_now

VALID_PICKUP_CHANNELS = frozenset({"all", "band", "bunjang", "karrot"})
_MARK_CHANNELS = frozenset({"band", "bunjang", "karrot"})
VALID_PICKUP_PERIODS = frozenset({"today", "3d", "7d", "30d", "month"})

_ENSURE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS mobile_pickup_marks (
    channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang', 'karrot')),
    item_key     TEXT NOT NULL,
    picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (channel_code, item_key)
);
"""


def _ensure_pickup_marks_schema(conn: sqlite3.Connection) -> None:
    """Ensure mobile_pickup_marks exists and allows 'karrot' without losing existing rows."""
    conn.execute(_ENSURE_TABLE_SQL)
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='mobile_pickup_marks';"
    ).fetchone()
    ddl = str(row[0] or "") if row else ""
    if ddl and "'karrot'" not in ddl:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mobile_pickup_marks_v2 (
                channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang', 'karrot')),
                item_key     TEXT NOT NULL,
                picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (channel_code, item_key)
            );
            """
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO mobile_pickup_marks_v2
                (channel_code, item_key, picked_up, updated_at)
            SELECT channel_code, item_key, picked_up, updated_at
            FROM mobile_pickup_marks;
            """
        )
        conn.execute("DROP TABLE mobile_pickup_marks;")
        conn.execute("ALTER TABLE mobile_pickup_marks_v2 RENAME TO mobile_pickup_marks;")


def resolve_period_start_date(period: str, captured_at: datetime) -> str:
    """Resolve mobile period filter ('today' | '3d' | '7d' | 'month') to YYYY-MM-DD."""
    norm = str(period or "7d").strip().lower()
    if norm not in VALID_PICKUP_PERIODS:
        raise ValueError(f"Unsupported period: {period!r}")
    today = captured_at.date()
    if norm == "today":
        return today.isoformat()
    if norm == "3d":
        return (today - timedelta(days=2)).isoformat()
    if norm == "7d":
        return (today - timedelta(days=6)).isoformat()
    if norm == "30d":
        return (today - timedelta(days=29)).isoformat()
    return today.replace(day=1).isoformat()


def _parse_photo_json(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip() for x in parsed if str(x or "").strip()]


def _load_pickup_marks(conn: sqlite3.Connection, channel_code: str) -> dict[str, tuple[bool, str]]:
    try:
        rows = conn.execute(
            """
            SELECT item_key, picked_up, updated_at
            FROM mobile_pickup_marks
            WHERE channel_code = ?;
            """,
            (channel_code,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        str(row["item_key"]): (bool(int(row["picked_up"] or 0)), str(row["updated_at"] or ""))
        for row in rows
    }


def _ensure_pickup_cancellations_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pickup_cancellations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_code TEXT NOT NULL,
            item_key TEXT NOT NULL,
            sku_id TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            cancelled_at TEXT NOT NULL,
            UNIQUE(channel_code, item_key)
        );
        """
    )


def _load_pickup_cancellations(
    conn: sqlite3.Connection, channel_code: str | None = None
) -> dict[tuple[str, str], tuple[str, str]]:
    try:
        if channel_code:
            rows = conn.execute(
                """
                SELECT channel_code, item_key, reason, cancelled_at
                FROM pickup_cancellations
                WHERE LOWER(channel_code) = LOWER(?);
                """,
                (channel_code,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT channel_code, item_key, reason, cancelled_at
                FROM pickup_cancellations;
                """
            ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        (str(row["channel_code"] or "").strip().lower(), str(row["item_key"] or "").strip()): (
            str(row["reason"] or ""),
            str(row["cancelled_at"] or ""),
        )
        for row in rows
    }


def record_pickup_cancellation_on_conn(
    conn: sqlite3.Connection,
    *,
    channel_code: str,
    item_key: str,
    sku_id: str,
    reason: str,
    cancelled_at: str,
) -> dict[str, Any]:
    """Persist pickup sale cancellation and revert linked SKU state on an open write connection."""
    norm_channel = str(channel_code or "band").strip().lower() or "band"
    norm_key = str(item_key or "").strip()
    norm_sku = str(sku_id or "").strip()
    norm_reason = str(reason or "노쇼/판매불가").strip() or "노쇼/판매불가"
    _ensure_pickup_cancellations_schema(conn)
    conn.execute(
        """
        INSERT INTO pickup_cancellations (channel_code, item_key, sku_id, reason, cancelled_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(channel_code, item_key) DO UPDATE SET
            sku_id = CASE
                WHEN excluded.sku_id != '' THEN excluded.sku_id
                ELSE pickup_cancellations.sku_id
            END,
            reason = excluded.reason,
            cancelled_at = excluded.cancelled_at;
        """,
        (norm_channel, norm_key, norm_sku, norm_reason, cancelled_at),
    )
    if norm_sku:
        try:
            conn.execute(
                """
                UPDATE skus
                SET state = CASE
                        WHEN EXISTS (
                            SELECT 1 FROM channel_listings AS cl
                            WHERE cl.sku_id = skus.sku_id AND cl.listing_status = 'ACTIVE'
                        ) THEN 'LISTED'
                        ELSE 'ANALYZED'
                    END,
                    final_sold_price = NULL,
                    sold_channel = NULL,
                    lock_version = lock_version + 1,
                    updated_at = ?
                WHERE sku_id = ?
                  AND state != 'LIQUIDATED';
                """,
                (cancelled_at, norm_sku),
            )
            conn.execute(
                """
                UPDATE band_rotation_state
                SET rotation_status = 'ELIGIBLE',
                    updated_at = ?
                WHERE sku_id = ?
                  AND rotation_status = 'SOLD';
                """,
                (cancelled_at, norm_sku),
            )
            if norm_channel == "band":
                conn.execute(
                    """
                    UPDATE band_ledger_posts
                    SET post_status = 'CANCELLED',
                        updated_at = ?
                    WHERE band_pid = ?;
                    """,
                    (cancelled_at, norm_key),
                )
        except sqlite3.OperationalError:
            pass
    return {
        "channel_code": norm_channel,
        "item_key": norm_key,
        "sku_id": norm_sku,
        "cancelled": True,
        "reason": norm_reason,
        "cancelled_at": cancelled_at,
    }


def _annotate_cancellations(
    items: list[dict[str, Any]],
    cancellations: dict[tuple[str, str], tuple[str, str]],
) -> None:
    for item in items:
        ch = str(item.get("channel_code") or "band").strip().lower()
        key = str(item.get("item_key") or "").strip()
        hit = cancellations.get((ch, key))
        if hit is not None:
            item["cancelled"] = True
            item["cancel_reason"] = hit[0]
            item["cancelled_at"] = hit[1]
        else:
            item.setdefault("cancelled", False)
            item.setdefault("cancel_reason", "")
            item.setdefault("cancelled_at", "")



_BAND_NOTICE_KEYWORDS: tuple[str, ...] = (
    "마감",
    "업뎃",
    "업데이트",
    "고맙",
    "감사",
    "공지",
    "안내",
    "휴무",
    "택배",
    "발송",
    "배송",
    "입금",
    "정산",
    "이벤트",
    "추첨",
    "당첨",
    "안녕하세요",
    "수고",
    "죄송",
    "문의",
    "채팅",
    "라이브",
    "방송",
    "예고",
    "잠시뒤",
    "잠시 후",
    "오늘 오후",
    "오전.",
)
_BAND_PRODUCT_PRICE_RE = re.compile(
    r"(?:\d{1,3}(?:[,.]\d{3})+|\d{4,6}\s*원(?:대)?)",
    re.IGNORECASE,
)
_BAND_PRODUCT_SIZE_RE = re.compile(
    r"(?:\b(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|FREE)\b|"
    r"(?:44|55|66|77|88|90|95|100|105|110)\s*[-~]\s*"
    r"(?:44|55|66|77|88|90|95|100|105|110)|"
    r"사이즈\s*[:：]?\s*(?:Free|프리|\d{2,3}|[XSML]))",
    re.IGNORECASE,
)
_BAND_PRODUCT_BRAND_RE = re.compile(r"(?<![A-Za-z])[A-Z][A-Z0-9&'-]{1,}(?![A-Za-z])")


def is_non_product_band_notice(
    title: str,
    *,
    list_price_krw: int = 0,
    sold_price_krw: int = 0,
    linked_sku_id: str = "",
) -> bool:
    """Return True for unlinked 0-KRW Band chatter/notice posts (closing, update, thanks)."""
    if str(linked_sku_id or "").strip():
        return False
    if int(list_price_krw or 0) > 0 or int(sold_price_krw or 0) > 0:
        return False
    norm = str(title or "").strip().lower()
    if not norm:
        return True
    if (
        _BAND_PRODUCT_PRICE_RE.search(norm)
        or _BAND_PRODUCT_SIZE_RE.search(norm)
        or _BAND_PRODUCT_BRAND_RE.search(str(title or ""))
    ):
        return False
    return any(kw in norm for kw in _BAND_NOTICE_KEYWORDS)


def _extract_band_title_lookup_keys(title: str) -> list[str]:
    """Return normalized exact & category-stripped lookup keys for SKU title matching."""
    norm = str(title or "").strip().lower()
    if not norm:
        return []
    keys = [norm]
    bracket_idx = norm.find("[")
    if bracket_idx > 0:
        stripped = norm[bracket_idx:].strip()
        if stripped and stripped not in keys:
            keys.append(stripped)
    if ">" in norm:
        after_cat = norm.rsplit(">", 1)[-1].strip()
        if after_cat and after_cat not in keys:
            keys.append(after_cat)
    return keys


def _load_title_to_sku_info_map(
    conn: sqlite3.Connection,
    titles: list[str],
) -> dict[str, tuple[str, str]]:
    """Resolve normalized Band post titles (exact or category-stripped) to (sku_id, sku_code)."""
    lookup_keys: list[str] = []
    for raw in titles:
        for key in _extract_band_title_lookup_keys(raw):
            if key not in lookup_keys:
                lookup_keys.append(key)
    if not lookup_keys:
        return {}
    placeholders = ",".join("?" for _ in lookup_keys)
    out: dict[str, tuple[str, str]] = {}
    try:
        rows = conn.execute(
            f"SELECT sku_id, sku_code, LOWER(TRIM(title)) AS norm_title FROM skus "  # noqa: S608
            f"WHERE LOWER(TRIM(title)) IN ({placeholders});",
            lookup_keys,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    for row in rows:
        nt = str(row["norm_title"] or "").strip()
        sid = str(row["sku_id"] or "").strip()
        scode = str(row["sku_code"] or "").strip()
        if nt and sid and nt not in out:
            out[nt] = (sid, scode)
    return out


def _resolve_title_fallback_sku_info(
    title: str,
    title_to_sku_info: dict[str, tuple[str, str]],
) -> tuple[str, str]:
    for key in _extract_band_title_lookup_keys(title):
        info = title_to_sku_info.get(key)
        if info:
            return info
    return ("", "")


def _load_title_to_sku_id_map(
    conn: sqlite3.Connection,
    titles: list[str],
) -> dict[str, str]:
    """Resolve normalized Band post titles (exact or category-stripped) to SKU IDs."""
    return {
        k: v[0] for k, v in _load_title_to_sku_info_map(conn, titles).items()
    }


def _resolve_title_fallback_sku_id(
    title: str,
    title_to_sku_id: dict[str, str],
) -> str:
    for key in _extract_band_title_lookup_keys(title):
        sid = title_to_sku_id.get(key)
        if sid:
            return sid
    return ""


def _load_sku_media_map(
    conn: sqlite3.Connection,
    sku_ids: list[str],
) -> dict[str, list[str]]:
    if not sku_ids:
        return {}
    placeholders = ",".join("?" for _ in sku_ids)
    rows = conn.execute(
        f"""
        SELECT sku_id, studio_path, original_path
        FROM sku_media
        WHERE sku_id IN ({placeholders})
        ORDER BY is_primary DESC, sort_order ASC, created_at ASC;
        """,
        tuple(sku_ids),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for row in rows:
        sid = str(row["sku_id"] or "")
        studio = str(row["studio_path"] or "").strip()
        orig = str(row["original_path"] or "").strip()
        chosen = studio or orig
        if sid and chosen:
            out.setdefault(sid, []).append(chosen)
    return out


def _build_sku_photo_entries(store_id: str, sku_id: str, count: int) -> list[dict[str, Any]]:
    enc_store = quote(store_id, safe="")
    enc_sku = quote(sku_id, safe="")
    return [
        {
            "index": idx,
            "thumb_url": f"/api/stores/{enc_store}/media/sku/{enc_sku}/{idx}?size=thumb",
            "orig_url": f"/api/stores/{enc_store}/media/sku/{enc_sku}/{idx}?size=orig",
        }
        for idx in range(count)
    ]


def _build_band_photo_entries(
    store_id: str,
    band_pid: str,
    local_paths: list[str],
    remote_urls: list[str],
) -> list[dict[str, Any]]:
    enc_store = quote(store_id, safe="")
    enc_pid = quote(band_pid, safe="")
    total_slots = max(len(local_paths), len(remote_urls))
    return [
        {
            "index": idx,
            "thumb_url": f"/api/stores/{enc_store}/media/band/{enc_pid}/{idx}?size=thumb",
            "orig_url": f"/api/stores/{enc_store}/media/band/{enc_pid}/{idx}?size=orig",
        }
        for idx in range(total_slots)
    ]


_BAND_IMAGE_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"})


_BAND_DIR_SCAN_LOCK = threading.Lock()
_BAND_DIR_SCAN_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}
_BAND_DIR_SCAN_TTL_SEC = 30.0


def _scan_band_backup_dir(parent_str: str) -> tuple[str, ...]:
    """Return sorted valid image file paths in ``parent_str`` using a 30s TTL scandir cache."""
    now = time.monotonic()
    with _BAND_DIR_SCAN_LOCK:
        hit = _BAND_DIR_SCAN_CACHE.get(parent_str)
        if hit is not None and hit[0] > now:
            return hit[1]
    found: list[tuple[int, str, str]] = []
    try:
        with os.scandir(parent_str) as it:
            for entry in it:
                name = entry.name
                _, ext = os.path.splitext(name)
                if ext.lower() not in _BAND_IMAGE_EXTS:
                    continue
                try:
                    if not entry.is_file():
                        continue
                    if entry.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                found.append((0 if name.startswith("00_") else 1, name.lower(), entry.path))
    except OSError:
        found = []
    found.sort(key=lambda item: (item[0], item[1]))
    result = tuple(item[2] for item in found)
    with _BAND_DIR_SCAN_LOCK:
        if len(_BAND_DIR_SCAN_CACHE) > 2048:
            _BAND_DIR_SCAN_CACHE.clear()
        _BAND_DIR_SCAN_CACHE[parent_str] = (now + _BAND_DIR_SCAN_TTL_SEC, result)
    return result


def _expand_band_backup_siblings(raw_path: str) -> list[str]:
    """If ``raw_path`` is inside a ``band_backup/<date>/<pid>/`` folder, list all sibling photos."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return []
    norm = cleaned.replace("\\", "/")
    if "/band_backup/" not in norm.lower():
        return [cleaned]
    parent_str = os.path.dirname(cleaned)
    if not parent_str:
        return [cleaned]
    siblings = _scan_band_backup_dir(parent_str)
    if siblings:
        cleaned_norm = os.path.normcase(os.path.normpath(cleaned))
        ordered: list[str] = []
        for s in siblings:
            if os.path.normcase(os.path.normpath(s)) == cleaned_norm:
                ordered.insert(0, s)
            else:
                ordered.append(s)
        return ordered
    return [cleaned]


def _split_band_paths(thumbnail_path: str, photo_urls_json: Any) -> tuple[list[str], list[str]]:
    from nnos.intelligence.band_market_parser import is_non_product_band_image_url

    local_paths: list[str] = []
    remote_urls: list[str] = []
    seen_local: set[str] = set()
    seen_remote: set[str] = set()
    scanned_parents: set[str] = set()

    def _add(raw: str) -> None:
        val = str(raw or "").strip()
        if not val:
            return
        lower = val.lower()
        if lower.startswith("http://") or lower.startswith("https://"):
            if is_non_product_band_image_url(val):
                return
            if val not in seen_remote:
                seen_remote.add(val)
                remote_urls.append(val)
        else:
            parent_key = os.path.normcase(os.path.dirname(val))
            if parent_key and parent_key in scanned_parents:
                if val not in seen_local:
                    seen_local.add(val)
                    local_paths.append(val)
                return
            if parent_key and "/band_backup/" in val.replace("\\", "/").lower():
                scanned_parents.add(parent_key)
            for expanded in _expand_band_backup_siblings(val):
                if expanded not in seen_local:
                    seen_local.add(expanded)
                    local_paths.append(expanded)

    _add(thumbnail_path)
    for item in _parse_photo_json(photo_urls_json):
        _add(item)
    return local_paths, remote_urls


def list_sku_media_files(db: Any, sku_id: str) -> list[str]:
    """Return ordered local file paths for a SKU's photos (primary first)."""
    with db.read_connection() as conn:
        media_map = _load_sku_media_map(conn, [sku_id])
    return media_map.get(sku_id, [])


def list_sku_media_candidates(db: Any, sku_id: str) -> list[list[str]]:
    """Return ordered per-slot [studio_path, original_path] candidates for cross-PC resolution."""
    with db.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT studio_path, original_path
            FROM sku_media
            WHERE sku_id = ?
            ORDER BY is_primary DESC, sort_order ASC, created_at ASC;
            """,
            (sku_id,),
        ).fetchall()
    slots: list[list[str]] = []
    for row in rows:
        studio = str(row["studio_path"] or "").strip()
        orig = str(row["original_path"] or "").strip()
        cands: list[str] = []
        if studio:
            cands.append(studio)
        if orig and orig not in cands:
            cands.append(orig)
        if cands:
            slots.append(cands)
    return slots


def list_band_remote_urls(db: Any, band_pid: str) -> list[str]:
    """Return ordered remote HTTP(S) image URLs recorded for a Band post."""
    with db.read_connection() as conn:
        row = conn.execute(
            """
            SELECT thumbnail_path, photo_urls_json
            FROM band_ledger_posts
            WHERE band_pid = ?
            LIMIT 1;
            """,
            (band_pid,),
        ).fetchone()
    if row is None:
        return []
    _, remote_urls = _split_band_paths(
        str(row["thumbnail_path"] or ""),
        row["photo_urls_json"],
    )
    return remote_urls



def list_sku_band_remote_urls(db: Any, sku_id: str) -> list[str]:
    """Return remote Band CDN image URLs linked to a SKU (for Hub fallback when Main PC is off)."""
    sid = str(sku_id or "").strip()
    if not sid:
        return []
    with db.read_connection() as conn:
        try:
            rows = conn.execute(
                """
                SELECT bp.thumbnail_path, bp.photo_urls_json
                FROM cross_channel_links AS ccl
                JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid
                WHERE ccl.sku_id = ?
                  AND UPPER(ccl.channel_code) = 'BAND'
                ORDER BY bp.updated_at DESC
                LIMIT 3;
                """,
                (sid,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if not rows:
            try:
                rows = conn.execute(
                    """
                    SELECT bp.thumbnail_path, bp.photo_urls_json
                    FROM skus AS s
                    JOIN band_ledger_posts AS bp
                      ON LOWER(TRIM(bp.title)) = LOWER(TRIM(s.title))
                    WHERE s.sku_id = ?
                    ORDER BY bp.updated_at DESC
                    LIMIT 3;
                    """,
                    (sid,),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
    urls: list[str] = []
    for row in rows:
        _, remote_u = _split_band_paths(
            str(row["thumbnail_path"] or ""),
            row["photo_urls_json"],
        )
        for u in remote_u:
            if u not in urls:
                urls.append(u)
    return urls


def list_sku_bunjang_remote_urls(db: Any, sku_id: str) -> list[str]:
    """Return remote Bunjang CDN image URLs recorded in channel_listings for a SKU."""
    sid = str(sku_id or "").strip()
    if not sid:
        return []
    with db.read_connection() as conn:
        try:
            rows = conn.execute(
                """
                SELECT channel_payload_json
                FROM channel_listings
                WHERE sku_id = ?
                  AND LOWER(channel_code) = 'bunjang'
                ORDER BY updated_at DESC
                LIMIT 3;
                """,
                (sid,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    urls: list[str] = []
    for row in rows:
        raw_payload = row["channel_payload_json"]
        if not raw_payload:
            continue
        try:
            payload = json.loads(str(raw_payload))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        for list_key in ("image_urls", "bunjang_image_urls"):
            items = payload.get(list_key)
            if isinstance(items, (list, tuple)):
                for item in items:
                    u = str(item or "").strip()
                    if u.startswith(("http://", "https://")) and u not in urls:
                        urls.append(u)
        for single_key in ("bunjang_image_url", "image_url", "product_image"):
            u = str(payload.get(single_key) or "").strip()
            if u.startswith(("http://", "https://")) and u not in urls:
                urls.append(u)
    return urls


def list_band_media_files(db: Any, band_pid: str) -> list[str]:
    """Return ordered local file paths for a Band post (backup thumb + linked SKU fallback)."""
    with db.read_connection() as conn:
        row = conn.execute(
            """
            SELECT bp.thumbnail_path, bp.photo_urls_json, ccl.sku_id
            FROM band_ledger_posts AS bp
            LEFT JOIN cross_channel_links AS ccl
              ON ccl.remote_pid = bp.band_pid AND UPPER(ccl.channel_code) = 'BAND'
            WHERE bp.band_pid = ?
            LIMIT 1;
            """,
            (band_pid,),
        ).fetchone()
        if row is None:
            return []
        local_paths, _ = _split_band_paths(
            str(row["thumbnail_path"] or ""),
            row["photo_urls_json"],
        )
        sku_id = str(row["sku_id"] or "").strip()
        if sku_id:
            sku_files = _load_sku_media_map(conn, [sku_id]).get(sku_id, [])
            for path in sku_files:
                if path not in local_paths:
                    local_paths.append(path)
        return local_paths


def set_pickup_mark(
    db: Any,
    *,
    channel_code: str,
    item_key: str,
    picked_up: bool,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """Persist or toggle the mobile pickup completion mark in SQLite."""
    norm_channel = str(channel_code or "").strip().lower()
    if norm_channel not in _MARK_CHANNELS:
        raise ValueError(f"Unsupported channel_code: {channel_code!r}")
    norm_key = str(item_key or "").strip()
    if not norm_key:
        raise ValueError("item_key is required")
    ts = str(updated_at or kst_now().isoformat())
    flag = 1 if picked_up else 0

    with db.write_connection() as conn:
        _ensure_pickup_marks_schema(conn)
        conn.execute(
            """
            INSERT INTO mobile_pickup_marks (channel_code, item_key, picked_up, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_code, item_key) DO UPDATE SET
                picked_up = excluded.picked_up,
                updated_at = excluded.updated_at;
            """,
            (norm_channel, norm_key, flag, ts),
        )
    return {
        "channel_code": norm_channel,
        "item_key": norm_key,
        "picked_up": bool(flag),
        "updated_at": ts,
    }


def _sort_pickup_items_desc(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort unchecked items first, newest sold_at descending within each partition."""
    unpicked = [it for it in items if not it["picked_up"]]
    picked = [it for it in items if it["picked_up"]]
    unpicked.sort(key=lambda it: str(it.get("sold_at") or ""), reverse=True)
    picked.sort(key=lambda it: str(it.get("sold_at") or ""), reverse=True)
    return unpicked + picked


def _build_band_buyer_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        buyer = str(item.get("buyer_nickname") or "미확인 낙찰자").strip() or "미확인 낙찰자"
        grouped.setdefault(buyer, []).append(item)

    groups: list[dict[str, Any]] = []
    for buyer, group_items in grouped.items():
        ordered = _sort_pickup_items_desc(group_items)
        picked_cnt = sum(1 for it in ordered if it["picked_up"])
        rem_cnt = len(ordered) - picked_cnt
        subtotal = sum(int(it.get("sold_price_krw") or 0) for it in ordered)
        latest_sold = max((str(it.get("sold_at") or "") for it in ordered), default="")
        groups.append(
            {
                "buyer_nickname": buyer,
                "item_count": len(ordered),
                "picked_up_count": picked_cnt,
                "remaining_count": rem_cnt,
                "all_picked_up": rem_cnt == 0,
                "subtotal_krw": subtotal,
                "latest_sold_at": latest_sold,
                "items": ordered,
            }
        )

    pending_groups = [g for g in groups if not g["all_picked_up"]]
    done_groups = [g for g in groups if g["all_picked_up"]]
    pending_groups.sort(
        key=lambda g: (str(g["latest_sold_at"]), int(g["item_count"])),
        reverse=True,
    )
    done_groups.sort(
        key=lambda g: (str(g["latest_sold_at"]), int(g["item_count"])),
        reverse=True,
    )
    return pending_groups + done_groups


def list_sold_pickup_items(
    db: Any,
    *,
    store_id: str,
    channel: str = "band",
    period: str = "7d",
    target_date: str = "",
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Query sold items for mobile in-store pickup with photo URLs, buyer groups, and marks."""
    norm_channel = str(channel or "band").strip().lower()
    if norm_channel not in VALID_PICKUP_CHANNELS:
        raise ValueError(f"Unsupported channel: {channel!r}")
    now = captured_at or kst_now()
    norm_target_date = str(target_date or "").strip()
    if norm_target_date:
        try:
            norm_target_date = datetime.strptime(norm_target_date, "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise ValueError(f"Invalid target_date (expected YYYY-MM-DD): {target_date!r}") from exc
        start_date = norm_target_date
    else:
        start_date = resolve_period_start_date(period, now)

    with db.read_connection() as conn:
        if norm_channel == "all":
            band_items = _query_band_sold_items(
                conn, store_id, start_date, _load_pickup_marks(conn, "band")
            )
            bj_items = _query_bunjang_sold_items(
                conn, store_id, start_date, _load_pickup_marks(conn, "bunjang")
            )
            kr_items = _query_karrot_sold_items(
                conn, store_id, start_date, _load_pickup_marks(conn, "karrot")
            )
            items = band_items + bj_items + kr_items
            if norm_target_date:
                items = [
                    it for it in items if str(it.get("sold_at") or "")[:10] == norm_target_date
                ]
            ordered_items = _sort_pickup_items_desc(items)
            buyer_groups = _build_band_buyer_groups(
                [it for it in ordered_items if it.get("channel_code") == "band"]
            )
        elif norm_channel == "band":
            marks = _load_pickup_marks(conn, "band")
            items = _query_band_sold_items(conn, store_id, start_date, marks)
            if norm_target_date:
                items = [
                    it for it in items if str(it.get("sold_at") or "")[:10] == norm_target_date
                ]
            ordered_items = _sort_pickup_items_desc(items)
            buyer_groups = _build_band_buyer_groups(ordered_items)
        elif norm_channel == "karrot":
            marks = _load_pickup_marks(conn, "karrot")
            items = _query_karrot_sold_items(conn, store_id, start_date, marks)
            if norm_target_date:
                items = [
                    it for it in items if str(it.get("sold_at") or "")[:10] == norm_target_date
                ]
            ordered_items = _sort_pickup_items_desc(items)
            buyer_groups = []
        else:
            marks = _load_pickup_marks(conn, "bunjang")
            items = _query_bunjang_sold_items(conn, store_id, start_date, marks)
            if norm_target_date:
                items = [
                    it for it in items if str(it.get("sold_at") or "")[:10] == norm_target_date
                ]
            ordered_items = _sort_pickup_items_desc(items)
            buyer_groups = []
        cancels = _load_pickup_cancellations(
            conn, None if norm_channel == "all" else norm_channel
        )
        _annotate_cancellations(ordered_items, cancels)

    active_items = [it for it in ordered_items if not it.get("cancelled")]
    picked_up_count = sum(1 for it in active_items if it["picked_up"])
    total_count = len(active_items)
    total_revenue = sum(int(it.get("sold_price_krw") or 0) for it in active_items)

    return {
        "store_id": store_id,
        "channel": norm_channel,
        "period": str(period or "7d").strip().lower(),
        "start_date": start_date,
        "captured_at": now.isoformat(),
        "total_count": total_count,
        "picked_up_count": picked_up_count,
        "remaining_count": total_count - picked_up_count,
        "total_revenue_krw": total_revenue,
        "items": ordered_items,
        "buyer_groups": buyer_groups,
    }


def _query_band_sold_items(
    conn: sqlite3.Connection,
    store_id: str,
    start_date: str,
    marks: dict[str, tuple[bool, str]],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    linked_sku_ids: list[str] = []
    raw_band_rows: list[sqlite3.Row] = []

    try:
        raw_band_rows = list(
            conn.execute(
                """
                SELECT bp.band_pid,
                       bp.post_url,
                       bp.title,
                       bp.brand,
                       bp.size,
                       bp.sold_price_krw,
                       bp.list_price_krw,
                       bp.buyer_name,
                       bp.winning_comment,
                       bp.comments_summary,
                       bp.thumbnail_path,
                       bp.photo_urls_json,
                       COALESCE(
                           NULLIF(so.sold_at, ''),
                           NULLIF(bp.posted_at, ''),
                           bp.updated_at
                       ) AS sold_at,
                       ccl.sku_id AS linked_sku_id,
                       COALESCE(s.sku_code, '') AS sku_code,
                       COALESCE(s.title, '') AS sku_title,
                       COALESCE(s.brand, '') AS sku_brand,
                       COALESCE(s.size, '') AS sku_size
                FROM band_ledger_posts AS bp
                LEFT JOIN cross_channel_links AS ccl
                  ON ccl.remote_pid = bp.band_pid
                 AND UPPER(ccl.channel_code) = 'BAND'
                LEFT JOIN skus AS s
                  ON s.sku_id = ccl.sku_id
                LEFT JOIN (
                    SELECT sku_id, MAX(sold_at) AS sold_at
                    FROM sale_outcomes
                    WHERE LOWER(channel_code) = 'band'
                    GROUP BY sku_id
                ) AS so
                  ON so.sku_id = ccl.sku_id
                WHERE (UPPER(bp.post_status) = 'SOLD' OR (UPPER(bp.post_status) = 'CANCELLED' AND EXISTS (SELECT 1 FROM pickup_cancellations AS pc WHERE pc.item_key = bp.band_pid AND LOWER(pc.channel_code) = 'band')))
                  AND date(
                      substr(
                          COALESCE(
                              NULLIF(so.sold_at, ''),
                              NULLIF(bp.posted_at, ''),
                              bp.updated_at
                          ),
                          1,
                          10
                      )
                  ) >= date(?)
                  AND NOT EXISTS (
                      SELECT 1 FROM cross_channel_links AS c2
                      JOIN skus AS s2 ON s2.sku_id = c2.sku_id
                      WHERE c2.remote_pid = bp.band_pid
                        AND UPPER(c2.channel_code) = 'BAND'
                        AND LOWER(COALESCE(s2.sold_channel, '')) = 'bunjang'
                  )
                ORDER BY sold_at DESC;
                """,
                (start_date,),
            ).fetchall()
        )
    except sqlite3.OperationalError:
        raw_band_rows = []

    for row in raw_band_rows:
        sid = str(row["linked_sku_id"] or "").strip()
        if sid:
            linked_sku_ids.append(sid)

    # Also include Band sale_outcomes not already present in band_ledger_posts via links.
    extra_rows = list(
        conn.execute(
            """
            SELECT so.sku_id,
                   so.final_sold_price_krw,
                   so.sold_at,
                   so.notes,
                   COALESCE(s.sku_code, '') AS sku_code,
                   COALESCE(s.title, '') AS title,
                   COALESCE(s.brand, so.brand, '') AS brand,
                   COALESCE(s.size, so.size, 'Free') AS size,
                   COALESCE(s.sold_reference_url, '') AS post_url
            FROM sale_outcomes AS so
            JOIN skus AS s ON s.sku_id = so.sku_id
            WHERE UPPER(so.channel_code) = 'BAND'
              AND date(substr(so.sold_at, 1, 10)) >= date(?)
              AND NOT EXISTS (
                  SELECT 1
                  FROM cross_channel_links AS ccl
                  JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid
                  WHERE ccl.sku_id = so.sku_id
                    AND UPPER(ccl.channel_code) = 'BAND'
                    AND UPPER(bp.post_status) = 'SOLD'
              )
            ORDER BY so.sold_at DESC;
            """,
            (start_date,),
        ).fetchall()
    )
    for row in extra_rows:
        sid = str(row["sku_id"] or "").strip()
        if sid:
            linked_sku_ids.append(sid)

    # Title-based SKU fallback for unlinked Band posts missing local/remote thumbnails
    unlinked_titles = [
        str(row["title"] or "")
        for row in raw_band_rows
        if not str(row["linked_sku_id"] or "").strip()
    ]
    title_to_sku_id = _load_title_to_sku_id_map(conn, unlinked_titles)
    for sid_m in title_to_sku_id.values():
        linked_sku_ids.append(sid_m)

    unique_linked_skus = list(dict.fromkeys(linked_sku_ids))
    sku_media_map = _load_sku_media_map(conn, unique_linked_skus)
    bunjang_state_map: dict[str, tuple[str, bool]] = {}
    if unique_linked_skus:
        placeholders = ",".join("?" for _ in unique_linked_skus)
        try:
            bj_rows = conn.execute(
                f"""
                SELECT sku_id, remote_listing_id, listing_status
                FROM channel_listings
                WHERE sku_id IN ({placeholders})
                  AND LOWER(channel_code) = 'bunjang'
                ORDER BY updated_at DESC
                """,
                tuple(unique_linked_skus),
            ).fetchall()
            for b_row in bj_rows:
                b_sid = str(b_row["sku_id"] or "")
                if b_sid and b_sid not in bunjang_state_map:
                    b_status = str(b_row["listing_status"] or "").upper()
                    bunjang_state_map[b_sid] = (
                        str(b_row["remote_listing_id"] or ""),
                        b_status in {"HIDDEN", "DELETED", "ARCHIVED", "SOLD_HIDDEN", "DELISTED"},
                    )
        except sqlite3.OperationalError:
            pass

    for row in raw_band_rows:
        band_pid = str(row["band_pid"])
        sku_id = str(row["linked_sku_id"] or "").strip()
        if not sku_id:
            sku_id = _resolve_title_fallback_sku_id(str(row["title"] or ""), title_to_sku_id)
        sold_price = int(row["sold_price_krw"] or row["list_price_krw"] or 0)
        buyer_nickname = extract_winner_nickname(
            str(row["comments_summary"] or row["winning_comment"] or ""),
            sold_price if sold_price > 0 else None,
            str(row["buyer_name"] or ""),
        )
        sku_photos = sku_media_map.get(sku_id, []) if sku_id else []
        if sku_photos:
            photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        else:
            local_band_paths, remote_band_urls = _split_band_paths(
                str(row["thumbnail_path"] or ""),
                row["photo_urls_json"],
            )
            photos = _build_band_photo_entries(
                store_id,
                band_pid,
                local_band_paths,
                remote_band_urls,
            )

        picked_up, picked_up_at = marks.get(band_pid, (False, ""))
        bj_pid, is_hid = bunjang_state_map.get(sku_id, ("", False)) if sku_id else ("", False)
        items.append(
            {
                "item_key": band_pid,
                "channel_code": "band",
                "band_pid": band_pid,
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "bunjang_pid": bj_pid,
                "bunjang_hidden": is_hid,
                "link_verified": bool(sku_id),
                "title": str(row["title"] or row["sku_title"] or "상품명 미상"),
                "brand": str(row["brand"] or row["sku_brand"] or ""),
                "size": str(row["size"] or row["sku_size"] or "Free"),
                "sold_price_krw": sold_price,
                "sold_at": str(row["sold_at"] or ""),
                "buyer_nickname": buyer_nickname,
                "post_url": str(row["post_url"] or ""),
                "picked_up": picked_up,
                "picked_up_at": picked_up_at,
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    for row in extra_rows:
        sku_id = str(row["sku_id"] or "").strip()
        item_key = f"sku:{sku_id}"
        sold_price = int(row["final_sold_price_krw"] or 0)
        buyer_nickname = extract_winner_nickname(
            str(row["notes"] or ""),
            sold_price if sold_price > 0 else None,
            "",
        )
        sku_photos = sku_media_map.get(sku_id, [])
        photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        picked_up, picked_up_at = marks.get(item_key, (False, ""))
        items.append(
            {
                "item_key": item_key,
                "channel_code": "band",
                "band_pid": "",
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "title": str(row["title"] or "상품명 미상"),
                "brand": str(row["brand"] or ""),
                "size": str(row["size"] or "Free"),
                "sold_price_krw": sold_price,
                "sold_at": str(row["sold_at"] or ""),
                "buyer_nickname": buyer_nickname,
                "post_url": str(row["post_url"] or ""),
                "picked_up": picked_up,
                "picked_up_at": picked_up_at,
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    return items


def _query_bunjang_sold_items(
    conn: sqlite3.Connection,
    store_id: str,
    start_date: str,
    marks: dict[str, tuple[bool, str]],
) -> list[dict[str, Any]]:
    rows = list(
        conn.execute(
            """
            SELECT so.sku_id,
                   COALESCE(s.sku_code, '') AS sku_code,
                   COALESCE(s.title, '') AS title,
                   COALESCE(NULLIF(s.brand, ''), so.brand, '') AS brand,
                   COALESCE(NULLIF(s.size, ''), so.size, 'Free') AS size,
                   so.final_sold_price_krw AS sold_price_krw,
                   so.sold_at AS sold_at,
                   COALESCE(s.sold_reference_url, '') AS post_url
            FROM sale_outcomes AS so
            JOIN skus AS s ON s.sku_id = so.sku_id
            WHERE UPPER(so.channel_code) = 'BUNJANG'
              AND date(substr(so.sold_at, 1, 10)) >= date(?)
            UNION ALL
            SELECT s.sku_id,
                   COALESCE(s.sku_code, '') AS sku_code,
                   COALESCE(s.title, '') AS title,
                   COALESCE(s.brand, '') AS brand,
                   COALESCE(s.size, 'Free') AS size,
                   COALESCE(s.final_sold_price, s.base_list_price_krw, 0) AS sold_price_krw,
                   COALESCE(NULLIF(s.sold_at, ''), s.updated_at) AS sold_at,
                   COALESCE(s.sold_reference_url, '') AS post_url
            FROM skus AS s
            WHERE s.state = 'SOLD'
              AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'
              AND date(substr(COALESCE(NULLIF(s.sold_at, ''), s.updated_at), 1, 10)) >= date(?)
              AND NOT EXISTS (
                  SELECT 1 FROM sale_outcomes AS so2
                  WHERE so2.sku_id = s.sku_id
              )
            ORDER BY sold_at DESC;
            """,
            (start_date, start_date),
        ).fetchall()
    )

    sku_ids = list(dict.fromkeys(str(row["sku_id"] or "") for row in rows if row["sku_id"]))
    sku_media_map = _load_sku_media_map(conn, sku_ids)

    items: list[dict[str, Any]] = []
    for row in rows:
        sku_id = str(row["sku_id"] or "").strip()
        if not sku_id:
            continue
        sku_photos = sku_media_map.get(sku_id, [])
        photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        picked_up, picked_up_at = marks.get(sku_id, (False, ""))
        items.append(
            {
                "item_key": sku_id,
                "channel_code": "bunjang",
                "band_pid": "",
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "title": str(row["title"] or "상품명 미상"),
                "brand": str(row["brand"] or ""),
                "size": str(row["size"] or "Free"),
                "sold_price_krw": int(row["sold_price_krw"] or 0),
                "sold_at": str(row["sold_at"] or ""),
                "buyer_nickname": "",
                "post_url": str(row["post_url"] or ""),
                "picked_up": picked_up,
                "picked_up_at": picked_up_at,
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    # Also include historical_sale_records (collected 30d Bunjang orders not yet linked to a SKU)
    seen_sig = {
        (
            str(it.get("title") or "").strip(),
            str(it.get("sold_at") or "")[:10],
            int(it.get("sold_price_krw") or 0),
        )
        for it in items
    }
    try:
        hist_rows = list(
            conn.execute(
                """
                SELECT record_id,
                       COALESCE(title, '') AS title,
                       COALESCE(brand, '') AS brand,
                       COALESCE(size, 'Free') AS size,
                       COALESCE(sold_price_krw, 0) AS sold_price_krw,
                       COALESCE(sold_at, '') AS sold_at,
                       COALESCE(source_url, '') AS post_url
                FROM historical_sale_records
                WHERE UPPER(COALESCE(channel_code, '')) = 'BUNJANG'
                  AND date(substr(COALESCE(sold_at, ''), 1, 10)) >= date(?)
                ORDER BY sold_at DESC;
                """,
                (start_date,),
            ).fetchall()
        )
    except sqlite3.OperationalError:
        hist_rows = []
    for hrow in hist_rows:
        rec_id = str(hrow["record_id"] or "").strip()
        if not rec_id:
            continue
        title = str(hrow["title"] or "번개 판매상품").strip()
        sold_at = str(hrow["sold_at"] or "")
        price = int(hrow["sold_price_krw"] or 0)
        sig = (title, sold_at[:10], price)
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        item_key = f"hist:{rec_id}"
        picked_up, picked_up_at = marks.get(item_key, (False, ""))
        items.append(
            {
                "item_key": item_key,
                "channel_code": "bunjang",
                "band_pid": "",
                "sku_id": "",
                "sku_code": "",
                "title": title,
                "brand": str(hrow["brand"] or ""),
                "size": str(hrow["size"] or "Free"),
                "sold_price_krw": price,
                "sold_at": sold_at,
                "buyer_nickname": "",
                "post_url": str(hrow["post_url"] or ""),
                "picked_up": picked_up,
                "picked_up_at": picked_up_at,
                "thumbnail_url": "",
                "photo_count": 0,
                "photos": [],
            }
        )
    return items


def _query_karrot_sold_items(
    conn: sqlite3.Connection,
    store_id: str,
    start_date: str,
    marks: dict[str, tuple[bool, str]],
) -> list[dict[str, Any]]:
    try:
        rows = list(
            conn.execute(
                """
                SELECT so.sku_id,
                       COALESCE(s.sku_code, '') AS sku_code,
                       COALESCE(s.title, '') AS title,
                       COALESCE(NULLIF(s.brand, ''), so.brand, '') AS brand,
                       COALESCE(NULLIF(s.size, ''), so.size, 'Free') AS size,
                       so.final_sold_price_krw AS sold_price_krw,
                       so.sold_at AS sold_at,
                       COALESCE(s.sold_reference_url, '') AS post_url
                FROM sale_outcomes AS so
                JOIN skus AS s ON s.sku_id = so.sku_id
                WHERE UPPER(so.channel_code) = 'KARROT'
                  AND date(substr(so.sold_at, 1, 10)) >= date(?)
                UNION ALL
                SELECT s.sku_id,
                       COALESCE(s.sku_code, '') AS sku_code,
                       COALESCE(s.title, '') AS title,
                       COALESCE(s.brand, '') AS brand,
                       COALESCE(s.size, 'Free') AS size,
                       COALESCE(s.final_sold_price, s.base_list_price_krw, 0) AS sold_price_krw,
                       COALESCE(NULLIF(s.sold_at, ''), s.updated_at) AS sold_at,
                       COALESCE(s.sold_reference_url, '') AS post_url
                FROM skus AS s
                WHERE s.state IN ('SOLD', 'LIQUIDATED')
                  AND LOWER(COALESCE(s.sold_channel, '')) = 'karrot'
                  AND date(substr(COALESCE(NULLIF(s.sold_at, ''), s.updated_at), 1, 10)) >= date(?)
                  AND NOT EXISTS (
                      SELECT 1 FROM sale_outcomes AS so2
                      WHERE so2.sku_id = s.sku_id
                  )
                ORDER BY sold_at DESC;
                """,
                (start_date, start_date),
            ).fetchall()
        )
    except sqlite3.OperationalError:
        rows = []

    sku_ids = list(dict.fromkeys(str(row["sku_id"] or "") for row in rows if row["sku_id"]))
    sku_media_map = _load_sku_media_map(conn, sku_ids)
    items: list[dict[str, Any]] = []
    for row in rows:
        sku_id = str(row["sku_id"] or "").strip()
        if not sku_id:
            continue
        sku_photos = sku_media_map.get(sku_id, [])
        photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        picked_up, picked_up_at = marks.get(sku_id, (False, ""))
        items.append(
            {
                "item_key": sku_id,
                "channel_code": "karrot",
                "band_pid": "",
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "title": str(row["title"] or "당근 판매상품"),
                "brand": str(row["brand"] or ""),
                "size": str(row["size"] or "Free"),
                "sold_price_krw": int(row["sold_price_krw"] or 0),
                "sold_at": str(row["sold_at"] or ""),
                "buyer_nickname": "당근 직거래",
                "post_url": str(row["post_url"] or ""),
                "picked_up": picked_up,
                "picked_up_at": picked_up_at,
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )
    return items


__all__ = [
    "VALID_PICKUP_CHANNELS",
    "VALID_PICKUP_PERIODS",
    "list_band_media_files",
    "list_band_remote_urls",
    "list_sku_media_candidates",
    "list_sku_media_files",
    "list_sold_pickup_items",
    "record_pickup_cancellation_on_conn",
    "resolve_period_start_date",
    "set_pickup_mark",
]


def _ensure_consolidated_marks_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS consolidated_pickup_marks (
            source_store TEXT NOT NULL,
            item_key TEXT NOT NULL,
            picked_up INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (source_store, item_key)
        );
        """
    )


def read_consolidated_marks(
    db: Any,
    *,
    source_store: str = "ninety_nine",
) -> dict[str, bool]:
    """Read 2nd-stage consolidated pickup completion marks for a source store."""
    src = str(source_store or "ninety_nine").strip().lower()
    with db.write_connection() as conn:
        _ensure_consolidated_marks_table(conn)
        rows = conn.execute(
            """
            SELECT item_key, picked_up
            FROM consolidated_pickup_marks
            WHERE source_store = ?;
            """,
            (src,),
        ).fetchall()
    return {str(r["item_key"]): bool(r["picked_up"]) for r in rows}


def set_consolidated_mark(
    db: Any,
    *,
    source_store: str,
    item_key: str,
    picked_up: bool,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """Persist 2nd-stage consolidated pickup completion mark."""
    src = str(source_store or "").strip().lower()
    if not src:
        raise ValueError("source_store is required")
    norm_key = str(item_key or "").strip()
    if not norm_key:
        raise ValueError("item_key is required")
    ts = updated_at or kst_now().isoformat(timespec="seconds")
    val = 1 if picked_up else 0
    with db.write_connection() as conn:
        _ensure_consolidated_marks_table(conn)
        conn.execute(
            """
            INSERT INTO consolidated_pickup_marks (source_store, item_key, picked_up, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source_store, item_key) DO UPDATE SET
                picked_up = excluded.picked_up,
                updated_at = excluded.updated_at;
            """,
            (src, norm_key, val, ts),
        )
    return {
        "ok": True,
        "source_store": src,
        "item_key": norm_key,
        "picked_up": bool(val),
        "updated_at": ts,
    }


def is_band_item_picked_up(db: Any, *, item_key: str) -> bool:
    """Return True if the given band item_key is marked picked_up=1 in mobile_pickup_marks."""
    norm_key = str(item_key or "").strip()
    if not norm_key:
        return False
    try:
        with db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT picked_up
                FROM mobile_pickup_marks
                WHERE channel_code = 'band' AND item_key = ?
                LIMIT 1;
                """,
                (norm_key,),
            ).fetchone()
            return bool(row and row["picked_up"])
    except sqlite3.OperationalError:
        return False
