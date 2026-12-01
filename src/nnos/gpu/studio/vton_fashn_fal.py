"""Commercial FASHN virtual try-on backend on fal.ai (PR-4.14).

This module intentionally stays tiny and dependency-free at runtime:

* It implements :class:`~nnos.gpu.studio.vton_catvton.VtonBackend` so the existing
  ``CatVTONPlugin`` orchestration, output filename guard, and SKU media registration
  pipeline can be reused unchanged.
* It never occupies local GPU VRAM (``estimated_vram_mb == 0``) and is safe to use while
  the local :class:`~nnos.gpu.vram_orchestrator.VRAMOrchestrator` is at ``GPUTier.NONE``.
* All HTTP traffic uses the standard library (``urllib.request`` + Base64 Data URIs); no
  additional packages are required.
* Calls are only made when a caller explicitly invokes ``generate_tryon``. Nothing in the
  intake pipeline constructs or calls this backend automatically.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from nnos.config.secure_store import SecureStore
from nnos.gpu.studio.vton_catvton import (
    GarmentPart,
    normalize_garment_part,
    validate_template_path,
)
from nnos.gpu.vram_orchestrator import GpuError, GPUTier

logger = logging.getLogger(__name__)

FAL_API_KEY_STORE_NAME: Final[str] = "fal_api_key"
FAL_API_KEY_ENV: Final[str] = "FAL_KEY"
DEFAULT_FASHN_MODEL_ID: Final[str] = "fal-ai/fashn/tryon/v1.5"
DEFAULT_FASHN_ENDPOINT_URL: Final[str] = (
    f"https://fal.run/{DEFAULT_FASHN_MODEL_ID}"
)
DEFAULT_FASHN_TIMEOUT_SEC: Final[float] = 120.0
FASHN_ESTIMATED_COST_USD: Final[float] = 0.075
FASHN_ESTIMATED_COST_KRW: Final[int] = 100
FASHN_LOCAL_VRAM_MB: Final[int] = 0
FASHN_CATEGORY_AUTO: Final[str] = "auto"
FASHN_CATEGORY_BY_GARMENT_PART: Final[Mapping[str, str]] = {
    GarmentPart.UPPER.value: "tops",
    GarmentPart.LOWER.value: "bottoms",
    GarmentPart.OVERALL.value: "one-pieces",
}

_DEFAULT_JPEG_QUALITY: Final[int] = 92
_HTTP_ERROR_DETAIL_LIMIT: Final[int] = 1_000


class FashnVtonError(GpuError):
    """Base error for the commercial fal.ai FASHN try-on backend."""


class FashnConfigurationError(FashnVtonError):
    """Raised when no fal.ai API key is available for a paid FASHN request."""


class FashnTransportError(FashnVtonError):
    """Raised when the fal.ai HTTP request or result download fails before decoding."""


class FashnHttpError(FashnTransportError):
    """Raised when fal.ai returns a non-success HTTP status code."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = int(status_code)
        self.detail = detail
        super().__init__(f"HTTP {self.status_code}: {detail[:_HTTP_ERROR_DETAIL_LIMIT]}")


class FashnResponseError(FashnVtonError):
    """Raised when fal.ai returns a malformed or unsupported try-on response."""


@runtime_checkable
class HttpTransport(Protocol):
    """Injectable HTTP transport used by deterministic unit tests."""

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        """Execute one JSON POST and return the decoded response object."""
        ...

    def get_bytes(self, url: str, *, timeout_sec: float) -> bytes:
        """Download result bytes from an HTTPS URL."""
        ...


def _extract_error_detail(exc: HTTPError) -> str:
    detail = str(exc.reason or "fal.ai HTTP error")
    try:
        raw_body = exc.read().decode("utf-8", errors="replace")
    except (OSError, UnicodeError):
        return detail
    try:
        parsed: Any = json.loads(raw_body)
    except json.JSONDecodeError:
        return raw_body.strip() or detail
    if isinstance(parsed, Mapping):
        for key in ("detail", "error", "message"):
            value = parsed.get(key)
            if isinstance(value, Mapping):
                message = value.get("message")
                if message:
                    return str(message)
            elif value:
                return str(value)
    return raw_body.strip() or detail


class UrllibHttpTransport:
    """Standard-library ``urllib.request`` implementation of :class:`HttpTransport`."""

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged_headers = {"Content-Type": "application/json", **dict(headers)}
        request = Request(url, data=encoded, headers=merged_headers, method="POST")
        try:
            with urlopen(request, timeout=timeout_sec) as response:  # noqa: S310
                raw_body = response.read().decode("utf-8")
        except HTTPError as exc:
            raise FashnHttpError(exc.code, _extract_error_detail(exc)) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise FashnTransportError(f"fal.ai network request failed: {exc}") from exc

        try:
            decoded: Any = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise FashnTransportError("fal.ai response was not valid JSON") from exc
        if not isinstance(decoded, Mapping):
            raise FashnTransportError("fal.ai response root must be a JSON object")
        return {str(key): value for key, value in decoded.items()}

    def get_bytes(self, url: str, *, timeout_sec: float) -> bytes:
        request = Request(url, headers={"Accept": "image/jpeg,image/png,*/*"}, method="GET")
        try:
            with urlopen(request, timeout=timeout_sec) as response:  # noqa: S310
                return bytes(response.read())
        except HTTPError as exc:
            raise FashnHttpError(exc.code, _extract_error_detail(exc)) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise FashnTransportError(f"fal.ai result download failed: {exc}") from exc


def resolve_fal_api_key(
    secure_store: SecureStore | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the fal.ai key from DPAPI storage first, then the ``FAL_KEY`` environment."""
    if secure_store is not None:
        try:
            stored = secure_store.get(FAL_API_KEY_STORE_NAME).strip()
        except Exception as exc:  # pragma: no cover - defensive DPAPI failure path
            logger.warning("Unable to read fal.ai API key from SecureStore: %s", exc)
        else:
            if stored:
                return stored
    source = environ if environ is not None else os.environ
    return str(source.get(FAL_API_KEY_ENV, "")).strip()


def map_fashn_category(garment_part: str) -> str:
    """Map ``upper``/``lower``/``overall`` to FASHN ``tops``/``bottoms``/``one-pieces``."""
    try:
        normalized = normalize_garment_part(garment_part)
    except ValueError:
        return FASHN_CATEGORY_AUTO
    return FASHN_CATEGORY_BY_GARMENT_PART.get(normalized, FASHN_CATEGORY_AUTO)


def encode_jpeg_data_uri(image: Image.Image, *, quality: int = _DEFAULT_JPEG_QUALITY) -> str:
    """Encode an EXIF-oriented RGB JPEG Base64 Data URI for the fal.ai payload."""
    if not 1 <= quality <= 100:
        raise ValueError(f"quality must be in [1, 100], got {quality}")
    oriented = ImageOps.exif_transpose(image)
    buffer = io.BytesIO()
    oriented.convert("RGB").save(
        buffer,
        format="JPEG",
        quality=quality,
        optimize=True,
    )
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _decode_data_uri(data_uri: str) -> bytes:
    header, separator, payload = data_uri.partition(",")
    if not separator or not header.startswith("data:") or ";base64" not in header:
        raise FashnResponseError("fal.ai returned an unsupported data URI image")
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FashnResponseError("fal.ai returned invalid Base64 image data") from exc


def _open_image_bytes(data: bytes) -> Image.Image:
    try:
        with Image.open(io.BytesIO(data)) as opened:
            result = ImageOps.exif_transpose(opened).convert("RGB")
            result.load()
            return result
    except (OSError, ValueError) as exc:
        raise FashnResponseError("fal.ai returned an unreadable image payload") from exc


def _build_payload(
    model_image: Image.Image,
    garment_image: Image.Image,
    garment_part: str,
    *,
    jpeg_quality: int,
) -> dict[str, Any]:
    return {
        "model_image": encode_jpeg_data_uri(model_image, quality=jpeg_quality),
        "garment_image": encode_jpeg_data_uri(garment_image, quality=jpeg_quality),
        "category": map_fashn_category(garment_part),
        "mode": "quality",
        "garment_photo_type": "flat-lay",
        "num_samples": 1,
        "output_format": "jpeg",
        "sync_mode": True,
    }


class FalFashnVtonBackend:
    """Paid, single-item FASHN try-on backend for the fal.ai HTTP API.

    The backend is deliberately stateless after construction: ``load()``/``unload()`` are
    no-ops because inference happens on fal.ai, so ``estimated_vram_mb`` stays ``0`` and the
    caller may run it under ``GPUTier.NONE`` without evicting local Tier A/B models.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secure_store: SecureStore | None = None,
        transport: HttpTransport | None = None,
        endpoint_url: str | None = None,
        model_id: str = DEFAULT_FASHN_MODEL_ID,
        timeout_sec: float = DEFAULT_FASHN_TIMEOUT_SEC,
        jpeg_quality: int = _DEFAULT_JPEG_QUALITY,
    ) -> None:
        cleaned_model_id = model_id.strip().strip("/")
        if not cleaned_model_id:
            raise ValueError("model_id must be non-empty")
        if timeout_sec <= 0:
            raise ValueError(f"timeout_sec must be > 0, got {timeout_sec}")
        if not 1 <= jpeg_quality <= 100:
            raise ValueError(f"jpeg_quality must be in [1, 100], got {jpeg_quality}")
        resolved_endpoint = (
            endpoint_url.strip()
            if endpoint_url is not None and endpoint_url.strip()
            else f"https://fal.run/{cleaned_model_id}"
        )
        self._explicit_api_key = api_key.strip() if api_key is not None else ""
        self._secure_store = secure_store
        self._transport: HttpTransport = transport or UrllibHttpTransport()
        self._endpoint_url = resolved_endpoint
        self._model_id = cleaned_model_id
        self._timeout_sec = float(timeout_sec)
        self._jpeg_quality = int(jpeg_quality)
        self._loaded = False

    @property
    def model_id(self) -> str:
        """Stable backend identifier used by the owning ``CatVTONPlugin``."""
        return "vton_fashn_fal"

    @property
    def fashn_model_id(self) -> str:
        """fal.ai model path (default ``fal-ai/fashn/tryon/v1.5``)."""
        return self._model_id

    @property
    def endpoint_url(self) -> str:
        """Fully resolved fal.ai HTTP endpoint."""
        return self._endpoint_url

    @property
    def tier(self) -> GPUTier:
        """Remote execution never claims local VRAM, so it runs under ``GPUTier.NONE``."""
        return GPUTier.NONE

    @property
    def estimated_vram_mb(self) -> int:
        """Local GPU VRAM occupied by this backend (always ``0 MB``)."""
        return FASHN_LOCAL_VRAM_MB

    @property
    def is_loaded(self) -> bool:
        """Return whether :meth:`load` has been called; no weights are materialized."""
        return self._loaded

    def load(self) -> None:
        """Mark the remote backend ready without touching local CUDA state."""
        self._loaded = True

    def unload(self) -> None:
        """Drop the ready flag; there are no local weights or CUDA references to release."""
        self._loaded = False

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key
        key = resolve_fal_api_key(self._secure_store)
        if not key:
            raise FashnConfigurationError(
                "fal.ai API 키가 설정되지 않았습니다. "
                "[⚙ 설정 · 로그인]에서 'fal.ai API 키 (프리미엄 착샷 전용)'를 저장하거나 "
                "FAL_KEY 환경변수를 설정하세요."
            )
        return key

    def set_api_key(self, api_key: str | None) -> None:
        """Replace the in-memory API key after the settings UI saves or clears it."""
        self._explicit_api_key = api_key.strip() if api_key is not None else ""

    def _download_result(self, url: str) -> bytes:
        if url.startswith("data:"):
            return _decode_data_uri(url)
        if not url.startswith(("https://", "http://")):
            raise FashnResponseError(
                f"fal.ai returned an unsupported image URL scheme: {url[:32]!r}"
            )
        try:
            return self._transport.get_bytes(url, timeout_sec=self._timeout_sec)
        except FashnVtonError:
            raise
        except Exception as exc:
            raise FashnTransportError(
                f"fal.ai result download failed: {type(exc).__name__}: {exc}"
            ) from exc

    def _decode_response(self, response: Mapping[str, Any]) -> Image.Image:
        images = response.get("images")
        if (
            not isinstance(images, Sequence)
            or isinstance(images, str | bytes)
            or not images
        ):
            raise FashnResponseError("fal.ai response contains no generated try-on image")
        first = images[0]
        raw_url: object
        if isinstance(first, str):
            raw_url = first
        elif isinstance(first, Mapping):
            raw_url = first.get("url")
        else:
            raw_url = None
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise FashnResponseError("fal.ai response image is missing a URL")
        return _open_image_bytes(self._download_result(raw_url.strip()))

    def generate_tryon(
        self,
        garment_image: Image.Image,
        model_template_path: Path,
        garment_part: str,
    ) -> Image.Image:
        """Generate exactly one commercial FASHN try-on image via fal.ai.

        The caller must have already obtained explicit user approval; this method performs
        no batching and makes exactly one paid HTTP request per invocation.
        """
        if not isinstance(garment_image, Image.Image):
            raise TypeError(
                f"garment_image must be PIL.Image.Image, got {type(garment_image).__name__}"
            )
        api_key = self._resolve_api_key()
        template_path = validate_template_path(model_template_path)
        with Image.open(template_path) as opened_template:
            model_image = ImageOps.exif_transpose(opened_template).convert("RGB")
        payload = _build_payload(
            model_image,
            garment_image,
            garment_part,
            jpeg_quality=self._jpeg_quality,
        )
        headers = {
            "Authorization": f"Key {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            response = self._transport.post_json(
                self._endpoint_url,
                headers=headers,
                payload=payload,
                timeout_sec=self._timeout_sec,
            )
        except FashnVtonError:
            raise
        except Exception as exc:
            raise FashnTransportError(
                f"fal.ai request failed: {type(exc).__name__}: {exc}"
            ) from exc
        return self._decode_response(response)


__all__ = [
    "DEFAULT_FASHN_ENDPOINT_URL",
    "DEFAULT_FASHN_MODEL_ID",
    "DEFAULT_FASHN_TIMEOUT_SEC",
    "FAL_API_KEY_ENV",
    "FAL_API_KEY_STORE_NAME",
    "FASHN_CATEGORY_AUTO",
    "FASHN_CATEGORY_BY_GARMENT_PART",
    "FASHN_ESTIMATED_COST_KRW",
    "FASHN_ESTIMATED_COST_USD",
    "FASHN_LOCAL_VRAM_MB",
    "FalFashnVtonBackend",
    "FashnConfigurationError",
    "FashnHttpError",
    "FashnResponseError",
    "FashnTransportError",
    "FashnVtonError",
    "HttpTransport",
    "UrllibHttpTransport",
    "encode_jpeg_data_uri",
    "map_fashn_category",
    "resolve_fal_api_key",
]
