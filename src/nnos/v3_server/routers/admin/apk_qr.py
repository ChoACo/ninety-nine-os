"""Android APK direct download QR SVG & binary download endpoints (Admin & Pickup)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from nnos.hub.auth_tokens import render_qr_svg
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


def _resolve_apk_path(request: Request, filename: str = "99-os.apk") -> Path:
    settings = getattr(request.app.state, "settings", None)
    candidates: list[Path] = []
    if settings is not None:
        for cfg in getattr(settings, "stores", {}).values():
            data_dir = getattr(cfg, "data_dir", None)
            if data_dir is not None:
                p_dir = Path(data_dir)
                candidates.append(p_dir / "apk" / filename)
                candidates.append(p_dir / "downloads" / filename)
                candidates.append(p_dir.parent / "downloads" / filename)
        state_dir = getattr(settings, "state_dir", None)
        if state_dir is not None:
            candidates.append(Path(state_dir) / "apk" / filename)
    repo_root = Path(__file__).resolve().parents[5]
    candidates.append(repo_root / "dist" / filename)
    candidates.append(repo_root / "downloads" / filename)
    candidates.append(repo_root.parent / "data" / "downloads" / filename)
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0] if candidates else Path(filename)


def _apk_build_tag(apk_path: Path) -> str:
    try:
        st = apk_path.stat()
    except OSError:
        return ""
    return f"{int(st.st_mtime)}-{st.st_size}"


def _versioned_download_url(request: Request, filename: str) -> str:
    apk_path = _resolve_apk_path(request, filename)
    tag = _apk_build_tag(apk_path)
    return f"/download/{filename}?v={tag}" if tag else f"/download/{filename}"


@router.get("/api/hub/apk-qr", dependencies=[Depends(verify_admin_token)])
def get_apk_qr(
    request: Request,
    origin: str = Query(default=""),
    target: str = Query(default="admin"),
) -> Response:
    raw = origin.strip().rstrip("/")
    if not raw or "192.168." in raw or "127.0.0.1" in raw or "localhost" in raw:
        base = "https://os.ninety-nine-vintage.store"
    else:
        base = raw
    filename = "99-pickup.apk" if str(target).strip().lower() == "pickup" else "99-os.apk"
    url = f"{base}{_versioned_download_url(request, filename)}"
    svg = render_qr_svg(url)
    return Response(content=svg, media_type="image/svg+xml")


def _apk_status_response(request: Request, filename: str) -> dict[str, Any]:
    apk_path = _resolve_apk_path(request, filename)
    if apk_path.is_file():
        st = apk_path.stat()
        return {
            "available": True,
            "size_bytes": st.st_size,
            "size_mb": round(st.st_size / (1024 * 1024), 2),
            "version": _apk_build_tag(apk_path),
            "download_url": _versioned_download_url(request, filename),
        }
    return {
        "available": False,
        "size_bytes": 0,
        "size_mb": 0.0,
        "version": "",
        "download_url": f"/download/{filename}",
    }


@router.get("/download/99-os.apk/status")
def get_apk_status(request: Request) -> dict[str, Any]:
    return _apk_status_response(request, "99-os.apk")


@router.get("/download/99-pickup.apk/status")
def get_pickup_apk_status(request: Request) -> dict[str, Any]:
    return _apk_status_response(request, "99-pickup.apk")


@router.get("/download/99-os.apk")
def download_apk(request: Request) -> FileResponse:
    apk_path = _resolve_apk_path(request, "99-os.apk")
    if not apk_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="99 OS APK 파일이 아직 허브에 업로드되지 않았습니다.",
        )
    return FileResponse(
        path=str(apk_path),
        media_type="application/vnd.android.package-archive",
        filename="99-os.apk",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.get("/download/99-pickup.apk")
def download_pickup_apk(request: Request) -> FileResponse:
    apk_path = _resolve_apk_path(request, "99-pickup.apk")
    if not apk_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="99 픽업 APK 파일이 아직 허브에 업로드되지 않았습니다.",
        )
    return FileResponse(
        path=str(apk_path),
        media_type="application/vnd.android.package-archive",
        filename="99-pickup.apk",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.post("/api/hub/upload-apk", dependencies=[Depends(verify_admin_token)])
async def upload_apk(
    request: Request,
    target: str = Query(default="admin"),
) -> dict[str, Any]:
    filename = "99-pickup.apk" if str(target).strip().lower() == "pickup" else "99-os.apk"
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty APK payload")
    settings = getattr(request.app.state, "settings", None)
    dest_dir = Path(settings.state_dir) / "apk" if settings is not None else Path("dist")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / filename
    tmp_path = dest_dir / f".{filename}.tmp"
    tmp_path.write_bytes(raw)
    tmp_path.replace(dest_path)
    return {
        "ok": True,
        "filename": filename,
        "size_bytes": len(raw),
        "version": _apk_build_tag(dest_path),
        "download_url": _versioned_download_url(request, filename),
    }
