"""Safe local media thumbnail resizer & cache for Mobile Web PWA (PR-90)."""

from __future__ import annotations

import hashlib
import io
import mimetypes
import threading
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageOps

ALLOWED_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"})
_CACHE_LOCK = threading.Lock()
_THUMB_CACHE: OrderedDict[tuple[str, int, str, int], tuple[bytes, str]] = OrderedDict()
_MAX_CACHE_ENTRIES = 256


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_safe_media_path(
    raw_path: str,
    allowed_roots: Sequence[Path],
) -> Path | None:
    """Resolve ``raw_path`` and verify it is an existing image inside ``allowed_roots``."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return None

    roots = [Path(r).resolve() for r in allowed_roots if r]
    if not roots:
        return None

    candidates: list[Path] = []
    raw_p = Path(cleaned)
    if raw_p.is_absolute():
        candidates.append(raw_p)
    else:
        for root in roots:
            candidates.append(root / raw_p)

    # Cross-drive / cross-machine rebase (e.g. Main PC D:\OS\data\... -> Laptop C:\OS\data\...)
    norm_slash = cleaned.replace("\\", "/")
    lower_slash = norm_slash.lower()
    for anchor in (
        "/media_vault/",
        "/band_learning_thumbs/",
        "/band_backup/",
        "/bunjang_backup/",
        "/hot_media/",
        "/synced_media/",
        "/cold_archive/",
        "/media/",
        "/data_damine/",
        "/data/",
    ):
        idx = lower_slash.find(anchor)
        if idx == -1:
            continue
        rel_with_anchor = norm_slash[idx + 1 :]
        rel_after_anchor = norm_slash[idx + len(anchor) :]
        for root in roots:
            if rel_with_anchor:
                candidates.append(root / rel_with_anchor)
            if rel_after_anchor:
                candidates.append(root / rel_after_anchor)
                if root.name.lower() != anchor.strip("/"):
                    candidates.append(root / anchor.strip("/") / rel_after_anchor)

    # Filename fallback inside media_vault for cross-machine hash-named images
    fname = norm_slash.rsplit("/", 1)[-1].strip()
    if fname and Path(fname).suffix.lower() in ALLOWED_IMAGE_EXTENSIONS:
        for root in roots:
            candidates.append(root / "media_vault" / fname)

    for cand in candidates:
        try:
            resolved = cand.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if resolved.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
            continue
        if any(_is_within_root(resolved, root) for root in roots):
            return resolved
    return None


def render_media_bytes(
    file_path: Path,
    *,
    size: str = "thumb",
    max_dim: int = 480,
    cache_dir: Path | None = None,
) -> tuple[bytes, str]:
    """Return (image_bytes, content_type) for either 'thumb' (resized JPEG) or 'orig'."""
    norm_size = str(size or "thumb").strip().lower()
    if norm_size not in {"thumb", "orig"}:
        raise ValueError(f"Unsupported media size: {size!r}")

    stat = file_path.stat()
    if norm_size == "orig":
        mime, _ = mimetypes.guess_type(str(file_path))
        return file_path.read_bytes(), (mime or "application/octet-stream")

    dim = max(64, min(1600, int(max_dim)))
    cache_key = (str(file_path), int(stat.st_mtime_ns), norm_size, dim)
    with _CACHE_LOCK:
        cached = _THUMB_CACHE.get(cache_key)
        if cached is not None:
            _THUMB_CACHE.move_to_end(cache_key)
            return cached

    disk_path: Path | None = None
    if cache_dir is not None:
        digest = hashlib.sha1(
            f"{file_path}|{stat.st_mtime_ns}|{dim}".encode("utf-8", errors="ignore")
        ).hexdigest()[:24]
        disk_path = Path(cache_dir) / f"{digest}.jpg"
        if disk_path.is_file():
            try:
                disk_result = (disk_path.read_bytes(), "image/jpeg")
                with _CACHE_LOCK:
                    _THUMB_CACHE[cache_key] = disk_result
                    _THUMB_CACHE.move_to_end(cache_key)
                    while len(_THUMB_CACHE) > _MAX_CACHE_ENTRIES:
                        _THUMB_CACHE.popitem(last=False)
                return disk_result
            except OSError:
                pass

    with Image.open(file_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        elif img.mode == "L":
            img = img.convert("RGB")
        img.thumbnail((dim, dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82, optimize=True)
        result = (buf.getvalue(), "image/jpeg")

    if disk_path is not None:
        try:
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = disk_path.with_suffix(".tmp")
            tmp_path.write_bytes(result[0])
            tmp_path.replace(disk_path)
        except OSError:
            pass

    with _CACHE_LOCK:
        _THUMB_CACHE[cache_key] = result
        _THUMB_CACHE.move_to_end(cache_key)
        while len(_THUMB_CACHE) > _MAX_CACHE_ENTRIES:
            _THUMB_CACHE.popitem(last=False)
    return result


def clear_media_cache() -> None:
    """Clear the in-memory thumbnail cache (mainly for tests)."""
    with _CACHE_LOCK:
        _THUMB_CACHE.clear()


__all__ = [
    "ALLOWED_IMAGE_EXTENSIONS",
    "clear_media_cache",
    "render_media_bytes",
    "resolve_safe_media_path",
]
