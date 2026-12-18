"""Serves Modular PWA v4 (/admin, /pickup, /shared/*) including nested ES module subdirectories."""

from __future__ import annotations

import hashlib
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


def _serve_asset(
    path: str,
    *,
    request: Request | None = None,
    versioned: bool = False,
) -> Response:
    loaded = load_web_asset(path)
    if loaded is None:
        loaded = _load_nested_web_asset(path)
    if loaded is None:
        raise HTTPException(status_code=404, detail=f"Asset not found: {path}")
    data, content_type = loaded
    ext = Path(path.split("?", 1)[0]).suffix.lower()
    etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
    if path == "/sw.js" or content_type.startswith("text/html"):
        cache_control = "no-cache"
    elif path.startswith("/icons/") or content_type.startswith(("image/", "font/")):
        cache_control = "public, max-age=86400, stale-while-revalidate=604800"
    elif ext in {".js", ".mjs", ".css"}:
        cache_control = "public, max-age=0, must-revalidate"
    else:
        cache_control = "no-cache"
    del versioned
    if request is not None:
        inm = (request.headers.get("if-none-match") or "").strip()
        if inm:
            candidates = [part.strip().removeprefix("W/").strip() for part in inm.split(",")]
            if etag in candidates or "*" in candidates:
                return Response(
                    status_code=304,
                    headers={"ETag": etag, "Cache-Control": cache_control},
                )
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": cache_control, "ETag": etag},
    )


_STEALTH_404_HTML = (
    "<html><head><title>404 Not Found</title></head>"
    "<body><center><h1>404 Not Found</h1></center>"
    "<hr><center>nginx</center></body></html>"
)

_LEGACY_LAN_HOST = "192.168.219.105"
_CANONICAL_ORIGIN = "https://os.ninety-nine-vintage.store"
_LEGACY_HANDOFF_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="robots" content="noindex,nofollow">
<title>HTTPS로 이동 중...</title>
</head>
<body>
<p>보안 연결(HTTPS)로 이동 중입니다...</p>
<script>
(function () {
  var origin = "__CANONICAL_ORIGIN__";
  var target = origin + location.pathname + location.search;
  var hash = "";
  try {
    var t = (
      localStorage.getItem("nnos_token_admin") ||
      localStorage.getItem("nnos_token_pickup") ||
      localStorage.getItem("nnos_mobile_api_token") ||
      ""
    ).trim();
    var s = localStorage.getItem("nnos_handoff_store") || "";
    var tab = localStorage.getItem("nnos_handoff_tab") || "";
    if (t || s || tab) {
      var bytes = new TextEncoder().encode(JSON.stringify({ t: t, s: s, tab: tab }));
      var bin = "";
      for (var i = 0; i < bytes.length; i += 1) bin += String.fromCharCode(bytes[i]);
      var enc = btoa(bin).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
      hash = "#nnos_handoff=" + enc;
    } else if (location.hash) {
      hash = location.hash;
    }
  } catch (e) {}
  location.replace(target + hash);
})();
</script>
</body>
</html>
"""


def _request_hostname(request: Request) -> str:
    raw = (request.headers.get("host") or request.url.netloc or "").strip().lower()
    if raw.startswith("["):
        return raw.split("]", 1)[0] + "]"
    return raw.rsplit(":", 1)[0] if ":" in raw else raw


def _is_legacy_lan_html_request(request: Request, route: str) -> bool:
    if _request_hostname(request) != _LEGACY_LAN_HOST:
        return False
    last = route.rstrip("/").rsplit("/", 1)[-1]
    suffix = last.rsplit(".", 1)[-1].lower() if "." in last else ""
    return suffix in {"", "html", "htm"}


def _legacy_lan_handoff_response() -> Response:
    html = _LEGACY_HANDOFF_HTML.replace("__CANONICAL_ORIGIN__", _CANONICAL_ORIGIN)
    return Response(
        content=html,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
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
    if _is_legacy_lan_html_request(request, route):
        return _legacy_lan_handoff_response()
    return _serve_asset(
        route,
        request=request,
        versioned=bool(request and request.query_params.get("v")),
    )


@router.get("/pickup")
@router.get("/pickup/{subpath:path}")
def web_pickup(request: Request, subpath: str = "") -> Response:
    route = f"/pickup/{subpath}" if subpath else "/pickup"
    if _is_legacy_lan_html_request(request, route):
        return _legacy_lan_handoff_response()
    return _serve_asset(
        route,
        request=request,
        versioned=bool(request and request.query_params.get("v")),
    )


@router.get("/shared/{subpath:path}")
def web_shared(subpath: str, request: Request) -> Response:
    return _serve_asset(
        f"/shared/{subpath}",
        request=request,
        versioned=bool(request.query_params.get("v")),
    )


@router.get("/icons/{subpath:path}")
def web_icons(subpath: str, request: Request) -> Response:
    return _serve_asset(f"/icons/{subpath}", request=request)


@router.get("/sw.js")
def web_sw() -> Response:
    # Notification Service Worker for browser Web Push. Native APK uses FCM instead.
    return _serve_asset("/sw.js")


@router.get("/icon.svg")
def web_icon() -> Response:
    return _serve_asset("/icon.svg")
