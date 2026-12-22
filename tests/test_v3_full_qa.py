import os
import re
from datetime import datetime
import pytest
from playwright.sync_api import sync_playwright, Page

BASE_URL = os.getenv("OS_BASE_URL", "https://os.ninety-nine-vintage.store").rstrip("/")
ADMIN_TOKEN = os.getenv("OS_ADMIN_TOKEN", "")
PICKUP_TOKEN_99 = os.getenv("OS_PICKUP_TOKEN_99", "")
PICKUP_TOKEN_DAMINE = os.getenv("OS_PICKUP_TOKEN_DAMINE", "")

VIEWPORTS = {
    "mobile": {"width": 390, "height": 844},
    "tablet": {"width": 820, "height": 1180},
}

# (표시 이름, 정규식 패턴, 태블릿 좌측 아이콘 레일 순서)
ADMIN_TABS = [
    ("관제", r"^관제$|관제", 0),
    ("통합재고", r"통합재고|재고", 1),
    ("밴드", r"^밴드$|네이버\s*밴드", 2),
    ("로테이션", r"로테이션", 3),
    ("토큰·서버", r"토큰.*서버", 4),
]


def _attach_error_listeners(page: Page):
    errors = {"console": [], "page": [], "http": [], "favicon_404": []}

    page.on(
        "console",
        lambda msg: errors["console"].append(msg.text)
        if msg.type == "error"
        else None,
    )
    page.on("pageerror", lambda err: errors["page"].append(str(err)))

    def _on_response(res):
        if res.status >= 400:
            entry = f"{res.status} {res.url}"
            if "favicon" in res.url:
                errors["favicon_404"].append(entry)
            else:
                errors["http"].append(entry)

    page.on("response", _on_response)
    return errors


def _collect_network_errors(errors: dict, context: str) -> list[str]:
    issues = []
    if errors["page"]:
        issues.append(f"[{context}] PageError: {errors['page']}")
    if errors["http"]:
        issues.append(f"[{context}] HTTP 4xx/5xx: {errors['http']}")

    real_console = [
        msg
        for msg in errors["console"]
        if not (
            errors["favicon_404"]
            and not errors["http"]
            and "status of 404" in msg
        )
    ]
    if real_console:
        issues.append(f"[{context}] ConsoleError: {real_console}")
    return issues


def _check_horizontal_overflow(page: Page, context_name: str) -> str | None:
    metrics = page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
    )
    if metrics["scrollWidth"] > metrics["innerWidth"] + 2:
        return (
            f"[{context_name}] 가로 깨짐 발생: "
            f"scrollWidth={metrics['scrollWidth']} > innerWidth={metrics['innerWidth']}"
        )
    return None


def _is_admin_loaded(page: Page) -> bool:
    text = page.locator("body").inner_text()
    return any(k in text for k in ["나인티나인", "관제 대시보드", "관리자 마스터 토큰"])


def _open_admin(page: Page):
    assert ADMIN_TOKEN, "환경변수 OS_ADMIN_TOKEN이 설정되지 않았습니다."

    # 실제 Admin 경로(/admin)로 바로 접속
    page.goto(f"{BASE_URL}/admin?token={ADMIN_TOKEN}", wait_until="networkidle", timeout=30000)
    page.wait_for_timeout(1500)

    if not _is_admin_loaded(page):
        token_input = page.locator("input[type='password'], input[type='text'], input").first
        if token_input.is_visible():
            token_input.fill(ADMIN_TOKEN)
            token_input.press("Enter")
            page.wait_for_timeout(1500)

    assert _is_admin_loaded(page), (
        f"Admin 대시보드 진입 실패 (현재 URL: {page.url})\n"
        f"화면 텍스트 일부: {page.locator('body').inner_text()[:300]}"
    )


def _click_first_visible(locator) -> bool:
    for i in range(locator.count()):
        el = locator.nth(i)
        if el.is_visible():
            el.click()
            return True
    return False


def _click_admin_tab(page: Page, device: str, tab_name: str, pattern: str, sidebar_idx: int):
    # 1) title / aria-label이 있는 visible 버튼 우선 탐색
    by_attr = page.locator(
        f"button[title*='{tab_name}'], button[aria-label*='{tab_name}'], "
        f"a[title*='{tab_name}'], a[aria-label*='{tab_name}']"
    )
    if _click_first_visible(by_attr):
        page.wait_for_timeout(1500)
        return

    # 2) 텍스트 기반 visible 탭/버튼 탐색 (모바일 하단 바 등)
    by_text = page.locator("nav button, nav a, button, a, [role='tab']").filter(
        has_text=re.compile(pattern)
    )
    if _click_first_visible(by_text):
        page.wait_for_timeout(1500)
        return

    # 3) div/span으로 만들어진 하단 탭 대응
    raw_text = page.get_by_text(re.compile(pattern))
    if _click_first_visible(raw_text):
        page.wait_for_timeout(1500)
        return

    # 4) 태블릿 좌측 아이콘 전용 사이드바 좌표 기반 탐색 (x < 90, 99 로고 아래 y > 110)
    if device == "tablet":
        candidates = page.locator("aside button, aside a, nav button, nav a, button")
        rail_items = []
        for i in range(candidates.count()):
            el = candidates.nth(i)
            if not el.is_visible():
                continue
            box = el.bounding_box()
            if box and box["x"] < 90 and box["y"] > 110 and box["width"] < 80:
                rail_items.append((box["y"], el))
        rail_items.sort(key=lambda item: item[0])
        if len(rail_items) > sidebar_idx:
            rail_items[sidebar_idx][1].click()
            page.wait_for_timeout(1500)
            return

    pytest.fail(f"[{device}] '{tab_name}' 탭 버튼을 찾지 못했습니다. (URL: {page.url})")


# ==========================================
# 1. Admin 세션 전체 탭 스모크 & 반응형 QA
# ==========================================
@pytest.mark.parametrize("device", ["mobile", "tablet"])
def test_admin_all_tabs_no_errors_and_no_overflow(device):
    failures = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport=VIEWPORTS[device])
        page = context.new_page()
        errors = _attach_error_listeners(page)

        _open_admin(page)

        for tab_name, pattern, idx in ADMIN_TABS:
            _click_admin_tab(page, device, tab_name, pattern, idx)

            body_text = page.locator("body").inner_text()
            if "is not a function" in body_text:
                failures.append(f"[{device}/{tab_name}] JS 함수 누락 에러 노출됨 (authedUrl 등)")
            if "불러오기 실패" in body_text:
                failures.append(f"[{device}/{tab_name}] 데이터 불러오기 실패 토스트 노출됨")

            overflow_err = _check_horizontal_overflow(page, f"{device}/{tab_name}")
            if overflow_err:
                failures.append(overflow_err)

        browser.close()
        failures.extend(_collect_network_errors(errors, device))

    assert not failures, "\n" + "\n".join(failures)


# ==========================================
# 2. Pickup 세션 QA (나인티나인 / 다미네)
# ==========================================
@pytest.mark.parametrize(
    "store_name,token",
    [
        ("나인티나인", PICKUP_TOKEN_99),
        ("다미네", PICKUP_TOKEN_DAMINE),
    ],
)
def test_pickup_session_mobile_qa(store_name, token):
    if not token:
        pytest.skip(f"{store_name} 픽업 토큰 환경변수가 비어 있어 스킵합니다.")

    failures = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport=VIEWPORTS["mobile"])
        page = context.new_page()
        errors = _attach_error_listeners(page)

        page.goto(f"{BASE_URL}/pickup?token={token}", wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1200)

        body_text = page.locator("body").inner_text()
        if "불러오기 실패" in body_text:
            failures.append(f"[{store_name} 픽업] 로드 실패")
        if "is not a function" in body_text:
            failures.append(f"[{store_name} 픽업] JS 에러")

        overflow_err = _check_horizontal_overflow(page, f"pickup/{store_name}")
        if overflow_err:
            failures.append(overflow_err)

        browser.close()
        failures.extend(_collect_network_errors(errors, f"pickup/{store_name}"))

    assert not failures, "\n" + "\n".join(failures)


# ==========================================
# 3. 서버 핵심 동작 & 기존 버그 재발 방지 QA
# ==========================================
def test_server_health_backup_and_notification_dedup():
    failures = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport=VIEWPORTS["mobile"])
        page = context.new_page()
        _open_admin(page)

        # (A) 알림 폭주(99+) 및 21시 마감 중복 발송 검증
        alarm_btn = page.locator("button").filter(has_text=re.compile(r"알림|99\+"))
        if _click_first_visible(alarm_btn):
            page.wait_for_timeout(1000)
            history_text = page.locator("body").inner_text()
            closing_hits = re.findall(r"[다미네옷가게]\s*21시 마감 알림", history_text)
            today_str = datetime.now().strftime("%m-%d")
            today_hits = re.findall(
                rf"[다미네옷가게]\s*21시 마감 알림\s*{re.escape(today_str)}",
                history_text,
            )
            if len(closing_hits) > 2:
                failures.append(
                    f"다미네 21시 마감 알림 중복 누적 감지: 총 {len(closing_hits)}건 "
                    f"(오늘 {today_str}: {len(today_hits)}건)"
                )
            close_btn = page.locator("button").filter(has_text="닫기")
            _click_first_visible(close_btn)
            page.wait_for_timeout(500)