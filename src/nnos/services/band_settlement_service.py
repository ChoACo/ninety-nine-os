"""Buyer-level settlement helpers for confirmed BAND sales."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_UNKNOWN_BUYER = "미확인 낙찰자"
_ANY_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9._%+-])@([^\s@,:]+)")
_BID_PATTERN = re.compile(
    r"@([^\s@,:]+)\s*(?:[:：]?\s*)"
    r"(\d{1,3}(?:,\d{3})*|\d{1,3})(\s*천)?(?!\d)"
)


@dataclass(frozen=True, slots=True)
class BandSettlementItem:
    """A confirmed BAND sale included in a buyer settlement."""

    post_uid: str
    post_url: str
    title: str
    sold_price_krw: int
    posted_date: str
    sku_code: str


@dataclass(frozen=True, slots=True)
class BuyerSettlementGroup:
    """All confirmed items and payment amounts for one BAND buyer."""

    buyer_nickname: str
    items: tuple[BandSettlementItem, ...]
    item_count: int
    subtotal_krw: int
    shipping_fee_krw: int
    total_krw: int
    notice_text: str


def extract_winner_nickname(
    comments_summary: str,
    sold_price_krw: int | None = None,
    explicit_buyer: str = "",
) -> str:
    """Extract the winning commenter, preferring a trusted explicit buyer."""
    explicit = str(explicit_buyer or "").strip().lstrip("@").strip()
    if explicit:
        return explicit

    bids: list[tuple[str, int]] = []
    for match in _BID_PATTERN.finditer(str(comments_summary or "")):
        nickname = match.group(1).strip()
        raw_amount = match.group(2).replace(",", "")
        amount = int(raw_amount)
        if match.group(3) or amount < 1_000:
            amount *= 1_000
        if nickname and amount > 0:
            bids.append((nickname, amount))

    if not bids:
        mentions = _ANY_MENTION_PATTERN.findall(str(comments_summary or ""))
        if mentions:
            return mentions[-1].strip()
        return _UNKNOWN_BUYER
    if sold_price_krw is not None:
        matching = [bid for bid in bids if bid[1] == int(sold_price_krw)]
        if matching:
            return matching[-1][0]
    # BAND comments can be displayed in either chronological or summary order;
    # highest bid wins, and the last matching comment breaks ties.
    highest = max(amount for _nickname, amount in bids)
    return next(nickname for nickname, amount in reversed(bids) if amount == highest)


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _confirmed_row(row: Mapping[str, Any]) -> bool:
    return bool(row.get("is_sold") or row.get("confirmed"))


def _notice_text(
    buyer_nickname: str,
    items: Sequence[BandSettlementItem],
    subtotal_krw: int,
    shipping_fee_krw: int,
    total_krw: int,
    store_name: str,
) -> str:
    lines = [f"@{buyer_nickname}님 낙찰 감사드립니다!", "낙찰 상품"]
    for item in items:
        lines.append(f"- {item.title} · {item.sold_price_krw:,}원")
    lines.extend(
        (
            f"상품 합계: {subtotal_krw:,}원",
            f"배송비: {shipping_fee_krw:,}원",
            f"총 입금액: {total_krw:,}원",
        )
    )
    store = str(store_name or "").strip()
    if store:
        # Keep the isolated Damine store free of any Ninety-Nine signature.
        if "다미네" in store or store.casefold() == "damine":
            lines.append("다미네옷가게")
        else:
            lines.append(store)
    return "\n".join(lines)


def build_buyer_settlement_groups(
    rows: Sequence[Mapping[str, Any]],
    *,
    shipping_fee_krw: int = 3_500,
    free_shipping_threshold_krw: int = 70_000,
    store_name: str = "",
) -> tuple[BuyerSettlementGroup, ...]:
    """Group confirmed sales by buyer and calculate combined shipping."""
    fee = max(0, int(shipping_fee_krw))
    threshold = max(0, int(free_shipping_threshold_krw))
    grouped: dict[str, list[BandSettlementItem]] = {}

    for row in rows:
        if not _confirmed_row(row):
            continue
        price = _safe_int(row.get("sold_price_krw"))
        if price <= 0:
            continue
        nickname = extract_winner_nickname(
            str(row.get("comments_summary") or ""),
            price,
            str(row.get("buyer_nickname") or row.get("explicit_buyer") or ""),
        )
        item = BandSettlementItem(
            post_uid=str(row.get("post_uid") or ""),
            post_url=str(row.get("post_url") or ""),
            title=str(row.get("title") or "상품명 미상"),
            sold_price_krw=price,
            posted_date=str(row.get("posted_date") or row.get("posted_at") or "")[:10],
            sku_code=str(row.get("sku_code") or row.get("matched_sku_id") or ""),
        )
        grouped.setdefault(nickname, []).append(item)

    result: list[BuyerSettlementGroup] = []
    for nickname in sorted(grouped, key=str.casefold):
        items = tuple(grouped[nickname])
        subtotal = sum(item.sold_price_krw for item in items)
        shipping = 0 if subtotal >= threshold else fee
        total = subtotal + shipping
        result.append(
            BuyerSettlementGroup(
                buyer_nickname=nickname,
                items=items,
                item_count=len(items),
                subtotal_krw=subtotal,
                shipping_fee_krw=shipping,
                total_krw=total,
                notice_text=_notice_text(
                    nickname, items, subtotal, shipping, total, store_name
                ),
            )
        )
    return tuple(result)


def build_settlement_summary_text(
    groups: Sequence[BuyerSettlementGroup],
) -> str:
    """Render all buyer settlements into copyable plain text."""
    if not groups:
        return "정산 대상 낙찰 상품이 없습니다."
    lines = ["밴드 낙찰자별 합배송 정산표"]
    for group in groups:
        lines.extend(
            (
                "",
                f"@{group.buyer_nickname} · {group.item_count}건",
                *(f"- {item.title} · {item.sold_price_krw:,}원" for item in group.items),
                f"상품 합계 {group.subtotal_krw:,}원 · "
                f"배송비 {group.shipping_fee_krw:,}원 · "
                f"총 입금액 {group.total_krw:,}원",
            )
        )
    return "\n".join(lines)
