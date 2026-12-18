"""Standalone 1st-class Naver Band ledger repository and cross-channel links."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from nnos.domain.entities import KST, generate_id, kst_now, kst_now_iso
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.domain.metadata_repair import infer_sku_metadata
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository

_BAND_POST_URL_RE = re.compile(r"/band/(\d+)/post/(\d+)")
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


def normalize_band_url(post_url: object) -> str:
    return str(post_url or "").strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")


def extract_band_pid(post_url: object, post_uid: object = "") -> str:
    """Derive a stable, unique Band PID from post URL (or fallback post_uid)."""
    normalized = normalize_band_url(post_url)
    match = _BAND_POST_URL_RE.search(normalized)
    if match:
        return f"{match.group(1)}_{match.group(2)}"
    tail = normalized.rsplit("/", 1)[-1].strip()
    if tail.isdigit():
        return tail
    uid = str(post_uid or "").strip()
    if uid:
        return uid[:64]
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"band_{digest}"


def format_short_band_pid(band_pid: object) -> str:
    """Format a readable short post ID (e.g. '72376285_10461234' -> '10461234')."""
    raw = str(band_pid or "").strip()
    if "_" in raw:
        prefix, tail = raw.rsplit("_", 1)
        if prefix.isdigit() and tail.isdigit():
            return tail
    return raw


def extract_band_post_title(body_text: object) -> str:
    for line in str(body_text or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:160]
    return ""


_BAND_NOTICE_RE = re.compile(
    r"업뎃|업데이트|좋은\s*아침|마감|공지|휴무|안녕하세요|안내|감사|고맙|택배|발송|배송|입금|정산|잠시뒤|잠시\s*후",
    re.IGNORECASE,
)
_BAND_PRODUCT_SIZE_RE = re.compile(
    r"(?:\b(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|FREE)\b|"
    r"(?:44|55|66|77|88|90|95|100|105|110)(?:\s*[-~]\s*(?:44|55|66|77|88|90|95|100|105|110))?"
    r"\s*(?:사이즈|가능|정도|까지)?|사이즈\s*[:：]?\s*(?:Free|프리|\d{2,3}|[XSML]))",
    re.IGNORECASE,
)
_BAND_PRODUCT_PRICE_RE = re.compile(
    r"(?:\d{1,3}(?:[,.]\d{3})+\s*(?:원)?|\d{4,6}\s*원|\d{4,6}\s*원대)"
)
_BAND_PRODUCT_BRAND_RE = re.compile(r"(?<![A-Za-z])[A-Z][A-Z0-9&'-]{1,}(?![A-Za-z])")


def is_band_notice(
    *,
    title: object = "",
    body_text: object = "",
    list_price_krw: object = 0,
    brand: object = "",
) -> bool:
    """Identify clear no-price notices without treating short manual listings as notices."""
    try:
        price = int(list_price_krw or 0)
    except (TypeError, ValueError):
        price = 0
    if price > 0:
        return False
    text = " ".join((str(title or ""), str(body_text or ""))).strip()
    if not text or not _BAND_NOTICE_RE.search(text):
        return False
    if (
        _BAND_PRODUCT_SIZE_RE.search(text)
        or _BAND_PRODUCT_PRICE_RE.search(text)
        or _BAND_PRODUCT_BRAND_RE.search(text)
    ):
        return False
    clean_brand = str(brand or "").strip().upper()
    return clean_brand in {"", "기타", "UNKNOWN", "UNBRANDED", "NONE"}


def _extract_post_buyer_name(
    comments_summary: object,
    winning_comment: object,
    *,
    account_id: object = "",
) -> str:
    """Extract a commenter nickname while ignoring known operator-account comments."""
    from nnos.ledger.mobile_band_repo import extract_last_commenter_nickname

    raw = str(comments_summary or "").strip() or str(winning_comment or "").strip()
    if not raw:
        return ""
    account = str(account_id or "").strip().casefold()
    operator_tokens = ("다미네계정", "운영자", "관리자", "밴드지기")
    for part in re.split(r"[\r\n]+", raw):
        candidate_text = part.strip()
        if not candidate_text:
            continue
        candidate = extract_last_commenter_nickname(candidate_text, explicit_buyer="")
        normalized = str(candidate or "").strip().casefold()
        if not normalized:
            continue
        if normalized == account or any(token in normalized for token in operator_tokens):
            continue
        if account and account in candidate_text.casefold():
            continue
        return str(candidate).strip()
    candidate = extract_last_commenter_nickname(raw, explicit_buyer="")
    normalized = str(candidate or "").strip().casefold()
    if normalized and not any(token in normalized for token in operator_tokens):
        return str(candidate).strip()
    return ""


@dataclass(frozen=True, slots=True)
class BandLedgerPost:
    """One standalone 1st-class Naver Band ledger record with its own PID and metadata."""

    band_pid: str
    post_uid: str
    post_url: str
    band_id: str = ""
    account_id: str = "default"
    title: str = ""
    body_text: str = ""
    brand: str = ""
    category: str = "기타"
    gender_target: str = "UNISEX"
    size: str = "Free"
    garment_season: str = "SPRING_FALL"
    market_tier: str = "MAINSTREAM"
    list_price_krw: int = 0
    sold_price_krw: int | None = None
    post_status: str = "ACTIVE"
    comment_count: int = 0
    winning_comment: str = ""
    buyer_name: str = ""
    comments_summary: str = ""
    thumbnail_path: str = ""
    photo_urls: tuple[str, ...] = ()
    posted_at: str = ""
    last_synced_at: str = ""
    updated_at: str = ""
    # Joined cross-channel link projection (populated on read)
    linked_sku_id: str = ""
    linked_sku_title: str = ""
    linked_sku_thumbnail: str = ""
    linked_sku_sold_channel: str = ""
    linked_bunjang_pid: str = ""
    link_status: str = ""
    link_confidence: float = 0.0
    link_rationale: str = ""


@dataclass(frozen=True, slots=True)
class CrossChannelLink:
    """One verified 1:1 link between an OS SKU and a channel-native PID."""

    link_id: str
    sku_id: str
    channel_code: str
    remote_pid: str
    account_id: str = "default"
    remote_url: str = ""
    match_status: str = "AUTO_HIGH"
    confidence: float = 0.0
    match_rationale: str = ""
    verified_at: str = ""


_LIST_POSTS_SQL_PREFIX = """
WITH primary_media AS (
    SELECT sku_id,
           COALESCE(studio_path, original_path) AS thumbnail_path,
           ROW_NUMBER() OVER (
               PARTITION BY sku_id
               ORDER BY is_primary DESC, sort_order ASC, media_id
           ) AS rn
    FROM sku_media
    WHERE storage_tier != 'PURGED_VECTOR_KEPT'
), bunjang_pid AS (
    SELECT sku_id, remote_listing_id,
           ROW_NUMBER() OVER (
               PARTITION BY sku_id
               ORDER BY CASE listing_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                        updated_at DESC
           ) AS rn
    FROM channel_listings
    WHERE channel_code = 'bunjang'
      AND COALESCE(remote_listing_id, '') != ''
)
SELECT p.*,
       COALESCE(cl.sku_id, '') AS linked_sku_id,
       COALESCE(s.title, '') AS linked_sku_title,
       LOWER(COALESCE(s.sold_channel, '')) AS linked_sku_sold_channel,
       COALESCE(pm.thumbnail_path, '') AS linked_sku_thumbnail,
       COALESCE(bp.remote_listing_id, '') AS linked_bunjang_pid,
       COALESCE(cl.match_status, '') AS link_status,
       COALESCE(cl.confidence, 0.0) AS link_confidence,
       COALESCE(cl.match_rationale, '') AS link_rationale
FROM band_ledger_posts AS p
LEFT JOIN cross_channel_links AS cl
  ON cl.channel_code = 'band'
 AND cl.remote_pid = p.band_pid
 AND cl.match_status != 'UNLINKED'
LEFT JOIN skus AS s ON s.sku_id = cl.sku_id
LEFT JOIN primary_media AS pm ON pm.sku_id = cl.sku_id AND pm.rn = 1
LEFT JOIN bunjang_pid AS bp ON bp.sku_id = cl.sku_id AND bp.rn = 1
"""


def _row_to_post(row: Any) -> BandLedgerPost:
    try:
        raw_photos = json.loads(str(row["photo_urls_json"] or "[]"))
        photos = tuple(str(u) for u in raw_photos if isinstance(u, str) and u)
    except (TypeError, ValueError):
        photos = ()
    return BandLedgerPost(
        band_pid=str(row["band_pid"]),
        post_uid=str(row["post_uid"] or ""),
        post_url=str(row["post_url"] or ""),
        band_id=str(row["band_id"] or ""),
        account_id=str(row["account_id"] or "default"),
        title=str(row["title"] or ""),
        body_text=str(row["body_text"] or ""),
        brand=str(row["brand"] or ""),
        category=str(row["category"] or "기타"),
        gender_target=str(row["gender_target"] or "UNISEX"),
        size=str(row["size"] or "Free"),
        garment_season=str(row["garment_season"] or "SPRING_FALL"),
        market_tier=str(row["market_tier"] or "MAINSTREAM"),
        list_price_krw=int(row["list_price_krw"] or 0),
        sold_price_krw=(
            int(row["sold_price_krw"])
            if row["sold_price_krw"] is not None
            else None
        ),
        post_status=str(row["post_status"] or "ACTIVE"),
        comment_count=int(row["comment_count"] or 0),
        winning_comment=str(row["winning_comment"] or ""),
        buyer_name=str(row["buyer_name"] or ""),
        comments_summary=str(row["comments_summary"] or ""),
        thumbnail_path=str(row["thumbnail_path"] or ""),
        photo_urls=photos,
        posted_at=str(row["posted_at"] or ""),
        last_synced_at=str(row["last_synced_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        linked_sku_id=str(row["linked_sku_id"] or ""),
        linked_sku_title=str(row["linked_sku_title"] or ""),
        linked_sku_sold_channel=str(row["linked_sku_sold_channel"] or ""),
        linked_sku_thumbnail=str(row["linked_sku_thumbnail"] or ""),
        linked_bunjang_pid=str(row["linked_bunjang_pid"] or ""),
        link_status=str(row["link_status"] or ""),
        link_confidence=float(row["link_confidence"] or 0.0),
        link_rationale=str(row["link_rationale"] or ""),
    )


class BandLedgerRepository:
    """Manage standalone ``band_ledger_posts`` and ``cross_channel_links``."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._db = db

    def upsert_posts(self, posts: Sequence[BandLedgerPost]) -> int:
        """Atomically upsert standalone Band posts, preserving confirmed SOLD records."""
        if not posts:
            return 0
        now_iso = kst_now_iso()
        upserted = 0
        with self._db.write_transaction() as conn:
            for post in posts:
                url = normalize_band_url(post.post_url)
                if not url:
                    continue
                band_pid = post.band_pid or extract_band_pid(url, post.post_uid)
                existing = conn.execute(
                    "SELECT post_status, sold_price_krw, winning_comment, "
                    "buyer_name, comments_summary, comment_count "
                    "FROM band_ledger_posts "
                    "WHERE band_pid = ? OR post_url = ? LIMIT 1;",
                    (band_pid, url),
                ).fetchone()
                status = post.post_status
                sold_price = post.sold_price_krw
                buyer_name = post.buyer_name
                if is_band_notice(
                    title=post.title,
                    body_text=post.body_text,
                    list_price_krw=post.list_price_krw,
                    brand=post.brand,
                ) and status not in {"SOLD", "DELETED", "ENDED"}:
                    status = "NOTICE"
                if existing is not None and str(existing["post_status"]) == "DISMISSED":
                    if post.comment_count <= int(existing["comment_count"] or 0):
                        status = "DISMISSED"
                if existing is not None and str(existing["post_status"]) == "SOLD":
                    existing_comment = str(existing["winning_comment"] or "")
                    existing_buyer = str(existing["buyer_name"] or "").strip()
                    has_confirmed_sku = bool(
                        conn.execute(
                            "SELECT 1 FROM skus WHERE state = 'SOLD' "
                            "AND (sold_reference_url = ? OR sold_reference_url = ?) LIMIT 1;",
                            (url, post.post_url),
                        ).fetchone()
                    )
                    # Self-heal premature pre-21:00 BIDDING rows that were previously
                    # misclassified as SOLD without a @mention or explicit OS SOLD confirmation.
                    is_premature_unconfirmed = (
                        status == "BIDDING"
                        and "@" not in existing_comment
                        and not existing_buyer
                        and not has_confirmed_sku
                    )
                    if not is_premature_unconfirmed:
                        status = "SOLD"
                        if sold_price is None and existing["sold_price_krw"] is not None:
                            sold_price = int(existing["sold_price_krw"])
                if (
                    status in {"BIDDING", "SOLD", "BID_CANDIDATE"}
                    and post.comment_count >= 1
                    and not str(buyer_name or "").strip()
                ):
                    buyer_name = _extract_post_buyer_name(
                        post.comments_summary or str(existing["comments_summary"] or "")
                        if existing is not None
                        else post.comments_summary,
                        post.winning_comment
                        or (str(existing["winning_comment"] or "") if existing else ""),
                        account_id=post.account_id,
                    )
                conn.execute(
                    """
                    INSERT INTO band_ledger_posts (
                        band_pid, post_uid, post_url, band_id, account_id,
                        title, body_text, brand, category, gender_target, size,
                        garment_season, market_tier, list_price_krw, sold_price_krw,
                        post_status, comment_count, winning_comment, buyer_name,
                        comments_summary, thumbnail_path, photo_urls_json,
                        posted_at, last_synced_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?
                    )
                    ON CONFLICT(band_pid) DO UPDATE SET
                        post_uid = CASE WHEN excluded.post_uid != '' THEN excluded.post_uid
                                        ELSE band_ledger_posts.post_uid END,
                        post_url = excluded.post_url,
                        band_id = CASE WHEN excluded.band_id != '' THEN excluded.band_id
                                       ELSE band_ledger_posts.band_id END,
                        account_id = excluded.account_id,
                        title = CASE WHEN excluded.title != '' THEN excluded.title
                                     ELSE band_ledger_posts.title END,
                        body_text = CASE WHEN excluded.body_text != '' THEN excluded.body_text
                                         ELSE band_ledger_posts.body_text END,
                        brand = excluded.brand,
                        category = excluded.category,
                        gender_target = excluded.gender_target,
                        size = excluded.size,
                        garment_season = excluded.garment_season,
                        market_tier = excluded.market_tier,
                        list_price_krw = CASE WHEN excluded.list_price_krw > 0
                                              THEN excluded.list_price_krw
                                              ELSE band_ledger_posts.list_price_krw END,
                        sold_price_krw = COALESCE(
                            excluded.sold_price_krw, band_ledger_posts.sold_price_krw
                        ),
                        post_status = excluded.post_status,
                        comment_count = MAX(
                            excluded.comment_count, band_ledger_posts.comment_count
                        ),
                        winning_comment = CASE WHEN excluded.winning_comment != ''
                                               THEN excluded.winning_comment
                                               ELSE band_ledger_posts.winning_comment END,
                        buyer_name = CASE WHEN excluded.buyer_name != ''
                                          THEN excluded.buyer_name
                                          ELSE band_ledger_posts.buyer_name END,
                        comments_summary = CASE WHEN excluded.comments_summary != ''
                                                THEN excluded.comments_summary
                                                ELSE band_ledger_posts.comments_summary END,
                        thumbnail_path = CASE WHEN excluded.thumbnail_path != ''
                                              THEN excluded.thumbnail_path
                                              ELSE band_ledger_posts.thumbnail_path END,
                        photo_urls_json = CASE WHEN excluded.photo_urls_json != '[]'
                                               THEN excluded.photo_urls_json
                                               ELSE band_ledger_posts.photo_urls_json END,
                        posted_at = CASE WHEN excluded.posted_at != '' THEN excluded.posted_at
                                         ELSE band_ledger_posts.posted_at END,
                        last_synced_at = excluded.last_synced_at,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        band_pid,
                        post.post_uid,
                        url,
                        post.band_id,
                        post.account_id or "default",
                        post.title,
                        post.body_text,
                        post.brand,
                        post.category,
                        post.gender_target,
                        post.size,
                        post.garment_season,
                        post.market_tier,
                        max(0, int(post.list_price_krw or 0)),
                        int(sold_price) if sold_price is not None else None,
                        status,
                        max(0, int(post.comment_count or 0)),
                        post.winning_comment,
                        buyer_name,
                        post.comments_summary,
                        post.thumbnail_path,
                        json.dumps(list(post.photo_urls), ensure_ascii=False),
                        post.posted_at,
                        post.last_synced_at or now_iso,
                        now_iso,
                    ),
                )
                upserted += 1
        return upserted

    def mark_missing_posts_deleted(
        self,
        *,
        active_band_pids: set[str],
        days: int = 30,
        scanned_accounts: set[str] | None = None,
    ) -> list[str]:
        """Mark ACTIVE/BIDDING/BID_CANDIDATE posts missing from a full scan as DELETED."""
        accounts = {str(a).strip() for a in (scanned_accounts or set()) if str(a).strip()}
        if not accounts or not active_band_pids:
            return []
        cutoff = (kst_now() - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
        now_iso = kst_now_iso()
        acct_placeholders = ",".join("?" for _ in accounts)
        pid_placeholders = ",".join("?" for _ in active_band_pids)
        with self._db.write_transaction() as conn:
            missing_rows = conn.execute(
                f"""
                SELECT band_pid
                FROM band_ledger_posts
                WHERE account_id IN ({acct_placeholders})
                  AND UPPER(COALESCE(post_status, '')) IN ('ACTIVE', 'BIDDING', 'BID_CANDIDATE')
                  AND (COALESCE(posted_at, '') = '' OR posted_at >= ?)
                  AND band_pid NOT IN ({pid_placeholders});
                """,
                (*sorted(accounts), cutoff, *sorted(active_band_pids)),
            ).fetchall()
            deleted_pids = [str(r["band_pid"]) for r in missing_rows if str(r["band_pid"] or "")]
            if not deleted_pids:
                return []
            del_placeholders = ",".join("?" for _ in deleted_pids)
            conn.execute(
                f"""
                UPDATE band_ledger_posts
                SET post_status = 'DELETED',
                    updated_at = ?
                WHERE band_pid IN ({del_placeholders});
                """,
                (now_iso, *deleted_pids),
            )
            return deleted_pids

    def backfill_from_band_market_posts(self, *, days: int = 90) -> int:
        """Promote own posts from legacy ``band_market_posts`` into ``band_ledger_posts``."""
        from nnos.intelligence.band_market_learner import evaluate_band_sale_signal

        cutoff = (kst_now() - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT post_uid, post_url, band_id, account_id, body_text, brand, size,
                       gender_target, category, list_price_krw, comment_count,
                       comments_summary, is_sold, sold_price_krw, unsold_reason,
                       thumbnail_path, photo_urls_json, posted_at, scraped_at
                FROM band_market_posts
                WHERE is_own_post = 1
                  AND COALESCE(post_url, '') != ''
                  AND (posted_at = '' OR posted_at >= ?)
                ORDER BY posted_at DESC, scraped_at DESC;
                """,
                (cutoff,),
            ).fetchall()

        if not rows:
            return 0

        deduped: dict[str, BandLedgerPost] = {}
        for row in rows:
            url = normalize_band_url(row["post_url"])
            if not url:
                continue
            band_pid = extract_band_pid(url, row["post_uid"])
            if band_pid in deduped:
                continue
            body_text = str(row["body_text"] or "").strip()
            title = extract_band_post_title(body_text)
            list_price = max(0, int(row["list_price_krw"] or 0))
            inferred = infer_sku_metadata(
                title=title,
                description=body_text,
                current_brand=str(row["brand"] or ""),
                current_category=str(row["category"] or ""),
                current_gender=str(row["gender_target"] or "UNISEX"),
                current_size=str(row["size"] or "Free"),
                price_krw=list_price,
            )
            comment_count = max(0, int(row["comment_count"] or 0))
            comments_summary = str(row["comments_summary"] or "")
            posted_at = str(row["posted_at"] or "")
            signal = evaluate_band_sale_signal(
                comments_summary,
                comment_count=comment_count,
                list_price_krw=list_price,
                posted_at=posted_at,
            )
            explicit_confirmed = (
                str(row["unsold_reason"] or "") == "CONFIRMED_BAND_ONLY"
            )
            if is_band_notice(
                title=title,
                body_text=body_text,
                list_price_krw=list_price,
                brand=str(row["brand"] or ""),
            ):
                post_status = "NOTICE"
            elif explicit_confirmed or signal.status_label == "낙찰 확정":
                post_status = "SOLD"
            elif signal.status_label == "입찰중 (마감전)":
                post_status = "BIDDING"
            elif signal.status_label == "입찰 후보":
                post_status = "BID_CANDIDATE"
            elif bool(row["is_sold"]) and comment_count <= 0:
                post_status = "SOLD"
            else:
                post_status = "ACTIVE"
            sold_price = (
                int(row["sold_price_krw"])
                if row["sold_price_krw"] is not None
                else signal.sold_price_krw
            )
            try:
                raw_photos = json.loads(str(row["photo_urls_json"] or "[]"))
                photos = tuple(str(u) for u in raw_photos if isinstance(u, str) and u)
            except (TypeError, ValueError):
                photos = ()
            deduped[band_pid] = BandLedgerPost(
                band_pid=band_pid,
                post_uid=str(row["post_uid"] or ""),
                post_url=url,
                band_id=str(row["band_id"] or ""),
                account_id=str(row["account_id"] or "default") or "default",
                title=title,
                body_text=body_text,
                brand=inferred.brand,
                category=inferred.category,
                gender_target=inferred.gender_target.value,
                size=inferred.size,
                garment_season=inferred.garment_season,
                market_tier=inferred.market_tier,
                list_price_krw=list_price,
                sold_price_krw=sold_price,
                post_status=post_status,
                comment_count=comment_count,
                winning_comment=signal.winning_or_last_comment,
                comments_summary=comments_summary,
                thumbnail_path=str(row["thumbnail_path"] or ""),
                photo_urls=photos,
                posted_at=str(row["posted_at"] or ""),
                last_synced_at=str(row["scraped_at"] or ""),
            )
        return self.upsert_posts(list(deduped.values()))

    def reconcile_notice_posts(self) -> int:
        """Classify legacy no-price announcement/greeting rows as NOTICE."""
        now_iso = kst_now_iso()
        changed = 0
        with self._db.write_transaction() as conn:
            rows = conn.execute(
                "SELECT band_pid, title, body_text, list_price_krw, brand, post_status "
                "FROM band_ledger_posts;"
            ).fetchall()
            for row in rows:
                status = str(row["post_status"] or "").upper()
                notice = is_band_notice(
                    title=row["title"],
                    body_text=row["body_text"],
                    list_price_krw=row["list_price_krw"],
                    brand=row["brand"],
                )
                if not notice or status in {"SOLD", "DELETED", "ENDED", "DISMISSED"}:
                    continue
                if status != "NOTICE":
                    conn.execute(
                        "UPDATE band_ledger_posts SET post_status = 'NOTICE', updated_at = ? "
                        "WHERE band_pid = ?;",
                        (now_iso, str(row["band_pid"])),
                    )
                    changed += 1
        return changed

    def unlink_notice_auto_matches(self) -> int:
        """Prevent auto-matching/pickup of notice posts while preserving manual links."""
        now_iso = kst_now_iso()
        with self._db.write_transaction() as conn:
            rows = conn.execute(
                "SELECT band_pid FROM band_ledger_posts "
                "WHERE UPPER(COALESCE(post_status, '')) = 'NOTICE';"
            ).fetchall()
            pids = [str(row["band_pid"] or "") for row in rows if row["band_pid"]]
            if not pids:
                return 0
            placeholders = ",".join("?" for _ in pids)
            links = conn.execute(
                f"SELECT sku_id, remote_pid, account_id FROM cross_channel_links "
                f"WHERE LOWER(channel_code) = 'band' AND remote_pid IN ({placeholders}) "
                "AND UPPER(COALESCE(match_status, '')) NOT IN ('MANUAL', 'CONFIRMED', 'UNLINKED');",
                tuple(pids),
            ).fetchall()
            if not links:
                return 0
            for link in links:
                conn.execute(
                    "UPDATE cross_channel_links SET match_status = 'UNLINKED', confidence = 0, "
                    "match_rationale = '비상품 공지글 자동연결 제외', verified_at = ? "
                    "WHERE LOWER(channel_code) = 'band' AND remote_pid = ?;",
                    (now_iso, str(link["remote_pid"])),
                )
                conn.execute(
                    "UPDATE channel_listings SET listing_status = 'DELISTED', updated_at = ? "
                    "WHERE sku_id = ? AND LOWER(channel_code) = 'band' "
                    "AND account_id = ? AND listing_status IN ('ACTIVE', 'RESERVED') "
                    "AND (remote_listing_id = ? OR remote_url = (SELECT post_url "
                    "FROM band_ledger_posts WHERE band_pid = ?));",
                    (
                        now_iso,
                        str(link["sku_id"]),
                        str(link["account_id"] or "default"),
                        str(link["remote_pid"]),
                        str(link["remote_pid"]),
                    ),
                )
            return len(links)

    def reconcile_channel_listings(self) -> dict[str, int]:
        """Keep Band channel_listings aligned with post status and dedupe ACTIVE rows."""
        now_iso = kst_now_iso()
        with self._db.write_transaction() as conn:
            notice_listings = conn.execute(
                """
                UPDATE channel_listings AS listing
                SET listing_status = 'DELISTED', updated_at = ?
                WHERE LOWER(listing.channel_code) = 'band'
                  AND listing.listing_status IN ('ACTIVE', 'RESERVED')
                  AND EXISTS (
                      SELECT 1 FROM band_ledger_posts AS post
                      WHERE UPPER(COALESCE(post.post_status, '')) = 'NOTICE'
                        AND (listing.remote_listing_id = post.band_pid
                             OR RTRIM(COALESCE(listing.remote_url, ''), '/') =
                                RTRIM(COALESCE(post.post_url, ''), '/'))
                  );
                """,
                (now_iso,),
            ).rowcount
            terminal = conn.execute(
                """
                UPDATE channel_listings AS listing
                SET listing_status = CASE UPPER(post.post_status)
                        WHEN 'SOLD' THEN 'SOLD_HERE'
                        WHEN 'DELETED' THEN 'DELISTED'
                        WHEN 'ENDED' THEN 'DELISTED'
                        ELSE listing.listing_status
                    END,
                    updated_at = ?
                FROM cross_channel_links AS link
                JOIN band_ledger_posts AS post ON post.band_pid = link.remote_pid
                WHERE LOWER(listing.channel_code) = 'band'
                  AND LOWER(link.channel_code) = 'band'
                  AND link.match_status != 'UNLINKED'
                  AND listing.sku_id = link.sku_id
                  AND COALESCE(listing.account_id, 'default') = COALESCE(link.account_id, 'default')
                  AND (COALESCE(listing.remote_listing_id, '') = link.remote_pid
                       OR RTRIM(COALESCE(listing.remote_url, ''), '/') =
                          RTRIM(COALESCE(link.remote_url, post.post_url, ''), '/'))
                  AND UPPER(post.post_status) IN ('SOLD', 'DELETED', 'ENDED')
                  AND listing.listing_status != CASE UPPER(post.post_status)
                        WHEN 'SOLD' THEN 'SOLD_HERE' ELSE 'DELISTED' END;
                """,
                (now_iso,),
            ).rowcount
            duplicate_rows = conn.execute(
                """
                SELECT listing_id FROM (
                    SELECT listing_id,
                            ROW_NUMBER() OVER (
                               PARTITION BY sku_id, LOWER(channel_code),
                                            COALESCE(account_id, 'default')
                               ORDER BY COALESCE(updated_at, '') DESC,
                                        COALESCE(published_at, '') DESC,
                                        listing_id DESC
                           ) AS row_num
                    FROM channel_listings
                    WHERE LOWER(channel_code) = 'band' AND listing_status = 'ACTIVE'
                ) WHERE row_num > 1;
                """
            ).fetchall()
            listing_ids = [str(row["listing_id"]) for row in duplicate_rows]
            if listing_ids:
                placeholders = ",".join("?" for _ in listing_ids)
                conn.execute(
                    f"UPDATE channel_listings SET listing_status = 'DELISTED', updated_at = ? "
                    f"WHERE listing_id IN ({placeholders});",
                    (now_iso, *listing_ids),
                )
        return {
            "status_transitions": max(0, int(terminal or 0)),
            "notice_listings_delisted": max(0, int(notice_listings or 0)),
            "duplicates_delisted": len(listing_ids),
        }

    def repair_all_metadata(self, *, days: int = 90) -> int:
        """Re-run deterministic metadata repair on existing standalone Band posts."""
        posts = self.list_posts(days=days)
        if not posts:
            return 0
        now_iso = kst_now_iso()
        repaired = 0
        with self._db.write_transaction() as conn:
            for post in posts:
                inferred = infer_sku_metadata(
                    title=post.title,
                    description=post.body_text,
                    current_brand=post.brand,
                    current_category=post.category,
                    current_gender=post.gender_target,
                    current_size=post.size,
                    price_krw=int(post.sold_price_krw or post.list_price_krw or 0),
                )
                changed = (
                    inferred.brand != post.brand
                    or inferred.category != post.category
                    or inferred.gender_target.value != post.gender_target
                    or inferred.size != post.size
                    or inferred.garment_season != post.garment_season
                    or inferred.market_tier != post.market_tier
                )
                if not changed:
                    continue
                conn.execute(
                    """
                    UPDATE band_ledger_posts
                    SET brand = ?, category = ?, gender_target = ?, size = ?,
                        garment_season = ?, market_tier = ?, updated_at = ?
                    WHERE band_pid = ?;
                    """,
                    (
                        inferred.brand,
                        inferred.category,
                        inferred.gender_target.value,
                        inferred.size,
                        inferred.garment_season,
                        inferred.market_tier,
                        now_iso,
                        post.band_pid,
                    ),
                )
                repaired += 1
        return repaired

    def get_post(self, band_pid: str) -> BandLedgerPost | None:
        """Fetch one standalone Band post by band_pid with cross-channel projection."""
        pid = str(band_pid or "").strip()
        if not pid:
            return None
        with self._db.read_connection() as conn:
            row = conn.execute(
                _LIST_POSTS_SQL_PREFIX + " WHERE p.band_pid = ? LIMIT 1;",
                (pid,),
            ).fetchone()
        return _row_to_post(row) if row is not None else None

    def update_post_metadata(
        self,
        band_pid: str,
        *,
        title: str | None = None,
        brand: str | None = None,
        category: str | None = None,
        gender_target: str | None = None,
        size: str | None = None,
        garment_season: str | None = None,
        market_tier: str | None = None,
        list_price_krw: int | None = None,
        sold_price_krw: int | None = None,
        post_status: str | None = None,
        thumbnail_path: str | None = None,
    ) -> BandLedgerPost | None:
        """Persist user-edited or AI-reanalyzed metadata for one Band ledger post."""
        existing = self.get_post(band_pid)
        if existing is None:
            return None
        now_iso = kst_now_iso()
        new_title = existing.title if title is None else str(title).strip()
        new_brand = existing.brand if brand is None else str(brand).strip()
        new_cat = existing.category if category is None else str(category).strip() or "기타"
        new_gender = (
            existing.gender_target
            if gender_target is None
            else str(gender_target).strip().upper() or "UNISEX"
        )
        new_size = existing.size if size is None else str(size).strip() or "Free"
        new_season = (
            existing.garment_season
            if garment_season is None
            else str(garment_season).strip().upper() or existing.garment_season
        )
        new_tier = (
            existing.market_tier
            if market_tier is None
            else str(market_tier).strip().upper() or existing.market_tier
        )
        new_list_price = (
            existing.list_price_krw
            if list_price_krw is None
            else max(0, int(list_price_krw))
        )
        new_sold_price = (
            existing.sold_price_krw
            if sold_price_krw is None
            else (int(sold_price_krw) if int(sold_price_krw) > 0 else None)
        )
        new_status = (
            existing.post_status
            if post_status is None
            else str(post_status).strip().upper() or existing.post_status
        )
        new_thumb = (
            existing.thumbnail_path
            if thumbnail_path is None
            else str(thumbnail_path).strip()
        )
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE band_ledger_posts
                SET title = ?, brand = ?, category = ?, gender_target = ?, size = ?,
                    garment_season = ?, market_tier = ?,
                    list_price_krw = ?, sold_price_krw = ?, post_status = ?,
                    thumbnail_path = ?, updated_at = ?
                WHERE band_pid = ?;
                """,
                (
                    new_title,
                    new_brand,
                    new_cat,
                    new_gender,
                    new_size,
                    new_season,
                    new_tier,
                    new_list_price,
                    new_sold_price,
                    new_status,
                    new_thumb,
                    now_iso,
                    existing.band_pid,
                ),
            )
        return self.get_post(existing.band_pid)

    def list_posts(
        self,
        *,
        days: int = 30,
        now: datetime | None = None,
    ) -> list[BandLedgerPost]:
        """List standalone Band ledger posts joined with 1:1 cross-channel SKU & Bunjang PID."""
        captured = now or kst_now()
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=KST)
        cutoff = (captured - timedelta(days=max(1, int(days)))).date().isoformat()
        with self._db.read_connection() as conn:
            rows = conn.execute(
                _LIST_POSTS_SQL_PREFIX
                + """
                WHERE p.posted_at = '' OR substr(p.posted_at, 1, 10) >= ?
                ORDER BY p.posted_at DESC, p.band_pid DESC;
                """,
                (cutoff,),
            ).fetchall()
        return [_row_to_post(row) for row in rows]

    def upsert_cross_link(
        self,
        *,
        sku_id: str,
        channel_code: str,
        remote_pid: str,
        account_id: str = "default",
        remote_url: str = "",
        match_status: str = "AUTO_HIGH",
        confidence: float = 0.0,
        match_rationale: str = "",
    ) -> CrossChannelLink:
        """Persist a 1:1 cross-channel link (preserving MANUAL/CONFIRMED/UNLINKED over AUTO)."""
        now_iso = kst_now_iso()
        link_id = generate_id("xlnk")
        with self._db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT link_id, match_status FROM cross_channel_links "
                "WHERE channel_code = ? AND remote_pid = ?;",
                (channel_code, remote_pid),
            ).fetchone()
            if (
                existing is not None
                and str(existing["match_status"]) in {"CONFIRMED", "MANUAL", "UNLINKED"}
                and match_status == "AUTO_HIGH"
            ):
                link_id = str(existing["link_id"])
            else:
                conn.execute(
                    """
                    INSERT INTO cross_channel_links (
                        link_id, sku_id, channel_code, remote_pid, account_id,
                        remote_url, match_status, confidence, match_rationale, verified_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(channel_code, remote_pid) DO UPDATE SET
                        sku_id = excluded.sku_id,
                        account_id = excluded.account_id,
                        remote_url = CASE WHEN excluded.remote_url != '' THEN excluded.remote_url
                                          ELSE cross_channel_links.remote_url END,
                        match_status = excluded.match_status,
                        confidence = excluded.confidence,
                        match_rationale = excluded.match_rationale,
                        verified_at = excluded.verified_at;
                    """,
                    (
                        link_id,
                        sku_id,
                        channel_code,
                        remote_pid,
                        account_id or "default",
                        normalize_band_url(remote_url),
                        match_status,
                        float(confidence),
                        match_rationale,
                        now_iso,
                    ),
                )
        return CrossChannelLink(
            link_id=link_id,
            sku_id=sku_id,
            channel_code=channel_code,
            remote_pid=remote_pid,
            account_id=account_id or "default",
            remote_url=normalize_band_url(remote_url),
            match_status=match_status,
            confidence=float(confidence),
            match_rationale=match_rationale,
            verified_at=now_iso,
        )

    @staticmethod
    def _detach_stale_post_bindings(
        conn: Any,
        *,
        band_pid: str,
        post_url: str,
        post_uid: str = "",
        keep_sku_id: str | None = None,
    ) -> None:
        """Detach stale sold_reference_url, Band listings, and market rows from other SKUs."""
        norm_url = normalize_band_url(post_url)
        keep = str(keep_sku_id or "").strip()
        if norm_url:
            if keep:
                conn.execute(
                    "UPDATE skus SET sold_reference_url = NULL "
                    "WHERE sku_id != ? "
                    "AND RTRIM(COALESCE(sold_reference_url, ''), '/') = ?;",
                    (keep, norm_url),
                )
                conn.execute(
                    "DELETE FROM channel_listings "
                    "WHERE channel_code = 'band' AND sku_id != ? "
                    "AND (remote_listing_id = ? "
                    "OR RTRIM(COALESCE(remote_url, ''), '/') = ?);",
                    (keep, band_pid, norm_url),
                )
            else:
                conn.execute(
                    "UPDATE skus SET sold_reference_url = NULL "
                    "WHERE RTRIM(COALESCE(sold_reference_url, ''), '/') = ?;",
                    (norm_url,),
                )
                conn.execute(
                    "DELETE FROM channel_listings "
                    "WHERE channel_code = 'band' "
                    "AND (remote_listing_id = ? "
                    "OR RTRIM(COALESCE(remote_url, ''), '/') = ?);",
                    (band_pid, norm_url),
                )
            if not keep:
                conn.execute(
                    "UPDATE band_market_posts SET sku_id = NULL "
                    "WHERE RTRIM(COALESCE(post_url, ''), '/') = ?;",
                    (norm_url,),
                )
        if post_uid and not keep:
            conn.execute(
                "UPDATE band_market_posts SET sku_id = NULL WHERE post_uid = ?;",
                (post_uid,),
            )

    def set_manual_cross_link(self, band_pid: str, sku_id: str) -> CrossChannelLink:
        """Permanently bind one Band post to one OS/Bunjang SKU (1:1 MANUAL)."""
        post = self.get_post(band_pid)
        if post is None:
            raise ValueError(f"밴드 원장 상품을 찾을 수 없습니다: {band_pid}")
        clean_sku_id = str(sku_id or "").strip()
        if not clean_sku_id:
            raise ValueError("연결할 OS 상품 SKU ID가 비어 있습니다.")
        link = self.upsert_cross_link(
            sku_id=clean_sku_id,
            channel_code=ChannelCode.BAND.value,
            remote_pid=post.band_pid,
            account_id=post.account_id,
            remote_url=post.post_url,
            match_status="MANUAL",
            confidence=1.0,
            match_rationale="수동 1:1 연결",
        )
        norm_url = normalize_band_url(post.post_url)
        is_sold = str(post.post_status or "").upper() == "SOLD"
        now_iso = kst_now_iso()
        with self._db.write_transaction() as conn:
            self._detach_stale_post_bindings(
                conn,
                band_pid=post.band_pid,
                post_url=post.post_url,
                post_uid=post.post_uid,
                keep_sku_id=clean_sku_id,
            )
            if post.post_uid:
                conn.execute(
                    "UPDATE band_market_posts SET sku_id = ? "
                    "WHERE post_uid = ?;",
                    (clean_sku_id, post.post_uid),
                )
            if norm_url:
                conn.execute(
                    "UPDATE band_market_posts SET sku_id = ? "
                    "WHERE RTRIM(COALESCE(post_url, ''), '/') = ?;",
                    (clean_sku_id, norm_url),
                )
            if is_sold:
                conn.execute(
                    "UPDATE band_rotation_state "
                    "SET rotation_status = 'SOLD', updated_at = ? "
                    "WHERE sku_id = ?;",
                    (now_iso, clean_sku_id),
                )
        listings = ListingRepository(self._db)
        existing_band = [
            item
            for item in listings.list_for_sku(clean_sku_id)
            if item.channel_code == ChannelCode.BAND
            and (
                normalize_band_url(item.remote_url) == norm_url
                or str(item.remote_listing_id or "") == post.band_pid
            )
        ]
        if existing_band:
            if is_sold:
                with self._db.write_transaction() as conn:
                    for item in existing_band:
                        conn.execute(
                            "UPDATE channel_listings "
                            "SET listing_status = 'SOLD_HERE', updated_at = ? "
                            "WHERE listing_id = ?;",
                            (now_iso, item.listing_id),
                        )
        elif post.post_url:
            try:
                listings.create_listing(
                    sku_id=clean_sku_id,
                    channel_code=ChannelCode.BAND,
                    account_id=post.account_id or "default",
                    remote_listing_id=post.band_pid,
                    remote_url=post.post_url,
                    listed_price_krw=max(
                        0, int(post.sold_price_krw or post.list_price_krw or 0)
                    ),
                    listing_status=(
                        ListingStatus.SOLD_HERE
                        if is_sold
                        else ListingStatus.ACTIVE
                    ),
                    channel_payload={
                        "band_pid": post.band_pid,
                        "band_post_status": post.post_status,
                        "band_posted_at": post.posted_at,
                        "band_comment_count": post.comment_count,
                        "manual_link": True,
                    },
                    published_at=post.posted_at or None,
                )
            except Exception:
                pass
        return link

    def unlink_cross_link(self, band_pid: str) -> None:
        """Permanently mark a Band post as UNLINKED and detach stale SKU bindings."""
        post = self.get_post(band_pid)
        if post is None:
            return
        now_iso = kst_now_iso()
        with self._db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT link_id FROM cross_channel_links "
                "WHERE channel_code = 'band' AND remote_pid = ?;",
                (post.band_pid,),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE cross_channel_links
                    SET match_status = 'UNLINKED',
                        confidence = 0.0,
                        match_rationale = '수동 연결 해제',
                        verified_at = ?
                    WHERE channel_code = 'band' AND remote_pid = ?;
                    """,
                    (now_iso, post.band_pid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO cross_channel_links (
                        link_id, sku_id, channel_code, remote_pid, account_id,
                        remote_url, match_status, confidence, match_rationale, verified_at
                    ) VALUES (?, '', 'band', ?, ?, ?, 'UNLINKED', 0.0, '수동 연결 해제', ?);
                    """,
                    (
                        generate_id("xlnk"),
                        post.band_pid,
                        post.account_id or "default",
                        normalize_band_url(post.post_url),
                        now_iso,
                    ),
                )
            self._detach_stale_post_bindings(
                conn,
                band_pid=post.band_pid,
                post_url=post.post_url,
                post_uid=post.post_uid,
                keep_sku_id=None,
            )

    def search_linkable_skus(
        self, query: str = "", *, limit: int = 40
    ) -> list[dict[str, Any]]:
        """Search OS/Bunjang SKUs for 1:1 manual Band linking (0 raw SQL in HUD)."""
        cleaned = str(query or "").strip()
        like = f"%{cleaned}%"
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                WITH primary_media AS (
                    SELECT sku_id,
                           COALESCE(studio_path, original_path) AS thumbnail_path,
                           ROW_NUMBER() OVER (
                               PARTITION BY sku_id
                               ORDER BY is_primary DESC, sort_order ASC, media_id
                           ) AS rn
                    FROM sku_media
                    WHERE storage_tier != 'PURGED_VECTOR_KEPT'
                ), bunjang_pid AS (
                    SELECT sku_id, remote_listing_id,
                           ROW_NUMBER() OVER (
                               PARTITION BY sku_id
                               ORDER BY CASE listing_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                                        updated_at DESC
                           ) AS rn
                    FROM channel_listings
                    WHERE channel_code = 'bunjang'
                      AND COALESCE(remote_listing_id, '') != ''
                )
                SELECT s.sku_id, s.title, s.brand, s.category, s.size, s.state,
                       s.base_list_price_krw,
                       COALESCE(bp.remote_listing_id, '') AS bunjang_pid,
                       COALESCE(pm.thumbnail_path, '') AS thumbnail_path
                FROM skus AS s
                LEFT JOIN bunjang_pid AS bp ON bp.sku_id = s.sku_id AND bp.rn = 1
                LEFT JOIN primary_media AS pm ON pm.sku_id = s.sku_id AND pm.rn = 1
                WHERE s.state != 'LIQUIDATED'
                  AND (
                      ? = ''
                      OR s.title LIKE ?
                      OR s.brand LIKE ?
                      OR s.sku_id LIKE ?
                      OR COALESCE(bp.remote_listing_id, '') LIKE ?
                  )
                ORDER BY CASE s.state WHEN 'LISTED' THEN 0 WHEN 'SOLD' THEN 1 ELSE 2 END,
                         s.updated_at DESC
                LIMIT ?;
                """,
                (cleaned, like, like, like, like, max(1, int(limit))),
            ).fetchall()
        return [
            {
                "sku_id": str(row["sku_id"]),
                "title": str(row["title"] or ""),
                "brand": str(row["brand"] or ""),
                "category": str(row["category"] or ""),
                "size": str(row["size"] or ""),
                "state": str(row["state"] or ""),
                "base_list_price_krw": int(row["base_list_price_krw"] or 0),
                "bunjang_pid": str(row["bunjang_pid"] or ""),
                "thumbnail_path": str(row["thumbnail_path"] or ""),
            }
            for row in rows
        ]

    def backup_post_photos(
        self,
        app_root: Path | str,
        post: BandLedgerPost,
        *,
        download_remote: bool = True,
        timeout_sec: float = 8.0,
    ) -> list[str]:
        """Persist Band post photos under ``<app_root>/band_backup/YYYYMMDD/<band_pid>/``."""
        root = Path(app_root)
        date_folder = (
            post.posted_at[:10].replace("-", "")
            if len(post.posted_at) >= 10 and post.posted_at[:4].isdigit()
            else f"{kst_now():%Y%m%d}"
        )
        safe_pid = _SAFE_DIR_RE.sub("_", post.band_pid or "unknown")[:64]
        target_dir = root / "band_backup" / date_folder / safe_pid
        saved: list[str] = []

        # 1. Copy local thumbnail_path into band_backup if present
        if post.thumbnail_path:
            src = Path(post.thumbnail_path)
            if src.is_file():
                target_dir.mkdir(parents=True, exist_ok=True)
                ext = src.suffix.lower() if src.suffix else ".jpg"
                dest = target_dir / f"00_thumb{ext}"
                if not dest.exists():
                    shutil.copy2(src, dest)
                saved.append(str(dest))

        # 2. Download remote photo_urls into band_backup (idempotent, fail-safe)
        from nnos.intelligence.band_market_parser import is_non_product_band_image_url

        clean_remote_urls = [
            u
            for u in (post.photo_urls or ())
            if isinstance(u, str) and not is_non_product_band_image_url(u)
        ]
        if download_remote and clean_remote_urls:
            target_dir.mkdir(parents=True, exist_ok=True)
            for idx, url in enumerate(clean_remote_urls[:8], start=1):
                dest = target_dir / f"{idx:02d}.jpg"
                if dest.exists() and dest.stat().st_size > 0:
                    saved.append(str(dest))
                    continue
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
                    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                        data = resp.read(10 * 1024 * 1024)
                    if data:
                        dest.write_bytes(data)
                        saved.append(str(dest))
                except Exception:
                    continue

        if saved and (not post.thumbnail_path or not Path(post.thumbnail_path).is_file()):
            self.update_post_metadata(post.band_pid, thumbnail_path=saved[0])
        return saved

    def sanitize_band_photo_urls(self) -> dict[str, int]:
        """Strip BAND profile avatars (?type=s75 etc.) from band_ledger_posts.photo_urls_json."""
        from nnos.intelligence.band_market_parser import is_non_product_band_image_url

        cleaned_rows = 0
        removed_urls = 0
        now_iso = kst_now_iso()
        with self._db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT band_pid, photo_urls_json, thumbnail_path
                FROM band_ledger_posts
                WHERE photo_urls_json IS NOT NULL
                  AND photo_urls_json NOT IN ('', '[]', 'null');
                """
            ).fetchall()
            for row in rows:
                raw_json = str(row["photo_urls_json"] or "")
                try:
                    parsed = json.loads(raw_json)
                except Exception:
                    continue
                if not isinstance(parsed, list):
                    continue
                filtered = [
                    str(u).strip()
                    for u in parsed
                    if isinstance(u, str)
                    and str(u).strip()
                    and not is_non_product_band_image_url(str(u).strip())
                ]
                if len(filtered) == len(parsed):
                    continue
                removed_urls += len(parsed) - len(filtered)
                cleaned_rows += 1
                thumb = str(row["thumbnail_path"] or "").strip()
                if thumb.startswith(("http://", "https://")) and is_non_product_band_image_url(
                    thumb
                ):
                    thumb = filtered[0] if filtered else ""
                elif not filtered and thumb:
                    thumb_p = Path(thumb)
                    if thumb_p.is_file() and thumb_p.stat().st_size < 12_000:
                        try:
                            thumb_p.unlink(missing_ok=True)
                        except OSError:
                            pass
                        thumb = ""
                conn.execute(
                    """
                    UPDATE band_ledger_posts
                    SET photo_urls_json = ?,
                        thumbnail_path = ?,
                        updated_at = ?
                    WHERE band_pid = ?;
                    """
                    ,
                    (
                        json.dumps(filtered, ensure_ascii=False),
                        thumb,
                        now_iso,
                        str(row["band_pid"]),
                    ),
                )
        return {"cleaned_rows": cleaned_rows, "removed_urls": removed_urls}

    def mark_band_post_sold(
        self,
        *,
        band_pid: str = "",
        post_url: str = "",
        sold_price_krw: int | None = None,
    ) -> None:
        now_iso = kst_now_iso()
        url = normalize_band_url(post_url)
        pid = band_pid or (extract_band_pid(url) if url else "")
        if not pid and not url:
            return
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE band_ledger_posts
                SET post_status = 'SOLD',
                    sold_price_krw = COALESCE(?, sold_price_krw),
                    updated_at = ?
                WHERE band_pid = ? OR (post_url != '' AND post_url = ?);
                """,
                (sold_price_krw, now_iso, pid, url),
            )

    def summarize(self, *, days: int = 30) -> dict[str, Any]:
        posts = self.list_posts(days=days)
        product_posts = [post for post in posts if post.post_status.upper() != "NOTICE"]
        sold_revenue = sum(
            int(p.sold_price_krw or p.list_price_krw or 0)
            for p in product_posts
            if p.post_status == "SOLD"
        )
        return {
            "total": len(product_posts),
            "active": sum(
                1 for p in product_posts
                if p.post_status.upper() not in {"SOLD", "DELETED", "ENDED", "DISMISSED"}
            ),
            "sold": sum(1 for p in product_posts if p.post_status == "SOLD"),
            "sold_revenue_krw": sold_revenue,
            "linked": sum(1 for p in product_posts if bool(p.linked_sku_id)),
            "band_only": sum(1 for p in product_posts if not p.linked_sku_id),
            "missing_photo_count": sum(
                1 for p in product_posts if not p.thumbnail_path and not p.photo_urls
            ),
            "missing_brand_count": sum(
                1 for p in product_posts if not str(p.brand or "").strip()
            ),
            "commented_active_count": sum(
                1 for p in product_posts
                if p.post_status.upper() in {"ACTIVE", "BIDDING"}
                and int(p.comment_count or 0) > 0
            ),
        }


__all__ = [
    "BandLedgerPost",
    "BandLedgerRepository",
    "CrossChannelLink",
    "extract_band_pid",
    "extract_band_post_title",
    "format_short_band_pid",
    "is_band_notice",
    "normalize_band_url",
]
