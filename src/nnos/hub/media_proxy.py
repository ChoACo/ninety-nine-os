"""Safe local media thumbnail resizer & cache for Mobile Web PWA (PR-90)."""

from __future__ import annotations

import hashlib
import io
import logging
import mimetypes
import re
import threading
import time
import urllib.request
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"})
_CACHE_LOCK = threading.Lock()
_THUMB_CACHE: OrderedDict[tuple[str, int, str, int, str], tuple[bytes, str]] = OrderedDict()
_MAX_CACHE_ENTRIES = 256
_THUMB_RENDER_SEMAPHORE = threading.Semaphore(4)
_REMOTE_FETCH_SEMAPHORE = threading.Semaphore(4)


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

    # Filename fallback inside media_vault (both raw and ASCII-sanitized names)
    fname = norm_slash.rsplit("/", 1)[-1].strip()
    if fname and Path(fname).suffix.lower() in ALLOWED_IMAGE_EXTENSIONS:
        safe_fname = re.sub(r"[^A-Za-z0-9_.-]+", "_", fname)
        fname_variants = [fname] if safe_fname == fname else [fname, safe_fname]
        for root in roots:
            for variant in fname_variants:
                candidates.append(root / "media_vault" / variant)
                candidates.append(root / "band_backup" / variant)
                candidates.append(root / "band_learning_thumbs" / variant)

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
    prefer_webp: bool = False,
) -> tuple[bytes, str]:
    """Return (image_bytes, content_type) for either 'thumb' (WebP/JPEG) or 'orig'."""
    norm_size = str(size or "thumb").strip().lower()
    if norm_size not in {"thumb", "orig"}:
        raise ValueError(f"Unsupported media size: {size!r}")

    stat = file_path.stat()
    if norm_size == "orig":
        mime, _ = mimetypes.guess_type(str(file_path))
        return file_path.read_bytes(), (mime or "application/octet-stream")

    dim = max(64, min(1600, int(max_dim)))
    fmt_tag = "webp" if prefer_webp else "jpeg"
    ext = ".webp" if prefer_webp else ".jpg"
    target_mime = "image/webp" if prefer_webp else "image/jpeg"
    cache_key = (str(file_path), int(stat.st_mtime_ns), norm_size, dim, fmt_tag)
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
        disk_path = Path(cache_dir) / f"{digest}{ext}"
        if disk_path.is_file():
            try:
                disk_result = (disk_path.read_bytes(), target_mime)
                with _CACHE_LOCK:
                    _THUMB_CACHE[cache_key] = disk_result
                    _THUMB_CACHE.move_to_end(cache_key)
                    while len(_THUMB_CACHE) > _MAX_CACHE_ENTRIES:
                        _THUMB_CACHE.popitem(last=False)
                return disk_result
            except OSError as exc:
                logger.debug("Ignored %s in render_media_bytes: %s", type(exc).__name__, exc)

    with _THUMB_RENDER_SEMAPHORE:
        with Image.open(file_path) as img:
            try:
                if getattr(img, "format", None) == "JPEG":
                    img.draft("JPEG", (dim * 2, dim * 2))
            except Exception:
                pass
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((dim, dim), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            if prefer_webp:
                try:
                    img.save(buf, format="WEBP", quality=76, method=3)
                    result = (buf.getvalue(), "image/webp")
                except Exception:
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=80, optimize=False)
                    result = (buf.getvalue(), "image/jpeg")
                    if disk_path is not None:
                        disk_path = disk_path.with_suffix(".jpg")
            else:
                img.save(buf, format="JPEG", quality=80, optimize=False)
                result = (buf.getvalue(), "image/jpeg")

    if disk_path is not None:
        try:
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = disk_path.with_suffix(".tmp")
            tmp_path.write_bytes(result[0])
            tmp_path.replace(disk_path)
        except OSError as exc:
            logger.debug("Ignored %s in render_media_bytes: %s", type(exc).__name__, exc)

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



def prune_disk_thumb_cache(
    cache_dir: Path,
    *,
    max_files: int = 5000,
    max_bytes: int = 500 * 1024 * 1024,
) -> dict[str, int]:
    """Enforce bounded disk usage on ``.thumb_cache`` by evicting oldest thumbnails first."""
    target = Path(cache_dir)
    if not target.is_dir():
        return {"removed_files": 0, "remaining_files": 0, "remaining_bytes": 0}

    now = time.time()
    entries: list[tuple[float, int, Path]] = []
    removed = 0
    for child in target.iterdir():
        try:
            if not child.is_file():
                continue
            st = child.stat()
            if child.suffix.lower() == ".tmp" and (now - st.st_mtime) > 300.0:
                child.unlink(missing_ok=True)
                removed += 1
                continue
            entries.append((st.st_mtime, st.st_size, child))
        except OSError:
            continue

    total_files = len(entries)
    total_bytes = sum(sz for _, sz, _ in entries)
    cap_files = max(1, int(max_files))
    cap_bytes = max(1024, int(max_bytes))

    if total_files > cap_files or total_bytes > cap_bytes:
        target_files = max(1, int(cap_files * 0.9))
        target_bytes = max(1024, int(cap_bytes * 0.9))
        entries.sort(key=lambda item: item[0])
        for _mtime, sz, fpath in entries:
            if total_files <= target_files and total_bytes <= target_bytes:
                break
            try:
                fpath.unlink(missing_ok=True)
                removed += 1
                total_files -= 1
                total_bytes = max(0, total_bytes - sz)
            except OSError:
                continue

    return {
        "removed_files": removed,
        "remaining_files": total_files,
        "remaining_bytes": total_bytes,
    }



_REMOTE_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://band.us/",
}
_MAX_REMOTE_IMAGE_BYTES = 10 * 1024 * 1024


def fetch_and_cache_remote_image(
    remote_url: str,
    cache_dir: Path,
    *,
    timeout_sec: float = 5.0,
) -> Path | None:
    """Autonomously fetch a remote HTTPS image on the Hub and cache it locally."""
    url = str(remote_url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return None
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix not in ALLOWED_IMAGE_EXTENSIONS:
        suffix = ".jpg"
    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
    target = cache_root / f"{digest}{suffix}"
    try:
        if target.is_file() and target.stat().st_size > 0:
            return target
    except OSError:
        pass

    try:
        req = urllib.request.Request(url, headers=_REMOTE_FETCH_HEADERS)
        with _REMOTE_FETCH_SEMAPHORE:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = resp.read(_MAX_REMOTE_IMAGE_BYTES + 1)
        if not data or len(data) > _MAX_REMOTE_IMAGE_BYTES:
            return None
        tmp_path = cache_root / f".{digest}.{threading.get_ident()}.tmp"
        tmp_path.write_bytes(data)
        tmp_path.replace(target)
        return target
    except Exception as exc:
        logger.debug("Hub autonomous media fetch failed for %s: %s", url, exc)
        return None


__all__ = [
    "fetch_and_cache_remote_image",
    "ALLOWED_IMAGE_EXTENSIONS",
    "clear_media_cache",
    "prune_disk_thumb_cache",
    "render_media_bytes",
    "resolve_safe_media_path",
]
