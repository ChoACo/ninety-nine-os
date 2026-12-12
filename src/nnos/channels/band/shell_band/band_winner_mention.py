"""Post winner acknowledgements to confirmed BAND auction posts."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WinnerMentionTarget:
    post_uid: str
    post_url: str
    title: str
    buyer_nickname: str
    winning_price_krw: int


@dataclass(frozen=True, slots=True)
class WinnerMentionResult:
    post_url: str
    buyer_nickname: str
    winning_price_krw: int
    mention_selected: bool
    status: Literal["POSTED", "SKIPPED", "FAILED"]
    error: str = ""


def assert_damine_leader_scope(store_profile_id: str, account_id: str) -> None:
    """Hard boundary for the Damine store's account-1 leader operation."""
    if store_profile_id != "damine" or account_id != "default":
        raise PermissionError(
            "낙찰자 @멘션 댓글 등록은 다미네옷가게 계정 1(리더) 전용입니다."
        )


def _price_from_row(row: Mapping[str, Any]) -> int:
    value = row.get("winning_price_krw", row.get("sold_price_krw", 0))
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def build_winner_mention_targets(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[WinnerMentionTarget, ...]:
    """Build mention targets from confirmed rows with a known buyer and price."""
    from nnos.services.band_settlement_service import extract_winner_nickname

    targets: list[WinnerMentionTarget] = []
    for row in rows:
        status = str(row.get("status_label") or "")
        if not (
            row.get("confirmed")
            or row.get("is_sold")
            or status in {"낙찰 확정", "판매확정 완료"}
        ):
            continue
        price = _price_from_row(row)
        if price <= 0:
            continue
        nickname = extract_winner_nickname(
            str(row.get("comments_summary") or row.get("winning_or_last_comment") or ""),
            sold_price_krw=price,
            explicit_buyer=str(
                row.get("buyer_nickname") or row.get("explicit_buyer") or ""
            ),
        )
        if nickname == "미확인 낙찰자":
            continue
        targets.append(
            WinnerMentionTarget(
                post_uid=str(row.get("post_uid") or ""),
                post_url=str(row.get("post_url") or ""),
                title=str(row.get("title") or row.get("matched_sku_title") or "상품명 미상"),
                buyer_nickname=nickname,
                winning_price_krw=price,
            )
        )
    return tuple(targets)


def format_winner_mention_comment(buyer_nickname: str, winning_price_krw: int) -> str:
    """Format a short Damine-only acknowledgement without other-store branding."""
    return f"@{buyer_nickname} {winning_price_krw:,}원 낙찰 축하드립니다!"


def _first_visible_editor(page: Any) -> Any:
    selectors = (
        '[data-viewname="DPostCommentMainView"] textarea',
        '[data-viewname="DPostCommentMainView"] [contenteditable="true"]',
        'textarea[placeholder*="댓글"]',
        '[contenteditable="true"][aria-label*="댓글"]',
        "textarea",
        '[contenteditable="true"]',
    )
    for selector in selectors:
        matches = page.locator(selector)
        for index in range(matches.count()):
            editor = matches.nth(index)
            if editor.is_visible() and editor.is_enabled():
                return editor
    raise RuntimeError("밴드 댓글 입력창을 찾을 수 없습니다.")


def _select_mention_suggestion(page: Any, nickname: str) -> bool:
    """Click an exact nickname in the visible autocomplete popup if it appears."""
    selectors = (
        "[role='listbox'] [role='option']",
        "[role='option']",
        ".mentionLayer li",
        ".mentionList li",
        ".suggestList li",
        ".autocomplete li",
    )
    for selector in selectors:
        options = page.locator(selector)
        for index in range(options.count()):
            option = options.nth(index)
            if not option.is_visible():
                continue
            text = " ".join(option.inner_text().split()).lstrip("@")
            if text == nickname or text.startswith(f"{nickname} "):
                option.click()
                return True

    # BAND may render the popup without semantic option roles. Require an exact,
    # visible match and prefer the last instance, which is the newly opened list.
    for label in (f"@{nickname}", nickname):
        matches = page.get_by_text(label, exact=True)
        for index in reversed(range(matches.count())):
            match = matches.nth(index)
            if not match.is_visible():
                continue
            popup_item = match.locator(
                "xpath=ancestor::*[@role='option' or @role='listbox' or "
                "contains(@class,'mention') or contains(@class,'suggest') or "
                "contains(@class,'autoComplete')][1]"
            )
            if popup_item.count():
                popup_item.first.click()
                return True
    return False


def _comment_submit_button(page: Any, editor: Any) -> Any:
    form = editor.locator("xpath=ancestor::form[1]")
    scopes = (form.first, page) if form.count() else (page,)
    for label in ("등록", "댓글 등록", "게시"):
        for scope in scopes:
            buttons = scope.get_by_role("button", name=label, exact=True)
            for index in range(buttons.count()):
                button = buttons.nth(index)
                if button.is_visible() and button.is_enabled():
                    return button
    raise RuntimeError("밴드 댓글 등록 버튼을 찾을 수 없습니다.")


def post_winner_mention_comment(
    page: Any, target: WinnerMentionTarget
) -> WinnerMentionResult:
    """Navigate to one post, select the real BAND mention when available, and post."""
    mention_selected = False
    try:
        parts = urlsplit(target.post_url)
        if (
            parts.scheme not in {"http", "https"}
            or (parts.hostname or "").casefold() not in {"band.us", "www.band.us"}
        ):
            raise ValueError("밴드 게시물 URL이 올바르지 않습니다.")
        page.goto(target.post_url, wait_until="domcontentloaded")
        editor = _first_visible_editor(page)
        editor.click()
        editor.fill(f"@{target.buyer_nickname}")
        try:
            page.wait_for_timeout(700)
        except Exception:
            pass
        mention_selected = _select_mention_suggestion(page, target.buyer_nickname)
        editor = _first_visible_editor(page)
        editor.press("End")
        editor.type(
            f" {target.winning_price_krw:,}원 낙찰 축하드립니다!",
            delay=15,
        )
        _comment_submit_button(page, editor).click()
        return WinnerMentionResult(
            target.post_url,
            target.buyer_nickname,
            target.winning_price_krw,
            mention_selected,
            "POSTED",
        )
    except Exception as exc:
        logger.warning("BAND winner comment failed for %s", target.post_url, exc_info=True)
        return WinnerMentionResult(
            target.post_url,
            target.buyer_nickname,
            target.winning_price_krw,
            mention_selected,
            "FAILED",
            f"{type(exc).__name__}: {exc}",
        )


def _default_page_poster(
    target: WinnerMentionTarget, *, background: bool
) -> WinnerMentionResult:
    from nnos.channels.band.shell_band.band_accounts import BandAccounts
    from nnos.channels.band.shell_band.band_session import acquire_band_page

    accounts = BandAccounts()
    account = next((item for item in accounts.load() if item.id == "default"), None)
    if account is None:
        raise RuntimeError("밴드 계정 1 프로필을 찾을 수 없습니다.")
    session = accounts.session(account)
    state = session.open(background=background)
    if not state.get("connected"):
        raise RuntimeError("밴드 계정 1 전용 Chrome 연결을 확인하지 못했습니다.")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(state["endpoint"])
        try:
            page = acquire_band_page(browser.contexts[0], target.post_url)
            page.set_default_timeout(15_000)
            return post_winner_mention_comment(page, target)
        finally:
            browser.close()


def post_winner_mentions_batch(
    targets: Sequence[WinnerMentionTarget],
    *,
    store_profile_id: str,
    account_id: str = "default",
    page_poster: Callable[[WinnerMentionTarget], WinnerMentionResult] | None = None,
    background: bool = False,
) -> tuple[WinnerMentionResult, ...]:
    """Post sequentially after validating the immutable store/account boundary."""
    assert_damine_leader_scope(store_profile_id, account_id)
    results: list[WinnerMentionResult] = []
    for target in targets:
        try:
            result = (
                page_poster(target)
                if page_poster is not None
                else _default_page_poster(target, background=background)
            )
            results.append(result)
        except Exception as exc:
            results.append(
                WinnerMentionResult(
                    target.post_url,
                    target.buyer_nickname,
                    target.winning_price_krw,
                    False,
                    "FAILED",
                    f"{type(exc).__name__}: {exc}",
                )
            )
    return tuple(results)


__all__ = [
    "WinnerMentionResult",
    "WinnerMentionTarget",
    "assert_damine_leader_scope",
    "build_winner_mention_targets",
    "format_winner_mention_comment",
    "post_winner_mention_comment",
    "post_winner_mentions_batch",
]
