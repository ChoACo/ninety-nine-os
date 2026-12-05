"""Rule-based, zero-AI-cost diagnostics for active Bunjang listings."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.entities import KST, ChannelListing, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.domain.normalization import remove_title_color_words
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.optimization_repo import (
    DiagnosisCode,
    OptimizationProposal,
    OptimizationProposalRepository,
    ProposalType,
)
from nnos.ledger.sku_repo import SkuRepository

MINIMUM_LIST_PRICE_KRW = 15_000
RECENT_MODIFICATION_DAYS = 3
RECENT_REJECTION_DAYS = 14
LOW_EXPOSURE_DAILY_VIEWS = 0.7
GOOD_EXPOSURE_DAILY_VIEWS = 2.0
LOW_CONVERSION_MINIMUM_VIEWS = 30
LONG_UNSOLD_DAYS = 21


def _integer(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else None
    )


def _parse_market_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d{4})[./-](\d{2})[./-](\d{2})", text)
    if match:
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST).date()


class OptimizationAdvisor:
    """Analyze observed listing response and save editable rule-based proposals."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        now: datetime | None = None,
    ) -> None:
        self.db = db
        self._listings = ListingRepository(db)
        self._skus = SkuRepository(db)
        self._proposals = OptimizationProposalRepository(db)
        self._now = (now or datetime.now(KST)).astimezone(KST)

    def diagnose(self) -> list[OptimizationProposal]:
        """Persist newly identified proposals without calling any AI or web service."""
        created: list[OptimizationProposal] = []
        targets = self._listings.list_sync_targets(
            channel_code=ChannelCode.BUNJANG,
            statuses=frozenset({ListingStatus.ACTIVE}),
        )
        for listing in targets:
            sku = self._skus.get_sku(listing.sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            proposal = self._proposal_for_listing(listing, sku)
            if proposal is not None:
                created.append(proposal)
        return created

    def _proposal_for_listing(
        self, listing: ChannelListing, sku: Sku
    ) -> OptimizationProposal | None:
        attributes = sku.attributes
        payload = listing.channel_payload
        registered_at = _parse_market_date(
            payload.get("bunjang_registered_at")
            or attributes.get("bunjang_registered_at")
            or listing.published_at
            or sku.first_listed_at
        )
        if registered_at is None:
            return None
        age_days = max(0, (self._now.date() - registered_at).days)
        if age_days < 7:
            return None

        modified_at = _parse_market_date(
            payload.get("bunjang_modified_at")
            or attributes.get("bunjang_modified_at")
        )
        if modified_at is not None:
            days_since_modified = (self._now.date() - modified_at).days
            if 0 <= days_since_modified <= RECENT_MODIFICATION_DAYS:
                return None

        views = _integer(attributes.get("bunjang_views"))
        if views is None:
            views = _integer(payload.get("bunjang_views"))
        likes = _integer(attributes.get("bunjang_likes"))
        if likes is None:
            likes = _integer(payload.get("bunjang_likes"))
        if views is None and likes is None:
            return None
        average_views = views / max(1, age_days) if views is not None else None
        tier = str(attributes.get("market_tier") or "NON_MAINSTREAM").upper()
        season = str(attributes.get("garment_season") or "ALL_SEASON").upper()
        season_status = season_status_for_month(season, self._now.month)
        defer_markdown = attributes.get("defer_markdown_until_season") is True
        high_end_off_season = tier == "HIGH_END" and season_status == "OFF_SEASON"

        diagnosis: DiagnosisCode | None = None
        if (
            defer_markdown
            and tier == "HIGH_END"
            and not high_end_off_season
            and (
                (average_views is not None and average_views >= GOOD_EXPOSURE_DAILY_VIEWS)
                or (likes or 0) >= 2
            )
        ):
            diagnosis = "SEASON_READY"
        elif (
            age_days >= 10
            and views is not None
            and views >= LOW_CONVERSION_MINIMUM_VIEWS
            and (likes == 0 or age_days >= LONG_UNSOLD_DAYS)
        ):
            diagnosis = "LOW_CONVERSION"
        elif age_days >= 7 and (
            (average_views is not None and average_views >= GOOD_EXPOSURE_DAILY_VIEWS)
            or (likes or 0) >= 2
        ):
            diagnosis = "PRICE_RESISTANCE"
        elif (
            age_days >= 7
            and average_views is not None
            and average_views < LOW_EXPOSURE_DAILY_VIEWS
        ):
            diagnosis = "LOW_EXPOSURE"
        if diagnosis is None:
            return None
        if self._proposals.is_recently_rejected(
            sku.sku_id, diagnosis, within_days=RECENT_REJECTION_DAYS
        ):
            return None
        if self._proposals.has_approved_proposal(sku.sku_id, diagnosis):
            return None

        current_payload = self._current_payload(
            sku,
            registered_at=registered_at,
            age_days=age_days,
            views=views,
            likes=likes,
            average_views=average_views,
            season_status=season_status,
        )
        proposed_payload = dict(current_payload)
        # Metadata is shown in the comparison view but is never written to SKU fields.
        proposed_payload.pop("metrics", None)
        proposal_type: ProposalType
        if diagnosis in {"PRICE_RESISTANCE", "SEASON_READY"}:
            proposal_type = "PRICE"
            self._set_price_proposal(
                proposed_payload,
                sku,
                tier=tier,
                defer_price=high_end_off_season,
            )
        elif diagnosis == "LOW_EXPOSURE":
            proposal_type = self._set_search_proposal(proposed_payload, sku)
        else:
            proposal_type = "COMBINED"
            self._set_description_proposal(proposed_payload, sku)
            self._set_price_proposal(
                proposed_payload,
                sku,
                tier=tier,
                defer_price=high_end_off_season,
            )

        if not self._has_actionable_change(current_payload, proposed_payload):
            return None
        reason = self._reason_text(
            diagnosis,
            age_days=age_days,
            views=views,
            likes=likes,
            average_views=average_views,
            season_status=season_status,
            price_deferred=high_end_off_season,
        )
        return self._proposals.upsert_pending_proposal(
            sku_id=sku.sku_id,
            proposal_type=proposal_type,
            diagnosis_code=diagnosis,
            reason_text=reason,
            current_payload=current_payload,
            proposed_payload=proposed_payload,
        )

    @staticmethod
    def _current_payload(
        sku: Sku,
        *,
        registered_at: date,
        age_days: int,
        views: int | None,
        likes: int | None,
        average_views: float | None,
        season_status: str,
    ) -> dict[str, Any]:
        hashtags = sku.attributes.get("hashtags")
        tags = (
            [str(item) for item in hashtags]
            if isinstance(hashtags, (list, tuple))
            else []
        )
        return {
            "title": sku.title,
            "description": sku.description,
            "hashtags": tags,
            "base_list_price_krw": sku.base_list_price_krw,
            "metrics": {
                "registered_at": registered_at.isoformat(),
                "age_days": age_days,
                "views": views,
                "likes": likes,
                "average_views_per_day": (
                    round(average_views, 2) if average_views is not None else None
                ),
                "market_tier": str(sku.attributes.get("market_tier") or "NON_MAINSTREAM"),
                "garment_season": str(sku.attributes.get("garment_season") or "ALL_SEASON"),
                "season_status": season_status,
            },
        }

    @staticmethod
    def _set_price_proposal(
        proposed: dict[str, Any], sku: Sku, *, tier: str, defer_price: bool
    ) -> None:
        if defer_price:
            return
        reduction = 3_000 if tier == "NON_MAINSTREAM" else 2_000
        target = max(
            MINIMUM_LIST_PRICE_KRW,
            ((sku.base_list_price_krw - reduction + 500) // 1_000) * 1_000,
        )
        if target < sku.base_list_price_krw:
            proposed["base_list_price_krw"] = target

    @staticmethod
    def _set_search_proposal(
        proposed: dict[str, Any], sku: Sku
    ) -> ProposalType:
        attributes = sku.attributes
        existing_tags = proposed.get("hashtags", [])
        raw_features = attributes.get("features", [])
        features = (
            [str(item) for item in raw_features]
            if isinstance(raw_features, (list, tuple))
            else []
        )
        generated = build_bunjang_hashtags(
            brand=sku.brand,
            category=sku.category,
            title=sku.title,
            material=sku.material,
            features=features,
            gender_target=sku.gender_target,
        )
        current = [str(item) for item in existing_tags] if isinstance(existing_tags, list) else []
        if generated != current:
            proposed["hashtags"] = generated
            return "TAGS"

        key_terms = [
            term.strip()
            for term in (sku.size, sku.brand, sku.category, *features)
            if term.strip()
        ]
        title_key = sku.title.casefold()
        missing = [term for term in key_terms if term.casefold() not in title_key]
        if missing:
            candidate = remove_title_color_words(
                " ".join((*missing[:2], sku.title)), sku.brand
            )[:40].rstrip()
            if candidate and candidate != sku.title:
                proposed["title"] = candidate
                return "TITLE"

        # Fall back to an explicit concise keyword set when existing tags already
        # match the standard generator's ordering.
        fallback = list(dict.fromkeys([*key_terms, *current]))[:5]
        proposed["hashtags"] = fallback
        return "TAGS"

    @staticmethod
    def _set_description_proposal(proposed: dict[str, Any], sku: Sku) -> None:
        attributes = sku.attributes
        points = [sku.brand, sku.category, sku.material, sku.size]
        condition_signals = attributes.get("condition_signals")
        if isinstance(condition_signals, list) and condition_signals:
            points.append(str(condition_signals[0]))
        point_text = " · ".join(dict.fromkeys(part.strip() for part in points if part.strip()))
        header = (
            f"[구매 포인트] {point_text}"
            if point_text
            else "[구매 포인트] 사진에서 확인되는 디테일과 상태를 확인해 주세요."
        )
        description = sku.description.strip()
        if header not in description:
            proposed["description"] = f"{header}\n\n{description}".strip()[:2_000]

    @staticmethod
    def _has_actionable_change(
        current: Mapping[str, Any], proposed: Mapping[str, Any]
    ) -> bool:
        return any(
            current.get(key) != value
            for key, value in proposed.items()
            if key != "metrics"
        )

    @staticmethod
    def _reason_text(
        diagnosis: DiagnosisCode,
        *,
        age_days: int,
        views: int | None,
        likes: int | None,
        average_views: float | None,
        season_status: str,
        price_deferred: bool,
    ) -> str:
        view_text = (
            f"조회 {views}회(일평균 {average_views:.2f}회)"
            if views is not None and average_views is not None
            else "조회 미제공"
        )
        metric_text = (
            f"등록 {age_days}일 · {view_text} · "
            f"찜 {likes if likes is not None else '미제공'}회"
        )
        reasons = {
            "PRICE_RESISTANCE": "유입은 충분하지만 미판매 상태여서 가격 저항 가능성이 있습니다.",
            "LOW_EXPOSURE": "일평균 조회가 낮아 가격보다 검색 키워드 보강이 우선입니다.",
            "LOW_CONVERSION": "조회는 충분하지만 구매 전환이 낮아 본문 포인트와 가격을 점검합니다.",
            "SEASON_READY": "고가 상품의 제철이 도래해 가격 관리를 시작할 수 있습니다.",
        }
        suffix = " 가격 인하는 역시즌 보류 정책으로 제외했습니다." if price_deferred else ""
        return (
            f"{reasons[diagnosis]} {metric_text} · {season_status}"
            f"{suffix}"
        )


__all__ = ["OptimizationAdvisor"]
