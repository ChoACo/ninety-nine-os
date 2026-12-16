"""Explicitly invoked OpenRouter editorial lookbook image generation."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from nnos.intelligence.openrouter_client import OPENROUTER_CHAT_COMPLETIONS_URL

LOOKBOOK_MODELS: dict[str, tuple[str, int]] = {
    "Gemini 3.1 Flash Image (~95원)": ("google/gemini-3.1-flash-image", 95),
    "GPT Image 2 (~20원)": ("openai/gpt-image-2", 20),
}
DEFAULT_LOOKBOOK_MODEL = "google/gemini-3.1-flash-image"
_NO_TEXT = (
    "Strictly NO text, NO typography, NO logos added, NO AI watermark, "
    "NO corner badge, NO border, NO frame. Do not add labels, signatures, "
    "brand marks, UI elements, or any written characters."
)
MAX_PROVIDER_IMAGE_BYTES = 50 * 1_024 * 1_024


class OpenRouterLookbookError(RuntimeError):
    """Raised when OpenRouter cannot return a decodable editorial image."""


def _data_url(path: Path) -> str:
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
        image.thumbnail((1_200, 1_200), Image.Resampling.LANCZOS)
        encoded = BytesIO()
        image.save(encoded, format="JPEG", quality=90, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(encoded.getvalue()).decode("ascii")


def _editorial_concept(
    *, brand: str, category: str, garment_season: str
) -> tuple[str, str]:
    garment_context = " ".join((brand, category, garment_season)).casefold()
    if any(
        token in garment_context
        for token in (
            "winter", "겨울", "다운", "패딩", "푸퍼", "puffer", "down jacket",
            "아우터",
        )
    ):
        return (
            "WINTER_URBAN_EDITORIAL",
            "A winter-afternoon street editorial in Seongsu or Hannam, in front of "
            "modern concrete architecture and broad steps. Quiet, composed urban air; "
            "soft natural winter daylight. The model walks naturally or rests one hand "
            "in a pocket, photographed from a relaxed three-quarter angle.",
        )
    if any(
        token in garment_context
        for token in ("golf", "골프", "outdoor", "아웃도어", "windbreaker", "바람막이")
    ):
        return (
            "MODERN_LIFESTYLE_OUTDOOR",
            "An open-air lifestyle editorial on a refined modern resort terrace, with "
            "natural stone, considered landscaping and soft daylight. Keep the scene "
            "spacious, understated and contemporary.",
        )
    if any(
        token in garment_context
        for token in (
            "coat", "trench", "jacket", "blazer", "contemporary", "코트", "트렌치",
            "자켓", "재킷", "블레이저", "컨템포러리",
        )
    ):
        return (
            "GALLERY_ARCHITECTURAL",
            "A high-fashion editorial in a minimal gallery lobby or a stone arcade, "
            "near a large window casting soft directional sunlight and dramatic, "
            "natural shadows. Compose to reveal the garment's elegant silhouette.",
        )
    return (
        "CAFE_STREET_CANDID",
        "A candid editorial at a European- or Seongsu-inspired cafe terrace or a quiet "
        "alley combining warm wood and stone walls. Golden-hour natural light; the "
        "model leans lightly on a wall or railing, or looks naturally just off camera.",
    )


def editorial_prompt(
    *,
    gender_target: str,
    brand: str = "",
    category: str = "",
    garment_season: str = "",
) -> str:
    audience = {
        "MEN": "a male adult model",
        "WOMEN": "a female adult model",
        "KIDS": "an age-appropriate child model",
        "UNISEX": "a model whose styling suits the garment",
    }.get(gender_target.upper(), "a model whose styling suits the garment")
    concept_name, location_direction = _editorial_concept(
        brand=brand, category=category, garment_season=garment_season
    )
    return (
        "Create a photorealistic GQ / POPEYE / W Korea / Kinfolk-inspired Korean "
        "fashion-magazine editorial try-on image. Use " + audience + ". "
        f"Editorial concept: {concept_name}. {location_direction} "
        "NEVER flat plain white wall, NEVER studio backdrop, NEVER stiff front-facing "
        "catalog pose, NEVER passport-photo expression or rigid mannequin stance. "
        "Use a natural 50mm or 85mm lens at f/2.0 with gentle shallow depth of field: "
        "let the background fall softly out of focus while the garment's texture, "
        "existing logo and silhouette remain crisp and unmistakably the hero. Add "
        "subtle natural film grain and editorial color grading. Style the full outfit "
        "with coordinated bottoms and shoes, without distracting from the garment. "
        "The reference garment must be preserved with 100% fidelity: do not alter, "
        "reinterpret, replace or redesign its exact color, fabric and texture "
        "(including corduroy, wool or nylon), existing logo or embroidered patch, "
        "buttons, zipper, collar, pattern, proportions, fit or silhouette. "
        "Show the full outfit in a polished, natural editorial composition. "
        "References show the garment; ignore their background. " + _NO_TEXT
    )


def _image_bytes_from_response(response: Mapping[str, Any]) -> bytes:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise OpenRouterLookbookError("OpenRouter returned no image choice")
    message = choices[0].get("message")
    if not isinstance(message, Mapping):
        raise OpenRouterLookbookError("OpenRouter response has no message")
    candidates: list[str] = []
    images = message.get("images")
    if isinstance(images, list):
        for item in images:
            if isinstance(item, Mapping):
                image_url = item.get("image_url")
                if isinstance(image_url, Mapping):
                    candidates.append(str(image_url.get("url") or ""))
                elif isinstance(image_url, str):
                    candidates.append(image_url)
                if isinstance(item.get("url"), str):
                    candidates.append(str(item["url"]))
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping):
                image_url = part.get("image_url")
                if isinstance(image_url, Mapping):
                    candidates.append(str(image_url.get("url") or ""))
                elif isinstance(image_url, str):
                    candidates.append(image_url)
                if part.get("type") == "image" and isinstance(part.get("url"), str):
                    candidates.append(str(part["url"]))
    for candidate in candidates:
        if candidate.startswith("data:image/") and "," in candidate:
            try:
                return base64.b64decode(candidate.split(",", 1)[1], validate=True)
            except ValueError as exc:
                raise OpenRouterLookbookError(
                    "OpenRouter returned invalid base64 image data"
                ) from exc
        if candidate.startswith("https://"):
            request = Request(candidate, headers={"User-Agent": "NinetyNineOS/2"})
            try:
                with urlopen(request, timeout=90) as result:
                    image_bytes = bytes(result.read(MAX_PROVIDER_IMAGE_BYTES + 1))
            except Exception as exc:
                raise OpenRouterLookbookError("Could not download provider image output") from exc
            if len(image_bytes) > MAX_PROVIDER_IMAGE_BYTES:
                raise OpenRouterLookbookError("Provider image output exceeds the 50 MB limit")
            return image_bytes
    raise OpenRouterLookbookError("OpenRouter response did not contain an image URL or data URL")


class OpenRouterLookbookClient:
    """Minimal separately-invoked image client using the existing OpenRouter API key."""

    def __init__(
        self,
        api_key: str,
        *,
        request_json: Callable[[str, Mapping[str, str], Mapping[str, Any]], Mapping[str, Any]]
        | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("OpenRouter API key must be non-empty")
        self._api_key = api_key.strip()
        self._request_json = request_json or self._post_json

    def _post_json(
        self, url: str, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        request = Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", **dict(headers)},
            method="POST",
        )
        try:
            with urlopen(request, timeout=120) as response:
                result = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            raise OpenRouterLookbookError(f"OpenRouter lookbook request failed: {exc}") from exc
        if not isinstance(result, Mapping):
            raise OpenRouterLookbookError("OpenRouter response root must be an object")
        return result

    def generate(
        self,
        *,
        reference_paths: tuple[str | Path, ...],
        model: str = DEFAULT_LOOKBOOK_MODEL,
        gender_target: str = "UNISEX",
        brand: str = "",
        category: str = "",
        garment_season: str = "",
    ) -> bytes:
        if model not in {model_id for model_id, _cost in LOOKBOOK_MODELS.values()}:
            raise ValueError(f"Unsupported OpenRouter lookbook model: {model}")
        if not reference_paths or len(reference_paths) > 2:
            raise ValueError("Lookbook generation requires one or two reference images")
        image_parts = [
            {"type": "image_url", "image_url": {"url": _data_url(Path(path))}}
            for path in reference_paths
        ]
        payload: dict[str, Any] = {
            "model": model,
            "modalities": ["image", "text"],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": editorial_prompt(
                                gender_target=gender_target,
                                brand=brand,
                                category=category,
                                garment_season=garment_season,
                            ),
                        },
                        *image_parts,
                    ],
                }
            ],
        }
        response = self._request_json(
            OPENROUTER_CHAT_COMPLETIONS_URL,
            {"Authorization": f"Bearer {self._api_key}", "HTTP-Referer": "https://ninety-nine-os.local"},
            payload,
        )
        return _image_bytes_from_response(response)


def normalize_lookbook_jpeg(image_bytes: bytes, output_path: str | Path) -> Path:
    """Re-encode provider output as 1200px Q90 JPEG, stripping EXIF/metadata."""
    try:
        with Image.open(BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image = ImageOps.fit(image, (1_200, 1_200), method=Image.Resampling.LANCZOS)
            clean = Image.new("RGB", image.size)
            clean.paste(image)
            destination = Path(output_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            clean.save(destination, format="JPEG", quality=90, optimize=True, exif=b"")
            return destination
    except (OSError, ValueError) as exc:
        raise OpenRouterLookbookError("OpenRouter image output is not a decodable image") from exc


__all__ = [
    "DEFAULT_LOOKBOOK_MODEL", "LOOKBOOK_MODELS", "MAX_PROVIDER_IMAGE_BYTES",
    "OpenRouterLookbookClient",
    "OpenRouterLookbookError", "editorial_prompt", "normalize_lookbook_jpeg",
]
