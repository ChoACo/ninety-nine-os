"""Compatibility endpoints for existing PWA v4 (/admin, /pickup)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server import __version__
from nnos.v3_server.security import (
    _TRUSTED_PROXY_HOSTS,
    verify_admin_token,
    verify_any_token,
)

router = APIRouter(tags=["legacy-compat"])

_DEFAULT_LAN_IPS = ("112.150.97.68", "192.168.219.107", "192.168.219.103", "192.168.219.105")


def _allowlist_file(request: Request) -> Any:
    from pathlib import Path

    app = getattr(request, "app", None)
    app_state = getattr(app, "state", None)
    settings = getattr(app_state, "settings", None)
    state_dir = getattr(settings, "state_dir", None) if settings is not None else None
    return (Path(state_dir) if state_dir is not None else Path("logs")) / "web_ip_allowlist.json"


def _load_persisted_ips(request: Request) -> list[str]:
    import json

    p = _allowlist_file(request)
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x or "").strip()]
        if isinstance(raw, dict) and isinstance(raw.get("ips"), list):
            return [str(x).strip() for x in raw["ips"] if str(x or "").strip()]
    except Exception:
        pass
    return []


def _is_local_or_allowed_ip(request: Request) -> tuple[bool, str]:
    """Allow direct local/LAN web access & whitelisted Main PC IPs; prevent header spoofing."""
    import ipaddress
    import os

    raw_host = (request.client.host if request.client and request.client.host else "").strip()
    is_trusted_proxy = raw_host in _TRUSTED_PROXY_HOSTS or not raw_host
    cf_ip = request.headers.get("cf-connecting-ip", "").strip() if is_trusted_proxy else ""
    xff = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if is_trusted_proxy
        else ""
    )
    client_ip = cf_ip or xff or raw_host

    allow_env = os.getenv("NNOS_WEB_ALLOWED_IPS", "")
    extra_ips = (
        set(_DEFAULT_LAN_IPS)
        | set(_load_persisted_ips(request))
        | {x.strip() for x in allow_env.split(",") if x.strip()}
    )
    if client_ip and client_ip in extra_ips:
        return True, client_ip

    if not cf_ip and not xff and raw_host in {"testclient", "localhost", ""}:
        return True, raw_host or "local"

    try:
        addr = ipaddress.ip_address(client_ip)
        is_local = addr.is_loopback or addr.is_private or addr.is_link_local
        return bool(is_local), client_ip
    except ValueError:
        return False, client_ip


@router.get("/api/client/access-check")
def compat_access_check(request: Request) -> dict[str, Any]:
    web_allowed, client_ip = _is_local_or_allowed_ip(request)
    # Keep the single canonical HTTPS origin on both LAN and WAN. LAN split-DNS routes
    # the canonical hostname directly to the server PC instead of redirecting origins.
    return {
        "ok": True,
        "allowed": web_allowed,
        "web_allowed": web_allowed,
        "client_ip": client_ip,
        "prefer_lan": False,
        "lan_origin": "",
        "cloud_origin": "https://os.ninety-nine-vintage.store",
        "canonical_origin": "https://os.ninety-nine-vintage.store",
    }


@router.get("/api/stores")
def compat_stores(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    settings = request.app.state.settings
    all_ids = list(settings.stores.keys())
    visible = list(principal.filter_stores(all_ids)) if principal is not None else all_ids
    details = [
        {
            "store_id": s["store_id"],
            "display_name": s["display_name"],
            "db_exists": s["db_exists"],
            "sku_count": s["tables"].get("skus", 0),
        }
        for s in request.app.state.db_registry.all_health()
        if s["store_id"] in visible
    ]
    return {
        "ok": True,
        "stores": visible,
        "store_details": details,
    }


@router.get("/api/hub/build-id")
def compat_build_id() -> dict[str, Any]:
    return {"ok": True, "build_id": f"v3-{__version__}", "mode": "v3_single_writer"}


@router.get("/api/auth/whoami")
def compat_whoami(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    settings = request.app.state.settings
    store_ids = list(settings.stores.keys())
    if principal is None:
        return {
            "ok": True,
            "role": "admin",
            "is_admin": True,
            "can_access_consolidated": True,
            "stores": store_ids,
            "auth_required": False,
            "entry_path": "/admin",
        }
    pub = principal.to_public_dict(available_stores=store_ids)
    return {"ok": True, "auth_required": True, **pub}


@router.get("/api/hub/web-ip-allowlist", dependencies=[Depends(verify_admin_token)])
def get_web_ip_allowlist(request: Request) -> dict[str, Any]:
    persisted = _load_persisted_ips(request)
    return {
        "ok": True,
        "ips": persisted,
        "default_lan_ips": list(_DEFAULT_LAN_IPS),
    }


@router.post("/api/hub/web-ip-allowlist", dependencies=[Depends(verify_admin_token)])
def update_web_ip_allowlist(
    request: Request,
    body: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    import json

    raw_ips = body.get("ips")
    if not isinstance(raw_ips, list):
        raw_ips = []
    cleaned = list(dict.fromkeys(str(x).strip() for x in raw_ips if str(x or "").strip()))
    p = _allowlist_file(request)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"ips": cleaned}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "ips": cleaned}
