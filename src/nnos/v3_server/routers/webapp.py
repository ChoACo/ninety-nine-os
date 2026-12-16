"""Serves existing Modular PWA v4 (/admin, /pickup, /shared/*) from nnos.hub.web."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response

from nnos.hub.web import load_web_asset

router = APIRouter(tags=["webapp"])


def _serve_asset(path: str) -> Response:
    loaded = load_web_asset(path)
    if loaded is None:
        raise HTTPException(status_code=404, detail=f"Asset not found: {path}")
    data, content_type = loaded
    return Response(content=data, media_type=content_type)


@router.get("/")
@router.get("/index.html")
def web_root() -> Response:
    return _serve_asset("/")


@router.get("/admin")
@router.get("/admin/{subpath:path}")
def web_admin(subpath: str = "") -> Response:
    route = f"/admin/{subpath}" if subpath else "/admin"
    return _serve_asset(route)


@router.get("/pickup")
@router.get("/pickup/{subpath:path}")
def web_pickup(subpath: str = "") -> Response:
    route = f"/pickup/{subpath}" if subpath else "/pickup"
    return _serve_asset(route)


@router.get("/shared/{subpath:path}")
def web_shared(subpath: str) -> Response:
    return _serve_asset(f"/shared/{subpath}")


@router.get("/icons/{subpath:path}")
def web_icons(subpath: str) -> Response:
    return _serve_asset(f"/icons/{subpath}")


@router.get("/sw.js")
def web_sw() -> Response:
    return _serve_asset("/sw.js")


@router.get("/manifest.json")
def web_manifest() -> Response:
    return _serve_asset("/manifest.json")


@router.get("/icon.svg")
def web_icon() -> Response:
    return _serve_asset("/icon.svg")