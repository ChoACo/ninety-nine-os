"""Sleep-resilient dedicated Chrome CDP transport consolidating Band/Bunjang/Fruits sessions.

Unifies the battle-tested session rules from ``ninety-nine-shell`` with v2.1 sleep recovery:
1. Dedicated ``--user-data-dir`` per channel+account, ``--remote-debugging-port=0``,
   ``--remote-debugging-address=127.0.0.1`` — NEVER attaches to the user's personal Chrome
   and strictly forbids ``--restore-last-session``.
2. Two-factor session ownership verification: ``DevToolsActivePort`` (port + ``/devtools/browser/``
   path) cross-checked against ``/json/version`` ``webSocketDebuggerUrl``.
3. ``ensure_single_tab()``: prunes duplicate channel tabs and zombie ``about:blank`` /
   ``chrome://newtab`` tabs so DOM selectors always target a deterministic tab.
4. ``heal_after_sleep()``: discards stale post-sleep CDP WebSocket handles, then reconnects
   to a still-living dedicated Chrome or relaunches Chrome on the same profile directory
   preserving login cookies.
5. ``close()``: flushes cookies, sends ``Browser.close`` while absorbing expected socket
   disconnect exceptions, and waits for ``SingletonLock`` / ``SingletonCookie`` / ``lockfile``
   release.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from nnos.config.paths import default_app_root
from nnos.domain.entities import kst_now_iso
from nnos.transports.base import (
    GLOBAL_SESSION_MUTEX_COORDINATOR,
    ForensicBundle,
    SessionLease,
    SessionMutexCoordinator,
    TransportConnectionError,
    TransportHealth,
    TransportKind,
    sanitize_forensic_label,
)

logger = logging.getLogger(__name__)

DEFAULT_BAND_URL = "https://www.band.us/band/72376285/post"
DEFAULT_BUNJANG_URL = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"
DEFAULT_FRUITS_URL = "https://fruitsfamily.com/upload"

CHROME_LOCK_FILENAMES: tuple[str, ...] = ("SingletonLock", "SingletonCookie", "lockfile")
FORBIDDEN_CHROME_FLAGS: frozenset[str] = frozenset({"--restore-last-session"})


def normalize_url_without_fragment(url: str) -> str:
    """Strip URL fragment and trailing slash for deterministic tab matching."""
    return str(url or "").strip().split("#", 1)[0].rstrip("/")


def is_blank_or_newtab_url(url: str) -> bool:
    """Return ``True`` for empty, ``about:blank``, or Chrome new-tab placeholder URLs."""
    raw = str(url or "").strip().lower()
    return not raw or raw.startswith(
        ("about:blank", "chrome://newtab", "chrome://new-tab-page")
    )


def derive_owned_hosts(target_url: str, extra_hosts: Sequence[str] = ()) -> frozenset[str]:
    """Derive canonical hostnames (including ``www.`` counterpart) owned by ``target_url``."""
    hosts: set[str] = set()
    primary_host = (urlsplit(target_url).hostname or "").strip().lower()
    if primary_host:
        hosts.add(primary_host)
        if primary_host.startswith("www."):
            hosts.add(primary_host[4:])
        elif primary_host.count(".") == 1:
            hosts.add(f"www.{primary_host}")
    for raw_host in extra_hosts:
        cleaned = raw_host.strip().lower()
        if cleaned:
            hosts.add(cleaned)
    return frozenset(hosts)


@runtime_checkable
class CdpHttpClient(Protocol):
    """Injectable local loopback HTTP client for Chrome DevTools JSON endpoints."""

    def get_json(self, port: int, route: str, *, timeout_sec: float = 0.25) -> Any:
        """GET ``http://127.0.0.1:{port}{route}`` and decode JSON."""
        ...

    def close_target(self, port: int, target_id: str, *, timeout_sec: float = 0.25) -> None:
        """Close a tab target via ``http://127.0.0.1:{port}/json/close/{target_id}``."""
        ...


class UrllibCdpHttpClient:
    """Proxy-bypassing stdlib HTTP client for ``127.0.0.1`` Chrome DevTools endpoints."""

    def __init__(self) -> None:
        self._opener = build_opener(ProxyHandler({}))

    def get_json(self, port: int, route: str, *, timeout_sec: float = 0.25) -> Any:
        url = f"http://127.0.0.1:{port}{route}"
        with self._opener.open(url, timeout=timeout_sec) as response:
            return json.load(response)

    def close_target(self, port: int, target_id: str, *, timeout_sec: float = 0.25) -> None:
        url = f"http://127.0.0.1:{port}/json/close/{target_id}"
        with self._opener.open(url, timeout=timeout_sec) as response:
            _ = response.read()


@runtime_checkable
class ChromeProcessLauncher(Protocol):
    """Injectable Chrome executable locator and subprocess spawner."""

    def resolve_chrome_path(self) -> Path:
        """Locate the system Google Chrome binary."""
        ...

    def spawn(self, arguments: Sequence[str]) -> int | None:
        """Spawn detached dedicated Chrome process and return its PID if available."""
        ...

    def terminate(self, pid: int) -> None:
        """Request termination of a Chrome process tree started by this launcher."""
        ...

    def kill(self, pid: int) -> None:
        """Force termination of a Chrome process tree started by this launcher."""
        ...


class DefaultChromeProcessLauncher:
    """Standard Windows/desktop Google Chrome locator and detached spawner."""

    def __init__(self, *, environ: Mapping[str, str] | None = None) -> None:
        self._environ = environ
        self._processes: dict[int, subprocess.Popen[bytes]] = {}

    def resolve_chrome_path(self) -> Path:
        env = os.environ if self._environ is None else self._environ
        explicit = env.get("NNOS_CHROME_PATH", "").strip()
        if explicit:
            explicit_path = Path(explicit).expanduser()
            if explicit_path.is_file():
                return explicit_path

        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = env.get(env_key, "").strip()
            if base:
                candidate = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if candidate.is_file():
                    return candidate
        raise TransportConnectionError("Google Chrome을 설치한 뒤 다시 시도해 주세요.")

    @staticmethod
    def _win_no_window_kwargs() -> dict[str, int]:
        if os.name == "nt":
            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        return {}

    def spawn(self, arguments: Sequence[str]) -> int | None:
        kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if any(str(arg).startswith("--headless") for arg in arguments):
            kwargs.update(self._win_no_window_kwargs())
        proc = subprocess.Popen(list(arguments), **kwargs)
        self._processes[proc.pid] = proc
        return proc.pid

    def terminate(self, pid: int) -> None:
        proc = self._processes.get(pid)
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                capture_output=True,
                check=False,
                timeout=5,
                **self._win_no_window_kwargs(),
            )
        elif proc is not None and proc.poll() is None:
            proc.terminate()

    def is_running(self, pid: int) -> bool:
        """Return whether the Chrome root process started by this launcher is alive."""
        proc = self._processes.get(pid)
        return proc is not None and proc.poll() is None

    def kill(self, pid: int) -> None:
        proc = self._processes.get(pid)
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=5,
                **self._win_no_window_kwargs(),
            )
        elif proc is not None and proc.poll() is None:
            proc.kill()

    def kill_profile_processes(self, profile_dir: Path) -> int:
        """Terminate orphan Windows Chrome processes still holding ``profile_dir``."""
        if os.name != "nt":
            return 0
        norm_dir = str(profile_dir.resolve()).replace("'", "''")
        ps_cmd = (
            "$target = '" + norm_dir + "'; "
            '$procs = Get-CimInstance Win32_Process -Filter "Name=\'chrome.exe\'" '
            "| Where-Object { $_.CommandLine -and $_.CommandLine.Contains($target) }; "
            "foreach ($p in $procs) { Write-Output $p.ProcessId }"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                check=False,
                timeout=8,
                **self._win_no_window_kwargs(),
            )
        except Exception:
            return 0
        killed = 0
        for line in (res.stdout or "").splitlines():
            pid_str = line.strip()
            if not pid_str.isdigit():
                continue
            try:
                subprocess.run(
                    ["taskkill", "/PID", pid_str, "/T", "/F"],
                    capture_output=True,
                    check=False,
                    timeout=5,
                    **self._win_no_window_kwargs(),
                )
                killed += 1
            except Exception as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)
        return killed


@runtime_checkable
class CdpPageHandle(Protocol):
    """Abstract browser tab handle used by ``WebCDPTransport`` and channel adapters."""

    @property
    def url(self) -> str:
        """Current page URL."""
        ...

    def is_closed(self) -> bool:
        """Return ``True`` if this tab has already been closed."""
        ...

    def goto(self, url: str) -> None:
        """Navigate this tab to ``url``."""
        ...

    def close(self) -> None:
        """Close this tab."""
        ...

    def content(self) -> str:
        """Return current serialized DOM HTML for verification or forensics."""
        ...

    def screenshot_bytes(self) -> bytes | None:
        """Return PNG screenshot bytes if supported, or ``None``."""
        ...


@runtime_checkable
class CdpBrowserHandle(Protocol):
    """Abstract CDP WebSocket browser session handle."""

    @property
    def endpoint(self) -> str:
        """HTTP CDP endpoint (e.g. ``http://127.0.0.1:54321``)."""
        ...

    def is_connected(self) -> bool:
        """Return ``True`` if the local CDP WebSocket handle believes it is open."""
        ...

    def pages(self) -> Sequence[CdpPageHandle]:
        """Return currently open page handles in the primary browser context."""
        ...

    def new_page(self) -> CdpPageHandle:
        """Open and return a new tab in the primary browser context."""
        ...

    def send_browser_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a browser-level CDP command (``Browser.getVersion``, ``Browser.close``)."""
        ...

    def send_page_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a page-target CDP command on the primary page."""
        ...

    def disconnect(self) -> None:
        """Dispose the local client/WebSocket handle WITHOUT terminating Chrome."""
        ...


@runtime_checkable
class CdpConnector(Protocol):
    """Factory that attaches a ``CdpBrowserHandle`` to a verified local CDP endpoint."""

    def connect(
        self,
        endpoint: str,
        *,
        ws_debugger_url: str | None = None,
    ) -> CdpBrowserHandle:
        """Connect over CDP to ``endpoint``."""
        ...


class _PlaywrightPageAdapter:
    """Adapts a Playwright ``Page`` object to ``CdpPageHandle``."""

    def __init__(self, raw_page: Any) -> None:
        self._page = raw_page

    @property
    def raw_page(self) -> Any:
        """Underlying Playwright ``Page`` for rich channel DOM interactions."""
        return self._page

    @property
    def url(self) -> str:
        return str(self._page.url)

    def is_closed(self) -> bool:
        return bool(self._page.is_closed())

    def goto(self, url: str) -> None:
        self._page.goto(url)

    def close(self) -> None:
        self._page.close()

    def content(self) -> str:
        return str(self._page.content())

    def screenshot_bytes(self) -> bytes | None:
        data = self._page.screenshot(full_page=True)
        return bytes(data) if data is not None else None


class _PlaywrightBrowserAdapter:
    """Adapts a Playwright ``connect_over_cdp`` session to ``CdpBrowserHandle``."""

    def __init__(self, *, endpoint: str, pw_instance: Any, browser: Any) -> None:
        self._endpoint = endpoint
        self._pw = pw_instance
        self._browser = browser
        self._disconnected = False

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def raw_browser(self) -> Any:
        return self._browser

    def is_connected(self) -> bool:
        if self._disconnected:
            return False
        return bool(self._browser.is_connected())

    def _primary_context(self) -> Any:
        contexts = list(getattr(self._browser, "contexts", ()))
        if contexts:
            return contexts[0]
        return self._browser.new_context()

    def pages(self) -> Sequence[CdpPageHandle]:
        context = self._primary_context()
        return tuple(_PlaywrightPageAdapter(p) for p in context.pages)

    def new_page(self) -> CdpPageHandle:
        context = self._primary_context()
        return _PlaywrightPageAdapter(context.new_page())

    def send_browser_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cdp = self._browser.new_browser_cdp_session()
        try:
            if params:
                result = cdp.send(method, dict(params))
            else:
                result = cdp.send(method)
            return dict(result) if isinstance(result, Mapping) else {}
        finally:
            try:
                cdp.detach()
            except Exception as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)

    def send_page_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        pages = [page for page in self._primary_context().pages if not page.is_closed()]
        if not pages:
            raise TransportConnectionError("전면 표시할 CDP 페이지가 없습니다.")
        session = self._primary_context().new_cdp_session(pages[0])
        try:
            result = session.send(method, dict(params or {}))
            return dict(result) if isinstance(result, Mapping) else {}
        finally:
            try:
                session.detach()
            except Exception as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)

    def disconnect(self) -> None:
        if self._disconnected:
            return
        self._disconnected = True
        try:
            self._pw.stop()
        except Exception as _exc:
            logger.debug("web_cdp ignored error: %s", _exc)


class PlaywrightCdpConnector:
    """Lazy-imported Playwright CDP connector with zero import-time dependency."""

    def connect(
        self,
        endpoint: str,
        *,
        ws_debugger_url: str | None = None,
    ) -> CdpBrowserHandle:
        _ = ws_debugger_url
        try:
            sync_api = importlib.import_module("playwright.sync_api")
        except ImportError as exc:
            raise TransportConnectionError(
                f"Playwright is not installed and no custom CdpConnector was injected: {exc}"
            ) from exc

        pw = sync_api.sync_playwright().start()
        try:
            browser = pw.chromium.connect_over_cdp(endpoint)
        except Exception:
            try:
                pw.stop()
            except Exception as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)
            raise
        return _PlaywrightBrowserAdapter(endpoint=endpoint, pw_instance=pw, browser=browser)


@dataclass(frozen=True, slots=True)
class TabCleanupResult:
    """Result of ``WebCDPTransport.ensure_single_tab()``."""

    kept_target_id: str | None
    kept_url: str
    closed_target_ids: tuple[str, ...]
    remaining_page_count: int


@dataclass(frozen=True, slots=True)
class _VerifiedEndpoint:
    port: int
    endpoint: str
    ws_path: str
    ws_debugger_url: str
    pages: list[dict[str, Any]]


def build_chrome_launch_arguments(
    *,
    chrome_executable: Path,
    profile_dir: Path,
    target_url: str,
    background: bool = False,
    extra_flags: Sequence[str] = (),
) -> list[str]:
    """Build Chrome CLI args; the default is visible, with off-screen mode opt-in only."""
    for flag in extra_flags:
        normalized_flag = flag.strip().split("=", 1)[0].lower()
        if normalized_flag in FORBIDDEN_CHROME_FLAGS:
            raise ValueError(
                f"Forbidden Chrome flag {flag!r}: session restoration risks duplicate submissions"
            )

    resolved_profile = str(profile_dir.resolve(strict=False))
    arguments: list[str] = [
        str(chrome_executable),
        f"--user-data-dir={resolved_profile}",
        "--profile-directory=Default",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if background:
        # Lightweight flags (+ opt-out headless via BAND_CHROME_HEADLESS=0);
        # manual login (background=False) keeps full GUI mode.
        from nnos.transports.chrome_guard import automation_chrome_flags

        arguments.extend(automation_chrome_flags())
    for flag in extra_flags:
        cleaned = flag.strip()
        if cleaned:
            arguments.append(cleaned)
    arguments.append(target_url)

    if any(arg.split("=", 1)[0].lower() in FORBIDDEN_CHROME_FLAGS for arg in arguments):
        raise ValueError("--restore-last-session must never be passed to WebCDPTransport")
    return arguments


class WebCDPTransport:
    """Dedicated-profile Chrome CDP transport with sleep self-healing and tab hygiene."""

    def __init__(
        self,
        *,
        channel_name: str,
        account_id: str = "default",
        target_url: str,
        profile_root: str | Path | None = None,
        forensics_root: str | Path | None = None,
        owned_hosts: Sequence[str] = (),
        background: bool = False,
        http_client: CdpHttpClient | None = None,
        launcher: ChromeProcessLauncher | None = None,
        connector: CdpConnector | None = None,
        mutex_coordinator: SessionMutexCoordinator = GLOBAL_SESSION_MUTEX_COORDINATOR,
        sleep_fn: Callable[[float], None] = time.sleep,
        open_poll_attempts: int = 50,
        open_poll_interval_sec: float = 0.2,
        close_poll_attempts: int = 100,
        close_poll_interval_sec: float = 0.1,
        close_settle_sec: float = 0.6,
    ) -> None:
        cleaned_channel = channel_name.strip().lower()
        cleaned_account = account_id.strip()
        cleaned_url = target_url.strip()
        if not cleaned_channel:
            raise ValueError("channel_name must be non-empty")
        if not cleaned_account:
            raise ValueError("account_id must be non-empty")
        if not cleaned_url:
            raise ValueError("target_url must be non-empty")

        self._channel_name = cleaned_channel
        self._account_id = cleaned_account
        self._target_url = cleaned_url
        self._background = bool(background)
        self._running_background: bool | None = None

        app_root = default_app_root()
        resolved_root = (
            Path(profile_root).expanduser().resolve(strict=False)
            if profile_root is not None
            else (app_root / "profiles" / cleaned_channel / cleaned_account).resolve(strict=False)
        )
        self._root = resolved_root
        self._profile_dir = (resolved_root / "chrome-profile").resolve(strict=False)
        self._forensics_root = (
            Path(forensics_root).expanduser().resolve(strict=False)
            if forensics_root is not None
            else (app_root / "forensics").resolve(strict=False)
        )

        self._owned_hosts = derive_owned_hosts(cleaned_url, owned_hosts)
        self._http_client: CdpHttpClient = (
            http_client if http_client is not None else UrllibCdpHttpClient()
        )
        self._launcher: ChromeProcessLauncher = (
            launcher if launcher is not None else DefaultChromeProcessLauncher()
        )
        self._connector: CdpConnector | None = connector
        self._mutex_coordinator = mutex_coordinator
        self._sleep_fn = sleep_fn

        self._open_poll_attempts = max(1, int(open_poll_attempts))
        self._open_poll_interval_sec = max(0.0, float(open_poll_interval_sec))
        self._close_poll_attempts = max(1, int(close_poll_attempts))
        self._close_poll_interval_sec = max(0.0, float(close_poll_interval_sec))
        self._close_settle_sec = max(0.0, float(close_settle_sec))

        self._active_handle: CdpBrowserHandle | None = None
        self._role_urls: dict[str, str] = {}
        self._role_pages: dict[str, CdpPageHandle] = {}
        self._active_page: CdpPageHandle | None = None
        self._active_thread_id: int | None = None
        self._handle_lock = threading.RLock()
        self._idle_timer: threading.Timer | None = None
        self._idle_generation: int = 0
        self._session_depth: int = 0
        self._disposed_stale_handles: int = 0
        self._last_launch_arguments: tuple[str, ...] = ()
        self._chrome_pid: int | None = None
        self.attention_callback: Callable[[str], None] | None = None

    @property
    def kind(self) -> TransportKind:
        return TransportKind.WEB_CDP

    @property
    def transport_id(self) -> str:
        return f"web_cdp:{self._channel_name}:{self._account_id}"

    @property
    def resource_key(self) -> str:
        """Canonical per-profile mutex key so identical profile paths never collide."""
        return f"web_cdp_profile:{os.path.normcase(str(self._profile_dir))}"

    @property
    def profile_dir(self) -> Path:
        """Dedicated ``--user-data-dir`` directory for this channel/account."""
        return self._profile_dir

    def set_background_mode(self, enabled: bool) -> None:
        """Set the preferred launch mode for subsequent automation sessions."""
        self._background = bool(enabled)

    @property
    def target_url(self) -> str:
        return self._target_url

    @property
    def active_handle(self) -> CdpBrowserHandle | None:
        """Currently attached CDP WebSocket handle, if any."""
        return self._active_handle

    @property
    def disposed_stale_handles(self) -> int:
        """Total count of stale CDP handles discarded during ``heal_after_sleep()``."""
        return self._disposed_stale_handles

    @property
    def last_launch_arguments(self) -> tuple[str, ...]:
        """CLI arguments passed to the most recent Chrome spawn."""
        return self._last_launch_arguments

    def is_owned_page_url(self, url: str) -> bool:
        """Return ``True`` if ``url`` belongs to this channel's configured hostnames."""
        host = (urlsplit(str(url or "")).hostname or "").strip().lower()
        return bool(host and host in self._owned_hosts)

    def acquire_session(
        self,
        purpose: str = "session",
        *,
        timeout_sec: float | None = None,
        blocking: bool = True,
    ) -> AbstractContextManager[SessionLease]:
        """Acquire exclusive per-profile session lock blocking concurrent publish/sync_sold."""
        return self._acquire_session_scope(
            purpose=purpose,
            timeout_sec=timeout_sec,
            blocking=blocking,
        )

    @contextmanager
    def _acquire_session_scope(
        self,
        *,
        purpose: str,
        timeout_sec: float | None,
        blocking: bool,
    ) -> Any:
        from nnos.transports.chrome_guard import acquire_global_chrome_lock

        with acquire_global_chrome_lock():
            with self._mutex_coordinator.acquire(
                transport_id=self.transport_id,
                resource_key=self.resource_key,
                kind=self.kind,
                purpose=purpose,
                timeout_sec=timeout_sec,
                blocking=blocking,
            ) as lease:
                with self._handle_lock:
                    self._cancel_idle_close_locked()
                    self._session_depth += 1
                try:
                    yield lease
                except Exception as exc:
                    message = str(exc).casefold()
                    validation_failure = any(
                        marker in message
                        for marker in (
                            "찾지 못",
                            "확인하지 못",
                            "검증 실패",
                            "예상 화면",
                            "locator",
                            "selector",
                            "strict mode",
                            "not found",
                            "not visible",
                        )
                    )
                    already_surfaced = "백그라운드 세션을 화면에 표시했습니다" in str(exc)
                    if (
                        self._channel_name == "bunjang"
                        and validation_failure
                        and not already_surfaced
                    ):
                        self.require_session_attention(
                            "번개장터 화면 검증에 실패했습니다. 현재 화면을 확인해 주세요."
                        )
                    raise
                finally:
                    # Playwright's sync API is thread-affine. A completed worker must
                    # not leave its session for the next QThread/button invocation.
                    self._discard_active_handle(count_as_stale=False)
                    with self._handle_lock:
                        self._session_depth = max(0, self._session_depth - 1)
                        should_schedule_idle = (
                            self._session_depth == 0
                            and self._background
                            and self._running_background is not False
                        )
                    if should_schedule_idle:
                        self._schedule_idle_close()

    def _probe_verified_endpoint(self) -> _VerifiedEndpoint | None:
        """Verify ``DevToolsActivePort`` against ``/json/version`` session identity."""
        marker_file = self._profile_dir / "DevToolsActivePort"
        try:
            lines = marker_file.read_text(encoding="utf-8").splitlines()
            if len(lines) < 2:
                return None
            port = int(lines[0].strip())
            ws_path = lines[1].strip()
            if not (1 <= port <= 65535) or not ws_path.startswith("/devtools/browser/"):
                return None

            version_data = self._http_client.get_json(port, "/json/version")
            if not isinstance(version_data, Mapping):
                return None
            ws_debugger_url = str(version_data.get("webSocketDebuggerUrl", ""))
            if not ws_debugger_url:
                return None
            if ws_debugger_url.split(str(port), 1)[-1] != ws_path:
                return None

            raw_pages = self._http_client.get_json(port, "/json/list")
            pages = (
                [dict(item) for item in raw_pages if isinstance(item, Mapping)]
                if isinstance(raw_pages, list)
                else []
            )
            return _VerifiedEndpoint(
                port=port,
                endpoint=f"http://127.0.0.1:{port}",
                ws_path=ws_path,
                ws_debugger_url=ws_debugger_url,
                pages=pages,
            )
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return None

    def check_transport(self) -> TransportHealth:
        """Verify ``DevToolsActivePort`` + ``/json/version`` identity and target tab readiness."""
        verified = self._probe_verified_endpoint()
        if verified is None:
            return TransportHealth(
                kind=TransportKind.WEB_CDP,
                transport_id=self.transport_id,
                connected=False,
                target_ready=False,
                endpoint=None,
                detail="Dedicated Chrome CDP endpoint not connected or identity mismatch",
                metadata={"profile": str(self._profile_dir)},
            )

        normalized_target = normalize_url_without_fragment(self._target_url)
        matching_target = next(
            (
                page
                for page in verified.pages
                if page.get("type") == "page"
                and normalize_url_without_fragment(str(page.get("url", ""))) == normalized_target
            ),
            None,
        )
        return TransportHealth(
            kind=TransportKind.WEB_CDP,
            transport_id=self.transport_id,
            connected=True,
            target_ready=matching_target is not None,
            endpoint=verified.endpoint,
            detail="Connected to verified dedicated Chrome profile",
            metadata={
                "profile": str(self._profile_dir),
                "target_id": matching_target.get("id") if matching_target is not None else None,
                "ws_debugger_url": verified.ws_debugger_url,
            },
        )

    def ensure_single_tab(self) -> TabCleanupResult:
        """Prune duplicate channel tabs and zombie blank/new-tab targets."""
        verified = self._probe_verified_endpoint()
        normalized_target = normalize_url_without_fragment(self._target_url)
        closed_ids: list[str] = []

        if verified is not None:
            page_targets = [p for p in verified.pages if p.get("type") == "page"]
            if page_targets:
                keep = (
                    next(
                        (
                            p
                            for p in page_targets
                            if normalize_url_without_fragment(str(p.get("url", "")))
                            == normalized_target
                        ),
                        None,
                    )
                    or next(
                        (
                            p
                            for p in page_targets
                            if self.is_owned_page_url(str(p.get("url", "")))
                        ),
                        None,
                    )
                    or next(
                        (
                            p
                            for p in page_targets
                            if is_blank_or_newtab_url(str(p.get("url", "")))
                        ),
                        None,
                    )
                    or page_targets[0]
                )

                role_prefixes = tuple(
                    normalize_url_without_fragment(url)
                    for url in self._role_urls.values()
                    if url
                )
                kept_role_prefixes: set[str] = set()
                for candidate in page_targets:
                    if candidate is keep:
                        continue
                    candidate_url = str(candidate.get("url", ""))
                    norm_cand = normalize_url_without_fragment(candidate_url)
                    matched_role_prefix = next(
                        (
                            prefix
                            for prefix in role_prefixes
                            if norm_cand == prefix or norm_cand.startswith(prefix + "/")
                        ),
                        None,
                    )
                    if (
                        matched_role_prefix is not None
                        and matched_role_prefix not in kept_role_prefixes
                    ):
                        kept_role_prefixes.add(matched_role_prefix)
                        continue
                    if self.is_owned_page_url(candidate_url) or is_blank_or_newtab_url(
                        candidate_url
                    ):
                        target_id = str(candidate.get("id") or "").strip()
                        if target_id:
                            try:
                                self._http_client.close_target(verified.port, target_id)
                                closed_ids.append(target_id)
                            except Exception as _exc:
                                logger.debug("web_cdp ignored error: %s", _exc)

                # Also reconcile attached handle's open page objects if present
                self._prune_handle_pages()

                remaining_count = max(1, len(page_targets) - len(closed_ids))
                return TabCleanupResult(
                    kept_target_id=str(keep.get("id")) if keep.get("id") is not None else None,
                    kept_url=str(keep.get("url", "")),
                    closed_target_ids=tuple(closed_ids),
                    remaining_page_count=remaining_count,
                )

        # Fallback if only CdpBrowserHandle pages are populated
        kept_page = self._prune_handle_pages()
        if kept_page is not None:
            open_pages = (
                [p for p in self._active_handle.pages() if not p.is_closed()]
                if self._active_handle is not None
                else [kept_page]
            )
            return TabCleanupResult(
                kept_target_id=None,
                kept_url=kept_page.url,
                closed_target_ids=tuple(closed_ids),
                remaining_page_count=len(open_pages),
            )

        return TabCleanupResult(
            kept_target_id=None,
            kept_url="",
            closed_target_ids=tuple(closed_ids),
            remaining_page_count=0,
        )

    def _prune_handle_pages(self) -> CdpPageHandle | None:
        handle = self._active_handle
        if handle is None:
            return None
        if self._active_thread_id != threading.get_ident():
            self._discard_active_handle(count_as_stale=False)
            return None
        try:
            if not handle.is_connected():
                self._discard_active_handle(count_as_stale=False)
                return None
            open_pages = [p for p in handle.pages() if not p.is_closed()]
        except Exception:
            self._discard_active_handle(count_as_stale=False)
            return None
        if not open_pages:
            return None

        normalized_target = normalize_url_without_fragment(self._target_url)
        primary = (
            next(
                (
                    p
                    for p in open_pages
                    if normalize_url_without_fragment(p.url) == normalized_target
                ),
                None,
            )
            or next((p for p in open_pages if self.is_owned_page_url(p.url)), None)
            or next((p for p in open_pages if is_blank_or_newtab_url(p.url)), None)
            or open_pages[0]
        )
        tracked_role_pages = {
            id(p) for p in self._role_pages.values() if p is not None and not p.is_closed()
        }
        for other in open_pages:
            if other is primary or id(other) in tracked_role_pages:
                continue
            if self.is_owned_page_url(other.url) or is_blank_or_newtab_url(other.url):
                try:
                    from nnos.transports.chrome_guard import unblock_heavy_resources

                    unblock_heavy_resources(other)
                    other.close()
                except Exception as _exc:
                    logger.debug("web_cdp ignored error: %s", _exc)
        return primary

    def register_role_tabs(self, role_urls: Mapping[str, str]) -> None:
        """Declare named role tabs (e.g. sync, bulk, manage, instant) for this session."""
        with self._handle_lock:
            for role, url in role_urls.items():
                clean_role = str(role or "").strip()
                clean_url = str(url or "").strip()
                if clean_role and clean_url:
                    self._role_urls[clean_role] = clean_url

    def acquire_role_page(
        self,
        role: str,
        target_url: str | None = None,
        *,
        navigate: bool = False,
    ) -> CdpPageHandle:
        """Acquire or open a dedicated tab bound to ``role`` without closing sibling role tabs."""
        clean_role = str(role or "").strip() or "primary"
        desired_url = str(target_url or self._role_urls.get(clean_role) or self._target_url).strip()
        if desired_url:
            self._role_urls[clean_role] = desired_url
        desired_norm = normalize_url_without_fragment(desired_url) if desired_url else ""

        with self._handle_lock:
            handle = self.connect_handle()
            open_pages = [p for p in handle.pages() if not p.is_closed()]

            existing = self._role_pages.get(clean_role)
            if existing is not None and not existing.is_closed() and existing in open_pages:
                page = existing
            else:
                assigned_ids = {
                    id(p)
                    for r, p in self._role_pages.items()
                    if r != clean_role and p is not None and not p.is_closed()
                }
                page = (
                    next(
                        (
                            p
                            for p in open_pages
                            if id(p) not in assigned_ids
                            and desired_norm
                            and (
                                normalize_url_without_fragment(p.url) == desired_norm
                                or normalize_url_without_fragment(p.url).startswith(
                                    desired_norm + "/"
                                )
                            )
                        ),
                        None,
                    )
                    or next(
                        (
                            p
                            for p in open_pages
                            if id(p) not in assigned_ids and is_blank_or_newtab_url(p.url)
                        ),
                        None,
                    )
                )
                if page is None:
                    page = handle.new_page()
                self._role_pages[clean_role] = page

            if navigate and desired_url:
                cur_norm = normalize_url_without_fragment(page.url)
                if cur_norm != desired_norm:
                    goto = getattr(page, "goto", None)
                    if callable(goto):
                        goto(desired_url)
            return page

    def warm_role_tabs(
        self,
        role_urls: Mapping[str, str],
        *,
        stagger_sec: float = 0.5,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, str]:
        """Sequentially pre-warm role tabs with gentle pacing to avoid startup bottlenecks."""
        self.register_role_tabs(role_urls)
        items = [
            (str(k), str(v))
            for k, v in role_urls.items()
            if str(k).strip() and str(v).strip()
        ]
        results: dict[str, str] = {}
        total = len(items)
        for index, (role, url) in enumerate(items, start=1):
            if progress_callback is not None:
                progress_callback(index - 1, total, f"탭 예열 중 · {role}")
            page = self.acquire_role_page(role, url, navigate=True)
            results[role] = str(getattr(page, "url", url) or url)
            if progress_callback is not None:
                progress_callback(index, total, f"탭 예열 완료 · {role}")
            if index < total and stagger_sec > 0:
                time.sleep(stagger_sec)
        return results

    def acquire_primary_page(self) -> CdpPageHandle:
        """Return a single clean channel tab on the active CDP handle, creating one if empty."""
        with self._handle_lock:
            for attempt in range(2):
                handle = self.connect_handle()
                kept = self._prune_handle_pages()
                if self._active_handle is not handle:
                    if attempt == 0:
                        continue
                    raise TransportConnectionError(
                        f"Browser connection changed while acquiring a page for {self.transport_id}"
                    )
                if kept is not None:
                    page = kept
                else:
                    try:
                        page = handle.new_page()
                    except Exception:
                        if self._active_handle is handle:
                            self._discard_active_handle(count_as_stale=False)
                        if attempt == 0:
                            continue
                        raise
                self._active_page = page
                return page
        raise TransportConnectionError(
            f"Failed to acquire a live browser page for {self.transport_id}"
        )

    def _resolve_connector(self) -> CdpConnector:
        if self._connector is not None:
            return self._connector
        return PlaywrightCdpConnector()

    def _discard_active_handle(self, *, count_as_stale: bool) -> None:
        with self._handle_lock:
            handle = self._active_handle
            self._active_handle = None
            self._active_page = None
            self._active_thread_id = None
        if handle is None:
            return
        if count_as_stale:
            self._disposed_stale_handles += 1
        try:
            from nnos.transports.chrome_guard import unblock_heavy_resources

            for page in handle.pages():
                unblock_heavy_resources(page)
        except Exception:
            pass
        try:
            handle.disconnect()
        except Exception:
            # Post-sleep / post-close sockets are expected to raise BrokenPipe / ConnectionReset
            pass

    def _set_active_handle(self, handle: CdpBrowserHandle) -> None:
        with self._handle_lock:
            self._active_handle = handle
            self._active_thread_id = threading.get_ident()

    def _active_handle_is_reusable(self, handle: CdpBrowserHandle) -> bool:
        if self._active_thread_id != threading.get_ident():
            return False
        try:
            if self._active_page is not None and self._active_page.is_closed():
                return False
            if not handle.is_connected():
                return False
            pages = tuple(handle.pages())
            # Empty contexts are valid; acquire_primary_page() creates a tab.
            # A non-empty all-closed page set belongs to a dead Playwright tree.
            return not pages or any(not page.is_closed() for page in pages)
        except Exception:
            return False

    def connect_handle(self) -> CdpBrowserHandle:
        """Return a live ``CdpBrowserHandle``, opening Chrome first if disconnected."""
        with self._handle_lock:
            verified = self._probe_verified_endpoint()
            if verified is None:
                self.open(background=self._background)
                verified = self._probe_verified_endpoint()
                if verified is None:
                    raise TransportConnectionError(
                        f"Failed to verify dedicated Chrome endpoint for {self.transport_id}"
                    )

            active = self._active_handle
            if active is not None:
                if (
                    active.endpoint == verified.endpoint
                    and self._active_handle_is_reusable(active)
                ):
                    return active
                self._discard_active_handle(count_as_stale=False)

            connector = self._resolve_connector()
            handle = connector.connect(
                verified.endpoint,
                ws_debugger_url=verified.ws_debugger_url,
            )
            self._set_active_handle(handle)
            return handle

    def _chrome_mode_marker(self) -> Path:
        return self._profile_dir / ".nnos_chrome_mode"

    def _read_persisted_chrome_mode(self) -> bool | None:
        try:
            raw = self._chrome_mode_marker().read_text(encoding="utf-8").strip().lower()
        except OSError:
            return None
        if raw == "background":
            return True
        if raw == "foreground":
            return False
        return None

    def _write_persisted_chrome_mode(self, background: bool) -> None:
        try:
            self._profile_dir.mkdir(parents=True, exist_ok=True)
            self._chrome_mode_marker().write_text(
                "background" if background else "foreground",
                encoding="utf-8",
            )
        except OSError as _exc:
            logger.debug("web_cdp ignored error: %s", _exc)

    def _clear_persisted_chrome_mode(self) -> None:
        try:
            self._chrome_mode_marker().unlink(missing_ok=True)
        except OSError as _exc:
            logger.debug("web_cdp ignored error: %s", _exc)

    def _cancel_idle_close_locked(self) -> None:
        self._idle_generation += 1
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_idle_close(self) -> None:
        from nnos.transports.chrome_guard import get_band_chrome_idle_sec

        delay = get_band_chrome_idle_sec()
        if delay <= 0:
            self._close_safely()
            return
        with self._handle_lock:
            self._idle_generation += 1
            generation = self._idle_generation
            previous = self._idle_timer
            self._idle_timer = None
            if previous is not None:
                previous.cancel()
            timer = threading.Timer(
                delay,
                self._run_idle_close,
                args=(generation,),
            )
            timer.daemon = True
            timer.name = f"nnos-cdp-idle-{self._channel_name}-{self._account_id}"
            self._idle_timer = timer
        timer.start()

    def _run_idle_close(self, generation: int) -> None:
        from nnos.transports.chrome_guard import acquire_global_chrome_lock

        with acquire_global_chrome_lock():
            with self._handle_lock:
                if (
                    generation != self._idle_generation
                    or self._idle_timer is None
                    or self._session_depth > 0
                ):
                    return
                self._idle_timer = None
                self._idle_generation += 1
            self._close_safely()

    def _close_safely(self) -> None:
        try:
            self.close()
        except Exception as exc:
            logger.warning(
                "On-demand WebCDP Chrome close failed, force-killing (%s): %s",
                self.transport_id,
                exc,
            )
            kill_prof = getattr(self._launcher, "kill_profile_processes", None)
            if callable(kill_prof):
                try:
                    kill_prof(self._profile_dir)
                except Exception:
                    logger.debug("kill_profile_processes ignored error", exc_info=True)

    def open(self, *, background: bool | None = None) -> TransportHealth:
        """Open or reuse the dedicated Chrome profile without ``--restore-last-session``."""
        with self._handle_lock:
            self._cancel_idle_close_locked()
        use_background = self._background if background is None else bool(background)
        verified = self._probe_verified_endpoint()
        persisted_mode = self._read_persisted_chrome_mode()
        running_background = (
            self._running_background
            if self._running_background is not None
            else (persisted_mode if persisted_mode is not None else self._background)
        )
        if verified is not None and use_background != running_background:
            self.close()
            verified = self._probe_verified_endpoint()

        if verified is not None:
            self._running_background = use_background
            self.ensure_single_tab()
            active = self._active_handle
            if self._connector is not None and (
                active is None
                or active.endpoint != verified.endpoint
                or not self._active_handle_is_reusable(active)
            ):
                self._discard_active_handle(count_as_stale=False)
                self._set_active_handle(
                    self._connector.connect(
                        verified.endpoint,
                        ws_debugger_url=verified.ws_debugger_url,
                    )
                )
            return self.check_transport()

        # If an orphan Chrome from a previous OS run still locks this profile without CDP,
        # terminate only processes bound to this exact profile_dir before spawning fresh Chrome.
        if self._has_profile_lock_files():
            kill_prof = getattr(self._launcher, "kill_profile_processes", None)
            if callable(kill_prof) and kill_prof(self._profile_dir) > 0:
                for _ in range(15):
                    if not self._has_profile_lock_files():
                        break
                    self._sleep_fn(0.2)

        # Remove stale DevToolsActivePort marker if a prior Chrome died while preserving cookies!
        stale_marker = self._profile_dir / "DevToolsActivePort"
        if stale_marker.exists():
            try:
                stale_marker.unlink()
            except OSError as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)

        chrome_exe = self._launcher.resolve_chrome_path()
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        arguments = build_chrome_launch_arguments(
            chrome_executable=chrome_exe,
            profile_dir=self._profile_dir,
            target_url=self._target_url,
            background=use_background,
        )
        self._last_launch_arguments = tuple(arguments)
        self._chrome_pid = self._launcher.spawn(arguments)
        self._running_background = use_background
        self._write_persisted_chrome_mode(use_background)

        for _ in range(self._open_poll_attempts):
            verified = self._probe_verified_endpoint()
            if verified is not None:
                self.ensure_single_tab()
                if self._connector is not None:
                    self._set_active_handle(
                        self._connector.connect(
                            verified.endpoint,
                            ws_debugger_url=verified.ws_debugger_url,
                        )
                    )
                return self.check_transport()
            self._sleep_fn(self._open_poll_interval_sec)

        raise TransportConnectionError(
            f"전용 크롬 연결을 확인하지 못했습니다 ({self.transport_id})."
        )

    def heal_after_sleep(self) -> TransportHealth:
        """Discard stale post-sleep CDP WebSocket handles and reconnect or relaunch Chrome."""
        # 1. Always dispose any pre-sleep WebSocket handle (stale half-open TCP socket)
        self._discard_active_handle(count_as_stale=True)

        # 2. Check if the dedicated Chrome process survived OS sleep with matching identity
        verified = self._probe_verified_endpoint()
        if verified is not None:
            reconnected_ok = True
            if self._connector is not None:
                try:
                    fresh_handle = self._connector.connect(
                        verified.endpoint,
                        ws_debugger_url=verified.ws_debugger_url,
                    )
                    fresh_handle.send_browser_cdp("Browser.getVersion")
                    self._set_active_handle(fresh_handle)
                except Exception:
                    reconnected_ok = False
                    self._discard_active_handle(count_as_stale=False)

            if reconnected_ok:
                cleanup = self.ensure_single_tab()
                health = self.check_transport()
                return TransportHealth(
                    kind=health.kind,
                    transport_id=health.transport_id,
                    connected=health.connected,
                    target_ready=health.target_ready,
                    endpoint=health.endpoint,
                    detail="Healed after sleep by reconnecting to live dedicated Chrome",
                    checked_at=health.checked_at,
                    metadata={
                        **health.metadata,
                        "heal_action": "reconnected_existing_chrome",
                        "closed_zombie_tabs": cleanup.closed_target_ids,
                        "disposed_stale_handles": self._disposed_stale_handles,
                    },
                )

        # 3. Chrome exited or hung during sleep -> relaunch on same --user-data-dir (keeps cookies!)
        reopened = self.open(background=self._background)
        cleanup = self.ensure_single_tab()
        return TransportHealth(
            kind=reopened.kind,
            transport_id=reopened.transport_id,
            connected=reopened.connected,
            target_ready=reopened.target_ready,
            endpoint=reopened.endpoint,
            detail="Healed after sleep by relaunching dedicated Chrome with preserved cookies",
            checked_at=reopened.checked_at,
            metadata={
                **reopened.metadata,
                "heal_action": "relaunched_preserving_profile",
                "closed_zombie_tabs": cleanup.closed_target_ids,
                "disposed_stale_handles": self._disposed_stale_handles,
            },
        )

    def _connect_existing_handle(self) -> CdpBrowserHandle:
        """Attach to an already-running browser without ever launching Chrome."""
        verified = self._probe_verified_endpoint()
        if verified is None:
            raise TransportConnectionError("실행 중인 전용 Chrome CDP 세션이 없습니다.")
        active = self._active_handle
        if (
            active is not None
            and active.endpoint == verified.endpoint
            and self._active_thread_id == threading.get_ident()
        ):
            try:
                if active.is_connected():
                    return active
            except Exception as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)
        self._discard_active_handle(count_as_stale=False)
        handle = self._resolve_connector().connect(
            verified.endpoint, ws_debugger_url=verified.ws_debugger_url
        )
        self._set_active_handle(handle)
        return handle

    def bring_to_foreground(self) -> None:
        """Show the existing CDP session without creating a browser process."""
        verified = self._probe_verified_endpoint()
        if verified is None:
            raise TransportConnectionError("전면 표시할 실행 중인 CDP 세션이 없습니다.")
        handle = self._connect_existing_handle()
        page_target = next(
            (item for item in verified.pages if item.get("type") == "page"), None
        )
        params = {"targetId": str(page_target["id"])} if page_target else None
        window = handle.send_browser_cdp("Browser.getWindowForTarget", params)
        window_id = window.get("windowId")
        if window_id is None:
            raise TransportConnectionError("Chrome 창 ID를 확인하지 못했습니다.")
        handle.send_browser_cdp(
            "Browser.setWindowBounds",
            {"windowId": window_id, "bounds": {"windowState": "normal"}},
        )
        handle.send_browser_cdp(
            "Browser.setWindowBounds",
            {
                "windowId": window_id,
                "bounds": {"left": 120, "top": 80, "width": 1280, "height": 900},
            },
        )
        handle.send_page_cdp("Page.bringToFront")

    def send_to_background(self) -> None:
        """Minimize and move the existing Chrome window off-screen."""
        verified = self._probe_verified_endpoint()
        if verified is None:
            return
        handle = self._connect_existing_handle()
        page_target = next(
            (item for item in verified.pages if item.get("type") == "page"), None
        )
        params = {"targetId": str(page_target["id"])} if page_target else None
        window = handle.send_browser_cdp("Browser.getWindowForTarget", params)
        window_id = window.get("windowId")
        if window_id is None:
            return
        handle.send_browser_cdp(
            "Browser.setWindowBounds",
            {"windowId": window_id, "bounds": {"windowState": "normal"}},
        )
        handle.send_browser_cdp(
            "Browser.setWindowBounds",
            {
                "windowId": window_id,
                "bounds": {"left": -32000, "top": -32000, "width": 1280, "height": 900},
            },
        )
        handle.send_browser_cdp(
            "Browser.setWindowBounds",
            {"windowId": window_id, "bounds": {"windowState": "minimized"}},
        )

    def require_session_attention(self, reason: str) -> None:
        """Bring a blocked session forward and notify the owning HUD, if present."""
        try:
            self.bring_to_foreground()
        except Exception as exc:
            logger.warning("Unable to show blocked %s session: %s", self.transport_id, exc)
        message = f"{reason} · 로그인 또는 화면 확인이 필요해 백그라운드 세션을 화면에 표시했습니다"
        callback = self.attention_callback
        if callback is not None:
            callback(message)

    def _has_profile_lock_files(self) -> bool:
        return any((self._profile_dir / name).exists() for name in CHROME_LOCK_FILENAMES)

    def _chrome_process_is_running(self) -> bool:
        if self._chrome_pid is None:
            return False
        is_running = getattr(self._launcher, "is_running", None)
        if not callable(is_running):
            return False
        try:
            return bool(is_running(self._chrome_pid))
        except Exception:
            return True

    def has_live_or_stale_session(self) -> bool:
        """Fast local check for whether this transport may need cleanup on close."""
        return bool(
            self._active_handle is not None
            or self._chrome_process_is_running()
            or (self._profile_dir / "DevToolsActivePort").exists()
            or self._has_profile_lock_files()
        )

    def close(self) -> None:
        """Flush cookies, send ``Browser.close`` absorbing socket errors, and await lock release."""
        with self._handle_lock:
            self._cancel_idle_close_locked()
        if not self.has_live_or_stale_session():
            self._running_background = None
            self._clear_persisted_chrome_mode()
            return
        verified = self._probe_verified_endpoint()
        if (
            verified is None
            and self._active_handle is None
            and not self._has_profile_lock_files()
            and not self._chrome_process_is_running()
        ):
            self._running_background = None
            self._clear_persisted_chrome_mode()
            return

        handle = self._active_handle
        temp_handle_created = False
        if handle is None and verified is not None:
            try:
                handle = self._resolve_connector().connect(
                    verified.endpoint,
                    ws_debugger_url=verified.ws_debugger_url,
                )
                temp_handle_created = True
            except Exception:
                handle = None

        if handle is not None:
            try:
                handle.send_browser_cdp("Storage.getCookies")
            except Exception as _exc:
                logger.debug("web_cdp ignored error: %s", _exc)
            try:
                handle.send_browser_cdp("Browser.close")
            except Exception:
                # Socket abruptly closing during Browser.close is expected and must be absorbed
                pass
            if temp_handle_created:
                try:
                    handle.disconnect()
                except Exception as _exc:
                    logger.debug("web_cdp ignored error: %s", _exc)

        self._discard_active_handle(count_as_stale=False)

        close_attempts = min(
            self._close_poll_attempts,
            max(1, int(3.0 / max(self._close_poll_interval_sec, 0.01))),
        )
        for _ in range(close_attempts):
            if (
                self._probe_verified_endpoint() is None
                and not self._has_profile_lock_files()
                and not self._chrome_process_is_running()
            ):
                if self._close_settle_sec > 0:
                    self._sleep_fn(self._close_settle_sec)
                self._chrome_pid = None
                self._running_background = None
                self._clear_persisted_chrome_mode()
                return
            self._sleep_fn(self._close_poll_interval_sec)

        terminate = getattr(self._launcher, "terminate", None)
        kill = getattr(self._launcher, "kill", None)
        if self._chrome_pid is not None and callable(terminate):
            try:
                terminate(self._chrome_pid)
            except Exception:
                logger.exception(
                    "Failed to terminate dedicated Chrome process %s", self._chrome_pid
                )
            for _ in range(max(1, int(2.5 / max(self._close_poll_interval_sec, 0.01)))):
                if (
                    self._probe_verified_endpoint() is None
                    and not self._has_profile_lock_files()
                    and not self._chrome_process_is_running()
                ):
                    self._chrome_pid = None
                    self._running_background = None
                    self._clear_persisted_chrome_mode()
                    return
                self._sleep_fn(self._close_poll_interval_sec)
        if self._chrome_pid is None and self._has_profile_lock_files():
            kill_prof = getattr(self._launcher, "kill_profile_processes", None)
            if callable(kill_prof) and kill_prof(self._profile_dir) > 0:
                for _ in range(15):
                    if (
                        self._probe_verified_endpoint() is None
                        and not self._has_profile_lock_files()
                    ):
                        self._running_background = None
                        self._clear_persisted_chrome_mode()
                        return
                    self._sleep_fn(self._close_poll_interval_sec)
        if self._chrome_pid is not None and callable(kill):
            try:
                kill(self._chrome_pid)
            except Exception:
                logger.exception("Failed to kill dedicated Chrome process %s", self._chrome_pid)
            for _ in range(20):
                if (
                    self._probe_verified_endpoint() is None
                    and not self._has_profile_lock_files()
                    and not self._chrome_process_is_running()
                ):
                    self._chrome_pid = None
                    self._running_background = None
                    self._clear_persisted_chrome_mode()
                    return
                self._sleep_fn(0.1)

        raise TransportConnectionError(
            f"전용 크롬 종료 및 프로필 락 해제를 확인하지 못했습니다 ({self.transport_id})."
        )

    def capture_forensics(self, label: str) -> ForensicBundle:
        """Capture DOM HTML, optional screenshot, target list, and metadata without raising."""
        captured_at = kst_now_iso()
        safe_label = sanitize_forensic_label(label)
        ts_slug = captured_at.replace(":", "").replace("+", "_")
        bundle_dir = (
            self._forensics_root
            / f"{self._channel_name}_{self._account_id}"
            / f"{ts_slug}_{safe_label}"
        )
        bundle_dir.mkdir(parents=True, exist_ok=True)

        artifacts: dict[str, Path] = {}
        capture_errors: list[str] = []

        verified = self._probe_verified_endpoint()
        if verified is not None:
            targets_path = bundle_dir / "targets.json"
            targets_path.write_text(
                json.dumps(verified.pages, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            artifacts["targets"] = targets_path

        handle = self._active_handle
        if (
            handle is not None
            and self._active_thread_id == threading.get_ident()
            and handle.is_connected()
        ):
            try:
                open_pages = [p for p in handle.pages() if not p.is_closed()]
                if open_pages:
                    page = open_pages[0]
                    html = page.content()
                    dom_path = bundle_dir / "dom_snapshot.html"
                    dom_path.write_text(html, encoding="utf-8")
                    artifacts["dom_snapshot"] = dom_path

                    shot = page.screenshot_bytes()
                    if shot:
                        shot_path = bundle_dir / "screenshot.png"
                        shot_path.write_bytes(shot)
                        artifacts["screenshot"] = shot_path
            except Exception as exc:
                capture_errors.append(str(exc))

        meta_payload: dict[str, Any] = {
            "transport_id": self.transport_id,
            "kind": self.kind.value,
            "channel_name": self._channel_name,
            "account_id": self._account_id,
            "profile_dir": str(self._profile_dir),
            "target_url": self._target_url,
            "label": label,
            "captured_at": captured_at,
            "connected": verified is not None,
            "capture_errors": capture_errors,
        }
        meta_path = bundle_dir / "metadata.json"
        meta_path.write_text(
            json.dumps(meta_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        artifacts["metadata"] = meta_path

        return ForensicBundle(
            transport_id=self.transport_id,
            kind=TransportKind.WEB_CDP,
            label=label,
            bundle_dir=bundle_dir,
            captured_at=captured_at,
            artifacts=artifacts,
            metadata=meta_payload,
        )
