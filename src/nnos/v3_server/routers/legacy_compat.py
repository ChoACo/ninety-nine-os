"""Compatibility endpoints for existing PWA v4 (/admin, /pickup)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server import __version__
from nnos.v3_server.security import _TRUSTED_PROXY_HOSTS, verify_any_token

router = APIRouter(tags=["legacy-compat"])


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
    lan_ips = {"112.150.97.68", "192.168.219.107", "192.168.219.103", "192.168.219.105"}
    extra_ips = lan_ips | {
        x.strip() for x in allow_env.split(",") if x.strip()
    }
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


def _is_lan_client_ip(client_ip: str) -> bool:
    import ipaddress

    ip = str(client_ip or "").strip()
    if ip in {"112.150.97.68", "192.168.219.107", "192.168.219.103", "192.168.219.105"}:
        return True
    try:
        addr = ipaddress.ip_address(ip)
        return bool(addr.is_private or addr.is_loopback)
    except ValueError:
        return False


@router.get("/api/client/access-check")
def compat_access_check(request: Request) -> dict[str, Any]:
    web_allowed, client_ip = _is_local_or_allowed_ip(request)
    prefer_lan = bool(web_allowed and _is_lan_client_ip(client_ip))
    return {
        "ok": True,
        "allowed": web_allowed,
        "web_allowed": web_allowed,
        "client_ip": client_ip,
        "prefer_lan": prefer_lan,
        "lan_origin": "http://192.168.219.105:8799",
        "cloud_origin": "https://os.ninety-nine-vintage.store",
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
