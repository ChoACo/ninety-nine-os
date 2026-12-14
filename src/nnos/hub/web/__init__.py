"""PR-88: Zero-build static PWA assets for the Ninety-Nine OS Mobile Command Center."""

from __future__ import annotations

from pathlib import Path

_WEB_DIR = Path(__file__).resolve().parent

_ALLOWED_ASSETS: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
}


def load_web_asset(path: str) -> tuple[bytes, str] | None:
    """Return ``(raw_bytes, content_type)`` for an allowed static PWA route, or ``None``."""
    spec = _ALLOWED_ASSETS.get(path)
    if spec is None:
        return None
    filename, content_type = spec
    asset_path = _WEB_DIR / filename
    if not asset_path.is_file():
        return None
    return asset_path.read_bytes(), content_type


__all__ = ["load_web_asset"]
