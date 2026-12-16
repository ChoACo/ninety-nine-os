"""PR-88 / PR-122 / PR-123: Zero-build static modular PWA assets for Ninety-Nine OS."""

from __future__ import annotations

from pathlib import Path

_WEB_DIR = Path(__file__).resolve().parent

_ALLOWED_ASSETS: dict[str, tuple[str, str]] = {
    # Legacy root compatibility (preserves PR-88~PR-110 markers)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/legacy": ("index.html", "text/html; charset=utf-8"),
    # v3 Modular Role-Separated Web Apps
    "/admin": ("admin/index.html", "text/html; charset=utf-8"),
    "/admin/remote-login": ("admin/remote_login.html", "text/html; charset=utf-8"),
    "/admin/index.html": ("admin/index.html", "text/html; charset=utf-8"),
    "/admin/app.js": ("admin/app.js", "application/javascript; charset=utf-8"),
    "/admin/admin.css": ("admin/admin.css", "text/css; charset=utf-8"),
    "/pickup": ("pickup/index.html", "text/html; charset=utf-8"),
    "/pickup/index.html": ("pickup/index.html", "text/html; charset=utf-8"),
    "/pickup/app.js": ("pickup/app.js", "application/javascript; charset=utf-8"),
    # Shared Design System & ES Modules
    "/shared/tokens.css": ("shared/tokens.css", "text/css; charset=utf-8"),
    "/shared/layout.css": ("shared/layout.css", "text/css; charset=utf-8"),
    "/shared/theme.js": ("shared/theme.js", "application/javascript; charset=utf-8"),
    "/shared/api.js": ("shared/api.js", "application/javascript; charset=utf-8"),
    "/shared/hud.js": ("shared/hud.js", "application/javascript; charset=utf-8"),
    "/shared/lightbox.js": ("shared/lightbox.js", "application/javascript; charset=utf-8"),
    "/shared/pwa.js": ("shared/pwa.js", "application/javascript; charset=utf-8"),
    "/shared/sheet.js": ("shared/sheet.js", "application/javascript; charset=utf-8"),
    "/shared/gestures.js": ("shared/gestures.js", "application/javascript; charset=utf-8"),
    "/shared/backnav.js": ("shared/backnav.js", "application/javascript; charset=utf-8"),
    "/shared/qr_scanner.js": ("shared/qr_scanner.js", "application/javascript; charset=utf-8"),
    "/shared/access_gate.js": ("shared/access_gate.js", "application/javascript; charset=utf-8"),
    "/shared/consolidated_view.js": (
        "shared/consolidated_view.js",
        "application/javascript; charset=utf-8",
    ),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    "/icons/admin-192.png": ("icons/admin-192.png", "image/png"),
    "/icons/admin-512.png": ("icons/admin-512.png", "image/png"),
    "/icons/admin-maskable-512.png": ("icons/admin-maskable-512.png", "image/png"),
    "/icons/pickup-192.png": ("icons/pickup-192.png", "image/png"),
    "/icons/pickup-512.png": ("icons/pickup-512.png", "image/png"),
    "/icons/pickup-maskable-512.png": ("icons/pickup-maskable-512.png", "image/png"),
    "/icons/badge-96.png": ("icons/badge-96.png", "image/png"),
    # Role-specific PWA Manifests & Icons
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
    "/admin/manifest.json": ("manifest_admin.json", "application/manifest+json; charset=utf-8"),
    "/pickup/manifest.json": ("manifest_pickup.json", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
    "/admin/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
    "/pickup/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
}


def load_web_asset(path: str) -> tuple[bytes, str] | None:
    """Return ``(raw_bytes, content_type)`` for an allowed static PWA route, or ``None``."""
    spec = _ALLOWED_ASSETS.get(path)
    if spec is None:
        return None
    rel_path, content_type = spec
    asset_path = (_WEB_DIR / rel_path).resolve()
    if _WEB_DIR not in asset_path.parents and asset_path != _WEB_DIR:
        return None
    if not asset_path.is_file():
        return None
    return asset_path.read_bytes(), content_type


__all__ = ["load_web_asset"]
