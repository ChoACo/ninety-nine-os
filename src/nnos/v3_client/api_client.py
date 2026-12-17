"""Thread-safe HTTP client for Main PC -> Server PC communication (no local SQLite)."""

from __future__ import annotations

import time
from typing import Any

import httpx

from nnos.v3_client.config import ClientSettings


class ServerApiClient:
    """Stateless, thread-safe API client with per-request timeout (no shared mutation)."""

    def __init__(
        self,
        settings: ClientSettings | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings or ClientSettings.from_env()
        headers: dict[str, str] = {"User-Agent": "NinetyNineOS-v3-MainClient/3.0"}
        if self._settings.admin_token:
            headers["Authorization"] = f"Bearer {self._settings.admin_token}"
        self._client = httpx.Client(
            base_url=self._settings.server_url,
            headers=headers,
            timeout=self._settings.timeout_sec,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ServerApiClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        req_timeout = timeout_sec if timeout_sec is not None else self._settings.timeout_sec
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    content=content,
                    timeout=req_timeout,
                )
                if resp.status_code in {502, 503, 504} and attempt < 2:
                    time.sleep(0.3 * (2**attempt))
                    continue
                resp.raise_for_status()
                return dict(resp.json())
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.3 * (2**attempt))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def upload_media_bytes(
        self,
        store_id: str,
        *,
        sha256: str,
        filename: str,
        data: bytes,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v3/ingest/media",
            params={"store_id": store_id, "sha256": sha256, "filename": filename},
            content=data,
            timeout_sec=max(float(self._settings.timeout_sec), 30.0),
        )

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/api/v3/health")

    def list_stores(self) -> dict[str, Any]:
        return self._request("GET", "/api/v3/stores")

    def list_skus(
        self,
        store_id: str,
        *,
        q: str = "",
        state: str = "",
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v3/stores/{store_id}/skus",
            params={"q": q, "state": state, "limit": limit, "offset": offset},
        )

    def get_sku(self, store_id: str, sku_code: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v3/stores/{store_id}/skus/{sku_code}")

    def upload_analyzed_sku(
        self,
        *,
        store_id: str,
        sku_code: str,
        title: str,
        brand: str = "",
        category: str = "기타",
        size_label: str = "Free",
        gender_target: str = "MEN",
        price_krw: int = 0,
        band_price_krw: int = 0,
        description: str = "",
        media_hashes: list[str] | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        payload = {
            "store_id": store_id,
            "sku_code": sku_code,
            "title": title,
            "brand": brand,
            "category": category,
            "size_label": size_label,
            "gender_target": gender_target,
            "price_krw": price_krw,
            "band_price_krw": band_price_krw,
            "description": description,
            "media_hashes": list(media_hashes or []),
        }
        return self._request(
            "POST", "/api/v3/ingest/sku", json_body=payload, timeout_sec=timeout_sec
        )

    def enqueue_job(
        self,
        *,
        store_id: str,
        job_type: str,
        payload: dict[str, Any] | None = None,
        priority: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v3/jobs",
            json_body={
                "store_id": store_id,
                "job_type": job_type,
                "payload": dict(payload or {}),
                "priority": priority,
            },
        )

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v3/jobs/{job_id}")

    def damine_lockout(self) -> dict[str, Any]:
        return self._request("GET", "/api/v3/ops/damine/lockout")

    def run_backup(self, store_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v3/ops/backup/{store_id}", timeout_sec=60.0)