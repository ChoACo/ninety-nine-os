"""PR-194: Fix Band 30-day full scan 'Page.content: Target page, context or browser has been closed'."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from nnos.channels.band.shell_band.band_session import (
    DEFAULT_BAND_URL,
    BandSession,
    is_band_tab_pruning_suppressed,
    suppress_band_tab_pruning,
)
from nnos.intelligence.band_market_learner import BandHistoryCollector

KST = timezone(timedelta(hours=9))


def test_band_session_status_never_prunes_tabs_and_my_post_is_protected(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "DevToolsActivePort").write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")

    closed_urls: list[str] = []

    class _FakeOpener:
        def open(self, url: str, timeout: int = 1):
            closed_urls.append(url)
            return MagicMock()

    session = BandSession(profile)
    session._opener = _FakeOpener()  # type: ignore[assignment]
    pages = [
        {"type": "page", "id": "t1", "url": DEFAULT_BAND_URL},
        {"type": "page", "id": "t2", "url": "https://www.band.us/my/post"},
        {"type": "page", "id": "t3", "url": "https://www.band.us/band/72376285/post/999"},
    ]

    def fake_read(port: int, path: str):
        if path == "/json/version":
            return {
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/abc",
                "User-Agent": "Chrome/130",
            }
        return pages

    session._read = fake_read  # type: ignore[method-assign]
    st = session.status()
    assert st["connected"] is True
    assert closed_urls == []

    # Even when _prune_extra_http_tabs is invoked explicitly, /my/post must never be closed
    session._prune_extra_http_tabs(9222, pages)
    assert all("t2" not in u for u in closed_urls)
    assert any("t3" in u for u in closed_urls)


def test_band_history_collector_close_session_keeps_chrome_alive() -> None:
    collector = BandHistoryCollector(repo=MagicMock())
    fake_session = MagicMock()
    fake_playwright = MagicMock()
    guard = suppress_band_tab_pruning()
    guard.__enter__()
    assert is_band_tab_pruning_suppressed() is True

    collector._active_sessions = {"default": (fake_session, fake_playwright, guard)}
    collector._active_pages = {"default": MagicMock()}

    collector._close_session("default")
    fake_playwright.stop.assert_called_once()
    fake_session.close.assert_not_called()
    assert is_band_tab_pruning_suppressed() is False


def test_collect_own_posts_keeps_collected_posts_on_mid_scroll_target_closed() -> None:
    now = datetime(2026, 12, 16, 9, 0, tzinfo=KST)
    html_sample = """
    <article class="cContentsCard _postMainWrap">
      <a href="/band/72376285/post/12345">게시글</a>
      <time>2026년 12월 15일</time>
      <div class="txtBody">폴로 랄프로렌 셔츠 15,000원</div>
    </article>
    """
    calls = {"n": 0}

    class _FlakyPage:
        url = "https://www.band.us/my/post"

        def content(self) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                return html_sample
            raise RuntimeError("Page.content: Target page, context or browser has been closed")

        def evaluate(self, _script: str):
            return 0

        def wait_for_timeout(self, _ms: int) -> None:
            pass

    repo = SimpleNamespace(
        record_posts=lambda posts, **kw: None,
        record_run=lambda **kw: None,
        save_posts=lambda posts: len(posts),
    )
    collector = BandHistoryCollector(repo=repo, now_fn=lambda: now)
    collector._open_account_page = lambda *a, **kw: _FlakyPage()  # type: ignore[method-assign]
    collector._close_session = lambda _acc: None  # type: ignore[method-assign]
    collector._scroll_to_bottom_and_wait = lambda _p, **kw: True  # type: ignore[method-assign]
    collector._finalize = lambda posts, **kw: posts  # type: ignore[method-assign]

    from nnos.channels.band.shell_band import band_sold_scanner

    orig_open = band_sold_scanner.BandSoldScanner._open_my_posts_page
    band_sold_scanner.BandSoldScanner._open_my_posts_page = staticmethod(lambda _p: True)  # type: ignore[assignment]
    try:
        posts = collector.collect_own_posts(accounts=("default",), days=30, max_posts=50)
    finally:
        band_sold_scanner.BandSoldScanner._open_my_posts_page = orig_open  # type: ignore[assignment]

    assert len(posts) >= 1
