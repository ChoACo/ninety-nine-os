"""Serves Modular PWA v4 (/admin, /pickup, /shared/*) including nested ES module subdirectories."""

from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

import nnos.hub.web as _hub_web_pkg
from nnos.hub.web import load_web_asset

router = APIRouter(tags=["webapp"])

_WEB_ROOT = Path(_hub_web_pkg.__file__).resolve().parent

_ALLOWED_PREFIXES = ("admin/", "pickup/", "shared/", "icons/")
_EXPLICIT_MIME: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
}


def _load_nested_web_asset(path: str) -> tuple[bytes, str] | None:
    rel = path.lstrip("/").split("?", 1)[0]
    if not rel or ".." in rel.split("/") or "\\" in rel:
        return None
    if not rel.startswith(_ALLOWED_PREFIXES):
        return None
    candidate = (_WEB_ROOT / rel).resolve()
    try:
        candidate.relative_to(_WEB_ROOT)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    ext = candidate.suffix.lower()
    if ext not in _EXPLICIT_MIME:
        guessed, _ = mimetypes.guess_type(str(candidate))
        if not guessed:
            return None
        content_type = guessed
    else:
        content_type = _EXPLICIT_MIME[ext]
    return candidate.read_bytes(), content_type


def _serve_asset(path: str, *, versioned: bool = False) -> Response:
    loaded = load_web_asset(path)
    if loaded is None:
        loaded = _load_nested_web_asset(path)
    if loaded is None:
        raise HTTPException(status_code=404, detail=f"Asset not found: {path}")
    data, content_type = loaded
    ext = Path(path.split("?", 1)[0]).suffix.lower()
    if content_type.startswith("text/html"):
        cache_control = "no-cache"
    elif path.startswith("/icons/") or content_type.startswith(("image/", "font/")):
        cache_control = "public, max-age=86400, stale-while-revalidate=604800"
    elif versioned and ext in {".js", ".mjs", ".css"}:
        cache_control = "public, max-age=86400, stale-while-revalidate=604800"
    else:
        cache_control = "no-cache"
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": cache_control},
    )


_STEALTH_404_HTML = (
    "<html><head><title>404 Not Found</title></head>"
    "<body><center><h1>404 Not Found</h1></center>"
    "<hr><center>nginx</center></body></html>"
)


@router.get("/")
@router.get("/index.html")
@router.get("/manifest.json")
def web_root() -> Response:
    return Response(content=_STEALTH_404_HTML, status_code=404, media_type="text/html")


@router.get("/admin/manifest.json")
@router.get("/pickup/manifest.json")
def web_manifest_disabled() -> Response:
    return Response(content=_STEALTH_404_HTML, status_code=404, media_type="text/html")


@router.get("/admin")
@router.get("/admin/{subpath:path}")
def web_admin(request: Request, subpath: str = "") -> Response:
    route = f"/admin/{subpath}" if subpath else "/admin"
    return _serve_asset(route, versioned=bool(request and request.query_params.get("v")))


@router.get("/pickup")
@router.get("/pickup/{subpath:path}")
def web_pickup(request: Request, subpath: str = "") -> Response:
    route = f"/pickup/{subpath}" if subpath else "/pickup"
    return _serve_asset(route, versioned=bool(request and request.query_params.get("v")))


@router.get("/shared/{subpath:path}")
def web_shared(subpath: str, request: Request) -> Response:
    return _serve_asset(
        f"/shared/{subpath}", versioned=bool(request.query_params.get("v"))
    )


@router.get("/icons/{subpath:path}")
def web_icons(subpath: str) -> Response:
    return _serve_asset(f"/icons/{subpath}")


@router.get("/sw.js")
def web_sw() -> Response:
    cleanup_sw = (
        "self.addEventListener('install', () => self.skipWaiting());\n"
        "self.addEventListener('activate', (e) => {\n"
        "  e.waitUntil(self.registration.unregister()"
        ".then(() => self.clients.matchAll())"
        ".then((cs) => cs.forEach((c) => c.navigate(c.url))));\n"
        "});\n"
    )
    return Response(
        content=cleanup_sw,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/icon.svg")
def web_icon() -> Response:
    return _serve_asset("/icon.svg")
