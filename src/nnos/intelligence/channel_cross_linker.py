"""Strict 1:1 cross-channel verification linker between Band ledger and OS/Bunjang SKUs."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import numpy as np

from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.domain.normalization import normalize_exact_match_title
from nnos.ledger.band_ledger_repo import (
    BandLedgerPost,
    BandLedgerRepository,
    normalize_band_url,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.cashflow_reconcile import (
    normalized_brand_evidence,
    strict_brand_and_size_compatible,
)

logger = logging.getLogger(__name__)

_SAME_DAY_RE = re.compile(r"\[\s*당일\s*발송\s*\]", re.IGNORECASE)
_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_TOKEN_RE = re.compile(r"[\s\[\](){}<>·,.\-_/|:+]+")

_VISUAL_COSINE_THRESHOLD = 0.88

_STOPWORDS = frozenset(
    {
        "당일발송",
        "정품",
        "남성",
        "여성",
        "남녀공용",
        "공용",
        "아동",
        "키즈",
        "kids",
        "사이즈",
        "size",
        "free",
        "원사이즈",
        "새상품",
        "빈티지",
        "중고",
        "구제",
        "의류",
        "상의",
        "하의",
    }
)

_CATEGORY_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "OUTER",
        (
            "패딩", "점퍼", "코트", "자켓", "재킷", "바람막이",
            "야상", "블루종", "플리스", "후리스", "조끼", "베스트", "아우터",
        ),
    ),
    (
        "BOTTOM",
        (
            "팬츠", "바지", "청바지", "데님", "슬랙스", "치노",
            "조거", "레깅스", "반바지", "쇼츠", "스커트", "치마",
        ),
    ),
    ("ONEPIECE", ("원피스", "드레스", "점프수트", "바디수트", "롬퍼", "우주복")),
    ("SHOES", ("신발", "스니커즈", "운동화", "부츠", "로퍼", "샌들", "슬리퍼", "구두")),
    (
        "TOP",
        (
            "티셔츠", "맨투맨", "후드", "셔츠", "블라우스", "니트",
            "스웨터", "가디건", "카라티", "폴로", "나시", "민소매", "탑",
        ),
    ),
)


def _category_group(category: str, title: str) -> str:
    combined = f"{category} {title}".casefold()
    for group, keywords in _CATEGORY_GROUPS:
        if any(kw in combined for kw in keywords):
            return group
    return ""


def _gender_compatible(post_gender: str, sku_gender: str) -> bool:
    left = str(post_gender or "UNISEX").upper()
    right = str(sku_gender or "UNISEX").upper()
    if left == "UNISEX" or right == "UNISEX" or left == right:
        return True
    if "KIDS" in {left, right}:
        return False
    return False


def _core_tokens(text: str, brand: str) -> set[str]:
    cleaned = _SAME_DAY_RE.sub(" ", str(text or ""))
    cleaned = _BRACKET_RE.sub(" ", cleaned)
    brand_tokens = {
        tok.casefold() for tok in _TOKEN_RE.split(str(brand or "")) if len(tok) >= 2
    }
    tokens = {
        tok.casefold()
        for tok in _TOKEN_RE.split(cleaned)
        if len(tok) >= 2 and not tok.isdigit()
    }
    return tokens - _STOPWORDS - brand_tokens


def _decode_unit_vector(blob: bytes | memoryview | None, dim: int) -> np.ndarray | None:
    if not blob or dim <= 0:
        return None
    raw = bytes(blob)
    if len(raw) == dim * 4:
        vec = np.frombuffer(raw, dtype=np.float32).copy()
    elif len(raw) == dim * 2:
        vec = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
    else:
        return None
    if vec.size != dim or not np.isfinite(vec).all():
        return None
    norm = float(np.linalg.norm(vec))
    if norm <= 0:
        return None
    return vec / norm


@dataclass(frozen=True, slots=True)
class CrossLinkCandidate:
    band_pid: str
    sku_id: str
    confidence: float
    match_status: str
    rationale: str


def score_band_to_sku(post: BandLedgerPost, sku: Sku) -> CrossLinkCandidate | None:
    """Strictly evaluate whether one Band ledger post represents the exact same OS SKU.

    Never matches on brand+size alone; blocks category-group and gender conflicts.
    """
    post_url = normalize_band_url(post.post_url)
    sku_sold_url = normalize_band_url(sku.sold_reference_url)
    if post_url and sku_sold_url and post_url == sku_sold_url:
        return CrossLinkCandidate(
            band_pid=post.band_pid,
            sku_id=sku.sku_id,
            confidence=1.0,
            match_status="CONFIRMED",
            rationale="판매확정 URL 1:1 일치",
        )

    norm_post_title = normalize_exact_match_title(_SAME_DAY_RE.sub(" ", post.title))
    norm_sku_title = normalize_exact_match_title(_SAME_DAY_RE.sub(" ", sku.title))
    if not norm_post_title or not norm_sku_title:
        return None

    # Exact normalized title match (>= 6 chars) takes precedence over inferred metadata
    # differences (e.g., XXXL vs 3XL or inferred gender/category drift).
    if len(norm_post_title) >= 6 and norm_post_title == norm_sku_title:
        post_brands_exact = normalized_brand_evidence(post.brand, post.title)
        sku_brands_exact = normalized_brand_evidence(sku.brand, sku.title)
        if not (
            post_brands_exact
            and sku_brands_exact
            and not post_brands_exact.intersection(sku_brands_exact)
        ):
            return CrossLinkCandidate(
                band_pid=post.band_pid,
                sku_id=sku.sku_id,
                confidence=0.99,
                match_status="AUTO_HIGH",
                rationale="제목 완전 일치 (1:1 교차검증)",
            )

    # Hard conflict guards: category group & gender must never conflict
    post_group = _category_group(post.category, post.title)
    sku_group = _category_group(sku.category, sku.title)
    if post_group and sku_group and post_group != sku_group:
        return None
    if not _gender_compatible(post.gender_target, sku.gender_target.value):
        return None

    free_tokens = {"", "free", "f", "원사이즈"}
    effective_post_size = (
        "" if str(post.size or "").strip().casefold() in free_tokens else post.size
    )
    effective_sku_size = (
        "" if str(sku.size or "").strip().casefold() in free_tokens else sku.size
    )
    if not strict_brand_and_size_compatible(
        post.brand,
        post.title,
        effective_post_size,
        sku.brand,
        sku.title,
        effective_sku_size,
    ):
        return None

    post_brands = normalized_brand_evidence(post.brand, post.title)
    sku_brands = normalized_brand_evidence(sku.brand, sku.title)
    same_brand = bool(post_brands & sku_brands) or bool(
        post.brand and sku.brand and post.brand.casefold() == sku.brand.casefold()
    )

    if same_brand and (
        norm_post_title in norm_sku_title or norm_sku_title in norm_post_title
    ):
        return CrossLinkCandidate(
            band_pid=post.band_pid,
            sku_id=sku.sku_id,
            confidence=0.90,
            match_status="AUTO_HIGH",
            rationale="브랜드·제목 포함 일치 (1:1 교차검증)",
        )

    post_tokens = _core_tokens(post.title, post.brand)
    sku_tokens = _core_tokens(sku.title, sku.brand)
    if not post_tokens or not sku_tokens:
        return None
    overlap = len(post_tokens & sku_tokens)
    coverage = overlap / max(1, min(len(post_tokens), len(sku_tokens)))
    jaccard = overlap / max(1, len(post_tokens | sku_tokens))

    if same_brand and overlap >= 2 and coverage >= 0.65 and jaccard >= 0.40:
        confidence = round(min(0.88, 0.65 + 0.25 * jaccard), 3)
        return CrossLinkCandidate(
            band_pid=post.band_pid,
            sku_id=sku.sku_id,
            confidence=confidence,
            match_status="AUTO_HIGH",
            rationale=f"브랜드·품목·핵심어 일치 ({int(coverage * 100)}%)",
        )
    return None


def score_band_to_sku_visual(
    post: BandLedgerPost,
    sku: Sku,
    post_vector: np.ndarray,
    sku_vector: np.ndarray,
    *,
    min_cosine: float = _VISUAL_COSINE_THRESHOLD,
) -> CrossLinkCandidate | None:
    """2nd-pass visual-embedding similarity check with category/gender/brand guards."""
    if post_vector.shape != sku_vector.shape or post_vector.size == 0:
        return None
    post_group = _category_group(post.category, post.title)
    sku_group = _category_group(sku.category, sku.title)
    if post_group and sku_group and post_group != sku_group:
        return None
    if not _gender_compatible(post.gender_target, sku.gender_target.value):
        return None
    # Block contradictory known brands
    post_brands = normalized_brand_evidence(post.brand, post.title)
    sku_brands = normalized_brand_evidence(sku.brand, sku.title)
    if post_brands and sku_brands and not (post_brands & sku_brands):
        return None
    cosine = float(np.dot(post_vector, sku_vector))
    if cosine < min_cosine:
        return None
    return CrossLinkCandidate(
        band_pid=post.band_pid,
        sku_id=sku.sku_id,
        confidence=round(min(0.96, cosine), 3),
        match_status="AUTO_HIGH",
        rationale=f"사진 시각 유사도 1:1 ({int(round(cosine * 100))}%)",
    )


class ChannelCrossLinker:
    """Reconcile standalone Band ledger posts against OS SKUs with strict 1:1 assignment."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._db = db
        self._band_repo = BandLedgerRepository(db)
        self._sku_repo = SkuRepository(db)
        self._listing_repo = ListingRepository(db)

    def _load_band_embeddings(self, posts: list[BandLedgerPost]) -> dict[str, np.ndarray]:
        uids = [p.post_uid for p in posts if p.post_uid]
        urls = [normalize_band_url(p.post_url) for p in posts if p.post_url]
        uid_to_pid = {p.post_uid: p.band_pid for p in posts if p.post_uid}
        url_to_pid = {normalize_band_url(p.post_url): p.band_pid for p in posts if p.post_url}
        vectors: dict[str, np.ndarray] = {}
        if not uids and not urls:
            return vectors
        try:
            with self._db.read_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT post_uid, post_url, visual_embedding, embedding_dim
                    FROM band_market_posts
                    WHERE visual_embedding IS NOT NULL AND embedding_dim > 0;
                    """
                ).fetchall()
            for row in rows:
                pid = uid_to_pid.get(str(row["post_uid"] or "")) or url_to_pid.get(
                    normalize_band_url(row["post_url"])
                )
                if not pid or pid in vectors:
                    continue
                vec = _decode_unit_vector(row["visual_embedding"], int(row["embedding_dim"] or 0))
                if vec is not None:
                    vectors[pid] = vec
        except Exception:
            return vectors
        return vectors

    def _load_sku_embeddings(self, sku_ids: set[str]) -> dict[str, np.ndarray]:
        vectors: dict[str, np.ndarray] = {}
        if not sku_ids:
            return vectors
        ordered = sorted(sku_ids)
        try:
            with self._db.read_connection() as conn:
                for offset in range(0, len(ordered), 400):
                    batch = ordered[offset : offset + 400]
                    placeholders = ", ".join("?" for _ in batch)
                    rows = conn.execute(
                        f"""
                        SELECT sku_id, vector_dim, front_embedding_f16
                        FROM sku_embeddings
                        WHERE sku_id IN ({placeholders});
                        """,
                        tuple(batch),
                    ).fetchall()
                    for row in rows:
                        vec = _decode_unit_vector(
                            row["front_embedding_f16"], int(row["vector_dim"] or 0)
                        )
                        if vec is not None:
                            vectors[str(row["sku_id"])] = vec
        except Exception:
            return vectors
        return vectors

    def reconcile_band_to_skus(
        self,
        *,
        days: int = 30,
        enable_visual_pass: bool = True,
        visual_cosine_threshold: float = _VISUAL_COSINE_THRESHOLD,
    ) -> dict[str, int]:
        """Compute strict 1:1 links (Pass 1 text/URL + Pass 2 visual cosine) and persist."""
        posts = self._band_repo.list_posts(days=days)
        skus = [
            sku
            for state in SkuState
            if state != SkuState.LIQUIDATED
            for sku in self._sku_repo.list_by_state(state)
        ]

        # Honor explicit user decisions (MANUAL, CONFIRMED, UNLINKED) from cross_channel_links.
        # Note: N Band rotation posts can legitimately map to 1 SKU (UNIQUE(channel_code, remote_pid)),
        # so we track locked_band_pids rather than blocking re-rotated posts from linking to their SKU.
        locked_band_pids: set[str] = set()
        locked_linked_count = 0
        url_to_sku: dict[str, str] = {}
        bmp_pid_to_sku: dict[str, str] = {}
        with self._db.read_connection() as conn:
            for row in conn.execute(
                "SELECT remote_pid, sku_id, match_status FROM cross_channel_links "
                "WHERE channel_code = 'band';"
            ).fetchall():
                status = str(row["match_status"] or "")
                pid = str(row["remote_pid"] or "")
                sid = str(row["sku_id"] or "")
                if status == "UNLINKED":
                    locked_band_pids.add(pid)
                elif status in {"MANUAL", "CONFIRMED"} and sid:
                    locked_band_pids.add(pid)
                    locked_linked_count += 1
            for row in conn.execute(
                "SELECT sku_id, remote_url FROM channel_listings "
                "WHERE channel_code = 'band' AND COALESCE(remote_url, '') != '';"
            ).fetchall():
                url_to_sku[normalize_band_url(row["remote_url"])] = str(row["sku_id"])
            try:
                for row in conn.execute(
                    "SELECT post_uid, post_url, sku_id FROM band_market_posts "
                    "WHERE COALESCE(sku_id, '') != '';"
                ).fetchall():
                    norm_u = normalize_band_url(row["post_url"])
                    if norm_u:
                        bmp_pid_to_sku[norm_u] = str(row["sku_id"])
                    if row["post_uid"]:
                        bmp_pid_to_sku[str(row["post_uid"])] = str(row["sku_id"])
            except Exception:
                pass

        post_by_pid = {p.band_pid: p for p in posts}
        used_band_pids: set[str] = set(locked_band_pids)

        # Pass 1: Direct URL / band_market_posts.sku_id + strict text/brand/category/gender scoring
        scored_pass1: list[CrossLinkCandidate] = []
        for post in posts:
            if post.band_pid in used_band_pids:
                continue
            direct_sku = (
                url_to_sku.get(normalize_band_url(post.post_url))
                or bmp_pid_to_sku.get(normalize_band_url(post.post_url))
                or (bmp_pid_to_sku.get(post.post_uid) if post.post_uid else None)
            )
            if direct_sku:
                scored_pass1.append(
                    CrossLinkCandidate(
                        band_pid=post.band_pid,
                        sku_id=direct_sku,
                        confidence=1.0,
                        match_status="CONFIRMED",
                        rationale="밴드 리스팅 URL/이력 직접 연결",
                    )
                )
                continue
            for sku in skus:
                cand = score_band_to_sku(post, sku)
                if cand is not None:
                    scored_pass1.append(cand)

        scored_pass1.sort(key=lambda c: (-c.confidence, c.band_pid, c.sku_id))
        assigned: list[CrossLinkCandidate] = []
        for cand in scored_pass1:
            if cand.band_pid in used_band_pids:
                continue
            used_band_pids.add(cand.band_pid)
            assigned.append(cand)

        # Pass 2: Visual embedding cosine similarity for remaining unmatched posts
        visual_linked = 0
        if enable_visual_pass:
            remaining_posts = [p for p in posts if p.band_pid not in used_band_pids]
            if remaining_posts and skus:
                band_vecs = self._load_band_embeddings(remaining_posts)
                if band_vecs:
                    sku_vecs = self._load_sku_embeddings({s.sku_id for s in skus})
                    scored_pass2: list[CrossLinkCandidate] = []
                    for post in remaining_posts:
                        pvec = band_vecs.get(post.band_pid)
                        if pvec is None:
                            continue
                        for sku in skus:
                            svec = sku_vecs.get(sku.sku_id)
                            if svec is None:
                                continue
                            cand = score_band_to_sku_visual(
                                post,
                                sku,
                                pvec,
                                svec,
                                min_cosine=visual_cosine_threshold,
                            )
                            if cand is not None:
                                scored_pass2.append(cand)
                    scored_pass2.sort(key=lambda c: (-c.confidence, c.band_pid, c.sku_id))
                    for cand in scored_pass2:
                        if cand.band_pid in used_band_pids:
                            continue
                        used_band_pids.add(cand.band_pid)
                        assigned.append(cand)
                        visual_linked += 1

        linked_count = locked_linked_count
        created_listings = 0
        for cand in assigned:
            post = post_by_pid[cand.band_pid]
            self._band_repo.upsert_cross_link(
                sku_id=cand.sku_id,
                channel_code=ChannelCode.BAND.value,
                remote_pid=post.band_pid,
                account_id=post.account_id,
                remote_url=post.post_url,
                match_status=cand.match_status,
                confidence=cand.confidence,
                match_rationale=cand.rationale,
            )
            linked_count += 1
            if post.post_uid:
                try:
                    with self._db.write_transaction() as conn:
                        conn.execute(
                            "UPDATE band_market_posts SET sku_id = ? "
                            "WHERE post_uid = ?;",
                            (cand.sku_id, post.post_uid),
                        )
                except Exception as exc:
                    logger.debug(
                        "Ignored %s in reconcile_band_to_skus: %s",
                        type(exc).__name__, exc,
                    )
            existing_listings = [
                item
                for item in self._listing_repo.list_for_sku(cand.sku_id)
                if item.channel_code == ChannelCode.BAND
                and normalize_band_url(item.remote_url) == normalize_band_url(post.post_url)
            ]
            if not existing_listings and post.post_url:
                try:
                    self._listing_repo.create_listing(
                        sku_id=cand.sku_id,
                        channel_code=ChannelCode.BAND,
                        account_id=post.account_id or "default",
                        remote_listing_id=post.band_pid,
                        remote_url=post.post_url,
                        listed_price_krw=max(
                            0, int(post.sold_price_krw or post.list_price_krw or 0)
                        ),
                        listing_status=(
                            ListingStatus.SOLD_HERE
                            if post.post_status == "SOLD"
                            else ListingStatus.ACTIVE
                        ),
                        channel_payload={
                            "band_pid": post.band_pid,
                            "band_post_status": post.post_status,
                            "band_posted_at": post.posted_at,
                            "band_comment_count": post.comment_count,
                        },
                        published_at=post.posted_at or None,
                    )
                    created_listings += 1
                except Exception as exc:
                    logger.debug(
                        "Ignored %s in reconcile_band_to_skus: %s",
                        type(exc).__name__, exc,
                    )

        return {
            "total_band_posts": len(posts),
            "linked_1to1": linked_count,
            "visual_linked": visual_linked,
            "unlinked_band_posts": max(0, len(posts) - linked_count),
            "created_listings": created_listings,
        }

    def reconcile_live_first_1to1(self, *, days: int = 90) -> dict[str, int]:
        """Re-parse notice posts, repair metadata, and perform 1:1 reconciliation."""
        notice_count = self._band_repo.reconcile_notice_posts()
        repaired_count = self._band_repo.repair_all_metadata(days=days)
        self._band_repo.unlink_notice_auto_matches()
        res = self.reconcile_band_to_skus(days=days)
        return {
            **res,
            "notice_posts_separated": int(notice_count),
            "repaired_metadata": int(repaired_count),
        }


__all__ = [
    "ChannelCrossLinker",
    "CrossLinkCandidate",
    "score_band_to_sku",
    "score_band_to_sku_visual",
]
