"""Fail-closed Naver Band WebCDP ``ChannelAdapter`` implementation (Layer 3 — PR-3.3).

Consolidates the battle-tested ``ninety-nine-shell`` Band reservation publisher and
own-posts scanner with v2.1 SSOT & fail-closed invariants:
1. Exclusive per-profile session locking (``transport.acquire_session``) + single-tab
   hygiene (``transport.ensure_single_tab``) before every browser workflow.
2. Reservation publishing (``publish``) validates the 30-post account cap, snapshots
   existing scheduled rows, fills body + 3..10 photos + KST 10-minute schedule, supports
   ``dry_run=True`` (preview screenshot + cancel without submitting), and verifies both
   counter increment and multiset row-diff on ``dry_run=False``. Any post-click timeout
   or verification error is quarantined into ``ListingStatus.RECONCILE_REQUIRED`` with a
   forensic bundle and ZERO automatic retries.
3. Sold scanning (``sync_sold``) navigates EXCLUSIVELY to ``MY_POSTS_URL``
   (``https://www.band.us/my/post``) — never scanning the shared community feed —
   enforces ``DMyWritingView`` + ``DMyPostListView`` boundaries, expands collapsed
   ``button.commentToggle._commentToggleBtn`` controls (``aria-expanded="false"`` ->
   ``"true"``), and resolves winning bids via ``BandBidParser``. Failed expansions are
   quarantined fail-closed without guessing a sale from ``comment_count > 0``.
4. Cross-channel ``delist`` and ``update_price`` mutate only verified own posts/scheduled
   reservations and confirm server-side reflection or quarantine with ``reconcile_required=True``.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, overload, runtime_checkable
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag

from nnos.channels.band.bid_parser import (
    DEFAULT_MAX_BID_KRW,
    DEFAULT_MIN_BID_KRW,
    BandBidParser,
    RawBandComment,
)
from nnos.channels.band.planner import next_band_schedule
from nnos.channels.band.selectors import (
    BAND_NAME_LINK_SELECTOR,
    COMMENT_COLLECTION_SELECTOR,
    COMMENT_COUNT_BTN_SELECTOR,
    COMMENT_COUNT_VALUE_SELECTOR,
    COMMENT_TOGGLE_BTN_SELECTOR,
    MY_POST_CARD_WRAP_SELECTOR,
    MY_POST_LIST_SELECTOR,
    MY_POST_TAB_SELECTOR,
    MY_POSTS_URL,
    MY_WRITING_VIEW_SELECTOR,
    POST_ARTICLE_SELECTOR,
    POST_AUTHOR_LINK_SELECTOR,
    POST_BODY_TEXT_SELECTOR,
    POST_BODY_WRAP_SELECTOR,
    POST_MORE_BTN_SELECTOR,
    canonicalize_post_url,
    extract_band_id,
    extract_post_id,
)
from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.domain.entities import KST, ChannelListing
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.transports.base import ForensicBundle, TransportHealth, TransportKind
from nnos.transports.web_cdp import DEFAULT_BAND_URL, CdpPageHandle, WebCDPTransport

logger = logging.getLogger(__name__)

MAX_RESERVED_POSTS: int = 30
MIN_BAND_PHOTOS: int = 3
MAX_BAND_PHOTOS: int = 10
SUPPORTED_PHOTO_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})

_RESERVED_LINK_RE = re.compile(r"예약된 게시글")
_RESERVED_COUNT_SUFFIX_RE = re.compile(r"(\d+)\s*$")
_RESERVED_HEADING_RE = re.compile(r"예약글")
_DELETE_ACTION_RE = re.compile(r"삭제하기|삭제")
_EDIT_ACTION_RE = re.compile(r"수정하기|글\s*수정|수정")
_CONFIRM_DELETE_RE = re.compile(r"확인|삭제")
# Editing an already-published post must save via 완료/확인 only; "게시" would republish!
_CONFIRM_EDIT_NAMES: tuple[str, ...] = ("완료", "확인")
_COMMENT_INPUT_RE = re.compile(r"댓글")
_COMMENT_SUBMIT_RE = re.compile(r"등록|게시")
_SOLD_OUT_COMMENT = "판매완료"


@runtime_checkable
class BandLocatorProtocol(Protocol):
    """Injectable Playwright-compatible ``Locator`` protocol for deterministic testing."""

    @property
    def first(self) -> BandLocatorProtocol:
        """Return locator targeting the first matched element."""
        ...

    def nth(self, index: int) -> BandLocatorProtocol:
        """Return locator targeting the ``index``-th matched element."""
        ...

    def all(self) -> Sequence[BandLocatorProtocol]:
        """Return sequence of locators for all matched elements."""
        ...

    def count(self) -> int:
        """Return matched DOM element count."""
        ...

    def get_by_role(
        self,
        role: Any,
        *,
        name: Any = None,
        exact: bool = False,
    ) -> BandLocatorProtocol:
        """Locate descendant elements by ARIA role."""
        ...

    def get_by_text(self, text: Any, *, exact: bool = False) -> BandLocatorProtocol:
        """Locate descendant elements by text."""
        ...

    def locator(self, selector: str) -> BandLocatorProtocol:
        """Locate descendant elements by CSS selector."""
        ...

    def filter(self, *, has: Any = None, has_text: Any = None) -> BandLocatorProtocol:
        """Narrow locator by child locator or contained text."""
        ...

    def click(self, *, timeout: float | None = None) -> None:
        """Click the matched element."""
        ...

    def fill(self, value: str, *, timeout: float | None = None) -> None:
        """Fill editable input/textbox with ``value``."""
        ...

    def check(self, *, timeout: float | None = None) -> None:
        """Ensure checkbox is checked."""
        ...

    def press(self, key: str, *, timeout: float | None = None) -> None:
        """Dispatch keyboard key press."""
        ...

    def set_input_files(
        self,
        files: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> None:
        """Attach local file paths to a file input / chooser trigger."""
        ...

    def wait_for(
        self,
        *,
        state: Any = None,
        timeout: float | None = None,
    ) -> None:
        """Wait until element satisfies ``state``."""
        ...

    def inner_text(self, *, timeout: float | None = None) -> str:
        """Return rendered inner text."""
        ...

    def inner_html(self, *, timeout: float | None = None) -> str:
        """Return serialized inner HTML."""
        ...

    def get_attribute(self, name: str, *, timeout: float | None = None) -> str | None:
        """Return attribute value or ``None``."""
        ...

    def evaluate(self, expression: str) -> Any:
        """Evaluate JavaScript expression on the matched element."""
        ...

    def evaluate_all(self, expression: str) -> Any:
        """Evaluate JavaScript expression across all matched elements."""
        ...


@runtime_checkable
class BandPageProtocol(Protocol):
    """Injectable Playwright-compatible ``Page`` protocol for deterministic testing."""

    @property
    def url(self) -> str:
        """Current page URL."""
        ...

    def goto(self, url: str) -> Any:
        """Navigate tab to ``url``."""
        ...

    def content(self) -> str:
        """Return full serialized page HTML."""
        ...

    def get_by_role(
        self,
        role: Any,
        *,
        name: Any = None,
        exact: bool = False,
    ) -> BandLocatorProtocol:
        """Locate elements by ARIA role."""
        ...

    def get_by_text(self, text: Any, *, exact: bool = False) -> BandLocatorProtocol:
        """Locate elements by visible text."""
        ...

    def locator(self, selector: str) -> BandLocatorProtocol:
        """Locate elements by CSS selector."""
        ...

    def evaluate(self, expression: str) -> Any:
        """Evaluate JavaScript expression in page context."""
        ...

    def wait_for_timeout(self, timeout: float) -> Any:
        """Pause for ``timeout`` milliseconds."""
        ...

    def screenshot(
        self,
        *,
        path: str | Path | None = None,
        full_page: bool = False,
    ) -> bytes:
        """Capture PNG screenshot, optionally saving to ``path``."""
        ...

    def set_default_timeout(self, timeout: float) -> None:
        """Set default Playwright action/wait timeout in milliseconds."""
        ...


@dataclass(frozen=True, slots=True)
class MyPostCard:
    """Parsed own-post card from a verified ``/my/post`` DOM snapshot."""

    post_url: str
    band_id: str
    post_id: str
    author: str
    body_text: str
    comment_count: int
    toggle_aria_expanded: str | None = None


@dataclass(frozen=True, slots=True)
class BandSyncDiagnostics:
    """Audit diagnostics recorded on each ``BandAdapter.sync_sold()`` run."""

    my_posts_verified: bool
    visited_urls: tuple[str, ...] = ()
    scanned_card_count: int = 0
    expanded_post_urls: tuple[str, ...] = ()
    quarantined_post_urls: tuple[str, ...] = ()
    forensic_bundles: tuple[ForensicBundle, ...] = ()
    error_detail: str = ""


def _validate_krw_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer KRW amount, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0 KRW, got {value}")
    return value


def _normalize_line(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split()).casefold()


def normalize_post_lines(text: str) -> tuple[str, ...]:
    """Normalize multiline BAND body copy into non-empty casefolded lines."""

    return tuple(
        normalized
        for line in str(text or "").splitlines()
        if (normalized := _normalize_line(line))
    )


def format_band_price_token(price_krw: int) -> str:
    """Format KRW integer using BAND two-line dot-thousands convention (e.g. ``135.000``)."""

    validated = _validate_krw_int(price_krw, "price_krw")
    return f"{validated:,}".replace(",", ".")


def format_band_listing_body(
    *,
    size: str,
    brand: str,
    price_krw: int,
    fallback_title: str = "",
) -> str:
    """Construct canonical two-line BAND post body (``'{size} {brand}\\n{price}'``)."""

    identity = " ".join(
        " ".join(str(part).split()) for part in (size, brand) if str(part).strip()
    )
    if not identity:
        identity = " ".join(str(fallback_title).split())
    amount = format_band_price_token(price_krw)
    return f"{identity}\n{amount}" if identity else amount


def replace_band_price_line(body_text: str, new_price_krw: int) -> str:
    """Replace the trailing price line of a BAND post body with ``new_price_krw``."""

    amount = format_band_price_token(new_price_krw)
    raw_lines = [line.strip() for line in str(body_text or "").splitlines() if line.strip()]
    if not raw_lines:
        return amount
    if len(raw_lines) == 1:
        return f"{raw_lines[0]}\n{amount}"
    return "\n".join([*raw_lines[:-1], amount])


def _extract_article_comment_count(article: Tag) -> int:
    """Read only the card-scoped comment counter or rendered comment items."""

    values: list[int] = []
    count_node = article.select_one(COMMENT_COUNT_VALUE_SELECTOR)
    if count_node is not None:
        match = re.fullmatch(r"\s*(\d+)\s*", count_node.get_text(" ", strip=True))
        if match:
            values.append(int(match.group(1)))

    if not values:
        button = article.select_one(COMMENT_COUNT_BTN_SELECTOR)
        if button is not None:
            match = re.search(r"댓글\s*(\d+)", button.get_text(" ", strip=True))
            if match:
                values.append(int(match.group(1)))

    collection = article.select_one(COMMENT_COLLECTION_SELECTOR)
    if collection is not None:
        item_count = sum(
            bool(child.get_text(" ", strip=True))
            for child in collection.find_all(recursive=False)
            if isinstance(child, Tag)
        )
        if item_count > 0:
            values.append(item_count)

    return max(values, default=0)


def has_my_posts_boundaries(html: str) -> bool:
    """Return ``True`` iff ``html`` exposes both ``DMyWritingView`` and ``DMyPostListView``."""

    soup = BeautifulSoup(str(html or ""), "html.parser")
    return (
        soup.select_one(MY_WRITING_VIEW_SELECTOR) is not None
        and soup.select_one(MY_POST_LIST_SELECTOR) is not None
    )


def parse_my_posts_html(
    html: str,
    *,
    target_band_id: str | None = None,
) -> list[MyPostCard]:
    """Parse ``MyPostCard`` items strictly inside ``DMyWritingView`` / ``DMyPostListView``.

    Hard fail-closed boundary: any HTML missing ``DMyWritingView`` or ``DMyPostListView``
    (such as a normal community band feed or login screen) yields ``[]``.
    """

    soup = BeautifulSoup(str(html or ""), "html.parser")
    if (
        soup.select_one(MY_WRITING_VIEW_SELECTOR) is None
        or soup.select_one(MY_POST_LIST_SELECTOR) is None
    ):
        return []

    cards: list[MyPostCard] = []
    seen_urls: set[str] = set()
    normalized_target_band = str(target_band_id or "").strip()

    for card_node in soup.select(MY_POST_CARD_WRAP_SELECTOR):
        article = card_node.select_one(POST_ARTICLE_SELECTOR)
        if article is None:
            continue
        author_link = article.select_one(POST_AUTHOR_LINK_SELECTOR)
        raw_href = author_link.get("href", "") if author_link is not None else ""
        href_str = raw_href if isinstance(raw_href, str) else ""
        post_url = canonicalize_post_url(href_str)
        if not post_url or post_url in seen_urls:
            continue

        band_id = extract_band_id(post_url)
        post_id = extract_post_id(post_url)
        band_link = card_node.select_one(BAND_NAME_LINK_SELECTOR)
        raw_band_href = band_link.get("href", "") if band_link is not None else ""
        card_band_id = extract_band_id(raw_band_href if isinstance(raw_band_href, str) else "")
        if card_band_id and card_band_id != band_id:
            continue
        if normalized_target_band and band_id != normalized_target_band:
            continue

        body_node = article.select_one(POST_BODY_TEXT_SELECTOR) or article.select_one(
            POST_BODY_WRAP_SELECTOR
        )
        body_text = body_node.get_text("\n", strip=True) if body_node is not None else ""
        author_name = author_link.get_text(" ", strip=True) if author_link is not None else ""

        toggle_node = article.select_one(COMMENT_TOGGLE_BTN_SELECTOR)
        raw_expanded = toggle_node.get("aria-expanded") if toggle_node is not None else None
        toggle_expanded = raw_expanded.strip() if isinstance(raw_expanded, str) else None

        cards.append(
            MyPostCard(
                post_url=post_url,
                band_id=band_id,
                post_id=post_id,
                author=author_name,
                body_text=body_text,
                comment_count=_extract_article_comment_count(article),
                toggle_aria_expanded=toggle_expanded,
            )
        )
        seen_urls.add(post_url)

    return cards


def _is_my_posts_url(url: str) -> bool:
    parts = urlsplit(str(url or "").strip())
    if parts.scheme not in {"http", "https"}:
        return False
    if (parts.hostname or "").casefold() not in {"band.us", "www.band.us"}:
        return False
    return parts.path.rstrip("/") == "/my/post"


class BandAdapter(ChannelAdapter[WebCDPTransport]):
    """Naver Band WebCDP plugin implementing fail-closed reservation, bid sync, and delist."""

    def __init__(
        self,
        *,
        transport: WebCDPTransport,
        account_id: str = "default",
        channel_code: ChannelCode = ChannelCode.BAND,
        band_url: str | None = None,
        seller_identities: Iterable[str] = (),
        max_feed_posts: int = 120,
        min_bid_krw: int = DEFAULT_MIN_BID_KRW,
        max_bid_krw: int = DEFAULT_MAX_BID_KRW,
        ui_timeout_ms: float = 15_000.0,
        photo_upload_timeout_ms: float = 90_000.0,
        submit_timeout_ms: float = 90_000.0,
        verify_timeout_ms: float = 30_000.0,
        comment_expand_timeout_ms: float = 8_000.0,
        poll_interval_ms: float = 200.0,
        now_fn: Callable[[], datetime] | None = None,
        page_resolver: Callable[[CdpPageHandle], BandPageProtocol] | None = None,
    ) -> None:
        if channel_code != ChannelCode.BAND:
            raise ValueError(
                f"BandAdapter requires channel_code=ChannelCode.BAND, got {channel_code!r}"
            )
        super().__init__(
            channel_code=ChannelCode.BAND,
            account_id=account_id,
            transport=transport,
        )

        candidate_band_url = (band_url or transport.target_url or DEFAULT_BAND_URL).strip()
        if not extract_band_id(candidate_band_url):
            candidate_band_url = DEFAULT_BAND_URL
        self._band_url = candidate_band_url
        self._target_band_id = extract_band_id(self._band_url)
        self._seller_identities = tuple(
            identity.strip() for identity in seller_identities if identity and identity.strip()
        )
        self._max_feed_posts = max(1, int(max_feed_posts))
        self._min_bid_krw = _validate_krw_int(min_bid_krw, "min_bid_krw")
        self._max_bid_krw = _validate_krw_int(max_bid_krw, "max_bid_krw")
        if self._min_bid_krw > self._max_bid_krw:
            raise ValueError("min_bid_krw must be <= max_bid_krw")

        self._ui_timeout_ms = max(100.0, float(ui_timeout_ms))
        self._photo_upload_timeout_ms = max(100.0, float(photo_upload_timeout_ms))
        self._submit_timeout_ms = max(100.0, float(submit_timeout_ms))
        self._verify_timeout_ms = max(100.0, float(verify_timeout_ms))
        self._comment_expand_timeout_ms = max(100.0, float(comment_expand_timeout_ms))
        self._poll_interval_ms = max(10.0, float(poll_interval_ms))
        self._now_fn = now_fn
        self._page_resolver = page_resolver
        self._last_sync_diagnostics = BandSyncDiagnostics(my_posts_verified=False)

    @property
    def band_url(self) -> str:
        """Target BAND post feed URL used strictly for ``publish`` and ``health_check``."""
        return self._band_url

    @property
    def target_band_id(self) -> str:
        """Numeric BAND community identifier owned by this adapter."""
        return self._target_band_id

    @property
    def last_sync_diagnostics(self) -> BandSyncDiagnostics:
        """Most recent ``sync_sold()`` boundary & quarantine audit diagnostics."""
        return self._last_sync_diagnostics

    def _acquire_page(self) -> BandPageProtocol:
        page_handle = self.transport.acquire_primary_page()
        if self._page_resolver is not None:
            page = self._page_resolver(page_handle)
        else:
            raw = getattr(page_handle, "raw_page", page_handle)
            if not isinstance(raw, BandPageProtocol):
                raise TypeError(
                    "Resolved CDP page does not satisfy BandPageProtocol "
                    f"(got {type(raw).__name__})"
                )
            page = raw
        page.set_default_timeout(self._ui_timeout_ms)
        return page

    def _poll_until(
        self,
        page: BandPageProtocol,
        predicate: Callable[[], bool],
        *,
        timeout_ms: float,
        error_message: str,
    ) -> None:
        """Poll ``predicate`` using ``page.wait_for_timeout`` without hanging mock tests."""
        if predicate():
            return
        step_ms = min(self._poll_interval_ms, max(10.0, timeout_ms / 5.0))
        simulated_elapsed_ms = 0.0
        wall_deadline = time.monotonic() + (timeout_ms / 1000.0)
        while simulated_elapsed_ms < timeout_ms and time.monotonic() < wall_deadline:
            page.wait_for_timeout(step_ms)
            simulated_elapsed_ms += step_ms
            if predicate():
                return
        raise TimeoutError(error_message)

    @staticmethod
    def _read_reserved_post_count(page: BandPageProtocol) -> int:
        reserved = page.get_by_role("link", name=_RESERVED_LINK_RE)
        if reserved.count() == 0:
            return 0
        raw_text = reserved.inner_text()
        match = _RESERVED_COUNT_SUFFIX_RE.search(raw_text)
        if not match:
            raise RuntimeError(f"계정의 예약글 개수를 확인하지 못했습니다: {raw_text!r}")
        count = int(match.group(1))
        if count < 0:
            raise RuntimeError(f"유효하지 않은 예약글 개수입니다: {count}")
        return count

    @staticmethod
    def _row_key(row: BandLocatorProtocol) -> str:
        """Compute deterministic row fingerprint ported from ``BandPublisher._row_key``."""
        try:
            images = row.locator("img").evaluate_all(
                "imgs => imgs.map(i => i.getAttribute('src') || "
                "i.getAttribute('data-src') || '').filter(Boolean).join('|')"
            )
        except Exception:
            images = ""
        if isinstance(images, str) and images:
            return images
        try:
            evaluated = row.evaluate(
                """el => {
                    const postAttr = el.getAttribute('data-post-key')
                        || el.getAttribute('data-schedule-post-key')
                        || el.id
                        || '';
                    const links = Array.from(el.querySelectorAll('a[href]'))
                        .map(a => a.getAttribute('href'))
                        .join('|');
                    const bgs = Array.from(el.querySelectorAll('[style*="background-image"]'))
                        .map(n => n.getAttribute('style'))
                        .join('|');
                    return [postAttr, links, bgs, el.innerHTML].filter(Boolean).join('::');
                }"""
            )
            if isinstance(evaluated, str) and evaluated:
                return evaluated
        except Exception:
            pass
        return row.inner_html()

    @staticmethod
    def _extract_post_key(
        row: BandLocatorProtocol,
        *,
        account_id: str,
        scheduled_at: str,
        body_text: str,
    ) -> str:
        """Extract stable server schedule/post key or deterministic reservation URI."""
        try:
            found = row.evaluate(
                """el => {
                    const attrs = [
                        'data-schedule-post-key',
                        'data-post-key',
                        'data-post-no',
                        'id',
                    ];
                    for (const attr of attrs) {
                        const value = el.getAttribute(attr);
                        if (value) return value;
                    }
                    const link = el.querySelector('a[href*="/post/"]');
                    return link ? link.href : '';
                }"""
            )
        except Exception:
            found = ""
        value = str(found or "").strip()
        if value and value not in {"#", "javascript:void(0)"}:
            return value
        first_line = (body_text.splitlines()[0] if body_text.splitlines() else "상품")[:80]
        return f"reserved://{account_id}/{scheduled_at}/{first_line}"

    @staticmethod
    def _pick_date(page: BandPageProtocol, when_kst: datetime) -> None:
        date_input = page.get_by_role("textbox", name="날짜 설정", exact=True)
        if date_input.get_attribute("readonly") is None:
            date_input.fill(f"{when_kst.year}. {when_kst.month:02d}. {when_kst.day:02d}.")
            date_input.press("Tab")
            return
        raise RuntimeError("날짜 선택기 구조 확인이 필요합니다. 게시글은 저장하지 않았습니다.")

    def _validate_and_prepare_publish(
        self,
        request: PublishRequest,
    ) -> tuple[str, list[str], datetime]:
        if request.channel_code != ChannelCode.BAND:
            raise ValueError(
                f"PublishRequest.channel_code must be 'band', got {request.channel_code.value!r}"
            )
        if request.account_id.strip() != self.account_id:
            raise ValueError(
                f"PublishRequest.account_id {request.account_id!r} does not match "
                f"BandAdapter account_id {self.account_id!r}"
            )

        photo_count = len(request.media_paths)
        if not (MIN_BAND_PHOTOS <= photo_count <= MAX_BAND_PHOTOS):
            raise ValueError(
                f"한 벌의 사진은 {MIN_BAND_PHOTOS}~{MAX_BAND_PHOTOS}장이어야 합니다 "
                f"(현재 {photo_count}장)."
            )

        resolved_photos: list[Path] = [
            Path(photo).resolve(strict=False) for photo in request.media_paths
        ]
        if len(set(resolved_photos)) != len(resolved_photos):
            raise ValueError("같은 사진을 한 벌에 중복 첨부할 수 없습니다.")

        for photo_path in request.media_paths:
            path_obj = Path(photo_path)
            if (
                not path_obj.is_file()
                or path_obj.suffix.lower() not in SUPPORTED_PHOTO_EXTENSIONS
            ):
                raise ValueError(f"사진을 찾을 수 없거나 지원하지 않습니다: {path_obj.name}")

        if request.body_override is not None and request.body_override.strip():
            body_text = request.body_override.strip()
        else:
            body_text = format_band_listing_body(
                size=request.sku.size,
                brand=request.sku.brand,
                price_krw=request.price_krw,
                fallback_title=request.title_override or request.sku.title,
            )
        if not body_text.strip():
            raise ValueError("게시글 문구를 입력하세요.")

        if not request.scheduled_for_kst or not request.scheduled_for_kst.strip():
            raise ValueError("BAND 예약 게시는 scheduled_for_kst가 필수입니다.")
        when = datetime.fromisoformat(request.scheduled_for_kst.strip())
        if when.tzinfo is None:
            raise ValueError("예약 시간은 시간대(KST)가 포함된 ISO 형식이어야 합니다.")
        when_kst = when.astimezone(KST)
        if when_kst.minute % 2 != 0 or when_kst.second != 0 or when_kst.microsecond != 0:
            raise ValueError("예약 시간은 초 단위 없이 2분 단위로 설정해야 합니다.")
        if self._now_fn is not None:
            now_kst = self._now_fn().astimezone(KST)
            if when_kst <= now_kst:
                raise ValueError("예약 시간은 현재 시각보다 미래여야 합니다.")

        return body_text, [str(Path(p)) for p in request.media_paths], when_kst

    def health_check(self) -> TransportHealth:
        """Verify Chrome CDP session, BAND ``글쓰기`` login state, and 0..30 reserved slot count."""
        with self.transport.acquire_session("health_check"):
            base_health = self.transport.check_transport()
            if not base_health.connected:
                return TransportHealth(
                    kind=TransportKind.WEB_CDP,
                    transport_id=self.transport.transport_id,
                    connected=False,
                    target_ready=False,
                    endpoint=None,
                    detail=base_health.detail,
                    metadata={
                        **base_health.metadata,
                        "account_id": self.account_id,
                        "band_id": self._target_band_id,
                        "logged_in": False,
                        "reserved_count": None,
                        "remaining_slots": None,
                        "max_reserved_slots": MAX_RESERVED_POSTS,
                    },
                )

            try:
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                page.goto(self._band_url)
                page.get_by_role("complementary").get_by_role(
                    "button",
                    name="글쓰기",
                    exact=True,
                ).wait_for(timeout=self._ui_timeout_ms)
            except Exception as exc:
                return TransportHealth(
                    kind=TransportKind.WEB_CDP,
                    transport_id=self.transport.transport_id,
                    connected=True,
                    target_ready=False,
                    endpoint=base_health.endpoint,
                    detail=f"BAND 로그인('글쓰기' 버튼) 확인 실패: {exc}",
                    metadata={
                        **base_health.metadata,
                        "account_id": self.account_id,
                        "band_id": self._target_band_id,
                        "logged_in": False,
                        "reserved_count": None,
                        "remaining_slots": None,
                        "max_reserved_slots": MAX_RESERVED_POSTS,
                    },
                )

            try:
                reserved_count = self._read_reserved_post_count(page)
            except Exception as exc:
                return TransportHealth(
                    kind=TransportKind.WEB_CDP,
                    transport_id=self.transport.transport_id,
                    connected=True,
                    target_ready=False,
                    endpoint=base_health.endpoint,
                    detail=str(exc),
                    metadata={
                        **base_health.metadata,
                        "account_id": self.account_id,
                        "band_id": self._target_band_id,
                        "logged_in": True,
                        "reserved_count": None,
                        "remaining_slots": None,
                        "max_reserved_slots": MAX_RESERVED_POSTS,
                    },
                )

            clamped_reserved = min(MAX_RESERVED_POSTS, max(0, reserved_count))
            remaining_slots = max(0, MAX_RESERVED_POSTS - reserved_count)
            return TransportHealth(
                kind=TransportKind.WEB_CDP,
                transport_id=self.transport.transport_id,
                connected=True,
                target_ready=True,
                endpoint=base_health.endpoint,
                detail=(
                    f"BAND 로그인 확인 완료 "
                    f"(예약 {clamped_reserved}/{MAX_RESERVED_POSTS}, 잔여 {remaining_slots}슬롯)"
                ),
                metadata={
                    **base_health.metadata,
                    "account_id": self.account_id,
                    "band_id": self._target_band_id,
                    "logged_in": True,
                    "reserved_count": reserved_count,
                    "remaining_slots": remaining_slots,
                    "max_reserved_slots": MAX_RESERVED_POSTS,
                    "capacity_full": reserved_count >= MAX_RESERVED_POSTS,
                },
            )

    def publish(self, request: PublishRequest, *, dry_run: bool = False) -> PublishOutcome:
        """Schedule a BAND post (or validate without submitting when ``dry_run=True``)."""
        effective_dry_run = bool(dry_run or request.extra_payload.get("dry_run", False))
        body_text, photo_files, when_kst = self._validate_and_prepare_publish(request)

        with self.transport.acquire_session("publish"):
            saving = False
            page: BandPageProtocol | None = None
            try:
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                page.goto(self._band_url)
                write_btn = page.get_by_role("complementary").get_by_role(
                    "button",
                    name="글쓰기",
                    exact=True,
                )
                write_btn.wait_for(timeout=self._ui_timeout_ms)

                previous_count = self._read_reserved_post_count(page)
                if previous_count >= MAX_RESERVED_POSTS:
                    retry_schedule = next_band_schedule(
                        self._now_fn() if self._now_fn is not None else None
                    )
                    return PublishOutcome(
                        succeeded=False,
                        verified=False,
                        listing_status=ListingStatus.DRAFT,
                        reconcile_required=False,
                        error_detail=(
                            f"계정의 예약된 게시글이 {previous_count}/{MAX_RESERVED_POSTS}건으로 "
                            "30건 한도에 도달해 다음 예약 가능 슬롯으로 이연했습니다."
                        ),
                        channel_payload={
                            "capacity_full": True,
                            "deferred": True,
                            "scheduled_for_kst": retry_schedule,
                            "reserved_count": previous_count,
                            "remaining_slots": 0,
                            "submitted": False,
                            "dry_run": effective_dry_run,
                        },
                    )

                previous_rows: list[str] = []
                if previous_count > 0:
                    reserved_link = page.get_by_role("link", name=_RESERVED_LINK_RE)
                    reserved_link.click()
                    page.get_by_role("main").get_by_role(
                        "heading",
                        name=_RESERVED_HEADING_RE,
                    ).wait_for(timeout=self._ui_timeout_ms)
                    rows = page.get_by_role("main").get_by_role("list").locator("li")
                    previous_rows = [self._row_key(row) for row in rows.all()]
                    page.goto(self._band_url)
                    page.get_by_role("complementary").get_by_role(
                        "button",
                        name="글쓰기",
                        exact=True,
                    ).wait_for(timeout=self._ui_timeout_ms)

                page.get_by_role("complementary").get_by_role(
                    "button",
                    name="글쓰기",
                    exact=True,
                ).click()
                editor = page.get_by_role("textbox", name="새로운 소식을 남겨보세요.", exact=True)
                editor.fill(body_text)

                page.get_by_role("button", name="사진", exact=True).set_input_files(photo_files)
                photo_dialog = page.get_by_role("dialog").filter(
                    has=page.get_by_role("heading", name="사진 올리기", exact=True)
                )
                photo_dialog.get_by_text(
                    re.compile(rf"사진 {len(photo_files)}/100")
                ).wait_for(timeout=self._photo_upload_timeout_ms)
                photo_dialog.get_by_role("button", name="첨부하기", exact=True).click()

                for photo_index in range(len(photo_files)):
                    editor.get_by_role("img", name="사진", exact=True).nth(photo_index).wait_for(
                        timeout=self._photo_upload_timeout_ms
                    )
                if editor.get_by_role("img", name="사진", exact=True).count() != len(photo_files):
                    raise RuntimeError("첨부 사진 수가 일치하지 않습니다.")

                page.get_by_role("button", name="글쓰기 설정", exact=True).click()
                settings = page.get_by_role("dialog").filter(
                    has=page.get_by_role("heading", name="글쓰기 설정", exact=True)
                )
                settings.get_by_role("checkbox", name="예약시간 설정", exact=True).check()
                settings.get_by_role("textbox", name="날짜 설정", exact=True).click()
                self._pick_date(page, when_kst)
                settings.get_by_role("textbox", name="시간 설정", exact=True).click()
                ampm = "오전" if when_kst.hour < 12 else "오후"
                time_text = f"{ampm} {when_kst.hour % 12 or 12}:{when_kst.minute:02d}"
                settings.get_by_role("button", name=time_text, exact=True).click()
                settings.get_by_role("button", name="확인", exact=True).click()

                date_text = f"{when_kst.year}년 {when_kst.month}월 {when_kst.day}일"
                schedule_summary_re = re.compile(
                    re.escape(date_text) + r".*" + re.escape(time_text)
                )
                dialog = page.get_by_role("dialog", name="글쓰기", exact=True)
                dialog.get_by_text(schedule_summary_re).wait_for(timeout=self._ui_timeout_ms)

                artifact_root = self.transport.profile_dir.parent
                artifact_root.mkdir(parents=True, exist_ok=True)

                if effective_dry_run:
                    preview_path = artifact_root / f"prepare-preview-{request.sku.sku_id}.png"
                    page.screenshot(path=str(preview_path))
                    dialog.get_by_role("button", name="취소", exact=True).click()
                    return PublishOutcome(
                        succeeded=True,
                        verified=True,
                        listing_status=ListingStatus.DRAFT,
                        remote_listing_id=None,
                        remote_url=None,
                        reconcile_required=False,
                        channel_payload={
                            "dry_run": True,
                            "submitted": False,
                            "preview_screenshot": str(preview_path),
                            "scheduled_for_kst": when_kst.isoformat(),
                            "body_text": body_text,
                            "photo_count": len(photo_files),
                            "reserved_count": previous_count,
                            "remaining_slots": max(0, MAX_RESERVED_POSTS - previous_count),
                        },
                    )

                # Critical section: once submit click starts, any failure MUST quarantine!
                saving = True
                dialog.get_by_role("button", name="예약", exact=True).click()
                dialog.wait_for(state="hidden", timeout=self._submit_timeout_ms)

                expected_count = previous_count + 1
                expected_count_re = re.compile(rf"예약된 게시글\s*{expected_count}\s*$")
                reserved_after = page.get_by_role("link", name=_RESERVED_LINK_RE)
                self._poll_until(
                    page,
                    lambda: (
                        reserved_after.count() > 0
                        and expected_count_re.search(reserved_after.inner_text()) is not None
                    ),
                    timeout_ms=self._verify_timeout_ms,
                    error_message=(
                        f"예약 제출 후 예약글 개수 증가({previous_count} -> {expected_count})를 "
                        "시간 내에 확인하지 못했습니다."
                    ),
                )

                reserved_after.click()
                page.get_by_role("main").get_by_role(
                    "heading",
                    name=_RESERVED_HEADING_RE,
                ).wait_for(timeout=self._ui_timeout_ms)

                row_filter = (
                    page.get_by_role("main")
                    .get_by_role("list")
                    .locator("li")
                    .filter(has_text=body_text)
                    .filter(has_text=f"{when_kst.month}월 {when_kst.day}일 {time_text} 예약")
                )
                all_matches = list(row_filter.all())
                if not all_matches:
                    raise RuntimeError("새 예약 결과를 목록에서 찾지 못했습니다.")

                remaining_previous = list(previous_rows)
                candidates: list[BandLocatorProtocol] = []
                for item in all_matches:
                    key = self._row_key(item)
                    if key in remaining_previous:
                        remaining_previous.remove(key)
                    else:
                        candidates.append(item)
                if not candidates:
                    raise RuntimeError("기존 예약글과 구별되는 신규 예약 행을 확인하지 못했습니다.")

                target_row = candidates[0]
                target_row.get_by_role("button", name="자세히 보기", exact=True).click()
                saved_dialog = page.get_by_role("dialog", name="글쓰기", exact=True)
                saved_editor = saved_dialog.get_by_role(
                    "textbox",
                    name="새로운 소식을 남겨보세요.",
                    exact=True,
                )
                saved_editor.get_by_role("img", name="사진", exact=True).nth(
                    len(photo_files) - 1
                ).wait_for(timeout=self._ui_timeout_ms)
                if (
                    saved_editor.get_by_role("img", name="사진", exact=True).count()
                    != len(photo_files)
                ):
                    raise RuntimeError("저장된 사진 수를 확인하지 못했습니다.")
                saved_dialog.get_by_text(schedule_summary_re).wait_for(timeout=self._ui_timeout_ms)

                confirmation_path = artifact_root / f"reservation-{request.sku.sku_id}.png"
                page.screenshot(path=str(confirmation_path))
                saved_dialog.get_by_role("button", name="취소", exact=True).click()

                post_key = self._extract_post_key(
                    target_row,
                    account_id=self.account_id,
                    scheduled_at=when_kst.isoformat(),
                    body_text=body_text,
                )
                remote_url = canonicalize_post_url(post_key)
                return PublishOutcome.verified_reserved(
                    remote_listing_id=post_key,
                    remote_url=remote_url,
                    channel_payload={
                        "dry_run": False,
                        "submitted": True,
                        "scheduled_for_kst": when_kst.isoformat(),
                        "body_text": body_text,
                        "photo_count": len(photo_files),
                        "previous_reserved_count": previous_count,
                        "reserved_count": expected_count,
                        "remaining_slots": max(0, MAX_RESERVED_POSTS - expected_count),
                        "confirmation_screenshot": str(confirmation_path),
                    },
                )
            except Exception as exc:
                if saving:
                    self._bring_session_to_foreground()
                    logger.error(
                        "Uncertain BAND reservation submit for SKU %s on %s; "
                        "quarantining to RECONCILE_REQUIRED without retry: %s",
                        request.sku.sku_id,
                        self.transport.transport_id,
                        exc,
                    )
                    bundle = self.transport.capture_forensics(
                        f"band_publish_uncertain_{request.sku.sku_id}"
                    )
                    return PublishOutcome.quarantine_reconcile(
                        error_detail=str(exc),
                        forensic_bundle=bundle,
                        channel_payload={
                            "sku_id": request.sku.sku_id,
                            "scheduled_for_kst": when_kst.isoformat(),
                            "submitted": True,
                            "dry_run": False,
                        },
                    )

                logger.warning(
                    "Pre-submit BAND publish validation/UI error for SKU %s on %s: %s",
                    request.sku.sku_id,
                    self.transport.transport_id,
                    exc,
                )
                self._bring_session_to_foreground()
                if page is not None:
                    try:
                        cancel_btn = page.get_by_role(
                            "dialog", name="글쓰기", exact=True
                        ).get_by_role("button", name="취소", exact=True)
                        if cancel_btn.count() > 0:
                            cancel_btn.click()
                    except Exception:
                        pass
                bundle = self.transport.capture_forensics(
                    f"band_publish_presubmit_{request.sku.sku_id}"
                )
                return PublishOutcome(
                    succeeded=False,
                    verified=False,
                    listing_status=ListingStatus.DRAFT,
                    reconcile_required=False,
                    error_detail=str(exc),
                    forensic_bundle=bundle,
                    channel_payload={
                        "sku_id": request.sku.sku_id,
                        "scheduled_for_kst": when_kst.isoformat(),
                        "submitted": False,
                        "dry_run": effective_dry_run,
                    },
                )

    def _bring_session_to_foreground(self) -> None:
        """Surface a blocked or unexpected BAND screen without launching Chrome."""
        bring_to_foreground = getattr(self.transport, "bring_to_foreground", None)
        if not callable(bring_to_foreground):
            return
        try:
            bring_to_foreground()
        except Exception:
            logger.warning(
                "Unable to bring the existing BAND session to foreground",
                exc_info=True,
            )

    def _open_verified_my_posts(
        self,
        page: BandPageProtocol,
        visited_urls: list[str],
    ) -> bool:
        """Navigate ONLY to ``MY_POSTS_URL`` and verify ``DMyWritingView`` / ``DMyPostListView``.

        Strictly forbids navigating to ``self._band_url`` or any community feed URL.
        """
        visited_urls.append(MY_POSTS_URL)
        try:
            page.goto(MY_POSTS_URL)
            page.locator(MY_WRITING_VIEW_SELECTOR).wait_for(timeout=self._ui_timeout_ms)
            page.locator(MY_POST_LIST_SELECTOR).wait_for(timeout=self._ui_timeout_ms)
            tab = page.locator(MY_POST_TAB_SELECTOR)
            try:
                if tab.count() > 0 and "active" not in (tab.get_attribute("class") or "").split():
                    tab.click()
                    page.locator(MY_POST_LIST_SELECTOR).wait_for(timeout=self._ui_timeout_ms)
            except Exception:
                pass
        except Exception as exc:
            logger.error("Failed opening MY_POSTS_URL (%s): %s", MY_POSTS_URL, exc)
            return False

        if not _is_my_posts_url(page.url):
            logger.error(
                "Refusing BAND scan: page URL %r is not canonical %r",
                page.url,
                MY_POSTS_URL,
            )
            return False

        return has_my_posts_boundaries(page.content())

    @staticmethod
    def _listing_expected_lines(listing: ChannelListing) -> tuple[str, ...]:
        for key in ("body_text", "band_body_text", "content"):
            raw = listing.channel_payload.get(key)
            if isinstance(raw, str) and raw.strip():
                return normalize_post_lines(raw)
        size = listing.channel_payload.get("size")
        brand = listing.channel_payload.get("brand")
        if isinstance(size, str) or isinstance(brand, str):
            synthesized = format_band_listing_body(
                size=str(size or ""),
                brand=str(brand or ""),
                price_krw=listing.listed_price_krw,
            )
            return normalize_post_lines(synthesized)
        return ()

    def _listing_direct_urls(self, listing: ChannelListing) -> frozenset[str]:
        urls: set[str] = set()
        for candidate in (listing.remote_url, listing.remote_listing_id):
            if isinstance(candidate, str) and candidate.strip():
                canonical = canonicalize_post_url(candidate)
                if canonical is not None:
                    urls.add(canonical)
                elif (
                    self._target_band_id
                    and re.fullmatch(r"\d+", candidate.strip()) is not None
                ):
                    synthesized = canonicalize_post_url(
                        f"https://www.band.us/band/{self._target_band_id}/post/{candidate.strip()}"
                    )
                    if synthesized is not None:
                        urls.add(synthesized)
        extra_urls = listing.channel_payload.get("post_urls")
        if isinstance(extra_urls, Sequence) and not isinstance(extra_urls, (str, bytes)):
            for raw_url in extra_urls:
                if isinstance(raw_url, str):
                    canonical = canonicalize_post_url(raw_url)
                    if canonical is not None:
                        urls.add(canonical)
        return frozenset(urls)

    def _card_matches_listing(self, card: MyPostCard, listing: ChannelListing) -> bool:
        if self._target_band_id and card.band_id != self._target_band_id:
            return False
        expected_lines = self._listing_expected_lines(listing)
        direct_urls = self._listing_direct_urls(listing)
        if expected_lines:
            card_lines = normalize_post_lines(card.body_text)
            if card_lines != expected_lines:
                return False
            if direct_urls and card.post_url not in direct_urls:
                return False
            return True
        return bool(direct_urls and card.post_url in direct_urls)

    @staticmethod
    def _find_card_locator_by_url(
        page: BandPageProtocol,
        target_post_url: str,
    ) -> BandLocatorProtocol | None:
        cards_locator = page.locator(MY_POST_CARD_WRAP_SELECTOR)
        for card_loc in cards_locator.all():
            try:
                snippet = card_loc.inner_html()
            except Exception:
                continue
            soup = BeautifulSoup(snippet, "html.parser")
            author_link = soup.select_one(POST_AUTHOR_LINK_SELECTOR)
            if author_link is None:
                continue
            raw_href = author_link.get("href", "")
            canonical = canonicalize_post_url(raw_href if isinstance(raw_href, str) else "")
            if canonical == target_post_url:
                return card_loc
        return None

    def _expand_card_and_extract_comments(
        self,
        page: BandPageProtocol,
        card: MyPostCard,
    ) -> list[RawBandComment]:
        card_loc = self._find_card_locator_by_url(page, card.post_url)
        if card_loc is None:
            raise RuntimeError(f"내 게시글 카드 DOM을 찾지 못했습니다: {card.post_url}")

        toggle_btn = card_loc.locator(COMMENT_TOGGLE_BTN_SELECTOR)
        if toggle_btn.count() == 0:
            raise RuntimeError(
                f"댓글 펼침 버튼(_commentToggleBtn)이 존재하지 않습니다: {card.post_url}"
            )

        current_expanded = (toggle_btn.get_attribute("aria-expanded") or "").strip().lower()
        if current_expanded != "true":
            toggle_btn.click()
            self._poll_until(
                page,
                lambda: (
                    (toggle_btn.get_attribute("aria-expanded") or "").strip().lower() == "true"
                ),
                timeout_ms=self._comment_expand_timeout_ms,
                error_message=(
                    f"댓글 펼침 후 aria-expanded='true' 전환을 확인하지 못했습니다: {card.post_url}"
                ),
            )

        seller_names: list[str] = list(self._seller_identities)
        if card.author.strip():
            seller_names.append(card.author.strip())

        extracted: list[RawBandComment] = []

        def _comments_loaded() -> bool:
            nonlocal extracted
            html = card_loc.inner_html()
            extracted = BandBidParser.extract_comments_from_expanded_card_html(
                html,
                seller_identities=seller_names,
            )
            return len(extracted) > 0

        self._poll_until(
            page,
            _comments_loaded,
            timeout_ms=self._comment_expand_timeout_ms,
            error_message=(
                f"댓글 {card.comment_count}개 카드에서 펼쳐진 댓글 목록"
                f"(DCommentListCollectionView)을 읽지 못했습니다: {card.post_url}"
            ),
        )
        return extracted

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
        *,
        tracked_listings: Sequence[ChannelListing] | None = None,
    ) -> tuple[SoldSignal, ...]:
        """Scan ``MY_POSTS_URL`` ONLY, expand toggles, and emit highest-bid ``SoldSignal``s."""
        source_listings = tracked_listings if tracked_listings is not None else active_listings
        candidates_to_track = [
            item
            for item in source_listings
            if item.channel_code == ChannelCode.BAND and item.account_id == self.account_id
        ]
        if not candidates_to_track:
            return ()

        visited_urls: list[str] = []
        expanded_urls: list[str] = []
        quarantined_urls: list[str] = []
        forensic_bundles: list[ForensicBundle] = []

        with self.transport.acquire_session("sync_sold"):
            try:
                self.transport.ensure_single_tab()
                page = self._acquire_page()
            except Exception as exc:
                logger.error("BAND sync_sold transport page acquisition failed: %s", exc)
                bundle = self.transport.capture_forensics("band_sync_sold_page_error")
                forensic_bundles.append(bundle)
                self._last_sync_diagnostics = BandSyncDiagnostics(
                    my_posts_verified=False,
                    visited_urls=tuple(visited_urls),
                    forensic_bundles=tuple(forensic_bundles),
                    error_detail=str(exc),
                )
                return ()

            if not self._open_verified_my_posts(page, visited_urls):
                error_msg = (
                    "내 게시글 페이지(https://www.band.us/my/post) DMyWritingView/DMyPostListView "
                    "경계 검증에 실패하여 공동 전체 피드 스캔을 차단했습니다."
                )
                logger.error(error_msg)
                self._bring_session_to_foreground()
                bundle = self.transport.capture_forensics("band_sync_sold_my_posts_boundary_failed")
                forensic_bundles.append(bundle)
                self._last_sync_diagnostics = BandSyncDiagnostics(
                    my_posts_verified=False,
                    visited_urls=tuple(visited_urls),
                    forensic_bundles=tuple(forensic_bundles),
                    error_detail=error_msg,
                )
                return ()

            if not candidates_to_track:
                initial_cards = parse_my_posts_html(
                    page.content(),
                    target_band_id=self._target_band_id or None,
                )
                self._last_sync_diagnostics = BandSyncDiagnostics(
                    my_posts_verified=True,
                    visited_urls=tuple(visited_urls),
                    scanned_card_count=len(initial_cards),
                )
                return ()

            seen_cards: dict[str, MyPostCard] = {}
            resolved_listing_ids: set[str] = set()
            signals: list[SoldSignal] = []
            stable_scrolls = 0

            for _ in range(self._max_feed_posts):
                current_html = page.content()
                if not has_my_posts_boundaries(current_html):
                    error_msg = (
                        "스크롤 도중 DMyWritingView/DMyPostListView 경계가 유실되어 "
                        "스캔을 중단했습니다."
                    )
                    logger.error(error_msg)
                    bundle = self.transport.capture_forensics("band_sync_sold_boundary_lost")
                    forensic_bundles.append(bundle)
                    self._last_sync_diagnostics = BandSyncDiagnostics(
                        my_posts_verified=False,
                        visited_urls=tuple(visited_urls),
                        scanned_card_count=len(seen_cards),
                        expanded_post_urls=tuple(expanded_urls),
                        quarantined_post_urls=tuple(quarantined_urls),
                        forensic_bundles=tuple(forensic_bundles),
                        error_detail=error_msg,
                    )
                    return tuple(signals)

                parsed_cards = parse_my_posts_html(
                    current_html,
                    target_band_id=self._target_band_id or None,
                )
                before_count = len(seen_cards)
                newly_seen: list[MyPostCard] = []
                for card in parsed_cards:
                    if card.post_url not in seen_cards:
                        seen_cards[card.post_url] = card
                        newly_seen.append(card)

                for card in newly_seen:
                    matched_listings = [
                        listing
                        for listing in candidates_to_track
                        if listing.listing_id not in resolved_listing_ids
                        and self._card_matches_listing(card, listing)
                    ]
                    if not matched_listings or card.comment_count <= 0:
                        continue

                    try:
                        comments = self._expand_card_and_extract_comments(page, card)
                        expanded_urls.append(card.post_url)
                    except Exception as exc:
                        logger.error(
                            "Fail-closed quarantine: failed expanding BAND comments on %s "
                            "(comment_count=%d), refusing to infer sale: %s",
                            card.post_url,
                            card.comment_count,
                            exc,
                        )
                        quarantined_urls.append(card.post_url)
                        bundle = self.transport.capture_forensics(
                            f"band_comment_expand_failed_{card.post_id or 'post'}"
                        )
                        forensic_bundles.append(bundle)
                        continue

                    for listing in matched_listings:
                        bid_result = BandBidParser.resolve_highest_bid(
                            comments,
                            listed_price_krw=listing.listed_price_krw,
                            min_bid_krw=self._min_bid_krw,
                            max_bid_krw=self._max_bid_krw,
                        )
                        if not bid_result.is_sold or bid_result.final_sold_price is None:
                            continue

                        raw_sku_code = listing.channel_payload.get("sku_code")
                        raw_content_uid = listing.channel_payload.get("content_uid")
                        signals.append(
                            SoldSignal(
                                channel_code=ChannelCode.BAND,
                                account_id=self.account_id,
                                remote_listing_id=(
                                    listing.remote_listing_id or card.post_id or card.post_url
                                ),
                                final_sold_price_krw=bid_result.final_sold_price,
                                sku_id=listing.sku_id,
                                sku_code=raw_sku_code if isinstance(raw_sku_code, str) else None,
                                content_uid=(
                                    raw_content_uid if isinstance(raw_content_uid, str) else None
                                ),
                                remote_url=card.post_url,
                                price_source=bid_result.price_source,
                                winning_bidder_name=bid_result.winning_bidder_name,
                                winning_comment_text=bid_result.winning_comment_text,
                                raw_metadata={
                                    "listing_id": listing.listing_id,
                                    "post_url": card.post_url,
                                    "band_id": card.band_id,
                                    "post_id": card.post_id,
                                    "comment_count": card.comment_count,
                                    "valid_bid_count": bid_result.valid_bid_count,
                                    "cancelled_bid_count": bid_result.cancelled_bid_count,
                                    "comments_considered": bid_result.comments_considered,
                                },
                            )
                        )
                        resolved_listing_ids.add(listing.listing_id)

                if len(seen_cards) >= self._max_feed_posts:
                    break
                if len(resolved_listing_ids) >= len(candidates_to_track):
                    break

                try:
                    page.evaluate("window.scrollBy(0, Math.max(600, window.innerHeight))")
                    page.wait_for_timeout(350.0)
                except Exception:
                    break

                if len(seen_cards) == before_count:
                    stable_scrolls += 1
                    if stable_scrolls >= 2:
                        break
                else:
                    stable_scrolls = 0

            self._last_sync_diagnostics = BandSyncDiagnostics(
                my_posts_verified=True,
                visited_urls=tuple(visited_urls),
                scanned_card_count=len(seen_cards),
                expanded_post_urls=tuple(expanded_urls),
                quarantined_post_urls=tuple(quarantined_urls),
                forensic_bundles=tuple(forensic_bundles),
            )
            return tuple(signals)

    def _resolve_mutation_target(
        self,
        listing_or_id: ChannelListing | str,
        remote_url: str | None = None,
    ) -> tuple[str, str | None, tuple[str, ...], bool]:
        if isinstance(listing_or_id, ChannelListing):
            resolved_id = (listing_or_id.remote_listing_id or listing_or_id.listing_id).strip()
            raw_url = remote_url if remote_url is not None else listing_or_id.remote_url
            expected_lines = self._listing_expected_lines(listing_or_id)
            is_reserved = listing_or_id.listing_status == ListingStatus.RESERVED or (
                resolved_id.startswith("reserved://") and not raw_url
            )
        else:
            resolved_id = str(listing_or_id or "").strip()
            raw_url = remote_url
            expected_lines = ()
            is_reserved = resolved_id.startswith("reserved://") and not raw_url

        if not resolved_id and not (raw_url and raw_url.strip()):
            raise ValueError("remote_listing_id or remote_url must be non-empty")

        canonical_url = canonicalize_post_url(raw_url or "") or canonicalize_post_url(resolved_id)
        if (
            canonical_url is None
            and self._target_band_id
            and re.fullmatch(r"\d+", resolved_id) is not None
        ):
            canonical_url = canonicalize_post_url(
                f"https://www.band.us/band/{self._target_band_id}/post/{resolved_id}"
            )

        return resolved_id or (canonical_url or ""), canonical_url, expected_lines, is_reserved

    def _locate_card_on_my_posts(
        self,
        page: BandPageProtocol,
        *,
        canonical_url: str | None,
        expected_lines: tuple[str, ...],
    ) -> tuple[MyPostCard, BandLocatorProtocol] | None:
        stable_scrolls = 0
        seen_urls: set[str] = set()
        for _ in range(self._max_feed_posts):
            cards = parse_my_posts_html(
                page.content(),
                target_band_id=self._target_band_id or None,
            )
            before = len(seen_urls)
            for card in cards:
                seen_urls.add(card.post_url)
                url_match = canonical_url is not None and card.post_url == canonical_url
                body_match = (
                    canonical_url is None
                    and bool(expected_lines)
                    and normalize_post_lines(card.body_text) == expected_lines
                )
                if url_match or body_match:
                    locator = self._find_card_locator_by_url(page, card.post_url)
                    if locator is not None:
                        return card, locator

            if len(seen_urls) >= self._max_feed_posts:
                break
            try:
                page.evaluate("window.scrollBy(0, Math.max(600, window.innerHeight))")
                page.wait_for_timeout(350.0)
            except Exception:
                break
            if len(seen_urls) == before:
                stable_scrolls += 1
                if stable_scrolls >= 2:
                    break
            else:
                stable_scrolls = 0
        return None

    def _delist_reserved_post(
        self,
        page: BandPageProtocol,
        *,
        resolved_id: str,
        expected_lines: tuple[str, ...],
        reason: str,
    ) -> MutationOutcome:
        page.goto(self._band_url)
        page.get_by_role("complementary").get_by_role(
            "button",
            name="글쓰기",
            exact=True,
        ).wait_for(timeout=self._ui_timeout_ms)

        previous_count = self._read_reserved_post_count(page)
        if previous_count <= 0:
            raise RuntimeError("예약된 게시글이 0건이어서 삭제 대상 예약글을 찾지 못했습니다.")

        page.get_by_role("link", name=_RESERVED_LINK_RE).click()
        page.get_by_role("main").get_by_role(
            "heading",
            name=_RESERVED_HEADING_RE,
        ).wait_for(timeout=self._ui_timeout_ms)

        match_hint = ""
        if expected_lines:
            match_hint = expected_lines[0]
        elif resolved_id.startswith("reserved://"):
            parts = resolved_id[len("reserved://") :].split("/", 2)
            if len(parts) == 3:
                match_hint = parts[2]

        rows_locator = page.get_by_role("main").get_by_role("list").locator("li")
        if match_hint:
            rows_locator = rows_locator.filter(has_text=match_hint)
        candidates = list(rows_locator.all())
        if not candidates:
            raise RuntimeError(f"예약 목록에서 삭제 대상 행을 찾지 못했습니다: {resolved_id}")

        target_row = candidates[0]
        delete_btn = target_row.get_by_role("button", name=_DELETE_ACTION_RE)
        if delete_btn.count() > 0:
            delete_btn.first.click()
        else:
            more_btn = target_row.get_by_role("button", name="글 옵션", exact=True)
            more_btn.click()
            page.get_by_role("button", name=_DELETE_ACTION_RE).first.click()

        confirm_dialog = page.get_by_role("dialog")
        if confirm_dialog.count() > 0:
            confirm_btn = confirm_dialog.get_by_role("button", name=_CONFIRM_DELETE_RE)
            if confirm_btn.count() > 0:
                confirm_btn.first.click()

        page.goto(self._band_url)
        page.get_by_role("complementary").get_by_role(
            "button",
            name="글쓰기",
            exact=True,
        ).wait_for(timeout=self._ui_timeout_ms)

        expected_after = previous_count - 1
        self._poll_until(
            page,
            lambda: self._read_reserved_post_count(page) == expected_after,
            timeout_ms=self._verify_timeout_ms,
            error_message=(
                f"예약글 삭제 후 개수 감소({previous_count} -> {expected_after})를 "
                "확인하지 못했습니다."
            ),
        )

        return MutationOutcome.verified_ok(
            remote_listing_id=resolved_id,
            metadata={
                "reason": reason,
                "action": "RESERVED_POST_DELETED",
                "previous_reserved_count": previous_count,
                "reserved_count": expected_after,
            },
        )

    @staticmethod
    def _comment_collection_text(card_locator: BandLocatorProtocol) -> str:
        soup = BeautifulSoup(card_locator.inner_html(), "html.parser")
        collection = soup.select_one(COMMENT_COLLECTION_SELECTOR)
        return collection.get_text(" ", strip=True) if collection is not None else ""

    def _comment_sold_out_and_verify(
        self,
        page: BandPageProtocol,
        *,
        target_card: MyPostCard,
        card_locator: BandLocatorProtocol,
        resolved_id: str,
        reason: str,
    ) -> MutationOutcome:
        """Preserve a commented post and add exactly one seller sold-out comment."""
        toggle = card_locator.locator(COMMENT_TOGGLE_BTN_SELECTOR)
        if toggle.count() == 0:
            raise RuntimeError(f"댓글 존재 확인용 토글이 없습니다: {target_card.post_url}")
        if (toggle.get_attribute("aria-expanded") or "").strip().lower() != "true":
            toggle.click()
            self._poll_until(
                page,
                lambda: (toggle.get_attribute("aria-expanded") or "").strip().lower() == "true",
                timeout_ms=self._comment_expand_timeout_ms,
                error_message=f"댓글을 펼치지 못했습니다: {target_card.post_url}",
            )

        already_commented = _normalize_line(_SOLD_OUT_COMMENT) in _normalize_line(
            self._comment_collection_text(card_locator)
        )
        if not already_commented:
            textbox = card_locator.get_by_role("textbox", name=_COMMENT_INPUT_RE)
            if textbox.count() == 0:
                textbox = card_locator.locator(
                    "textarea._commentInput, textarea[placeholder*='댓글'], "
                    "[contenteditable='true'][data-placeholder*='댓글']"
                )
            if textbox.count() == 0:
                raise RuntimeError(
                    f"판매완료 댓글 입력창을 찾지 못했습니다: {target_card.post_url}"
                )
            textbox.fill(_SOLD_OUT_COMMENT)
            submit = card_locator.get_by_role("button", name=_COMMENT_SUBMIT_RE)
            if submit.count() == 0:
                submit = card_locator.locator("button._btnSubmit, button[type='submit']")
            if submit.count() == 0:
                raise RuntimeError(
                    f"판매완료 댓글 등록 버튼을 찾지 못했습니다: {target_card.post_url}"
                )
            submit.first.click()
            self._poll_until(
                page,
                lambda: _normalize_line(_SOLD_OUT_COMMENT)
                in _normalize_line(self._comment_collection_text(card_locator)),
                timeout_ms=self._verify_timeout_ms,
                error_message=f"판매완료 댓글 등록을 검증하지 못했습니다: {target_card.post_url}",
            )

        return MutationOutcome.verified_ok(
            remote_listing_id=resolved_id,
            detail="commented_sold_out",
            metadata={
                "reason": reason,
                "action": (
                    "SOLD_OUT_COMMENT_EXISTS"
                    if already_commented
                    else "SOLD_OUT_COMMENTED"
                ),
                "remote_url": target_card.post_url,
            },
        )

    @overload
    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome: ...

    @overload
    def delist(
        self,
        listing: str,
        remote_url: str | None = None,
        *,
        reason: str = "",
    ) -> MutationOutcome: ...

    def delist(
        self,
        listing: ChannelListing | str,
        remote_url: str | None = None,
        *,
        reason: str = "",
    ) -> MutationOutcome:
        """Delist a BAND post, preserving public posts that already have comments."""
        resolved_id, canonical_url, expected_lines, is_reserved = self._resolve_mutation_target(
            listing,
            remote_url,
        )

        with self.transport.acquire_session("delist"):
            try:
                if canonical_url is not None and self._target_band_id:
                    url_band_id = extract_band_id(canonical_url)
                    if url_band_id != self._target_band_id:
                        raise RuntimeError(
                            f"대상 밴드 ID({self._target_band_id})와 불일치하는 게시글 삭제 차단: "
                            f"{canonical_url}"
                        )

                self.transport.ensure_single_tab()
                page = self._acquire_page()

                if is_reserved and canonical_url is None:
                    return self._delist_reserved_post(
                        page,
                        resolved_id=resolved_id,
                        expected_lines=expected_lines,
                        reason=reason,
                    )

                visited_urls: list[str] = []
                if not self._open_verified_my_posts(page, visited_urls):
                    raise RuntimeError(
                        "내 게시글 페이지(/my/post) 진입 및 경계 검증에 실패해 삭제를 중단했습니다."
                    )

                located = self._locate_card_on_my_posts(
                    page,
                    canonical_url=canonical_url,
                    expected_lines=expected_lines,
                )
                if located is None:
                    raise RuntimeError(
                        f"내 게시글 목록에서 삭제 대상 게시글을 찾지 못했습니다: "
                        f"{canonical_url or resolved_id}"
                    )

                target_card, card_locator = located
                # Never delete a post with public comments, regardless of which
                # channel triggered the cross-channel delist. Preserve the thread
                # and add only the seller's sold-out notice.
                if target_card.comment_count > 0:
                    return self._comment_sold_out_and_verify(
                        page,
                        target_card=target_card,
                        card_locator=card_locator,
                        resolved_id=resolved_id,
                        reason=reason,
                    )

                more_btn = card_locator.locator(POST_MORE_BTN_SELECTOR)
                if more_btn.count() == 0:
                    more_btn = card_locator.get_by_role("button", name="글 옵션", exact=True)
                more_btn.click()

                card_delete = card_locator.get_by_role("button", name=_DELETE_ACTION_RE)
                if card_delete.count() > 0:
                    card_delete.first.click()
                else:
                    menu_delete = card_locator.get_by_role("menuitem", name=_DELETE_ACTION_RE)
                    if menu_delete.count() > 0:
                        menu_delete.first.click()
                    else:
                        page.get_by_role("button", name=_DELETE_ACTION_RE).first.click()

                confirm_dialog = page.get_by_role("dialog")
                if confirm_dialog.count() > 0:
                    confirm_btn = confirm_dialog.get_by_role("button", name=_CONFIRM_DELETE_RE)
                    if confirm_btn.count() > 0:
                        confirm_btn.first.click()

                # Re-open /my/post and verify the card is positively gone!
                if not self._open_verified_my_posts(page, visited_urls):
                    raise RuntimeError(
                        "게시글 삭제 후 /my/post 재검증 경계 확인에 실패했습니다."
                    )

                still_present = self._locate_card_on_my_posts(
                    page,
                    canonical_url=target_card.post_url,
                    expected_lines=(),
                )
                if still_present is not None:
                    raise RuntimeError(
                        "삭제 요청 후에도 게시글이 /my/post에 남아 있습니다: "
                        f"{target_card.post_url}"
                    )

                return MutationOutcome.verified_ok(
                    remote_listing_id=resolved_id,
                    metadata={
                        "reason": reason,
                        "action": "MY_POST_DELETED",
                        "remote_url": target_card.post_url,
                    },
                )
            except Exception as exc:
                logger.error(
                    "Fail-closed quarantine during BAND delist for %s (reason=%r): %s",
                    resolved_id,
                    reason,
                    exc,
                )
                bundle = self.transport.capture_forensics(f"band_delist_failed_{resolved_id}")
                return MutationOutcome.quarantine_reconcile(
                    error_detail=str(exc),
                    remote_listing_id=resolved_id,
                    forensic_bundle=bundle,
                    metadata={
                        "reason": reason,
                        "remote_url": canonical_url,
                    },
                )

    @overload
    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome: ...

    @overload
    def update_price(
        self,
        listing: str,
        new_price_krw: int,
        *,
        remote_url: str | None = None,
    ) -> MutationOutcome: ...

    def update_price(
        self,
        listing: ChannelListing | str,
        new_price_krw: int,
        *,
        remote_url: str | None = None,
    ) -> MutationOutcome:
        """Update BAND own-post price line and verify server-side DOM reflection."""
        validated_price = _validate_krw_int(new_price_krw, "new_price_krw")
        resolved_id, canonical_url, expected_lines, _is_reserved = self._resolve_mutation_target(
            listing,
            remote_url,
        )

        with self.transport.acquire_session("update_price"):
            try:
                if canonical_url is not None and self._target_band_id:
                    url_band_id = extract_band_id(canonical_url)
                    if url_band_id != self._target_band_id:
                        raise RuntimeError(
                            f"대상 밴드 ID({self._target_band_id})와 불일치하는 게시글 수정 차단: "
                            f"{canonical_url}"
                        )

                self.transport.ensure_single_tab()
                page = self._acquire_page()
                visited_urls: list[str] = []
                if not self._open_verified_my_posts(page, visited_urls):
                    raise RuntimeError(
                        "내 게시글 페이지(/my/post) 진입 및 경계 검증에 실패해 "
                        "가격 수정을 중단했습니다."
                    )

                located = self._locate_card_on_my_posts(
                    page,
                    canonical_url=canonical_url,
                    expected_lines=expected_lines,
                )
                if located is None:
                    raise RuntimeError(
                        f"내 게시글 목록에서 가격 수정 대상 게시글을 찾지 못했습니다: "
                        f"{canonical_url or resolved_id}"
                    )

                target_card, card_locator = located
                updated_body = replace_band_price_line(target_card.body_text, validated_price)

                more_btn = card_locator.locator(POST_MORE_BTN_SELECTOR)
                if more_btn.count() == 0:
                    more_btn = card_locator.get_by_role("button", name="글 옵션", exact=True)
                more_btn.click()

                card_edit = card_locator.get_by_role("button", name=_EDIT_ACTION_RE)
                if card_edit.count() > 0:
                    card_edit.first.click()
                else:
                    menu_edit = card_locator.get_by_role("menuitem", name=_EDIT_ACTION_RE)
                    if menu_edit.count() > 0:
                        menu_edit.first.click()
                    else:
                        page.get_by_role("button", name=_EDIT_ACTION_RE).first.click()

                edit_dialog = page.get_by_role("dialog", name="글쓰기", exact=True)
                editor = edit_dialog.get_by_role(
                    "textbox",
                    name="새로운 소식을 남겨보세요.",
                    exact=True,
                )
                editor.fill(updated_body)
                confirm_edit_btn = next(
                    (
                        candidate
                        for candidate in (
                            edit_dialog.get_by_role("button", name=label, exact=True)
                            for label in _CONFIRM_EDIT_NAMES
                        )
                        if candidate.count() > 0
                    ),
                    None,
                )
                if confirm_edit_btn is None:
                    raise RuntimeError(
                        "글 수정 저장 버튼(완료/확인)을 찾지 못했습니다. "
                        "자동 재시도 없이 격리합니다."
                    )
                confirm_edit_btn.first.click()
                edit_dialog.wait_for(state="hidden", timeout=self._submit_timeout_ms)

                if not self._open_verified_my_posts(page, visited_urls):
                    raise RuntimeError(
                        "가격 수정 후 /my/post 재검증 경계 확인에 실패했습니다."
                    )

                refreshed = self._locate_card_on_my_posts(
                    page,
                    canonical_url=target_card.post_url,
                    expected_lines=(),
                )
                if refreshed is None:
                    raise RuntimeError(
                        f"가격 수정 후 게시글을 다시 찾지 못했습니다: {target_card.post_url}"
                    )
                refreshed_card, _ = refreshed
                if normalize_post_lines(refreshed_card.body_text) != normalize_post_lines(
                    updated_body
                ):
                    raise RuntimeError(
                        f"가격 수정 내용이 서버 DOM에 반영되지 않았습니다 "
                        f"(현재={refreshed_card.body_text!r}, 기대={updated_body!r})."
                    )

                return MutationOutcome.verified_ok(
                    remote_listing_id=resolved_id,
                    updated_price_krw=validated_price,
                    metadata={
                        "remote_url": target_card.post_url,
                        "updated_body": updated_body,
                    },
                )
            except Exception as exc:
                logger.error(
                    "Fail-closed quarantine during BAND update_price for %s (-> %d KRW): %s",
                    resolved_id,
                    validated_price,
                    exc,
                )
                bundle = self.transport.capture_forensics(f"band_update_price_failed_{resolved_id}")
                return MutationOutcome.quarantine_reconcile(
                    error_detail=str(exc),
                    remote_listing_id=resolved_id,
                    forensic_bundle=bundle,
                    metadata={
                        "remote_url": canonical_url,
                        "requested_price_krw": validated_price,
                    },
                )


__all__ = [
    "MAX_BAND_PHOTOS",
    "MAX_RESERVED_POSTS",
    "MIN_BAND_PHOTOS",
    "SUPPORTED_PHOTO_EXTENSIONS",
    "BandAdapter",
    "BandLocatorProtocol",
    "BandPageProtocol",
    "BandSyncDiagnostics",
    "MyPostCard",
    "format_band_listing_body",
    "format_band_price_token",
    "has_my_posts_boundaries",
    "normalize_post_lines",
    "parse_my_posts_html",
    "replace_band_price_line",
]
