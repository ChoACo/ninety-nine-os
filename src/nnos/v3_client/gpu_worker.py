"""One-way Main PC GPU/AI output uploader to Server PC (replaces 2-way DB sync)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nnos.v3_client.api_client import ServerApiClient


@dataclass(frozen=True, slots=True)
class AnalyzedGarmentOutput:
    """Output contract produced by Main PC GPU/AI studio pipeline."""

    store_id: str
    sku_code: str
    title: str
    brand: str = ""
    category: str = "기타"
    size_label: str = "Free"
    gender_target: str = "MEN"
    price_krw: int = 0
    band_price_krw: int = 0
    description: str = ""
    photo_paths: list[Path] = field(default_factory=list)


def hash_media_files(paths: list[Path]) -> list[str]:
    """Compute SHA-256 content hashes for studio photos without modifying originals."""
    hashes: list[str] = []
    for p in paths:
        if p.is_file():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            hashes.append(digest)
    return hashes


def push_analyzed_garment(
    client: ServerApiClient,
    garment: AnalyzedGarmentOutput,
) -> dict[str, Any]:
    """Push finished Main PC GPU analysis result + raw media one-way to Server PC."""
    media_hashes: list[str] = []
    for p in garment.photo_paths:
        if not p.is_file():
            continue
        raw = p.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        media_hashes.append(digest)
        client.upload_media_bytes(
            garment.store_id,
            sha256=digest,
            filename=p.name,
            data=raw,
        )
    return client.upload_analyzed_sku(
        store_id=garment.store_id,
        sku_code=garment.sku_code,
        title=garment.title,
        brand=garment.brand,
        category=garment.category,
        size_label=garment.size_label,
        gender_target=garment.gender_target,
        price_krw=garment.price_krw,
        band_price_krw=garment.band_price_krw,
        description=garment.description,
        media_hashes=media_hashes,
    )