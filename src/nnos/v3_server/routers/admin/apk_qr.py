"""Android APK direct download QR SVG & binary download endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from nnos.hub.auth_tokens import render_qr_svg
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


def _resolve_apk_path(request: Request) -> Path:
    settings = getattr(request.app.state, "settings", None)
    candidates: list[Path] = []
    if settings is not None:
        for cfg in getattr(settings, "stores", {}).values():
            data_dir = getattr(cfg, "data_dir", None)
            if data_dir is not None:
                p_dir = Path(data_dir)
                candidates.append(p_dir / "apk" / "99-os.apk")
                candidates.append(p_dir / "downloads" / "99-os.apk")
                candidates.append(p_dir.parent / "downloads" / "99-os.apk")
        state_dir = getattr(settings, "state_dir", None)
        if state_dir is not None:
            candidates.append(Path(state_dir) / "apk" / "99-os.apk")
    repo_root = Path(__file__).resolve().parents[5]
    candidates.append(repo_root / "dist" / "99-os.apk")
    candidates.append(repo_root / "downloads" / "99-os.apk")
    candidates.append(repo_root.parent / "data" / "downloads" / "99-os.apk")
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0] if candidates else Path("99-os.apk")


@router.get("/api/hub/apk-qr", dependencies=[Depends(verify_admin_token)])
def get_apk_qr(
    request: Request,
    origin: str = Query(default=""),
) -> Response:
    raw = origin.strip().rstrip("/")
    if not raw or "192.168." in raw or "127.0.0.1" in raw or "localhost" in raw:
        base = "https://os.ninety-nine-vintage.store"
    else:
        base = raw
    url = f"{base}/download/99-os.apk"
    svg = render_qr_svg(url)
    return Response(content=svg, media_type="image/svg+xml")


@router.get("/download/99-os.apk/status")
def get_apk_status(request: Request) -> dict[str, Any]:
    apk_path = _resolve_apk_path(request)
    if apk_path.is_file():
        st = apk_path.stat()
        return {
            "available": True,
            "size_bytes": st.st_size,
            "size_mb": round(st.st_size / (1024 * 1024), 2),
            "download_url": "/download/99-os.apk",
        }
    return {
        "available": False,
        "size_bytes": 0,
        "size_mb": 0.0,
        "download_url": "/download/99-os.apk",
    }


@router.get("/download/99-os.apk")
def download_apk(request: Request) -> FileResponse:
    apk_path = _resolve_apk_path(request)
    if not apk_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="APK 파일이 아직 허브에 업로드되지 않았습니다.",
        )
    return FileResponse(
        path=str(apk_path),
        media_type="application/vnd.android.package-archive",
        filename="99-os.apk",
        headers={"Cache-Control": "no-store"},
    )
