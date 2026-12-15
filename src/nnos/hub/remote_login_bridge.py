"""Zero-Qt remote Chrome CDP login bridge for the 24h Server PC Hub (PR-188).

Streams live JPEG frames of a Server PC dedicated Chrome session (Bunjang or Band)
and relays mouse/keyboard input from the Main PC OS or Admin web viewer so logins
and 2FA happen directly inside the Server PC's persistent chrome-profile.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nnos.channels.band.shell_band.band_accounts import BandAccounts
from nnos.channels.band.shell_band.band_session import (
    DEFAULT_BAND_URL,
    acquire_band_page,
    suppress_band_tab_pruning,
)
from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode

logger = logging.getLogger(__name__)

VIEWPORT_WIDTH = 1280
VIEWPORT_HEIGHT = 800
IDLE_TIMEOUT_SEC = 600.0

ALLOWED_REMOTE_LOGIN_HOSTS = frozenset(
    {
        "band.us",
        "www.band.us",
        "auth.band.us",
        "nid.naver.com",
        "accounts.kakao.com",
        "kauth.kakao.com",
        "proshop.bunjang.co.kr",
        "m.bunjang.co.kr",
        "bunjang.co.kr",
        "www.bunjang.co.kr",
    }
)

ALLOWED_KEYS = frozenset(
    {
        "Enter",
        "Backspace",
        "Tab",
        "Escape",
        "Space",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Delete",
        "Home",
        "End",
        "PageUp",
        "PageDown",
        "Control+a",
        "Control+c",
        "Control+v",
    }
)

DEFAULT_LOGIN_URLS: dict[tuple[str, str], str] = {
    ("ninety_nine", "bunjang"): "https://proshop.bunjang.co.kr/",
    ("damine", "bunjang"): "https://proshop.bunjang.co.kr/",
    ("ninety_nine", "band"): "https://www.band.us/",
    ("damine", "band"): DEFAULT_BAND_URL,
}


def is_allowed_remote_login_url(url: str) -> bool:
    """Restrict navigation to known Band/Bunjang/OAuth login hosts."""
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_REMOTE_LOGIN_HOSTS


def clamp_viewport_coord(value: Any, *, max_value: int) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(max_value, num))


@dataclass
class _Command:
    op: str
    payload: dict[str, Any] = field(default_factory=dict)
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: str = ""


class _ActiveRemoteLoginSession:
    """Single-thread Playwright CDP owner for one active remote login viewer."""

    def __init__(
        self,
        *,
        session_id: str,
        store_id: str,
        channel: str,
        account_id: str,
        endpoint: str,
        target_url: str,
        on_verified: Any = None,
    ) -> None:
        self.session_id = session_id
        self.store_id = store_id
        self.channel = channel
        self.account_id = account_id
        self.endpoint = endpoint
        self.target_url = target_url
        self._on_verified = on_verified
        self.started_at = kst_now().isoformat(timespec="seconds")
        self.last_activity_mono = time.monotonic()
        self.current_url = target_url
        self.current_title = ""
        self.active = True
        self.error = ""
        self._queue: queue.Queue[_Command] = queue.Queue()
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._worker_main,
            name=f"nnos-remote-login-{store_id}-{channel}-{account_id}",
            daemon=True,
        )
        self._thread.start()

    def wait_ready(self, timeout: float = 20.0) -> None:
        if not self._ready.wait(timeout=timeout):
            self.active = False
            raise TimeoutError("서버 Chrome 원격 로그인 세션 준비 시간이 초과되었습니다.")
        if self.error:
            raise RuntimeError(self.error)

    def send(self, op: str, payload: dict[str, Any] | None = None, *, timeout: float = 15.0) -> Any:
        if not self.active:
            raise RuntimeError("원격 로그인 세션이 이미 종료되었습니다.")
        self.last_activity_mono = time.monotonic()
        cmd = _Command(op=op, payload=dict(payload or {}))
        self._queue.put(cmd)
        if not cmd.event.wait(timeout=timeout):
            raise TimeoutError(f"원격 로그인 명령({op}) 응답 시간 초과")
        if cmd.error:
            raise RuntimeError(cmd.error)
        return cmd.result

    def close(self) -> None:
        if not self.active:
            return
        try:
            self.send("stop", {}, timeout=5.0)
        except Exception:
            self.active = False

    def _worker_main(self) -> None:
        from playwright.sync_api import sync_playwright

        try:
            with suppress_band_tab_pruning(), sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(self.endpoint)
                try:
                    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                    if self.channel == "band":
                        page = acquire_band_page(ctx, self.target_url)
                    else:
                        pages = [p for p in getattr(ctx, "pages", []) if not p.is_closed()]
                        page = pages[0] if pages else ctx.new_page()
                    page.set_default_timeout(15_000)
                    try:
                        page.set_viewport_size(
                            {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT}
                        )
                    except Exception:
                        pass
                    try:
                        cur = str(getattr(page, "url", "") or "")
                        if not cur or cur.startswith(("about:", "chrome:")):
                            page.goto(self.target_url, wait_until="domcontentloaded")
                        elif self.channel == "bunjang" and "bunjang.co.kr" not in cur:
                            page.goto(self.target_url, wait_until="domcontentloaded")
                        elif self.channel == "band" and "band.us" not in cur:
                            page.goto(self.target_url, wait_until="domcontentloaded")
                    except Exception:
                        pass
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                    self._refresh_meta(page)
                    self._ready.set()

                    while self.active:
                        if (time.monotonic() - self.last_activity_mono) > IDLE_TIMEOUT_SEC:
                            break
                        try:
                            cmd = self._queue.get(timeout=0.5)
                        except queue.Empty:
                            continue
                        try:
                            if cmd.op == "stop":
                                self._refresh_meta(page)
                                cmd.result = {
                                    "ok": True,
                                    "url": self.current_url,
                                    "title": self.current_title,
                                }
                                cmd.event.set()
                                break
                            cmd.result = self._handle_command(page, cmd.op, cmd.payload)
                        except Exception as exc:
                            cmd.error = f"{type(exc).__name__}: {exc}"
                        finally:
                            cmd.event.set()
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            logger.warning("Remote login worker failed: %s", self.error)
            self._ready.set()
        finally:
            self.active = False
            if callable(self._on_verified):
                try:
                    self._on_verified()
                except Exception:
                    pass

    def _refresh_meta(self, page: Any) -> None:
        try:
            self.current_url = str(getattr(page, "url", "") or "")
        except Exception:
            pass
        try:
            self.current_title = str(page.title() or "")[:120]
        except Exception:
            pass

    def _handle_command(self, page: Any, op: str, payload: dict[str, Any]) -> Any:
        if op == "frame":
            self._refresh_meta(page)
            jpeg = page.screenshot(type="jpeg", quality=68, full_page=False)
            return {
                "jpeg": jpeg,
                "url": self.current_url,
                "title": self.current_title,
            }
        if op == "click":
            x = clamp_viewport_coord(payload.get("x"), max_value=VIEWPORT_WIDTH)
            y = clamp_viewport_coord(payload.get("y"), max_value=VIEWPORT_HEIGHT)
            button = str(payload.get("button") or "left")
            if button not in {"left", "right", "middle"}:
                button = "left"
            page.mouse.click(x, y, button=button)
            self._refresh_meta(page)
            return {"ok": True, "x": x, "y": y}
        if op == "dblclick":
            x = clamp_viewport_coord(payload.get("x"), max_value=VIEWPORT_WIDTH)
            y = clamp_viewport_coord(payload.get("y"), max_value=VIEWPORT_HEIGHT)
            page.mouse.dblclick(x, y)
            self._refresh_meta(page)
            return {"ok": True, "x": x, "y": y}
        if op == "wheel":
            dx = max(-2000, min(2000, int(payload.get("delta_x") or 0)))
            dy = max(-2000, min(2000, int(payload.get("delta_y") or 0)))
            page.mouse.wheel(dx, dy)
            return {"ok": True, "delta_x": dx, "delta_y": dy}
        if op == "type":
            text = str(payload.get("text") or "")
            if text:
                page.keyboard.insert_text(text)
            if payload.get("press_enter"):
                page.keyboard.press("Enter")
            return {"ok": True, "length": len(text)}
        if op == "key":
            key = str(payload.get("key") or "").strip()
            if key not in ALLOWED_KEYS:
                raise ValueError(f"Unsupported key: {key!r}")
            page.keyboard.press(key)
            self._refresh_meta(page)
            return {"ok": True, "key": key}
        if op == "back":
            page.go_back(wait_until="domcontentloaded")
            self._refresh_meta(page)
            return {"ok": True, "url": self.current_url}
        if op == "reload":
            page.reload(wait_until="domcontentloaded")
            self._refresh_meta(page)
            return {"ok": True, "url": self.current_url}
        if op == "goto":
            url = str(payload.get("url") or "").strip()
            if not is_allowed_remote_login_url(url):
                raise ValueError("허용되지 않은 로그인 URL입니다.")
            page.goto(url, wait_until="domcontentloaded")
            self._refresh_meta(page)
            return {"ok": True, "url": self.current_url}
        raise ValueError(f"Unsupported remote login op: {op!r}")


class RemoteChromeLoginManager:
    """Manages interactive Server PC Chrome remote login sessions across all 6 accounts."""

    def __init__(self, daemon: Any) -> None:
        self._daemon = daemon
        self._lock = threading.Lock()
        self._active: _ActiveRemoteLoginSession | None = None

    def _resolve_cdp_endpoint(
        self,
        store_id: str,
        channel: str,
        account_id: str,
    ) -> tuple[str, str]:
        with self._daemon._lock:
            runtime = self._daemon._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")

        norm_channel = str(channel or "").strip().lower()
        norm_account = str(account_id or "default").strip().lower() or "default"
        if norm_channel == "band":
            band_root = self._daemon._resolve_store_band_root(store_id)
            accounts_store = BandAccounts(band_root)
            account = next(
                (a for a in accounts_store.load() if a.id == norm_account),
                None,
            )
            if account is None:
                raise ValueError(f"밴드 계정 슬롯을 찾을 수 없습니다: {norm_account}")
            state = accounts_store.session(account).open(background=True)
            endpoint = str(state.get("endpoint") or "").strip()
            if not state.get("connected") or not endpoint:
                raise RuntimeError("서버 PC 밴드 전용 Chrome을 열지 못했습니다.")
            target_url = DEFAULT_LOGIN_URLS.get((store_id, "band"), DEFAULT_BAND_URL)
            return endpoint, target_url

        if norm_channel == "bunjang":
            adapter = runtime.channel_registry.get(ChannelCode.BUNJANG, norm_account)
            transport = adapter.transport
            opened = transport.open(background=True)
            if not getattr(opened, "connected", False):
                raise RuntimeError("서버 PC 번개장터 전용 Chrome을 열지 못했습니다.")
            endpoint = self._read_transport_cdp_endpoint(transport)
            if not endpoint:
                raise RuntimeError("서버 PC 번개장터 Chrome CDP 포트를 찾지 못했습니다.")
            target_url = DEFAULT_LOGIN_URLS.get(
                (store_id, "bunjang"), "https://proshop.bunjang.co.kr/"
            )
            return endpoint, target_url

        raise ValueError(f"Unsupported channel: {channel!r}")

    @staticmethod
    def _read_transport_cdp_endpoint(transport: Any) -> str:
        profile_dir = getattr(transport, "profile_dir", None) or getattr(
            transport, "_profile_dir", None
        )
        if profile_dir is not None:
            marker = Path(profile_dir) / "DevToolsActivePort"
            if marker.is_file():
                try:
                    lines = marker.read_text(encoding="utf-8").splitlines()
                    port = int(lines[0].strip())
                    if 1 <= port <= 65535:
                        return f"http://127.0.0.1:{port}"
                except Exception:
                    pass
        port_attr = getattr(transport, "port", None) or getattr(transport, "_port", None)
        if port_attr:
            return f"http://127.0.0.1:{int(port_attr)}"
        return ""

    def start_session(
        self,
        store_id: str,
        channel: str,
        account_id: str = "default",
    ) -> dict[str, Any]:
        norm_store = str(store_id or "").strip().lower()
        norm_channel = str(channel or "").strip().lower()
        norm_account = str(account_id or "default").strip().lower() or "default"

        with self._lock:
            prev = self._active
            self._active = None
        if prev is not None:
            prev.close()

        endpoint, target_url = self._resolve_cdp_endpoint(
            norm_store, norm_channel, norm_account
        )
        session_id = f"rlogin_{uuid.uuid4().hex[:12]}"

        def _on_verified() -> None:
            try:
                with self._daemon._lock:
                    rt = self._daemon._runtimes.get(norm_store)
                if rt is not None and hasattr(rt, "mark_channel_session_verified"):
                    rt.mark_channel_session_verified(norm_channel, norm_account)
            except Exception:
                pass

        sess = _ActiveRemoteLoginSession(
            session_id=session_id,
            store_id=norm_store,
            channel=norm_channel,
            account_id=norm_account,
            endpoint=endpoint,
            target_url=target_url,
            on_verified=_on_verified,
        )
        sess.wait_ready(timeout=20.0)
        with self._lock:
            self._active = sess
        return {
            "ok": True,
            "session_id": session_id,
            "store_id": norm_store,
            "channel": norm_channel,
            "account_id": norm_account,
            "url": sess.current_url,
            "title": sess.current_title,
            "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
            "viewer_path": f"/admin/remote-login?session_id={session_id}",
        }

    def _require_session(self, session_id: str) -> _ActiveRemoteLoginSession:
        with self._lock:
            sess = self._active
        if sess is None or not sess.active or sess.session_id != str(session_id or "").strip():
            raise KeyError("활성 원격 로그인 세션이 없거나 만료되었습니다.")
        return sess

    def capture_frame(self, session_id: str) -> dict[str, Any]:
        sess = self._require_session(session_id)
        return sess.send("frame")

    def dispatch_input(
        self,
        session_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sess = self._require_session(session_id)
        return sess.send(str(action or "").strip().lower(), payload or {})

    def stop_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._active
            if sess is not None and (
                not session_id or sess.session_id == str(session_id).strip()
            ):
                self._active = None
            else:
                sess = None
        if sess is None:
            return {"ok": True, "stopped": False}
        sess.close()
        return {
            "ok": True,
            "stopped": True,
            "store_id": sess.store_id,
            "channel": sess.channel,
            "account_id": sess.account_id,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            sess = self._active
        if sess is None or not sess.active:
            return {"active": False}
        return {
            "active": True,
            "session_id": sess.session_id,
            "store_id": sess.store_id,
            "channel": sess.channel,
            "account_id": sess.account_id,
            "url": sess.current_url,
            "title": sess.current_title,
            "started_at": sess.started_at,
        }


__all__ = [
    "ALLOWED_KEYS",
    "ALLOWED_REMOTE_LOGIN_HOSTS",
    "RemoteChromeLoginManager",
    "VIEWPORT_HEIGHT",
    "VIEWPORT_WIDTH",
    "clamp_viewport_coord",
    "is_allowed_remote_login_url",
]
