"""Verified Naver Band ``/my/post`` DOM selectors and URL canonicalization (Layer 3).

The constants in this module are ported from the production-validated
``../ninety-nine-shell/core/band_sold_scanner.py`` snapshot inspected on 2026-12-01.
They are deliberately narrow: every selector is anchored to the BAND
``data-viewname`` boundaries that were observed in ``band_my_posts_dom.html`` so a
normal band feed can never be mistaken for the seller's own-posts view.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

# Absolute entrypoint for the seller workspace.
MY_POSTS_URL = "https://www.band.us/my/post"

# ---------------------------------------------------------------------------
# ``data-viewname`` boundary names (observed values, not CSS selectors).
# ---------------------------------------------------------------------------
DMY_WRITING_VIEW_NAME = "DMyWritingView"
DMY_POST_LIST_VIEW_NAME = "DMyPostListView"
DCOMMENT_LIST_COLLECTION_VIEW_NAME = "DCommentListCollectionView"

# ---------------------------------------------------------------------------
# My-posts boundary selectors.
# ---------------------------------------------------------------------------
MY_WRITING_VIEW_SELECTOR = f'[data-viewname="{DMY_WRITING_VIEW_NAME}"]'
MY_WRITING_TITLE_SELECTOR = (
    '[data-viewname="DMyWritingView"] .uHeaderWrap header.header h1.title'
)
MY_POST_TAB_SELECTOR = (
    '[data-viewname="DMyWritingView"] ul.userPostNav a._myPostLInk[href="/my/post"]'
)
MY_POST_LIST_SELECTOR = f'[data-viewname="{DMY_POST_LIST_VIEW_NAME}"]'
MY_POST_CARD_WRAP_SELECTOR = (
    '[data-viewname="DMyWritingView"] '
    '[data-viewname="DMyPostListView"] div.cCard'
)
BAND_NAME_LINK_SELECTOR = "h1.feedTitBand a._linkBandName[href]"

# Short aliases mirroring the view names used throughout the PR-3.2 brief.
DMyWritingView = MY_WRITING_VIEW_SELECTOR
DMyPostListView = MY_POST_LIST_SELECTOR

# ---------------------------------------------------------------------------
# Post article, body, and comment counter selectors.
# ---------------------------------------------------------------------------
POST_ARTICLE_SELECTOR = "article.cContentsCard._postMainWrap"
POST_AUTHOR_LINK_SELECTOR = (
    '[data-viewname="DPostAuthorView"] .postWriterInfoWrap a.text[href*="/post/"]'
)
POST_BODY_TEXT_SELECTOR = '[data-viewname="DPostTextView"] .postText._postText p.txtBody'
POST_BODY_WRAP_SELECTOR = '[data-viewname="DPostTextView"] .postText._postText'
POST_MORE_VIEW_SELECTOR = '[data-viewname="DPostMoreOptionListView"]'
POST_MORE_BTN_SELECTOR = '[data-viewname="DPostMoreOptionListView"] button.postSet._btnPostMore'
POST_MORE_MENU_SELECTOR = '[data-viewname="DPostMoreOptionListView"] ._postMoreMenu'
POST_COUNT_VIEW_SELECTOR = '[data-viewname="DPostCountView"]'
COMMENT_COUNT_BTN_SELECTOR = '[data-viewname="DPostCountView"] button.comment._commentCountBtn'
COMMENT_COUNT_VALUE_SELECTOR = (
    '[data-viewname="DPostCountView"] button.comment._commentCountBtn span.count'
)
COMMENT_TOGGLE_BTN_SELECTOR = (
    '[data-viewname="DPostCountView"] button.commentToggle._commentToggleBtn'
)
COMMENT_COLLECTION_SELECTOR = (
    '[data-viewname="DPostCommentMainView"] '
    '[data-viewname="DCommentListCollectionView"]'
)

# ---------------------------------------------------------------------------
# Expanded comment-list selectors (``_commentToggleBtn`` click result).
#
# BAND renders the expanded list inside ``DCommentListCollectionView``. Item
# view names have been observed as ``DCommentView``/``DCommentItemView``; the
# class-based fallbacks keep the parser resilient to BAND's HTML revisions.
# ---------------------------------------------------------------------------
COMMENT_ITEM_SELECTORS: tuple[str, ...] = (
    '[data-viewname="DCommentView"]',
    '[data-viewname="DCommentItemView"]',
    "li.commentItem",
    "div.commentItem",
    "li._commentItem",
    "div._commentItem",
    "li.comment",
    "li",
)

COMMENT_AUTHOR_SELECTORS: tuple[str, ...] = (
    'a.text[href*="/profile"]',
    ".commentWriter a[href]",
    '[data-viewname="DCommentWriterView"]',
    "a.name",
    ".commentName",
    "a._commentWriter",
    ".commentWriter",
    "a.profile",
)

COMMENT_BODY_SELECTORS: tuple[str, ...] = (
    ".commentText",
    '[data-viewname="DCommentTextView"]',
    "p.txtComment",
    ".txtComment",
    ".commentContent .text",
    ".commentBody .text",
    ".commentContent",
    ".commentBody",
)

# Review checklist: the snapshot must expose both boundaries before a scan.
REQUIRED_MY_POSTS_BOUNDARIES: tuple[str, ...] = (
    MY_WRITING_VIEW_SELECTOR,
    MY_POST_LIST_SELECTOR,
)


def canonicalize_post_url(url: str, *, base_url: str = "https://www.band.us") -> str | None:
    """Return the canonical ``https://www.band.us/band/{band_id}/post/{post_id}`` URL.

    Anything outside the BAND post namespace is rejected so the sold scanner can
    never record an arbitrary link as a tracked listing.
    """

    absolute = urljoin(base_url, str(url or "").strip())
    parts = urlsplit(absolute)
    if parts.scheme not in {"http", "https"} or (parts.hostname or "").casefold() not in {
        "band.us",
        "www.band.us",
    }:
        return None
    match = re.fullmatch(r"/band/(\d+)/post/([^/?#]+)/?", parts.path)
    if not match:
        return None
    return f"https://www.band.us/band/{match.group(1)}/post/{match.group(2)}"


def extract_band_id(url: str) -> str:
    """Extract numeric ``band_id`` from a BAND URL, or return ``''``."""

    match = re.search(r"/band/(\d+)", str(url or ""))
    return match.group(1) if match else ""


def extract_post_id(url: str) -> str:
    """Extract ``post_id`` from a canonicalizable BAND post URL, or return ``''``."""

    canonical = canonicalize_post_url(url)
    if canonical is None:
        return ""
    match = re.fullmatch(r"https://www\.band\.us/band/\d+/post/([^/?#]+)", canonical)
    return match.group(1) if match else ""


__all__ = [
    "BAND_NAME_LINK_SELECTOR",
    "COMMENT_AUTHOR_SELECTORS",
    "COMMENT_BODY_SELECTORS",
    "COMMENT_COLLECTION_SELECTOR",
    "COMMENT_COUNT_BTN_SELECTOR",
    "COMMENT_COUNT_VALUE_SELECTOR",
    "COMMENT_ITEM_SELECTORS",
    "COMMENT_TOGGLE_BTN_SELECTOR",
    "DCOMMENT_LIST_COLLECTION_VIEW_NAME",
    "DMY_POST_LIST_VIEW_NAME",
    "DMY_WRITING_VIEW_NAME",
    "DMyPostListView",
    "DMyWritingView",
    "MY_POSTS_URL",
    "MY_POST_CARD_WRAP_SELECTOR",
    "MY_POST_LIST_SELECTOR",
    "MY_POST_TAB_SELECTOR",
    "MY_WRITING_TITLE_SELECTOR",
    "MY_WRITING_VIEW_SELECTOR",
    "POST_ARTICLE_SELECTOR",
    "POST_AUTHOR_LINK_SELECTOR",
    "POST_BODY_TEXT_SELECTOR",
    "POST_BODY_WRAP_SELECTOR",
    "POST_COUNT_VIEW_SELECTOR",
    "POST_MORE_BTN_SELECTOR",
    "POST_MORE_MENU_SELECTOR",
    "POST_MORE_VIEW_SELECTOR",
    "REQUIRED_MY_POSTS_BOUNDARIES",
    "canonicalize_post_url",
    "extract_band_id",
    "extract_post_id",
]
