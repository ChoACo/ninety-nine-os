"""Zero-Qt remote Naver Band login via 8-digit one-time number (OTP) or QR code (PR-134)."""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

logger = logging.getLogger(__name__)

_NAVER_LOGIN_BASE = "https://nid.naver.com/nidlogin.login"
_BAND_HOME_URL = "https://band.us/feed"
_BAND_LOGIN_URL = "https://auth.band.us/login_page?next_url=https%3A%2F%2Fband.us%2Ffeed"


def _naver_login_url(mode: str = "otp") -> str:
    norm = "qrcode" if str(mode or "").strip().lower() in {"qr", "qrcode"} else "number"
    next_enc = quote(_BAND_LOGIN_URL, safe="")
    return f"{_NAVER_LOGIN_BASE}?mode={norm}&url={next_enc}"


def _is_band_logged_in_url(url: str) -> bool:
    from urllib.parse import urlsplit

    parsed = urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower().rstrip("/")
    if host not in {"band.us", "www.band.us"}:
        return False
    if "login" in path or "auth" in path:
        return False
    # Unauthenticated visitors are redirected to band.us/ or band.us/home or /discover.
    return path == "/feed" or path.startswith(("/feed/", "/band/", "/my", "/settings"))


def _is_band_logged_in_page(page: Any) -> bool:
    """Verify real Band authentication using URL path + absence of login CTA + session cookies."""
    cur_url = str(getattr(page, "url", "") or "")
    if not _is_band_logged_in_url(cur_url):
        return False
    # Reject if Band rendered an unauthenticated login button on the page.
    for login_sel in (
        "a[href*='auth.band.us/login']",
        "a[href*='/login_page']",
        "button:has-text('로그인')",
    ):
        try:
            loc = page.locator(login_sel).first
            if loc.count() > 0 and loc.is_visible(timeout=250):
                return False
        except Exception:
            continue
    # Verify cookies when context.cookies() is available (real Playwright page).
    ctx = getattr(page, "context", None)
    cookies_fn = getattr(ctx, "cookies", None) if ctx is not None else None
    if callable(cookies_fn):
        try:
            cookies = cookies_fn() or []
            if cookies:
                cookie_names = {str(c.get("name") or "") for c in cookies if isinstance(c, dict)}
                has_auth_cookie = bool(
                    cookie_names
                    & {
                        "NID_AUT",
                        "NID_SES",
                        "band_session",
                        "BAND_SESSION",
                        "user_no",
                        "b_s",
                        "B_S",
                    }
                ) or any("band" in n.lower() and "auth" in n.lower() for n in cookie_names)
                if not has_auth_cookie:
                    return False
        except Exception:
            pass
    return True



def _account_label(account: Any) -> str:
    return str(
        getattr(account, "name", "") or getattr(account, "label", "") or getattr(account, "id", "")
    ).strip() or "계정"


def _sanitize_otp(code: str) -> str:
    digits = re.sub(r"\D+", "", str(code or ""))
    if len(digits) != 8:
        raise ValueError("네이버 일회용 번호 8자리 숫자를 정확히 입력해 주세요.")
    return digits


class BandRemoteLoginManager:
    """Drives per-account dedicated Band Chrome profiles over CDP for remote login."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def _resolve_account_session(self, band_root: Path, account_id: str) -> tuple[Any, Any]:
        from nnos.channels.band.shell_band.band_accounts import BandAccounts

        accounts_mgr = BandAccounts(band_root)
        accounts = accounts_mgr.load()
        target_id = str(account_id or "default").strip() or "default"
        matched = next((a for a in accounts if a.id == target_id), None)
        if matched is None:
            raise KeyError(f"Unknown band account slot: {target_id}")
        session = accounts_mgr.session(matched)
        return matched, session

    @staticmethod
    def _capture_screenshot_data_url(page: Any) -> str:
        try:
            raw = page.screenshot(type="jpeg", quality=72, full_page=False)
            b64 = base64.b64encode(raw).decode("ascii")
            return f"data:image/jpeg;base64,{b64}"
        except Exception as exc:
            logger.debug("Remote login screenshot capture failed: %s", exc)
            return ""

    @staticmethod
    def _try_click_qr_create_button(page: Any) -> bool:
        """Click Naver's green 'QR 코드 만들기' button if shown on the QR login screen."""
        for sel in (
            "button:has-text('QR 코드 만들기')",
            "a:has-text('QR 코드 만들기')",
            "button:has-text('QR코드 만들기')",
            "a:has-text('QR코드 만들기')",
            "button#qrcode_create",
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=500):
                    loc.click(timeout=1500)
                    page.wait_for_timeout(1000)
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _ensure_naver_tab(page: Any, norm_mode: str) -> None:
        selectors = (
            (
                "#qrcode",
                "a#qrcode",
                "li.menu_item a[href*='qrcode']",
                "a[href*='mode=qrcode']",
                "a:has-text('QR 코드 로그인')",
                "a:has-text('QR 코드')",
                "button:has-text('QR 코드')",
                "a:has-text('QR코드')",
            )
            if norm_mode == "qr"
            else (
                "#ones",
                "a#ones",
                "li.menu_item a[href*='number']",
                "a[href*='mode=number']",
                "a:has-text('일회용 번호')",
                "a:has-text('일회용')",
            )
        )
        for sel in selectors:
            try:
                tab = page.locator(sel).first
                if tab.count() > 0 and tab.is_visible(timeout=500):
                    tab.click(timeout=1500)
                    page.wait_for_timeout(700)
                    if norm_mode == "qr":
                        BandRemoteLoginManager._try_click_qr_create_button(page)
                    return
            except Exception:
                continue

    @staticmethod
    def _extract_qr_confirm_number(page: Any) -> str:
        """Extract Naver QR 2-digit confirmation number if displayed on nid.naver.com."""
        selectors = (
            "#qrcode_number",
            ".qr_number",
            ".qrcode_number",
            "span.num",
            "em.num",
            "strong.num",
            "[class*='qr'] strong",
            "[class*='qr'] em",
        )
        for sel in selectors:
            try:
                loc = page.locator(sel)
                cnt = min(loc.count(), 4)
                for idx in range(cnt):
                    node = loc.nth(idx)
                    if not node.is_visible(timeout=200):
                        continue
                    txt = str(node.inner_text(timeout=300) or "").strip()
                    m = re.fullmatch(r"\d{2}", txt)
                    if m:
                        return m.group(0)
            except Exception:
                continue
        return ""

    @staticmethod
    def _try_auto_register_device(page: Any) -> bool:
        """Click Naver's '새로운 기기 등록 / 등록' button if shown after login."""
        selectors = (
            "#new\\.save",
            "a#new\\.save",
            "button#new\\.save",
            "span.btn_upload a",
            "a:has-text('등록')",
            "button:has-text('등록')",
        )
        url = str(getattr(page, "url", "") or "").lower()
        if "device" not in url and "new_device" not in url and "finalize" not in url:
            return False
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=400):
                    loc.click(timeout=1500)
                    page.wait_for_timeout(1200)
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _try_click_naver_on_band_auth(page: Any) -> bool:
        """If Band auth page is shown, click '네이버로 로그인' to reach nid.naver.com."""
        url = str(getattr(page, "url", "") or "").lower()
        if "auth.band.us" not in url:
            return False
        for sel in (
            "a.uBtn.-naver",
            "a[href*='naver']",
            "button:has-text('네이버')",
            "a:has-text('네이버')",
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=500):
                    loc.click(timeout=2000)
                    page.wait_for_timeout(1200)
                    return True
            except Exception:
                continue
        return False


    @staticmethod
    def _mark_account_logged_in(band_root: Path, account_id: str) -> None:
        try:
            from nnos.channels.band.shell_band.band_accounts import BandAccounts
            from nnos.domain.entities import kst_now

            mgr = BandAccounts(band_root)
            accounts = mgr.load()
            changed = False
            for acc in accounts:
                if acc.id == account_id:
                    acc.logged_in = True
                    acc.checked_at = kst_now().isoformat(timespec="seconds")
                    changed = True
            if changed:
                mgr.save(accounts)
        except Exception as exc:
            logger.debug("Remote login accounts.json update skipped: %s", exc)

    def _with_cdp_page(
        self,
        band_root: Path,
        account_id: str,
        fn: Any,
    ) -> dict[str, Any]:
        with self._lock:
            account, session = self._resolve_account_session(band_root, account_id)
            status = session.open(background=True)
            cdp_url = str(status.get("cdp_url") or "").strip()
            if not cdp_url:
                port = status.get("port")
                if port:
                    cdp_url = f"http://127.0.0.1:{port}"
            if not cdp_url:
                profile_dir = getattr(session, "profile", None)
                if profile_dir is not None:
                    dt_file = Path(profile_dir) / "DevToolsActivePort"
                    if dt_file.is_file():
                        lines = dt_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                        if lines and lines[0].strip().isdigit():
                            cdp_url = f"http://127.0.0.1:{lines[0].strip()}"
            if not cdp_url:
                raise RuntimeError("전용 크롬 CDP 주소를 찾지 못했습니다.")

            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp_url, timeout=15_000)
                try:
                    context = browser.contexts[0] if browser.contexts else browser.new_context()
                    page = context.pages[0] if context.pages else context.new_page()
                    page.set_viewport_size({"width": 520, "height": 740})
                    result = fn(account, page)
                    if isinstance(result, dict) and result.get("logged_in"):
                        self._mark_account_logged_in(band_root, account.id)
                    return result
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass

    def start_login(
        self,
        band_root: Path,
        account_id: str,
        *,
        mode: str = "qr",
    ) -> dict[str, Any]:
        norm_mode = "qr" if str(mode or "").strip().lower() in {"qr", "qrcode"} else "otp"

        def _run(account: Any, page: Any) -> dict[str, Any]:
            # First check if already logged into band.us
            try:
                page.goto(_BAND_HOME_URL, wait_until="domcontentloaded", timeout=15_000)
                page.wait_for_timeout(1200)
            except Exception as exc:
                logger.debug("Initial band.us check warning: %s", exc)
            if _is_band_logged_in_page(page):
                return {
                    "ok": True,
                    "account_id": account.id,
                    "label": _account_label(account),
                    "mode": norm_mode,
                    "logged_in": True,
                    "url": str(page.url),
                    "screenshot_data_url": self._capture_screenshot_data_url(page),
                    "message": "이미 네이버밴드에 로그인된 상태입니다.",
                }

            # Prefer official Band -> Naver OAuth login so QR/OTP redirects straight into band.us
            if "nid.naver.com" not in str(page.url or "").lower():
                if "auth.band.us" not in str(page.url or "").lower():
                    page.goto(_BAND_LOGIN_URL, wait_until="domcontentloaded", timeout=20_000)
                    page.wait_for_timeout(900)
                if self._try_click_naver_on_band_auth(page):
                    page.wait_for_timeout(1400)

            if "nid.naver.com" not in str(page.url or "").lower():
                page.goto(
                    _naver_login_url(norm_mode), wait_until="domcontentloaded", timeout=20_000
                )
                page.wait_for_timeout(1000)

            self._ensure_naver_tab(page, norm_mode)
            if norm_mode == "qr":
                self._try_click_qr_create_button(page)
            page.wait_for_timeout(600)
            qr_number = self._extract_qr_confirm_number(page) if norm_mode == "qr" else ""
            return {
                "ok": True,
                "account_id": account.id,
                "label": _account_label(account),
                "mode": norm_mode,
                "logged_in": _is_band_logged_in_page(page),
                "qr_number": qr_number,
                "url": str(page.url),
                "screenshot_data_url": self._capture_screenshot_data_url(page),
                "message": (
                    "네이버 앱에서 생성한 일회용 번호 8자리를 입력하세요."
                    if norm_mode == "otp"
                    else (
                        f"QR 스캔 후 확인 번호 [{qr_number}]를 눌러주세요. (자동 감지 중)"
                        if qr_number
                        else "네이버 앱으로 QR 스캔 후 2자리 번호를 눌러주세요. (자동 감지 중)"
                    )
                ),
            }

        return self._with_cdp_page(band_root, account_id, _run)

    def submit_otp(
        self,
        band_root: Path,
        account_id: str,
        otp_code: str,
    ) -> dict[str, Any]:
        digits = _sanitize_otp(otp_code)

        def _run(account: Any, page: Any) -> dict[str, Any]:
            if "nid.naver.com" not in str(page.url or "").lower():
                page.goto(_naver_login_url("otp"), wait_until="domcontentloaded", timeout=20_000)
                page.wait_for_timeout(1000)

            # Ensure one-time number tab is active
            for tab_sel in ("#ones", "a#ones", "li.menu_item a[href*='number']"):
                try:
                    tab = page.locator(tab_sel).first
                    if tab.count() > 0 and tab.is_visible(timeout=400):
                        tab.click(timeout=1000)
                        page.wait_for_timeout(400)
                        break
                except Exception:
                    continue

            filled = False
            for inp_sel in ("input#disposable", "input[name='key']", "input[type='tel']"):
                try:
                    inp = page.locator(inp_sel).first
                    if inp.count() > 0 and inp.is_visible(timeout=800):
                        inp.fill("")
                        inp.fill(digits)
                        filled = True
                        break
                except Exception:
                    continue
            if not filled:
                return {
                    "ok": False,
                    "account_id": account.id,
                    "label": _account_label(account),
                    "logged_in": False,
                    "url": str(page.url),
                    "screenshot_data_url": self._capture_screenshot_data_url(page),
                    "message": "일회용 번호 입력칸을 찾지 못했습니다. 화면을 확인해 주세요.",
                }

            submitted = False
            for btn_sel in ("button#log\\.otn", "button#otnlog\\.login", "button[type='submit']"):
                try:
                    btn = page.locator(btn_sel).first
                    if btn.count() > 0 and btn.is_visible(timeout=800):
                        btn.click(timeout=2000)
                        submitted = True
                        break
                except Exception:
                    continue
            if not submitted:
                page.keyboard.press("Enter")

            # Wait up to 8 seconds for redirect / new-device prompt / band.us auth
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                page.wait_for_timeout(800)
                self._try_auto_register_device(page)
                self._try_click_naver_on_band_auth(page)
                self._try_click_qr_create_button(page)
                if _is_band_logged_in_page(page):
                    break

            cur_url = str(page.url or "").lower()
            if not _is_band_logged_in_page(page) and "nid.naver.com" not in cur_url:
                try:
                    page.goto(_BAND_HOME_URL, wait_until="domcontentloaded", timeout=15_000)
                    page.wait_for_timeout(1200)
                except Exception:
                    pass

            logged_in = _is_band_logged_in_page(page)
            return {
                "ok": logged_in,
                "account_id": account.id,
                "label": _account_label(account),
                "logged_in": logged_in,
                "url": str(page.url),
                "screenshot_data_url": self._capture_screenshot_data_url(page),
                "message": (
                    "로그인 완료! 전용 크롬 프로필에 세션이 영구 저장되었습니다."
                    if logged_in
                    else "추가 인증(보안문자·번호 만료 등)이 필요합니다. 아래 화면을 확인하세요."
                ),
            }

        return self._with_cdp_page(band_root, account_id, _run)

    def poll_status(
        self,
        band_root: Path,
        account_id: str,
        *,
        switch_mode: str = "",
    ) -> dict[str, Any]:
        norm_switch = str(switch_mode or "").strip().lower()

        def _run(account: Any, page: Any) -> dict[str, Any]:
            if norm_switch in {"otp", "qr", "qrcode"}:
                page.goto(
                    _naver_login_url(norm_switch),
                    wait_until="domcontentloaded",
                    timeout=20_000,
                )
                page.wait_for_timeout(1000)
            else:
                self._try_auto_register_device(page)
                self._try_click_naver_on_band_auth(page)
                cur_low = str(page.url or "").lower()
                if (
                    not _is_band_logged_in_page(page)
                    and "nid.naver.com" not in cur_low
                    and "auth.band.us" not in cur_low
                ):
                    try:
                        page.goto(_BAND_HOME_URL, wait_until="domcontentloaded", timeout=12_000)
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass

            logged_in = _is_band_logged_in_page(page)
            qr_number = "" if logged_in else self._extract_qr_confirm_number(page)
            return {
                "ok": True,
                "account_id": account.id,
                "label": _account_label(account),
                "logged_in": logged_in,
                "qr_number": qr_number,
                "url": str(page.url),
                "screenshot_data_url": self._capture_screenshot_data_url(page),
                "message": (
                    "로그인 완료! 전용 크롬 프로필에 세션이 영구 저장되었습니다."
                    if logged_in
                    else "로그인 대기 중입니다."
                ),
            }

        return self._with_cdp_page(band_root, account_id, _run)


__all__ = ["BandRemoteLoginManager"]
