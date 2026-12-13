"""Download Bunjang listing photos into a guarded, OS-owned BAND staging area."""

from __future__ import annotations

import ctypes
import io
import logging
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from nnos.config.paths import StorageConfig
from nnos.media.working_master import _is_within

logger = logging.getLogger(__name__)

PRODUCT_URL = "https://m.bunjang.co.kr/products/{pid}"
_RESIZE_QUERY_KEYS = frozenset(
    {
        "auto",
        "dpr",
        "fit",
        "fm",
        "format",
        "h",
        "height",
        "q",
        "quality",
        "resize",
        "thumb",
        "thumbnail",
        "w",
        "width",
    }
)
_PRODUCT_IMAGE_RE = re.compile(
    r"^https://media\.bunjang\.co\.kr/product/(?P<pid>\d+)_(?P<index>\d+)_(?P<seq>\d+)"
    r"(?:_w(?P<width>\d+))?\.jpg(?:\?.*)?$"
)
_MAX_IMAGE_BYTES = 60 * 1024 * 1024
_MIN_PHOTOS = 3
_MAX_PHOTOS = 10


class BandStagingMedia:
    """Stage remote product images without moving or deleting user-owned files."""

    def __init__(self, storage: StorageConfig, bunjang_transport: Any) -> None:
        self._root = (storage.app_root / ".band_staging").resolve(strict=False)
        self._transport = bunjang_transport

    def stage(self, *, sku_id: str, pid: str) -> tuple[Path, tuple[Path, ...]]:
        """Download a listing's ordered original photos to its private staging folder."""
        clean_pid = str(pid).strip()
        if not clean_pid.isdigit():
            raise ValueError("번개장터 상품 PID는 숫자만 허용됩니다.")
        folder = self._product_dir(clean_pid or sku_id)
        folder.mkdir(parents=True, exist_ok=True)
        _mark_hidden(folder)

        health = self._transport.open()
        if not health.connected:
            raise RuntimeError("번개장터 전용 Chrome 연결을 확인하지 못했습니다.")

        with self._transport.acquire_session("band_stage_bunjang_photos"):
            self._transport.ensure_single_tab()
            handle = self._transport.acquire_primary_page()
            page = getattr(handle, "raw_page", handle)
            page.set_default_timeout(20_000)
            detail_url = PRODUCT_URL.format(pid=clean_pid)
            page.goto(detail_url, wait_until="domcontentloaded", timeout=45_000)
            page.wait_for_timeout(500)
            page.evaluate(
                """async () => {
                  const step = Math.max(350, Math.floor(window.innerHeight * 0.75));
                  for (let y = 0; y < document.body.scrollHeight; y += step) {
                    window.scrollTo(0, y);
                    await new Promise(resolve => setTimeout(resolve, 120));
                  }
                  window.scrollTo(0, 0);
                }"""
            )
            raw_urls = page.evaluate(
                """() => [...document.images].flatMap(img => {
                  const values = [img.currentSrc, img.src, img.getAttribute('data-src'),
                    img.getAttribute('data-original')];
                  const srcset = img.getAttribute('srcset')
                    || img.getAttribute('data-srcset') || '';
                  for (const entry of srcset.split(',')) {
                    const candidate = entry.trim().split(/\\s+/)[0];
                    if (candidate) values.push(candidate);
                  }
                  const rect = img.getBoundingClientRect();
                  return rect.width >= 50 && rect.height >= 50 ? values.filter(Boolean) : [];
                })"""
            )

        images = _ordered_product_images(raw_urls, clean_pid, detail_url)
        if len(images) < _MIN_PHOTOS:
            raise RuntimeError(
                f"번개장터 상품 사진이 {_MIN_PHOTOS}장 미만입니다: {len(images)}장"
            )
        targets = [
            (candidates, folder / f"{index:02d}.jpg")
            for index, candidates in enumerate(images[:_MAX_PHOTOS], start=1)
        ]
        pending_downloads = [
            (candidates, target) for candidates, target in targets if not target.is_file()
        ]
        if len(pending_downloads) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(pending_downloads))) as pool:
                futures = [
                    pool.submit(_download_image, candidates, target, detail_url)
                    for candidates, target in pending_downloads
                ]
                for future in futures:
                    future.result()
        else:
            for candidates, target in pending_downloads:
                _download_image(candidates, target, detail_url)
        paths = [target for _, target in targets]
        if len(paths) < _MIN_PHOTOS or any(not path.is_file() for path in paths):
            raise RuntimeError("밴드 임시 사진 다운로드 검증에 실패했습니다.")
        return folder, tuple(paths)

    def cleanup(self, folder: Path) -> bool:
        """Remove exactly one validated product directory below ``.band_staging``."""
        target = Path(folder).expanduser().resolve(strict=False)
        root = self._root.resolve(strict=False)
        if target == root or target.parent != root or not _is_within(target, root):
            raise ValueError(f"밴드 임시 폴더가 허용된 경로 밖에 있습니다: {target}")
        if target.exists():
            shutil.rmtree(target)
            return True
        return False

    def _product_dir(self, identifier: str) -> Path:
        # IDs may be UUID-like SKU identifiers or numeric Bunjang PIDs. Reject
        # separators rather than silently mapping a path traversal to another name.
        name = str(identifier).strip()
        if not name or name in {".", ".."} or re.search(r"[\\/:\x00-\x1f]", name):
            raise ValueError("유효하지 않은 밴드 임시 상품 식별자입니다.")
        folder = (self._root / name).resolve(strict=False)
        if folder.parent != self._root or not _is_within(folder, self._root):
            raise ValueError(f"밴드 임시 폴더가 허용된 경로 밖에 있습니다: {folder}")
        return folder


def _ordered_product_images(raw_urls: Any, pid: str, base_url: str) -> list[list[str]]:
    grouped: dict[int, list[tuple[int | None, str]]] = {}
    seen: set[str] = set()
    for raw in raw_urls if isinstance(raw_urls, (list, tuple)) else ():
        url = urljoin(base_url, str(raw).strip())
        match = _PRODUCT_IMAGE_RE.fullmatch(url)
        if match is None or match.group("pid") != pid or url in seen:
            continue
        seen.add(url)
        index = int(match.group("index"))
        width_text = match.group("width")
        grouped.setdefault(index, []).append((int(width_text) if width_text else None, url))
    ordered: list[list[str]] = []
    for _, variants in sorted(grouped.items()):
        candidates: list[str] = []
        for _, url in sorted(
            variants,
            key=lambda item: (item[0] is None, item[0] or 0),
            reverse=True,
        ):
            original = _original_candidate(url)
            if original not in candidates:
                candidates.append(original)
            if url not in candidates:
                candidates.append(url)
        ordered.append(candidates)
    return ordered


def _original_candidate(url: str) -> str:
    parsed = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.casefold() not in _RESIZE_QUERY_KEYS
    ]
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def _download_image(candidates: list[str], target: Path, referer: str) -> None:
    errors: list[str] = []
    for url in candidates:
        # The extractor only accepts Bunjang's product CDN and the exact PID.
        if _PRODUCT_IMAGE_RE.fullmatch(url) is None:
            continue
        request = Request(
            url,
            headers={
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": referer,
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131 Safari/537.36",
            },
        )
        try:
            with urlopen(request, timeout=20) as response:
                payload = response.read(_MAX_IMAGE_BYTES + 1)
            if len(payload) > _MAX_IMAGE_BYTES:
                raise ValueError("이미지 응답이 60MiB 제한을 초과했습니다.")
            with Image.open(io.BytesIO(payload)) as opened:
                image = ImageOps.exif_transpose(opened)
                if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, "white")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")
                temporary = target.with_suffix(".jpg.part")
                image.save(temporary, format="JPEG", quality=95, optimize=True)
                temporary.replace(target)
            return
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            errors.append(f"{url}: {exc}")
    raise RuntimeError("번개장터 사진 다운로드 실패: " + " | ".join(errors))


def _mark_hidden(path: Path) -> None:
    """Mark the staging directory hidden on Windows; dot-prefix is fallback elsewhere."""
    if not hasattr(ctypes, "windll"):
        return
    try:
        current = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if current != 0xFFFFFFFF:
            ctypes.windll.kernel32.SetFileAttributesW(str(path), current | 0x2)
    except (AttributeError, OSError):
        logger.debug("Unable to set hidden attribute on %s", path, exc_info=True)


def cleanup_staging_for_paths(staging: BandStagingMedia, paths: tuple[Path, ...]) -> bool:
    """Clean only when uploaded paths are descendants of one staging folder."""
    root = staging._root.resolve(strict=False)
    candidates = [Path(path).resolve(strict=False) for path in paths]
    staged = [path for path in candidates if _is_within(path, root) and path != root]
    if not staged:
        return False
    folders = {path.parent for path in staged}
    if len(folders) != 1 or any(
        not _is_within(path, root) for path in candidates if path in staged
    ):
        raise ValueError("밴드 사진 경로가 하나의 임시 상품 폴더에 속하지 않습니다.")
    return staging.cleanup(next(iter(folders)))


__all__ = ["BandStagingMedia", "cleanup_staging_for_paths"]
