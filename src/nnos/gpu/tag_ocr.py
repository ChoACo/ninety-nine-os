"""High-resolution tag OCR and deterministic extraction of product identity facts."""

from __future__ import annotations

import importlib
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from nnos.config.paths import StorageConfig
from nnos.gpu.model_loading import model_downloads_allowed

logger = logging.getLogger(__name__)
MAX_TAG_IMAGE_SIDE = 2_400
MAX_TAG_IMAGES = 4

_ORIGINS = (
    "MADE IN JAPAN",
    "日本製",
    "NIPPON MADE",
    "MADE IN ITALY",
    "MADE IN USA",
    "MADE IN FRANCE",
    "MADE IN ENGLAND",
)
_MATERIALS = (
    "캐시미어",
    "구스다운",
    "덕다운",
    "리얼레더",
    "소가죽",
    "양가죽",
    "코듀로이",
    "고어텍스",
    "GORE-TEX",
    "울",
    "모",
)
_STYLE_CODE_RE = re.compile(
    r"(?<![A-Z0-9])(?:[A-Z]{1,4}\d{2,}[A-Z0-9]*(?:[-_/][A-Z0-9]+)*|"
    r"\d{3,}[A-Z]{1,4}\d*[A-Z0-9]*(?:[-_/][A-Z0-9]+)*)(?![A-Z0-9])",
    re.IGNORECASE,
)
_SIZE_RE = re.compile(
    r"(?i)(?<![A-Z0-9])(?:\d{2,3}\s*mm|US\s*\d+(?:\.\d+)?|"
    r"EU\s*\d+(?:\.\d+)?|JP\s*\d+(?:\.\d+)?|"
    r"\d{2,3}\s*(?:cm)|(?:SIZE\s*)?(?:XXS|XS|S|M|L|XL|XXL|\d{2,3}))"
    r"(?![A-Z0-9])"
)


@dataclass(frozen=True, slots=True)
class TagOcrFacts:
    raw_text: str = ""
    ocr_style_codes: tuple[str, ...] = ()
    ocr_origin_signals: tuple[str, ...] = ()
    ocr_materials: tuple[str, ...] = ()
    ocr_sizes: tuple[str, ...] = ()

    @property
    def style_code(self) -> str:
        return self.ocr_style_codes[0] if self.ocr_style_codes else ""

    @property
    def origin(self) -> str:
        return self.ocr_origin_signals[0] if self.ocr_origin_signals else ""

    @property
    def material(self) -> str:
        return ", ".join(self.ocr_materials)

    @property
    def summary(self) -> str:
        parts = [self.raw_text[:2_000]]
        if self.ocr_style_codes:
            parts.append("품번: " + ", ".join(self.ocr_style_codes))
        if self.ocr_origin_signals:
            parts.append("원산지: " + ", ".join(self.ocr_origin_signals))
        if self.ocr_materials:
            parts.append("소재: " + ", ".join(self.ocr_materials))
        if self.ocr_sizes:
            parts.append("사이즈: " + ", ".join(self.ocr_sizes))
        return " | ".join(part for part in parts if part)


def parse_tag_ocr(text: str) -> TagOcrFacts:
    """Parse machine OCR output without modifying the recognized source text."""
    source = str(text or "")
    upper = source.upper()
    origins = tuple(term for term in _ORIGINS if term.casefold() in source.casefold())

    def has_material(term: str) -> bool:
        if term == "모":
            return bool(re.search(r"(?:모\s*\d{1,3}\s*%|\d{1,3}\s*%\s*모)", source))
        return term.upper() in upper if term.isascii() else term in source

    materials = tuple(term for term in _MATERIALS if has_material(term))
    codes = tuple(dict.fromkeys(match.upper() for match in _STYLE_CODE_RE.findall(upper)))
    sizes = tuple(
        dict.fromkeys(re.sub(r"\s+", " ", item.strip()) for item in _SIZE_RE.findall(source))
    )
    return TagOcrFacts(source.strip(), codes, origins, materials, sizes)


class LocalTagOcrEngine:
    """Injectable RapidOCR facade; dependency or inference failures safely return facts."""

    def __init__(self, backend: object | None = None) -> None:
        self._backend: Any = backend

    def scan(
        self, images: Sequence[str | Path], *, shot_types: Mapping[str, str] | None = None
    ) -> TagOcrFacts:
        if self._backend is None and not model_downloads_allowed():
            return parse_tag_ocr("")
        candidates = list(images)
        if shot_types:
            candidates.sort(
                key=lambda path: (
                    0
                    if shot_types.get(str(path), "").upper()
                    in {"NECK_TAG", "TAG", "CARE_LABEL", "DETAIL"}
                    else 1,
                    str(path),
                )
            )
        texts: list[str] = []
        try:
            if self._backend is None:
                self._backend = _RapidOcrBackend()
            backend = self._backend
        except Exception as exc:
            logger.info("RapidOCR runtime unavailable: %s", exc)
            return parse_tag_ocr("")
        for path in candidates[:MAX_TAG_IMAGES]:
            try:
                with Image.open(path) as opened:
                    image = ImageOps.exif_transpose(opened).convert("RGB")
                    image.thumbnail(
                        (MAX_TAG_IMAGE_SIDE, MAX_TAG_IMAGE_SIDE), Image.Resampling.LANCZOS
                    )
                    raw = backend.recognize(np.asarray(image))
                texts.extend(_texts_from_result(raw))
            except Exception as exc:
                logger.info("Tag OCR failed safely for %s: %s", path, exc)
        return parse_tag_ocr("\n".join(texts))


class _RapidOcrBackend:
    def __init__(self) -> None:
        self._engine: Any = None

    def recognize(self, image: np.ndarray) -> object:
        if self._engine is None:
            module = importlib.import_module("rapidocr_onnxruntime")
            model_root = StorageConfig.load().model_cache_root / "rapidocr"
            config = Path(
                os.environ.get("NNOS_RAPIDOCR_CONFIG", str(model_root / "config.yaml"))
            ).expanduser()
            if not config.is_file():
                raise FileNotFoundError(
                    "RapidOCR config.yaml is missing from the local model cache; "
                    "network model downloads are disabled"
                )
            try:
                yaml = importlib.import_module("yaml")
                config_data = yaml.safe_load(config.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ValueError(f"Invalid local RapidOCR config: {exc}") from exc
            if not isinstance(config_data, dict):
                raise ValueError("RapidOCR config must be a YAML mapping")
            global_config = config_data.get("Global", {})
            for stage in ("Det", "Rec", "Cls"):
                stage_config = config_data.get(stage, {})
                use_stage = (
                    stage != "Cls"
                    or not isinstance(global_config, dict)
                    or global_config.get("use_cls", True)
                )
                if not use_stage:
                    continue
                model_value = (
                    stage_config.get("model_path") if isinstance(stage_config, dict) else None
                )
                if not isinstance(model_value, str) or not model_value.strip():
                    raise ValueError(f"RapidOCR {stage}.model_path must point to a local file")
                model_path = Path(model_value).expanduser()
                if not model_path.is_absolute():
                    model_path = config.parent / model_path
                if (
                    not model_path.is_file()
                    or model_root.resolve() not in model_path.resolve().parents
                ):
                    raise ValueError(f"RapidOCR model must exist inside {model_root}: {model_path}")
            self._engine = module.RapidOCR(config_path=str(config))
        return self._engine(image)


def _texts_from_result(result: object) -> list[str]:
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, Mapping):
        texts = result.get("rec_texts") or result.get("text")
        return [str(item) for item in texts] if isinstance(texts, Sequence) else []
    found: list[str] = []
    if isinstance(result, Sequence) and not isinstance(result, str | bytes):
        for item in result:
            if isinstance(item, Sequence) and not isinstance(item, str | bytes):
                if len(item) >= 2 and isinstance(item[1], str):
                    found.append(item[1])
                elif len(item) >= 2 and isinstance(item[1], Sequence):
                    found.append(str(item[1][0]))
    return found


__all__ = ["LocalTagOcrEngine", "TagOcrFacts", "parse_tag_ocr"]
