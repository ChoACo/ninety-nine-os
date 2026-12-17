"""Security primitives: auto-pruning IP rate limiter, headers, and RBAC token auth."""

from __future__ import annotations

import threading
import time
from collections.abc import Awaitable, Callable

from fastapi import Header, HTTPException, Query, Request, Response, status
from starlette.middleware.base import BaseHTTPMiddleware

from nnos.hub.auth_tokens import AuthPrincipal


class AuthRateLimiter:
    """Tracks auth failures per IP and prunes expired blocks automatically."""

    def __init__(
        self,
        *,
        max_failures: int = 10,
        window_sec: float = 300.0,
        block_sec: float = 600.0,
    ) -> None:
        self._max_failures = max_failures
        self._window_sec = window_sec
        self._block_sec = block_sec
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def prune(self, now: float | None = None) -> int:
        ts = now if now is not None else time.monotonic()
        removed = 0
        with self._lock:
            expired_blocks = [ip for ip, until in self._blocked_until.items() if until <= ts]
            for ip in expired_blocks:
                self._blocked_until.pop(ip, None)
                removed += 1
            cutoff = ts - self._window_sec
            empty_ips: list[str] = []
            for ip, stamps in self._failures.items():
                kept = [s for s in stamps if s > cutoff]
                if kept:
                    self._failures[ip] = kept
                else:
                    empty_ips.append(ip)
            for ip in empty_ips:
                self._failures.pop(ip, None)
                removed += 1
        return removed

    def is_blocked(self, ip: str, now: float | None = None) -> bool:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            until = self._blocked_until.get(ip)
            if until is None:
                return False
            if until <= ts:
                self._blocked_until.pop(ip, None)
                return False
            return True

    def record_failure(self, ip: str, now: float | None = None) -> bool:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            if len(self._failures) > 1024 or len(self._blocked_until) > 1024:
                self._prune_unlocked(ts)
            cutoff = ts - self._window_sec
            stamps = [s for s in self._failures.get(ip, []) if s > cutoff]
            stamps.append(ts)
            self._failures[ip] = stamps
            if len(stamps) >= self._max_failures:
                self._blocked_until[ip] = ts + self._block_sec
                self._failures.pop(ip, None)
                return True
            return False

    def _prune_unlocked(self, ts: float) -> None:
        for ip in [k for k, v in self._blocked_until.items() if v <= ts]:
            self._blocked_until.pop(ip, None)
        cutoff = ts - self._window_sec
        for ip in list(self._failures.keys()):
            kept = [s for s in self._failures[ip] if s > cutoff]
            if kept:
                self._failures[ip] = kept
            else:
                self._failures.pop(ip, None)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds standard hardening headers and enforces max request body size."""

    def __init__(self, app: object, *, max_body_bytes: int = 16 * 1024 * 1024) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._max_body_bytes = max_body_bytes

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        content_len = request.headers.get("content-length")
        if content_len and content_len.isdigit() and int(content_len) > self._max_body_bytes:
            return Response(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE, content="Payload too large"
            )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response


def _extract_token(authorization: str | None, query_token: str | None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return (query_token or "").strip()


_TRUSTED_PROXY_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def _extract_client_ip(request: Request) -> str:
    """Resolve true client IP behind Cloudflare Tunnel without enabling direct IP spoofing."""
    raw_host = (request.client.host if request.client and request.client.host else "").strip()
    if raw_host in _TRUSTED_PROXY_HOSTS or not raw_host:
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff
    return raw_host or "unknown"


def resolve_principal(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> AuthPrincipal | None:
    """Authenticate Bearer or ?token= via HubTokenRegistry (fail-closed on public bind)."""
    reg = getattr(request.app.state, "token_registry", None)
    settings = getattr(request.app.state, "settings", None)
    if reg is None or not reg.is_auth_required():
        if (
            settings is not None
            and getattr(settings, "env", "test") != "test"
            and getattr(settings, "host", "127.0.0.1") not in {"127.0.0.1", "localhost", "::1"}
        ):
            raise HTTPException(
                status_code=503,
                detail="Fail-closed: NNOS_ADMIN_TOKEN must be configured for non-local bind.",
            )
        return None
    limiter: AuthRateLimiter = request.app.state.rate_limiter
    client_ip = _extract_client_ip(request)
    if limiter.is_blocked(client_ip):
        raise HTTPException(status_code=429, detail="Too many authentication failures")

    try:
        provided = _extract_token(authorization, token)
        principal = reg.authenticate(provided) if provided else None
    except Exception as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or malformed authentication token"
        ) from exc
    if principal is None:
        limiter.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    return principal


def verify_any_token(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> AuthPrincipal | None:
    """Allow either Admin or Pickup staff token."""
    return resolve_principal(request, authorization, token)


def verify_admin_token(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> AuthPrincipal | None:
    """Require Admin role when authentication is enabled."""
    principal = resolve_principal(request, authorization, token)
    if principal is not None and not principal.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return principal


def require_store_access(store_id: str, principal: AuthPrincipal | None) -> None:
    """Enforce per-store RBAC when a scoped token principal is active."""
    if principal is not None and not principal.can_access_store(store_id):
        raise HTTPException(
            status_code=403,
            detail=f"Store access denied for {store_id}",
        )


def require_consolidated_access(principal: AuthPrincipal | None) -> None:
    """Enforce cross-store consolidated pickup RBAC."""
    if principal is not None and not principal.can_access_consolidated:
        raise HTTPException(
            status_code=403,
            detail="Consolidated cross-store access denied",
        )
