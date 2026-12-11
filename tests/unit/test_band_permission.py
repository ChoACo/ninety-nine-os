"""PR-27.3: BAND permission modal visibility must follow its Confirm button."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from nnos.channels.band.shell_band import band_permission


class _FakeLocator:
    def __init__(self, page: _FakePage, role: str, *, count: int = 1) -> None:
        self.page = page
        self.role = role
        self._count = count

    @property
    def first(self) -> _FakeLocator:
        return self

    @property
    def last(self) -> _FakeLocator:
        return self

    def nth(self, _index: int) -> _FakeLocator:
        return self

    def count(self) -> int:
        return self._count

    def filter(self, **kwargs: Any) -> _FakeLocator:
        regex = kwargs.get("has_text")
        if self.role == "button-group" and regex is not None:
            pattern = getattr(regex, "pattern", str(regex))
            if band_permission._CONFIRM_LABEL in pattern:
                return self.page.confirm
            if band_permission._CANCEL_LABEL in pattern:
                return self.page.cancel
        return self

    def locator(self, selector: str) -> _FakeLocator:
        if self.role == "comment-label":
            return self.page.row
        if self.role == "row":
            return self.page.change
        if self.role == "dialog" and selector == "button, a, [role='button']":
            return self.page.button_group
        return _FakeLocator(self.page, "empty", count=0)

    def get_by_text(self, text: str, exact: bool = False) -> _FakeLocator:
        if self.role == "dialog" and text == self.page.target_label:
            return self.page.option_text
        return _FakeLocator(self.page, "empty", count=0)

    def get_by_role(
        self, role: str, name: str | None = None, exact: bool = True
    ) -> _FakeLocator:
        del exact
        if self.role != "dialog":
            return _FakeLocator(self.page, "empty", count=0)
        if role == "dialog":
            return self.page.dialog
        if role == "radio" and name == self.page.target_label:
            return self.page.option
        return _FakeLocator(self.page, "empty", count=0)

    def get_by_label(self, text: str, exact: bool = True) -> _FakeLocator:
        return self.get_by_text(text, exact=exact)

    def wait_for(self, state: str, timeout: int | None = None) -> None:
        if self.role == "dialog":
            # The real Band outer wrapper is hidden while the inner popup is
            # visible, so production code must never wait on it.
            raise AssertionError("outer dialog wrapper must not be waited on")
        self.page.waits.append((self.role, state, timeout))
        if self.role == "confirm" and state == "visible" and not self.page.opened:
            raise AssertionError("Confirm button is not visible before the modal opens")
        if self.role == "confirm" and state == "hidden" and not self.page.closed:
            raise AssertionError("Confirm button must be closed before waiting for hidden")

    def click(self, timeout: int | None = None, force: bool = False) -> None:
        del timeout, force
        if self.role in {"option-text", "option"}:
            self.page.selected = True
        elif self.role == "change":
            self.page.opened = True
        elif self.role == "confirm":
            self.page.closed = True
            self.page.row_text = self.page.target_label
        elif self.role == "cancel":
            self.page.closed = True

    def check(self, force: bool = False, timeout: int | None = None) -> None:
        del force, timeout
        if self.role == "option":
            self.page.selected = True

    def is_checked(self) -> bool:
        return self.page.selected

    def is_enabled(self) -> bool:
        return self.page.selected

    def inner_text(self) -> str:
        return self.page.row_text

    def scroll_into_view_if_needed(self) -> None:
        return None


class _FakePage:
    def __init__(self, target_label: str) -> None:
        self.target_label = target_label
        self.opened = False
        self.closed = False
        self.selected = False
        self.row_text = band_permission.LEADER_ONLY_PERMISSION
        self.waits: list[tuple[str, str, int | None]] = []
        self.confirm = _FakeLocator(self, "confirm")
        self.cancel = _FakeLocator(self, "cancel")
        self.button_group = _FakeLocator(self, "button-group")
        self.dialog = _FakeLocator(self, "dialog")
        self.label = _FakeLocator(self, "comment-label")
        self.row = _FakeLocator(self, "row")
        self.change = _FakeLocator(self, "change")
        self.option = _FakeLocator(self, "option")
        self.option_text = _FakeLocator(self, "option-text")

    def set_default_timeout(self, _timeout: int) -> None:
        return None

    def goto(self, _url: str, *, wait_until: str) -> None:
        del wait_until

    def wait_for_timeout(self, _milliseconds: int) -> None:
        return None

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "button, a, [role='button']":
            return self.button_group
        return _FakeLocator(self, "empty", count=0)

    def get_by_text(self, text: str, exact: bool = False) -> _FakeLocator:
        del exact
        if text == band_permission._COMMENT_LABEL:
            return self.label
        return _FakeLocator(self, "empty", count=0)

    def get_by_role(self, role: str, name: str | None = None) -> _FakeLocator:
        if role == "dialog":
            return self.dialog
        if role == "radio" and name == self.target_label:
            return self.option
        return _FakeLocator(self, "empty", count=0)


class _FakeSession:
    def __init__(self) -> None:
        self.background = False

    def open(self, *, background: bool) -> dict[str, Any]:
        self.background = background
        return {"connected": True, "endpoint": "http://127.0.0.1:9222"}


class _FakePlaywright:
    def __enter__(self) -> _FakePlaywright:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    @property
    def chromium(self) -> SimpleNamespace:
        return SimpleNamespace(
            connect_over_cdp=lambda _endpoint: SimpleNamespace(
                contexts=[SimpleNamespace()]
            )
        )


def _run_permission_change(
    monkeypatch: pytest.MonkeyPatch,
    page: _FakePage,
    target_label: str,
) -> dict[str, Any]:
    monkeypatch.setattr(
        band_permission, "acquire_band_page", lambda _context, _url: page
    )
    monkeypatch.setattr(
        "playwright.sync_api.sync_playwright", lambda: _FakePlaywright()
    )
    return band_permission.set_band_comment_permission(
        _FakeSession(), target_label
    )


def test_band_permission_hidden_dialog_wrapper_still_changes_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = band_permission.ALL_MEMBERS_PERMISSION
    page = _FakePage(target)

    result = _run_permission_change(monkeypatch, page, target)

    assert result == {"changed": True, "already_set": False, "permission": target}
    assert page.selected is True
    assert page.closed is True
    assert page.row_text == target
    assert ("confirm", "hidden", 10_000) in page.waits


def test_band_permission_cancel_closes_by_waiting_for_confirm_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = band_permission.ALL_MEMBERS_PERMISSION
    page = _FakePage(target)
    monkeypatch.setattr(
        band_permission, "_wait_for_confirm_enabled", lambda _page, _confirm: False
    )

    result = _run_permission_change(monkeypatch, page, target)

    assert result == {"changed": False, "already_set": True, "permission": target}
    assert page.closed is True
    assert page.row_text == band_permission.LEADER_ONLY_PERMISSION
    assert ("confirm", "hidden", 10_000) in page.waits
