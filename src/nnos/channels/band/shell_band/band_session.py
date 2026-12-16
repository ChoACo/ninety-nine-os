"""Dedicated Chrome profile; never attach to the user's ordinary Chrome."""
from __future__ import annotations
import logging

from contextlib import contextmanager
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from nnos.transports.chrome_guard import (
    LIGHTWEIGHT_AUTOMATION_FLAGS,
    acquire_global_chrome_lock,
)

from ._profile_bridge import app_data_root

logger = logging.getLogger(__name__)


DEFAULT_BAND_URL = "https://www.band.us/band/72376285/post"
BAND_PERMISSION_PATH_MARKER = "/setting/member-permission"
_LAST_BACKGROUND_BY_PROFILE: dict[str, bool] = {}
_TAB_PRUNE_LOCK = threading.Lock()
_TAB_PRUNE_SUPPRESS_COUNT = 0


def is_band_tab_pruning_suppressed() -> bool:
    """Return True while a multi-tab BAND scan is actively using sibling tabs."""
    with _TAB_PRUNE_LOCK:
        return _TAB_PRUNE_SUPPRESS_COUNT > 0


@contextmanager
def suppress_band_tab_pruning():
    """Temporarily suspend automatic closing of extra BAND tabs across threads."""
    global _TAB_PRUNE_SUPPRESS_COUNT
    with _TAB_PRUNE_LOCK:
        _TAB_PRUNE_SUPPRESS_COUNT += 1
    try:
        yield
    finally:
        with _TAB_PRUNE_LOCK:
            _TAB_PRUNE_SUPPRESS_COUNT = max(0, _TAB_PRUNE_SUPPRESS_COUNT - 1)


def is_band_page_url(url: str) -> bool:
    host = (urlsplit(str(url or "")).hostname or "").lower()
    return host in {"band.us", "www.band.us"}


def is_band_permission_page_url(url: str) -> bool:
    """Return True when ``url`` is the pinned 21:00 comment-permission tab."""
    return is_band_page_url(url) and BAND_PERMISSION_PATH_MARKER in str(url or "").lower()


def _is_blank_page_url(url: str) -> bool:
    raw = str(url or "").strip().lower()
    return not raw or raw.startswith(("about:blank", "chrome://newtab", "chrome://new-tab-page"))


def acquire_band_page(context, target_url: str = DEFAULT_BAND_URL):
    """Acquire a BAND tab while keeping the 21:00 permission tab strictly isolated."""
    normalized_target = target_url.split("#", 1)[0].rstrip("/")
    pages = [p for p in getattr(context, "pages", []) if not p.is_closed()]
    if is_band_permission_page_url(target_url):
        # Dedicated pinned tab for 21:00 close / 21:30 reopen: never steal or close sibling tabs.
        primary = next(
            (p for p in pages if is_band_permission_page_url(getattr(p, "url", ""))),
            None,
        )
        if primary is None:
            primary = context.new_page()
        return primary

    non_permission_pages = [
        p for p in pages if not is_band_permission_page_url(getattr(p, "url", ""))
    ]
    primary = (
        next(
            (
                p
                for p in non_permission_pages
                if p.url.split("#", 1)[0].rstrip("/") == normalized_target
            ),
            None,
        )
        or next((p for p in non_permission_pages if is_band_page_url(p.url)), None)
        or next((p for p in non_permission_pages if _is_blank_page_url(p.url)), None)
    )
    if primary is None:
        primary = context.new_page()
    if not is_band_tab_pruning_suppressed():
        for other in non_permission_pages:
            if other is primary:
                continue
            if is_band_page_url(other.url) or _is_blank_page_url(other.url):
                try:
                    other.close()
                except Exception as _exc:
                    logger.debug("band_session ignored error: %s", _exc)
    return primary


class BandSession:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or app_data_root() / "band" / "default"
        self.profile = self.root / "chrome-profile"
        self._opener = build_opener(ProxyHandler({}))
        self._profile_key = str(self.profile.resolve(strict=False))
        self._mode_marker = self.profile / ".nnos_chrome_mode"
        self._last_background: bool | None = _LAST_BACKGROUND_BY_PROFILE.get(
            self._profile_key
        )
        if self._last_background is None:
            self._last_background = self._read_persisted_mode()

    def _read_persisted_mode(self) -> bool | None:
        try:
            raw = self._mode_marker.read_text(encoding="utf-8").strip().lower()
        except OSError:
            return None
        if raw == "background":
            return True
        if raw == "foreground":
            return False
        return None

    def _write_persisted_mode(self, background: bool) -> None:
        try:
            self.profile.mkdir(parents=True, exist_ok=True)
            self._mode_marker.write_text(
                "background" if background else "foreground",
                encoding="utf-8",
            )
        except OSError as _exc:
            logger.debug("band_session ignored error: %s", _exc)

    def _clear_persisted_mode(self) -> None:
        try:
            self._mode_marker.unlink(missing_ok=True)
        except OSError as _exc:
            logger.debug("band_session ignored error: %s", _exc)

    def _read(self, port: int, route: str):
        with self._opener.open(f"http://127.0.0.1:{port}{route}", timeout=1) as response:
            return json.load(response)

    def status(self) -> dict:
        try:
            lines = (self.profile / "DevToolsActivePort").read_text().splitlines()
            port = int(lines[0])
            if not 1 <= port <= 65535 or not lines[1].startswith("/devtools/browser/"):
                raise ValueError("Invalid Chrome endpoint")
            version = self._read(port, "/json/version")
            if version["webSocketDebuggerUrl"].split(str(port), 1)[-1] != lines[1]:
                raise ValueError("Chrome session identity changed")
            pages = self._read(port, "/json/list")
            target = next((page for page in pages if page.get("type") == "page"
                           and page.get("url", "").split("#")[0] == DEFAULT_BAND_URL), None)
            ua = f"{version.get('User-Agent', '')} {version.get('Browser', '')}".lower()
            is_headless = "headlesschrome" in ua
            page_urls = [
                str(page.get("url", "") or "").lower()
                for page in pages
                if page.get("type") == "page"
            ]
            auth_markers = (
                "auth.band.us",
                "/login",
                "nid.naver.com",
                "accounts.kakao.com",
                "kauth.kakao.com",
            )
            auth_wall = any(any(m in url for m in auth_markers) for url in page_urls)
            logged_in_page = (not auth_wall) and any(
                is_band_page_url(url) and "/band/" in url for url in page_urls
            )
            permission_tab_ready = any(
                is_band_permission_page_url(url) for url in page_urls
            )
            open_band_tabs = sum(1 for url in page_urls if is_band_page_url(url))
            return {
                "connected": True,
                "target_ready": target is not None,
                "permission_tab_ready": permission_tab_ready,
                "open_band_tabs": open_band_tabs,
                "headless": is_headless,
                "auth_wall": auth_wall,
                "logged_in_page": logged_in_page,
                "endpoint": f"http://127.0.0.1:{port}",
                "profile": str(self.profile),
                "target_id": target.get("id") if target else None,
            }
        except (OSError, ValueError, KeyError, IndexError):
            return {
                "connected": False,
                "target_ready": False,
                "permission_tab_ready": False,
                "open_band_tabs": 0,
                "profile": str(self.profile),
            }

    def ensure_permission_tab(
        self,
        permission_url: str = "https://www.band.us/band/72376285/setting/member-permission",
    ) -> dict:
        """Keep the dedicated 21:00 comment-permission tab alive without closing sibling tabs."""
        state = self.status()
        if not state.get("connected"):
            return {"ok": False, "permission_tab_ready": False, "detail": "not_connected"}
        if state.get("auth_wall") or not state.get("logged_in_page"):
            return {"ok": False, "permission_tab_ready": False, "detail": "auth_required"}
        if state.get("permission_tab_ready"):
            return {"ok": True, "permission_tab_ready": True, "detail": "already_ready"}
        from playwright.sync_api import sync_playwright

        try:
            with suppress_band_tab_pruning(), sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(state["endpoint"])
                try:
                    page = acquire_band_page(browser.contexts[0], permission_url)
                    page.set_default_timeout(15_000)
                    if not is_band_permission_page_url(getattr(page, "url", "")):
                        page.goto(permission_url, wait_until="domcontentloaded")
                finally:
                    browser.close()
            return {"ok": True, "permission_tab_ready": True, "detail": "restored"}
        except Exception as exc:
            logger.debug("ensure_permission_tab failed: %s", exc)
            return {"ok": False, "permission_tab_ready": False, "detail": str(exc)}

    def _prune_extra_http_tabs(self, port: int, pages: list[dict]) -> None:
        if is_band_tab_pruning_suppressed():
            return
        page_targets = [p for p in pages if p.get("type") == "page"]
        # Never prune the pinned 21:00 comment-permission tab.
        band_targets = [
            p
            for p in page_targets
            if is_band_page_url(p.get("url", ""))
            and not is_band_permission_page_url(p.get("url", ""))
        ]
        if len(band_targets) <= 1:
            return
        keep = next(
            (p for p in band_targets if p.get("url", "").split("#", 1)[0].rstrip("/")
             == DEFAULT_BAND_URL.rstrip("/")),
            band_targets[0],
        )
        for target in page_targets:
            target_url = str(target.get("url", "") or "").lower()
            if (
                target is keep
                or is_band_permission_page_url(target_url)
                or "/my/post" in target_url
            ):
                continue
            if target in band_targets or _is_blank_page_url(target.get("url", "")):
                target_id = target.get("id")
                if target_id:
                    try:
                        self._opener.open(
                            f"http://127.0.0.1:{port}/json/close/{target_id}", timeout=1
                        ).close()
                    except Exception as _exc:
                        logger.debug("band_session ignored error: %s", _exc)

    @staticmethod
    def chrome_path() -> Path:
        for base in (os.getenv("PROGRAMFILES", ""), os.getenv("PROGRAMFILES(X86)", ""),
                     os.getenv("LOCALAPPDATA", "")):
            if base:
                candidate = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if candidate.is_file():
                    return candidate
        raise RuntimeError("Google Chrome을 설치한 뒤 다시 시도해 주세요.")

    def close(self) -> None:
        current = self.status()
        if not current["connected"]:
            self._last_background = None
            _LAST_BACKGROUND_BY_PROFILE.pop(self._profile_key, None)
            self._clear_persisted_mode()
            return
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(current["endpoint"])
                cdp = browser.new_browser_cdp_session()
                try:
                    cdp.send("Storage.getCookies")
                except Exception as _exc:
                    logger.debug("band_session ignored error: %s", _exc)
                try:
                    cdp.send("Browser.close")
                except Exception as _exc:
                    logger.debug("band_session ignored error: %s", _exc)
        except Exception as _exc:
            logger.debug("band_session ignored error: %s", _exc)
        lock_files = ("SingletonLock", "SingletonCookie", "lockfile")
        deadline = time.monotonic() + 5.0
        killed = False
        while True:
            if not self.status()["connected"] and not any(
                (self.profile / name).exists() for name in lock_files
            ):
                time.sleep(0.2)
                self._last_background = None
                _LAST_BACKGROUND_BY_PROFILE.pop(self._profile_key, None)
                self._clear_persisted_mode()
                return
            if not killed and time.monotonic() >= deadline:
                self._force_terminate_profile_chrome()
                killed = True
            if killed and time.monotonic() >= deadline + 2.0:
                break
            time.sleep(0.1)
        if not self.status()["connected"]:
            for name in (*lock_files, "DevToolsActivePort"):
                try:
                    (self.profile / name).unlink(missing_ok=True)
                except OSError as _exc:
                    logger.debug("band_session ignored error: %s", _exc)
            self._last_background = None
            _LAST_BACKGROUND_BY_PROFILE.pop(self._profile_key, None)
            self._clear_persisted_mode()
            return
        raise RuntimeError("전용 크롬 종료를 확인하지 못했습니다.")

    def _force_terminate_profile_chrome(self) -> None:
        """Kill only Chrome processes bound to this exact user-data-dir on Windows."""
        if os.name != "nt":
            return
        profile_str = str(self.profile.resolve(strict=False)).replace("'", "''")
        ps_cmd = (
            "$target = '" + profile_str + "'; "
            'Get-CimInstance Win32_Process -Filter "Name=\'chrome.exe\'" '
            "| Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($target, "
            "[System.StringComparison]::OrdinalIgnoreCase) -ge 0 } "
            "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                check=False,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as _exc:
            logger.debug("band_session ignored error: %s", _exc)

    def open(self, *, background: bool = False) -> dict:
        current = self.status()
        running_background = (
            self._last_background
            if self._last_background is not None
            else self._read_persisted_mode()
        )
        if running_background is None and current.get("connected") and "headless" in current:
            running_background = bool(current["headless"])
        if current["connected"] and (
            (running_background is not None and running_background != bool(background))
            or (background and not current["target_ready"])
        ):
            self.close()
            current = self.status()
        if current["connected"] and (current["target_ready"] or not background):
            self._last_background = bool(background)
            _LAST_BACKGROUND_BY_PROFILE[self._profile_key] = bool(background)
            self._write_persisted_mode(bool(background))
            return current
        chrome = self.chrome_path()
        self.profile.mkdir(parents=True, exist_ok=True)
        resolved_profile = str(self.profile.resolve())
        arguments = [str(chrome), f"--user-data-dir={resolved_profile}",
                     "--profile-directory=Default",
                      "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                      "--no-first-run", "--no-default-browser-check"]
        if background:
            arguments.extend(LIGHTWEIGHT_AUTOMATION_FLAGS)
        arguments.append(DEFAULT_BAND_URL)
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if background and os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(arguments, **popen_kwargs)
        for _ in range(50):
            result = self.status()
            if result["connected"]:
                self._last_background = bool(background)
                _LAST_BACKGROUND_BY_PROFILE[self._profile_key] = bool(background)
                self._write_persisted_mode(bool(background))
                return result
            time.sleep(0.2)
        raise RuntimeError("전용 크롬 연결을 확인하지 못했습니다. 밴드 전용 창을 닫고 다시 시도해 주세요.")

    @contextmanager
    def on_demand(self, *, background: bool = True):
        """Acquire global Chrome lock, launch on-demand, and always close in background mode."""
        with acquire_global_chrome_lock():
            state = self.open(background=background)
            try:
                yield state
            finally:
                if background:
                    try:
                        self.close()
                    except Exception as exc:
                        logger.warning("On-demand Chrome close failed, force-killing: %s", exc)
                        self._force_terminate_profile_chrome()
