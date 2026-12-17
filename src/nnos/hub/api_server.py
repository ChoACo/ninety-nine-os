"""Lightweight zero-dependency HTTP JSON + SSE API server for Mobile Web & Hub (PR-81 / PR-86)."""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import logging
import queue
import secrets
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from nnos.domain.entities import kst_now
from nnos.hub.auth_tokens import (
    ROLE_ADMIN,
    STORE_SCOPE_ALL,
    AuthPrincipal,
    HubTokenRegistry,
    render_qr_svg,
)
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.web import load_web_asset
from nnos.hub.web_push import HubWebPushManager

logger = logging.getLogger(__name__)

MAX_DEFAULT_JSON_BODY_BYTES = 2 * 1024 * 1024
MAX_MEDIA_UPLOAD_BODY_BYTES = 24 * 1024 * 1024
MAX_APK_UPLOAD_BODY_BYTES = 60 * 1024 * 1024


def is_private_or_loopback_ip(ip_str: str) -> bool:
    """Return True for localhost and private LAN IPv4/IPv6 addresses."""
    raw = str(ip_str or "").strip()
    if not raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
        return bool(addr.is_loopback or addr.is_private)
    except ValueError:
        return False
DEFAULT_MAX_SSE_CLIENTS = 32
DEFAULT_REQUEST_TIMEOUT_SEC = 30.0


class _PayloadTooLargeError(ValueError):
    """Raised when an HTTP request body exceeds the endpoint byte cap."""


class _RobustThreadingHTTPServer(ThreadingHTTPServer):
    """High-backlog ThreadingHTTPServer to prevent 502/503 drops during parallel bursts."""

    request_queue_size = 128
    allow_reuse_address = True
    daemon_threads = True




class _StoreSnapshotCache:
    """Thread-safe micro-TTL read cache invalidated immediately by HubEventBus mutations."""

    _MUTATING_EVENTS = frozenset(
        {
            "ledger_changed",
            "pickup_updated",
            "sale_confirmed",
            "sku_synced",
            "band_posts_synced",
            "media_synced",
            "clockwork_state_changed",
            "clockwork_finished",
            "exception_resolved",
            "band_scan_finished",
            "band_rotation_finished",
            "band_sold_detected",
            "bunjang_sold_detected",
        }
    )

    def __init__(self, *, max_entries: int = 128) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._inflight_locks: dict[tuple[str, str], threading.Lock] = {}
        self._refreshing: set[tuple[str, str]] = set()
        self._max_entries = max(16, int(max_entries))

    def _get_key_lock(self, cache_key: tuple[str, str]) -> threading.Lock:
        with self._lock:
            key_lock = self._inflight_locks.get(cache_key)
            if key_lock is None:
                key_lock = threading.Lock()
                self._inflight_locks[cache_key] = key_lock
            return key_lock

    def get_or_compute(
        self,
        store_id: str,
        key: str,
        ttl_sec: float,
        loader: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        now = time.monotonic()
        cache_key = (store_id, key)
        with self._lock:
            hit = self._entries.get(cache_key)
            if hit is not None and (now - hit[0]) < ttl_sec:
                return hit[1]
        # Single-Flight lock prevents cache stampede across concurrent threads
        key_lock = self._get_key_lock(cache_key)
        with key_lock:
            now2 = time.monotonic()
            with self._lock:
                hit2 = self._entries.get(cache_key)
                if hit2 is not None and (now2 - hit2[0]) < ttl_sec:
                    return hit2[1]
            value = loader()
            with self._lock:
                if len(self._entries) >= self._max_entries:
                    oldest_key = min(self._entries.items(), key=lambda kv: kv[1][0])[0]
                    self._entries.pop(oldest_key, None)
                self._entries[cache_key] = (time.monotonic(), value)
            return value

    def get_or_compute_swr_async(
        self,
        store_id: str,
        key: str,
        ttl_sec: float,
        loader: Callable[[], dict[str, Any]],
        *,
        fallback: dict[str, Any],
        force_refresh: bool = False,
        on_refresh: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Serve stale/cold fallback immediately and refresh with per-key single-flight."""
        cache_key = (store_id, key)
        now = time.monotonic()
        with self._lock:
            hit = self._entries.get(cache_key)
            if hit is not None and now - hit[0] < ttl_sec and not force_refresh:
                return hit[1]
            if cache_key not in self._refreshing:
                self._refreshing.add(cache_key)

                def _refresh() -> None:
                    try:
                        value = loader()
                        with self._lock:
                            if len(self._entries) >= self._max_entries:
                                oldest = min(self._entries.items(), key=lambda item: item[1][0])[0]
                                self._entries.pop(oldest, None)
                            self._entries[cache_key] = (time.monotonic(), value)
                        if on_refresh is not None:
                            on_refresh(value)
                    except Exception as exc:
                        logger.debug("Snapshot refresh failed for %s: %s", cache_key, exc)
                    finally:
                        with self._lock:
                            self._refreshing.discard(cache_key)

                threading.Thread(
                    target=_refresh,
                    name=f"nnos-api-swr-{store_id}-{key[:20]}",
                    daemon=True,
                ).start()
            return hit[1] if hit is not None else dict(fallback)

    def invalidate(self, store_id: str | None = None) -> None:
        with self._lock:
            if not store_id or store_id == "all":
                self._entries.clear()
                return
            dead = [k for k in self._entries if k[0] in (store_id, "all")]
            for k in dead:
                self._entries.pop(k, None)

    def invalidate_keys(self, store_id: str | None, keys: tuple[str, ...]) -> None:
        key_set = set(keys)
        with self._lock:
            if not store_id or store_id == "all":
                dead = [k for k in self._entries if k[1] in key_set]
            else:
                dead = [k for k in self._entries if k[0] in (store_id, "all") and k[1] in key_set]
            for k in dead:
                self._entries.pop(k, None)

    def on_event(self, event: Any) -> None:
        etype = str(getattr(event, "event_type", "") or "")
        sid = str(getattr(event, "store_id", "") or "all")
        if etype == "ledger_changed" and bool(
            getattr(event, "payload", {}).get("cache_refresh")
        ):
            return
        if etype == "media_synced":
            # Photo uploads should only refresh live-ops, not wipe entire dashboard snapshots
            self.invalidate_keys(sid, ("live-ops",))
            return
        if etype in self._MUTATING_EVENTS:
            self.invalidate(sid)


class _AuthRateLimiter:
    """Thread-safe per-IP sliding-window rate limiter for failed Bearer auth attempts."""

    def __init__(
        self,
        *,
        max_failures: int = 15,
        window_sec: float = 60.0,
        block_sec: float = 120.0,
    ) -> None:
        self._lock = threading.Lock()
        self._max_failures = max(1, int(max_failures))
        self._window_sec = max(1.0, float(window_sec))
        self._block_sec = max(1.0, float(block_sec))
        self._failures: dict[str, list[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def check_blocked(self, client_ip: str) -> float:
        """Return remaining block seconds (0.0 if not blocked)."""
        now = time.monotonic()
        with self._lock:
            until = self._blocked_until.get(client_ip, 0.0)
            if until > now:
                return round(until - now, 1)
            if client_ip in self._blocked_until:
                self._blocked_until.pop(client_ip, None)
            return 0.0

    def record_failure(self, client_ip: str) -> float:
        """Record an auth failure and return block duration if threshold was crossed."""
        now = time.monotonic()
        cutoff = now - self._window_sec
        with self._lock:
            # Periodic bound cleanup if many distinct IPs hit the public tunnel
            if len(self._failures) > 2048:
                stale = [
                    ip
                    for ip, ts_list in self._failures.items()
                    if not ts_list or ts_list[-1] < cutoff
                ]
                for ip in stale:
                    self._failures.pop(ip, None)
            if len(self._blocked_until) > 512:
                expired_blocks = [
                    ip for ip, until in self._blocked_until.items() if until <= now
                ]
                for ip in expired_blocks:
                    self._blocked_until.pop(ip, None)
            history = [t for t in self._failures.get(client_ip, []) if t >= cutoff]
            history.append(now)
            self._failures[client_ip] = history
            if len(history) >= self._max_failures:
                self._blocked_until[client_ip] = now + self._block_sec
                self._failures.pop(client_ip, None)
                return self._block_sec
            return 0.0

    def record_success(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)
            self._blocked_until.pop(client_ip, None)


def detect_lan_ipv4() -> str:
    """Best-effort detection of this PC's LAN IPv4 address for mobile Wi-Fi access."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.2)
            sock.connect(("8.8.8.8", 80))
            ip = str(sock.getsockname()[0] or "").strip()
            if ip and not ip.startswith("127."):
                return ip
    except OSError as exc:
        logger.debug("Ignored %s in detect_lan_ipv4: %s", type(exc).__name__, exc)
    return "127.0.0.1"


class HubApiServer:
    """Serves REST JSON endpoints and real-time SSE events over LAN / Cloudflare Tunnel."""

    def __init__(
        self,
        daemon: HeadlessHubDaemon,
        *,
        host: str = "127.0.0.1",
        port: int = 8799,
        api_token: str = "",
        token_registry: HubTokenRegistry | None = None,
        push_manager: HubWebPushManager | None = None,
        on_token_rotated: Callable[[str], None] | None = None,
        on_self_update: Callable[[bool], dict[str, Any]] | None = None,
        max_sse_clients: int = DEFAULT_MAX_SSE_CLIENTS,
        auth_max_failures: int = 15,
        auth_window_sec: float = 60.0,
        auth_block_sec: float = 120.0,
    ) -> None:
        self._daemon = daemon
        self._host = host
        self._port = int(port)
        self._token_lock = threading.RLock()
        self._api_token = api_token.strip()
        self._token_registry = (
            token_registry
            if token_registry is not None
            else HubTokenRegistry(master_token=self._api_token)
        )
        if self._api_token and self._token_registry.master_token != self._api_token:
            self._token_registry.set_master_token(self._api_token)
        self._push_manager = (
            push_manager if push_manager is not None else HubWebPushManager()
        )
        self._on_token_rotated = on_token_rotated
        self._on_self_update = on_self_update
        self._max_sse_clients = max(1, int(max_sse_clients))
        self._sse_lock = threading.Lock()
        self._active_sse_clients = 0
        self._shutdown_event = threading.Event()
        self._auth_limiter = _AuthRateLimiter(
            max_failures=auth_max_failures,
            window_sec=auth_window_sec,
            block_sec=auth_block_sec,
        )
        self._snapshot_cache = _StoreSnapshotCache()
        self._daemon.event_bus.add_listener(self._snapshot_cache.on_event)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_token(self) -> str:
        with self._token_lock:
            return self._api_token

    @property
    def token_registry(self) -> HubTokenRegistry:
        return self._token_registry

    @property
    def push_manager(self) -> HubWebPushManager:
        return self._push_manager

    def apk_download_path(self) -> Path:
        base_dir = getattr(self._push_manager, "_data_dir", None)
        if base_dir is None:
            base_dir = Path.cwd()
        return Path(base_dir) / "downloads" / "99-os.apk"

    def web_ip_allowlist_path(self) -> Path:
        base_dir = getattr(self._push_manager, "_data_dir", None)
        if base_dir is None:
            base_dir = Path.cwd()
        return Path(base_dir) / "web_ip_allowlist.json"

    def load_web_ip_allowlist(self) -> list[str]:
        import os

        ips: list[str] = []
        env_raw = os.environ.get("NNOS_ALLOWED_WEB_IPS", "").strip()
        if env_raw:
            for item in env_raw.split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in ips:
                    ips.append(cleaned)
        path = self.web_ip_allowlist_path()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for item in data.get("allowed_ips") or []:
                    cleaned = str(item or "").strip()
                    if cleaned and cleaned not in ips:
                        ips.append(cleaned)
            except Exception:
                pass
        return ips

    def save_web_ip_allowlist(self, ips: list[str]) -> list[str]:
        cleaned_list: list[str] = []
        for item in ips:
            val = str(item or "").strip()
            if val and val not in cleaned_list:
                cleaned_list.append(val)
        path = self.web_ip_allowlist_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"allowed_ips": cleaned_list}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return cleaned_list

    def is_web_ip_allowed(self, client_ip: str) -> bool:
        if is_private_or_loopback_ip(client_ip):
            return True
        return str(client_ip or "").strip() in set(self.load_web_ip_allowlist())

    def rotate_token(self, new_token: str | None = None) -> str:
        """Rotate the live Bearer token atomically without restarting the HTTP server."""
        candidate = str(new_token or "").strip()
        if candidate:
            if len(candidate) < 16:
                raise ValueError("new_token must be at least 16 characters long")
            updated = candidate
        else:
            updated = secrets.token_urlsafe(24)
        with self._token_lock:
            self._api_token = updated
            self._token_registry.set_master_token(updated)
        if callable(self._on_token_rotated):
            try:
                self._on_token_rotated(updated)
            except Exception as exc:
                logger.debug("Ignored %s in rotate_token: %s", type(exc).__name__, exc)
        self._daemon.publish_event(
            "token_rotated",
            "hub",
            {"rotated_at": kst_now().isoformat()},
        )
        return updated

    @property
    def server_address(self) -> tuple[str, int]:
        if self._httpd is not None:
            addr = self._httpd.server_address
            return (str(addr[0]), int(addr[1]))
        return (self._host, self._port)

    @property
    def access_url(self) -> str:
        host, port = self.server_address
        display_host = detect_lan_ipv4() if host in ("0.0.0.0", "::", "") else host
        return f"http://{display_host}:{port}"

    def start(self) -> tuple[str, int]:
        if self._httpd is not None:
            return self.server_address
        self._shutdown_event.clear()

        daemon = self._daemon
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def setup(self) -> None:
                super().setup()
                try:
                    self.request.settimeout(DEFAULT_REQUEST_TIMEOUT_SEC)
                except OSError as exc:
                    logger.debug("Ignored %s in setup: %s", type(exc).__name__, exc)

            def handle_one_request(self) -> None:
                try:
                    super().handle_one_request()
                except (
                    ConnectionAbortedError,
                    ConnectionResetError,
                    BrokenPipeError,
                    TimeoutError,
                ):
                    self.close_connection = True

            def _send_security_headers(self) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")

            def _client_ip(self) -> str:
                cf_ip = str(self.headers.get("CF-Connecting-IP", "") or "").strip()
                if cf_ip:
                    return cf_ip
                xff = str(self.headers.get("X-Forwarded-For", "") or "").strip()
                if xff:
                    return xff.split(",", 1)[0].strip() or "unknown"
                if self.client_address:
                    return str(self.client_address[0] or "unknown")
                return "unknown"

            def _send_json(
                self,
                status: int,
                body: dict[str, Any],
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                accept_enc = str(self.headers.get("Accept-Encoding") or "").lower()
                use_gzip = len(raw) >= 1024 and "gzip" in accept_enc
                payload = gzip.compress(raw, compresslevel=5) if use_gzip else raw
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self._send_security_headers()
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(payload)

            def _authenticate(self) -> AuthPrincipal | None:
                if not server_ref._token_registry.is_auth_required():
                    return AuthPrincipal(
                        token_id="open",
                        role=ROLE_ADMIN,
                        label="로컬 오픈 모드",
                        store_scope=STORE_SCOPE_ALL,
                        allowed_stores=(),
                    )
                client_ip = self._client_ip()
                retry_after = server_ref._auth_limiter.check_blocked(client_ip)
                if retry_after > 0:
                    self._send_json(
                        429,
                        {
                            "error": "Too many failed authentication attempts",
                            "retry_after_sec": retry_after,
                        },
                        extra_headers={"Retry-After": str(max(1, int(retry_after)))},
                    )
                    return None
                header = self.headers.get("Authorization", "")
                provided = ""
                if header.startswith("Bearer "):
                    provided = header[7:].strip()
                else:
                    # Support ?token=... for browser EventSource (SSE) which cannot set headers.
                    qs = parse_qs(urlparse(self.path).query)
                    token_vals = qs.get("token")
                    if token_vals:
                        provided = str(token_vals[0] or "").strip()
                if not provided:
                    blocked = server_ref._auth_limiter.record_failure(client_ip)
                    if blocked > 0:
                        self._send_json(
                            429,
                            {
                                "error": "Too many failed authentication attempts",
                                "retry_after_sec": blocked,
                            },
                            extra_headers={"Retry-After": str(max(1, int(blocked)))},
                        )
                    else:
                        self._send_json(401, {"error": "Unauthorized"})
                    return None
                principal = server_ref._token_registry.authenticate(provided)
                if principal is None:
                    blocked = server_ref._auth_limiter.record_failure(client_ip)
                    if blocked > 0:
                        self._send_json(
                            429,
                            {
                                "error": "Too many failed authentication attempts",
                                "retry_after_sec": blocked,
                            },
                            extra_headers={"Retry-After": str(max(1, int(blocked)))},
                        )
                    else:
                        self._send_json(401, {"error": "Invalid bearer token"})
                    return None
                server_ref._auth_limiter.record_success(client_ip)
                return principal

            def _require_admin(self, principal: AuthPrincipal) -> bool:
                if principal.is_admin:
                    return True
                self._send_json(
                    403,
                    {
                        "error": "Admin privileges required",
                        "required_role": ROLE_ADMIN,
                        "role": principal.role,
                    },
                )
                return False

            def _require_store_access(self, principal: AuthPrincipal, store_id: str) -> bool:
                if principal.can_access_store(store_id):
                    return True
                self._send_json(
                    403,
                    {
                        "error": f"Store access denied: {store_id}",
                        "store_scope": principal.store_scope,
                    },
                )
                return False

            def _require_consolidated_access(self, principal: AuthPrincipal) -> bool:
                if principal.can_access_consolidated:
                    return True
                self._send_json(404, {"error": "Not found"})
                return False

            def _read_json_body(
                self,
                *,
                max_bytes: int = MAX_DEFAULT_JSON_BODY_BYTES,
            ) -> dict[str, Any]:
                raw_len_hdr = self.headers.get("Content-Length", "0") or "0"
                raw_len = int(raw_len_hdr)
                if raw_len <= 0:
                    return {}
                if raw_len > max_bytes:
                    raise _PayloadTooLargeError(
                        f"Request body {raw_len} bytes exceeds limit of {max_bytes} bytes"
                    )
                raw = self.rfile.read(raw_len)
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self._send_security_headers()
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                try:
                    self._dispatch_get()
                except (
                    ConnectionAbortedError,
                    ConnectionResetError,
                    BrokenPipeError,
                    TimeoutError,
                ):
                    self.close_connection = True
                except Exception as exc:
                    logger.exception("Unhandled GET error on %s", self.path)
                    try:
                        self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
                    except OSError:
                        self.close_connection = True

            def _dispatch_get(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                if path == "/health":
                    self._send_json(200, daemon.health_snapshot())
                    return
                if path == "/api/client/access-check":
                    cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
                    xff = str(self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                    raw_ip = cf_ip or xff or str(self.client_address[0] or "").strip()
                    allowed = server_ref.is_web_ip_allowed(raw_ip)
                    self._send_json(
                        200,
                        {
                            "web_allowed": allowed,
                        },
                    )
                    return
                if path == "/download/99-os.apk/status":
                    apk_path = server_ref.apk_download_path()
                    if apk_path.is_file():
                        st = apk_path.stat()
                        self._send_json(
                            200,
                            {
                                "available": True,
                                "size_bytes": st.st_size,
                                "size_mb": round(st.st_size / (1024 * 1024), 2),
                                "download_url": "/download/99-os.apk",
                            },
                        )
                    else:
                        self._send_json(
                            200,
                            {
                                "available": False,
                                "size_bytes": 0,
                                "size_mb": 0.0,
                                "download_url": "/download/99-os.apk",
                            },
                        )
                    return
                if path == "/download/99-os.apk":
                    apk_path = server_ref.apk_download_path()
                    if not apk_path.is_file():
                        self._send_json(
                            404,
                            {"error": "APK 파일이 아직 허브에 업로드되지 않았습니다."},
                        )
                        return
                    size = apk_path.stat().st_size
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.android.package-archive")
                    self.send_header("Content-Disposition", 'attachment; filename="99-os.apk"')
                    self.send_header("Content-Length", str(size))
                    self.send_header("Cache-Control", "no-store")
                    self._send_security_headers()
                    self.end_headers()
                    with apk_path.open("rb") as fh:
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    return
                if path == "/":
                    target = f"/admin?{parsed.query}" if parsed.query else "/admin"
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self._send_security_headers()
                    self.end_headers()
                    return
                asset = load_web_asset(path)
                if asset is not None:
                    raw_bytes, content_type = asset
                    etag = f'W/"{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
                    inm = str(self.headers.get("If-None-Match") or "").strip()
                    if inm and (inm == etag or etag in inm):
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.send_header(
                            "Cache-Control",
                            "private, no-cache, max-age=0, must-revalidate",
                        )
                        self._send_security_headers()
                        self.end_headers()
                        return
                    compressible = content_type.startswith(
                        ("text/", "application/javascript", "application/json", "image/svg+xml")
                    )
                    accept_enc = str(self.headers.get("Accept-Encoding") or "").lower()
                    use_gzip = compressible and len(raw_bytes) >= 512 and "gzip" in accept_enc
                    payload = gzip.compress(raw_bytes, compresslevel=5) if use_gzip else raw_bytes
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("ETag", etag)
                    self.send_header(
                        "Cache-Control",
                        "private, no-cache, max-age=0, must-revalidate",
                    )
                    if use_gzip:
                        self.send_header("Content-Encoding", "gzip")
                        self.send_header("Vary", "Accept-Encoding")
                    self.send_header("Content-Length", str(len(payload)))
                    self._send_security_headers()
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                principal = self._authenticate()
                if principal is None:
                    return
                if path == "/api/hub/build-id":
                    self._send_json(
                        200,
                        {
                            "build_id": daemon.get_build_id(),
                            "mode": daemon._mode,
                        },
                    )
                    return
                if path == "/api/auth/whoami":
                    self._send_json(200, principal.to_public_dict(daemon.store_ids))
                    return
                if path == "/api/push/vapid-public-key":
                    self._send_json(
                        200,
                        {
                            "public_key": server_ref._push_manager.vapid_public_key,
                            "available": server_ref._push_manager.is_available,
                        },
                    )
                    return
                if path == "/api/push/preferences":
                    self._send_json(
                        200,
                        server_ref._push_manager.get_preferences(principal),
                    )
                    return
                if path == "/api/push/history":
                    qs = parse_qs(parsed.query)
                    try:
                        limit = int((qs.get("limit") or ["40"])[0])
                    except ValueError:
                        limit = 40
                    self._send_json(
                        200,
                        server_ref._push_manager.list_history(principal, limit=limit),
                    )
                    return
                if path == "/api/push/subscriptions":
                    self._send_json(
                        200,
                        server_ref._push_manager.list_subscriptions(principal),
                    )
                    return
                if path == "/api/stores":
                    self._send_json(
                        200,
                        {"stores": principal.filter_stores(daemon.store_ids)},
                    )
                    return
                if path == "/api/hub/tokens":
                    if not self._require_admin(principal):
                        return
                    qs = parse_qs(parsed.query)
                    include_revoked = (qs.get("include_revoked") or ["0"])[0].lower() in {
                        "1",
                        "true",
                        "yes",
                    }
                    self._send_json(
                        200,
                        {
                            "master": server_ref._token_registry.master_info(),
                            "tokens": server_ref._token_registry.list_tokens(
                                include_revoked=include_revoked
                            ),
                            "available_stores": list(daemon.store_ids),
                        },
                    )
                    return
                if path == "/api/hub/web-ip-allowlist":
                    if not self._require_admin(principal):
                        return
                    cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
                    xff = str(self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                    raw_ip = cf_ip or xff or str(self.client_address[0] or "").strip()
                    self._send_json(
                        200,
                        {
                            "client_ip": raw_ip,
                            "allowed_ips": server_ref.load_web_ip_allowlist(),
                        },
                    )
                    return
                if path == "/api/hub/remote-login/status":
                    if not self._require_admin(principal):
                        return
                    self._send_json(200, daemon.get_remote_login_status())
                    return
                if (
                    path.startswith("/api/hub/remote-login/")
                    and path.endswith("/frame")
                ):
                    if not self._require_admin(principal):
                        return
                    rparts = [p for p in path.split("/") if p]
                    if len(rparts) == 5 and rparts[:3] == ["api", "hub", "remote-login"]:
                        sid = unquote(rparts[3])
                        try:
                            frame = daemon.capture_remote_login_frame(sid)
                            jpeg = frame["jpeg"]
                            self.send_response(200)
                            self.send_header("Content-Type", "image/jpeg")
                            self.send_header("Cache-Control", "no-store")
                            page_url_hdr = (
                                str(frame.get("url") or "")
                                .encode("ascii", "ignore")
                                .decode("ascii")
                            )
                            self.send_header("X-Page-Url", page_url_hdr)
                            self.send_header("Content-Length", str(len(jpeg)))
                            self._send_security_headers()
                            self.end_headers()
                            self.wfile.write(jpeg)
                        except KeyError as exc:
                            self._send_json(404, {"error": str(exc)})
                        except Exception as exc:
                            self._send_json(500, {"error": str(exc)})
                        return
                if path == "/api/hub/sessions/health":
                    if not self._require_admin(principal):
                        return
                    self._send_json(
                        200,
                        daemon.check_all_channel_sessions(
                            ensure_damine_permission_tab=False,
                            notify_on_logout=False,
                        ),
                    )
                    return
                if path == "/api/hub/diagnostics":
                    if not self._require_admin(principal):
                        return
                    qs = parse_qs(parsed.query)
                    force_refresh = str((qs.get("refresh") or [""])[0]).lower() in {
                        "1", "true", "yes"
                    }

                    def _load_diagnostics() -> dict[str, Any]:
                        diag = daemon.get_hub_diagnostics()
                        diag["sse_clients"] = server_ref._active_sse_clients
                        diag["max_sse_clients"] = server_ref._max_sse_clients
                        diag["push_subscriptions_total"] = (
                            server_ref._push_manager.total_subscription_count
                        )
                        return diag

                    def _publish_diagnostics_refresh(_value: dict[str, Any]) -> None:
                        store_ids = tuple(getattr(daemon, "store_ids", ())) or ("all",)
                        for sid in store_ids:
                            daemon.publish_event(
                                "ledger_changed",
                                sid,
                                {
                                    "store_id": sid,
                                    "action": "diagnostics_refreshed",
                                    "cache_refresh": True,
                                },
                            )

                    diag = server_ref._snapshot_cache.get_or_compute_swr_async(
                        "all",
                        "diagnostics",
                        10.0,
                        _load_diagnostics,
                        fallback={"ok": True, "status": "warming"},
                        force_refresh=force_refresh,
                        on_refresh=_publish_diagnostics_refresh,
                    )
                    self._send_json(200, diag)
                    return
                if path == "/api/hub/storage/status":
                    if not self._require_admin(principal):
                        return
                    self._send_json(200, daemon.get_storage_status())
                    return
                if path == "/api/hub/ai-usage/summary":
                    if not self._require_admin(principal):
                        return
                    qs = parse_qs(parsed.query)
                    sid = (qs.get("store_id") or [""])[0].strip() or None
                    try:
                        self._send_json(200, daemon.get_ai_usage_summary(store_id=sid))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if path == "/api/hub/logs/tail":
                    if not self._require_admin(principal):
                        return
                    qs = parse_qs(parsed.query)
                    try:
                        lines = int((qs.get("lines") or ["120"])[0])
                    except ValueError:
                        lines = 120
                    self._send_json(200, daemon.get_hub_logs_tail(lines=lines))
                    return
                if path == "/api/events":
                    self._stream_sse(principal)
                    return
                parts = [p for p in path.split("/") if p]
                if path == "/api/hub/apk-qr":
                    if not self._require_admin(principal):
                        return
                    qs = parse_qs(parsed.query)
                    origin = str((qs.get("origin") or [""])[0] or "").strip().rstrip("/")
                    if not origin or not origin.startswith(("http://", "https://")):
                        host_hdr = str(self.headers.get("Host") or "").strip()
                        proto = str(self.headers.get("X-Forwarded-Proto") or "https").strip()
                        origin = f"{proto}://{host_hdr}" if host_hdr else server_ref.access_url
                    apk_url = f"{origin}/download/99-os.apk"
                    try:
                        svg_bytes = render_qr_svg(apk_url)
                    except RuntimeError as exc:
                        self._send_json(501, {"error": str(exc)})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(svg_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self._send_security_headers()
                    self.end_headers()
                    self.wfile.write(svg_bytes)
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "hub", "tokens"]
                    and parts[4] == "qr"
                ):
                    if not self._require_admin(principal):
                        return
                    token_id = unquote(parts[3])
                    qs = parse_qs(parsed.query)
                    origin = str((qs.get("origin") or [""])[0] or "").strip().rstrip("/")
                    if not origin or not origin.startswith(("http://", "https://")):
                        host_hdr = str(self.headers.get("Host") or "").strip()
                        proto = str(self.headers.get("X-Forwarded-Proto") or "https").strip()
                        origin = f"{proto}://{host_hdr}" if host_hdr else server_ref.access_url
                    try:
                        info = server_ref._token_registry.get_token_info(token_id)
                        if not info.get("active", True) or not info.get("token"):
                            self._send_json(400, {"error": "Token is inactive or empty"})
                            return
                        raw_token = str(info["token"]).strip()
                        svg_bytes = render_qr_svg(raw_token)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    except RuntimeError as exc:
                        self._send_json(501, {"error": str(exc)})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(svg_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self._send_security_headers()
                    self.end_headers()
                    self.wfile.write(svg_bytes)
                    return
                if len(parts) == 4 and parts[:2] == ["api", "stores"]:
                    if not self._require_admin(principal):
                        return
                    store_id = parts[2]
                    resource = parts[3]
                    try:
                        if resource == "summary":
                            self._send_json(200, daemon.get_store_summary(store_id))
                            return
                        if resource == "inventory":
                            qs = parse_qs(parsed.query)
                            q = str((qs.get("q") or [""])[0])
                            st = str((qs.get("state") or ["ALL"])[0])
                            raw_lim = str((qs.get("limit") or ["120"])[0])
                            lim = int(raw_lim) if raw_lim.isdigit() else 120
                            self._send_json(
                                200,
                                daemon.get_inventory_catalog(
                                    store_id, query=q, state=st, limit=lim
                                ),
                            )
                            return
                        if resource == "mission-control":
                            data = server_ref._snapshot_cache.get_or_compute(
                                store_id,
                                "mission-control",
                                4.0,
                                lambda: daemon.get_mission_control(store_id),
                            )
                            self._send_json(200, data)
                            return
                        if resource == "exceptions":
                            self._send_json(200, daemon.get_exceptions(store_id))
                            return
                        if resource == "clockwork":
                            qs = parse_qs(parsed.query)
                            limit = int((qs.get("limit") or ["20"])[0])
                            self._send_json(
                                200,
                                daemon.get_clockwork_status(store_id, activity_limit=limit),
                            )
                            return
                        if resource == "live-ops":
                            qs = parse_qs(parsed.query)
                            force_refresh = str((qs.get("refresh") or [""])[0]).lower() in {
                                "1", "true", "yes"
                            }
                            data = server_ref._snapshot_cache.get_or_compute_swr_async(
                                store_id,
                                "live-ops",
                                5.0,
                                lambda: daemon.get_live_ops_status(store_id),
                                fallback={
                                    "store_id": store_id,
                                    "status": "warming",
                                    "channels": {},
                                    "live_feed": [],
                                },
                                force_refresh=force_refresh,
                                on_refresh=lambda _value: daemon.publish_event(
                                    "ledger_changed",
                                    store_id,
                                    {
                                        "store_id": store_id,
                                        "action": "live_ops_refreshed",
                                        "cache_refresh": True,
                                    },
                                ),
                            )
                            self._send_json(200, data)
                            return
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                if path == "/api/consolidated/buyer-view":
                    if not self._require_consolidated_access(principal):
                        return
                    qs = parse_qs(parsed.query)
                    period = str((qs.get("period") or ["7d"])[0] or "7d")
                    target_date = str((qs.get("date") or [""])[0] or "").strip()
                    try:
                        data = server_ref._snapshot_cache.get_or_compute(
                            "all",
                            f"consolidated:{period}:{target_date}",
                            3.0,
                            lambda: daemon.get_consolidated_buyer_view(
                                period=period,
                                target_date=target_date,
                            ),
                        )
                        self._send_json(200, data)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "consolidated", "media"]
                ):
                    if not self._require_consolidated_access(principal):
                        return
                    store_id = unquote(parts[3])
                    if store_id not in ("damine", "ninety_nine"):
                        self._send_json(404, {"error": "Not found"})
                        return
                    media_kind = unquote(parts[4])
                    entity_id = unquote(parts[5])
                    qs = parse_qs(parsed.query)
                    size = str((qs.get("size") or ["thumb"])[0] or "thumb")
                    accepts_webp = "image/webp" in str(self.headers.get("Accept") or "").lower()
                    try:
                        idx = int(parts[6])
                        raw_bytes, content_type = daemon.get_media_image(
                            store_id,
                            kind=media_kind,
                            entity_id=entity_id,
                            index=idx,
                            size=size,
                            prefer_webp=accepts_webp,
                        )
                    except (KeyError, FileNotFoundError) as exc:
                        if media_kind.strip().lower() == "band":
                            remote_url = daemon.get_band_media_remote_fallback(
                                store_id,
                                band_pid=entity_id,
                                index=idx,
                            )
                            if remote_url:
                                self.send_response(302)
                                self.send_header("Location", remote_url)
                                self.send_header("Cache-Control", "private, max-age=120")
                                self.send_header("Content-Length", "0")
                                self._send_security_headers()
                                self.end_headers()
                                return
                        self._send_json(404, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header(
                        "Cache-Control",
                        "private, max-age=3600, stale-while-revalidate=86400",
                    )
                    self.send_header("Vary", "Accept")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self._send_security_headers()
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "media-check"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    raw_names = (
                        qs.get("filenames")
                        or qs.get("files")
                        or qs.get("filename")
                        or []
                    )
                    try:
                        result = daemon.sync_check_missing_media(
                            store_id, [str(item) for item in raw_names]
                        )
                        result["exists"] = bool(raw_names) and not bool(
                            result.get("missing")
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["pickup", "sold"]
                ):
                    store_id = unquote(parts[2])
                    if not self._require_store_access(principal, store_id):
                        return
                    qs = parse_qs(parsed.query)
                    channel = str((qs.get("channel") or ["band"])[0] or "band")
                    period = str((qs.get("period") or ["7d"])[0] or "7d")
                    target_date = str((qs.get("date") or [""])[0] or "").strip()
                    try:
                        data = server_ref._snapshot_cache.get_or_compute(
                            store_id,
                            f"pickup:{channel}:{period}:{target_date}",
                            4.0,
                            lambda: daemon.get_pickup_sold(
                                store_id,
                                channel=channel,
                                period=period,
                                target_date=target_date,
                            ),
                        )
                        self._send_json(200, data)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 7
                    and parts[:2] == ["api", "stores"]
                    and parts[3] == "media"
                ):
                    store_id = unquote(parts[2])
                    if not self._require_store_access(principal, store_id):
                        return
                    media_kind = unquote(parts[4])
                    entity_id = unquote(parts[5])
                    qs = parse_qs(parsed.query)
                    size = str((qs.get("size") or ["thumb"])[0] or "thumb")
                    accepts_webp = "image/webp" in str(self.headers.get("Accept") or "").lower()
                    try:
                        idx = int(parts[6])
                        raw_bytes, content_type = daemon.get_media_image(
                            store_id,
                            kind=media_kind,
                            entity_id=entity_id,
                            index=idx,
                            size=size,
                            prefer_webp=accepts_webp,
                        )
                    except (KeyError, FileNotFoundError) as exc:
                        if media_kind.strip().lower() == "band":
                            remote_url = daemon.get_band_media_remote_fallback(
                                store_id,
                                band_pid=entity_id,
                                index=idx,
                            )
                            if remote_url:
                                self.send_response(302)
                                self.send_header("Location", remote_url)
                                self.send_header("Cache-Control", "private, max-age=120")
                                self.send_header("Content-Length", "0")
                                self._send_security_headers()
                                self.end_headers()
                                return
                        self._send_json(404, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header(
                        "Cache-Control",
                        "private, max-age=3600, stale-while-revalidate=86400",
                    )
                    self.send_header("Vary", "Accept")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self._send_security_headers()
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "overview"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    try:
                        limit = int((qs.get("limit") or ["40"])[0])
                        force_refresh = str((qs.get("refresh") or [""])[0]).lower() in {
                            "1", "true", "yes"
                        }
                        data = server_ref._snapshot_cache.get_or_compute_swr_async(
                            store_id,
                            f"band-overview:{limit}",
                            10.0,
                            lambda: daemon.get_band_overview(store_id, limit=limit),
                            fallback={
                                "store_id": store_id,
                                "status": "warming",
                                "accounts": [],
                                "scan_job": {"status": "warming"},
                                "store_snapshot": {},
                            },
                            force_refresh=force_refresh,
                            on_refresh=lambda _value: daemon.publish_event(
                                "ledger_changed",
                                store_id,
                                {
                                    "store_id": store_id,
                                    "action": "band_overview_refreshed",
                                    "cache_refresh": True,
                                },
                            ),
                        )
                        self._send_json(200, data)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "accounts"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    force_refresh = str((qs.get("refresh") or [""])[0]).lower() in {
                        "1", "true", "yes"
                    }
                    try:
                        self._send_json(
                            200,
                            daemon.get_band_accounts(store_id, refresh=force_refresh),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "winner-mention", "review-queue"]
                ):
                    if not principal.can_access_consolidated:
                        self._send_json(403, {"error": "관리자 또는 다미네 토큰 전용 기능입니다."})
                        return
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    include_resolved = str((qs.get("all") or [""])[0]).lower() in {"1", "true"}
                    try:
                        self._send_json(
                            200,
                            daemon.list_damine_winner_review_queue(
                                store_id, include_resolved=include_resolved
                            ),
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "scan", "status"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.get_band_scan_status(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["rotation", "candidates"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    sort_by = str((qs.get("sort") or ["ai"])[0] or "ai")
                    search = str((qs.get("q") or [""])[0] or "")
                    try:
                        limit = int((qs.get("limit") or ["80"])[0])
                        self._send_json(
                            200,
                            daemon.get_rotation_candidates(
                                store_id,
                                sort_by=sort_by,
                                limit=limit,
                                search=search,
                            ),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["bunjang", "sync", "status"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.get_bunjang_sync_status(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3] == "bunjang"
                    and parts[4] == "publish"
                    and parts[5] == "status"
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.get_bunjang_publish_status(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["rotation", "publish", "status"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.get_rotation_publish_status(store_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "delta"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    qs = parse_qs(parsed.query)
                    since = str((qs.get("since") or [""])[0] or "")
                    try:
                        limit = int((qs.get("limit") or ["200"])[0])
                        self._send_json(
                            200,
                            daemon.get_sync_delta(store_id, since=since, limit=limit),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._dispatch_post()
                except (
                    ConnectionAbortedError,
                    ConnectionResetError,
                    BrokenPipeError,
                    TimeoutError,
                ):
                    self.close_connection = True
                except Exception as exc:
                    logger.exception("Unhandled POST error on %s", self.path)
                    try:
                        self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
                    except OSError:
                        self.close_connection = True

            def _dispatch_post(self) -> None:
                principal = self._authenticate()
                if principal is None:
                    return
                path = urlparse(self.path).path.rstrip("/")
                parts = [p for p in path.split("/") if p]
                is_pickup_toggle = (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["pickup", "toggle"]
                )
                is_self_push_route = path in {
                    "/api/push/preferences",
                    "/api/push/subscribe",
                    "/api/push/subscribe-native",
                    "/api/push/unsubscribe",
                    "/api/push/test",
                }
                is_consolidated_toggle = path == "/api/consolidated/toggle"
                if is_consolidated_toggle:
                    if not self._require_consolidated_access(principal):
                        return
                elif not is_pickup_toggle and not is_self_push_route:
                    if not self._require_admin(principal):
                        return
                if path == "/api/hub/upload-apk":
                    if not self._require_admin(principal):
                        return
                    try:
                        raw_len = int(self.headers.get("Content-Length", "0") or "0")
                    except ValueError:
                        self._send_json(400, {"error": "Invalid Content-Length"})
                        return
                    if raw_len <= 0 or raw_len > MAX_APK_UPLOAD_BODY_BYTES:
                        self._send_json(
                            413 if raw_len > MAX_APK_UPLOAD_BODY_BYTES else 400,
                            {"error": f"APK size invalid ({raw_len} bytes)"},
                        )
                        return
                    raw_apk = self.rfile.read(raw_len)
                    if len(raw_apk) < 4 or raw_apk[:4] != b"PK\x03\x04":
                        self._send_json(400, {"error": "유효한 APK(ZIP) 파일이 아닙니다."})
                        return
                    apk_path = server_ref.apk_download_path()
                    apk_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = apk_path.with_suffix(".apk.tmp")
                    tmp_path.write_bytes(raw_apk)
                    tmp_path.replace(apk_path)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "size_bytes": len(raw_apk),
                            "size_mb": round(len(raw_apk) / (1024 * 1024), 2),
                            "download_url": "/download/99-os.apk",
                        },
                    )
                    return
                is_media_upload = (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "media"]
                )
                max_body = (
                    MAX_MEDIA_UPLOAD_BODY_BYTES
                    if is_media_upload
                    else MAX_DEFAULT_JSON_BODY_BYTES
                )
                try:
                    body = self._read_json_body(max_bytes=max_body)
                except _PayloadTooLargeError as exc:
                    self.close_connection = True
                    self._send_json(413, {"error": str(exc), "max_bytes": max_body})
                    return
                except Exception as exc:
                    self._send_json(400, {"error": f"Invalid JSON body: {exc}"})
                    return

                if path == "/api/hub/web-ip-allowlist":
                    if not self._require_admin(principal):
                        return
                    cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
                    xff = str(self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                    cur_ip = cf_ip or xff or str(self.client_address[0] or "").strip()
                    if isinstance(body.get("allowed_ips"), list):
                        updated = [str(x or "").strip() for x in body["allowed_ips"]]
                    else:
                        updated = server_ref.load_web_ip_allowlist()
                    if body.get("add_current_ip") and cur_ip:
                        updated.append(cur_ip)
                    if body.get("add_ip"):
                        updated.append(str(body["add_ip"]).strip())
                    if body.get("remove_ip"):
                        rem = str(body["remove_ip"]).strip()
                        updated = [x for x in updated if x != rem]
                    saved = server_ref.save_web_ip_allowlist(updated)
                    self._send_json(
                        200,
                        {"ok": True, "client_ip": cur_ip, "allowed_ips": saved},
                    )
                    return
                if path == "/api/push/preferences":
                    self._send_json(
                        200,
                        server_ref._push_manager.update_preferences(principal, body),
                    )
                    return
                if path == "/api/consolidated/toggle":
                    if not self._require_consolidated_access(principal):
                        return
                    source_store = str(body.get("source_store") or "").strip().lower()
                    item_key = str(body.get("item_key") or "").strip()
                    picked_up = bool(body.get("picked_up"))
                    try:
                        data = daemon.toggle_consolidated_pickup(
                            source_store=source_store,
                            item_key=item_key,
                            picked_up=picked_up,
                        )
                        self._send_json(200, data)
                    except PermissionError as exc:
                        self._send_json(
                            409,
                            {"error": str(exc), "code": "waiting_ninety_nine_pickup"},
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if path == "/api/push/subscribe":
                    raw_sub = body.get("subscription")
                    sub = raw_sub if isinstance(raw_sub, dict) else body
                    device_label = str(body.get("device_label") or "").strip()
                    try:
                        self._send_json(
                            200,
                            server_ref._push_manager.subscribe(
                                principal,
                                sub,
                                device_label=device_label,
                            ),
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if path == "/api/push/subscribe-native":
                    try:
                        self._send_json(
                            200,
                            server_ref._push_manager.subscribe_native(
                                principal,
                                fcm_token=str(body.get("fcm_token") or ""),
                                platform=str(body.get("platform") or "android"),
                                device_label=str(body.get("device_label") or ""),
                            ),
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if path == "/api/push/history/read":
                    raw_ids = body.get("ids")
                    ids = list(raw_ids) if isinstance(raw_ids, list) else None
                    self._send_json(
                        200,
                        server_ref._push_manager.mark_history_read(principal, item_ids=ids),
                    )
                    return
                if path == "/api/push/subscriptions/remove":
                    try:
                        self._send_json(
                            200,
                            server_ref._push_manager.remove_subscription_by_id(
                                principal,
                                str(body.get("endpoint_id") or ""),
                            ),
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if path == "/api/push/subscriptions/clear-all":
                    if not self._require_admin(principal):
                        return
                    try:
                        self._send_json(
                            200,
                            server_ref._push_manager.clear_all_subscriptions(
                                principal,
                                web_only=bool(body.get("web_only", False)),
                            ),
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    return
                if path == "/api/push/unsubscribe":
                    try:
                        self._send_json(
                            200,
                            server_ref._push_manager.unsubscribe(
                                principal, str(body.get("endpoint") or "")
                            ),
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if path == "/api/push/test":
                    try:
                        delay_sec = int(body.get("delay_seconds") or 0)
                    except (TypeError, ValueError):
                        delay_sec = 0
                    self._send_json(
                        200,
                        server_ref._push_manager.send_test_push(
                            principal,
                            delay_seconds=delay_sec,
                        ),
                    )
                    return
                if path == "/api/push/send-custom":
                    if not self._require_admin(principal):
                        return
                    try:
                        target_tid = str(body.get("target_token_id") or "all_pickup")
                        res = server_ref._push_manager.send_custom_push(
                            target_tid,
                            title=str(body.get("title") or ""),
                            body=str(body.get("body") or ""),
                            urgent=bool(body.get("urgent", True)),
                            url=str(
                                body.get("url")
                                or ("/admin" if target_tid == "admin_self" else "/pickup")
                            ),
                            caller_token_id=principal.token_id,
                        )
                        if target_tid != "admin_self":
                            daemon.publish_event(
                                "custom_alert",
                                "all",
                                {
                                    "target_token_id": res["target_token_id"],
                                    "title": res["title"],
                                    "body": res["body"],
                                    "urgent": bool(body.get("urgent", True)),
                                },
                            )
                        self._send_json(200, res)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["clockwork", "run"]
                ):
                    store_id = parts[2]
                    gear_id = str(body.get("gear_id") or body.get("gear_key") or "").strip() or None
                    try:
                        self._send_json(200, daemon.trigger_gear(store_id, gear_id=gear_id))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sales", "confirm"]
                ):
                    store_id = parts[2]
                    sku_id = str(body.get("sku_id") or "").strip()
                    if not sku_id:
                        self._send_json(400, {"error": "sku_id is required"})
                        return
                    try:
                        result = daemon.confirm_remote_sale(
                            store_id,
                            sku_id=sku_id,
                            sold_price_krw=int(body.get("sold_price_krw", 0)),
                            channel_code=str(body.get("channel_code") or "karrot"),
                            hide_bunjang=bool(body.get("hide_bunjang", True)),
                        )
                        self._send_json(200, result)
                    except (KeyError, ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3] == "clockwork"
                    and parts[4] in {"pause", "resume"}
                ):
                    store_id = parts[2]
                    paused = parts[4] == "pause"
                    try:
                        self._send_json(
                            200,
                            daemon.set_clockwork_paused(store_id, paused=paused),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["exceptions", "action"]
                ):
                    store_id = parts[2]
                    action = str(body.get("action") or "").strip()
                    item_id = str(body.get("item_id") or "").strip()
                    raw_price = body.get("price_krw")
                    price_krw = (
                        int(raw_price)
                        if raw_price is not None and not isinstance(raw_price, bool)
                        else None
                    )
                    try:
                        result = daemon.handle_exception_action(
                            store_id,
                            item_id=item_id,
                            action=action,
                            price_krw=price_krw,
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["pickup", "toggle"]
                ):
                    store_id = unquote(parts[2])
                    if not self._require_store_access(principal, store_id):
                        return
                    channel_code = str(body.get("channel_code") or "").strip()
                    item_key = str(body.get("item_key") or "").strip()
                    picked_up = bool(body.get("picked_up", False))
                    try:
                        result = daemon.toggle_pickup_mark(
                            store_id,
                            channel_code=channel_code,
                            item_key=item_key,
                            picked_up=picked_up,
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "scan", "start"]
                ):
                    store_id = unquote(parts[2])
                    mode = str(body.get("mode") or "incremental").strip()
                    raw_days = body.get("days", 3)
                    try:
                        days = int(raw_days)
                        result = daemon.start_band_scan(store_id, mode=mode, days=days)
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "winner-mention", "test"]
                ):
                    store_id = unquote(parts[2])
                    if not principal.is_admin:
                        self._send_json(403, {"error": "관리자 마스터 토큰 전용 기능입니다."})
                        return
                    raw_price = body.get("winning_price_krw")
                    try:
                        price_val = (
                            int(raw_price)
                            if raw_price is not None and str(raw_price).strip() != ""
                            else None
                        )
                        result = daemon.test_damine_winner_mention(
                            store_id,
                            post_url=str(body.get("post_url") or ""),
                            title_query=str(body.get("title_query") or "Test"),
                            buyer_nickname=str(body.get("buyer_nickname") or ""),
                            winning_price_krw=price_val,
                            dry_run=bool(body.get("dry_run", False)),
                            require_mention_tag=bool(body.get("require_mention_tag", True)),
                            skip_if_already_posted=bool(body.get("skip_if_already_posted", False)),
                            allow_seller_bids=bool(body.get("allow_seller_bids", True)),
                        )
                        self._send_json(200, result)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "permission"]
                ):
                    store_id = unquote(parts[2])
                    if not principal.can_access_consolidated:
                        self._send_json(403, {"error": "관리자 또는 다미네 토큰 전용 기능입니다."})
                        return
                    target_label = str(body.get("target_label") or "").strip()
                    if not target_label:
                        self._send_json(400, {"error": "target_label이 필요합니다."})
                        return
                    try:
                        result = daemon.set_damine_band_comment_permission(
                            store_id,
                            target_label=target_label,
                        )
                        self._send_json(200, result)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "winner-mention", "auto-close"]
                ):
                    store_id = unquote(parts[2])
                    if not principal.is_admin:
                        self._send_json(403, {"error": "관리자 마스터 토큰 전용 기능입니다."})
                        return
                    try:
                        result = daemon.run_damine_auto_close_winner_mentions(
                            store_id,
                            dry_run=bool(body.get("dry_run", False)),
                            max_posts=int(body.get("max_posts") or 300),
                            max_posts_per_account=int(body.get("max_posts_per_account") or 60),
                            target_date=str(body.get("target_date") or ""),
                            max_tabs=int(body.get("max_tabs") or 4),
                            use_uploader_urls=bool(body.get("use_uploader_urls", True)),
                        )
                        self._send_json(200, result)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return

                if (
                    len(parts) == 8
                    and parts[:2] == ["api", "stores"]
                    and parts[3:6] == ["band", "winner-mention", "review-queue"]
                    and parts[7] == "resolve"
                ):
                    store_id = unquote(parts[2])
                    review_id = unquote(parts[6])
                    if not principal.can_access_consolidated:
                        self._send_json(403, {"error": "관리자 또는 다미네 토큰 전용 기능입니다."})
                        return
                    raw_price = body.get("winning_price_krw")
                    try:
                        price_val = (
                            int(raw_price)
                            if raw_price is not None and str(raw_price).strip() != ""
                            else None
                        )
                        result = daemon.resolve_damine_winner_review_item(
                            store_id,
                            review_id,
                            action=str(body.get("action") or "post"),
                            buyer_nickname=str(body.get("buyer_nickname") or ""),
                            winning_price_krw=price_val,
                            dry_run=bool(body.get("dry_run", False)),
                        )
                        self._send_json(200, result)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["band", "winner-mention", "batch"]
                ):
                    store_id = unquote(parts[2])
                    if not principal.is_admin:
                        self._send_json(403, {"error": "관리자 마스터 토큰 전용 기능입니다."})
                        return
                    raw_rows = body.get("rows")
                    rows = (
                        [r for r in raw_rows if isinstance(r, dict)]
                        if isinstance(raw_rows, list)
                        else []
                    )
                    try:
                        result = daemon.post_damine_winner_mentions_batch(
                            store_id,
                            rows=rows,
                        )
                        self._send_json(200, result)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["bunjang", "sync", "start"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    try:
                        job = daemon.start_bunjang_full_sync(
                            store_id,
                            mode=str(body.get("mode") or "full"),
                            days=int(body.get("days", 30) or 30),
                        )
                        self._send_json(200, {"ok": True, "job": job})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["bunjang", "action"]
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    action = str(body.get("action") or "").strip()
                    if not action:
                        self._send_json(400, {"error": "action is required"})
                        return
                    try:
                        out = daemon.run_bunjang_remote_action(
                            store_id,
                            action,
                            body.get("payload") if isinstance(body.get("payload"), dict) else body,
                        )
                        self._send_json(200, out)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3] == "bunjang"
                    and parts[4] == "publish"
                ):
                    if not self._require_admin(principal):
                        return
                    store_id = unquote(parts[2])
                    raw_ids = body.get("sku_ids")
                    if not isinstance(raw_ids, list):
                        self._send_json(400, {"error": "sku_ids must be a list"})
                        return
                    try:
                        job = daemon.start_bunjang_publish(
                            store_id,
                            sku_ids=[str(x) for x in raw_ids],
                            mode=str(body.get("mode") or "instant"),
                            batch_size=int(body.get("batch_size", 50) or 50),
                            submit=bool(body.get("submit", True)),
                        )
                        self._send_json(200, {"ok": True, "job": job})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 6
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["rotation", "publish", "start"]
                ):
                    store_id = unquote(parts[2])
                    raw_ids = body.get("sku_ids")
                    sku_ids = list(raw_ids) if isinstance(raw_ids, list) else []
                    raw_price = body.get("start_price_krw")
                    try:
                        start_price = (
                            int(raw_price)
                            if raw_price is not None and str(raw_price).strip() != ""
                            else None
                        )
                        result = daemon.start_rotation_publish(
                            store_id,
                            sku_ids=sku_ids,
                            schedule_date=str(body.get("schedule_date") or ""),
                            start_time=str(body.get("start_time") or "10:00"),
                            interval_minutes=int(body.get("interval_minutes") or 10),
                            start_price_krw=start_price,
                            account_mode=str(body.get("account_mode") or "both"),
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "sku-upsert"]
                ):
                    store_id = unquote(parts[2])
                    try:
                        self._send_json(200, daemon.sync_upsert_sku(store_id, body))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "band-posts"]
                ):
                    store_id = unquote(parts[2])
                    raw_posts = body.get("band_posts")
                    posts = raw_posts if isinstance(raw_posts, list) else []
                    try:
                        self._send_json(200, daemon.sync_upsert_band_posts(store_id, posts))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "media-check"]
                ):
                    store_id = unquote(parts[2])
                    raw_names = body.get(
                        "filenames",
                        body.get(
                            "files",
                            body.get(
                                "names",
                                body.get(
                                    "filename",
                                    (
                                        parse_qs(urlparse(self.path).query).get("filenames")
                                        or parse_qs(urlparse(self.path).query).get("files")
                                        or parse_qs(urlparse(self.path).query).get("names")
                                        or parse_qs(urlparse(self.path).query).get("filename")
                                        or []
                                    ),
                                ),
                            ),
                        ),
                    )
                    filenames = (
                        [str(raw_names)]
                        if isinstance(raw_names, str)
                        else [str(x) for x in raw_names if x is not None]
                        if isinstance(raw_names, list)
                        else []
                    )
                    try:
                        result = daemon.sync_check_missing_media(store_id, filenames)
                        result["exists"] = (
                            bool(filenames)
                            and int(result.get("existing_count", 0) or 0) > 0
                            and not bool(result.get("missing"))
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:2] == ["api", "stores"]
                    and parts[3:] == ["sync", "media-upload"]
                ):
                    store_id = unquote(parts[2])
                    try:
                        result = daemon.sync_upload_media(
                            store_id,
                            sku_id=str(body.get("sku_id") or ""),
                            filename=str(body.get("filename") or "photo.jpg"),
                            content_b64=str(body.get("content_b64") or ""),
                            sort_order=int(body.get("sort_order") or 0),
                            shot_type=str(body.get("shot_type") or "FRONT"),
                            media_role=str(body.get("media_role") or "STUDIO_SHADOW"),
                            is_primary=bool(body.get("is_primary", True)),
                            media_id=str(body.get("media_id") or ""),
                            target_folder=str(body.get("target_folder") or ""),
                        )
                        self._send_json(200, result)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/hub/token/rotate":
                    try:
                        updated_token = server_ref.rotate_token(
                            str(body.get("new_token") or "").strip() or None
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "token": updated_token,
                                "rotated_at": kst_now().isoformat(),
                            },
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/hub/tokens":
                    try:
                        rec = server_ref._token_registry.create_token(
                            label=str(body.get("label") or ""),
                            role=str(body.get("role") or "pickup"),
                            store_scope=str(body.get("store_scope") or "all"),
                            valid_stores=daemon.store_ids,
                            explicit_token=str(body.get("token") or ""),
                        )
                        daemon.publish_event(
                            "hub_token_created",
                            "hub",
                            {
                                "token_id": rec["token_id"],
                                "role": rec["role"],
                                "store_scope": rec["store_scope"],
                            },
                        )
                        self._send_json(200, {"ok": True, "item": rec})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "hub", "tokens"]
                    and parts[4] in {"rotate", "revoke"}
                ):
                    token_id = unquote(parts[3])
                    action = parts[4]
                    try:
                        if action == "rotate":
                            rec = server_ref._token_registry.rotate_sub_token(
                                token_id,
                                new_token=str(body.get("new_token") or "").strip() or None,
                            )
                            daemon.publish_event(
                                "hub_token_rotated",
                                "hub",
                                {"token_id": rec["token_id"]},
                            )
                        else:
                            rec = server_ref._token_registry.revoke_token(token_id)
                            daemon.publish_event(
                                "hub_token_revoked",
                                "hub",
                                {"token_id": rec["token_id"]},
                            )
                        self._send_json(200, {"ok": True, "item": rec})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/hub/remote-login/start":
                    if not self._require_admin(principal):
                        return
                    try:
                        res = daemon.start_remote_login(
                            str(body.get("store_id") or "ninety_nine"),
                            str(body.get("channel") or "band"),
                            str(body.get("account_id") or "default"),
                        )
                        self._send_json(200, res)
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "hub", "remote-login"]
                    and parts[4] in {"input", "stop"}
                ):
                    if not self._require_admin(principal):
                        return
                    sid = unquote(parts[3])
                    action_ep = parts[4]
                    try:
                        if action_ep == "stop":
                            self._send_json(200, daemon.stop_remote_login(sid))
                        else:
                            self._send_json(
                                200,
                                daemon.dispatch_remote_login_input(
                                    sid,
                                    str(body.get("action") or ""),
                                    body,
                                ),
                            )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

                if path == "/api/hub/sessions/watchdog":
                    if not self._require_admin(principal):
                        return
                    self._send_json(
                        200,
                        daemon.check_all_channel_sessions(
                            ensure_damine_permission_tab=bool(
                                body.get("ensure_permission_tab", True)
                            ),
                            notify_on_logout=bool(body.get("notify", True)),
                        ),
                    )
                    return

                if path == "/api/hub/chrome/cleanup":
                    self._send_json(200, daemon.cleanup_stale_chrome())
                    return

                if path == "/api/hub/storage/cleanup":
                    if not self._require_admin(principal):
                        return
                    self._send_json(
                        200,
                        daemon.run_storage_cleanup(dry_run=bool(body.get("dry_run", False))),
                    )
                    return

                if path == "/api/hub/backup/run":
                    self._send_json(200, daemon.run_daily_sqlite_backup(force=True))
                    return

                if path == "/api/hub/self-update":
                    updater = server_ref._on_self_update
                    if not callable(updater):
                        self._send_json(
                            501,
                            {"error": "Remote self-update is only enabled in headless hub mode"},
                        )
                        return
                    try:
                        force_restart = bool(body.get("force_restart", False))
                        result = updater(force_restart)
                        self._send_json(200, result)
                    except Exception as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

            def _stream_sse(self, principal: AuthPrincipal) -> None:
                with server_ref._sse_lock:
                    if server_ref._active_sse_clients >= server_ref._max_sse_clients:
                        self._send_json(
                            503,
                            {
                                "error": "Too many active SSE streams",
                                "max_sse_clients": server_ref._max_sse_clients,
                            },
                        )
                        return
                    server_ref._active_sse_clients += 1
                ua_low = str(self.headers.get("User-Agent") or "").lower()
                client_hdr = str(self.headers.get("X-NNOS-Client") or "").strip().lower()
                is_desktop_os = client_hdr == "desktop-os" or "ninetynineos" in ua_low
                if is_desktop_os and hasattr(daemon, "set_workstation_sse_delta"):
                    daemon.set_workstation_sse_delta(+1)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-transform")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self._send_security_headers()
                    self.end_headers()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    last_keepalive = time.monotonic()
                    with daemon.event_bus.subscribe() as sub_q:
                        while not server_ref._shutdown_event.is_set():
                            try:
                                ev = sub_q.get(timeout=1.0)
                                if not principal.can_receive_event(ev.event_type, ev.store_id):
                                    continue
                                self.wfile.write(ev.to_sse_frame())
                                self.wfile.flush()
                                last_keepalive = time.monotonic()
                            except queue.Empty:
                                now = time.monotonic()
                                if (now - last_keepalive) >= 15.0:
                                    self.wfile.write(b": keepalive\n\n")
                                    self.wfile.flush()
                                    last_keepalive = now
                                    if is_desktop_os and hasattr(
                                        daemon, "touch_workstation_heartbeat"
                                    ):
                                        daemon.touch_workstation_heartbeat("sse_keepalive")
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    return
                finally:
                    if is_desktop_os and hasattr(daemon, "set_workstation_sse_delta"):
                        daemon.set_workstation_sse_delta(-1)
                    with server_ref._sse_lock:
                        server_ref._active_sse_clients = max(0, server_ref._active_sse_clients - 1)

        self._httpd = _RobustThreadingHTTPServer((self._host, self._port), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="nnos-hub-http",
            daemon=True,
        )
        self._thread.start()
        self._push_manager.start_event_listener(self._daemon.event_bus)
        return self.server_address

    def stop(self) -> None:
        self._shutdown_event.set()
        self._push_manager.stop()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None


__all__ = ["HubApiServer", "detect_lan_ipv4"]
