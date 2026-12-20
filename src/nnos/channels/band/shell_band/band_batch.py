"""Queue orchestration, durable completed receipts and account rotation."""
import json
import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .band_jobs import KST, load_jobs, save_jobs
from .band_publisher import BandPublisher
from .band_session import DEFAULT_BAND_URL, acquire_band_page
from .band_inventory import BandInventoryStore
from nnos.transports.chrome_guard import acquire_global_chrome_lock


def archive_completed(path: Path, jobs):
    completed = [job for job in jobs if job.status == "완료"]
    if not completed:
        return jobs
    archive = path.parent / "completed.json"
    old = json.loads(archive.read_text(encoding="utf-8")) if archive.exists() else []
    seen = {job["id"] for job in old}
    old.extend(asdict(job) for job in completed if job.id not in seen)
    temporary = archive.with_suffix(".tmp")
    temporary.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(archive)
    remaining = [job for job in jobs if job.status != "완료"]
    save_jobs(path, remaining)
    return remaining


def inspect_account_reservations(session, *, background: bool = False) -> dict:
    """Read a logged-in account's reserved posts without changing them."""
    from playwright.sync_api import sync_playwright
    checked_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    try:
        state = session.open(background=background)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            try:
                page = acquire_band_page(browser.contexts[0], DEFAULT_BAND_URL)
                page.goto(DEFAULT_BAND_URL)
                try:
                    page.get_by_role("complementary").get_by_role(
                        "button", name="글쓰기", exact=True
                    ).wait_for(timeout=10000)
                except Exception:
                    import logging as _logging

                    _logging.getLogger(__name__).warning(
                        "Band reservation inspect: '글쓰기' button timeout (logged_in=False)"
                    )
                    return {"logged_in": False, "reserved_count": None, "remaining": None,
                            "reserved_posts": [], "checked_at": checked_at}
                reserved = page.get_by_role("link", name=re.compile("예약된 게시글"))
                count = 0
                posts: list[dict[str, str]] = []
                if reserved.count():
                    match = re.search(r"(\d+)\s*$", reserved.inner_text())
                    if not match:
                        raise RuntimeError("예약글 개수를 확인하지 못했습니다.")
                    count = min(30, max(0, int(match.group(1))))
                    if count:
                        reserved.click()
                        page.get_by_role("main").get_by_role(
                            "heading", name=re.compile(r"예약글")
                        ).wait_for(timeout=15000)
                        rows = page.get_by_role("main").get_by_role("list").locator("li")
                        rows.first.wait_for(timeout=15000)
                        extracted = page.evaluate(
                            """() => {
                                const main = document.querySelector('main, [role="main"]') || document;
                                const list = main.querySelector('ul, ol, [role="list"]');
                                const items = list ? Array.from(list.querySelectorAll(':scope > li')) : [];
                                return items.slice(0, 30).map(row => {
                                    const titleEl = row.querySelector('.title, time, .date, .schedule');
                                    const scheduled_at = titleEl ? (titleEl.innerText || '').trim() : '';
                                    const textEl = row.querySelector('.contentWrap .text, .content, .body, p');
                                    let summary = textEl ? (textEl.innerText || '').trim() : '';
                                    if (!summary) {
                                        const full = (row.innerText || '').trim();
                                        summary = scheduled_at ? full.replace(scheduled_at, '').trim() : full;
                                    }
                                    return {
                                        scheduled_at: scheduled_at.slice(0, 120),
                                        summary: summary.replace(/\\s+/g, ' ').trim().slice(0, 300),
                                    };
                                });
                            }"""
                        )
                        if isinstance(extracted, list):
                            posts = [
                                {
                                    "scheduled_at": str(it.get("scheduled_at") or ""),
                                    "summary": str(it.get("summary") or "")[:300],
                                }
                                for it in extracted
                                if isinstance(it, dict)
                            ]
                return {"logged_in": True, "reserved_count": count,
                        "remaining": max(0, 30 - count), "reserved_posts": posts,
                        "checked_at": checked_at}
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    finally:
        session.close()


def check_capacity(session, *, background: bool = False):
    """Read account-specific reservation count; always release work Chrome."""
    info = inspect_account_reservations(session, background=background)
    if not info["logged_in"]:
        raise RuntimeError("밴드 로그인이 필요합니다.")
    return info["remaining"]


class BandBatch:
    def __init__(self, accounts_store, accounts, journal, *, publisher=BandPublisher,
                 inventory_store: BandInventoryStore | None = None):
        self.store, self.accounts, self.journal = accounts_store, accounts, journal
        self.publisher = publisher
        self.inventory_store = inventory_store or BandInventoryStore(
            Path(accounts_store.root) / "band_inventory.json"
        )

    def run(self, jobs, *, submit=True, selected_id=None, cancel_token=None,
            progress_callback=None, log_callback=None, background: bool = False):
        jobs[:] = archive_completed(self.journal, jobs)
        completed = 0
        messages = []
        self.inventory_store.refresh_expirations()
        missing_uids = any(not job.item_uid for job in jobs)
        self.inventory_store.sync_from_jobs(jobs)
        if missing_uids:
            save_jobs(self.journal, jobs)
        v3_ledger_jobs = any(
            isinstance(getattr(job, "catalog_data", None), dict)
            and bool(job.catalog_data.get("nnos_sku_id"))
            for job in jobs
        )
        if not v3_ledger_jobs:
            active_uids = {item.item_uid for item in self.inventory_store.all_items()
                           if item.status == "ACTIVE"}
            removed = [job for job in jobs if job.item_uid not in active_uids]
            if removed:
                jobs[:] = [job for job in jobs if job.item_uid in active_uids]
                save_jobs(self.journal, jobs)
                messages.append(f"판매완료/14일 폐기 상품 {len(removed)}벌을 예약 대기열에서 제외했습니다.")
                if log_callback:
                    log_callback(messages[-1])
        total = max(1, len(jobs))
        account_ids = {account.id for account in self.accounts if account.enabled}
        for account in self.accounts:
            if not account.enabled or (cancel_token and cancel_token.is_cancelled):
                continue
            eligible = [
                job
                for job in jobs
                if job.status == "대기"
                and not job.analysis_required
                and (submit or job.id == selected_id)
                and (not job.account_id or job.account_id == account.id or job.account_id not in account_ids)
            ]
            if not eligible:
                continue
            pending: list = []
            for job in eligible:
                if len(pending) >= (30 if submit else 1):
                    break
                try:
                    job.validate()
                    pending.append(job)
                except Exception as exc:
                    job.status = "실패"
                    job.detail = str(exc)
                    messages.append(f"{account.name}: {job.detail}")
            if not pending:
                save_jobs(self.journal, jobs)
                continue
            session = self.store.session(account)
            with acquire_global_chrome_lock():
                try:
                    if log_callback:
                        log_callback(f"{account.name}: 밴드 전용 크롬 연결 중 ({len(pending)}건)...")
                    session.open(background=background)
                    # Publisher accepts only <=30 pending jobs, while its journal retains all overflow.
                    active = {job.id for job in pending}
                    for job in jobs:
                        if job.status == "대기" and job.id not in active:
                            job.status = "이번 계정 제외"
                    def finished(job):
                        nonlocal completed
                        try:
                            self.inventory_store.record_posted(job, post_url_or_key=job.post_key)
                        except Exception as exc:
                            warning = f"{job.content.splitlines()[0] if job.content else job.id}: 인벤토리 노출 이력 저장 실패 · {exc}"
                            messages.append(warning)
                            if log_callback:
                                log_callback(warning)
                        completed += 1
                        jobs[:] = archive_completed(self.journal, jobs)
                        if progress_callback:
                            progress_callback(completed * 100 // total)
                    for job in pending:
                        job.account_id = account.id
                    if log_callback:
                        log_callback(f"{account.name}: 밴드 예약 업로드 진행 중 ({len(pending)}건)...")
                    result = self.publisher(session).run(jobs, submit=submit, journal=self.journal,
                        cancel_token=cancel_token, on_completed=finished)
                    account.logged_in = True
                    account.remaining = result.get("remaining")
                    if result.get("remaining") is not None:
                        account.reserved_count = max(0, 30 - int(result["remaining"]))
                    account.detail = "예약 한도 도달" if result.get("capacity_full") else "작업 종료 · 여유 재확인 가능"
                    if not submit:
                        completed += result["completed"]
                    if any(job.status == "확인 필요" for job in pending):
                        break
                    if result.get("capacity_full"):
                        for job in pending:
                            if job.status == "대기":
                                job.account_id = ""
                        messages.append(f"{account.name}: 예약 한도 도달, 다음 계정으로 이동")
                except Exception as exc:
                    account.detail = f"연결 확인 필요: {exc}"
                    messages.append(f"{account.name}: {exc}")
                    if any(job.status in ("작성 중", "저장 중", "확인 필요", "완료") for job in pending):
                        # A journal/receipt error after submitting must never rotate that job.
                        break
                finally:
                    for job in jobs:
                        if job.status == "이번 계정 제외":
                            job.status = "대기"
                    save_jobs(self.journal, jobs)
                    try:
                        session.close()
                    finally:
                        self.store.save(self.accounts)
            if not submit:
                break
        return {"jobs": jobs, "completed": completed, "submit": submit, "messages": messages}
