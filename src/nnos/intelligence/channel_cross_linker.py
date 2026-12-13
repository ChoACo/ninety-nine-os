"""Strict 1:1 cross-channel verification linker between Band ledger and OS/Bunjang SKUs."""

from __future__ import annotations

import re
from dataclasses import dataclass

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

_SAME_DAY_RE = re.compile(r"\[\s*당일\s*발송\s*\]", re.IGNORECASE)
_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_TOKEN_RE = re.compile(r"[\s\[\](){}<>·,.\-_/|:+]+")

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
    ("ONEPIECE", ("원피스", "드레스", "점프수트", "바디수트")),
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

    norm_post_title = normalize_exact_match_title(_SAME_DAY_RE.sub(" ", post.title))
    norm_sku_title = normalize_exact_match_title(_SAME_DAY_RE.sub(" ", sku.title))
    if not norm_post_title or not norm_sku_title:
        return None

    if norm_post_title == norm_sku_title:
        return CrossLinkCandidate(
            band_pid=post.band_pid,
            sku_id=sku.sku_id,
            confidence=0.98,
            match_status="AUTO_HIGH",
            rationale="제목 완전 일치 (1:1 교차검증)",
        )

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


class ChannelCrossLinker:
    """Reconcile standalone Band ledger posts against OS SKUs with strict 1:1 assignment."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._db = db
        self._band_repo = BandLedgerRepository(db)
        self._sku_repo = SkuRepository(db)
        self._listing_repo = ListingRepository(db)

    def reconcile_band_to_skus(self, *, days: int = 30) -> dict[str, int]:
        """Compute strict 1:1 links and persist into cross_channel_links & channel_listings."""
        posts = self._band_repo.list_posts(days=days)
        skus = [
            sku
            for state in SkuState
            if state != SkuState.LIQUIDATED
            for sku in self._sku_repo.list_by_state(state)
        ]

        # 1. Also honor existing explicit Band channel_listings URLs
        url_to_sku: dict[str, str] = {}
        with self._db.read_connection() as conn:
            for row in conn.execute(
                "SELECT sku_id, remote_url FROM channel_listings "
                "WHERE channel_code = 'band' AND COALESCE(remote_url, '') != '';"
            ).fetchall():
                url_to_sku[normalize_band_url(row["remote_url"])] = str(row["sku_id"])

        scored: list[CrossLinkCandidate] = []
        post_by_pid = {p.band_pid: p for p in posts}
        for post in posts:
            direct_sku = url_to_sku.get(normalize_band_url(post.post_url))
            if direct_sku:
                scored.append(
                    CrossLinkCandidate(
                        band_pid=post.band_pid,
                        sku_id=direct_sku,
                        confidence=1.0,
                        match_status="CONFIRMED",
                        rationale="밴드 리스팅 URL 직접 연결",
                    )
                )
                continue
            for sku in skus:
                cand = score_band_to_sku(post, sku)
                if cand is not None:
                    scored.append(cand)

        # Greedy 1:1 assignment (highest confidence first)
        scored.sort(key=lambda c: (-c.confidence, c.band_pid, c.sku_id))
        used_band_pids: set[str] = set()
        used_sku_ids: set[str] = set()
        assigned: list[CrossLinkCandidate] = []
        for cand in scored:
            if cand.band_pid in used_band_pids or cand.sku_id in used_sku_ids:
                continue
            used_band_pids.add(cand.band_pid)
            used_sku_ids.add(cand.sku_id)
            assigned.append(cand)

        linked_count = 0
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
                except Exception:
                    pass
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
                except Exception:
                    pass

        return {
            "total_band_posts": len(posts),
            "linked_1to1": linked_count,
            "band_only": max(0, len(posts) - linked_count),
            "created_listings": created_listings,
        }


__all__ = ["ChannelCrossLinker", "CrossLinkCandidate", "score_band_to_sku"]
