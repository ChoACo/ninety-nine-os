"""Deterministic, order-independent product UIDs (Layer 0)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

_PHOTO_SAMPLE_BYTES = 64 * 1024
_UID_HEX_LENGTH = 16


def _photo_fingerprint(photo: str | Path) -> str:
    """Hash a photo's size plus its first and last 64 KiB.

    Sampling the head and tail keeps UID computation cheap for large camera
    files while still distinguishing edits at either end of the byte stream.
    Unreadable paths fall back to a normalized path fingerprint so callers can
    still deduplicate missing or temporarily unavailable media.
    """

    path = Path(photo).expanduser()
    digest = hashlib.sha256()
    try:
        size = path.stat().st_size
        digest.update(size.to_bytes(8, "big", signed=False))
        with path.open("rb") as stream:
            digest.update(stream.read(_PHOTO_SAMPLE_BYTES))
            if size > _PHOTO_SAMPLE_BYTES:
                stream.seek(size - _PHOTO_SAMPLE_BYTES)
                digest.update(stream.read(_PHOTO_SAMPLE_BYTES))
    except OSError:
        normalized = str(path.resolve(strict=False)).replace("\\", "/").casefold()
        digest.update(normalized.encode("utf-8", errors="replace"))
    return digest.hexdigest()


def compute_item_uid(photos: Iterable[str | Path]) -> str:
    """Return a stable 16-character UID derived from every photo's bytes.

    The fingerprint list is sorted before combination, so callers may pass
    photos in any order (for example, a user-reordered gallery) and receive
    the same UID for the same physical item.
    """

    fingerprints = sorted(_photo_fingerprint(photo) for photo in photos)
    if not fingerprints:
        raise ValueError("상품 UID를 계산할 사진이 없습니다.")
    payload = "\n".join(fingerprints).encode("ascii")
    return hashlib.sha256(payload).hexdigest()[:_UID_HEX_LENGTH]


__all__ = ["compute_item_uid"]
