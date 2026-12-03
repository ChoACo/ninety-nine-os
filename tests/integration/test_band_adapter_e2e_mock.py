"""End-to-end mock integration tests for PR-3.3 ``BandAdapter`` over ``WebCDPTransport``.

Exercises the complete ``ChannelAdapter[WebCDPTransport]`` contract deterministically
without launching a real Chrome binary:
- ``health_check()``: CDP connection, ``글쓰기`` login check, and 0..30 reserved slot reporting
- ``publish()``: ``dry_run=True`` non-submission guarantee, ``dry_run=False`` count increment +
  multiset row-diff verification, 30-post cap blocking, and post-click timeout quarantine into
  ``ListingStatus.RECONCILE_REQUIRED`` with forensic snapshot & zero retries
- ``sync_sold()``: strict ``MY_POSTS_URL`` boundary enforcement (zero fallback to community feed),
  collapsed ``_commentToggleBtn`` expansion (``aria-expanded="false"`` -> ``"true"``), highest-bid
  extraction via ``BandBidParser``, and fail-closed quarantine on toggle failure
- ``delist()`` & ``update_price()``: verified removal/edit on ``/my/post`` & scheduled queue,
  plus fail-closed ``reconcile_required=True`` quarantine when server reflection fails
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from nnos.channels import ChannelRegistry, PublishRequest
from nnos.channels.band import (
    MAX_RESERVED_POSTS,
    MY_POSTS_URL,
    BandAdapter,
    BandLocatorProtocol,
    BandPageProtocol,
)
from nnos.channels.band.selectors import (
    COMMENT_TOGGLE_BTN_SELECTOR,
    MY_POST_CARD_WRAP_SELECTOR,
    MY_POST_LIST_SELECTOR,
    MY_POST_TAB_SELECTOR,
    MY_WRITING_VIEW_SELECTOR,
    POST_MORE_BTN_SELECTOR,
)
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.transports import DEFAULT_BAND_URL, WebCDPTransport


def _make_sku(
    sku_id: str = "sku_band_001",
    *,
    brand: str = "푸마",
    size: str = "XL",
    price_krw: int = 5_000,
) -> Sku:
    return Sku(
        sku_id=sku_id,
        sku_code=f"NN-{sku_id.upper()}",
        content_uid="a" * 64,
        state=SkuState.LISTED,
        title=f"{brand} 빈티지 스웻셔츠",
        brand=brand,
        size=size,
        category="맨투맨",
        gender_target=GenderTarget.MEN,
        sourcing_cost_krw=2_000,
        base_list_price_krw=15_000,
        band_list_price_krw=price_krw,
    )


def _create_test_photos(tmp_path: Path, count: int = 4, prefix: str = "shot") -> tuple[Path, ...]:
    folder = tmp_path / "media" / prefix
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        photo = folder / f"{prefix}_{idx:02d}.jpg"
        photo.write_bytes(b"\xff\xd8\xff\xe0JFIF-mock-" + str(idx).encode("ascii"))
        paths.append(photo)
    return tuple(paths)


@dataclass
class MockScheduledPost:
    """In-memory scheduled reservation item inside BAND ``예약된 게시글``."""

    schedule_key: str
    body_text: str
    schedule_badge: str  # e.g. "12월 2일 오전 10:00 예약"
    full_schedule_label: str  # e.g. "2026년 12월 2일 오전 10:00"
    photos: tuple[str, ...]


@dataclass
class MockCommentEntry:
    """Simulated comment inside ``DCommentListCollectionView`` once expanded."""

    author: str
    body: str
    profile_slug: str = "member"


@dataclass
class MockMyPostEntry:
    """Simulated seller post on ``https://www.band.us/my/post``."""

    post_id: str
    band_id: str
    author: str
    body_text: str
    comment_count: int
    comments: list[MockCommentEntry] = field(default_factory=list)
    expanded: bool = False
    more_menu_open: bool = False

    @property
    def canonical_url(self) -> str:
        return f"https://www.band.us/band/{self.band_id}/post/{self.post_id}"

    def render_card_html(self) -> str:
        escaped_author = html.escape(self.author)
        escaped_lines = "<br>".join(
            html.escape(line) for line in self.body_text.splitlines()
        )
        aria_expanded = "true" if self.expanded else "false"
        comments_html = ""
        if self.expanded:
            rendered_items: list[str] = []
            for idx, item in enumerate(self.comments):
                rendered_items.append(
                    f'<div class="commentItem" data-viewname="DCommentView">'
                    f'<span class="commentWriter">'
                    f'<a href="/profile/{html.escape(item.profile_slug)}_{idx}" class="text">'
                    f"{html.escape(item.author)}</a></span>"
                    f'<div class="commentText">{html.escape(item.body)}</div>'
                    f"</div>"
                )
            comments_html = "".join(rendered_items)

        return f"""
<div class="cCard -extension gContentCardShadow skin9">
  <h1 class="feedTitBand">
    <a href="/band/{self.band_id}/post" class="tit _linkBandName">다미네 구제</a>
  </h1>
  <article class="cContentsCard _postMainWrap">
    <div data-viewname="DPostListItemView">
      <div data-viewname="DPostAuthorView" class="postWriter">
        <div class="postWriterInfoWrap">
          <a href="https://band.us/band/{self.band_id}/post/{self.post_id}" class="text">
            {escaped_author}
          </a>
        </div>
      </div>
      <div class="postBody">
        <div data-viewname="DPostTextView">
          <div class="postText _postText">
            <p class="txtBody">{escaped_lines}</p>
          </div>
        </div>
      </div>
    </div>
    <div data-viewname="DPostMoreOptionListView">
      <div class="postFunction _postFunctionWrap">
        <button type="button" class="postSet _btnPostMore" aria-expanded="false">글 옵션</button>
      </div>
    </div>
    <div data-viewname="DPostCountView" class="dPostCountView">
      <div class="postCount">
        <button type="button" class="comment _commentCountBtn">
          댓글<span class="count">{self.comment_count}</span>
        </button>
        <button
          type="button"
          class="commentToggle _commentToggleBtn"
          aria-expanded="{aria_expanded}"
          aria-label="댓글접기/펼치기"
        ></button>
      </div>
    </div>
    <div data-viewname="DPostCommentMainView">
      <div data-viewname="DCommentListCollectionView" class="sCommentList">
        {comments_html}
      </div>
    </div>
  </article>
</div>
""".strip()


class MockBandServerState:
    """Deterministic Naver Band UI + server state with fault-injection controls."""

    def __init__(self, *, band_id: str = "72376285") -> None:
        self.band_id = band_id
        self.logged_in = True
        self.scheduled_posts: list[MockScheduledPost] = []
        self.my_posts: list[MockMyPostEntry] = []

        # Audit counters
        self.goto_history: list[str] = []
        self.reserve_submit_clicks: int = 0
        self.cancel_clicks: int = 0
        self.toggle_clicks_by_post_id: dict[str, int] = {}
        self.delete_clicks: int = 0
        self.comment_submit_clicks: int = 0
        self.screenshots_saved: list[Path] = []

        # Fault-injection knobs
        self.keep_reserved_count_stale_after_submit: bool = False
        self.omit_new_row_after_submit: bool = False
        self.raise_on_dialog_hide_after_submit: Exception | None = None
        self.my_posts_redirect_url: str | None = None
        self.my_posts_render_normal_feed_without_boundary: bool = False
        self.raise_on_goto_my_posts: Exception | None = None
        self.stuck_comment_toggle_post_ids: set[str] = set()
        self.empty_comments_after_expand_post_ids: set[str] = set()
        self.ignore_delete_on_server: bool = False
        self.ignore_price_update_on_server: bool = False


class _MockLocator:
    """Composable Playwright-compatible ``BandLocatorProtocol`` implementation."""

    def __init__(
        self,
        *,
        count_fn: Callable[[], int] = lambda: 1,
        click_fn: Callable[[], None] | None = None,
        fill_fn: Callable[[str], None] | None = None,
        check_fn: Callable[[], None] | None = None,
        press_fn: Callable[[str], None] | None = None,
        set_files_fn: Callable[[Sequence[str]], None] | None = None,
        wait_fn: Callable[[Any, float | None], None] | None = None,
        text_fn: Callable[[], str] = lambda: "",
        html_fn: Callable[[], str] = lambda: "",
        attr_fn: Callable[[str], str | None] = lambda _name: None,
        eval_fn: Callable[[str], Any] | None = None,
        eval_all_fn: Callable[[str], Any] | None = None,
        items_fn: Callable[[], list[_MockLocator]] | None = None,
        role_resolver: Callable[[Any, Any, bool], _MockLocator] | None = None,
        text_resolver: Callable[[Any, bool], _MockLocator] | None = None,
        css_resolver: Callable[[str], _MockLocator] | None = None,
        filter_fn: Callable[[Any, Any], _MockLocator] | None = None,
        tag: str = "locator",
    ) -> None:
        self._count_fn = count_fn
        self._click_fn = click_fn
        self._fill_fn = fill_fn
        self._check_fn = check_fn
        self._press_fn = press_fn
        self._set_files_fn = set_files_fn
        self._wait_fn = wait_fn
        self._text_fn = text_fn
        self._html_fn = html_fn
        self._attr_fn = attr_fn
        self._eval_fn = eval_fn
        self._eval_all_fn = eval_all_fn
        self._items_fn = items_fn
        self._role_resolver = role_resolver
        self._text_resolver = text_resolver
        self._css_resolver = css_resolver
        self._filter_fn = filter_fn
        self._tag = tag

    @staticmethod
    def empty(tag: str = "empty") -> _MockLocator:
        def _missing_wait(_state: Any, _timeout: float | None) -> None:
            raise TimeoutError(f"Element not found: {tag}")

        return _MockLocator(count_fn=lambda: 0, wait_fn=_missing_wait, tag=tag)

    @property
    def first(self) -> BandLocatorProtocol:
        items = self._items_fn() if self._items_fn is not None else None
        if items:
            return items[0]
        return self

    def nth(self, index: int) -> BandLocatorProtocol:
        items = self._items_fn() if self._items_fn is not None else None
        if items is not None:
            if 0 <= index < len(items):
                return items[index]
            return _MockLocator.empty(f"{self._tag}.nth({index})")
        if index < self.count():
            return self
        return _MockLocator.empty(f"{self._tag}.nth({index})")

    def all(self) -> Sequence[BandLocatorProtocol]:
        if self._items_fn is not None:
            return tuple(self._items_fn())
        return (self,) if self.count() > 0 else ()

    def count(self) -> int:
        if self._items_fn is not None:
            return len(self._items_fn())
        return self._count_fn()

    def get_by_role(
        self,
        role: Any,
        *,
        name: Any = None,
        exact: bool = False,
    ) -> BandLocatorProtocol:
        if self._role_resolver is not None:
            return self._role_resolver(role, name, exact)
        return _MockLocator.empty(f"{self._tag}:role({role},{name})")

    def get_by_text(self, text: Any, *, exact: bool = False) -> BandLocatorProtocol:
        if self._text_resolver is not None:
            return self._text_resolver(text, exact)
        content = self.inner_text()
        matched = (
            (content == text if exact else str(text) in content)
            if isinstance(text, str)
            else bool(text.search(content))
        )
        return (
            _MockLocator(count_fn=lambda: 1 if matched else 0)
            if matched
            else _MockLocator.empty()
        )

    def locator(self, selector: str) -> BandLocatorProtocol:
        if self._css_resolver is not None:
            return self._css_resolver(selector)
        return _MockLocator.empty(f"{self._tag}:css({selector})")

    def filter(self, *, has: Any = None, has_text: Any = None) -> BandLocatorProtocol:
        if self._filter_fn is not None:
            return self._filter_fn(has, has_text)
        if self._items_fn is not None:
            items = self._items_fn()
            filtered: list[_MockLocator] = []
            for item in items:
                txt = item.inner_text()
                ok = True
                if has_text is not None:
                    if isinstance(has_text, str):
                        ok = has_text in txt
                    else:
                        ok = bool(has_text.search(txt))
                if ok:
                    filtered.append(item)
            return _MockLocator(items_fn=lambda: filtered, tag=f"{self._tag}.filtered")
        if has is not None and isinstance(has, _MockLocator):
            return self if has.count() > 0 else _MockLocator.empty()
        return self

    def click(self, *, timeout: float | None = None) -> None:
        _ = timeout
        if self.count() == 0:
            raise TimeoutError(f"Cannot click missing locator: {self._tag}")
        if self._click_fn is not None:
            self._click_fn()

    def fill(self, value: str, *, timeout: float | None = None) -> None:
        _ = timeout
        if self.count() == 0:
            raise TimeoutError(f"Cannot fill missing locator: {self._tag}")
        if self._fill_fn is not None:
            self._fill_fn(value)

    def check(self, *, timeout: float | None = None) -> None:
        _ = timeout
        if self.count() == 0:
            raise TimeoutError(f"Cannot check missing locator: {self._tag}")
        if self._check_fn is not None:
            self._check_fn()

    def press(self, key: str, *, timeout: float | None = None) -> None:
        _ = timeout
        if self._press_fn is not None:
            self._press_fn(key)

    def set_input_files(
        self,
        files: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> None:
        _ = timeout
        if self._set_files_fn is not None:
            self._set_files_fn(files)

    def wait_for(
        self,
        *,
        state: Any = None,
        timeout: float | None = None,
    ) -> None:
        if self._wait_fn is not None:
            self._wait_fn(state, timeout)
            return
        if state == "hidden":
            if self.count() > 0:
                raise TimeoutError(f"Locator did not hide: {self._tag}")
            return
        if self.count() == 0:
            raise TimeoutError(f"Locator not visible: {self._tag}")

    def inner_text(self, *, timeout: float | None = None) -> str:
        _ = timeout
        return self._text_fn()

    def inner_html(self, *, timeout: float | None = None) -> str:
        _ = timeout
        return self._html_fn()

    def get_attribute(self, name: str, *, timeout: float | None = None) -> str | None:
        _ = timeout
        return self._attr_fn(name)

    def evaluate(self, expression: str) -> Any:
        if self._eval_fn is not None:
            return self._eval_fn(expression)
        return ""

    def evaluate_all(self, expression: str) -> Any:
        if self._eval_all_fn is not None:
            return self._eval_all_fn(expression)
        return ""


def _name_matches(candidate: str, expected: Any, exact: bool) -> bool:
    if expected is None:
        return True
    if isinstance(expected, str):
        return candidate == expected if exact else expected in candidate
    return bool(expected.search(candidate))


class MockBandPage:
    """Stateful Playwright ``Page`` + ``CdpPageHandle`` double backed by ``MockBandServerState``."""

    def __init__(self, state: MockBandServerState, *, initial_url: str = DEFAULT_BAND_URL) -> None:
        self.state = state
        self._url = initial_url
        self._closed = False
        self._default_timeout = 15_000.0

        # Ephemeral UI state on the current page
        self._view_mode: str = "band_home"  # band_home | reserved_list | my_posts | other
        self._editor_open: bool = False
        self._editor_text: str = ""
        self._staged_photos: list[str] = []
        self._attached_photos: list[str] = []
        self._photo_dialog_open: bool = False
        self._settings_dialog_open: bool = False
        self._schedule_checked: bool = False
        self._picked_date_raw: str = ""
        self._picked_time_text: str = ""
        self._schedule_summary: str = ""
        self._editing_post_entry: MockMyPostEntry | None = None
        self._pending_delete_callback: Callable[[], None] | None = None

    @property
    def url(self) -> str:
        return self._url

    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True

    def set_default_timeout(self, timeout: float) -> None:
        self._default_timeout = timeout

    def wait_for_timeout(self, timeout: float) -> None:
        _ = timeout

    def evaluate(self, expression: str) -> Any:
        _ = expression
        return None

    def screenshot_bytes(self) -> bytes | None:
        return b"\x89PNG\r\n\x1a\nmock-band-screenshot"

    def screenshot(
        self,
        *,
        path: str | Path | None = None,
        full_page: bool = False,
    ) -> bytes:
        _ = full_page
        payload = b"\x89PNG\r\n\x1a\nmock-band-screenshot"
        if path is not None:
            dest = Path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
            self.state.screenshots_saved.append(dest)
        return payload

    def goto(self, url: str) -> None:
        self.state.goto_history.append(url)
        self._editor_open = False
        self._photo_dialog_open = False
        self._settings_dialog_open = False
        self._editing_post_entry = None
        self._pending_delete_callback = None

        if url == MY_POSTS_URL:
            if self.state.raise_on_goto_my_posts is not None:
                raise self.state.raise_on_goto_my_posts
            if self.state.my_posts_redirect_url is not None:
                self._url = self.state.my_posts_redirect_url
                self._view_mode = "other"
                return
            self._url = MY_POSTS_URL
            self._view_mode = "my_posts"
            return

        self._url = url
        if f"/band/{self.state.band_id}" in url:
            self._view_mode = "band_home"
        else:
            self._view_mode = "other"

    def content(self) -> str:
        if self._view_mode == "my_posts":
            if self.state.my_posts_render_normal_feed_without_boundary:
                # Simulate normal community feed lacking DMyWritingView / DMyPostListView!
                cards = "\n".join(entry.render_card_html() for entry in self.state.my_posts)
                return f"<html><body><div data-viewname='DBandFeedView'>{cards}</div></body></html>"

            cards = "\n".join(entry.render_card_html() for entry in self.state.my_posts)
            return (
                '<main id="content" role="main">'
                '<div data-viewname="DMyWritingView">'
                '<div class="uHeaderWrap"><header class="header">'
                '<h1 class="title">내가 쓴 글</h1></header></div>'
                '<ul class="userPostNav">'
                '<li><a href="/my/post" class="navItem _myPostLInk active">게시글</a></li>'
                "</ul>"
                f'<div class="_content"><div data-viewname="DMyPostListView">{cards}</div></div>'
                "</div></main>"
            )

        return (
            f"<html><body><div data-band='{self.state.band_id}' "
            f"data-editor='{self._editor_open}' "
            f"data-reserved='{len(self.state.scheduled_posts)}'>BAND</div></body></html>"
        )

    def _build_reserved_row_locator(self, post: MockScheduledPost) -> _MockLocator:
        row_text = f"{post.body_text}\n{post.schedule_badge}"
        img_joined = "|".join(post.photos)

        def _open_detail() -> None:
            self._editor_open = True
            self._editor_text = post.body_text
            self._attached_photos = list(post.photos)
            self._schedule_summary = post.full_schedule_label

        def _stage_delete() -> None:
            def _confirm() -> None:
                self.state.delete_clicks += 1
                if not self.state.ignore_delete_on_server:
                    self.state.scheduled_posts = [
                        p for p in self.state.scheduled_posts if p.schedule_key != post.schedule_key
                    ]
                self._pending_delete_callback = None

            self._pending_delete_callback = _confirm

        def _row_role(role: Any, name: Any, exact: bool) -> _MockLocator:
            if role == "button" and _name_matches("자세히 보기", name, exact):
                return _MockLocator(click_fn=_open_detail, text_fn=lambda: "자세히 보기")
            if role == "button" and _name_matches("삭제하기", name, exact):
                return _MockLocator(click_fn=_stage_delete, text_fn=lambda: "삭제하기")
            return _MockLocator.empty("reserved_row_role")

        def _row_css(selector: str) -> _MockLocator:
            if selector == "img":
                return _MockLocator(eval_all_fn=lambda _expr: f"{post.schedule_key}::{img_joined}")
            return _MockLocator.empty(f"reserved_row_css:{selector}")

        return _MockLocator(
            text_fn=lambda: row_text,
            html_fn=lambda: f"<li data-schedule-post-key='{post.schedule_key}'>{row_text}</li>",
            eval_fn=lambda _expr: post.schedule_key,
            role_resolver=_row_role,
            css_resolver=_row_css,
            tag=f"reserved_row:{post.schedule_key}",
        )

    def _build_my_post_card_locator(self, entry: MockMyPostEntry) -> _MockLocator:
        pending_comment = {"text": ""}

        def _click_toggle() -> None:
            self.state.toggle_clicks_by_post_id[entry.post_id] = (
                self.state.toggle_clicks_by_post_id.get(entry.post_id, 0) + 1
            )
            if entry.post_id in self.state.stuck_comment_toggle_post_ids:
                # Simulate broken/unresponsive toggle keeping aria-expanded="false"
                return
            entry.expanded = True
            if entry.post_id in self.state.empty_comments_after_expand_post_ids:
                entry.comments = []

        def _click_more() -> None:
            entry.more_menu_open = True

        def _click_delete_option() -> None:
            if not entry.more_menu_open:
                raise RuntimeError("글 옵션 메뉴가 열리지 않았습니다.")

            def _confirm() -> None:
                self.state.delete_clicks += 1
                if not self.state.ignore_delete_on_server:
                    self.state.my_posts = [
                        p for p in self.state.my_posts if p.post_id != entry.post_id
                    ]
                self._pending_delete_callback = None

            self._pending_delete_callback = _confirm

        def _click_edit_option() -> None:
            if not entry.more_menu_open:
                raise RuntimeError("글 옵션 메뉴가 열리지 않았습니다.")
            self._editing_post_entry = entry
            self._editor_open = True
            self._editor_text = entry.body_text

        def _submit_comment() -> None:
            self.state.comment_submit_clicks += 1
            entry.comments.append(MockCommentEntry(author="다미네", body=pending_comment["text"]))
            entry.comment_count += 1
            pending_comment["text"] = ""

        def _card_css(selector: str) -> _MockLocator:
            if selector == COMMENT_TOGGLE_BTN_SELECTOR:
                return _MockLocator(
                    click_fn=_click_toggle,
                    attr_fn=lambda attr: (
                        ("true" if entry.expanded else "false")
                        if attr == "aria-expanded"
                        else None
                    ),
                    tag=f"toggle:{entry.post_id}",
                )
            if selector == POST_MORE_BTN_SELECTOR:
                return _MockLocator(
                    click_fn=_click_more,
                    text_fn=lambda: "글 옵션",
                    tag=f"more:{entry.post_id}",
                )
            return _MockLocator.empty(f"card_css:{selector}")

        def _card_role(role: Any, name: Any, exact: bool) -> _MockLocator:
            if role == "textbox" and _name_matches("댓글을 입력하세요", name, exact):
                return _MockLocator(
                    count_fn=lambda: 1 if entry.expanded else 0,
                    fill_fn=lambda value: pending_comment.__setitem__("text", value),
                    tag=f"comment_input:{entry.post_id}",
                )
            if role == "button" and _name_matches("등록", name, exact):
                return _MockLocator(
                    count_fn=lambda: 1 if entry.expanded else 0,
                    click_fn=_submit_comment,
                    text_fn=lambda: "등록",
                    tag=f"comment_submit:{entry.post_id}",
                )
            if role == "button" and _name_matches("글 옵션", name, exact):
                return _MockLocator(click_fn=_click_more, text_fn=lambda: "글 옵션")
            if role in {"button", "menuitem"} and _name_matches("삭제하기", name, exact):
                return (
                    _MockLocator(click_fn=_click_delete_option, text_fn=lambda: "삭제하기")
                    if entry.more_menu_open
                    else _MockLocator.empty("delete_menu_closed")
                )
            if role in {"button", "menuitem"} and _name_matches("수정하기", name, exact):
                return (
                    _MockLocator(click_fn=_click_edit_option, text_fn=lambda: "수정하기")
                    if entry.more_menu_open
                    else _MockLocator.empty("edit_menu_closed")
                )
            return _MockLocator.empty(f"card_role:{role}")

        return _MockLocator(
            html_fn=entry.render_card_html,
            text_fn=lambda: entry.body_text,
            css_resolver=_card_css,
            role_resolver=_card_role,
            tag=f"my_post_card:{entry.post_id}",
        )

    def locator(self, selector: str) -> BandLocatorProtocol:
        if selector == MY_WRITING_VIEW_SELECTOR:
            present = (
                self._view_mode == "my_posts"
                and not self.state.my_posts_render_normal_feed_without_boundary
            )
            return _MockLocator(count_fn=lambda: 1 if present else 0, tag="DMyWritingView")
        if selector == MY_POST_LIST_SELECTOR:
            present = (
                self._view_mode == "my_posts"
                and not self.state.my_posts_render_normal_feed_without_boundary
            )
            return _MockLocator(count_fn=lambda: 1 if present else 0, tag="DMyPostListView")
        if selector == MY_POST_TAB_SELECTOR:
            present = (
                self._view_mode == "my_posts"
                and not self.state.my_posts_render_normal_feed_without_boundary
            )
            return _MockLocator(
                count_fn=lambda: 1 if present else 0,
                attr_fn=lambda attr: "navItem _myPostLInk active" if attr == "class" else None,
                tag="my_post_tab",
            )
        if selector == MY_POST_CARD_WRAP_SELECTOR:
            if (
                self._view_mode != "my_posts"
                or self.state.my_posts_render_normal_feed_without_boundary
            ):
                return _MockLocator.empty("my_post_cards_absent")
            return _MockLocator(
                items_fn=lambda: [
                    self._build_my_post_card_locator(entry) for entry in self.state.my_posts
                ],
                tag="my_post_cards",
            )
        return _MockLocator.empty(f"page_css:{selector}")

    def get_by_text(self, text: Any, *, exact: bool = False) -> BandLocatorProtocol:
        _ = (text, exact)
        return _MockLocator.empty("page_text")

    def get_by_role(
        self,
        role: Any,
        *,
        name: Any = None,
        exact: bool = False,
    ) -> BandLocatorProtocol:
        # 1. Complementary sidebar ('글쓰기' button)
        if role == "complementary":
            def _comp_role(sub_role: Any, sub_name: Any, sub_exact: bool) -> _MockLocator:
                if sub_role == "button" and _name_matches("글쓰기", sub_name, sub_exact):
                    visible = self._view_mode == "band_home" and self.state.logged_in

                    def _open_editor() -> None:
                        self._editor_open = True
                        self._editor_text = ""
                        self._attached_photos = []
                        self._schedule_summary = ""

                    return _MockLocator(
                        count_fn=lambda: 1 if visible else 0,
                        click_fn=_open_editor,
                        text_fn=lambda: "글쓰기",
                        tag="write_button",
                    )
                return _MockLocator.empty("comp_other")

            return _MockLocator(role_resolver=_comp_role, tag="complementary")

        # 2. '예약된 게시글 N' link
        if role == "link" and name is not None and _name_matches("예약된 게시글 0", name, exact):
            def _link_count() -> int:
                return (
                    1
                    if (self._view_mode == "band_home" and len(self.state.scheduled_posts) > 0)
                    else 0
                )

            def _open_reserved_list() -> None:
                self._view_mode = "reserved_list"

            return _MockLocator(
                count_fn=_link_count,
                click_fn=_open_reserved_list,
                text_fn=lambda: f"예약된 게시글 {len(self.state.scheduled_posts)}",
                tag="reserved_posts_link",
            )

        # 3. Main region ('예약글' heading & list of scheduled items)
        if role == "main":
            def _main_role(sub_role: Any, sub_name: Any, sub_exact: bool) -> _MockLocator:
                if sub_role == "heading" and _name_matches("예약글", sub_name, sub_exact):
                    return _MockLocator(
                        count_fn=lambda: 1 if self._view_mode == "reserved_list" else 0,
                        text_fn=lambda: "예약글",
                        tag="reserved_heading",
                    )
                if sub_role == "list":
                    return _MockLocator(
                        css_resolver=lambda sel: (
                            _MockLocator(
                                items_fn=lambda: [
                                    self._build_reserved_row_locator(p)
                                    for p in self.state.scheduled_posts
                                ],
                                tag="reserved_li",
                            )
                            if sel == "li" and self._view_mode == "reserved_list"
                            else _MockLocator.empty("main_list_other")
                        ),
                        tag="reserved_list",
                    )
                return _MockLocator.empty("main_other")

            return _MockLocator(role_resolver=_main_role, tag="main")

        # 4. Editor textbox ('새로운 소식을 남겨보세요.')
        if role == "textbox" and _name_matches("새로운 소식을 남겨보세요.", name, exact):
            return self._build_editor_textbox_locator()

        # 5. Date input ('날짜 설정')
        if role == "textbox" and _name_matches("날짜 설정", name, exact):
            return _MockLocator(
                count_fn=lambda: 1 if self._settings_dialog_open else 0,
                fill_fn=lambda val: setattr(self, "_picked_date_raw", val),
                attr_fn=lambda _attr: None,
                tag="date_textbox",
            )

        # 6. Top-level editor toolbar buttons ('사진', '글쓰기 설정')
        if role == "button" and _name_matches("사진", name, exact):
            def _set_files(files: Sequence[str]) -> None:
                self._staged_photos = list(files)
                self._photo_dialog_open = True

            return _MockLocator(
                count_fn=lambda: 1 if self._editor_open else 0,
                set_files_fn=_set_files,
                tag="photo_upload_btn",
            )

        if role == "button" and _name_matches("글쓰기 설정", name, exact):
            return _MockLocator(
                count_fn=lambda: 1 if self._editor_open else 0,
                click_fn=lambda: setattr(self, "_settings_dialog_open", True),
                tag="post_settings_btn",
            )

        # 7. Headings used inside dialog.filter(has=page.get_by_role("heading", ...))
        if role == "heading" and _name_matches("사진 올리기", name, exact):
            return _MockLocator(
                count_fn=lambda: 1 if self._photo_dialog_open else 0,
                text_fn=lambda: "사진 올리기",
                tag="photo_dialog_heading",
            )
        if role == "heading" and _name_matches("글쓰기 설정", name, exact):
            return _MockLocator(
                count_fn=lambda: 1 if self._settings_dialog_open else 0,
                text_fn=lambda: "글쓰기 설정",
                tag="settings_dialog_heading",
            )

        # 8. Dialogs ('글쓰기', '사진 올리기', '글쓰기 설정', delete confirmation modal)
        if role == "dialog":
            if name is not None and _name_matches("글쓰기", name, exact):
                return self._build_write_dialog_locator()
            if self._pending_delete_callback is not None and name is None:
                cb = self._pending_delete_callback
                return _MockLocator(
                    count_fn=lambda: 1 if self._pending_delete_callback is not None else 0,
                    role_resolver=lambda r, n, ex: (
                        _MockLocator(click_fn=cb, text_fn=lambda: "확인")
                        if r == "button" and _name_matches("확인", n, ex)
                        else _MockLocator.empty("confirm_other")
                    ),
                    tag="delete_confirm_dialog",
                )
            return self._build_filterable_dialog_locator()

        return _MockLocator.empty(f"page_role:{role}:{name}")

    def _build_editor_textbox_locator(self) -> _MockLocator:
        def _editor_role(sub_role: Any, sub_name: Any, sub_exact: bool) -> _MockLocator:
            if sub_role == "img" and _name_matches("사진", sub_name, sub_exact):
                return _MockLocator(
                    items_fn=lambda: [
                        _MockLocator(attr_fn=lambda a, p=photo: p if a == "src" else None)
                        for photo in self._attached_photos
                    ],
                    tag="attached_imgs",
                )
            return _MockLocator.empty("editor_sub")

        return _MockLocator(
            count_fn=lambda: 1 if self._editor_open else 0,
            fill_fn=lambda val: setattr(self, "_editor_text", val),
            text_fn=lambda: self._editor_text,
            role_resolver=_editor_role,
            tag="editor_textbox",
        )

    def _build_filterable_dialog_locator(self) -> _MockLocator:
        def _filter(has: Any, _has_text: Any) -> _MockLocator:
            if isinstance(has, _MockLocator) and has._tag == "photo_dialog_heading":
                return _MockLocator(
                    count_fn=lambda: 1 if self._photo_dialog_open else 0,
                    text_fn=lambda: f"사진 {len(self._staged_photos)}/100",
                    role_resolver=lambda r, n, ex: (
                        _MockLocator(
                            click_fn=self._confirm_photo_attach,
                            text_fn=lambda: "첨부하기",
                        )
                        if r == "button" and _name_matches("첨부하기", n, ex)
                        else _MockLocator.empty("photo_dlg_other")
                    ),
                    tag="photo_dialog",
                )
            if isinstance(has, _MockLocator) and has._tag == "settings_dialog_heading":
                return self._build_settings_dialog_locator()
            return _MockLocator.empty("unknown_filtered_dialog")

        return _MockLocator(filter_fn=_filter, tag="generic_dialog")

    def _confirm_photo_attach(self) -> None:
        self._attached_photos = list(self._staged_photos)
        self._photo_dialog_open = False

    def _build_settings_dialog_locator(self) -> _MockLocator:
        def _confirm_settings() -> None:
            match = re.match(r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\.", self._picked_date_raw)
            if match and self._picked_time_text:
                y, m, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
                self._schedule_summary = f"{y}년 {m}월 {d}일 {self._picked_time_text}"
            self._settings_dialog_open = False

        def _settings_role(r: Any, n: Any, ex: bool) -> _MockLocator:
            if r == "checkbox" and _name_matches("예약시간 설정", n, ex):
                return _MockLocator(
                    check_fn=lambda: setattr(self, "_schedule_checked", True),
                    tag="schedule_checkbox",
                )
            if r == "textbox" and _name_matches("날짜 설정", n, ex):
                return _MockLocator(
                    click_fn=lambda: None,
                    fill_fn=lambda val: setattr(self, "_picked_date_raw", val),
                    attr_fn=lambda _a: None,
                )
            if r == "textbox" and _name_matches("시간 설정", n, ex):
                return _MockLocator(click_fn=lambda: None)
            if r == "button" and _name_matches("확인", n, ex):
                return _MockLocator(click_fn=_confirm_settings, text_fn=lambda: "확인")
            if r == "button" and isinstance(n, str) and (
                n.startswith("오전 ") or n.startswith("오후 ")
            ):
                return _MockLocator(
                    click_fn=lambda chosen=n: setattr(self, "_picked_time_text", chosen),
                    text_fn=lambda chosen=n: chosen,
                )
            return _MockLocator.empty(f"settings_other:{r}:{n}")

        return _MockLocator(
            count_fn=lambda: 1 if self._settings_dialog_open else 0,
            role_resolver=_settings_role,
            tag="settings_dialog",
        )

    def _build_write_dialog_locator(self) -> _MockLocator:
        def _cancel_dialog() -> None:
            self.state.cancel_clicks += 1
            self._editor_open = False
            self._editing_post_entry = None

        def _submit_reservation() -> None:
            self.state.reserve_submit_clicks += 1
            if self.state.raise_on_dialog_hide_after_submit is None:
                self._editor_open = False
            if (
                not self.state.keep_reserved_count_stale_after_submit
                and not self.state.omit_new_row_after_submit
            ):
                m = re.match(r"\d+년\s*(\d+)월\s*(\d+)일\s*(.+)", self._schedule_summary)
                badge = (
                    f"{m.group(1)}월 {m.group(2)}일 {m.group(3)} 예약"
                    if m
                    else f"{self._schedule_summary} 예약"
                )
                key = f"sched_{len(self.state.scheduled_posts) + 1:03d}"
                self.state.scheduled_posts.append(
                    MockScheduledPost(
                        schedule_key=key,
                        body_text=self._editor_text,
                        schedule_badge=badge,
                        full_schedule_label=self._schedule_summary,
                        photos=tuple(self._attached_photos),
                    )
                )
            elif not self.state.keep_reserved_count_stale_after_submit:
                # Increment count with a dummy non-matching entry to trigger missing-new-row guard
                self.state.scheduled_posts.append(
                    MockScheduledPost(
                        schedule_key="ghost_mismatch",
                        body_text="다른 상품\n1.000",
                        schedule_badge="1월 1일 오전 10:00 예약",
                        full_schedule_label="2026년 1월 1일 오전 10:00",
                        photos=(),
                    )
                )

        def _submit_edit() -> None:
            if (
                self._editing_post_entry is not None
                and not self.state.ignore_price_update_on_server
            ):
                self._editing_post_entry.body_text = self._editor_text
            self._editing_post_entry = None
            self._editor_open = False

        def _wait_dialog(state: Any, _timeout: float | None) -> None:
            if state == "hidden":
                if self.state.raise_on_dialog_hide_after_submit is not None:
                    raise self.state.raise_on_dialog_hide_after_submit
                if self._editor_open:
                    raise TimeoutError("글쓰기 다이얼로그가 닫히지 않았습니다.")
                return
            if not self._editor_open:
                raise TimeoutError("글쓰기 다이얼로그가 열리지 않았습니다.")

        def _dlg_role(r: Any, n: Any, ex: bool) -> _MockLocator:
            if r == "textbox" and _name_matches("새로운 소식을 남겨보세요.", n, ex):
                return self._build_editor_textbox_locator()
            if r == "button" and _name_matches("취소", n, ex):
                return _MockLocator(click_fn=_cancel_dialog, text_fn=lambda: "취소")
            if r == "button" and _name_matches("예약", n, ex):
                return _MockLocator(click_fn=_submit_reservation, text_fn=lambda: "예약")
            if r == "button" and self._editing_post_entry is not None and _name_matches(
                "완료", n, ex
            ):
                return _MockLocator(click_fn=_submit_edit, text_fn=lambda: "완료")
            return _MockLocator.empty(f"write_dlg_role:{r}:{n}")

        return _MockLocator(
            count_fn=lambda: 1 if self._editor_open else 0,
            text_fn=lambda: self._schedule_summary,
            wait_fn=_wait_dialog,
            role_resolver=_dlg_role,
            tag="write_dialog",
        )


class MockBandCdpHarness:
    """In-memory ``WebCDPTransport`` harness wiring HTTP DevTools + ``MockBandPage``."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        account_id: str = "default",
        band_url: str = DEFAULT_BAND_URL,
        port: int = 53100,
    ) -> None:
        self.state = MockBandServerState(band_id="72376285")
        self.page = MockBandPage(self.state, initial_url=band_url)
        self.port = port
        self.browser_uuid = f"band-uuid-{account_id}"
        self.running = True
        self.closed_target_ids: list[str] = []

        self.profile_root = tmp_path / "profiles" / "band" / account_id
        self.profile_dir = self.profile_root / "chrome-profile"
        self.forensics_root = tmp_path / "forensics"
        self.chrome_exe = tmp_path / "chrome.exe"
        self.chrome_exe.write_bytes(b"MZ")

        self.targets: list[dict[str, str]] = [
            {"id": "tab_blank", "type": "page", "url": "about:blank"},
            {"id": "tab_band_main", "type": "page", "url": band_url},
            {"id": "tab_band_dup", "type": "page", "url": "https://www.band.us/my/post"},
        ]
        self._write_devtools_marker()

        self.transport = WebCDPTransport(
            channel_name="band",
            account_id=account_id,
            target_url=band_url,
            profile_root=self.profile_root,
            forensics_root=self.forensics_root,
            http_client=self,
            launcher=self,
            connector=self,
            sleep_fn=lambda _sec: None,
        )

    def _write_devtools_marker(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        ws_path = f"/devtools/browser/{self.browser_uuid}"
        (self.profile_dir / "DevToolsActivePort").write_text(
            f"{self.port}\n{ws_path}\n",
            encoding="utf-8",
        )

    def stop_chrome(self) -> None:
        self.running = False
        marker = self.profile_dir / "DevToolsActivePort"
        if marker.exists():
            marker.unlink()

    # ChromeProcessLauncher protocol
    def resolve_chrome_path(self) -> Path:
        return self.chrome_exe

    def spawn(self, arguments: Sequence[str]) -> int | None:
        self.running = True
        self.targets = [{"id": "tab_spawned", "type": "page", "url": arguments[-1]}]
        self._write_devtools_marker()
        return 7777

    # CdpHttpClient protocol
    def get_json(self, port: int, route: str, *, timeout_sec: float = 1.0) -> Any:
        _ = timeout_sec
        if not self.running or port != self.port:
            raise ConnectionRefusedError("Dedicated Chrome offline")
        if route == "/json/version":
            return {
                "Browser": "Chrome/136.0.0.0",
                "webSocketDebuggerUrl": (
                    f"ws://127.0.0.1:{self.port}/devtools/browser/{self.browser_uuid}"
                ),
            }
        if route == "/json/list":
            return list(self.targets)
        raise ValueError(f"Unexpected route: {route}")

    def close_target(self, port: int, target_id: str, *, timeout_sec: float = 1.0) -> None:
        _ = timeout_sec
        if not self.running or port != self.port:
            raise ConnectionRefusedError("Dedicated Chrome offline")
        self.closed_target_ids.append(target_id)
        self.targets = [t for t in self.targets if t.get("id") != target_id]

    # CdpConnector & CdpBrowserHandle protocols
    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def connect(
        self,
        endpoint: str,
        *,
        ws_debugger_url: str | None = None,
    ) -> MockBandCdpHarness:
        _ = (endpoint, ws_debugger_url)
        if not self.running:
            raise ConnectionRefusedError("Chrome offline")
        return self

    def is_connected(self) -> bool:
        return self.running

    def pages(self) -> Sequence[MockBandPage]:
        return (self.page,)

    def new_page(self) -> MockBandPage:
        return self.page

    def send_browser_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = (method, params)
        return {}

    def disconnect(self) -> None:
        return None


def test_band_protocol_conformance_and_health_check_slot_reporting(tmp_path: Path) -> None:
    """Verify BandPageProtocol conformance, tab cleanup, login check, and 0..30 slot reporting."""
    harness = MockBandCdpHarness(tmp_path)
    assert isinstance(harness.page, BandPageProtocol)
    assert isinstance(harness.page.get_by_role("complementary"), BandLocatorProtocol)

    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        verify_timeout_ms=300.0,
        poll_interval_ms=25.0,
    )

    # 1. Connected + logged in with 0 reserved posts -> 30 remaining slots, zombie tabs pruned
    health_zero = adapter.health_check()
    assert health_zero.connected is True
    assert health_zero.target_ready is True
    assert health_zero.metadata["logged_in"] is True
    assert health_zero.metadata["reserved_count"] == 0
    assert health_zero.metadata["remaining_slots"] == 30
    assert health_zero.metadata["capacity_full"] is False
    assert set(harness.closed_target_ids) == {"tab_blank", "tab_band_dup"}

    # 2. 12 reserved posts -> 18 remaining slots
    for idx in range(12):
        harness.state.scheduled_posts.append(
            MockScheduledPost(
                schedule_key=f"pre_{idx}",
                body_text="L 나이키\n8.000",
                schedule_badge="12월 3일 오전 10:00 예약",
                full_schedule_label="2026년 12월 3일 오전 10:00",
                photos=("a.jpg", "b.jpg", "c.jpg"),
            )
        )
    health_partial = adapter.health_check()
    assert health_partial.target_ready is True
    assert health_partial.metadata["reserved_count"] == 12
    assert health_partial.metadata["remaining_slots"] == 18

    # 3. Logged out ('글쓰기' button missing) -> connected=True, target_ready=False
    harness.state.logged_in = False
    health_logged_out = adapter.health_check()
    assert health_logged_out.connected is True
    assert health_logged_out.target_ready is False
    assert health_logged_out.metadata["logged_in"] is False

    # 4. Chrome offline -> connected=False, target_ready=False
    harness.stop_chrome()
    health_offline = adapter.health_check()
    assert health_offline.connected is False
    assert health_offline.target_ready is False


def test_publish_dry_run_vs_live_reserved_and_30_post_cap_and_timeout_quarantine(
    tmp_path: Path,
) -> None:
    """Verify dry_run=True non-submit, dry_run=False row-diff RESERVED, 30-cap, & RECONCILE."""
    harness = MockBandCdpHarness(tmp_path)
    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        verify_timeout_ms=250.0,
        poll_interval_ms=25.0,
    )
    sku = _make_sku("sku_pub_01", brand="폴로", size="L", price_krw=10_000)
    photos = _create_test_photos(tmp_path, count=4, prefix="polo")
    studio_front = tmp_path / "polo_front_studio.jpg"
    studio_front.write_bytes(b"studio-shadow-front")
    upload_photos = (studio_front, *photos[1:])

    # Pre-seed 1 existing scheduled post with identical body+time to exercise multiset row-diff!
    harness.state.scheduled_posts.append(
        MockScheduledPost(
            schedule_key="existing_sched_001",
            body_text="L 폴로\n10.000",
            schedule_badge="12월 2일 오전 10:00 예약",
            full_schedule_label="2026년 12월 2일 오전 10:00",
            photos=("old_1.jpg", "old_2.jpg", "old_3.jpg", "old_4.jpg"),
        )
    )

    request = PublishRequest(
        sku=sku,
        channel_code=ChannelCode.BAND,
        account_id="default",
        price_krw=10_000,
        media_paths=upload_photos,
        idempotency_key="pub:sku_pub_01:band:default:2026-12-02",
        scheduled_for_kst="2026-12-02T10:00:00+09:00",
    )

    # --- 1. Photo count guardrail (< 3 or > 10 rejected before touching browser) ---
    bad_req = PublishRequest(
        sku=sku,
        channel_code=ChannelCode.BAND,
        account_id="default",
        price_krw=10_000,
        media_paths=photos[:2],
        idempotency_key="pub:bad_photos",
        scheduled_for_kst="2026-12-02T10:00:00+09:00",
    )
    with pytest.raises(ValueError, match="3~10장"):
        adapter.publish(bad_req)
    assert harness.state.reserve_submit_clicks == 0

    # --- 2. dry_run=True: validates editor + date/time + photos, saves preview, NEVER submits ---
    dry_outcome = adapter.publish(request, dry_run=True)
    assert dry_outcome.succeeded is True
    assert dry_outcome.verified is True
    assert dry_outcome.listing_status == ListingStatus.DRAFT
    assert dry_outcome.reconcile_required is False
    assert dry_outcome.remote_listing_id is None
    assert dry_outcome.channel_payload["dry_run"] is True
    assert dry_outcome.channel_payload["submitted"] is False
    assert Path(dry_outcome.channel_payload["preview_screenshot"]).is_file()
    assert harness.state.reserve_submit_clicks == 0
    assert harness.state.cancel_clicks == 1
    assert len(harness.state.scheduled_posts) == 1  # Unchanged!

    # --- 3. dry_run=False: submits, verifies count 1 -> 2 & isolates new row key via diff ---
    live_outcome = adapter.publish(request, dry_run=False)
    assert live_outcome.succeeded is True
    assert live_outcome.verified is True
    assert live_outcome.listing_status == ListingStatus.RESERVED
    assert live_outcome.reconcile_required is False
    assert live_outcome.remote_listing_id == "sched_002"
    assert live_outcome.channel_payload["previous_reserved_count"] == 1
    assert live_outcome.channel_payload["reserved_count"] == 2
    assert live_outcome.channel_payload["remaining_slots"] == 28
    assert Path(live_outcome.channel_payload["confirmation_screenshot"]).is_file()
    assert harness.state.reserve_submit_clicks == 1
    assert len(harness.state.scheduled_posts) == 2
    assert harness.state.scheduled_posts[-1].photos[0] == str(studio_front)
    assert harness.state.scheduled_posts[-1].body_text == "L 폴로\n10.000"

    # --- 4. Post-submit verification timeout -> RECONCILE_REQUIRED + forensics + ZERO retry ---
    harness.state.keep_reserved_count_stale_after_submit = True
    submit_clicks_before = harness.state.reserve_submit_clicks
    quarantined = adapter.publish(request, dry_run=False)
    assert quarantined.succeeded is False
    assert quarantined.verified is False
    assert quarantined.listing_status == ListingStatus.RECONCILE_REQUIRED
    assert quarantined.reconcile_required is True
    assert "예약글 개수 증가" in quarantined.error_detail
    # Must have clicked '예약' exactly ONCE — never auto-retried!
    assert harness.state.reserve_submit_clicks == submit_clicks_before + 1
    assert quarantined.forensic_bundle is not None
    assert quarantined.forensic_bundle.artifacts["dom_snapshot"].is_file()
    assert quarantined.forensic_bundle.artifacts["screenshot"].is_file()
    assert quarantined.forensic_bundle.artifacts["metadata"].is_file()
    harness.state.keep_reserved_count_stale_after_submit = False

    # --- 5. 30-post account cap reached -> deferred cleanly BEFORE submitting ---
    while len(harness.state.scheduled_posts) < MAX_RESERVED_POSTS:
        idx = len(harness.state.scheduled_posts) + 1
        harness.state.scheduled_posts.append(
            MockScheduledPost(
                schedule_key=f"cap_{idx:03d}",
                body_text="M 아디다스\n8.000",
                schedule_badge="12월 4일 오전 10:00 예약",
                full_schedule_label="2026년 12월 4일 오전 10:00",
                photos=("1.jpg", "2.jpg", "3.jpg"),
            )
        )

    clicks_at_cap = harness.state.reserve_submit_clicks
    blocked = adapter.publish(request, dry_run=False)
    assert blocked.succeeded is False
    assert blocked.verified is False
    assert blocked.listing_status == ListingStatus.DRAFT
    assert blocked.reconcile_required is False
    assert blocked.channel_payload["capacity_full"] is True
    assert blocked.channel_payload["deferred"] is True
    assert blocked.channel_payload["scheduled_for_kst"]
    assert blocked.channel_payload["reserved_count"] == 30
    assert blocked.channel_payload["remaining_slots"] == 0
    assert harness.state.reserve_submit_clicks == clicks_at_cap


def test_sync_sold_blocks_community_feed_when_my_posts_entry_or_boundary_fails(
    tmp_path: Path,
) -> None:
    """Ensure /my/post failure NEVER falls back to scanning the shared community feed."""
    harness = MockBandCdpHarness(tmp_path)
    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        verify_timeout_ms=250.0,
        poll_interval_ms=25.0,
    )

    # Populate a card that WOULD look sold if a feed without DMyWritingView were ever parsed
    harness.state.my_posts.append(
        MockMyPostEntry(
            post_id="104222",
            band_id="72376285",
            author="다미네_업로드전용",
            body_text="XL 푸마\n5.000",
            comment_count=2,
            comments=[MockCommentEntry(author="구매자A", body="15000")],
            expanded=True,
        )
    )
    tracked = (
        ChannelListing(
            listing_id="lst_01",
            sku_id="sku_01",
            channel_code=ChannelCode.BAND,
            account_id="default",
            listed_price_krw=5_000,
            listing_status=ListingStatus.ACTIVE,
            channel_payload={"body_text": "XL 푸마\n5.000"},
        ),
    )

    # Case A: /my/post renders a normal community feed missing DMyWritingView/DMyPostListView
    harness.state.goto_history.clear()
    harness.state.my_posts_render_normal_feed_without_boundary = True
    signals_a = adapter.sync_sold(tracked)
    assert signals_a == ()
    assert harness.state.goto_history == [MY_POSTS_URL]
    assert DEFAULT_BAND_URL not in harness.state.goto_history
    assert adapter.last_sync_diagnostics.my_posts_verified is False
    assert len(adapter.last_sync_diagnostics.forensic_bundles) == 1

    # Case B: /my/post redirects to login or shared band URL
    harness.state.my_posts_render_normal_feed_without_boundary = False
    harness.state.my_posts_redirect_url = "https://nid.naver.com/nidlogin.login"
    harness.state.goto_history.clear()
    signals_b = adapter.sync_sold(tracked)
    assert signals_b == ()
    assert harness.state.goto_history == [MY_POSTS_URL]
    assert DEFAULT_BAND_URL not in harness.state.goto_history
    assert adapter.last_sync_diagnostics.my_posts_verified is False


def test_sync_sold_expands_collapsed_toggle_extracts_highest_bid_and_quarantines_stuck_toggle(
    tmp_path: Path,
) -> None:
    """Verify collapsed _commentToggleBtn click -> highest bid SoldSignal & stuck toggle safety."""
    harness = MockBandCdpHarness(tmp_path)
    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        seller_identities=("다미네_업로드전용(문의X)",),
        comment_expand_timeout_ms=250.0,
        poll_interval_ms=25.0,
    )

    # Card 1: Different band_id (must be ignored even if body matches!)
    foreign_band_post = MockMyPostEntry(
        post_id="900001",
        band_id="99999999",
        author="다미네_업로드전용(문의X)",
        body_text="XL 푸마\n5.000",
        comment_count=3,
        comments=[MockCommentEntry(author="타밴드구매자", body="90000")],
        expanded=False,
    )
    # Card 2: Target band, collapsed (aria-expanded="false"), multi-bid + seller + withdrawn bid
    auction_post = MockMyPostEntry(
        post_id="104222",
        band_id="72376285",
        author="다미네_업로드전용(문의X)",
        body_text="XL 푸마\n5.000",
        comment_count=5,
        comments=[
            MockCommentEntry(author="다미네_업로드전용(문의X)", body="99000"),  # Seller -> ignored
            MockCommentEntry(author="구매자A", body="1만2천"),  # 12,000
            MockCommentEntry(author="구매자B", body="2만2천"),  # 22,000 -> withdrawn next line!
            MockCommentEntry(author="구매자B", body="죄송 취소할게요"),
            MockCommentEntry(author="구매자C", body="총장 100cm 1.8 참여합니다"),  # 18,000 WINNER!
            MockCommentEntry(author="구매자D", body="15,000원"),  # 15,000
        ],
        expanded=False,
    )
    # Card 3: Target band, comment_count > 0, but only an ordinary size question -> NOT sold
    inquiry_post = MockMyPostEntry(
        post_id="104223",
        band_id="72376285",
        author="다미네_업로드전용(문의X)",
        body_text="M 리바이스\n8.000",
        comment_count=1,
        comments=[MockCommentEntry(author="문의자", body="총장 몇cm인가요?")],
        expanded=False,
    )
    # Card 4: Target band, comment_count > 0, but _commentToggleBtn fails to expand -> Fail-Closed!
    stuck_toggle_post = MockMyPostEntry(
        post_id="104224",
        band_id="72376285",
        author="다미네_업로드전용(문의X)",
        body_text="L 바버\n15.000",
        comment_count=2,
        comments=[MockCommentEntry(author="구매자Z", body="30000")],
        expanded=False,
    )
    harness.state.stuck_comment_toggle_post_ids.add("104224")
    harness.state.my_posts.extend(
        [foreign_band_post, auction_post, inquiry_post, stuck_toggle_post]
    )

    listings = (
        ChannelListing(
            listing_id="lst_puma",
            sku_id="sku_puma",
            channel_code=ChannelCode.BAND,
            account_id="default",
            listed_price_krw=5_000,
            listing_status=ListingStatus.ACTIVE,
            remote_listing_id="reserved://default/2026-11-27T10:00:00+09:00/XL 푸마",
            channel_payload={"body_text": "  xl   푸마 \n 5.000 "},
        ),
        ChannelListing(
            listing_id="lst_levis",
            sku_id="sku_levis",
            channel_code=ChannelCode.BAND,
            account_id="default",
            listed_price_krw=8_000,
            listing_status=ListingStatus.ACTIVE,
            channel_payload={"body_text": "M 리바이스\n8.000"},
        ),
        ChannelListing(
            listing_id="lst_barbour",
            sku_id="sku_barbour",
            channel_code=ChannelCode.BAND,
            account_id="default",
            listed_price_krw=15_000,
            listing_status=ListingStatus.ACTIVE,
            channel_payload={"body_text": "L 바버\n15.000"},
        ),
    )

    signals = adapter.sync_sold(tracked_listings=listings)

    # Only MY_POSTS_URL was ever visited
    assert harness.state.goto_history == [MY_POSTS_URL]
    # Foreign band card was never expanded
    assert "900001" not in harness.state.toggle_clicks_by_post_id
    # Collapsed cards 104222, 104223, 104224 were clicked to expand
    assert harness.state.toggle_clicks_by_post_id["104222"] == 1
    assert auction_post.expanded is True
    assert inquiry_post.expanded is True
    assert stuck_toggle_post.expanded is False

    # Exactly 1 verified SoldSignal (sku_puma @ 18,000 KRW); inquiry & stuck toggle emitted NONE!
    assert len(signals) == 1
    win = signals[0]
    assert win.sku_id == "sku_puma"
    assert win.channel_code == ChannelCode.BAND
    assert win.account_id == "default"
    assert win.final_sold_price_krw == 18_000
    assert win.price_source == "HIGHEST_BID"
    assert win.winning_bidder_name == "구매자C"
    assert win.remote_url == "https://www.band.us/band/72376285/post/104222"

    diag = adapter.last_sync_diagnostics
    assert diag.my_posts_verified is True
    assert diag.quarantined_post_urls == ("https://www.band.us/band/72376285/post/104224",)
    assert len(diag.forensic_bundles) == 1
    assert diag.forensic_bundles[0].artifacts["dom_snapshot"].is_file()


def test_delist_and_update_price_verified_vs_unverified_reconcile_quarantine(
    tmp_path: Path,
) -> None:
    """Verify delist() & update_price() server confirmation, overloads, and RECONCILE quarantine."""
    harness = MockBandCdpHarness(tmp_path)
    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        verify_timeout_ms=250.0,
        poll_interval_ms=25.0,
    )

    # Seed two published posts on /my/post and one scheduled reservation
    harness.state.my_posts.extend(
        [
            MockMyPostEntry(
                post_id="200101",
                band_id="72376285",
                author="다미네",
                body_text="XL 나이키\n10.000",
                comment_count=0,
            ),
            MockMyPostEntry(
                post_id="200102",
                band_id="72376285",
                author="다미네",
                body_text="M 스투시\n15.000",
                comment_count=0,
            ),
        ]
    )
    harness.state.scheduled_posts.append(
        MockScheduledPost(
            schedule_key="sched_del_01",
            body_text="S 아크테릭스\n25.000",
            schedule_badge="12월 5일 오전 10:00 예약",
            full_schedule_label="2026년 12월 5일 오전 10:00",
            photos=("1.jpg", "2.jpg", "3.jpg"),
        )
    )

    # 1. Price update verification + float rejection
    stussy_listing = ChannelListing(
        listing_id="lst_stussy",
        sku_id="sku_stussy",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=15_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="200102",
        remote_url="https://www.band.us/band/72376285/post/200102",
    )
    with pytest.raises(TypeError, match="integer KRW"):
        adapter.update_price(stussy_listing, 12_000.0)  # type: ignore[arg-type]

    price_ok = adapter.update_price(stussy_listing, 12_000)
    assert price_ok.succeeded is True
    assert price_ok.verified is True
    assert price_ok.reconcile_required is False
    assert price_ok.updated_price_krw == 12_000
    assert harness.state.my_posts[1].body_text == "M 스투시\n12.000"

    # Unverified price update -> reconcile_required=True + forensics
    harness.state.ignore_price_update_on_server = True
    price_quarantined = adapter.update_price("200102", 9_000)
    assert price_quarantined.succeeded is False
    assert price_quarantined.verified is False
    assert price_quarantined.reconcile_required is True
    assert price_quarantined.forensic_bundle is not None
    harness.state.ignore_price_update_on_server = False

    # 2. Delist failure when server silently keeps post -> reconcile_required=True + forensics
    harness.state.ignore_delete_on_server = True
    nike_listing = ChannelListing(
        listing_id="lst_nike",
        sku_id="sku_nike",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=10_000,
        listing_status=ListingStatus.DELIST_QUEUED,
        remote_listing_id="200101",
        remote_url="https://www.band.us/band/72376285/post/200101",
    )
    delist_unverified = adapter.delist(nike_listing, reason="SOLD")
    assert delist_unverified.succeeded is False
    assert delist_unverified.verified is False
    assert delist_unverified.reconcile_required is True
    assert delist_unverified.forensic_bundle is not None
    assert delist_unverified.forensic_bundle.artifacts["dom_snapshot"].is_file()

    # 3. Verified delist via ChannelListing contract AND direct (remote_listing_id, remote_url) call
    harness.state.ignore_delete_on_server = False
    delist_ok = adapter.delist(nike_listing, reason="SOLD")
    assert delist_ok.succeeded is True
    assert delist_ok.verified is True
    assert delist_ok.reconcile_required is False
    assert [p.post_id for p in harness.state.my_posts] == ["200102"]

    delist_direct_ok = adapter.delist(
        "200102",
        "https://www.band.us/band/72376285/post/200102",
        reason="LIQUIDATED",
    )
    assert delist_direct_ok.succeeded is True
    assert delist_direct_ok.verified is True
    assert delist_direct_ok.metadata["reason"] == "LIQUIDATED"
    assert harness.state.my_posts == []

    # 4. Verified delist of pre-publication scheduled reservation ('reserved://...')
    delist_sched = adapter.delist(
        "reserved://default/2026-12-05T10:00:00+09:00/S 아크테릭스",
        None,
        reason="SOLD",
    )
    assert delist_sched.succeeded is True
    assert delist_sched.verified is True
    assert delist_sched.metadata["action"] == "RESERVED_POST_DELETED"
    assert harness.state.scheduled_posts == []

    # 5. ChannelRegistry two-account registration sanity check
    harness_slot2 = MockBandCdpHarness(tmp_path, account_id="slot2", port=53101)
    adapter_slot2 = BandAdapter(transport=harness_slot2.transport, account_id="slot2")
    registry = ChannelRegistry()
    registry.register(adapter)
    registry.register(adapter_slot2)
    assert registry.list_by_channel(ChannelCode.BAND) == (adapter, adapter_slot2)
    health_map = registry.health_check_all()
    assert health_map[(ChannelCode.BAND, "default")].target_ready is True
    assert health_map[(ChannelCode.BAND, "slot2")].target_ready is True


@pytest.mark.parametrize("comment_count", [0, 1])
@pytest.mark.parametrize("sold_channel", ["BUNJANG", "FRUITS"])
def test_cross_market_sale_deletes_empty_band_post_or_comments_sold_out(
    tmp_path: Path, comment_count: int, sold_channel: str
) -> None:
    harness = MockBandCdpHarness(tmp_path)
    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        verify_timeout_ms=250.0,
        poll_interval_ms=25.0,
    )
    entry = MockMyPostEntry(
        post_id=f"sale-{comment_count}",
        band_id="72376285",
        author="다미네",
        body_text="L 나이키\n20.000",
        comment_count=comment_count,
        comments=(
            [MockCommentEntry(author="구매자", body="구매할게요")]
            if comment_count
            else []
        ),
    )
    harness.state.my_posts.append(entry)
    listing = ChannelListing(
        listing_id=f"listing-{comment_count}",
        sku_id=f"sku-{comment_count}",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELIST_QUEUED,
        remote_listing_id=entry.post_id,
        remote_url=entry.canonical_url,
    )

    result = adapter.delist(listing, reason=f"SOLD_ON_{sold_channel}")
    assert result.succeeded and result.verified
    if comment_count == 0:
        assert harness.state.my_posts == []
        assert harness.state.delete_clicks == 1
        assert harness.state.comment_submit_clicks == 0
    else:
        assert len(harness.state.my_posts) == 1
        assert harness.state.delete_clicks == 0
        assert harness.state.comment_submit_clicks == 1
        assert entry.comments[-1].body == "판매완료"
        assert result.detail == "commented_sold_out"


def test_cross_market_sale_does_not_duplicate_existing_sold_out_comment(tmp_path: Path) -> None:
    harness = MockBandCdpHarness(tmp_path)
    adapter = BandAdapter(
        transport=harness.transport,
        account_id="default",
        verify_timeout_ms=250.0,
        poll_interval_ms=25.0,
    )
    entry = MockMyPostEntry(
        post_id="already-sold-out",
        band_id="72376285",
        author="다미네",
        body_text="L 나이키\n20.000",
        comment_count=1,
        comments=[MockCommentEntry(author="다미네", body="판매완료")],
    )
    harness.state.my_posts.append(entry)
    listing = ChannelListing(
        listing_id="listing-existing-comment",
        sku_id="sku-existing-comment",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELIST_QUEUED,
        remote_listing_id=entry.post_id,
        remote_url=entry.canonical_url,
    )

    result = adapter.delist(listing, reason="SOLD_ON_FRUITS")
    assert result.succeeded and result.verified
    assert result.detail == "commented_sold_out"
    assert harness.state.comment_submit_clicks == 0
    assert len(entry.comments) == 1
