"""Import-time compatibility for the shell's optional catalog/AI helpers.

The BAND posting modules are self-contained, but the shell catalog module also
imports services outside the eight-file BAND engine.  The OS does not ship those
shell services, so this module keeps the original catalog module importable while
failing explicitly if its optional, non-OS catalog workflow is invoked.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.domain.normalization import (
    DEFAULT_LUXURY_BRANDS,
    canonical_brand,
    is_luxury_brand,
    normalize_size,
)

ROLE_MODELS = {
    "band": "google/gemini-2.5-flash-lite",
    "grouping": "google/gemini-2.5-flash-lite",
}
ROUTING_VERSION = "nnos-shell-band-catalog-import-compat"


def _unsupported(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError(
        "ninety-nine-shell BAND catalog analysis is not part of the OS posting bridge."
    )


build_grouping_session = _unsupported
_post_json = _unsupported
_compress_image = _unsupported


def load_openrouter_settings(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
    key = SecureStore(default_secure_store_path(StorageConfig.load())).get(
        "openrouter_api_key"
    )
    return key, ROLE_MODELS["band"]


class RoutedOpenRouterProvider:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        _unsupported()


class KnowledgeBase:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        _unsupported()


@dataclass(frozen=True, slots=True)
class VisionClassifierConfig:
    api_key: str
    model: str
    fallback_model: str = ""


class ProductImage:
    def __init__(self, path: str) -> None:
        self.path = path


class ProductItem:
    def __init__(self, image_paths: list[str], *, id: str = "") -> None:
        self.image_paths = image_paths
        self.images: list[ProductImage] = []
        self.id = id

    def set_images(self, images: list[ProductImage]) -> None:
        self.images = images

    def mark_manual(self, _name: str) -> None:
        return None


def _product_from_payload(_payload: dict[str, Any]) -> ProductItem | None:
    return None


def _product_payload(_product: ProductItem) -> dict[str, Any]:
    return {}


class WorkerCancelled(Exception):
    pass


__all__ = [
    "DEFAULT_LUXURY_BRANDS",
    "KnowledgeBase",
    "ProductImage",
    "ProductItem",
    "ROLE_MODELS",
    "ROUTING_VERSION",
    "RoutedOpenRouterProvider",
    "VisionClassifierConfig",
    "WorkerCancelled",
    "_compress_image",
    "_post_json",
    "_product_from_payload",
    "_product_payload",
    "build_grouping_session",
    "canonical_brand",
    "is_luxury_brand",
    "load_openrouter_settings",
    "normalize_size",
]
