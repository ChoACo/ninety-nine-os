"""Unit tests for PR-3.1 ``WebCDPTransport``: session lock, tab hygiene, sleep heal, and close."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from nnos.transports import (
    CHROME_LOCK_FILENAMES,
    DEFAULT_BAND_URL,
    TransportBusyError,
    TransportConnectionError,
    WebCDPTransport,
    build_chrome_launch_arguments,
)


@dataclass
class FakeCdpPage:
    """Deterministic in-memory ``CdpPageHandle``."""

    page_id: str
    _url: str
    html: str = "<html><body><div data-viewname='DMyWritingView'>OK</div></body></html>"
    closed: bool = False
    on_close: Any = None

    @property
    def url(self) -> str:
        return self._url

    def is_closed(self) -> bool:
        return self.closed

    def goto(self, url: str) -> None:
        self._url = url

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            if self.on_close is not None:
                self.on_close(self.page_id)

    def content(self) -> str:
        return self.html

    def screenshot_bytes(self) -> bytes | None:
        return b"\x89PNG\r\n\x1a\nfake"


class FakeChromeCluster:
    """Simulates a dedicated Chrome process, DevToolsActivePort, HTTP JSON, and CDP sockets."""

    def __init__(self, profile_dir: Path, *, chrome_exe: Path) -> None:
        self.profile_dir = profile_dir
        self.chrome_exe = chrome_exe
        self.running = False
        self.port = 51234
        self.browser_uuid = "b7a1-0001"
        self.targets: list[dict[str, str]] = []
        self.spawn_history: list[tuple[str, ...]] = []
        self.closed_http_target_ids: list[str] = []
        self.browser_close_sent = False
        self.browser_cdp_calls: list[tuple[str, Mapping[str, Any] | None]] = []
        self.page_cdp_calls: list[str] = []
        self.cookies_flushed = False
        self.raise_on_browser_close: Exception | None = None
        self.raise_on_cookies: Exception | None = None
        self.release_locks_after_polls: int = 2
        self._close_poll_counter = 0

    def start_chrome(
        self,
        *,
        port: int,
        browser_uuid: str,
        initial_urls: Sequence[str],
    ) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.running = True
        self.port = port
        self.browser_uuid = browser_uuid
        ws_path = f"/devtools/browser/{browser_uuid}"
        (self.profile_dir / "DevToolsActivePort").write_text(
            f"{port}\n{ws_path}\n",
            encoding="utf-8",
        )
        for lock_name in CHROME_LOCK_FILENAMES:
            (self.profile_dir / lock_name).write_text("locked", encoding="utf-8")

        self.targets = [
            {"id": f"tab_{idx}", "type": "page", "url": u}
            for idx, u in enumerate(initial_urls, start=1)
        ]

    def crash_during_sleep(self) -> None:
        """Simulate Chrome dying during OS suspend while leaving profile & cookies intact."""
        self.running = False
        for lock_name in CHROME_LOCK_FILENAMES:
            lock_path = self.profile_dir / lock_name
            if lock_path.exists():
                lock_path.unlink()

    # ChromeProcessLauncher protocol
    def resolve_chrome_path(self) -> Path:
        return self.chrome_exe

    def spawn(self, arguments: Sequence[str]) -> int | None:
        args_tuple = tuple(arguments)
        self.spawn_history.append(args_tuple)
        target_url = args_tuple[-1]
        self.start_chrome(
            port=self.port + 1,
            browser_uuid=f"reborn-{len(self.spawn_history)}",
            initial_urls=[target_url],
        )
        return 4242 + len(self.spawn_history)

    # CdpHttpClient protocol
    def get_json(self, port: int, route: str, *, timeout_sec: float = 1.0) -> Any:
        _ = timeout_sec
        if not self.running or port != self.port:
            raise ConnectionRefusedError(f"Nothing listening on 127.0.0.1:{port}")
        if route == "/json/version":
            return {
                "Browser": "Chrome/136.0.0.0",
                "webSocketDebuggerUrl": (
                    f"ws://127.0.0.1:{self.port}/devtools/browser/{self.browser_uuid}"
                ),
            }
        if route == "/json/list":
            return list(self.targets)
        raise ValueError(f"Unexpected CDP HTTP route: {route}")

    def close_target(self, port: int, target_id: str, *, timeout_sec: float = 1.0) -> None:
        _ = timeout_sec
        if not self.running or port != self.port:
            raise ConnectionRefusedError("Chrome offline")
        self.closed_http_target_ids.append(target_id)
        self.targets = [t for t in self.targets if t.get("id") != target_id]

    def tick_sleep_poll(self, _seconds: float) -> None:
        if self.browser_close_sent:
            self._close_poll_counter += 1
            if self._close_poll_counter >= self.release_locks_after_polls:
                self.running = False
                marker = self.profile_dir / "DevToolsActivePort"
                if marker.exists():
                    marker.unlink()
                for lock_name in CHROME_LOCK_FILENAMES:
                    lock_path = self.profile_dir / lock_name
                    if lock_path.exists():
                        lock_path.unlink()


@dataclass
class FakeCdpBrowserHandle:
    """In-memory ``CdpBrowserHandle`` supporting stale post-sleep socket simulation."""

    _endpoint: str
    cluster: FakeChromeCluster
    stale_after_sleep: bool = False
    raise_on_disconnect: Exception | None = None
    disconnected: bool = False
    cdp_commands: list[str] = field(default_factory=list)
    _pages: list[FakeCdpPage] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._sync_pages_from_cluster()

    def _sync_pages_from_cluster(self) -> None:
        def _remove_from_cluster(tid: str) -> None:
            self.cluster.targets = [t for t in self.cluster.targets if t.get("id") != tid]

        self._pages = [
            FakeCdpPage(page_id=t["id"], _url=t["url"], on_close=_remove_from_cluster)
            for t in self.cluster.targets
            if t.get("type") == "page"
        ]

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def is_connected(self) -> bool:
        return not self.disconnected

    def pages(self) -> Sequence[FakeCdpPage]:
        if self.stale_after_sleep:
            raise ConnectionResetError("WebSocket closed during Windows S3 sleep")
        self._sync_pages_from_cluster()
        return tuple(p for p in self._pages if not p.is_closed())

    def new_page(self) -> FakeCdpPage:
        new_id = f"tab_new_{len(self.cluster.targets) + 1}"
        self.cluster.targets.append({"id": new_id, "type": "page", "url": "about:blank"})
        self._sync_pages_from_cluster()
        return self._pages[-1]

    def send_browser_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.cdp_commands.append(method)
        self.cluster.browser_cdp_calls.append((method, params))
        if self.stale_after_sleep:
            raise ConnectionResetError("Stale CDP WebSocket after 18h sleep")
        if method == "Storage.getCookies":
            self.cluster.cookies_flushed = True
            if self.cluster.raise_on_cookies is not None:
                raise self.cluster.raise_on_cookies
            return {"cookies": [{"name": "NID_SES", "value": "preserved"}]}
        if method == "Browser.close":
            self.cluster.browser_close_sent = True
            if self.cluster.raise_on_browser_close is not None:
                raise self.cluster.raise_on_browser_close
            return {}
        if method == "Browser.getVersion":
            if not self.cluster.running:
                raise ConnectionResetError("Chrome dead")
            return {"product": "Chrome/136.0"}
        if method == "Browser.getWindowForTarget":
            return {"windowId": 7, "bounds": {"left": -32000, "top": -32000}}
        return {}

    def send_page_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = params
        self.cluster.page_cdp_calls.append(method)
        return {}

    def disconnect(self) -> None:
        self.disconnected = True
        if self.raise_on_disconnect is not None:
            raise self.raise_on_disconnect


class FakeCdpConnector:
    """Factory tracking every ``CdpBrowserHandle`` created across sleep/wake cycles."""

    def __init__(self, cluster: FakeChromeCluster) -> None:
        self.cluster = cluster
        self.handles: list[FakeCdpBrowserHandle] = []

    def connect(
        self,
        endpoint: str,
        *,
        ws_debugger_url: str | None = None,
    ) -> FakeCdpBrowserHandle:
        _ = ws_debugger_url
        if not self.cluster.running:
            raise ConnectionRefusedError("Cannot connect_over_cdp: Chrome not running")
        handle = FakeCdpBrowserHandle(_endpoint=endpoint, cluster=self.cluster)
        self.handles.append(handle)
        return handle


def test_exclusive_session_mutex_blocks_concurrent_publish_and_sync_sold(tmp_path: Path) -> None:
    """Same profile path blocks concurrent publish vs sync_sold across instances & threads."""
    profile_root = tmp_path / "band" / "default"
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    cluster = FakeChromeCluster(profile_root / "chrome-profile", chrome_exe=chrome_exe)

    transport_a = WebCDPTransport(
        channel_name="band",
        account_id="default",
        target_url=DEFAULT_BAND_URL,
        profile_root=profile_root,
        http_client=cluster,
        launcher=cluster,
    )
    # Second instance pointing to the exact same profile must share the same mutex!
    transport_b = WebCDPTransport(
        channel_name="band",
        account_id="default",
        target_url=DEFAULT_BAND_URL,
        profile_root=profile_root,
        http_client=cluster,
        launcher=cluster,
    )

    entered_event = threading.Event()
    release_event = threading.Event()
    worker_errors: list[BaseException] = []

    def _hold_publish_lock() -> None:
        try:
            with transport_a.acquire_session("publish"):
                entered_event.set()
                release_event.wait(timeout=3.0)
        except BaseException as exc:
            worker_errors.append(exc)

    holder = threading.Thread(target=_hold_publish_lock, daemon=True)
    holder.start()
    assert entered_event.wait(timeout=2.0) is True

    try:
        # Non-blocking sync_sold fails immediately with TransportBusyError naming 'publish'
        with pytest.raises(TransportBusyError) as busy_exc:
            with transport_b.acquire_session("sync_sold", blocking=False):
                pass
        assert busy_exc.value.active_purpose == "publish"
        assert busy_exc.value.requested_purpose == "sync_sold"

        # Short timeout also raises TransportBusyError deterministically
        with pytest.raises(TransportBusyError):
            with transport_b.acquire_session("sync_sold", timeout_sec=0.02):
                pass
    finally:
        release_event.set()
        holder.join(timeout=2.0)

    assert worker_errors == []
    # Once publish releases, sync_sold acquires cleanly
    with transport_b.acquire_session("sync_sold", blocking=False) as lease:
        assert lease.purpose == "sync_sold"


def test_zombie_and_duplicate_tab_cleanup_and_forbidden_restore_flag(tmp_path: Path) -> None:
    """ensure_single_tab prunes duplicate Band tabs & blank tabs; --restore-last-session banned."""
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    profile_root = tmp_path / "band" / "default"
    cluster = FakeChromeCluster(profile_root / "chrome-profile", chrome_exe=chrome_exe)
    connector = FakeCdpConnector(cluster)

    with pytest.raises(ValueError, match="restore-last-session"):
        build_chrome_launch_arguments(
            chrome_executable=chrome_exe,
            profile_dir=cluster.profile_dir,
            target_url=DEFAULT_BAND_URL,
            extra_flags=("--restore-last-session",),
        )

    cluster.start_chrome(
        port=52000,
        browser_uuid="band-uuid-1",
        initial_urls=[
            "about:blank",
            "https://band.us/band/72376285/post/999",
            DEFAULT_BAND_URL,
            "chrome://newtab/",
            "https://www.band.us/my/post",
        ],
    )

    transport = WebCDPTransport(
        channel_name="band",
        account_id="default",
        target_url=DEFAULT_BAND_URL,
        profile_root=profile_root,
        http_client=cluster,
        launcher=cluster,
        connector=connector,
        sleep_fn=cluster.tick_sleep_poll,
    )
    transport.open()
    cleanup = transport.ensure_single_tab()

    # Canonical DEFAULT_BAND_URL (tab_3) is preserved; blank + duplicate band tabs closed
    assert cleanup.kept_url == DEFAULT_BAND_URL
    assert cleanup.remaining_page_count == 1
    assert [t["url"] for t in cluster.targets] == [DEFAULT_BAND_URL]

    primary_page = transport.acquire_primary_page()
    assert primary_page.url == DEFAULT_BAND_URL


def test_background_window_uses_real_chrome_and_foreground_reuses_existing_session(
    tmp_path: Path,
) -> None:
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    profile_root = tmp_path / "bunjang" / "default"
    cluster = FakeChromeCluster(profile_root / "chrome-profile", chrome_exe=chrome_exe)
    connector = FakeCdpConnector(cluster)
    transport = WebCDPTransport(
        channel_name="bunjang",
        target_url="https://seller.bunjang.co.kr/proshop/upload",
        profile_root=profile_root,
        background=True,
        http_client=cluster,
        launcher=cluster,
        connector=connector,
    )
    transport.open(background=True)
    original_spawn_count = len(cluster.spawn_history)
    assert "--headless=new" in transport.last_launch_arguments
    assert "--window-position=-32000,-32000" not in transport.last_launch_arguments
    assert "--start-minimized" not in transport.last_launch_arguments

    transport.bring_to_foreground()

    assert len(cluster.spawn_history) == original_spawn_count
    browser_commands = [method for method, _params in cluster.browser_cdp_calls]
    assert browser_commands[-3:] == [
        "Browser.getWindowForTarget",
        "Browser.setWindowBounds",
        "Browser.setWindowBounds",
    ]
    assert cluster.page_cdp_calls == ["Page.bringToFront"]
    bounds_calls = [
        params
        for method, params in cluster.browser_cdp_calls
        if method == "Browser.setWindowBounds"
    ]
    assert bounds_calls[0] == {"windowId": 7, "bounds": {"windowState": "normal"}}
    assert bounds_calls[1] == {
        "windowId": 7,
        "bounds": {"left": 120, "top": 80, "width": 1280, "height": 900},
    }


def test_default_transport_launches_visible_and_closes_chrome_safely(
    tmp_path: Path,
) -> None:
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    profile_root = tmp_path / "visible" / "default"
    cluster = FakeChromeCluster(profile_root / "chrome-profile", chrome_exe=chrome_exe)
    transport = WebCDPTransport(
        channel_name="bunjang",
        target_url="https://seller.bunjang.co.kr/proshop/upload",
        profile_root=profile_root,
        http_client=cluster,
        launcher=cluster,
        connector=FakeCdpConnector(cluster),
        sleep_fn=cluster.tick_sleep_poll,
        close_settle_sec=0,
    )

    transport.open()

    arguments = transport.last_launch_arguments
    assert "--headless=new" not in arguments
    assert "--window-position=-32000,-32000" not in arguments
    assert "--start-minimized" not in arguments
    assert cluster.spawn_history
    transport.close()
    assert cluster.browser_close_sent is True
    assert cluster.running is False


def test_cdp_handle_reconnects_across_threads_disconnect_and_closed_page(tmp_path: Path) -> None:
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    profile_root = tmp_path / "bunjang" / "default"
    cluster = FakeChromeCluster(profile_root / "chrome-profile", chrome_exe=chrome_exe)
    cluster.start_chrome(
        port=52100,
        browser_uuid="thread-safe-uuid",
        initial_urls=["https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"],
    )
    connector = FakeCdpConnector(cluster)
    transport = WebCDPTransport(
        channel_name="bunjang",
        target_url="https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload",
        profile_root=profile_root,
        http_client=cluster,
        launcher=cluster,
        connector=connector,
    )

    worker_ready = threading.Event()
    release_worker = threading.Event()
    worker_errors: list[BaseException] = []

    def worker() -> None:
        try:
            transport.acquire_primary_page()
            worker_ready.set()
            assert release_worker.wait(timeout=3.0)
        except BaseException as exc:
            worker_errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert worker_ready.wait(timeout=2.0)
    worker_handle = transport.active_handle
    assert worker_handle is connector.handles[0]

    # A second Qt-style worker must not reuse the first worker's Playwright object.
    transport.acquire_primary_page()
    assert worker_handle.disconnected is True
    assert len(connector.handles) == 2

    # A lost browser socket is discarded and attached to afresh on the same thread.
    current_handle = transport.active_handle
    assert current_handle is connector.handles[1]
    current_handle.disconnected = True
    transport.acquire_primary_page()
    assert len(connector.handles) == 3
    assert transport.active_handle is connector.handles[2]

    # A closed page object also invalidates its owning session even when the
    # browser-level connection still claims to be live.
    page = transport.acquire_primary_page()
    current_handle = transport.active_handle
    page.close()
    transport.acquire_primary_page()
    assert current_handle.disconnected is True
    assert len(connector.handles) == 4

    release_worker.set()
    thread.join(timeout=2.0)
    assert worker_errors == []

    with transport.acquire_session("button_click"):
        session_handle = transport.connect_handle()
    assert session_handle.disconnected is True
    assert transport.active_handle is None
    with transport.acquire_session("next_button_click"):
        next_handle = transport.connect_handle()
    assert next_handle is not session_handle
    assert next_handle.disconnected is True
    assert transport.active_handle is None


def test_heal_after_sleep_discards_stale_handle_and_reconnects_or_relaunches(
    tmp_path: Path,
) -> None:
    """Verify sleep-heal paths: (A) live Chrome reconnect and (B) dead Chrome cookie relaunch."""
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    profile_root = tmp_path / "bunjang" / "default"
    profile_dir = profile_root / "chrome-profile"
    cookies_db = profile_dir / "Default" / "Network" / "Cookies"
    cookies_db.parent.mkdir(parents=True, exist_ok=True)
    cookies_db.write_bytes(b"SQLite-bunjang-login-session-cookie")

    cluster = FakeChromeCluster(profile_dir, chrome_exe=chrome_exe)
    connector = FakeCdpConnector(cluster)
    target_url = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"

    transport = WebCDPTransport(
        channel_name="bunjang",
        account_id="default",
        target_url=target_url,
        profile_root=profile_root,
        forensics_root=tmp_path / "forensics",
        http_client=cluster,
        launcher=cluster,
        connector=connector,
        sleep_fn=cluster.tick_sleep_poll,
    )

    # Initial launch verifies required flags and absence of --restore-last-session
    initial_health = transport.open()
    assert initial_health.connected is True
    assert initial_health.target_ready is True
    assert "--remote-debugging-port=0" in transport.last_launch_arguments
    assert "--remote-debugging-address=127.0.0.1" in transport.last_launch_arguments
    assert f"--user-data-dir={profile_dir.resolve(strict=False)}" in transport.last_launch_arguments
    assert all("--restore-last-session" not in arg for arg in transport.last_launch_arguments)
    assert len(connector.handles) == 1

    # --- Case A: 18h sleep happens; Chrome stays alive, but old CDP WebSocket handle goes stale ---
    stale_handle_1 = connector.handles[0]
    stale_handle_1.stale_after_sleep = True
    stale_handle_1.raise_on_disconnect = ConnectionResetError("Broken WebSocket pipe on wake")
    cluster.targets.append({"id": "zombie_blank", "type": "page", "url": "chrome://newtab"})

    healed_a = transport.heal_after_sleep()
    assert stale_handle_1.disconnected is True
    assert transport.disposed_stale_handles == 1
    assert healed_a.connected is True
    assert healed_a.target_ready is True
    assert healed_a.metadata["heal_action"] == "reconnected_existing_chrome"
    assert healed_a.metadata["closed_zombie_tabs"] == ("zombie_blank",)
    # Reconnected without spawning a second Chrome process
    assert len(cluster.spawn_history) == 1
    assert len(connector.handles) == 2
    assert transport.active_handle is connector.handles[1]

    # --- Case B: Next sleep happens and Chrome exits while DevToolsActivePort lingers ---
    stale_handle_2 = connector.handles[1]
    stale_handle_2.stale_after_sleep = True
    cluster.crash_during_sleep()
    assert (profile_dir / "DevToolsActivePort").exists()  # Stale marker left behind

    healed_b = transport.heal_after_sleep()
    assert stale_handle_2.disconnected is True
    assert transport.disposed_stale_handles == 2
    assert healed_b.connected is True
    assert healed_b.target_ready is True
    assert healed_b.metadata["heal_action"] == "relaunched_preserving_profile"
    assert len(cluster.spawn_history) == 2
    # Login cookies file in --user-data-dir was completely preserved!
    assert cookies_db.read_bytes() == b"SQLite-bunjang-login-session-cookie"


def test_identity_mismatch_forensics_and_close_socket_exception_absorption(
    tmp_path: Path,
) -> None:
    """Verify identity mismatch guard, forensics dump, and close() socket error absorption."""
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    profile_root = tmp_path / "fruits" / "default"
    profile_dir = profile_root / "chrome-profile"
    cluster = FakeChromeCluster(profile_dir, chrome_exe=chrome_exe)
    connector = FakeCdpConnector(cluster)

    cluster.start_chrome(
        port=54000,
        browser_uuid="fruits-real-uuid",
        initial_urls=["https://fruitsfamily.com/upload"],
    )

    transport = WebCDPTransport(
        channel_name="fruits",
        account_id="default",
        target_url="https://fruitsfamily.com/upload",
        profile_root=profile_root,
        forensics_root=tmp_path / "forensics",
        http_client=cluster,
        launcher=cluster,
        connector=connector,
        sleep_fn=cluster.tick_sleep_poll,
        close_poll_attempts=5,
    )
    transport.open()

    # Forensic capture writes DOM, screenshot, targets, and metadata
    bundle = transport.capture_forensics("submit_verify_timeout")
    assert bundle.artifacts["dom_snapshot"].is_file()
    assert bundle.artifacts["screenshot"].is_file()
    assert bundle.artifacts["targets"].is_file()
    assert bundle.artifacts["metadata"].is_file()

    # Simulate socket abruptly severing mid Browser.close (BrokenPipeError)
    cluster.raise_on_browser_close = BrokenPipeError("CDP socket closed by terminating Chrome")
    cluster.release_locks_after_polls = 2

    # Must absorb BrokenPipeError and wait until SingletonLock/SingletonCookie/lockfile vanish!
    transport.close()
    assert cluster.cookies_flushed is True
    assert cluster.browser_close_sent is True
    assert transport.check_transport().connected is False
    assert not any((profile_dir / lock_name).exists() for lock_name in CHROME_LOCK_FILENAMES)

    # Verify DevToolsActivePort identity mismatch returns connected=False (never hijacks Chrome)
    cluster.start_chrome(
        port=55000,
        browser_uuid="alien-personal-chrome-uuid",
        initial_urls=["https://mail.google.com"],
    )
    (profile_dir / "DevToolsActivePort").write_text(
        "55000\n/devtools/browser/expected-fruits-uuid\n",
        encoding="utf-8",
    )
    mismatch_health = transport.check_transport()
    assert mismatch_health.connected is False
    assert mismatch_health.target_ready is False

    # Verify close() raises TransportConnectionError if lock files refuse to release
    cluster.start_chrome(
        port=55001,
        browser_uuid="stuck-uuid",
        initial_urls=["https://fruitsfamily.com/upload"],
    )
    cluster.browser_close_sent = False
    cluster.release_locks_after_polls = 999
    with pytest.raises(TransportConnectionError):
        transport.close()
