"""Pure domain winner nickname extraction from BAND comment summaries."""

from __future__ import annotations

import re

_UNKNOWN_BUYER = "미확인 낙찰자"
_ANY_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9._%+-])@([^\s@,:]+)")
_BID_PATTERN = re.compile(
    r"@([^\s@,:]+)\s*(?:[:：]?\s*)"
    r"(\d{1,3}(?:,\d{3})*|\d{1,3})(\s*천)?(?!\d)"
)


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
    highest = max(amount for _nickname, amount in bids)
    return next(nickname for nickname, amount in reversed(bids) if amount == highest)


__all__ = ["extract_winner_nickname"]
