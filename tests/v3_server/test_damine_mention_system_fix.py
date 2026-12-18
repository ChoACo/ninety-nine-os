"""Regression tests for Damine @mention Fail-Closed verification, retry, and 21:05 priority."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nnos.channels.band.shell_band import band_winner_mention as bwm
from nnos.domain.enums import SchedulerTaskStatus
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.services.closing_service import (
    is_damine_2105_priority_window,
    maybe_run_damine_2105_winner_mentions,
)
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase

_KST = timezone(timedelta(hours=9))


class _FakeElement:
    def __init__(
        self,
        text: str = "",
        *,
        visible: bool = True,
        enabled: bool = True,
        dom_verified: bool | list[bool] = True,
    ) -> None:
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._dom_verified = dom_verified
        self.typed: list[str] = []
        self.pressed: list[str] = []
        self.clicked = 0
        self.eval_calls = 0

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def inner_text(self) -> str:
        return self._text

    def input_value(self) -> str:
        return self._text

    def scroll_into_view_if_needed(self) -> None:
        return None

    def click(self, timeout: int | None = None) -> None:
        self.clicked += 1

    def press(self, key: str) -> None:
        self.pressed.append(key)
        if key == "Backspace":
            self._text = ""

    def type(self, text: str, delay: int = 0) -> None:
        self.typed.append(text)
        self._text += text

    def fill(self, text: str) -> None:
        self._text = text

    def evaluate(self, script: str, arg: Any = None) -> Any:
        self.eval_calls += 1
        if isinstance(self._dom_verified, list):
            idx = min(self.eval_calls - 1, len(self._dom_verified) - 1)
            return self._dom_verified[idx]
        return self._dom_verified

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator([])


class _FakeLocator:
    def __init__(self, items: list[_FakeElement]) -> None:
        self._items = items

    @property
    def first(self) -> _FakeElement:
        return self._items[0]

    def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int) -> _FakeElement:
        return self._items[idx]

    def get_by_text(self, label: str, exact: bool = True) -> _FakeLocator:
        return _FakeLocator([])


class _FakePage:
    def __init__(
        self,
        *,
        editor: _FakeElement | None = None,
        submit_btn: _FakeElement | None = None,
        popup_items: list[_FakeElement] | None = None,
        scroll_reveals_at: int | None = None,
        scroll_target_item: _FakeElement | None = None,
    ) -> None:
        self.editor = editor or _FakeElement()
        self.submit_btn = submit_btn or _FakeElement("보내기")
        self.popup_items = list(popup_items or [])
        self.scroll_reveals_at = scroll_reveals_at
        self.scroll_target_item = scroll_target_item
        self.scroll_calls = 0
        self.goto_calls: list[str] = []
        self.get_by_text_calls = 0

    def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.goto_calls.append(url)

    def wait_for_selector(self, selector: str, timeout: int = 5000) -> None:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def locator(self, selector: str) -> _FakeLocator:
        if "mentions-autocomplete-list li" in selector:
            return _FakeLocator(self.popup_items)
        if "textarea" in selector:
            return _FakeLocator([self.editor])
        return _FakeLocator([])

    def get_by_role(self, role: str, name: str = "", exact: bool = True) -> _FakeLocator:
        if role == "button" and name == "보내기":
            return _FakeLocator([self.submit_btn])
        return _FakeLocator([])

    def get_by_text(self, label: str, exact: bool = True) -> _FakeLocator:
        self.get_by_text_calls += 1
        # Simulate a matching profile link elsewhere on the page (outside popup).
        return _FakeLocator([_FakeElement(label, visible=True)])

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if "scrollTop" in script:
            self.scroll_calls += 1
            if (
                self.scroll_reveals_at is not None
                and self.scroll_calls >= self.scroll_reveals_at
                and self.scroll_target_item is not None
                and self.scroll_target_item not in self.popup_items
            ):
                self.popup_items.append(self.scroll_target_item)
            return True
        return []


def test_select_mention_never_clicks_page_text_outside_popup() -> None:
    page = _FakePage(popup_items=[])
    selected = bwm._select_mention_suggestion(page, "소품정리")
    assert selected is False
    assert page.get_by_text_calls == 0


def test_wait_and_select_mention_scrolls_popup_until_member_found() -> None:
    hidden_member = _FakeElement("소품정리", visible=True)
    page = _FakePage(
        popup_items=[_FakeElement("다른회원", visible=True)],
        scroll_reveals_at=2,
        scroll_target_item=hidden_member,
    )
    selected = bwm._wait_and_select_mention(
        page,
        "소품정리",
        attempts=10,
        interval_ms=0,
        max_scroll_steps=5,
    )
    assert selected is True
    assert page.scroll_calls >= 2
    assert hidden_member.clicked == 1


def test_submit_mention_blocks_plain_text_when_dom_verify_fails() -> None:
    editor = _FakeElement(dom_verified=False)
    submit_btn = _FakeElement("보내기")
    popup_item = _FakeElement("소품정리", visible=True)
    page = _FakePage(editor=editor, submit_btn=submit_btn, popup_items=[popup_item])

    target = bwm.WinnerMentionTarget(
        post_uid="1001",
        post_url="https://www.band.us/band/72376285/post/1001",
        title="테스트 상품",
        buyer_nickname="소품정리",
        winning_price_krw=12_000,
    )
    res = bwm.post_winner_mention_in_card(
        page,
        page,
        target,
        require_mention_tag=True,
        dry_run=False,
        max_attempts=3,
    )
    assert res.status == "FAILED"
    assert res.mention_selected is False
    assert "평문 등록을 차단했습니다" in res.error
    assert submit_btn.clicked == 0
    assert editor.eval_calls == 3


def test_submit_mention_retries_and_posts_when_dom_verify_succeeds_on_second_try() -> None:
    editor = _FakeElement(dom_verified=[False, True])
    submit_btn = _FakeElement("보내기")
    popup_item = _FakeElement("소품정리", visible=True)
    page = _FakePage(editor=editor, submit_btn=submit_btn, popup_items=[popup_item])

    target = bwm.WinnerMentionTarget(
        post_uid="1002",
        post_url="https://www.band.us/band/72376285/post/1002",
        title="테스트 상품 2",
        buyer_nickname="소품정리",
        winning_price_krw=12_000,
    )
    res = bwm.post_winner_mention_in_card(
        page,
        page,
        target,
        require_mention_tag=True,
        dry_run=False,
        max_attempts=3,
    )
    assert res.status == "POSTED"
    assert res.mention_selected is True
    assert submit_btn.clicked == 1
    assert "Shift" in editor.pressed
    assert any("12" in chunk for chunk in editor.typed)


def test_post_winner_mention_comment_skips_redundant_goto_when_already_loaded() -> None:
    editor = _FakeElement(dom_verified=True)
    submit_btn = _FakeElement("보내기")
    popup_item = _FakeElement("소품정리", visible=True)
    page = _FakePage(editor=editor, submit_btn=submit_btn, popup_items=[popup_item])

    target = bwm.WinnerMentionTarget(
        post_uid="1003",
        post_url="https://www.band.us/band/72376285/post/1003",
        title="단건 테스트",
        buyer_nickname="소품정리",
        winning_price_krw=8_000,
    )
    res = bwm.post_winner_mention_comment(
        page,
        target,
        already_loaded=True,
    )
    assert res.status == "POSTED"
    assert page.goto_calls == []


def test_2105_priority_window_yields_general_clockwork_gears(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    db = LedgerDatabase(tmp_path / "damine.sqlite3")
    db.migrate()

    class _FakeRuntime:
        def __init__(self, database: LedgerDatabase) -> None:
            self.db = database

    class _FakeEngine:
        def __init__(self) -> None:
            self.picked = 0

        def pick_next_due_gear(self) -> Any:
            self.picked += 1
            return None

    fake_engine = _FakeEngine()
    daemon = HeadlessHubDaemon(
        runtimes={"damine": _FakeRuntime(db)},
        engines={"damine": fake_engine},
    )

    at_2104 = datetime(2026, 12, 18, 21, 4, 30, tzinfo=_KST)
    monkeypatch.setattr("nnos.hub.services.closing_service.kst_now", lambda: at_2104)

    assert is_damine_2105_priority_window(daemon) is True
    assert daemon.tick_store_once("damine") is None
    assert fake_engine.picked == 0

    CheckpointRepository(db).upsert_checkpoint(
        "damine_winner_mention_2105",
        status=SchedulerTaskStatus.SUCCEEDED,
        last_planned_for_date="2026-12-18",
        last_started_at="2026-12-18T21:05:00+09:00",
        last_succeeded_at="2026-12-18T21:06:00+09:00",
        detail={"ok": True},
    )
    assert is_damine_2105_priority_window(daemon) is False
    daemon.tick_store_once("damine")
    assert fake_engine.picked == 1


def test_2105_failed_mention_preserves_title_and_candidates_in_review_queue(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    db = LedgerDatabase(tmp_path / "damine_q.sqlite3")
    db.migrate()

    class _FakeRuntime:
        def __init__(self, database: LedgerDatabase) -> None:
            self.db = database

    class _StubDaemon:
        def __init__(self) -> None:
            self._lock = threading.RLock()
            self._runtimes = {"damine": _FakeRuntime(db)}
            self._damine_mention_thread: threading.Thread | None = None
            self._damine_mention_retry_after = 0.0
            self.upserted: list[dict[str, Any]] = []
            self.events: list[tuple[str, str, dict[str, Any]]] = []
            self._event_bus = self

        def publish(self, event_type: str, store_id: str, payload: dict[str, Any]) -> None:
            self.events.append((event_type, store_id, payload))

        def run_damine_auto_close_winner_mentions(
            self, store_id: str, **kwargs: Any
        ) -> dict[str, Any]:
            assert kwargs.get("max_tabs") == 2
            return {
                "ok": False,
                "scanned_today_posts": 2,
                "posted": 1,
                "skipped": 0,
                "queued_review": 0,
                "failed": 1,
                "details": [
                    {
                        "post_url": "https://www.band.us/band/72376285/post/999",
                        "title": "[95] 폴로 니트 가디건 5,000",
                        "starting_price_krw": 5_000,
                        "status": "FAILED",
                        "buyer_nickname": "소품정리",
                        "winning_price_krw": 11_000,
                        "error": "밴드 @멘션 태그 자동완성을 선택하지 못해 등록을 중단했습니다.",
                        "candidates": [
                            {
                                "author": "소품정리",
                                "body": "11",
                                "suggested_price_krw": 11_000,
                            }
                        ],
                        "extracted_comments": [{"author": "소품정리", "body": "11"}],
                    }
                ],
            }

        def _upsert_damine_review_item(self, store_id: str, item: dict[str, Any]) -> dict[str, Any]:
            self.upserted.append(item)
            return item

        def _check_damine_unconfirmed_and_maybe_reopen(
            self, store_id: str, *, trigger_sync: bool = True, source: str = "2105_auto"
        ) -> dict[str, Any]:
            return {"ok": True, "reopened": False}

    stub = _StubDaemon()
    at_2105 = datetime(2026, 12, 18, 21, 5, 10, tzinfo=_KST)
    monkeypatch.setattr("nnos.hub.services.closing_service.kst_now", lambda: at_2105)

    assert maybe_run_damine_2105_winner_mentions(stub) is True
    for _ in range(50):
        if stub._damine_mention_thread is None and stub.events:
            break
        time.sleep(0.05)

    assert len(stub.upserted) == 1
    queued = stub.upserted[0]
    assert queued["title"] == "[95] 폴로 니트 가디건 5,000"
    assert queued["post_url"] == "https://www.band.us/band/72376285/post/999"
    assert len(queued["candidates"]) == 1
    assert queued["candidates"][0]["author"] == "소품정리"
    assert len(queued["extracted_comments"]) == 1
