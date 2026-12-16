"""Public Android APK direct download QR SVG endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response

from nnos.hub.auth_tokens import render_qr_svg

router = APIRouter()


@router.get("/api/hub/apk-qr")
def get_apk_qr(
    request: Request,
    origin: str = Query(default=""),
) -> Response:
    base = origin.rstrip("/") if origin else str(request.base_url).rstrip("/")
    url = f"{base}/download/99-os.apk"
    svg = render_qr_svg(url)
    return Response(content=svg, media_type="image/svg+xml")
