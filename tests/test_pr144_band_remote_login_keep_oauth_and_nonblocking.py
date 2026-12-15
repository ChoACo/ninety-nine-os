"""PR-144 tests: Band remote login keep-logged-in, OAuth popup/consent, and non-blocking poll."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.band_remote_login import BandRemoteLoginManager, _select_active_page

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_select_active_page_prefers_band_feed_then_naver_popup_then_auth() -> None:
    class _Page:
        def __init__(self, url: str) -> None:
            self.url = url

    class _Ctx:
        def __init__(self, pages: list[_Page]) -> None:
            self.pages = pages

    p_auth = _Page("https://auth.band.us/login_page?next_url=https%3A%2F%2Fband.us%2Ffeed")
    p_naver = _Page("https://nid.naver.com/nidlogin.login?mode=qrcode")
    p_feed = _Page("https://band.us/feed")

    assert _select_active_page(_Ctx([p_auth, p_naver])) is p_naver
    assert _select_active_page(_Ctx([p_auth, p_naver, p_feed])) is p_feed
    assert _select_active_page(_Ctx([p_auth])) is p_auth


def test_ensure_keep_logged_in_clicks_unchecked_naver_keep_label() -> None:
    clicked: list[str] = []

    class _FakeLoc:
        def __init__(self, sel: str) -> None:
            self.sel = sel
            self.first = self

        def count(self) -> int:
            return 1 if self.sel in {"input#keep", "label[for='keep']"} else 0

        def is_checked(self) -> bool:
            return False

        def is_visible(self, timeout: int = 250) -> bool:
            return self.sel == "label[for='keep']"

        def click(self, timeout: int = 1000) -> None:
            clicked.append(self.sel)

    class _FakePage:
        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(sel)

    assert BandRemoteLoginManager._ensure_keep_logged_in(_FakePage()) is True
    assert clicked == ["label[for='keep']"]


def test_try_click_naver_on_band_auth_checks_keep_and_switches_to_popup() -> None:
    clicked: list[str] = []

    class _PopupPage:
        url = "https://nid.naver.com/oauth2.0/authorize?client_id=band"

    class _FakeCtx:
        def __init__(self) -> None:
            self.pages: list[object] = []

    ctx = _FakeCtx()

    class _FakeLoc:
        def __init__(self, sel: str) -> None:
            self.sel = sel
            self.first = self

        def count(self) -> int:
            if self.sel in {
                "label:has-text('로그인 상태 유지')",
                "button:has-text('네이버로 로그인')",
            }:
                return 1
            return 0

        def is_visible(self, timeout: int = 300) -> bool:
            return self.count() > 0

        def click(self, timeout: int = 1500) -> None:
            clicked.append(self.sel)
            if self.sel == "button:has-text('네이버로 로그인')":
                ctx.pages.append(_PopupPage())

    class _BandAuthPage:
        url = "https://auth.band.us/login_page?next_url=https%3A%2F%2Fband.us%2Ffeed"
        context = ctx

        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(sel)

        def evaluate(self, _js: str) -> bool:
            return False

        def wait_for_timeout(self, _ms: int) -> None:
            return None

    auth_page = _BandAuthPage()
    ctx.pages.append(auth_page)

    ok, next_page = BandRemoteLoginManager._try_click_naver_on_band_auth(auth_page)
    assert ok is True
    assert isinstance(next_page, _PopupPage)
    assert clicked == [
        "label:has-text('로그인 상태 유지')",
        "button:has-text('네이버로 로그인')",
    ]


def test_poll_status_returns_busy_immediately_when_lock_is_held() -> None:
    mgr = BandRemoteLoginManager()
    assert mgr._lock.acquire(blocking=False) is True
    try:
        res = mgr.poll_status(Path("."), "slot2")
        assert res["ok"] is True
        assert res["busy"] is True
        assert res["logged_in"] is False
    finally:
        mgr._lock.release()


def test_admin_remote_login_has_action_busy_guard_and_sw_cache_bumped() -> None:
    app_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert "let actionBusy = false;" in app_js
    assert "if (res && res.busy) return;" in app_js
    assert "v4-o" in sw_js
