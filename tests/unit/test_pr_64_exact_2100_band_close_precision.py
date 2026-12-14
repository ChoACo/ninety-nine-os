"""PR-64 regressions: exact 21:00:00.000 Band close, pinned permission tab, and 20:58 lockout."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path

from nnos.channels.band.shell_band.band_permission import (
    MEMBER_PERMISSION_URL,
    _wait_until_exact_kst,
)
from nnos.channels.band.shell_band.band_session import (
    DEFAULT_BAND_URL,
    BandSession,
    acquire_band_page,
    is_band_permission_page_url,
)
from nnos.domain.entities import KST


class _FakePage:
    def __init__(self, url: str) -> None:
        self.url = url
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, pages: list[_FakePage]) -> None:
        self.pages = list(pages)

    def new_page(self) -> _FakePage:
        page = _FakePage("about:blank")
        self.pages.append(page)
        return page


def test_pinned_permission_tab_is_strictly_isolated_from_general_band_tasks() -> None:
    """General Band tasks must never reuse or close the pinned /setting/member-permission tab."""
    assert is_band_permission_page_url(MEMBER_PERMISSION_URL) is True
    assert is_band_permission_page_url(DEFAULT_BAND_URL) is False

    perm_page = _FakePage(MEMBER_PERMISSION_URL)
    post_page = _FakePage(DEFAULT_BAND_URL)
    dup_page = _FakePage("https://www.band.us/band/72376285/post/999")
    ctx = _FakeContext([perm_page, post_page, dup_page])

    # General Band task acquires post_page, closes dup_page, and NEVER touches perm_page.
    acquired_general = acquire_band_page(ctx, DEFAULT_BAND_URL)
    assert acquired_general is post_page
    assert dup_page.closed is True
    assert perm_page.closed is False

    # Permission task acquires ONLY perm_page and never closes post_page.
    acquired_perm = acquire_band_page(ctx, MEMBER_PERMISSION_URL)
    assert acquired_perm is perm_page
    assert post_page.closed is False

    # If only a permission tab exists, a general task spawns a fresh tab instead of stealing it.
    ctx_perm_only = _FakeContext([_FakePage(MEMBER_PERMISSION_URL)])
    spawned = acquire_band_page(ctx_perm_only, DEFAULT_BAND_URL)
    assert spawned is not ctx_perm_only.pages[0]
    assert ctx_perm_only.pages[0].closed is False


def test_prune_extra_http_tabs_never_closes_permission_tab(tmp_path: Path) -> None:
    """BandSession._prune_extra_http_tabs must preserve the pinned permission tab."""
    session = BandSession(root=tmp_path / "band" / "default")
    closed_urls: list[str] = []

    class _FakeResp:
        def close(self) -> None:
            return None

    class _FakeOpener:
        def open(self, url: str, timeout: int = 1) -> _FakeResp:
            closed_urls.append(url)
            return _FakeResp()

    session._opener = _FakeOpener()  # type: ignore[assignment]
    pages = [
        {"type": "page", "id": "perm-1", "url": MEMBER_PERMISSION_URL},
        {"type": "page", "id": "post-1", "url": DEFAULT_BAND_URL},
        {"type": "page", "id": "post-2", "url": "https://www.band.us/band/72376285/post/123"},
    ]
    session._prune_extra_http_tabs(9222, pages)
    assert any("post-2" in u for u in closed_urls)
    assert not any("perm-1" in u for u in closed_urls)


def test_wait_until_exact_kst_fires_at_target_without_early_return() -> None:
    """High-precision countdown must not fire before target timestamp."""
    target = datetime.now(KST) + timedelta(milliseconds=60)
    progress_msgs: list[str] = []
    before = time.monotonic()
    _wait_until_exact_kst(
        target,
        clock_offset_sec=0.0,
        progress_callback=lambda _d, _t, msg: progress_msgs.append(msg),
    )
    elapsed_ms = (time.monotonic() - before) * 1000.0
    assert elapsed_ms >= 50.0
    assert elapsed_ms < 500.0


def test_app_schedule_plan_lockout_and_warm_band_signature() -> None:
    """Verify 20:57:30 pre-arm, 20:58 lockout, 2s timer, and BandSession(root=...) wiring."""
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    cashflow_src = (
        Path("src/nnos/services/cashflow_service.py").read_text(encoding="utf-8")
        + "\n"
        + Path("src/nnos/services/band_ledger_service.py").read_text(encoding="utf-8")
    )

    # 1) Pre-arm at 20:57:30, lockout at 20:58:00, 2-second timer, Bunjang-independent
    assert "DAMINE_PREARM_CLOSE_TIME = time(20, 57, 30)" in app_src
    assert "DAMINE_LOCKOUT_CLOSE_TIME = time(20, 58, 0)" in app_src
    assert "def damine_band_comment_plan(" in app_src
    assert "def damine_band_lockout_reason(" in app_src
    assert "self._damine_comment_timer.setInterval(2_000)" in app_src
    assert "execute_at_kst=execute_at_kst" in app_src
    assert 'last_planned_for_date=now.date().isoformat() if succeeded else ""' in app_src

    # 2) CashflowServiceMixin fixes BandSession(root=...) and enforces lockout guard
    assert "session = BandSession(root=session_root)" in cashflow_src
    assert "def _assert_not_in_damine_band_lockout(" in cashflow_src
    assert "self._assert_not_in_damine_band_lockout()" in cashflow_src
