from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nnos.channels.band.bid_parser import RawBandComment
from nnos.channels.band.shell_band.band_winner_mention import (
    WinnerMentionTarget,
    assert_damine_leader_scope,
    format_bid_amount_token,
    format_winner_mention_comment,
    parse_damine_auction_bid_krw,
    post_winner_mention_comment,
    resolve_live_damine_winner,
)


def test_format_bid_amount_token_and_comment_compact() -> None:
    assert format_bid_amount_token(12_000) == "12"
    assert format_bid_amount_token(5_000) == "5"
    assert format_bid_amount_token(8_000) == "8"
    assert format_bid_amount_token(12_500) == "12.5"
    assert format_bid_amount_token(8) == "8"
    assert format_winner_mention_comment("정수철", 8_000) == "@정수철 8"
    assert format_winner_mention_comment("@buyer", 12_000) == "@buyer 12"
    assert "원" not in format_winner_mention_comment("정수철", 8_000)


def test_parse_damine_auction_bid_krw_handles_thousand_shorthand_and_noise() -> None:
    assert parse_damine_auction_bid_krw("8") == 8_000
    assert parse_damine_auction_bid_krw("12") == 12_000
    assert parse_damine_auction_bid_krw("5요") == 5_000
    assert parse_damine_auction_bid_krw("12.5") == 12_500
    assert parse_damine_auction_bid_krw("1만2천") == 12_000
    assert parse_damine_auction_bid_krw("취소합니다") is None
    assert parse_damine_auction_bid_krw("총장 70cm 100호인가요?") is None


def test_resolve_live_damine_winner_picks_highest_and_detects_already_posted() -> None:
    comments = [
        RawBandComment(author="유저A", body="5", sequence=0),
        RawBandComment(author="정수철", body="8", sequence=1),
        RawBandComment(author="유저B", body="10", sequence=2),
        RawBandComment(author="유저B", body="죄송 취소할게요", sequence=3),
        RawBandComment(author="유저C", body="8", sequence=4),  # tie -> 정수철 wins
    ]
    res = resolve_live_damine_winner(comments)
    assert res["has_winner"] is True
    assert res["buyer_nickname"] == "정수철"
    assert res["winning_price_krw"] == 8_000
    assert res["amount_token"] == "8"
    assert res["already_posted"] is False

    with_leader = [
        *comments,
        RawBandComment(author="다미네_배송~금요일만", body="@정수철 8", sequence=5),
    ]
    res2 = resolve_live_damine_winner(with_leader)
    assert res2["already_posted"] is True


def test_resolve_live_damine_winner_skips_when_no_bids() -> None:
    comments = [
        RawBandComment(author="유저A", body="실측 문의드려요", sequence=0),
        RawBandComment(author="다미네_업로드_전용(문의X)", body="Test", sequence=1),
    ]
    res = resolve_live_damine_winner(comments)
    assert res["has_winner"] is False


class _FakeLocator:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int) -> Any:
        return self._items[idx]

    @property
    def first(self) -> Any:
        return self._items[0]


class _FakeButton:
    def __init__(self, label: str, clicks: list[str]) -> None:
        self._label = label
        self._clicks = clicks

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def inner_text(self) -> str:
        return self._label

    def click(self) -> None:
        self._clicks.append(self._label)


class _FakeEditor:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        pass

    def press(self, key: str) -> None:
        if key == "Backspace":
            self._state["text"] = ""

    def fill(self, text: str) -> None:
        self._state["text"] = text

    def type(self, text: str, delay: int = 0) -> None:
        _ = delay
        self._state["text"] = self._state.get("text", "") + text

    def input_value(self) -> str:
        return str(self._state.get("text", ""))

    def locator(self, selector: str) -> _FakeLocator:
        _ = selector
        return _FakeLocator([])


class _FakePage:
    def __init__(self, *, has_mention_popup: bool) -> None:
        self.state: dict[str, Any] = {"text": ""}
        self.clicks: list[str] = []
        self._has_mention_popup = has_mention_popup
        self._editor = _FakeEditor(self.state)

    def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.state["url"] = url
        _ = wait_until

    def wait_for_timeout(self, ms: int) -> None:
        _ = ms

    def evaluate(self, script: str) -> list[Any]:
        _ = script
        return []

    def locator(self, selector: str) -> _FakeLocator:
        if "textarea" in selector or "contenteditable" in selector:
            return _FakeLocator([self._editor])
        if "[role='option']" in selector and self._has_mention_popup:
            def _click_option() -> None:
                self.clicks.append("mention:정수철")
                self.state["text"] = "@정수철 "

            opt = _FakeButton("정수철", self.clicks)
            opt.click = _click_option  # type: ignore[method-assign]
            return _FakeLocator([opt])
        return _FakeLocator([])

    def get_by_text(self, label: str, exact: bool = True) -> _FakeLocator:
        _ = (label, exact)
        return _FakeLocator([])

    def get_by_role(self, role: str, name: str = "", exact: bool = True) -> _FakeLocator:
        _ = exact
        if role == "button" and name == "보내기":
            return _FakeLocator([_FakeButton("보내기", self.clicks)])
        return _FakeLocator([])


def test_post_winner_mention_requires_real_mention_tag() -> None:
    target = WinnerMentionTarget(
        "123",
        "https://www.band.us/band/999/post/123",
        "Test",
        "정수철",
        8_000,
    )
    page_fail = _FakePage(has_mention_popup=False)
    res_fail = post_winner_mention_comment(page_fail, target, require_mention_tag=True)
    assert res_fail.status == "FAILED"
    assert res_fail.mention_selected is False
    assert "보내기" not in page_fail.clicks

    page_ok = _FakePage(has_mention_popup=True)
    res_ok = post_winner_mention_comment(page_ok, target, require_mention_tag=True)
    assert res_ok.status == "POSTED"
    assert res_ok.mention_selected is True
    assert res_ok.amount_token == "8"
    assert res_ok.comment_text == "@정수철 8"
    assert page_ok.state["text"] == "@정수철 8"
    assert "보내기" in page_ok.clicks

    page_dry = _FakePage(has_mention_popup=True)
    res_dry = post_winner_mention_comment(
        page_dry, target, require_mention_tag=True, dry_run=True
    )
    assert res_dry.status == "DRY_RUN"
    assert res_dry.mention_selected is True
    assert "보내기" not in page_dry.clicks


def test_hub_api_and_daemon_wire_damine_only_winner_mention_test() -> None:
    with pytest.raises(PermissionError):
        assert_damine_leader_scope("ninety_nine", "default")
    repo_root = Path(__file__).resolve().parents[1]
    api_src = (repo_root / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    daemon_src = (repo_root / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert '["band", "winner-mention", "test"]' in api_src
    assert "def test_damine_winner_mention(" in daemon_src
