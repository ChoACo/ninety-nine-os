"""PR-139 end-to-end tests for BandRemoteLoginManager using real BandAccount dataclass."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nnos.channels.band.shell_band.band_accounts import BandAccount, BandAccounts
from nnos.hub.band_remote_login import BandRemoteLoginManager, _account_label


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> _FakeLocator:
        return self

    def nth(self, _idx: int) -> _FakeLocator:
        return self

    def count(self) -> int:
        if self._selector == "a.uBtn.-naver" and "auth.band.us" in self._page.url:
            return 1
        if self._selector == "#qrcode" and "nid.naver.com" in self._page.url:
            return 1
        if self._selector == "#qrcode_number" and self._page.qr_active:
            return 1
        if self._selector == "input#disposable" and "nid.naver.com" in self._page.url:
            return 1
        if self._selector == "button#log\\.otn" and "nid.naver.com" in self._page.url:
            return 1
        return 0

    def is_visible(self, timeout: int = 0) -> bool:
        return self.count() > 0

    def click(self, timeout: int = 0) -> None:
        if self._selector == "a.uBtn.-naver":
            self._page.url = "https://nid.naver.com/oauth2.0/authorize?client_id=band"
        elif self._selector == "#qrcode":
            self._page.qr_active = True
        elif self._selector == "button#log\\.otn":
            self._page.url = "https://band.us/feed"

    def fill(self, value: str) -> None:
        self._page.last_filled = value

    def inner_text(self, timeout: int = 0) -> str:
        if self._selector == "#qrcode_number" and self._page.qr_active:
            return "47"
        return ""


class _FakePage:
    def __init__(self, initial_url: str = "https://auth.band.us/login_page") -> None:
        self.url = initial_url
        self.qr_active = False
        self.last_filled = ""

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 15_000) -> None:
        if url == "https://band.us/feed" and not self.qr_active and "auth.band.us" in self.url:
            self.url = "https://auth.band.us/login_page"
        else:
            self.url = url

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def screenshot(self, type: str = "jpeg", quality: int = 72, full_page: bool = False) -> bytes:
        return b"\xff\xd8\xff\xe0FAKEJPEG"


def test_real_band_account_label_and_e2e_qr_and_otp_flow(tmp_path: Path) -> None:
    band_root = tmp_path / "band"
    mgr_accounts = BandAccounts(band_root)
    accounts = mgr_accounts.load()
    slot2 = next(a for a in accounts if a.id == "slot2")
    assert isinstance(slot2, BandAccount)
    assert not hasattr(slot2, "label")
    assert _account_label(slot2) == "계정 2"

    page = _FakePage()
    rl = BandRemoteLoginManager()

    def _fake_with_cdp(_root: Path, _acct_id: str, fn: Any) -> dict[str, Any]:
        result = fn(slot2, page)
        if isinstance(result, dict) and result.get("logged_in"):
            rl._mark_account_logged_in(band_root, slot2.id)
        return result

    rl._with_cdp_page = _fake_with_cdp  # type: ignore[method-assign]

    # 1. Start QR login -> Band auth clicks Naver OAuth -> selects QR tab -> extracts 2-digit '47'
    res_start = rl.start_login(band_root, "slot2", mode="qr")
    assert res_start["ok"] is True
    assert res_start["account_id"] == "slot2"
    assert res_start["label"] == "계정 2"
    assert res_start["logged_in"] is False
    assert res_start["qr_number"] == "47"
    assert res_start["screenshot_data_url"].startswith("data:image/jpeg;base64,")

    # 2. Simulate phone QR confirmation completing -> redirects to band.us/feed
    page.url = "https://band.us/feed"
    res_poll = rl.poll_status(band_root, "slot2")
    assert res_poll["ok"] is True
    assert res_poll["logged_in"] is True
    assert res_poll["label"] == "계정 2"

    # 3. Verify accounts.json was persisted with logged_in=True
    saved = json.loads((band_root / "accounts.json").read_text(encoding="utf-8"))
    saved_slot2 = next(item for item in saved if item["id"] == "slot2")
    assert saved_slot2["logged_in"] is True
    assert saved_slot2["checked_at"]

    # 4. Also verify OTP submit path never touches missing account.label
    page.url = "https://nid.naver.com/nidlogin.login?mode=number"
    res_otp = rl.submit_otp(band_root, "slot2", "1234-5678")
    assert res_otp["ok"] is True
    assert res_otp["logged_in"] is True
    assert res_otp["label"] == "계정 2"
    assert page.last_filled == "12345678"
