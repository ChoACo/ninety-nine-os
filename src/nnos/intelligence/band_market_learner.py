"""Read-only BAND history learning, unsold diagnosis, and learned pricing."""

from __future__ import annotations

import hashlib
import logging
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
from PIL import Image

from nnos.channels.band.shell_band.band_sold_scanner import (
    MY_POSTS_URL,
)
from nnos.domain.entities import kst_now
from nnos.gpu.visual_embedder import (
    LocalSiglipVisualEmbedder,
    is_local_siglip_disabled,
    is_server_learning_disabled,
)
from nnos.intelligence.band_market_parser import (
    BAND_AUCTION_CLOSE_HOUR_KST,
    DEFAULT_THUMB_ROOT,
    BandSaleSignal,
    _as_kst,
    _iso,
    brands_match,
    clean_band_comment_text,
    detect_brand,
    detect_category,
    detect_gender,
    detect_size,
    diagnose_unsold_posts,
    evaluate_band_sale_signal,
    is_band_post_before_auction_close,
    normalize_size,
    parse_band_posts_html,
    parse_posted_at,
    parse_price_krw,
)
from nnos.intelligence.band_market_pricer import (
    BandLearnedPricer,
    BandPriceRecommendation,
)
from nnos.ledger.band_learning_repo import (
    BandLearningRepository,
    BandMarketPost,
)
from nnos.ledger.connection import LedgerDatabase

logger = logging.getLogger(__name__)

class BandHistoryCollector:
    """Read-only BAND collector for 60-day feeds and two-account own posts."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        storage: object | None = None,
        accounts_store: object | None = None,
        thumb_root: str | Path | None = None,
        embedder: object | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.repo = BandLearningRepository(db)
        self.storage = storage
        self.thumb_root = Path(thumb_root) if thumb_root is not None else DEFAULT_THUMB_ROOT
        self._accounts_store = accounts_store
        self._embedder = embedder
        self._clock = clock or kst_now

    def _now(self) -> datetime:
        return _as_kst(self._clock())

    @staticmethod
    def _post_is_older_than(post: BandMarketPost, cutoff: datetime) -> bool:
        parsed = parse_posted_at(post.posted_at)
        if not parsed:
            return False
        try:
            posted_at = datetime.fromisoformat(parsed)
        except ValueError:
            return False
        return _as_kst(posted_at) < _as_kst(cutoff)

    def _accounts(self) -> Any:
        if self._accounts_store is not None:
            return self._accounts_store
        from nnos.channels.band.shell_band.band_accounts import BandAccounts

        if self.storage is not None and hasattr(self.storage, "app_root"):
            root = Path(self.storage.app_root) / "band"  # type: ignore[attr-defined]
        else:
            root = None
        self._accounts_store = BandAccounts(root)
        return self._accounts_store

    def collect_band_feed(
        self,
        days: int = 60,
        max_posts: int = 1_500,
        *,
        skip_existing_closed: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[BandMarketPost]:
        """Scroll the target band feed until five consecutive posts are older than the window."""
        if self._embedder is None and is_server_learning_disabled():
            logger.debug("Skipping competitor BAND feed learning loop on headless server.")
            return []
        started_at = _iso(self._now())
        cutoff = self._now() - timedelta(days=max(1, int(days)))
        posts: list[BandMarketPost] = []
        stale_streak = 0
        seen: dict[str, BandMarketPost] = {}
        known: dict[str, BandMarketPost] = {}
        closed_uids: set[str] = set()
        from nnos.channels.band.shell_band.band_session import DEFAULT_BAND_URL

        page = self._open_account_page("default", DEFAULT_BAND_URL)
        try:
            for iteration in range(max(1, int(max_posts) // 10 + 5)):
                parsed = parse_band_posts_html(
                    page.content(),
                    account_id="feed",
                    is_own_post=False,
                    now=self._now(),
                )
                if skip_existing_closed:
                    known.update(
                        self.repo.get_posts_by_uids([post.post_uid for post in parsed])
                    )
                new_posts = []
                for post in parsed:
                    if post.post_uid in seen:
                        continue
                    previous = known.get(post.post_uid)
                    if previous is not None and self._post_is_older_than(
                        previous, self._now() - timedelta(hours=24)
                    ) and (previous.is_sold or previous.comment_count == post.comment_count):
                        seen[post.post_uid] = previous
                        closed_uids.add(post.post_uid)
                        continue
                    new_posts.append(post)
                if not new_posts and iteration > 0:
                    self._scroll(page)
                    continue
                for post in new_posts:
                    seen[post.post_uid] = post
                    if self._post_is_older_than(post, cutoff):
                        stale_streak += 1
                        if stale_streak >= 5:
                            posts = [
                                item
                                for item in seen.values()
                                if not self._post_is_older_than(item, cutoff)
                            ]
                            active_posts = [
                                item for item in posts[:max_posts]
                                if item.post_uid not in closed_uids
                            ]
                            return self._finalize(
                                active_posts,
                                scope="FEED_60D",
                                started_at=started_at,
                                days=days,
                                progress_callback=progress_callback,
                            )
                    else:
                        stale_streak = 0
                if len(seen) >= max_posts:
                    break
                self._scroll(page)
                if progress_callback is not None:
                    progress_callback(
                        min(len(seen), max_posts), max_posts, "밴드 60일 피드 수집 중..."
                    )
        finally:
            self._close_session("default")
        posts = [
            item
            for item in seen.values()
            if not self._post_is_older_than(item, cutoff)
        ]
        return self._finalize(
            [item for item in posts[:max_posts] if item.post_uid not in closed_uids],
            scope="FEED_60D",
            started_at=started_at,
            days=days,
            progress_callback=progress_callback,
        )

    def collect_own_posts(
        self,
        accounts: Sequence[str] = ("default", "slot2"),
        days: int = 30,
        max_posts: int = 2_000,
        *,
        background: bool = True,
        extra_unconfirmed_urls: Sequence[tuple[str, str]] = (),
        max_detail_lookups: int = 30,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[BandMarketPost]:
        """Scan ``/my/post`` for each account across full infinite scroll up to ``days``.

        ``background=False`` closes any headless connection first and reopens
        the dedicated Chrome profile visibly so the owner can watch the scan.
        Comment toggles are clicked only to read hidden text; posts are never
        edited or deleted.
        """
        started_at = _iso(self._now())
        cutoff = self._now() - timedelta(days=max(1, int(days)))
        collected: dict[str, BandMarketPost] = {}
        account_ids = tuple(str(account) for account in accounts if str(account))
        max_scrolls = max(120, int(max_posts) // 4 + 20)
        for index, account_id in enumerate(account_ids, start=1):
            page = self._open_account_page(
                account_id, MY_POSTS_URL, background=background
            )
            try:
                from nnos.channels.band.shell_band.band_sold_scanner import BandSoldScanner

                if not BandSoldScanner._open_my_posts_page(page):
                    continue
                seen: dict[str, BandMarketPost] = {}
                stale_scrolls = 0
                past_cutoff_batches = 0
                for _ in range(max_scrolls):
                    self._expand_own_post_comments(page)
                    try:
                        raw_html = page.content()
                    except Exception as exc:
                        if seen:
                            logger.warning(
                                "BAND own-posts scroll ended early for %s (%d posts kept): %s",
                                account_id,
                                len(seen),
                                exc,
                            )
                            break
                        raise
                    parsed = parse_band_posts_html(
                        raw_html,
                        account_id=account_id,
                        is_own_post=True,
                        now=self._now(),
                    )
                    before_seen = len(seen)
                    batch_oldest: datetime | None = None
                    for post in parsed:
                        seen.setdefault(post.post_uid, post)
                        posted = parse_posted_at(post.posted_at, now=self._now())
                        if posted:
                            dt = datetime.fromisoformat(posted)
                            if batch_oldest is None or dt < batch_oldest:
                                batch_oldest = dt
                    if progress_callback is not None:
                        progress_callback(
                            index,
                            len(account_ids),
                            f"{account_id} 내 게시글 스캔 중… ({len(seen):,}건 수집)",
                        )
                    if len(seen) >= max_posts:
                        break
                    if batch_oldest is not None and batch_oldest < cutoff:
                        past_cutoff_batches += 1
                        if past_cutoff_batches >= 2:
                            break
                    else:
                        past_cutoff_batches = 0
                    grew = self._scroll_to_bottom_and_wait(page)
                    if len(seen) == before_seen and not grew:
                        stale_scrolls += 1
                        if stale_scrolls >= 4:
                            break
                    else:
                        stale_scrolls = 0
                acct_extra = [
                    url
                    for acc_id, url in extra_unconfirmed_urls
                    if (not acc_id or acc_id == account_id) and str(url or "").strip()
                ]
                self._enrich_posts_via_direct_url(
                    page,
                    account_id=account_id,
                    seen=seen,
                    extra_urls=acct_extra,
                    max_detail_lookups=max_detail_lookups,
                )
                extra_set = {u.split("#", 1)[0].rstrip("/") for u in acct_extra}
                for post in seen.values():
                    norm_u = str(post.post_url or "").split("#", 1)[0].rstrip("/")
                    posted = parse_posted_at(post.posted_at, now=self._now())
                    if (
                        norm_u not in extra_set
                        and posted
                        and datetime.fromisoformat(posted) < cutoff
                    ):
                        continue
                    collected[post.post_uid] = post
            finally:
                self._close_session(account_id)
            if progress_callback is not None:
                progress_callback(
                    index,
                    len(account_ids),
                    f"{account_id} 내 게시글 스캔 완료 ({len(collected):,}건 누적)",
                )
        return self._finalize(
            list(collected.values()),
            scope="MY_POSTS_30D",
            started_at=started_at,
            days=days,
            progress_callback=progress_callback,
        )

    def _finalize(
        self,
        posts: list[BandMarketPost],
        *,
        scope: str,
        started_at: str,
        days: int,
        progress_callback: Callable[[int, int, str], None] | None,
    ) -> list[BandMarketPost]:
        if self._embedder is None and is_server_learning_disabled():
            diagnosed = list(posts)
        else:
            cached = [self._cache_thumbnail(post) for post in posts]
            embedded = self._embed_posts(cached)
            comparables = self.repo.list_recent_posts(
                max(90, int(days)), now=self._now()
            )
            diagnosed = diagnose_unsold_posts(
                embedded,
                comparables=[*comparables, *embedded],
                now=self._now(),
            )
        if diagnosed:
            confirmed_solo: dict[str, int] = {}
            post_uids = [post.post_uid for post in diagnosed if post.post_uid]
            with self.db.read_connection() as conn:
                for offset in range(0, len(post_uids), 400):
                    batch = post_uids[offset : offset + 400]
                    placeholders = ", ".join("?" for _ in batch)
                    rows = conn.execute(
                        f"""
                        SELECT post_uid, sold_price_krw, list_price_krw
                        FROM band_market_posts
                        WHERE unsold_reason = 'CONFIRMED_BAND_ONLY'
                          AND post_uid IN ({placeholders});
                        """,
                        tuple(batch),
                    ).fetchall()
                    confirmed_solo.update(
                        {
                            str(row["post_uid"]): int(
                                row["sold_price_krw"] or row["list_price_krw"] or 0
                            )
                            for row in rows
                        }
                    )
            self.repo.upsert_posts(diagnosed)
            if confirmed_solo:
                with self.db.write_transaction() as conn:
                    conn.executemany(
                        """
                        UPDATE band_market_posts
                        SET is_sold = 1,
                            sold_price_krw = ?,
                            unsold_reason = 'CONFIRMED_BAND_ONLY'
                        WHERE post_uid = ?;
                        """,
                        [
                            (sold_price, post_uid)
                            for post_uid, sold_price in confirmed_solo.items()
                        ],
                    )
        sold_count = sum(1 for post in diagnosed if post.is_sold)
        self.repo.record_learning_run(
            scope=scope,
            total_scanned=len(diagnosed),
            sold_count=sold_count,
            unsold_count=len(diagnosed) - sold_count,
            started_at=started_at,
            finished_at=_iso(self._now()),
        )
        if progress_callback is not None:
            progress_callback(len(diagnosed), len(diagnosed), "밴드 학습 저장 완료")
        return diagnosed

    def _cache_thumbnail(self, post: BandMarketPost) -> BandMarketPost:
        url = post.thumbnail_path.strip()
        if not url.startswith(("http://", "https://")):
            return post
        try:
            suffix = Path(urlsplit(url).path).suffix.casefold()
            if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                suffix = ".jpg"
            self.thumb_root.mkdir(parents=True, exist_ok=True)
            target = self.thumb_root / (
                hashlib.sha256(url.encode("utf-8")).hexdigest()[:32] + suffix
            )
            if not target.is_file():
                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 NinetyNineOS-BandLearning/1.0"},
                )
                with urllib.request.urlopen(request, timeout=20) as response:
                    data = response.read(8 * 1024 * 1024 + 1)
                if len(data) > 8 * 1024 * 1024:
                    return post
                target.write_bytes(data)
            return replace(post, thumbnail_path=str(target))
        except Exception as exc:
            logger.info("BAND thumbnail cache skipped: %s", exc)
            return post

    def _embed_posts(self, posts: list[BandMarketPost]) -> list[BandMarketPost]:
        if self._embedder is None and (
            is_local_siglip_disabled() or is_server_learning_disabled()
        ):
            return posts
        targets = [
            (index, Path(post.thumbnail_path))
            for index, post in enumerate(posts)
            if post.thumbnail_path and Path(post.thumbnail_path).is_file()
        ]
        if not targets:
            return posts
        embedder = self._embedder or LocalSiglipVisualEmbedder()
        try:
            updated = list(posts)
            for offset in range(0, len(targets), 32):
                batch = targets[offset : offset + 32]
                images: list[Image.Image] = []
                indexes: list[int] = []
                for index, path in batch:
                    try:
                        with Image.open(path) as image:
                            images.append(image.convert("RGB").copy())
                        indexes.append(index)
                    except Exception as exc:
                        logger.info("BAND learning image skipped: %s", exc)
                if not images:
                    continue
                vectors = embedder.embed_images(images)
                if getattr(vectors, "ndim", 0) != 2 or vectors.shape[0] != len(indexes):
                    continue
                for row, index in enumerate(indexes):
                    vector = np.asarray(vectors[row], dtype=np.float32).reshape(-1)
                    norm = float(np.linalg.norm(vector))
                    if vector.size == 0 or norm <= 0:
                        continue
                    normalized = (vector / norm).astype(np.float32)
                    updated[index] = replace(
                        updated[index],
                        visual_embedding=normalized.tobytes(),
                        embedding_dim=int(normalized.size),
                    )
            return updated
        except Exception as exc:
            logger.warning("BAND learning embedding skipped: %s", exc)
            return posts
        finally:
            unload = getattr(embedder, "unload", None)
            if callable(unload):
                try:
                    unload()
                except Exception:
                    logger.debug("BAND learning embedder unload failed", exc_info=True)

    def _open_account_page(
        self, account_id: str, url: str, *, background: bool = True
    ) -> Any:
        from playwright.sync_api import sync_playwright

        from nnos.transports.chrome_guard import acquire_global_chrome_lock

        accounts = self._accounts().load()
        account = next(
            (item for item in accounts if str(getattr(item, "id", "")) == account_id),
            None,
        )
        if account is None:
            raise RuntimeError(f"밴드 계정을 찾을 수 없습니다: {account_id}")
        session = self._accounts().session(account)
        guard = acquire_global_chrome_lock()
        guard.__enter__()
        playwright = None
        try:
            if not background:
                try:
                    connected = bool(session.status().get("connected"))
                except Exception:
                    connected = False
                if connected:
                    try:
                        session.close()
                    except Exception as exc:
                        logger.warning(
                            "BAND visible reopen close failed for %s: %s", account_id, exc
                        )
            state = session.open(background=background)
            if not state.get("connected"):
                raise RuntimeError(f"밴드 계정 연결 실패: {account_id}")
            self._active_pages = getattr(self, "_active_pages", {})
            self._active_sessions = getattr(self, "_active_sessions", {})
            self._active_session_guards = getattr(self, "_active_session_guards", {})
            playwright = sync_playwright().start()
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            from nnos.channels.band.shell_band.band_session import (
                acquire_band_page,
                suppress_band_tab_pruning,
            )

            prune_guard = suppress_band_tab_pruning()
            prune_guard.__enter__()
            try:
                from nnos.transports.chrome_guard import block_heavy_resources

                page = acquire_band_page(browser.contexts[0], url)
                block_heavy_resources(page)
                page.set_default_timeout(12_000)
                page.goto(url)
            except Exception:
                prune_guard.__exit__(None, None, None)
                raise
            self._active_pages[account_id] = page
            self._active_sessions[account_id] = (session, playwright, prune_guard)
            self._active_session_guards[account_id] = guard
            playwright = None
            return page
        except Exception:
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception as exc:
                    logger.warning("BAND learning Playwright cleanup failed: %s", exc)
            try:
                if hasattr(session, "_schedule_idle_close"):
                    session._schedule_idle_close()
            except Exception:
                pass
            guard.__exit__(None, None, None)
            raise

    def _enrich_posts_via_direct_url(
        self,
        page: Any,
        *,
        account_id: str,
        seen: dict[str, BandMarketPost],
        extra_urls: Sequence[str] = (),
        max_detail_lookups: int = 30,
    ) -> int:
        """Visit individual post_url pages when list-card comment toggles missed comments."""
        from dataclasses import replace

        from nnos.intelligence.band_market_parser import (
            clean_band_comment_text,
            extract_post_detail_photo_urls,
            is_non_product_band_image_url,
            parse_band_posts_html,
            parse_post_detail_comments,
        )
        from nnos.ledger.band_ledger_repo import is_band_notice
        from nnos.ledger.mobile_band_repo import extract_last_commenter_nickname

        cap = max(0, int(max_detail_lookups))
        if cap == 0:
            return 0

        targets: list[tuple[str, BandMarketPost | None]] = []
        queued_urls: set[str] = set()
        by_url: dict[str, BandMarketPost] = {
            str(p.post_url or "").split("#", 1)[0].rstrip("/"): p
            for p in seen.values()
            if str(p.post_url or "").strip()
        }

        for raw_u in extra_urls:
            norm_u = str(raw_u or "").split("#", 1)[0].rstrip("/")
            if not norm_u or norm_u in queued_urls:
                continue
            queued_urls.add(norm_u)
            targets.append((norm_u, by_url.get(norm_u)))

        for post in seen.values():
            norm_u = str(post.post_url or "").split("#", 1)[0].rstrip("/")
            if not norm_u or norm_u in queued_urls:
                continue
            valid_photos = [
                u for u in (post.photo_urls or ()) if not is_non_product_band_image_url(u)
            ]
            body_txt = str(getattr(post, "body_text", "") or "")
            first_line = body_txt.splitlines()[0].strip() if body_txt.strip() else ""
            needs_photo_enrich = not valid_photos and not is_band_notice(
                title=str(getattr(post, "title", "") or first_line),
                body_text=body_txt,
                list_price_krw=int(post.list_price_krw or 0),
                brand=str(getattr(post, "brand", "") or ""),
            )
            needs_comment_enrich = False
            if int(post.comment_count or 0) > 0:
                summary = str(post.comments_summary or "").strip()
                has_mention = "@" in summary
                has_nick = bool(extract_last_commenter_nickname(summary))
                if not summary or (not has_mention and not has_nick):
                    needs_comment_enrich = True
            if needs_comment_enrich or needs_photo_enrich:
                queued_urls.add(norm_u)
                targets.append((norm_u, post))

        if not targets:
            return 0

        enriched = 0
        for post_url, existing in targets[:cap]:
            try:
                page.goto(post_url, wait_until="domcontentloaded", timeout=15_000)
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    pass
                self._expand_single_post_comments(page)
                html = page.content()
            except Exception as exc:
                logger.debug("Direct Band post lookup failed for %s: %s", post_url, exc)
                continue

            if existing is None:
                parsed_list = parse_band_posts_html(
                    html, account_id=account_id, is_own_post=True, now=self._now()
                )
                if parsed_list:
                    existing = parsed_list[0]

            list_price = int(existing.list_price_krw) if existing is not None else 0
            posted_at = str(existing.posted_at) if existing is not None else ""
            count, comments, signal = parse_post_detail_comments(
                html,
                list_price_krw=list_price,
                posted_at=posted_at,
                now_kst=self._now(),
            )
            if existing is None:
                continue
            existing_valid_photos = tuple(
                u for u in (existing.photo_urls or ()) if not is_non_product_band_image_url(u)
            )
            detail_photos = extract_post_detail_photo_urls(html)
            best_photos = (
                detail_photos
                if len(detail_photos) > len(existing_valid_photos)
                else existing_valid_photos
            )
            photo_improved = len(best_photos) > len(existing_valid_photos)
            new_summary = clean_band_comment_text("\n".join(comments))[:1_000]
            if not new_summary and not existing.comments_summary and not photo_improved:
                continue
            updated = replace(
                existing,
                comment_count=max(int(existing.comment_count or 0), count),
                comments_summary=new_summary or existing.comments_summary,
                is_sold=1 if signal.is_sold else int(existing.is_sold),
                sold_price_krw=(
                    signal.sold_price_krw
                    if signal.sold_price_krw is not None
                    else existing.sold_price_krw
                ),
                photo_urls=best_photos if best_photos else existing.photo_urls,
            )
            seen[updated.post_uid] = updated
            enriched += 1
        return enriched

    @staticmethod
    def _expand_single_post_comments(page: Any) -> None:
        """Expand '이전 댓글 더보기' or collapsed comment sections on a single post page."""
        try:
            page.evaluate(
                """() => {
                    const labels = ['이전 댓글 더보기', '댓글 더보기', '더보기'];
                    const btns = Array.from(document.querySelectorAll('button, a'));
                    let clicks = 0;
                    for (const b of btns) {
                        const t = (b.innerText || '').trim();
                        if (labels.some((lbl) => t.includes(lbl))) {
                            b.click();
                            clicks += 1;
                            if (clicks >= 3) break;
                        }
                    }
                    return clicks;
                }"""
            )
            page.wait_for_timeout(400)
        except Exception:
            pass

    def _close_session(self, account_id: str) -> None:
        active = getattr(self, "_active_sessions", {}).pop(account_id, None)
        page = getattr(self, "_active_pages", {}).pop(account_id, None)
        guard = getattr(self, "_active_session_guards", {}).pop(account_id, None)
        try:
            if page is not None:
                from nnos.transports.chrome_guard import unblock_heavy_resources

                unblock_heavy_resources(page)
            if active is not None:
                prune_guard = None
                if len(active) == 3:
                    session_obj, playwright, prune_guard = active
                else:
                    session_obj, playwright = active
                try:
                    playwright.stop()
                except Exception as exc:
                    logger.warning("BAND learning Playwright close failed: %s", exc)
                if prune_guard is not None:
                    try:
                        prune_guard.__exit__(None, None, None)
                    except Exception:
                        pass
                try:
                    session_obj.close()
                except Exception as exc:
                    logger.warning("BAND learning on-demand Chrome close failed: %s", exc)
        finally:
            if guard is not None:
                guard.__exit__(None, None, None)

    @staticmethod
    def _expand_own_post_comments(page: Any) -> int:
        """Click read-only comment toggles so collapsed comment text is readable."""
        script = r"""
        () => {
          const cards = Array.from(document.querySelectorAll(
            'article.cContentsCard._postMainWrap, article, div.cCard'
          ));
          const clickedButtons = new Set();
          let clicked = 0;
          for (const card of cards) {
            const countNode = card.querySelector(
              'button.comment._commentCountBtn span.count, button.comment._commentCountBtn'
            );
            const match = countNode ? (countNode.textContent || '').match(/(\d+)/) : null;
            const count = match ? parseInt(match[1], 10) : 0;
            const collection = card.querySelector(
              '[data-viewname="DPostCommentMainView"] [data-viewname="DCommentListCollectionView"]'
            );
            const visible = collection
              ? collection.querySelectorAll('li, .commentItem, .comment_item, li.comment').length
              : 0;
            if (count <= 0 || visible > 0) continue;
            const toggle = card.querySelector(
              'button.commentToggle._commentToggleBtn, button.comment._commentCountBtn'
            );
            if (!toggle || clickedButtons.has(toggle)) continue;
            clickedButtons.add(toggle);
            toggle.click();
            clicked += 1;
          }
          return clicked;
        }
        """
        try:
            clicked = int(page.evaluate(script) or 0)
        except Exception as exc:
            logger.debug("BAND comment expansion skipped: %s", exc)
            return 0
        if clicked > 0:
            try:
                page.wait_for_timeout(350)
            except Exception:
                pass
        return clicked

    @staticmethod
    def _scroll(page: Any) -> None:
        try:
            page.evaluate(
                "() => { window.scrollTo(0, document.documentElement.scrollHeight); }"
            )
            page.wait_for_timeout(600)
        except Exception:
            return

    @staticmethod
    def _scroll_to_bottom_and_wait(
        page: Any,
        *,
        max_wait_polls: int = 6,
        poll_ms: int = 300,
    ) -> bool:
        """Jump to the true bottom of Band infinite scroll and wait for XHR growth."""
        measure_script = """
        () => {
          const docH = Math.max(
            document.documentElement ? document.documentElement.scrollHeight : 0,
            document.body ? document.body.scrollHeight : 0
          );
          const cards = document.querySelectorAll(
            'article.cContentsCard._postMainWrap, article, div.cCard'
          ).length;
          return [docH, cards];
        }
        """
        jump_script = """
        () => {
          const docH = Math.max(
            document.documentElement ? document.documentElement.scrollHeight : 0,
            document.body ? document.body.scrollHeight : 0
          );
          window.scrollTo(0, docH);
          const containers = document.querySelectorAll(
            'main, [data-viewname="DMyWritingPostListView"], .cPostList'
          );
          for (const el of containers) {
            if (el && el.scrollHeight > el.clientHeight) {
              el.scrollTop = el.scrollHeight;
            }
          }
        }
        """
        try:
            before = page.evaluate(measure_script)
            has_before = isinstance(before, (list, tuple)) and len(before) >= 2
            before_h = int(before[0]) if has_before else 0
            before_c = int(before[1]) if has_before else 0
            page.evaluate(jump_script)
            for _ in range(max(1, int(max_wait_polls))):
                page.wait_for_timeout(max(100, int(poll_ms)))
                after = page.evaluate(measure_script)
                has_after = isinstance(after, (list, tuple)) and len(after) >= 2
                after_h = int(after[0]) if has_after else 0
                after_c = int(after[1]) if has_after else 0
                if after_h > before_h or after_c > before_c:
                    return True
            return False
        except Exception:
            return False


__all__ = [
    "BandHistoryCollector",
    "BandLearnedPricer",
    "BandPriceRecommendation",
    "BandSaleSignal",
    "DEFAULT_THUMB_ROOT",
    "brands_match",
    "clean_band_comment_text",
    "detect_brand",
    "detect_category",
    "detect_gender",
    "detect_size",
    "diagnose_unsold_posts",
    "BAND_AUCTION_CLOSE_HOUR_KST",
    "evaluate_band_sale_signal",
    "is_band_post_before_auction_close",
    "normalize_size",
    "parse_band_posts_html",
    "parse_posted_at",
    "parse_price_krw",
]
