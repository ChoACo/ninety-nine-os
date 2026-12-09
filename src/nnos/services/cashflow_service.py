"""Cashflow liquidation: tiered urgent sale and multi-channel channeling.

This service is the deterministic policy engine behind the HUD's
``🔥 급매 현금화`` tab. It only reads existing inventory, never touches source
photo folders, and writes every mutation through the ledger repositories.
"""

from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Any

from nnos.domain.entities import KST, Sku, kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, OutboxJobType, SkuState
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mappers import row_to_sku
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository

from . import RuntimeServiceMixin

URGENT_SALE_NOTICE = (
    "⚡ [신상 입고 전 72시간 창고 급매] 오후 4시 전 결제 시 당일 발송 / "
    "2벌 이상 합배송 5,000원 추가 할인\n\n"
)
SAME_DAY_TAG = "[당일발송]"

_ACTIVE_CHANNEL_STATUSES: tuple[ListingStatus, ...] = (
    ListingStatus.DRAFT,
    ListingStatus.RESERVED,
    ListingStatus.ACTIVE,
)
_BAND_CHANNELED_STATUSES: tuple[ListingStatus, ...] = (
    ListingStatus.RESERVED,
    ListingStatus.ACTIVE,
)
_CHANNEL_ORDER = {ChannelCode.BUNJANG.value: 0, ChannelCode.BAND.value: 1}
_NON_TERMINAL_STATES: tuple[SkuState, ...] = (
    SkuState.SOURCED,
    SkuState.PHOTOGRAPHED,
    SkuState.ANALYZED,
    SkuState.LISTED,
    SkuState.ROTATING,
)
_WINTER_TOKENS = (
    "겨울",
    "패딩",
    "다운",
    "구스",
    "코트",
    "자켓",
    "재킷",
    "점퍼",
    "니트",
    "스웨터",
    "후드",
    "아우터",
    "무스탕",
    "가죽자켓",
    "플리스",
    "기모",
)
_TIER_LABELS = {
    "HIGH_END": "고가",
    "MAINSTREAM": "주류",
    "NON_MAINSTREAM": "비주류",
}


def _round_1000(amount: int) -> int:
    """Round KRW to the nearest 1,000 with a hard 5,000 floor."""
    return max(5_000, ((int(amount) + 500) // 1_000) * 1_000)


def _round_ratio_krw(amount: int, numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    return max(0, (int(amount) * int(numerator) + denominator // 2) // denominator)


def _round_1000_ratio(amount: int, numerator: int, denominator: int) -> int:
    return _round_1000(_round_ratio_krw(amount, numerator, denominator))


def _fee_basis_points(rate: float) -> int:
    return max(0, min(10_000, int(round(float(rate) * 10_000))))


def _normalize_tier(value: object) -> str:
    key = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    if key in {"HIGH_END", "HIGHEND", "HIGH", "PREMIUM", "고가", "프리미엄"}:
        return "HIGH_END"
    if key in {"MAINSTREAM", "MAIN", "주류", "대중"}:
        return "MAINSTREAM"
    return "NON_MAINSTREAM"


def _discount_pct_for_tier(tier: str, policy: CashflowPolicy) -> int:
    if tier == "HIGH_END":
        return int(policy.bunjang_discount_high_pct)
    if tier == "MAINSTREAM":
        return int(policy.bunjang_discount_main_pct)
    return int(policy.bunjang_discount_low_pct)


def _date_prefix(value: object) -> str | None:
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    candidate = text[:10]
    try:
        datetime.strptime(candidate, "%Y-%m-%d")
    except ValueError:
        return None
    return candidate


def _sku_reference_date(sku: Sku) -> str | None:
    """Use the earlier of sourcing and first listing so old stock stays included."""
    candidates = [
        item
        for item in (_date_prefix(sku.sourced_at), _date_prefix(sku.first_listed_at))
        if item
    ]
    return min(candidates) if candidates else None


def _candidate_reference_date(candidate: CashflowCandidate) -> str | None:
    candidates = [
        item
        for item in (
            _date_prefix(candidate.sourced_at),
            _date_prefix(candidate.registered_at),
        )
        if item
    ]
    return min(candidates) if candidates else None


def _attribute_int(
    attributes: Mapping[str, Any], key: str, default: int = 0
) -> int:
    value = attributes.get(key)
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(float(value.strip())))
        except ValueError:
            return default
    return default


def _attribute_float(
    attributes: Mapping[str, Any], key: str, default: float = 0.0
) -> float:
    value = attributes.get(key)
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    if isinstance(value, str):
        try:
            return max(0.0, float(value.strip()))
        except ValueError:
            return default
    return default


def _is_excluded_attribute(value: object) -> bool:
    if value is True:
        return True
    return isinstance(value, str) and value.strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _shell_listing_text(size: str, brand: str, price: int) -> str:
    """Mirror ``ninety-nine-shell`` ``listing_text`` exactly."""
    identity = " ".join(
        " ".join(str(value).split())
        for value in (size, brand)
        if str(value).strip()
    )
    amount = f"{int(price):,}".replace(",", ".")
    return f"{identity}\n{amount}"


def _snap_minute_to_ten(value: object, default: int = 0) -> int:
    try:
        minute = int(value)
    except (TypeError, ValueError):
        minute = default
    minute = max(0, min(59, minute))
    return (minute // 10) * 10


def _snap_interval_to_ten(value: object, default: int = 10) -> int:
    try:
        interval = int(value)
    except (TypeError, ValueError):
        interval = default
    return max(10, (max(10, interval) // 10) * 10)


def _earliest_band_schedule(
    now_kst: datetime, *, hour: int, minute: int
) -> datetime:
    """Mirror shell ``earliest_schedule``: today if now <= slot - 40 minutes."""
    now_kst = now_kst.astimezone(KST)
    target_hour = max(0, min(23, int(hour)))
    target_minute = _snap_minute_to_ten(minute)
    target_time = time(hour=target_hour, minute=target_minute)
    candidate = datetime.combine(now_kst.date(), target_time, KST)
    while now_kst > candidate - timedelta(minutes=40):
        candidate += timedelta(days=1)
    return candidate


@dataclass(frozen=True, slots=True)
class CashflowPolicy:
    """Operator-tunable liquidation policy with loss-prevention defaults."""

    target_cash_krw: int = 400_000
    min_margin_krw: int = 5_000
    bunjang_fee_rate: float = 0.06
    tiered_mode: bool = True
    bunjang_discount_high_pct: int = 12
    bunjang_discount_main_pct: int = 18
    bunjang_discount_low_pct: int = 25
    band_extra_discount_pct: int = 5
    band_auction_ratio: float = 0.85
    cutoff_date_kst: str | None = None
    exclude_new_sourcing: bool = True
    band_daily_limit: int = 60
    band_per_account_limit: int = 30
    band_accounts: tuple[str, ...] = ("default", "slot2")
    band_start_hour_kst: int = 10
    band_start_minute_kst: int = 0
    band_interval_minutes: int = 10
    allow_below_floor: bool = False


@dataclass(frozen=True, slots=True)
class CashflowCandidate:
    """One existing SKU with its recommended liquidation prices."""

    sku_id: str
    pid: str
    title: str
    brand: str
    category: str
    size: str
    market_tier: str
    season_status: str
    sourced_at: str
    registered_at: str | None
    views: int
    likes: int
    daily_views: float
    age_days: int
    sourcing_cost_krw: int
    cost_known: bool
    current_price_krw: int
    applied_bunjang_discount_pct: int
    applied_band_discount_pct: int
    bunjang_floor_krw: int
    band_floor_krw: int
    recommended_bunjang_price_krw: int
    recommended_band_price_krw: int
    recommended_auction_start_krw: int
    expected_band_profit_krw: int | None
    expected_bunjang_profit_krw: int | None
    liquidity_score: int
    has_backup_price: bool
    active_channels: tuple[str, ...] = ()


class CashflowService:
    """Deterministic liquidation calculations and ledger mutations."""

    def __init__(
        self,
        db: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self._clock = clock or kst_now

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=KST)
        return now.astimezone(KST)

    @staticmethod
    def _resolved_cutoff(policy: CashflowPolicy, now: datetime) -> str | None:
        if not policy.exclude_new_sourcing:
            return None
        return _date_prefix(policy.cutoff_date_kst) or now.date().isoformat()

    def _load_skus(self) -> list[Sku]:
        placeholders = ", ".join("?" for _ in _NON_TERMINAL_STATES)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM skus WHERE state IN ({placeholders}) ORDER BY sku_id;",
                tuple(state.value for state in _NON_TERMINAL_STATES),
            ).fetchall()
        return [row_to_sku(row) for row in rows]

    def _active_channels_for(
        self, sku_ids: Sequence[str]
    ) -> dict[str, tuple[str, ...]]:
        if not sku_ids:
            return {}
        statuses = tuple(status.value for status in _ACTIVE_CHANNEL_STATUSES)
        channel_placeholders = ", ".join("?" for _ in statuses)
        result: dict[str, set[str]] = {}
        batch_size = 400
        with self.db.read_connection() as conn:
            for offset in range(0, len(sku_ids), batch_size):
                batch = tuple(sku_ids[offset : offset + batch_size])
                placeholders = ", ".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT sku_id, channel_code
                    FROM channel_listings
                    WHERE sku_id IN ({placeholders})
                      AND listing_status IN ({channel_placeholders});
                    """,
                    (*batch, *statuses),
                ).fetchall()
                for row in rows:
                    result.setdefault(str(row["sku_id"]), set()).add(
                        str(row["channel_code"])
                    )
        return {
            sku_id: tuple(
                sorted(channels, key=lambda code: (_CHANNEL_ORDER.get(code, 99), code))
            )
            for sku_id, channels in result.items()
        }

    def _band_channeled_sku_ids(self, sku_ids: Sequence[str]) -> set[str]:
        if not sku_ids:
            return set()
        statuses = tuple(status.value for status in _BAND_CHANNELED_STATUSES)
        placeholders = ", ".join("?" for _ in sku_ids)
        status_placeholders = ", ".join("?" for _ in statuses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT sku_id FROM channel_listings
                WHERE sku_id IN ({placeholders})
                  AND channel_code = ?
                  AND listing_status IN ({status_placeholders});
                """,
                (*sku_ids, ChannelCode.BAND.value, *statuses),
            ).fetchall()
        return {str(row["sku_id"]) for row in rows}

    def _reserved_slots_on(self, kst_date: str) -> int:
        """Count Band reservations already queued for one KST start date."""
        statuses = tuple(status.value for status in _BAND_CHANNELED_STATUSES)
        status_placeholders = ", ".join("?" for _ in statuses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT channel_payload_json FROM channel_listings
                WHERE channel_code = ?
                  AND listing_status IN ({status_placeholders});
                """,
                (ChannelCode.BAND.value, *statuses),
            ).fetchall()
        count = 0
        for row in rows:
            payload = row["channel_payload_json"]
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    continue
            if not isinstance(payload, Mapping):
                continue
            scheduled = str(payload.get("scheduled_for_kst") or "")
            if scheduled[:10] == kst_date:
                count += 1
        return count

    @staticmethod
    def _is_winter_candidate(candidate: CashflowCandidate) -> bool:
        text = f"{candidate.category} {candidate.title}".casefold()
        return any(token in text for token in _WINTER_TOKENS) or (
            candidate.season_status == "PEAK"
        )

    @staticmethod
    def _preset_matches(candidate: CashflowCandidate, preset: str) -> bool:
        key = str(preset or "ALL_EXISTING").strip().upper()
        if key == "WINTER":
            return CashflowService._is_winter_candidate(candidate)
        if key == "HIGH_MAIN":
            return candidate.market_tier in {"HIGH_END", "MAINSTREAM"}
        if key == "LOW_BUNDLE":
            return (
                candidate.market_tier == "NON_MAINSTREAM"
                and 10_000 <= candidate.current_price_krw <= 28_000
            )
        return True

    def _build_candidate(
        self,
        sku: Sku,
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
    ) -> CashflowCandidate | None:
        attributes = sku.attributes
        if _is_excluded_attribute(attributes.get("cashflow_excluded")):
            return None
        reference_date = _sku_reference_date(sku)
        if cutoff and reference_date and reference_date > cutoff:
            return None

        current_price = (
            sku.base_list_price_krw
            if sku.base_list_price_krw > 0
            else max(0, sku.band_list_price_krw)
        )
        cost = max(0, int(sku.sourcing_cost_krw))
        cost_known = cost > 0
        min_margin = int(policy.min_margin_krw)

        if cost_known:
            band_floor = _round_1000(cost + min_margin)
            fee_bp = _fee_basis_points(policy.bunjang_fee_rate)
            denominator = max(1, 10_000 - fee_bp)
            gross = (cost + min_margin) * 10_000
            bunjang_floor = _round_1000((gross + denominator // 2) // denominator)
        else:
            band_floor = max(8_000, _round_1000_ratio(current_price, 65, 100))
            bunjang_floor = max(10_000, _round_1000_ratio(current_price, 70, 100))

        tier = _normalize_tier(attributes.get("market_tier"))
        bunjang_pct = _discount_pct_for_tier(tier, policy)
        band_pct = max(
            0, min(45, bunjang_pct + int(policy.band_extra_discount_pct))
        )
        discounted_bunjang = _round_1000_ratio(current_price, 100 - bunjang_pct, 100)
        recommended_bunjang = min(
            current_price, max(bunjang_floor, discounted_bunjang)
        )
        discounted_band = _round_1000_ratio(current_price, 100 - band_pct, 100)
        recommended_band = min(
            recommended_bunjang, max(band_floor, discounted_band)
        )
        auction_bp = max(
            0, min(10_000, int(round(float(policy.band_auction_ratio) * 10_000)))
        )
        auction_raw = _round_ratio_krw(recommended_band, auction_bp, 10_000)
        recommended_auction = max(band_floor, _round_1000(auction_raw))

        fee_bp = _fee_basis_points(policy.bunjang_fee_rate)
        expected_band_profit = (
            recommended_band - cost if cost_known else None
        )
        expected_bunjang_profit = (
            _round_ratio_krw(recommended_bunjang, 10_000 - fee_bp, 10_000) - cost
            if cost_known
            else None
        )

        registered_at = attributes.get("bunjang_registered_at")
        registered = (
            str(registered_at).strip()
            if isinstance(registered_at, (str, int, float)) and str(registered_at).strip()
            else sku.first_listed_at
        )
        sourced_at = sku.sourced_at or (registered or "")
        age_anchor = _date_prefix(sourced_at) or _date_prefix(registered)
        if age_anchor:
            try:
                anchor_date = datetime.strptime(age_anchor, "%Y-%m-%d").date()
                age_days = max(0, (now.date() - anchor_date).days)
            except ValueError:
                age_days = 0
        else:
            age_days = 0

        views = _attribute_int(attributes, "bunjang_views")
        likes = _attribute_int(attributes, "bunjang_likes")
        daily_views = _attribute_float(attributes, "bunjang_daily_views")
        if daily_views <= 0:
            daily_views = _attribute_float(attributes, "daily_views")
        if daily_views <= 0 and views > 0:
            daily_views = views / max(1, age_days)

        garment_season = attributes.get("garment_season")
        stored_season = str(attributes.get("season_status") or "").strip().upper()
        season_status = (
            stored_season
            if stored_season in {"PEAK", "SHOULDER", "OFF_SEASON"}
            else season_status_for_month(garment_season, now.month)
        )
        winter_text = f"{sku.category} {sku.title}".casefold()
        winter = any(token in winter_text for token in _WINTER_TOKENS)

        views_score = min(30, views // 10)
        daily_score = min(10, int(daily_views * 2))
        likes_score = min(15, likes)
        if season_status == "PEAK" or winter:
            season_score = 25
        elif season_status == "SHOULDER":
            season_score = 12
        else:
            season_score = 4
        tier_score = {"HIGH_END": 12, "MAINSTREAM": 8}.get(tier, 4)
        if current_price >= 50_000:
            price_score = 8
        elif current_price >= 30_000:
            price_score = 6
        elif current_price >= 15_000:
            price_score = 4
        else:
            price_score = 2
        liquidity_score = min(
            100,
            views_score
            + daily_score
            + likes_score
            + season_score
            + min(20, tier_score + price_score),
        )

        backup = attributes.get("cashflow_backup")
        return CashflowCandidate(
            sku_id=sku.sku_id,
            pid=str(attributes.get("bunjang_pid") or sku.sku_code),
            title=sku.title,
            brand=sku.brand,
            category=sku.category,
            size=sku.size,
            market_tier=tier,
            season_status=season_status,
            sourced_at=sourced_at,
            registered_at=registered,
            views=views,
            likes=likes,
            daily_views=daily_views,
            age_days=age_days,
            sourcing_cost_krw=cost,
            cost_known=cost_known,
            current_price_krw=current_price,
            applied_bunjang_discount_pct=bunjang_pct,
            applied_band_discount_pct=band_pct,
            bunjang_floor_krw=bunjang_floor,
            band_floor_krw=band_floor,
            recommended_bunjang_price_krw=recommended_bunjang,
            recommended_band_price_krw=recommended_band,
            recommended_auction_start_krw=recommended_auction,
            expected_band_profit_krw=expected_band_profit,
            expected_bunjang_profit_krw=expected_bunjang_profit,
            liquidity_score=liquidity_score,
            has_backup_price=isinstance(backup, Mapping) and bool(backup),
            active_channels=(),
        )

    def list_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
        limit: int = 500,
    ) -> list[CashflowCandidate]:
        """List existing inventory only, excluding new sourcing at the cutoff."""
        active_policy = policy or CashflowPolicy()
        now = self._now()
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates: list[CashflowCandidate] = []
        for sku in self._load_skus():
            candidate = self._build_candidate(sku, active_policy, now, cutoff)
            if candidate is None:
                continue
            if not self._preset_matches(candidate, preset):
                continue
            candidates.append(candidate)
        candidates.sort(
            key=lambda item: (-item.liquidity_score, -item.age_days, item.sku_id)
        )
        if str(preset or "").strip().upper() == "TOP20":
            candidates = candidates[:20]
        if limit > 0:
            candidates = candidates[:limit]
        channels = self._active_channels_for([item.sku_id for item in candidates])
        return [
            replace(item, active_channels=channels.get(item.sku_id, ()))
            for item in candidates
        ]

    def update_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        if isinstance(cost_krw, bool) or not isinstance(cost_krw, int):
            raise TypeError("sourcing cost must be an integer KRW")
        if cost_krw < 0:
            raise ValueError("sourcing cost must be >= 0")
        skus = SkuRepository(self.db)
        sku = skus.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        skus.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            sourcing_cost_krw=cost_krw,
        )

    @staticmethod
    def _coerce_candidates(
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
        *,
        service: CashflowService,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        resolved: list[CashflowCandidate] = []
        unresolved: list[dict[str, str]] = []
        by_id: dict[str, CashflowCandidate] | None = None
        for item in items:
            if isinstance(item, CashflowCandidate):
                resolved.append(item)
                continue
            sku_id = (
                str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            if not sku_id:
                unresolved.append({"sku_id": "", "reason": "SKU 식별자가 없습니다."})
                continue
            if by_id is None:
                by_id = {
                    candidate.sku_id: candidate
                    for candidate in service.list_candidates(
                        "ALL_EXISTING", policy, limit=10_000
                    )
                }
            candidate = by_id.get(sku_id)
            if candidate is None:
                unresolved.append(
                    {"sku_id": sku_id, "reason": "기존 재고 대상이 아닙니다."}
                )
                continue
            resolved.append(candidate)
        del policy, now, cutoff
        return resolved, unresolved

    @staticmethod
    def _sku_is_excluded(sku: Sku, cutoff: str | None) -> bool:
        if _is_excluded_attribute(sku.attributes.get("cashflow_excluded")):
            return True
        reference = _sku_reference_date(sku)
        return bool(cutoff and reference and reference > cutoff)

    @staticmethod
    def _classify_candidates(
        candidates: Sequence[CashflowCandidate], cutoff: str | None
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        allowed: list[CashflowCandidate] = []
        blocked: list[dict[str, str]] = []
        for candidate in candidates:
            reference = _candidate_reference_date(candidate)
            if cutoff and reference and reference > cutoff:
                blocked.append(
                    {
                        "sku_id": candidate.sku_id,
                        "reason": "신규 사입 컷오프 이후 상품입니다.",
                    }
                )
                continue
            allowed.append(candidate)
        return allowed, blocked

    def _resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        candidates, unresolved = self._coerce_candidates(
            items, policy, now, cutoff, service=self
        )
        allowed, blocked = self._classify_candidates(candidates, cutoff)
        return allowed, [*blocked, *unresolved]

    def apply_bunjang_urgent_prices(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
    ) -> dict[str, Any]:
        active_policy = policy or CashflowPolicy()
        now = self._now()
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates, excluded = self._resolve_candidates(
            items, active_policy, now, cutoff
        )
        skus = SkuRepository(self.db)
        applied: list[str] = []
        blocked: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        with self.db.write_transaction():
            for candidate in candidates:
                sku = skus.get_sku(candidate.sku_id)
                if sku is None:
                    failed.append(
                        {"sku_id": candidate.sku_id, "error": "SKU를 찾을 수 없습니다."}
                    )
                    continue
                if self._sku_is_excluded(sku, cutoff):
                    excluded.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "신규 사입 컷오프 또는 수동 제외 상품입니다.",
                        }
                    )
                    continue
                price = candidate.recommended_bunjang_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": "번개 급매가가 양의 정수 KRW가 아닙니다.",
                        }
                    )
                    continue
                if not allow_below_floor and price < candidate.bunjang_floor_krw:
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": (
                                f"최저 방어가 {candidate.bunjang_floor_krw:,}원 미만"
                            ),
                            "price_krw": price,
                            "floor_krw": candidate.bunjang_floor_krw,
                        }
                    )
                    continue

                attributes = dict(sku.attributes)
                if not isinstance(attributes.get("cashflow_backup"), Mapping):
                    attributes["cashflow_backup"] = {
                        "base_list_price_krw": sku.base_list_price_krw,
                        "title": sku.title,
                        "description": sku.description,
                        "saved_at": now.isoformat(timespec="seconds"),
                    }
                title = sku.title
                if add_same_day_tag and not title.startswith(SAME_DAY_TAG):
                    title = f"{SAME_DAY_TAG} {title}".strip()
                description = sku.description
                if (
                    add_bundle_notice
                    and URGENT_SALE_NOTICE not in description
                ):
                    description = f"{URGENT_SALE_NOTICE}{description}"
                attributes["bunjang_sync_dirty"] = True
                dirty_raw = attributes.get("bunjang_dirty_fields", [])
                dirty_fields = (
                    [str(field) for field in dirty_raw]
                    if isinstance(dirty_raw, list)
                    else []
                )
                for field in ("price", "title", "description"):
                    if field not in dirty_fields:
                        dirty_fields.append(field)
                attributes["bunjang_dirty_fields"] = dirty_fields
                try:
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        base_list_price_krw=price,
                        title=title,
                        description=description,
                        attributes=attributes,
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                else:
                    applied.append(sku.sku_id)

        return {
            "applied_count": len(applied),
            "applied_sku_ids": applied,
            "blocked_count": len(blocked),
            "blocked": blocked,
            "failed_count": len(failed),
            "failed": failed,
            "excluded_count": len(excluded),
            "excluded": excluded,
        }

    def restore_bunjang_backup_prices(
        self, sku_ids: Sequence[str]
    ) -> dict[str, Any]:
        skus = SkuRepository(self.db)
        restored: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        with self.db.write_transaction():
            for sku_id in dict.fromkeys(str(item) for item in sku_ids if str(item)):
                sku = skus.get_sku(sku_id)
                if sku is None:
                    failed.append({"sku_id": sku_id, "error": "SKU를 찾을 수 없습니다."})
                    continue
                backup = sku.attributes.get("cashflow_backup")
                if not isinstance(backup, Mapping):
                    skipped.append(
                        {"sku_id": sku_id, "reason": "급매 백업이 없습니다."}
                    )
                    continue
                fields: dict[str, object] = {}
                dirty_fields: list[str] = []
                price = backup.get("base_list_price_krw")
                if (
                    isinstance(price, int)
                    and not isinstance(price, bool)
                    and price > 0
                ):
                    fields["base_list_price_krw"] = price
                    dirty_fields.append("price")
                title = backup.get("title")
                if isinstance(title, str):
                    fields["title"] = title
                    dirty_fields.append("title")
                description = backup.get("description")
                if isinstance(description, str):
                    fields["description"] = description
                    dirty_fields.append("description")
                if not fields:
                    skipped.append(
                        {"sku_id": sku_id, "reason": "복원할 백업 값이 없습니다."}
                    )
                    continue
                attributes = dict(sku.attributes)
                attributes["bunjang_sync_dirty"] = True
                existing_raw = attributes.get("bunjang_dirty_fields", [])
                existing = (
                    [str(field) for field in existing_raw]
                    if isinstance(existing_raw, list)
                    else []
                )
                for field in dirty_fields:
                    if field not in existing:
                        existing.append(field)
                attributes["bunjang_dirty_fields"] = existing
                attributes["cashflow_restored_at"] = self._now().isoformat(
                    timespec="seconds"
                )
                fields["attributes"] = attributes
                try:
                    skus.update_sku(
                        sku_id,
                        expected_lock_version=sku.lock_version,
                        **fields,
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                else:
                    restored.append(sku_id)
        return {
            "restored_count": len(restored),
            "restored_sku_ids": restored,
            "skipped_count": len(skipped),
            "skipped": skipped,
            "failed_count": len(failed),
            "failed": failed,
        }

    @staticmethod
    def _band_copy_body(
        candidate: CashflowCandidate,
        mode: str,
        *,
        band_price: int,
    ) -> str:
        key = str(mode or "SHELL").strip().upper()
        if key in {"SHELL", "DEFAULT", "SIMPLE"}:
            return _shell_listing_text(
                candidate.size, candidate.brand, band_price
            )
        if key == "SAFE_AUCTION":
            return (
                "🛡 노손해 안심 시작가 경매\n"
                f"{candidate.brand} {candidate.title} / {candidate.size}\n"
                f"시작가 ₩{band_price:,} (하한 ₩{candidate.band_floor_krw:,})\n"
                "댓글로 입찰해 주세요."
            ).strip()
        if key == "BUNDLE":
            return (
                "📦 비주류 골라담기\n"
                f"{candidate.brand} {candidate.title} / {candidate.size}\n"
                f"급매가 ₩{band_price:,} · 2벌 이상 합배송 할인"
            ).strip()
        return (
            "🔥 [신상 입고 전 72시간 창고 급매]\n"
            f"{candidate.brand} {candidate.title} / {candidate.size}\n"
            f"정상가 ₩{candidate.current_price_krw:,} → 급매가 ₩{band_price:,}\n"
            "무배 · 계좌이체 선입금"
        ).strip()

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
        now_kst: datetime | None = None,
    ) -> dict[str, Any]:
        active_policy = policy or CashflowPolicy()
        now = (now_kst or self._now())
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates, excluded = self._resolve_candidates(
            items, active_policy, now, cutoff
        )
        candidates = sorted(
            dict.fromkeys(candidates),
            key=lambda item: (-item.liquidity_score, item.sku_id),
        )
        if not candidates:
            return {
                "queued_count": 0,
                "already_channeled": [],
                "blocked": excluded,
                "blocked_count": len(excluded),
                "failed": [],
                "failed_count": 0,
                "excluded_count": len(excluded),
                "days_span": 0,
                "round_capacity": 0,
                "band_interval_minutes": _snap_interval_to_ten(
                    active_policy.band_interval_minutes
                ),
                "first_scheduled_kst": None,
                "last_scheduled_kst": None,
                "queued": [],
            }

        accounts = tuple(
            account
            for account in active_policy.band_accounts
            if str(account).strip()
        ) or ("default",)
        per_account = max(1, int(active_policy.band_per_account_limit))
        requested_round_limit = max(1, int(active_policy.band_daily_limit))
        round_capacity = min(
            requested_round_limit, per_account * len(accounts)
        )
        interval = _snap_interval_to_ten(active_policy.band_interval_minutes)
        base_start = _earliest_band_schedule(
            now,
            hour=active_policy.band_start_hour_kst,
            minute=active_policy.band_start_minute_kst,
        )
        already_channeled = sorted(
            self._band_channeled_sku_ids([item.sku_id for item in candidates])
        )
        already_set = set(already_channeled)
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        outbox = OutboxRepository(self.db)
        queued: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = [dict(item) for item in excluded]
        failed: list[dict[str, str]] = []
        schedule_index = self._reserved_slots_on(base_start.date().isoformat())
        with self.db.write_transaction():
            for candidate in candidates:
                if candidate.sku_id in already_set:
                    continue
                sku = skus.get_sku(candidate.sku_id)
                if sku is None:
                    failed.append(
                        {"sku_id": candidate.sku_id, "error": "SKU를 찾을 수 없습니다."}
                    )
                    continue
                if self._sku_is_excluded(sku, cutoff):
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "신규 사입 컷오프 또는 수동 제외 상품입니다.",
                        }
                    )
                    continue
                price = candidate.recommended_band_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": "밴드 급매가가 양의 정수 KRW가 아닙니다.",
                        }
                    )
                    continue
                if not allow_below_floor and price < candidate.band_floor_krw:
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": (
                                f"밴드 최저 방어가 {candidate.band_floor_krw:,}원 미만"
                            ),
                            "price_krw": price,
                            "floor_krw": candidate.band_floor_krw,
                        }
                    )
                    continue

                day_offset = schedule_index // round_capacity
                slot_in_round = schedule_index % round_capacity
                account_slot = slot_in_round // per_account
                account_index = min(account_slot, len(accounts) - 1)
                account_id = str(accounts[account_index])
                # Shell accepts reservations on a 10-minute grid; a full round
                # starts together at the operator-selected KST slot and overflow
                # rolls to the same slot on the next day.
                scheduled = base_start + timedelta(days=day_offset)
                body = self._band_copy_body(
                    candidate, mode, band_price=price
                )
                scheduled_text = scheduled.isoformat(timespec="seconds")
                try:
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        band_list_price_krw=price,
                    )
                    payload: dict[str, Any] = {
                        "price_krw": price,
                        "scheduled_for_kst": scheduled_text,
                        "title": sku.title,
                        "body": body,
                        "extra_payload": {
                            "cashflow_sale": True,
                            "cashflow_mode": str(mode or "SHELL").upper(),
                            "band_interval_minutes": interval,
                        },
                    }
                    listing = listings.create_listing(
                        sku_id=sku.sku_id,
                        channel_code=ChannelCode.BAND,
                        account_id=account_id,
                        listed_price_krw=price,
                        listing_status=ListingStatus.RESERVED,
                        channel_payload=payload,
                    )
                    outbox.enqueue(
                        idempotency_key=(
                            f"cashflow-band:{mode}:{sku.sku_id}:"
                            f"{scheduled_text[:10]}"
                        ),
                        job_type=OutboxJobType.PUBLISH,
                        sku_id=sku.sku_id,
                        listing_id=listing.listing_id,
                        channel_code=ChannelCode.BAND,
                        account_id=account_id,
                        payload=payload,
                        available_at=scheduled_text,
                        now=now.isoformat(timespec="seconds"),
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
                queued.append(
                    {
                        "sku_id": sku.sku_id,
                        "account_id": account_id,
                        "price_krw": price,
                        "scheduled_for_kst": scheduled_text,
                        "listing_id": listing.listing_id,
                        "title": sku.title,
                        "body": body,
                        "mode": str(mode or "SHELL").upper(),
                    }
                )
                schedule_index += 1

        if queued:
            first_scheduled = queued[0]["scheduled_for_kst"]
            last_scheduled = max(item["scheduled_for_kst"] for item in queued)
            dates = {
                datetime.fromisoformat(item["scheduled_for_kst"]).date()
                for item in queued
            }
            days_span = (max(dates) - min(dates)).days + 1
        else:
            first_scheduled = None
            last_scheduled = None
            days_span = 0
        return {
            "queued_count": len(queued),
            "already_channeled": already_channeled,
            "blocked": blocked,
            "blocked_count": len(blocked),
            "failed": failed,
            "failed_count": len(failed),
            "excluded_count": len(excluded),
            "days_span": days_span,
            "round_capacity": round_capacity,
            "band_interval_minutes": interval,
            "first_scheduled_kst": first_scheduled,
            "last_scheduled_kst": last_scheduled,
            "queued": queued,
        }

    def build_band_copy_text(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
        deadline_text: str = "금요일 자정",
        bundle_2_price: int = 32_000,
        bundle_3_price: int = 45_000,
    ) -> str:
        key = str(mode or "URGENT_SALE").strip().upper()
        ordered = sorted(
            items, key=lambda item: (-item.liquidity_score, item.sku_id)
        )
        if key == "SAFE_AUCTION":
            lines = [
                "🛡 노손해 안심 시작가 타임 경매",
                f"{deadline_text} 마감 · 댓글 입찰",
                "",
            ]
            for index, item in enumerate(ordered, start=1):
                lines.append(
                    f"{index}. {item.brand} {item.title} / {item.size}"
                )
                lines.append(
                    f"   시작가 ₩{item.recommended_auction_start_krw:,} "
                    f"(하한 ₩{item.band_floor_krw:,})"
                )
            lines.extend(["", "※ 입찰은 댓글로만 진행합니다."])
            return "\n".join(lines)
        if key == "BUNDLE":
            lines = [
                "📦 비주류 골라담기 세트",
                f"2벌 ₩{bundle_2_price:,} / 3벌 ₩{bundle_3_price:,} · 무배",
                "",
            ]
            for index, item in enumerate(ordered, start=1):
                lines.append(
                    f"{index}. {item.brand} {item.title} / {item.size} "
                    f"· ₩{item.recommended_band_price_krw:,}"
                )
            lines.extend(["", f"※ {deadline_text} 마감 · 계좌이체 선입금"])
            return "\n".join(lines)
        lines = [
            "🔥 신상 입고 전 72시간 창고 급매전",
            f"{deadline_text} 마감 · 무배 · 계좌이체 선입금",
            "",
        ]
        for index, item in enumerate(ordered, start=1):
            lines.append(f"{index}. {item.brand} {item.title} / {item.size}")
            lines.append(
                f"   정상가 ₩{item.current_price_krw:,} → "
                f"급매가 ₩{item.recommended_band_price_krw:,}"
            )
        lines.extend(
            [
                "",
                "※ 2벌 이상 합배송 5,000원 추가 할인",
            ]
        )
        return "\n".join(lines)


class CashflowServiceMixin(RuntimeServiceMixin):
    """Runtime facade methods for the cashflow liquidation tab."""

    def list_cashflow_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_candidates(preset, policy)

    def update_cashflow_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        CashflowService(self.db).update_sourcing_cost(sku_id, cost_krw)

    def apply_and_push_bunjang_urgent(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        push_remote: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        local = service.apply_bunjang_urgent_prices(
            items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            policy=policy,
        )
        pushed: dict[str, Any] | None = None
        if push_remote and local["applied_sku_ids"]:
            pushed = self.push_bunjang_updates(
                list(local["applied_sku_ids"]),
                progress_callback=progress_callback,
            )
        applied_ids = (
            list(pushed.get("applied_sku_ids", ()))
            if pushed is not None
            else list(local["applied_sku_ids"])
        )
        push_failed = int(pushed.get("failed_count", 0)) if pushed else 0
        return {
            "applied_count": len(applied_ids),
            "applied_sku_ids": applied_ids,
            "local_applied_count": int(local["applied_count"]),
            "local_applied_sku_ids": list(local["applied_sku_ids"]),
            "blocked_count": int(local["blocked_count"]),
            "blocked": local["blocked"],
            "excluded_count": int(local["excluded_count"]),
            "excluded": local["excluded"],
            "failed_count": int(local["failed_count"]) + push_failed,
            "local_failed": local["failed"],
            "pushed": pushed is not None,
            "push": pushed,
        }

    def restore_and_push_bunjang_backup(
        self,
        sku_ids: Sequence[str],
        *,
        push_remote: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        local = CashflowService(self.db).restore_bunjang_backup_prices(sku_ids)
        pushed: dict[str, Any] | None = None
        if push_remote and local["restored_sku_ids"]:
            pushed = self.push_bunjang_updates(
                list(local["restored_sku_ids"]),
                progress_callback=progress_callback,
            )
        return {
            **local,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
    ) -> dict[str, Any]:
        return CashflowService(self.db).enqueue_band_channeling_reservations(
            items,
            mode=mode,
            allow_below_floor=allow_below_floor,
            policy=policy,
        )

    def execute_full_cashflow_channeling(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        band_mode: str = "SHELL",
        allow_below_floor: bool = False,
        push_bunjang: bool = True,
        enqueue_band: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        bunjang_result = self.apply_and_push_bunjang_urgent(
            items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            push_remote=push_bunjang,
            policy=policy,
            progress_callback=progress_callback,
        )
        band_result: dict[str, Any] | None = None
        if enqueue_band:
            band_result = self.enqueue_band_channeling_reservations(
                items,
                mode=band_mode,
                allow_below_floor=allow_below_floor,
                policy=policy,
            )
        band_queued_ids = (
            [str(item.get("sku_id", "")) for item in band_result.get("queued", ())]
            if band_result is not None
            else []
        )
        changed_ids = list(
            dict.fromkeys([*bunjang_result["local_applied_sku_ids"], *band_queued_ids])
        )
        return {
            "requested_count": len(items),
            "bunjang_applied_count": int(bunjang_result["applied_count"]),
            "bunjang_local_applied_count": int(
                bunjang_result["local_applied_count"]
            ),
            "bunjang_failed_count": int(bunjang_result["failed_count"]),
            "bunjang_blocked_count": int(bunjang_result["blocked_count"]),
            "band_queued_count": (
                int(band_result["queued_count"]) if band_result is not None else 0
            ),
            "band_already_channeled_count": (
                len(band_result["already_channeled"])
                if band_result is not None
                else 0
            ),
            "band_blocked_count": (
                int(band_result.get("blocked_count", 0))
                if band_result is not None
                else 0
            ),
            "band_failed_count": (
                int(band_result.get("failed_count", 0))
                if band_result is not None
                else 0
            ),
            "band_days_span": (
                int(band_result.get("days_span", 0))
                if band_result is not None
                else 0
            ),
            "band_first_scheduled_kst": (
                band_result.get("first_scheduled_kst")
                if band_result is not None
                else None
            ),
            "band_last_scheduled_kst": (
                band_result.get("last_scheduled_kst")
                if band_result is not None
                else None
            ),
            "skus_changed": changed_ids,
            "bunjang": bunjang_result,
            "band": band_result,
        }

    def build_band_urgent_copy(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
    ) -> str:
        return CashflowService(self.db).build_band_copy_text(items, mode=mode)


__all__ = [
    "CashflowCandidate",
    "CashflowPolicy",
    "CashflowService",
    "CashflowServiceMixin",
    "SAME_DAY_TAG",
    "URGENT_SALE_NOTICE",
]
