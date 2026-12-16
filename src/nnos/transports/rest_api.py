"""HTTP REST API transport for Tier-0 official storefront channels (Layer 2)."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import httpx

from nnos.domain.entities import kst_now_iso
from nnos.transports.base import (
    GLOBAL_SESSION_MUTEX_COORDINATOR,
    ForensicBundle,
    SessionLease,
    SessionMutexCoordinator,
    TransportHealth,
    TransportKind,
    sanitize_forensic_label,
)


class RestApiTransport:
    """Stateless, sleep-resilient HTTP JSON transport implementing ``Transport``."""

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str = "",
        transport_id: str = "storefront-rest",
        health_path: str = "/api/os/health",
        timeout_sec: float = 15.0,
        forensic_root: Path | None = None,
        http_transport: httpx.BaseTransport | None = None,
        mutex_coordinator: SessionMutexCoordinator | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError("RestApiTransport.base_url must be non-empty")
        self._base_url = cleaned_url
        self._api_token = api_token.strip()
        self._transport_id = transport_id.strip() or "storefront-rest"
        self._health_path = health_path if health_path.startswith("/") else f"/{health_path}"
        self._timeout_sec = max(1.0, float(timeout_sec))
        self._forensic_root = forensic_root
        self._http_transport = http_transport
        self._mutex = mutex_coordinator or GLOBAL_SESSION_MUTEX_COORDINATOR
        self._client: httpx.Client | None = None
        self._last_exchange: dict[str, Any] = {}

    @property
    def kind(self) -> TransportKind:
        return TransportKind.REST_API

    @property
    def transport_id(self) -> str:
        return self._transport_id

    @property
    def base_url(self) -> str:
        return self._base_url

    def _ensure_client(self) -> httpx.Client:
        if self._client is None or self._client.is_closed:
            headers = {
                "Accept": "application/json",
                "User-Agent": "NinetyNineOS/2.0.5",
            }
            if self._api_token:
                headers["Authorization"] = f"Bearer {self._api_token}"
            self._client = httpx.Client(
                base_url=self._base_url,
                headers=headers,
                timeout=self._timeout_sec,
                transport=self._http_transport,
            )
        return self._client

    def request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Execute a JSON HTTP request and return ``(status_code, parsed_payload)``."""
        client = self._ensure_client()
        req_headers = dict(headers) if headers else None
        response = client.request(
            method.upper(),
            path,
            json=dict(json_body) if json_body is not None else None,
            params=dict(params) if params is not None else None,
            headers=req_headers,
        )
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                payload = {"data": payload}
        except Exception:
            payload = {"raw_text": response.text[:500]}

        self._last_exchange = {
            "method": method.upper(),
            "path": path,
            "status_code": response.status_code,
            "captured_at": kst_now_iso(),
            "response_preview": payload,
        }
        return response.status_code, payload

    def check_transport(self) -> TransportHealth:
        """Probe ``health_path`` without mutating remote storefront state."""
        try:
            status_code, payload = self.request_json("GET", self._health_path)
            connected = 200 <= status_code < 500
            ready = status_code == 200 and bool(payload.get("ok", True))
            detail = str(payload.get("detail") or payload.get("status") or f"HTTP {status_code}")
            return TransportHealth(
                kind=self.kind,
                transport_id=self._transport_id,
                connected=connected,
                target_ready=ready,
                endpoint=f"{self._base_url}{self._health_path}",
                detail=detail,
                metadata={"status_code": status_code, "payload": payload},
            )
        except Exception as exc:
            return TransportHealth(
                kind=self.kind,
                transport_id=self._transport_id,
                connected=False,
                target_ready=False,
                endpoint=f"{self._base_url}{self._health_path}",
                detail=f"REST health check failed: {exc}",
            )

    def acquire_session(
        self,
        purpose: str = "session",
        *,
        timeout_sec: float | None = None,
        blocking: bool = True,
    ) -> AbstractContextManager[SessionLease]:
        return self._mutex.acquire(
            transport_id=self._transport_id,
            resource_key=f"rest:{self._base_url}",
            kind=self.kind,
            purpose=purpose,
            timeout_sec=timeout_sec,
            blocking=blocking,
        )

    def heal_after_sleep(self) -> TransportHealth:
        self.close()
        return self.check_transport()

    def capture_forensics(self, label: str) -> ForensicBundle:
        slug = sanitize_forensic_label(label)
        root = self._forensic_root or Path(tempfile.gettempdir()) / "nnos_forensics"
        bundle_dir = root / f"{self._transport_id}_{slug}"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        exchange_path = bundle_dir / "last_exchange.json"
        exchange_path.write_text(
            json.dumps(self._last_exchange, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return ForensicBundle(
            transport_id=self._transport_id,
            kind=self.kind,
            label=slug,
            bundle_dir=bundle_dir,
            captured_at=kst_now_iso(),
            artifacts={"last_exchange": exchange_path},
            metadata=dict(self._last_exchange),
        )

    def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            self._client.close()
        self._client = None


__all__ = ["RestApiTransport"]
