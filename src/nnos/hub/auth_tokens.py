"""Zero-Qt multi-token RBAC and store-scope registry for the Ninety-Nine OS Hub (PR-122)."""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nnos.domain.entities import kst_now

logger = logging.getLogger(__name__)

ROLE_ADMIN = "admin"
ROLE_PICKUP = "pickup"
VALID_ROLES = frozenset({ROLE_ADMIN, ROLE_PICKUP})

STORE_SCOPE_ALL = "all"

# Events safe to forward over SSE to pickup-scoped clients (never admin/hub/token events).
PICKUP_SAFE_EVENT_TYPES = frozenset(
    {
        "pickup_updated",
        "sale_confirmed",
        "band_sold_detected",
        "bunjang_sold_detected",
        "sku_synced",
        "update",
    }
)


def entry_path_for_role(role: str) -> str:
    """Return the canonical web app entry path for a token role."""
    return "/pickup" if role == ROLE_PICKUP else "/admin"


def normalize_store_scope(
    store_scope: str,
    valid_stores: Sequence[str] = (),
) -> tuple[str, tuple[str, ...]]:
    """Normalize ``store_scope`` into ``(scope_key, allowed_stores_tuple)``."""
    raw = str(store_scope or STORE_SCOPE_ALL).strip().lower()
    if raw in ("", "*", "all"):
        return STORE_SCOPE_ALL, ()
    cleaned_valid = [str(s).strip() for s in valid_stores if str(s).strip()]
    if cleaned_valid:
        valid_map = {s.lower(): s for s in cleaned_valid}
        if raw not in valid_map:
            raise ValueError(
                f"Unsupported store_scope '{store_scope}'. "
                f"Choose 'all' or one of: {', '.join(cleaned_valid)}"
            )
        canonical = valid_map[raw]
        return canonical, (canonical,)
    return raw, (raw,)


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    """Authenticated caller identity resolved from a Bearer or query token."""

    token_id: str
    role: str
    label: str
    store_scope: str
    allowed_stores: tuple[str, ...] = ()

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def entry_path(self) -> str:
        return entry_path_for_role(self.role)

    def can_access_store(self, store_id: str) -> bool:
        if self.is_admin or self.store_scope == STORE_SCOPE_ALL or not self.allowed_stores:
            return True
        return str(store_id or "").strip() in self.allowed_stores

    @property
    def can_access_consolidated(self) -> bool:
        """Only admin tokens and tokens with damine store access may see consolidated view."""
        return bool(self.is_admin or self.can_access_store("damine"))

    def filter_stores(self, store_ids: Sequence[str]) -> list[str]:
        all_ids = [str(s) for s in store_ids]
        if self.is_admin or self.store_scope == STORE_SCOPE_ALL or not self.allowed_stores:
            return all_ids
        allowed = set(self.allowed_stores)
        return [sid for sid in all_ids if sid in allowed]

    def can_receive_event(self, event_type: str, store_id: str) -> bool:
        if self.is_admin:
            return True
        if event_type not in PICKUP_SAFE_EVENT_TYPES:
            return False
        if not store_id or store_id == "hub":
            return False
        if self.can_access_consolidated and store_id in ("all", "ninety_nine", "damine"):
            return True
        return self.can_access_store(store_id)

    def to_public_dict(self, available_stores: Sequence[str] = ()) -> dict[str, Any]:
        out: dict[str, Any] = {
            "token_id": self.token_id,
            "role": self.role,
            "is_admin": self.is_admin,
            "label": self.label,
            "store_scope": self.store_scope,
            "allowed_stores": self.filter_stores(available_stores)
            if available_stores
            else list(self.allowed_stores),
            "entry_path": self.entry_path,
        }
        # Omit key entirely for ninety_nine-only tokens so its existence is hidden
        if self.can_access_consolidated:
            out["can_access_consolidated"] = True
        return out


class HubTokenRegistry:
    """Thread-safe registry for the master admin token and scoped sub-tokens."""

    def __init__(
        self,
        *,
        master_token: str = "",
        storage_path: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._master_token = str(master_token or "").strip()
        self._storage_path = Path(storage_path) if storage_path is not None else None
        self._tokens: dict[str, dict[str, Any]] = {}
        self._load_from_disk()

    @property
    def master_token(self) -> str:
        with self._lock:
            return self._master_token

    def set_master_token(self, new_token: str) -> None:
        with self._lock:
            self._master_token = str(new_token or "").strip()

    def is_auth_required(self) -> bool:
        with self._lock:
            if self._master_token:
                return True
            return any(bool(rec.get("active", True)) for rec in self._tokens.values())

    def authenticate(self, provided_token: str) -> AuthPrincipal | None:
        candidate = str(provided_token or "").strip()
        if not candidate:
            return None
        with self._lock:
            if self._master_token and hmac.compare_digest(candidate, self._master_token):
                return AuthPrincipal(
                    token_id="master",
                    role=ROLE_ADMIN,
                    label="관리자 마스터 토큰",
                    store_scope=STORE_SCOPE_ALL,
                    allowed_stores=(),
                )
            matched_rec: dict[str, Any] | None = None
            for rec in self._tokens.values():
                if not rec.get("active", True):
                    continue
                secret_val = str(rec.get("token") or "")
                if secret_val and hmac.compare_digest(candidate, secret_val):
                    matched_rec = rec
            if matched_rec is None:
                return None
            matched_rec["last_used_at"] = kst_now().isoformat()
            role = str(matched_rec.get("role") or ROLE_PICKUP)
            store_scope = str(matched_rec.get("store_scope") or STORE_SCOPE_ALL)
            allowed = tuple(str(s) for s in (matched_rec.get("allowed_stores") or []))
            return AuthPrincipal(
                token_id=str(matched_rec["token_id"]),
                role=role,
                label=str(matched_rec.get("label") or ""),
                store_scope=store_scope,
                allowed_stores=allowed,
            )

    def create_token(
        self,
        *,
        label: str,
        role: str = ROLE_PICKUP,
        store_scope: str = STORE_SCOPE_ALL,
        valid_stores: Sequence[str] = (),
        explicit_token: str = "",
    ) -> dict[str, Any]:
        cleaned_role = str(role or ROLE_PICKUP).strip().lower()
        if cleaned_role not in VALID_ROLES:
            raise ValueError(
                f"Unsupported role '{role}'. Must be one of: {', '.join(sorted(VALID_ROLES))}"
            )
        scope_key, allowed_stores = normalize_store_scope(store_scope, valid_stores=valid_stores)
        if cleaned_role == ROLE_ADMIN:
            scope_key = STORE_SCOPE_ALL
            allowed_stores = ()
        cleaned_label = str(label or "").strip()
        if not cleaned_label:
            if cleaned_role == ROLE_ADMIN:
                cleaned_label = "보조 관리자 토큰"
            elif scope_key == STORE_SCOPE_ALL:
                cleaned_label = "전체 매장 픽업"
            else:
                cleaned_label = f"{scope_key} 매장 픽업"
        candidate = str(explicit_token or "").strip()
        if candidate:
            if len(candidate) < 16:
                raise ValueError("Token must be at least 16 characters long")
            secret_val = candidate
        else:
            secret_val = secrets.token_urlsafe(24)

        now_iso = kst_now().isoformat()
        token_id = f"tok_{uuid.uuid4().hex[:12]}"
        rec: dict[str, Any] = {
            "token_id": token_id,
            "label": cleaned_label[:64],
            "role": cleaned_role,
            "store_scope": scope_key,
            "allowed_stores": list(allowed_stores),
            "token": secret_val,
            "active": True,
            "created_at": now_iso,
            "rotated_at": None,
            "revoked_at": None,
            "last_used_at": None,
        }
        with self._lock:
            self._tokens[token_id] = rec
            self._save_to_disk()
            return self._export_record(rec)

    def rotate_sub_token(self, token_id: str, new_token: str | None = None) -> dict[str, Any]:
        tid = str(token_id or "").strip()
        if tid == "master":
            raise ValueError("Use /api/hub/token/rotate to rotate the master token")
        candidate = str(new_token or "").strip()
        if candidate and len(candidate) < 16:
            raise ValueError("new_token must be at least 16 characters long")
        updated = candidate or secrets.token_urlsafe(24)
        with self._lock:
            rec = self._tokens.get(tid)
            if rec is None:
                raise KeyError(f"Unknown token_id: {tid}")
            if not rec.get("active", True):
                raise ValueError(f"Cannot rotate revoked token: {tid}")
            rec["token"] = updated
            rec["rotated_at"] = kst_now().isoformat()
            self._save_to_disk()
            return self._export_record(rec)

    def revoke_token(self, token_id: str) -> dict[str, Any]:
        tid = str(token_id or "").strip()
        if tid == "master":
            raise ValueError("Master admin token cannot be revoked")
        with self._lock:
            rec = self._tokens.get(tid)
            if rec is None:
                raise KeyError(f"Unknown token_id: {tid}")
            rec["active"] = False
            rec["revoked_at"] = kst_now().isoformat()
            self._save_to_disk()
            return self._export_record(rec)

    def list_tokens(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                self._export_record(rec)
                for rec in self._tokens.values()
                if include_revoked or rec.get("active", True)
            ]
        items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return items


    def get_token_info(self, token_id: str) -> dict[str, Any]:
        tid = str(token_id or "").strip()
        if tid == "master":
            return self.master_info()
        with self._lock:
            rec = self._tokens.get(tid)
            if rec is None:
                raise KeyError(f"Unknown token_id: {tid}")
            return self._export_record(rec)

    def master_info(self) -> dict[str, Any]:
        with self._lock:
            tok = self._master_token
        return {
            "token_id": "master",
            "label": "관리자 마스터 토큰",
            "role": ROLE_ADMIN,
            "store_scope": STORE_SCOPE_ALL,
            "allowed_stores": [],
            "token": tok,
            "active": True,
            "entry_path": "/admin",
            "pairing_path": f"/admin?token={tok}" if tok else "/admin",
        }

    @staticmethod
    def _export_record(rec: dict[str, Any]) -> dict[str, Any]:
        role = str(rec.get("role") or ROLE_PICKUP)
        entry = entry_path_for_role(role)
        tok = str(rec.get("token") or "")
        active = bool(rec.get("active", True))
        return {
            "token_id": str(rec["token_id"]),
            "label": str(rec.get("label") or ""),
            "role": role,
            "store_scope": str(rec.get("store_scope") or STORE_SCOPE_ALL),
            "allowed_stores": list(rec.get("allowed_stores") or []),
            "token": tok if active else "",
            "active": active,
            "entry_path": entry,
            "pairing_path": f"{entry}?token={tok}" if (active and tok) else entry,
            "created_at": rec.get("created_at"),
            "rotated_at": rec.get("rotated_at"),
            "revoked_at": rec.get("revoked_at"),
            "last_used_at": rec.get("last_used_at"),
        }

    def _load_from_disk(self) -> None:
        if self._storage_path is None or not self._storage_path.is_file():
            return
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
            records = raw.get("tokens") if isinstance(raw, dict) else None
            if not isinstance(records, list):
                return
            for item in records:
                if not isinstance(item, dict):
                    continue
                tid = str(item.get("token_id") or "").strip()
                if not tid or tid == "master":
                    continue
                self._tokens[tid] = dict(item)
        except Exception as exc:
            logger.warning("Failed to load hub token registry from %s: %s", self._storage_path, exc)

    def _save_to_disk(self) -> None:
        if self._storage_path is None:
            return
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "tokens": list(self._tokens.values())}
            tmp_path = self._storage_path.with_suffix(".tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self._storage_path)
        except Exception as exc:
            logger.error("Failed to persist hub token registry to %s: %s", self._storage_path, exc)




def render_qr_svg(content: str) -> bytes:
    """Render a crisp, scannable SVG QR code for a pairing URL (Zero-Qt)."""
    text = str(content or "").strip()
    if not text:
        raise ValueError("QR content is required")
    try:
        import qrcode  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("qrcode package is not installed (pip install qrcode)") from exc
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)
    rects: list[str] = []
    for y, row in enumerate(matrix):
        for x, cell in enumerate(row):
            if cell:
                rects.append(f'<rect x="{x}" y="{y}" width="1" height="1"/>')
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<g fill="#111111">{"".join(rects)}</g>'
        f"</svg>"
    )
    return svg.encode("utf-8")


__all__ = [
    "render_qr_svg",
    "AuthPrincipal",
    "HubTokenRegistry",
    "PICKUP_SAFE_EVENT_TYPES",
    "ROLE_ADMIN",
    "ROLE_PICKUP",
    "STORE_SCOPE_ALL",
    "VALID_ROLES",
    "entry_path_for_role",
    "normalize_store_scope",
]
