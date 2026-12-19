"""Use the app-owned Chrome session and normal BAND editor controls."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .band_jobs import BandJob, KST, save_jobs
from .band_session import DEFAULT_BAND_URL, BandSession, acquire_band_page



def _assert_band_logged_in(page) -> None:
    """Fail fast with a clear Korean message if Band redirected to auth.band.us/login."""
    url = str(getattr(page, "url", "") or "").lower()
    if "auth.band.us" in url or "/login" in url:
        raise RuntimeError(
            "네이버밴드 로그인이 만료되었습니다. "
            "노트북 허브에서 login_hub_sessions.ps1로 다시 로그인해 주세요."
        )


def _wait_for_band_write_button(page) -> None:
    _assert_band_logged_in(page)
    try:
        page.get_by_role("complementary").get_by_role(
            "button", name="글쓰기", exact=True
        ).wait_for()
    except Exception:
        _assert_band_logged_in(page)
        raise


def _ensure_future_10min_schedule(scheduled_at: str) -> str:
    """Auto-bump imminent/past schedule to the next valid 10-minute slot (>= now+15m)."""
    now_kst = datetime.now(KST)
    min_when = now_kst + timedelta(minutes=15)
    when = datetime.fromisoformat(scheduled_at).astimezone(KST)
    if when >= min_when and when.minute % 10 == 0 and not when.second and not when.microsecond:
        return when.isoformat(timespec="seconds")
    rem = min_when.minute % 10
    bumped = min_when.replace(second=0, microsecond=0) + timedelta(minutes=(10 - rem) if rem else 0)
    return bumped.isoformat(timespec="seconds")


def _reset_composer_state(page) -> None:
    """Clear stray modals/dialogs and return cleanly to DEFAULT_BAND_URL."""
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    for label in ("취소", "닫기"):
        try:
            btn = page.get_by_role("dialog").get_by_role("button", name=label, exact=True).last
            if btn.is_visible():
                btn.click(timeout=1500)
        except Exception:
            pass
    page.goto(DEFAULT_BAND_URL, wait_until="domcontentloaded", timeout=30000)


class BandPublisher:
    def __init__(self, session: BandSession) -> None:
        self.session = session

    def run(self, jobs: list[BandJob], *, submit: bool = True,
            progress_callback=None, cancel_token=None, journal=None, on_completed=None) -> dict:
        from playwright.sync_api import sync_playwright
        pending = [job for job in jobs if job.status == "대기"]
        if not 1 <= len(pending) <= 30:
            raise ValueError("예약 대기 작업은 1~30벌이어야 합니다.")
        for job in pending:
            job.validate()
        state = self.session.status()
        if not state["connected"]:
            raise RuntimeError("밴드 전용 크롬을 먼저 열고 로그인하세요.")
        journal = journal or self.session.root / "jobs.json"

        def record(job, status, detail=""):
            job.status, job.detail = status, detail
            save_jobs(journal, jobs)

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            # Do not close the browser or sole tab: reuse BAND and prune duplicates.
            context = browser.contexts[0]
            page = acquire_band_page(context, DEFAULT_BAND_URL)
            page.set_default_timeout(15000)
            page.goto(DEFAULT_BAND_URL, wait_until="domcontentloaded", timeout=30000)
            _wait_for_band_write_button(page)
            completed = 0
            capacity_full = False
            remaining = None
            for index, job in enumerate(pending):
                if cancel_token and cancel_token.is_cancelled:
                    break
                stop_batch = False
                for attempt in range(3):
                    saving = False
                    retrying = False
                    try:
                        job.scheduled_at = _ensure_future_10min_schedule(job.scheduled_at)
                        job.validate()
                        # Count server-side pending posts before composing another.
                        _reset_composer_state(page)
                        _wait_for_band_write_button(page)
                        reserved = page.get_by_role("link", name=re.compile(r"예약된 게시글"))
                        previous_count = 0
                        previous_rows = []
                        if reserved.count():
                            count = re.search(r"(\d+)\s*$", reserved.inner_text())
                            if not count:
                                raise RuntimeError("계정의 예약글 개수를 확인하지 못했습니다.")
                            previous_count = int(count.group(1))
                            if previous_count >= 30:
                                capacity_full = True
                                remaining = 0
                                stop_batch = True
                                break
                            reserved.click()
                            page.get_by_role("main").get_by_role("heading", name=re.compile(r"예약글")).wait_for()
                            rows = page.get_by_role("main").get_by_role("list").locator("li")
                            if previous_count > 0:
                                rows.first.wait_for(timeout=15000)
                            previous_rows = [self._row_key(row) for row in rows.all()]
                            page.goto(DEFAULT_BAND_URL, wait_until="domcontentloaded", timeout=30000)
                        record(job, "작성 중")
                        remaining = max(0, 30-previous_count)
                        page.get_by_role("complementary").get_by_role("button", name="글쓰기", exact=True).click()
                        editor = page.get_by_role("textbox", name="새로운 소식을 남겨보세요.", exact=True)
                        editor.fill(job.content)
                        page.get_by_role("button", name="사진", exact=True).set_input_files(job.photos)
                        photo_dialog = page.get_by_role("dialog").filter(has=page.get_by_role("heading", name="사진 올리기", exact=True))
                        photo_dialog.get_by_text(re.compile(rf"사진 {len(job.photos)}/100")).wait_for()
                        photo_dialog.get_by_role("button", name="첨부하기", exact=True).click()
                        for photo_index in range(len(job.photos)):
                            editor.get_by_role("img", name="사진", exact=True).nth(photo_index).wait_for(timeout=90000)
                        if editor.get_by_role("img", name="사진", exact=True).count() != len(job.photos):
                            raise RuntimeError("첨부 사진 수가 일치하지 않습니다.")
                        page.get_by_role("button", name="글쓰기 설정", exact=True).click()
                        settings = page.get_by_role("dialog").filter(has=page.get_by_role("heading", name="글쓰기 설정", exact=True))
                        settings.get_by_role("checkbox", name="예약시간 설정", exact=True).check()
                        when = datetime.fromisoformat(job.scheduled_at).astimezone(KST)
                        settings.get_by_role("textbox", name="날짜 설정", exact=True).click()
                        # Date picker is selected through its visible calendar controls.
                        self._pick_date(page, when)
                        settings.get_by_role("textbox", name="시간 설정", exact=True).click()
                        ampm = "오전" if when.hour < 12 else "오후"
                        time_text = f"{ampm} {when.hour % 12 or 12}:{when.minute:02d}"
                        settings.get_by_role("button", name=time_text, exact=True).click()
                        settings.get_by_role("button", name="확인", exact=True).click()
                        settings.wait_for(state="hidden", timeout=10000)
                        date_text = f"{when.year}년 {when.month}월 {when.day}일"
                        dialog = page.get_by_role("dialog", name="글쓰기", exact=True)
                        dialog.get_by_text(re.compile(re.escape(date_text) + r".*" + re.escape(time_text))).wait_for()
                        if not submit:
                            page.screenshot(path=str(self.session.root / "prepare-preview.png"))
                            dialog.get_by_role("button", name="취소", exact=True).click()
                            record(job, "대기", "사진·문구·예약 설정 검증 완료 (저장하지 않음)")
                            completed += 1
                            stop_batch = True
                            break
                        if cancel_token and cancel_token.is_cancelled:
                            dialog.get_by_role("button", name="취소", exact=True).click()
                            record(job, "대기")
                            stop_batch = True
                            break
                        job.validate()
                        record(job, "저장 중")
                        saving = True
                        dialog.get_by_role("button", name="예약", exact=True).click()
                        dialog.wait_for(state="hidden", timeout=90000)
                        from playwright.sync_api import expect
                        reserved = page.get_by_role("link", name=re.compile(r"예약된 게시글"))
                        expect(reserved).to_have_text(re.compile(rf"예약된 게시글\s*{previous_count + 1}\s*$"), timeout=30000)
                        reserved.click()
                        page.get_by_role("main").get_by_role("heading", name=re.compile(r"예약글")).wait_for()
                        rows = page.get_by_role("main").get_by_role("list").locator("li")
                        rows.first.wait_for(timeout=15000)
                        row = rows.filter(has_text=job.content)
                        matches = row.filter(has_text=f"{when.month}월 {when.day}일 {time_text} 예약")
                        try:
                            matches.first.wait_for(timeout=15000)
                        except Exception:
                            first_line = job.content.splitlines()[0].strip()
                            matches = rows.filter(has_text=first_line).filter(
                                has_text=f"{when.month}월 {when.day}일 {time_text} 예약"
                            )
                            matches.first.wait_for(timeout=10000)
                        all_matches = matches.all()
                        if not all_matches:
                            raise RuntimeError("새 예약 결과를 목록에서 찾지 못했습니다. 목록을 직접 확인하세요.")
                        remaining_previous = list(previous_rows)
                        candidates = []
                        for item in all_matches:
                            key = self._row_key(item)
                            if key in remaining_previous:
                                remaining_previous.remove(key)
                            else:
                                candidates.append(item)
                        target_row = candidates[0] if candidates else all_matches[0]
                        target_row.get_by_role("button", name="자세히 보기", exact=True).click()
                        saved = page.get_by_role("dialog", name="글쓰기", exact=True)
                        saved_editor = saved.get_by_role("textbox", name="새로운 소식을 남겨보세요.", exact=True)
                        saved_editor.get_by_role("img", name="사진", exact=True).nth(len(job.photos)-1).wait_for()
                        if saved_editor.get_by_role("img", name="사진", exact=True).count() != len(job.photos):
                            raise RuntimeError("저장된 사진 수를 확인하지 못했습니다.")
                        saved.get_by_text(re.compile(re.escape(date_text) + r".*" + re.escape(time_text))).wait_for()
                        page.screenshot(path=str(self.session.root / f"reservation-{job.id}.png"))
                        saved.get_by_role("button", name="취소", exact=True).click()
                        job.post_key = self._post_key(target_row, job)
                        record(job, "완료", "예약 목록·사진 수·시간 확인 완료")
                        remaining = max(0, 29-previous_count)
                        if on_completed:
                            on_completed(job)
                        completed += 1
                    except Exception as exc:
                        self.session.root.mkdir(parents=True, exist_ok=True)
                        try:
                            (self.session.root / "last-error-ui.txt").write_text(page.locator("body").inner_text(), encoding="utf-8")
                        except Exception:
                            pass
                        if saving:
                            # Idempotency check: verify whether Band already saved the post before retrying
                            try:
                                _reset_composer_state(page)
                                _wait_for_band_write_button(page)
                                reserved_chk = page.get_by_role("link", name=re.compile(r"예약된 게시글"))
                                if reserved_chk.count():
                                    reserved_chk.click()
                                    page.get_by_role("main").get_by_role("heading", name=re.compile(r"예약글")).wait_for(timeout=10000)
                                    rows_chk = page.get_by_role("main").get_by_role("list").locator("li")
                                    first_line = (job.content.splitlines()[0] if job.content.splitlines() else "").strip()
                                    when_chk = datetime.fromisoformat(job.scheduled_at).astimezone(KST)
                                    ampm_chk = "오전" if when_chk.hour < 12 else "오후"
                                    time_chk = f"{ampm_chk} {when_chk.hour % 12 or 12}:{when_chk.minute:02d}"
                                    if first_line and rows_chk.filter(has_text=first_line).filter(has_text=f"{when_chk.month}월 {when_chk.day}일 {time_chk} 예약").count() > 0:
                                        job.post_key = self._post_key(rows_chk.filter(has_text=first_line).first, job)
                                        record(job, "완료", "멱등 검증 완료 (예약 목록 등록 확인)")
                                        if on_completed:
                                            on_completed(job)
                                        completed += 1
                                        break
                            except Exception:
                                pass
                            if attempt < 2:
                                retrying = True
                                continue
                            record(job, "실패", f"저장 후 확인 실패: {exc}")
                            break
                        if "auth.band.us" in str(getattr(page, "url", "") or "").lower() or "로그인이 만료" in str(exc):
                            record(job, "실패", str(exc))
                            stop_batch = True
                            break
                        if attempt < 2:
                            try:
                                _reset_composer_state(page)
                            except Exception as reset_exc:
                                record(job, "실패", str(reset_exc))
                                break
                            retrying = True
                            continue
                        record(job, "실패", str(exc))
                        break
                    finally:
                        if progress_callback and not retrying:
                            progress_callback(int((index + 1) * 100 / len(pending)))
                    if job.status == "완료" or stop_batch:
                        break
                if stop_batch:
                    break
            return {"completed": completed, "jobs": jobs, "submit": submit, "capacity_full": capacity_full, "remaining": remaining}

    @staticmethod
    def _row_key(row):
        try:
            images = row.locator("img").evaluate_all("imgs => imgs.map(i => i.getAttribute('src') || i.getAttribute('data-src') || '').filter(Boolean).join('|')")
        except Exception:
            images = ""
        if images:
            return images
        try:
            return row.evaluate(
                """el => {
                    const postAttr = el.getAttribute('data-post-key') || el.getAttribute('data-schedule-post-key') || el.id || '';
                    const links = Array.from(el.querySelectorAll('a[href]')).map(a => a.getAttribute('href')).join('|');
                    const bgs = Array.from(el.querySelectorAll('[style*="background-image"]')).map(n => n.getAttribute('style')).join('|');
                    return [postAttr, links, bgs, el.innerHTML].filter(Boolean).join('::');
                }"""
            )
        except Exception:
            return row.inner_html()

    @staticmethod
    def _post_key(row, job: BandJob) -> str:
        """Extract a stable server key when present; otherwise save a reservation key."""
        try:
            found = row.evaluate("""el => {
                const attrs = ['data-schedule-post-key', 'data-post-key', 'data-post-no', 'id'];
                for (const attr of attrs) {
                    const value = el.getAttribute(attr);
                    if (value) return value;
                }
                const link = el.querySelector('a[href*="/post/"]');
                return link ? link.href : '';
            }""")
        except Exception:
            found = ""
        value = str(found or "").strip()
        if value and value not in {"#", "javascript:void(0)"}:
            return value
        first_line = (job.content.splitlines()[0] if job.content.splitlines() else "상품")[:80]
        return f"reserved://{job.account_id or 'default'}/{job.scheduled_at}/{first_line}"

    @staticmethod
    def _matches_date_value(raw: str, when: datetime) -> bool:
        digits = [int(x) for x in re.findall(r"\d+", str(raw or ""))]
        if len(digits) < 3:
            return False
        return digits[0] == when.year and digits[1] == when.month and digits[2] == when.day

    @classmethod
    def _pick_date(cls, page, when: datetime) -> None:
        """Select ``when`` via BAND's calendar popup or editable date input and verify."""
        date_input = page.get_by_role("textbox", name="날짜 설정", exact=True)
        target_ym = (when.year, when.month)

        # 1. Try visible calendar popup first (handles readonly inputs & updates React/Backbone state)
        try:
            cal_root = page.locator(
                ".calendar, .uCalendar, .datePicker, [class*='calendar' i], "
                "[class*='datePicker' i], [data-viewname*='Calendar' i]"
            ).filter(has_text=re.compile(r"20\d{2}"))
            if cal_root.count() > 0 and cal_root.first.is_visible():
                cal = cal_root.first
                for _ in range(14):
                    header_txt = cal.inner_text()
                    ym_match = re.search(r"(20\d{2})\s*[.\-년]\s*(\d{1,2})", header_txt)
                    if not ym_match:
                        break
                    cur_ym = (int(ym_match.group(1)), int(ym_match.group(2)))
                    if cur_ym == target_ym:
                        break
                    btn_pattern = (
                        re.compile(r"다음|next|>", re.IGNORECASE)
                        if cur_ym < target_ym
                        else re.compile(r"이전|prev|<", re.IGNORECASE)
                    )
                    nav_btn = cal.get_by_role("button", name=btn_pattern)
                    if nav_btn.count() > 0 and nav_btn.first.is_visible():
                        nav_btn.first.click()
                        page.wait_for_timeout(180)
                    else:
                        break
                day_str = str(when.day)
                day_btns = cal.get_by_role("button", name=day_str, exact=True)
                for idx in range(day_btns.count()):
                    btn = day_btns.nth(idx)
                    if btn.is_visible() and btn.is_enabled():
                        btn.click()
                        page.wait_for_timeout(200)
                        if cls._matches_date_value(date_input.input_value(), when):
                            return
                        break
        except Exception:
            pass

        # 2. Editable native textbox fallback with explicit change/blur events + post-verification
        if date_input.get_attribute("readonly") is None:
            formatted = f"{when.year}. {when.month:02d}. {when.day:02d}."
            date_input.fill(formatted)
            try:
                date_input.evaluate(
                    """el => {
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }"""
                )
            except Exception:
                pass
            date_input.press("Enter")
            date_input.press("Tab")
            page.wait_for_timeout(200)
            if cls._matches_date_value(date_input.input_value(), when):
                return
            raise RuntimeError(
                f"예약 날짜 적용 검증 실패: 요청={when.date().isoformat()}, "
                f"입력값={date_input.input_value()!r}"
            )
        raise RuntimeError("날짜 선택기 구조 확인이 필요합니다. 게시글은 저장하지 않았습니다.")
