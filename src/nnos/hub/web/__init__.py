"""PR-88 / PR-122: Zero-build static PWA assets for the Ninety-Nine OS Web Apps."""

from __future__ import annotations

from pathlib import Path

_WEB_DIR = Path(__file__).resolve().parent

_ALLOWED_ASSETS: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/admin": ("index.html", "text/html; charset=utf-8"),
    "/admin/index.html": ("index.html", "text/html; charset=utf-8"),
    "/pickup": ("index.html", "text/html; charset=utf-8"),
    "/pickup/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
    "/admin/manifest.json": ("manifest_admin.json", "application/manifest+json; charset=utf-8"),
    "/pickup/manifest.json": ("manifest_pickup.json", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
    "/admin/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
    "/pickup/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
}

_MANIFEST_OVERRIDES: dict[str, str] = {
    "/admin": "/admin/manifest.json",
    "/admin/index.html": "/admin/manifest.json",
    "/pickup": "/pickup/manifest.json",
    "/pickup/index.html": "/pickup/manifest.json",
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
    raw = asset_path.read_bytes()
    manifest_href = _MANIFEST_OVERRIDES.get(path)
    if manifest_href and filename == "index.html":
        raw = raw.replace(
            b'href="/manifest.json"',
            f'href="{manifest_href}"'.encode(),
            1,
        )
    return raw, content_type


__all__ = ["load_web_asset"]
