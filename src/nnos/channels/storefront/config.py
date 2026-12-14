"""Configuration contract for Tier-0 Storefront REST channel (v2.0.5)."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_STOREFRONT_BASE_URL = "https://www.ninety-nine-vintage.store"


@dataclass(frozen=True, slots=True)
class StorefrontConfig:
    """Decoupled REST endpoint configuration for the owned storefront."""

    base_url: str = DEFAULT_STOREFRONT_BASE_URL
    api_token: str = ""
    account_id: str = "default"
    store_slug: str = "ninety-nine"
    timeout_sec: float = 15.0

    @classmethod
    def from_env(
        cls,
        *,
        store_slug: str = "ninety-nine",
        account_id: str = "default",
    ) -> StorefrontConfig:
        base_url = (
            os.environ.get("NNOS_STOREFRONT_BASE_URL", DEFAULT_STOREFRONT_BASE_URL).strip()
            or DEFAULT_STOREFRONT_BASE_URL
        )
        api_token = os.environ.get("NNOS_STOREFRONT_API_TOKEN", "").strip()
        raw_timeout = os.environ.get("NNOS_STOREFRONT_TIMEOUT_SEC", "15.0").strip()
        try:
            timeout_sec = max(1.0, float(raw_timeout))
        except ValueError:
            timeout_sec = 15.0
        return cls(
            base_url=base_url.rstrip("/"),
            api_token=api_token,
            account_id=account_id.strip() or "default",
            store_slug=store_slug.strip() or "ninety-nine",
            timeout_sec=timeout_sec,
        )


__all__ = ["DEFAULT_STOREFRONT_BASE_URL", "StorefrontConfig"]
