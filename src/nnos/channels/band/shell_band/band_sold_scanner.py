"""Conservative comment-presence scanner for posts written by each BAND account."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from nnos.transports.chrome_guard import (
    acquire_global_chrome_lock,
    block_heavy_resources,
    unblock_heavy_resources,
)

from .band_inventory import ACTIVE, BandInventoryStore
from .band_jobs import KST, load_jobs, save_jobs
from .band_session import DEFAULT_BAND_URL, acquire_band_page, suppress_band_tab_pruning
import logging

logger = logging.getLogger(__name__)


MY_POSTS_URL = "https://www.band.us/my/post"
MY_WRITING_VIEW_SELECTOR = '[data-viewname="DMyWritingView"]'
MY_WRITING_TITLE_SELECTOR = '[data-viewname="DMyWritingView"] .uHeaderWrap header.header h1.title'
MY_POST_TAB_SELECTOR = '[data-viewname="DMyWritingView"] ul.userPostNav a._myPostLInk[href="/my/post"]'
MY_POST_LIST_SELECTOR = '[data-viewname="DMyWritingView"] [data-viewname="DMyPostListView"]'
MY_POST_CARD_WRAP_SELECTOR = '[data-viewname="DMyWritingView"] [data-viewname="DMyPostListView"] div.cCard'
BAND_NAME_LINK_SELECTOR = 'h1.feedTitBand a._linkBandName[href]'
POST_ARTICLE_SELECTOR = "article.cContentsCard._postMainWrap"
POST_AUTHOR_LINK_SELECTOR = '[data-viewname="DPostAuthorView"] .postWriterInfoWrap a.text[href*="/post/"]'
POST_BODY_TEXT_SELECTOR = '[data-viewname="DPostTextView"] .postText._postText p.txtBody'
POST_BODY_WRAP_SELECTOR = '[data-viewname="DPostTextView"] .postText._postText'
POST_COUNT_VIEW_SELECTOR = '[data-viewname="DPostCountView"]'
COMMENT_COUNT_BTN_SELECTOR = '[data-viewname="DPostCountView"] button.comment._commentCountBtn'
COMMENT_COUNT_VALUE_SELECTOR = '[data-viewname="DPostCountView"] button.comment._commentCountBtn span.count'
COMMENT_TOGGLE_BTN_SELECTOR = '[data-viewname="DPostCountView"] button.commentToggle._commentToggleBtn'
COMMENT_COLLECTION_SELECTOR = '[data-viewname="DPostCommentMainView"] [data-viewname="DCommentListCollectionView"]'


@dataclass(frozen=True)
class MyPostCard:
    post_url: str
    band_id: str
    author: str
    body_text: str
    comment_count: int | None


def _normalize(text: str) -> str:
    return " ".join(str(text or "").split()).casefold()


def _content_lines(text: str) -> list[str]:
    return [_normalize(line) for line in str(text or "").splitlines() if _normalize(line)]


def _extract_band_id(url: str) -> str:
    match = re.search(r"/band/(\d+)", str(url or ""))
    return match.group(1) if match else ""


def canonicalize_post_url(url: str, *, base_url: str = "https://www.band.us") -> str | None:
    absolute = urljoin(base_url, str(url or "").strip())
    parts = urlsplit(absolute)
    if parts.scheme not in {"http", "https"} or (parts.hostname or "").casefold() not in {
            "band.us", "www.band.us"}:
        return None
    match = re.fullmatch(r"/band/(\d+)/post/([^/?#]+)/?", parts.path)
    if not match:
        return None
    return f"https://www.band.us/band/{match.group(1)}/post/{match.group(2)}"


def _extract_article_comment_count(article) -> int | None:
    """Read only the explicit comment counter/list belonging to this post card."""
    values = []
    count_node = article.select_one(COMMENT_COUNT_VALUE_SELECTOR)
    if count_node:
        match = re.fullmatch(r"\s*(\d+)\s*", count_node.get_text(" ", strip=True))
        if match:
            values.append(int(match.group(1)))
    if not values:
        button = article.select_one(COMMENT_COUNT_BTN_SELECTOR)
        if button:
            match = re.search(r"댓글\s*(\d+)", button.get_text(" ", strip=True))
            if match:
                values.append(int(match.group(1)))

    # The snapshot's comment collection is empty while collapsed. If BAND has
    # rendered its contents, count only non-empty direct children of that
    # card-local collection; do not inspect generic .count/read badges.
    comments = _extract_article_comments(article)
    if comments:
        values.append(len(comments))
    positive = max(values, default=0)
    return positive if positive > 0 else None


def _extract_article_comments(article) -> list[str]:
    """Collect comment text without including BAND's per-comment menu labels."""
    collection = article.select_one(COMMENT_COLLECTION_SELECTOR)
    if collection is None:
        return []
    # Import lazily: band_market_learner imports this module's BAND selectors.
    from nnos.intelligence.band_market_learner import clean_band_comment_text

    comments = []
    for child in collection.find_all(recursive=False):
        cleaned = clean_band_comment_text(child.get_text(" ", strip=True))
        if cleaned:
            comments.append(cleaned)
    return comments


class BandSoldScanner:
    """Mark an item SOLD only from a comment on a post in the account's own-posts view."""

    def __init__(self, accounts_store, inventory_store: BandInventoryStore):
        self.accounts_store = accounts_store
        self.inventory_store = inventory_store

    @staticmethod
    def _direct_urls(item) -> list[str]:
        urls = []
        for value in item.post_urls:
            normalized = canonicalize_post_url(value)
            if normalized and normalized not in urls:
                urls.append(normalized)
        return urls

    @staticmethod
    def _post_matches_item(item, body_text: str) -> bool:
        item_lines = _content_lines(item.snapshot.get("content", ""))
        post_lines = _content_lines(body_text)
        return bool(item_lines) and post_lines == item_lines

    @staticmethod
    def parse_my_posts_html(html: str, *, target_band_id: str | None = None) -> list[MyPostCard]:
        soup = BeautifulSoup(str(html or ""), "html.parser")
        # This is a deliberate hard boundary: never parse a normal band feed.
        if not soup.select_one(MY_WRITING_VIEW_SELECTOR) or not soup.select_one(MY_POST_LIST_SELECTOR):
            return []
        cards = []
        seen = set()
        for card in soup.select(MY_POST_CARD_WRAP_SELECTOR):
            article = card.select_one(POST_ARTICLE_SELECTOR)
            if not article:
                continue
            author_link = article.select_one(POST_AUTHOR_LINK_SELECTOR)
            post_url = canonicalize_post_url(author_link.get("href", "")) if author_link else None
            if not post_url or post_url in seen:
                continue
            band_id = _extract_band_id(post_url)
            band_link = card.select_one(BAND_NAME_LINK_SELECTOR)
            card_band_id = _extract_band_id(band_link.get("href", "")) if band_link else ""
            if card_band_id and card_band_id != band_id:
                continue
            if target_band_id and band_id != str(target_band_id):
                continue
            body_node = (article.select_one(POST_BODY_TEXT_SELECTOR)
                         or article.select_one(POST_BODY_WRAP_SELECTOR))
            body_text = body_node.get_text("\n", strip=True) if body_node else ""
            cards.append(MyPostCard(
                post_url=post_url,
                band_id=band_id,
                author=author_link.get_text(" ", strip=True),
                body_text=body_text,
                comment_count=_extract_article_comment_count(article),
            ))
            seen.add(post_url)
        return cards

    @staticmethod
    def parse_single_post_html(html: str, *, post_url: str,
                               target_band_id: str | None = None) -> MyPostCard | None:
        soup = BeautifulSoup(str(html or ""), "html.parser")
        article = soup.select_one(POST_ARTICLE_SELECTOR)
        if not article:
            return None
        author_link = article.select_one(POST_AUTHOR_LINK_SELECTOR)
        canonical_url = canonicalize_post_url(
            author_link.get("href", "") if author_link else post_url
        )
        if not canonical_url:
            canonical_url = canonicalize_post_url(post_url)
        if not canonical_url:
            return None
        band_id = _extract_band_id(canonical_url)
        if target_band_id and band_id != str(target_band_id):
            return None
        body_node = article.select_one(POST_BODY_TEXT_SELECTOR) or article.select_one(POST_BODY_WRAP_SELECTOR)
        return MyPostCard(
            post_url=canonical_url,
            band_id=band_id,
            author=author_link.get_text(" ", strip=True) if author_link else "",
            body_text=body_node.get_text("\n", strip=True) if body_node else "",
            comment_count=_extract_article_comment_count(article),
        )

    @staticmethod
    def _page_has_my_posts(page) -> bool:
        try:
            html = page.content()
        except Exception:
            return False
        soup = BeautifulSoup(html, "html.parser")
        return bool(soup.select_one(MY_WRITING_VIEW_SELECTOR) and soup.select_one(MY_POST_LIST_SELECTOR))

    @staticmethod
    def _open_my_posts_page(page, *, band_url: str = DEFAULT_BAND_URL) -> bool:
        def wait_for_view(timeout=8000):
            page.locator(MY_WRITING_VIEW_SELECTOR).wait_for(timeout=timeout)
            page.locator(MY_POST_LIST_SELECTOR).wait_for(timeout=timeout)
            tab = page.locator(MY_POST_TAB_SELECTOR)
            try:
                if tab.count() and "active" not in (tab.get_attribute("class") or "").split():
                    tab.click()
                    page.locator(MY_POST_LIST_SELECTOR).wait_for(timeout=timeout)
            except Exception as exc:
                logger.debug("Ignored %s in wait_for_view: %s", type(exc).__name__, exc)
            return BandSoldScanner._page_has_my_posts(page)

        try:
            page.goto(MY_POSTS_URL)
            if wait_for_view():
                return True
        except Exception as exc:
            logger.debug("Ignored %s in _open_my_posts_page: %s", type(exc).__name__, exc)

        # Fallback for sessions that need to establish the BAND shell first.
        try:
            page.goto(band_url)
            page.get_by_role("complementary").get_by_role(
                "button", name="글쓰기", exact=True
            ).wait_for(timeout=10000)
        except Exception:
            return False

        try:
            direct_link = page.locator('a[href="/my/post"], a[href$="/my/post"], a._myPostLInk').first
            if direct_link.count():
                direct_link.click()
                if wait_for_view():
                    return True
        except Exception as exc:
            logger.debug("Ignored %s in _open_my_posts_page: %s", type(exc).__name__, exc)
        try:
            profile = page.get_by_role("button", name=re.compile(r"내 정보|프로필|내 메뉴"))
            if profile.count():
                profile.first.click()
                page.get_by_role("link", name=re.compile(r"내가 쓴 글")).click()
                if wait_for_view():
                    return True
        except Exception as exc:
            logger.debug("Ignored %s in _open_my_posts_page: %s", type(exc).__name__, exc)
        try:
            page.goto(MY_POSTS_URL)
            return wait_for_view()
        except Exception:
            return False

    @classmethod
    def _collect_my_posts(cls, page, max_posts: int, cancel_token=None, *,
                          target_band_id: str) -> tuple[list[MyPostCard], bool]:
        candidates: dict[str, MyPostCard] = {}
        stable_scrolls = 0
        max_scrolls = max(100, int(max_posts) // 4 + 20)
        for _ in range(max_scrolls):
            if cancel_token and cancel_token.is_cancelled:
                break
            try:
                parsed = cls.parse_my_posts_html(page.content(), target_band_id=target_band_id)
            except Exception:
                parsed = []
            before = len(candidates)
            for post in parsed:
                candidates.setdefault(post.post_url, post)
            if len(candidates) >= max_posts:
                break
            try:
                before_h = page.evaluate(
                    "() => Math.max(document.documentElement.scrollHeight, document.body.scrollHeight)"
                )
                page.evaluate(
                    "() => window.scrollTo(0, Math.max(document.documentElement.scrollHeight, document.body.scrollHeight))"
                )
                grew = False
                for _poll in range(5):
                    page.wait_for_timeout(300)
                    after_h = page.evaluate(
                        "() => Math.max(document.documentElement.scrollHeight, document.body.scrollHeight)"
                    )
                    if isinstance(after_h, (int, float)) and isinstance(before_h, (int, float)) and after_h > before_h:
                        grew = True
                        break
            except Exception:
                break
            if len(candidates) == before and not grew:
                stable_scrolls += 1
                if stable_scrolls >= 4:
                    break
            else:
                stable_scrolls = 0
        cards = list(candidates.values())
        return cards[:max_posts], len(cards) >= max_posts

    def scan(self, accounts, *, cancel_token=None, progress_callback=None,
             log_callback=None, max_feed_posts: int = 1_000, jobs_path=None,
             background: bool = False) -> dict:
        from playwright.sync_api import sync_playwright

        expired_at_start = self.inventory_store.refresh_expirations()
        targets = [item for item in self.inventory_store.all_items()
                   if item.status == ACTIVE and item.exposure_count > 0]
        newly_sold: list[str] = []
        scanned = 0
        unlogged = []
        active_accounts = [account for account in accounts if account.enabled]
        total = max(1, len(targets))
        target_band_id = _extract_band_id(DEFAULT_BAND_URL)

        def log(message):
            if log_callback:
                log_callback(f"[밴드 댓글 스캔] {message}")

        for account_index, account in enumerate(active_accounts):
            if cancel_token and cancel_token.is_cancelled:
                break
            session = self.accounts_store.session(account)
            with acquire_global_chrome_lock():
                try:
                    state = session.open(background=background)
                    if not state.get("connected"):
                        unlogged.append(account.id)
                        log(f"{account.name}: 전용 크롬 연결 실패")
                        continue
                    with suppress_band_tab_pruning(), sync_playwright() as playwright:
                        browser = playwright.chromium.connect_over_cdp(state["endpoint"])
                        try:
                            context = browser.contexts[0]
                            try:
                                page = acquire_band_page(context, MY_POSTS_URL)
                            except Exception:
                                pages = list(getattr(context, "pages", []))
                                page = next((candidate for candidate in pages
                                             if "band.us" in urlsplit(candidate.url).netloc), None)
                                page = page or context.new_page()
                            block_heavy_resources(page)
                            page.set_default_timeout(12000)
                            if not self._open_my_posts_page(page):
                                unlogged.append(account.id)
                                log(f"{account.name}: 내가 쓴 글 페이지 진입 실패 또는 로그인 확인 필요")
                                continue
                            my_posts, truncated = self._collect_my_posts(
                                page, max_feed_posts, cancel_token, target_band_id=target_band_id
                            )
                            posts_by_url = {post.post_url: post for post in my_posts}
                            known_authors = {_normalize(post.author) for post in my_posts if post.author.strip()}
                            if getattr(account, "identity", "").strip():
                                known_authors.add(_normalize(account.identity))

                            for index, item in enumerate(targets):
                                if cancel_token and cancel_token.is_cancelled:
                                    break
                                if item.item_uid in newly_sold:
                                    continue
                                direct_urls = set(self._direct_urls(item))
                                matches = [post for post in my_posts
                                           if post.post_url in direct_urls or self._post_matches_item(item, post.body_text)]
                                matched_urls = {post.post_url for post in matches}
                                if truncated and known_authors:
                                    for url in direct_urls - set(posts_by_url):
                                        try:
                                            page.goto(url)
                                            extra = self.parse_single_post_html(
                                                page.content(), post_url=url, target_band_id=target_band_id
                                            )
                                            if (extra and _normalize(extra.author) in known_authors
                                                    and self._post_matches_item(item, extra.body_text)):
                                                matches.append(extra)
                                                matched_urls.add(extra.post_url)
                                        except Exception as exc:
                                            log(f"게시글 확인 실패 · {url}: {exc}")
                                for post in matches:
                                    if post.post_url in direct_urls or post.post_url in posts_by_url or post.post_url in matched_urls:
                                        self.inventory_store.add_post_url(item.item_uid, post.post_url)
                                    scanned += 1
                                    count = post.comment_count
                                    if count is not None and count > 0:
                                        self.inventory_store.mark_sold(
                                            item.item_uid, reason=f"댓글 {count}개 자동 감지", post_url=post.post_url
                                        )
                                        newly_sold.append(item.item_uid)
                                        log(f"판매완료 감지 · {item.snapshot.get('brand', '')} "
                                            f"{item.snapshot.get('size', '')} · 댓글 {count}개")
                                        break
                                if progress_callback:
                                    progress_callback(int(((account_index * total) + index + 1) * 100 /
                                                          max(1, len(active_accounts) * total)))
                        finally:
                            try:
                                unblock_heavy_resources(page)
                                browser.close()
                            except Exception:
                                pass
                except Exception as exc:
                    unlogged.append(account.id)
                    log(f"{account.name}: 스캔 실패 · {exc}")
                finally:
                    if background:
                        try:
                            session.close()
                        except Exception as close_exc:
                            log(f"{account.name}: 전용 크롬 종료 경고 · {close_exc}")

        target_jobs_path = jobs_path or (self.accounts_store.root / "default" / "jobs.json")
        expired = [item.item_uid for item in expired_at_start]
        expired.extend(item.item_uid for item in self.inventory_store.refresh_expirations())
        if newly_sold or expired:
            jobs = load_jobs(target_jobs_path)
            self.inventory_store.sync_from_jobs(jobs)
            terminal = set(newly_sold) | set(expired)
            remaining = [job for job in jobs if not (job.status == "대기" and job.item_uid in terminal)]
            if len(remaining) != len(jobs):
                save_jobs(target_jobs_path, remaining)
        result = {
            "scanned_count": scanned,
            "newly_sold_uids": list(dict.fromkeys(newly_sold)),
            "expired_uids": list(dict.fromkeys(expired)),
            "unlogged_accounts": list(dict.fromkeys(unlogged)),
        }
        log(f"완료 · 확인 {scanned}건 / 신규 판매완료 {len(result['newly_sold_uids'])}건 / 만료 {len(expired)}건")
        return result


__all__ = [
    "BandSoldScanner", "MyPostCard", "MY_POSTS_URL", "MY_WRITING_VIEW_SELECTOR",
    "MY_WRITING_TITLE_SELECTOR", "MY_POST_TAB_SELECTOR", "MY_POST_LIST_SELECTOR",
    "MY_POST_CARD_WRAP_SELECTOR", "BAND_NAME_LINK_SELECTOR", "POST_ARTICLE_SELECTOR",
    "POST_AUTHOR_LINK_SELECTOR", "POST_BODY_TEXT_SELECTOR", "POST_BODY_WRAP_SELECTOR",
    "POST_COUNT_VIEW_SELECTOR", "COMMENT_COUNT_BTN_SELECTOR", "COMMENT_COUNT_VALUE_SELECTOR",
    "COMMENT_TOGGLE_BTN_SELECTOR", "COMMENT_COLLECTION_SELECTOR", "canonicalize_post_url",
]
