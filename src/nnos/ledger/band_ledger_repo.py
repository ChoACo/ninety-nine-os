"""Standalone 1st-class Naver Band ledger repository and cross-channel links."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nnos.domain.entities import KST, generate_id, kst_now, kst_now_iso
from nnos.domain.metadata_repair import infer_sku_metadata
from nnos.ledger.connection import LedgerDatabase

_BAND_POST_URL_RE = re.compile(r"/band/(\d+)/post/(\d+)")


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


def extract_band_post_title(body_text: object) -> str:
    for line in str(body_text or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:160]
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
                    "SELECT post_status, sold_price_krw FROM band_ledger_posts "
                    "WHERE band_pid = ? OR post_url = ? LIMIT 1;",
                    (band_pid, url),
                ).fetchone()
                status = post.post_status
                sold_price = post.sold_price_krw
                if existing is not None and str(existing["post_status"]) == "SOLD":
                    status = "SOLD"
                    if sold_price is None and existing["sold_price_krw"] is not None:
                        sold_price = int(existing["sold_price_krw"])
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
                        post.buyer_name,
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
            signal = evaluate_band_sale_signal(
                comments_summary,
                comment_count=comment_count,
                list_price_krw=list_price,
            )
            is_confirmed = str(row["unsold_reason"] or "") == "CONFIRMED_BAND_ONLY" or bool(
                row["is_sold"]
            )
            if is_confirmed:
                post_status = "SOLD"
            elif signal.status_label == "낙찰 확정":
                post_status = "SOLD"
            elif signal.status_label == "입찰 후보":
                post_status = "BID_CANDIDATE"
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
                SELECT p.*,
                       COALESCE(cl.sku_id, '') AS linked_sku_id,
                       COALESCE(s.title, '') AS linked_sku_title,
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
                WHERE p.posted_at = '' OR substr(p.posted_at, 1, 10) >= ?
                ORDER BY p.posted_at DESC, p.band_pid DESC;
                """,
                (cutoff,),
            ).fetchall()

        results: list[BandLedgerPost] = []
        for row in rows:
            try:
                raw_photos = json.loads(str(row["photo_urls_json"] or "[]"))
                photos = tuple(str(u) for u in raw_photos if isinstance(u, str) and u)
            except (TypeError, ValueError):
                photos = ()
            results.append(
                BandLedgerPost(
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
                    linked_sku_thumbnail=str(row["linked_sku_thumbnail"] or ""),
                    linked_bunjang_pid=str(row["linked_bunjang_pid"] or ""),
                    link_status=str(row["link_status"] or ""),
                    link_confidence=float(row["link_confidence"] or 0.0),
                    link_rationale=str(row["link_rationale"] or ""),
                )
            )
        return results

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
        """Persist a 1:1 cross-channel link (preserving MANUAL/CONFIRMED over AUTO)."""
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
                # Never overwrite explicit user decisions with automatic heuristics.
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
        return {
            "total": len(posts),
            "active": sum(1 for p in posts if p.post_status != "SOLD"),
            "sold": sum(1 for p in posts if p.post_status == "SOLD"),
            "linked": sum(1 for p in posts if bool(p.linked_sku_id)),
            "band_only": sum(1 for p in posts if not p.linked_sku_id),
        }


__all__ = [
    "BandLedgerPost",
    "BandLedgerRepository",
    "CrossChannelLink",
    "extract_band_pid",
    "extract_band_post_title",
    "normalize_band_url",
]
