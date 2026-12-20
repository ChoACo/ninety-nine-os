"""BAND member-permission controls for the band-wide comment board."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener

from nnos.domain.entities import KST

from .band_session import BandSession, acquire_band_page

logger = logging.getLogger(__name__)

MEMBER_PERMISSION_URL = "https://www.band.us/band/72376285/setting/member-permission"
LEADER_ONLY_PERMISSION = "리더와 공동리더"
ALL_MEMBERS_PERMISSION = "모든 멤버"
ALLOWED_COMMENT_PERMISSIONS: tuple[str, ...] = (
    LEADER_ONLY_PERMISSION,
    ALL_MEMBERS_PERMISSION,
)

_COMMENT_LABEL = "댓글 쓰기"
_SECTION_LABEL = "콘텐츠 생성 권한"
_CHANGE_LABEL = "변경"
_CONFIRM_LABEL = "확인"
_CANCEL_LABEL = "취소"


def _permission_scope(page: Any) -> Any:
    """Return the ``콘텐츠 생성 권한`` section when the page exposes one."""
    headings = page.get_by_text(_SECTION_LABEL, exact=True)
    if headings.count() == 0:
        headings = page.get_by_text(_SECTION_LABEL, exact=False)
    if headings.count() == 0:
        return page
    section = headings.first.locator(
        f"xpath=ancestor::*[.//*[normalize-space(.)='{_COMMENT_LABEL}']][1]"
    )
    return section if section.count() else page


def _comment_permission_row(page: Any) -> Any:
    """Locate the ``댓글 쓰기`` row that owns the ``변경`` control."""
    page.get_by_text(_COMMENT_LABEL, exact=True).first.wait_for(
        state="visible", timeout=15_000
    )
    scope = _permission_scope(page)
    labels = scope.get_by_text(_COMMENT_LABEL, exact=True)
    if labels.count() == 0:
        labels = page.get_by_text(_COMMENT_LABEL, exact=True)
    for index in range(labels.count()):
        row = labels.nth(index).locator(
            "xpath=ancestor::*[.//*[(self::button or self::a or @role='button') "
            f"and normalize-space(.)='{_CHANGE_LABEL}']][1]"
        )
        if row.count():
            return row
    raise RuntimeError(
        "밴드 멤버 권한 페이지에서 '댓글 쓰기' 변경 행을 찾지 못했습니다. "
        "로그인 상태와 밴드 관리자 권한을 확인해 주세요."
    )


def _action_control(container: Any, label: str) -> Any:
    """Find a button-like control by visible text inside ``container``."""
    control = container.locator(
        "xpath=.//*[(self::button or self::a or @role='button') "
        f"and normalize-space(.)='{label}'][1]"
    )
    if control.count() == 0:
        control = container.get_by_role("button", name=label, exact=True)
    return control.first


def _text_button(container: Any, label: str) -> Any:
    """Return the last button-like control whose full text is ``label``."""
    return (
        container.locator("button, a, [role='button']")
        .filter(has_text=re.compile(rf"^\s*{re.escape(label)}\s*$"))
        .last
    )


def _permission_dialog(page: Any) -> Any:
    """Return the permission modal, anchored on its visible Confirm button."""
    confirm_btn = _text_button(page, _CONFIRM_LABEL)
    confirm_btn.wait_for(state="visible", timeout=10_000)
    dialogs = page.get_by_role("dialog").filter(
        has=_text_button(page, _CONFIRM_LABEL)
    ).filter(has_text=ALL_MEMBERS_PERMISSION)
    if dialogs.count():
        # Band's outer role=dialog wrapper is reported hidden even while its
        # inner popup is visible; the visible Confirm button is the real anchor.
        return dialogs.last
    dialog = confirm_btn.locator(
        "xpath=ancestor::*[.//*[normalize-space(.)='리더와 공동리더'] and "
        ".//*[normalize-space(.)='모든 멤버'] and "
        ".//*[normalize-space(.)='취소']][1]"
    )
    if dialog.count():
        return dialog.first
    raise RuntimeError("댓글 쓰기 권한 설정 모달을 찾지 못했습니다.")


def _permission_option(dialog: Any, target_label: str) -> Any:
    """Return the radio control for ``target_label`` inside the modal."""
    candidates = (
        dialog.get_by_role("radio", name=target_label, exact=True),
        dialog.get_by_label(target_label, exact=True),
        dialog.get_by_role("radio", name=target_label),
        dialog.get_by_text(target_label, exact=True),
    )
    for candidate in candidates:
        if candidate.count() == 0:
            continue
        option = candidate.first
        radio = option.locator(
            "xpath=ancestor-or-self::*[@role='radio' or @type='radio' or self::label][1]"
        )
        return radio.first if radio.count() else option
    raise RuntimeError(f"댓글 쓰기 권한 옵션을 찾지 못했습니다: {target_label}")


def _is_selected(option: Any) -> bool:
    try:
        return bool(option.is_checked())
    except Exception:
        return str(option.get_attribute("aria-checked") or "").lower() == "true"


def _select_option(dialog: Any, option: Any, target_label: str) -> None:
    """Click the visible custom label first, then use fast native fallbacks."""
    try:
        dialog.get_by_text(target_label, exact=True).last.click(timeout=3_000)
        return
    except Exception:
        pass
    try:
        option.check(force=True, timeout=3_000)
        return
    except Exception:
        option.click(force=True, timeout=3_000)


def _wait_for_confirm_enabled(page: Any, confirm: Any) -> bool:
    """Give the modal a moment to enable ``확인`` after selecting an option."""
    for _ in range(20):
        try:
            if confirm.is_enabled():
                return True
        except Exception:
            return False
        page.wait_for_timeout(100)
    return False


def _wait_for_row_permission(page: Any, target_label: str) -> None:
    """Confirm the updated permission label is rendered in the row."""
    for _ in range(20):
        try:
            text = _comment_permission_row(page).inner_text()
        except Exception:
            text = ""
        if target_label in text:
            return
        page.wait_for_timeout(300)
    raise RuntimeError(
        f"밴드 댓글 권한이 '{target_label}'(으)로 반영됐는지 확인하지 못했습니다."
    )


def measure_band_server_clock_offset_sec(
    *,
    url: str = "https://www.band.us/",
    timeout: float = 2.0,
) -> float:
    """Measure ``server_utc - local_utc`` seconds using BAND's HTTP Date header.

    Returns ``0.0`` when offline or when the delta exceeds a safe +/-30s sanity bound.
    """
    try:
        opener = build_opener(ProxyHandler({}))
        req = Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        before = time.monotonic()
        with opener.open(req, timeout=timeout) as resp:
            rtt = max(0.0, time.monotonic() - before)
            raw_date = resp.headers.get("Date")
        if not raw_date:
            return 0.0
        server_dt = parsedate_to_datetime(raw_date)
        if server_dt.tzinfo is None:
            server_dt = server_dt.replace(tzinfo=timezone.utc)
        else:
            server_dt = server_dt.astimezone(timezone.utc)
        local_utc = datetime.now(timezone.utc)
        # HTTP Date has 1-second resolution (midpoint ~ +0.5s); compensate half RTT.
        offset = (server_dt - local_utc).total_seconds() + 0.5 - (rtt / 2.0)
        if abs(offset) > 10.0:
            return 0.0
        return offset
    except Exception:
        return 0.0


def _wait_until_exact_kst(
    execute_at_kst: datetime,
    *,
    clock_offset_sec: float = 0.0,
    progress_callback: Callable[[int, int, str], None] | None = None,
    target_label: str = LEADER_ONLY_PERMISSION,
) -> None:
    """High-precision monotonic countdown until ``execute_at_kst`` (0.000s)."""
    target_kst = (
        execute_at_kst.replace(tzinfo=KST)
        if execute_at_kst.tzinfo is None
        else execute_at_kst.astimezone(KST)
    )
    now_kst = datetime.now(KST)
    remaining = (target_kst - now_kst).total_seconds() - float(clock_offset_sec)
    if remaining <= 0.0:
        return
    deadline = time.monotonic() + remaining
    last_reported_sec = -1
    target_hhmmss = target_kst.strftime("%H:%M:%S")
    while True:
        left = deadline - time.monotonic()
        if left <= 0.0:
            return
        if progress_callback is not None:
            sec_int = max(0, int(left))
            if sec_int != last_reported_sec:
                last_reported_sec = sec_int
                mins, secs = divmod(sec_int, 60)
                progress_callback(
                    0,
                    0,
                    f"🔒 {target_hhmmss} 정각 장전 완료 ({target_label}) · "
                    f"{mins:02d}:{secs:02d} 후 자동 클릭",
                )
        if left > 0.25:
            time.sleep(min(0.2, left - 0.2))
        elif left > 0.015:
            time.sleep(0.005)
        else:
            # Final 15ms busy-wait for exact 00.000s firing precision.
            while time.monotonic() < deadline:
                pass
            return


def _arm_permission_modal(page: Any, target_label: str) -> tuple[Any, Any, bool]:
    """Navigate to permission page, open modal, and pre-select ``target_label``.

    Returns ``(confirm_button, cancel_button, confirm_enabled)``.
    """
    page.goto(MEMBER_PERMISSION_URL, wait_until="domcontentloaded")
    page.get_by_text(_COMMENT_LABEL, exact=True).first.wait_for(
        state="visible", timeout=15_000
    )
    row = _comment_permission_row(page)
    change = _action_control(row, _CHANGE_LABEL)
    change.scroll_into_view_if_needed()
    change.click()
    dialog = _permission_dialog(page)
    confirm = _text_button(dialog, _CONFIRM_LABEL)
    cancel = _text_button(dialog, _CANCEL_LABEL)
    option = _permission_option(dialog, target_label)
    if not _is_selected(option):
        _select_option(dialog, option, target_label)
    enabled = _wait_for_confirm_enabled(page, confirm)
    return confirm, cancel, enabled


def _assert_already_set_or_raise(page: Any, target_label: str) -> None:
    """Verify the band row genuinely shows ``target_label`` before accepting ``already_set``."""
    try:
        row_text = _comment_permission_row(page).inner_text()
    except Exception:
        row_text = ""
    if target_label not in row_text:
        raise RuntimeError(
            f"확인 버튼 비활성 상태지만 실제 권한이 '{target_label}'이 아닙니다 (row={row_text!r}). 재시도합니다."
        )


def set_band_comment_permission(
    session: BandSession,
    target_label: str,
    *,
    background: bool = False,
    execute_at_kst: datetime | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Change account 1's band-wide ``댓글 쓰기`` permission.

    ``target_label`` must be ``리더와 공동리더`` or ``모든 멤버``.
    When ``execute_at_kst`` is in the future, this runs in **Pre-Arm & Fire**
    mode: the dedicated pinned permission tab is opened and armed with the
    option pre-selected well ahead of time, then ``확인`` is clicked at the
    exact ``execute_at_kst`` timestamp (e.g. ``21:00:00.000 KST``).
    """
    if target_label not in ALLOWED_COMMENT_PERMISSIONS:
        raise ValueError(
            "밴드 댓글 권한은 '리더와 공동리더' 또는 '모든 멤버'만 지정할 수 있습니다."
        )
    from playwright.sync_api import sync_playwright

    with session.on_demand(
        background=background,
        priority_bypass_global_lock=True,
    ) as state:
        if not state.get("connected"):
            raise RuntimeError("밴드 전용 크롬 연결을 확인하지 못했습니다.")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            try:
                context = browser.contexts[0]
                page = acquire_band_page(context, MEMBER_PERMISSION_URL)
                page.set_default_timeout(15_000)
                if execute_at_kst is not None:
                    logger.info(
                        "[damine-2100] pre-arm started for '%s' (target=%s)",
                        target_label,
                        execute_at_kst.isoformat(timespec="seconds"),
                    )
                if progress_callback is not None and execute_at_kst is not None:
                    progress_callback(0, 0, f"밴드 권한 설정 탭 장전 중… ({target_label})")
                confirm, cancel, enabled = _arm_permission_modal(page, target_label)
                if not enabled:
                    cancel.click()
                    confirm.wait_for(state="hidden", timeout=10_000)
                    _assert_already_set_or_raise(page, target_label)
                    return {
                        "changed": False,
                        "already_set": True,
                        "permission": target_label,
                        "armed": execute_at_kst is not None,
                    }

                clock_offset_sec = 0.0
                if execute_at_kst is not None:
                    clock_offset_sec = measure_band_server_clock_offset_sec()
                    target_kst = (
                        execute_at_kst.replace(tzinfo=KST)
                        if execute_at_kst.tzinfo is None
                        else execute_at_kst.astimezone(KST)
                    )
                    logger.info(
                        "[damine-2100] modal armed for '%s' (offset=%dms, remaining=%.1fs)",
                        target_label,
                        int(round(clock_offset_sec * 1_000)),
                        (target_kst - datetime.now(KST)).total_seconds(),
                    )
                    # Stage 1: wait until T-12s, verify modal is still armed, re-arm if needed.
                    from datetime import timedelta

                    check_at = target_kst - timedelta(seconds=12)
                    if (check_at - datetime.now(KST)).total_seconds() > 1.0:
                        _wait_until_exact_kst(
                            check_at,
                            clock_offset_sec=clock_offset_sec,
                            progress_callback=progress_callback,
                            target_label=target_label,
                        )
                        try:
                            still_ready = confirm.is_visible() and confirm.is_enabled()
                        except Exception:
                            still_ready = False
                        if not still_ready:
                            logger.warning(
                                "[damine-2100] modal lost before T-12s; re-arming immediately"
                            )
                            confirm, cancel, enabled = _arm_permission_modal(
                                page, target_label
                            )
                            if not enabled:
                                cancel.click()
                                confirm.wait_for(state="hidden", timeout=10_000)
                                _assert_already_set_or_raise(page, target_label)
                                return {
                                    "changed": False,
                                    "already_set": True,
                                    "permission": target_label,
                                    "armed": True,
                                }
                    # Stage 2: precision countdown to exact 00.000s.
                    _wait_until_exact_kst(
                        target_kst,
                        clock_offset_sec=clock_offset_sec,
                        progress_callback=progress_callback,
                        target_label=target_label,
                    )

                fired_at = datetime.now(KST)
                try:
                    confirm.click(timeout=5_000)
                except Exception:
                    # Safety fallback if the modal was closed during the pre-arm wait.
                    confirm, cancel, enabled = _arm_permission_modal(page, target_label)
                    if not enabled:
                        cancel.click()
                        confirm.wait_for(state="hidden", timeout=10_000)
                        _assert_already_set_or_raise(page, target_label)
                        return {
                            "changed": False,
                            "already_set": True,
                            "permission": target_label,
                            "armed": execute_at_kst is not None,
                        }
                    fired_at = datetime.now(KST)
                    confirm.click(timeout=10_000)

                confirm.wait_for(state="hidden", timeout=10_000)
                _wait_for_row_permission(page, target_label)
                verified_at = datetime.now(KST)
                logger.info(
                    "[damine-2100] '%s' FIRED=%s VERIFIED=%s (offset=%dms)",
                    target_label,
                    fired_at.isoformat(timespec="milliseconds"),
                    verified_at.isoformat(timespec="milliseconds"),
                    int(round(clock_offset_sec * 1_000)),
                )
                return {
                    "changed": True,
                    "already_set": False,
                    "permission": target_label,
                    "armed": execute_at_kst is not None,
                    "fired_at_kst": fired_at.isoformat(timespec="milliseconds"),
                    "verified_at_kst": verified_at.isoformat(timespec="milliseconds"),
                    "clock_offset_ms": int(round(clock_offset_sec * 1_000)),
                }
            finally:
                try:
                    from nnos.transports.chrome_guard import unblock_heavy_resources

                    if "page" in locals():
                        unblock_heavy_resources(page)
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass


__all__ = [
    "ALLOWED_COMMENT_PERMISSIONS",
    "ALL_MEMBERS_PERMISSION",
    "LEADER_ONLY_PERMISSION",
    "MEMBER_PERMISSION_URL",
    "measure_band_server_clock_offset_sec",
    "set_band_comment_permission",
]
