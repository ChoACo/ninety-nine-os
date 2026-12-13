"""Regression tests for PR-33.7 (Band infinite scroll full 30-day collection)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from nnos.channels.band.shell_band.band_sold_scanner import BandSoldScanner
from nnos.domain.entities import KST
from nnos.intelligence.band_market_learner import BandHistoryCollector
from nnos.ledger.connection import LedgerDatabase


def _make_card_html(post_id: int, date_label: str) -> str:
    return (
        f'<article class="cContentsCard _postMainWrap">'
        f'<a href="https://band.us/band/72376285/post/{post_id}">게시글</a>'
        f'<time class="time">{date_label}</time>'
        f'<div class="txtBody">[L] 나이키 맨투맨 #{post_id}\n5,000원</div>'
        f'<button class="comment _commentCountBtn"><span class="count">0</span></button>'
        f"</article>"
    )


class _FakeInfiniteScrollPage:
    """Simulates Naver Band /my/post infinite scroll loading 15 cards per bottom-scroll."""

    def __init__(self, all_cards: list[str], *, batch_size: int = 15) -> None:
        self._all_cards = all_cards
        self._batch_size = batch_size
        self._loaded = min(batch_size, len(all_cards))
        self.scroll_calls = 0

    def content(self) -> str:
        return "<html><body>" + "".join(self._all_cards[: self._loaded]) + "</body></html>"

    def evaluate(self, script: str) -> Any:
        if "scrollTo" in script:
            self.scroll_calls += 1
            self._loaded = min(len(self._all_cards), self._loaded + self._batch_size)
            return None
        if "return [docH, cards]" in script:
            return [self._loaded * 500, self._loaded]
        if "scrollHeight" in script:
            return self._loaded * 500
        return 0

    def wait_for_timeout(self, _ms: int) -> None:
        return None


def test_collect_own_posts_scrolls_past_130_and_reaches_nov_27_then_stops_at_30d_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = LedgerDatabase(tmp_path / "band_scroll.sqlite3")
    db.migrate()

    fixed_now = datetime(2026, 12, 13, 21, 0, tzinfo=KST)
    cards: list[str] = []
    # 180 recent posts spanning 2026-12-13 down to 2026-11-27 (16 days back)
    for i in range(180):
        day_offset = i // 11
        dt = fixed_now - timedelta(days=day_offset)
        cards.append(_make_card_html(10000 - i, dt.strftime("%Y년 %m월 %d일")))
    # 30 older posts beyond 30-day cutoff (2026-10-20)
    for j in range(30):
        cards.append(_make_card_html(5000 - j, "2026년 10월 20일"))

    fake_page = _FakeInfiniteScrollPage(cards, batch_size=15)

    collector = BandHistoryCollector(db, clock=lambda: fixed_now)
    monkeypatch.setattr(collector, "_open_account_page", lambda *a, **kw: fake_page)
    monkeypatch.setattr(collector, "_close_session", lambda *a, **kw: None)
    monkeypatch.setattr(collector, "_expand_own_post_comments", lambda *a, **kw: 0)
    monkeypatch.setattr(BandSoldScanner, "_open_my_posts_page", classmethod(lambda cls, p: True))

    progress_messages: list[str] = []
    posts = collector.collect_own_posts(
        accounts=("default",),
        days=30,
        progress_callback=lambda cur, tot, msg: progress_messages.append(msg),
    )

    assert len(posts) == 180
    dates = {str(p.posted_at)[:10] for p in posts}
    assert "2026-12-10" in dates
    assert "2026-11-27" in dates
    assert "2026-10-20" not in dates
    assert any("건 수집" in msg for msg in progress_messages)
    db.close()


def test_band_sold_scanner_collects_beyond_120_until_true_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nnos.channels.band.shell_band.band_sold_scanner import MyPostCard

    cards = [f"card-{i}" for i in range(160)]
    fake_page = _FakeInfiniteScrollPage(cards, batch_size=20)

    def _fake_parse(html: str, *, target_band_id: str | None = None) -> list[MyPostCard]:
        out: list[MyPostCard] = []
        for idx in range(fake_page._loaded):
            out.append(
                MyPostCard(
                    post_url=f"https://band.us/band/72376285/post/{20000 - idx}",
                    author="나인티나인",
                    body_text=f"상품 #{idx}",
                    comment_count=0,
                    band_id="72376285",
                )
            )
        return out

    monkeypatch.setattr(BandSoldScanner, "parse_my_posts_html", staticmethod(_fake_parse))
    collected, truncated = BandSoldScanner._collect_my_posts(
        fake_page, max_posts=1_000, target_band_id="72376285"
    )
    assert len(collected) == 160
    assert truncated is False


def test_pr_33_8_band_tab_has_dedicated_live_progress_gauge_when_detached(
    tmp_path: Path,
) -> None:
    from PyQt6.QtWidgets import QApplication

    from nnos.hud.views.inventory_matrix_view import InventoryMatrixView

    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    db = LedgerDatabase(tmp_path / "band_progress.sqlite3")
    db.migrate()

    view = InventoryMatrixView(db, defer_initial_load=True)
    detached_band_tab = view.take_band_session_tab()
    assert detached_band_tab is view.band_session_tab
    assert view.band_progress_container.isHidden()

    view._set_progress_active(True, "밴드 원장 최신화 중…")
    assert not view.band_progress_container.isHidden()
    assert view.band_progress.maximum() == 0  # indeterminate pulse
    assert "밴드 원장 최신화" in view.band_progress_label.text()

    view._show_progress(1, 2, "default 내 게시글 스캔 중… (145건 수집)")
    assert view.band_progress.maximum() == 0
    assert "145건 수집" in view.band_progress_label.text()
    assert "(1/2)" in view.band_progress_label.text()

    view._show_progress(2, 2, "slot2 내 게시글 스캔 완료")
    assert view.band_progress.maximum() == 2
    assert view.band_progress.value() == 2

    view._set_progress_active(False)
    assert view.band_progress_container.isHidden()
    assert view.band_progress_label.text() == ""

    detached_band_tab.close()
    view.close()
    db.close()
