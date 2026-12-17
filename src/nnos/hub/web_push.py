"""Zero-Qt VAPID Web Push & Per-Token Notification Manager for Ninety-Nine OS Hub."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import struct
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from nnos.domain.entities import kst_now
from nnos.hub.auth_tokens import ROLE_ADMIN, ROLE_PICKUP, AuthPrincipal
from nnos.hub.event_bus import HubEvent, HubEventBus

logger = logging.getLogger(__name__)

ADMIN_CATEGORIES: tuple[dict[str, str], ...] = (
    {
        "key": "band_session_alert",
        "label": "밴드 세션 만료 경고",
        "description": "노트북 허브 밴드 로그인 만료 · 재로그인 필요 (긴급)",
        "urgent": "1",
    },
    {
        "key": "double_sale_warning",
        "label": "이중판매 · 예외 경고",
        "description": "번장·밴드 교차 충돌 또는 예외 승인 대기 발생",
        "urgent": "1",
    },
    {
        "key": "damine_unconfirmed_winner",
        "label": "다미네 미확인 낙찰자 경고",
        "description": "다미네 마감 후 수동 확인이 필요한 미확인 낙찰자 발생 시 즉시 알림",
        "urgent": "1",
    },
    {
        "key": "closing_result",
        "label": "다미네 21시 마감 결과",
        "description": "21:00 마감 / 낙찰·동기화 완료 후 댓글 오픈 결과 알림 (22:00 비상 오픈)",
        "urgent": "1",
    },
    {
        "key": "pickup_new",
        "label": "새 판매완료 · 픽업 대기",
        "description": "번장·밴드에서 새 판매완료 상품 감지",
        "urgent": "0",
    },
    {
        "key": "hub_system",
        "label": "허브 백업 · 스캔 · 업데이트",
        "description": "일일 백업 완료, 밴드 스캔 완료, 로테이션 발행 완료",
        "urgent": "0",
    },
)

PICKUP_CATEGORIES: tuple[dict[str, str], ...] = (
    {
        "key": "pickup_new",
        "label": "새 매장 픽업 대기 알림",
        "description": "허용된 매장에서 새 판매완료 상품이 들어오면 즉시 알림",
        "urgent": "0",
    },
    {
        "key": "damine_unconfirmed_winner",
        "label": "다미네 미확인 낙찰자 경고",
        "description": "다미네 마감 후 미확인 낙찰자가 남아 댓글 오픈이 보류될 때 즉시 알림",
        "urgent": "1",
    },
)

STORE_LABELS: dict[str, str] = {
    "ninety_nine": "나인티나인",
    "damine": "다미네옷가게",
}


def default_preferences_for_role(role: str) -> dict[str, Any]:
    """Return role-appropriate default notification preferences."""
    if role == ROLE_PICKUP:
        return {
            "enabled": True,
            "quiet_hours_enabled": False,
            "quiet_start": "23:00",
            "quiet_end": "08:00",
            "quiet_allow_urgent": True,
            "categories": {"pickup_new": True, "damine_unconfirmed_winner": True},
        }
    return {
        "enabled": True,
        "quiet_hours_enabled": False,
        "quiet_start": "23:00",
        "quiet_end": "08:00",
        "quiet_allow_urgent": True,
        "categories": {cat["key"]: True for cat in ADMIN_CATEGORIES},
    }


def categories_for_role(role: str) -> list[dict[str, Any]]:
    src = PICKUP_CATEGORIES if role == ROLE_PICKUP else ADMIN_CATEGORIES
    return [
        {
            "key": c["key"],
            "label": c["label"],
            "description": c["description"],
            "urgent": c["urgent"] == "1",
        }
        for c in src
    ]


def _parse_hhmm(value: str, fallback: int) -> int:
    try:
        parts = str(value or "").strip().split(":")
        h = int(parts[0])
        m = int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return fallback


def is_in_quiet_hours(prefs: dict[str, Any], now_kst: datetime | None = None) -> bool:
    """Check whether ``now_kst`` falls inside the configured KST quiet-hours window."""
    if not prefs.get("quiet_hours_enabled"):
        return False
    dt = now_kst or kst_now()
    cur = dt.hour * 60 + dt.minute
    start = _parse_hhmm(str(prefs.get("quiet_start") or "23:00"), 23 * 60)
    end = _parse_hhmm(str(prefs.get("quiet_end") or "08:00"), 8 * 60)
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    s = str(val or "").strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def _generate_vapid_keypair() -> tuple[str, str]:
    """Generate an EC P-256 VAPID keypair returning ``(public_b64url, private_pem)``."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    pub_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = _b64url_encode(pub_bytes)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return pub_b64, priv_pem


def _encrypt_aes128gcm(payload_bytes: bytes, client_p256dh_b64: str, client_auth_b64: str) -> bytes:
    """Encrypt Web Push payload per RFC 8291 (aes128gcm) using only ``cryptography``."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    client_pub_bytes = _b64url_decode(client_p256dh_b64)
    auth_secret = _b64url_decode(client_auth_b64)
    client_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), client_pub_bytes)

    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = as_priv.exchange(ec.ECDH(), client_pub)

    # RFC 8291 §3.3: derive 32-byte IKM from ECDH secret & auth secret
    key_info = b"WebPush: info\x00" + client_pub_bytes + as_pub_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    # RFC 8291 §3.4: CEK (16B) & Nonce (12B) derived with random 16B salt
    salt = os.urandom(16)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    # Final record delimiter 0x02 (RFC 8188 §2)
    ciphertext = AESGCM(cek).encrypt(nonce, payload_bytes + b"\x02", None)
    record_size = 4096
    header = salt + struct.pack("!I", record_size) + bytes([len(as_pub_bytes)]) + as_pub_bytes
    return header + ciphertext


def _build_vapid_auth_header(
    endpoint: str,
    vapid_private_pem: str,
    vapid_public_key: str,
    subject: str,
    ttl_seconds: int = 12 * 3600,
) -> str:
    """Create RFC 8292 ``Authorization: vapid t=<jwt>, k=<pub>`` header using ES256."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    parsed = urlparse(endpoint)
    aud = f"{parsed.scheme}://{parsed.netloc}"
    header_b64 = _b64url_encode(
        json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8")
    )
    claims_b64 = _b64url_encode(
        json.dumps(
            {
                "aud": aud,
                "exp": int(time.time()) + int(ttl_seconds),
                "sub": subject,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    private_key = serialization.load_pem_private_key(
        vapid_private_pem.encode("utf-8"),
        password=None,
    )
    if not isinstance(private_key, ec.EllipticCurvePrivateKey):
        raise ValueError("VAPID private key must be EC P-256")
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt_token = f"{header_b64}.{claims_b64}.{_b64url_encode(raw_sig)}"
    return f"vapid t={jwt_token}, k={vapid_public_key}"


def _send_webpush_native(
    *,
    endpoint: str,
    p256dh: str,
    auth: str,
    payload_bytes: bytes,
    vapid_private_pem: str,
    vapid_public_key: str,
    subject: str,
    ttl: int = 3600,
) -> tuple[bool, int, str]:
    """Send a single Web Push via native RFC 8291/8292 + httpx (works without pywebpush)."""
    import httpx

    body = _encrypt_aes128gcm(payload_bytes, p256dh, auth)
    auth_header = _build_vapid_auth_header(
        endpoint=endpoint,
        vapid_private_pem=vapid_private_pem,
        vapid_public_key=vapid_public_key,
        subject=subject,
    )
    headers = {
        "Authorization": auth_header,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(int(ttl)),
        "Urgency": "high",
    }
    resp = httpx.post(endpoint, content=body, headers=headers, timeout=12.0)
    if 200 <= resp.status_code < 300:
        return True, resp.status_code, ""
    detail = (resp.text or "").strip().replace("\n", " ")[:180]
    return False, resp.status_code, f"HTTP {resp.status_code}" + (f": {detail}" if detail else "")


FCM_CHANNEL_ID = "nnos_urgent_popup"


def _build_fcm_v1_payload(fcm_token: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Build an Android high-priority heads-up popup FCM HTTP v1 payload."""
    title = str(payload.get("title") or "Ninety-Nine OS")
    body = str(payload.get("body") or "새로운 운영 알림이 도착했습니다.")
    url = str(payload.get("url") or "/pickup")
    tag = str(payload.get("tag") or f"nnos-{int(time.time())}")
    category = str(payload.get("category") or "general")
    urgent = "1" if payload.get("urgent") else "0"
    return {
        "message": {
            "token": fcm_token,
            "notification": {
                "title": title,
                "body": body,
            },
            "data": {
                "title": title,
                "body": body,
                "url": url,
                "tag": tag,
                "category": category,
                "urgent": urgent,
            },
            "android": {
                "priority": "HIGH",
                "notification": {
                    "channel_id": FCM_CHANNEL_ID,
                    "sound": "default",
                    "default_vibrate_timings": True,
                    "notification_priority": "PRIORITY_MAX",
                    "visibility": "PUBLIC",
                    "icon": "ic_stat_nnos",
                    "tag": tag,
                },
            },
        }
    }


def _mint_fcm_access_token(sa_info: dict[str, Any]) -> tuple[str, float]:
    """Mint a Google OAuth2 bearer token for FCM HTTP v1 using cryptography RS256."""
    import httpx
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    client_email = str(sa_info.get("client_email") or "").strip()
    private_key_pem = str(sa_info.get("private_key") or "").strip()
    token_uri = str(sa_info.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
    if not client_email or not private_key_pem:
        raise ValueError("Firebase service account JSON missing client_email or private_key")

    now = int(time.time())
    header_b64 = _b64url_encode(
        json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    claims_b64 = _b64url_encode(
        json.dumps(
            {
                "iss": client_email,
                "scope": "https://www.googleapis.com/auth/firebase.messaging",
                "aud": token_uri,
                "iat": now,
                "exp": now + 3600,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    private_key = serialization.load_pem_private_key(
        private_key_pem.encode("utf-8"),
        password=None,
    )
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise ValueError("Firebase service account private_key must be RSA")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{header_b64}.{claims_b64}.{_b64url_encode(sig)}"
    resp = httpx.post(
        token_uri,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
        timeout=12.0,
    )
    resp.raise_for_status()
    tok_data = resp.json()
    access_token = str(tok_data.get("access_token") or "")
    expires_in = int(tok_data.get("expires_in") or 3600)
    if not access_token:
        raise ValueError("OAuth2 token response missing access_token")
    return access_token, time.time() + max(60, expires_in - 180)


def map_hub_event_to_push(event: HubEvent) -> dict[str, Any] | None:
    """Convert an internal ``HubEvent`` into a push notification spec, or ``None``."""
    et = event.event_type
    store_name = STORE_LABELS.get(event.store_id, event.store_id)
    payload = event.payload or {}

    if et == "band_session_alert":
        msg = str(payload.get("message") or "밴드 로그인 세션이 만료되었습니다.")
        return {
            "category": "band_session_alert",
            "urgent": True,
            "roles": (ROLE_ADMIN,),
            "store_id": event.store_id,
            "title": f"[{store_name}] 밴드 세션 경고",
            "body": msg,
            "url": "/admin",
            "tag": f"band-alert-{event.store_id}",
        }
    if et in ("sale_confirmed", "band_sold_detected", "bunjang_sold_detected"):
        title_item = str(payload.get("title") or payload.get("sku_code") or "새 판매완료 상품")
        ch = str(payload.get("channel_code") or ("밴드" if "band" in et else "번장"))
        return {
            "category": "pickup_new",
            "urgent": False,
            "roles": (ROLE_ADMIN, ROLE_PICKUP),
            "store_id": event.store_id,
            "title": f"[{store_name}] 픽업 대기 ({ch})",
            "body": title_item,
            "url": "/pickup",
            "tag": f"pickup-{event.store_id}",
        }
    if et == "double_sale_warning":
        detail = str(payload.get("message") or "이중판매 경고가 감지되었습니다.")
        return {
            "category": "double_sale_warning",
            "urgent": True,
            "roles": (ROLE_ADMIN,),
            "store_id": event.store_id,
            "title": f"[{store_name}] 이중판매 경고",
            "body": detail,
            "url": "/admin",
            "tag": f"double-sale-{event.store_id}",
        }
    if et == "channel_session_logout_alert":
        dropped = payload.get("dropped_labels") or []
        summary = ", ".join(str(x) for x in dropped[:6] if str(x).strip())
        detail = str(
            payload.get("message")
            or (
                f"{summary} 로그인이 풀렸습니다. 서버 세션 재로그인이 필요합니다."
                if summary
                else "일부 채널 로그인이 풀렸습니다. 서버 세션을 확인해 주세요."
            )
        )
        return {
            "category": "channel_session_logout",
            "urgent": True,
            "roles": (ROLE_ADMIN,),
            "store_id": "hub",
            "title": "[Ninety-Nine OS] 채널 로그인 풀림 감지",
            "body": detail,
            "url": "/admin",
            "tag": "channel-session-logout",
        }
    if et == "damine_unconfirmed_winner_alert":
        pending_cnt = int(
            payload.get("total_unconfirmed_count") or payload.get("pending_count") or 1
        )
        detail = str(
            payload.get("message")
            or f"미확인 낙찰자 {pending_cnt}건이 남아 댓글 오픈이 보류되었습니다. 확인해 주세요."
        )
        return {
            "category": "damine_unconfirmed_winner",
            "urgent": True,
            "roles": (ROLE_ADMIN, ROLE_PICKUP),
            "store_id": "damine",
            "title": "[다미네옷가게] ⚠️ 미확인 낙찰자 확인 필요",
            "body": detail,
            "url": "/pickup#unconfirmed",
            "tag": "damine-unconfirmed-winner",
        }
    if et == "closing_result":
        detail = str(payload.get("message") or "다미네 21시 마감 작업이 완료되었습니다.")
        return {
            "category": "closing_result",
            "urgent": True,
            "roles": (ROLE_ADMIN,),
            "store_id": event.store_id,
            "title": f"[{store_name}] 21시 마감 알림",
            "body": detail,
            "url": "/admin",
            "tag": "damine-closing",
        }
    if et in (
        "hub_backup_completed",
        "band_scan_finished",
        "rotation_publish_finished",
        "band_rotation_finished",
    ):
        labels = {
            "hub_backup_completed": ("허브 백업 완료", "SQLite 일일 백업이 완료되었습니다."),
            "band_scan_finished": (
                f"[{store_name}] 밴드 스캔 완료",
                "최신 밴드 판매 내역을 갱신했습니다.",
            ),
            "rotation_publish_finished": (
                f"[{store_name}] 로테이션 발행 완료",
                "밴드 예약 발행 작업이 완료되었습니다.",
            ),
            "band_rotation_finished": (
                f"[{store_name}] 로테이션 발행 완료",
                "밴드 예약 발행 작업이 완료되었습니다.",
            ),
        }
        t, b = labels[et]
        return {
            "category": "hub_system",
            "urgent": False,
            "roles": (ROLE_ADMIN,),
            "store_id": event.store_id,
            "title": t,
            "body": str(payload.get("message") or b),
            "url": "/admin",
            "tag": f"sys-{et}",
        }
    return None


class HubWebPushManager:
    """Manages VAPID keys, per-token push subscriptions, preferences, and background dispatch."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        vapid_subject: str = "mailto:admin@ninety-nine-vintage.store",
    ) -> None:
        self._lock = threading.RLock()
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._vapid_subject = vapid_subject
        self._vapid_public_key: str = ""
        self._vapid_private_pem: str = ""
        # token_id -> preference dict
        self._preferences: dict[str, dict[str, Any]] = {}
        # endpoint -> subscription record
        self._subscriptions: dict[str, dict[str, Any]] = {}
        # bounded persisted notification history (newest first)
        self._history: list[dict[str, Any]] = []
        self._max_history_items = 120
        # store_id -> KST date (YYYY-MM-DD) of the last closing_result push sent
        self._closing_result_notified: dict[str, str] = {}
        self._fcm_access_token: str = ""
        self._fcm_token_expiry: float = 0.0
        self._stop_event = threading.Event()
        self._bus_thread: threading.Thread | None = None
        self._load_or_init_vapid()
        self._load_state()

    @property
    def vapid_public_key(self) -> str:
        with self._lock:
            return self._vapid_public_key

    @property
    def is_available(self) -> bool:
        return bool(self.vapid_public_key)

    @property
    def total_subscription_count(self) -> int:
        with self._lock:
            return len(self._subscriptions)

    @staticmethod
    def _endpoint_id(endpoint: str) -> str:
        return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:12]

    def get_preferences(self, principal: AuthPrincipal) -> dict[str, Any]:
        with self._lock:
            base = default_preferences_for_role(principal.role)
            saved = self._preferences.get(principal.token_id)
            if isinstance(saved, dict):
                merged = {**base, **saved}
                merged_cats = dict(base["categories"])
                if isinstance(saved.get("categories"), dict):
                    for k in merged_cats:
                        if k in saved["categories"]:
                            merged_cats[k] = bool(saved["categories"][k])
                merged["categories"] = merged_cats
            else:
                merged = base
            sub_count = sum(
                1 for s in self._subscriptions.values() if s.get("token_id") == principal.token_id
            )
            return {
                "token_id": principal.token_id,
                "role": principal.role,
                "preferences": merged,
                "categories_meta": categories_for_role(principal.role),
                "subscription_count": sub_count,
                "vapid_available": self.is_available,
            }

    def update_preferences(
        self,
        principal: AuthPrincipal,
        updates: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            current = self.get_preferences(principal)["preferences"]
            if "enabled" in updates:
                current["enabled"] = bool(updates["enabled"])
            if "quiet_hours_enabled" in updates:
                current["quiet_hours_enabled"] = bool(updates["quiet_hours_enabled"])
            if "quiet_allow_urgent" in updates:
                current["quiet_allow_urgent"] = bool(updates["quiet_allow_urgent"])
            for field in ("quiet_start", "quiet_end"):
                if field in updates:
                    val = str(updates[field] or "").strip()
                    if len(val) == 5 and val[2] == ":":
                        current[field] = val
            if isinstance(updates.get("categories"), dict):
                cats = dict(current["categories"])
                for k in cats:
                    if k in updates["categories"]:
                        cats[k] = bool(updates["categories"][k])
                current["categories"] = cats
            self._preferences[principal.token_id] = current
            self._save_state()
            return self.get_preferences(principal)

    def subscribe(
        self,
        principal: AuthPrincipal,
        subscription: dict[str, Any],
        *,
        device_label: str = "",
        user_agent: str = "",
    ) -> dict[str, Any]:
        endpoint = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys")
        if not endpoint or not isinstance(keys, dict):
            raise ValueError("Valid PushSubscription (endpoint + keys) is required")
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        if not p256dh or not auth:
            raise ValueError("PushSubscription keys.p256dh and keys.auth are required")
        cleaned_label = str(device_label or "").strip()[:80]
        rec = {
            "endpoint": endpoint,
            "endpoint_id": self._endpoint_id(endpoint),
            "keys": {"p256dh": p256dh, "auth": auth},
            "token_id": principal.token_id,
            "role": principal.role,
            "store_scope": principal.store_scope,
            "allowed_stores": list(principal.allowed_stores),
            "device_label": cleaned_label or principal.label or principal.role,
            "user_agent": str(user_agent or "").strip()[:160],
            "updated_at": kst_now().isoformat(),
        }
        with self._lock:
            self._subscriptions[endpoint] = rec
            self._save_state()
        return {
            "ok": True,
            "endpoint": endpoint,
            "endpoint_id": rec["endpoint_id"],
            "token_id": principal.token_id,
        }

    def subscribe_native(
        self,
        principal: AuthPrincipal,
        *,
        fcm_token: str,
        platform: str = "android",
        device_label: str = "",
    ) -> dict[str, Any]:
        """Register a native Android/iOS FCM device token alongside Web Push subscriptions."""
        clean_tok = str(fcm_token or "").strip()
        if not clean_tok:
            raise ValueError("fcm_token is required")
        endpoint = f"fcm://{clean_tok}"
        cleaned_label = str(device_label or "").strip()[:64]
        rec = {
            "endpoint": endpoint,
            "endpoint_id": self._endpoint_id(endpoint),
            "kind": "fcm",
            "fcm_token": clean_tok,
            "platform": str(platform or "android").strip().lower()[:16],
            "keys": {},
            "token_id": principal.token_id,
            "role": principal.role,
            "store_scope": principal.store_scope,
            "allowed_stores": list(principal.allowed_stores),
            "device_label": cleaned_label or "Android 99 앱",
            "updated_at": kst_now().isoformat(),
        }
        with self._lock:
            self._subscriptions[endpoint] = rec
            self._save_state()
        return {
            "ok": True,
            "endpoint": endpoint,
            "endpoint_id": rec["endpoint_id"],
            "token_id": principal.token_id,
            "kind": "fcm",
        }

    def list_subscriptions(
        self,
        principal: AuthPrincipal,
        *,
        include_all: bool = False,
    ) -> dict[str, Any]:
        """List sanitized per-device push subscriptions owned by the caller's token."""
        with self._lock:
            items: list[dict[str, Any]] = []
            for ep, rec in self._subscriptions.items():
                if not (include_all and principal.is_admin):
                    if rec.get("token_id") != principal.token_id:
                        continue
                host = (
                    "FCM 네이티브 앱"
                    if ep.startswith("fcm://")
                    else (urlparse(ep).netloc or "push-endpoint")
                )
                items.append(
                    {
                        "endpoint_id": str(rec.get("endpoint_id") or self._endpoint_id(ep)),
                        "endpoint_suffix": ep[-8:] if len(ep) >= 8 else ep,
                        "host": host,
                        "device_label": str(rec.get("device_label") or rec.get("role") or "기기"),
                        "token_id": str(rec.get("token_id") or ""),
                        "role": str(rec.get("role") or ROLE_PICKUP),
                        "updated_at": str(rec.get("updated_at") or ""),
                        "is_own_token": rec.get("token_id") == principal.token_id,
                    }
                )
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        return {"items": items, "count": len(items)}

    def remove_subscription_by_id(
        self,
        principal: AuthPrincipal,
        endpoint_id: str,
    ) -> dict[str, Any]:
        target_id = str(endpoint_id or "").strip()
        if not target_id:
            raise ValueError("endpoint_id is required")
        with self._lock:
            matched_ep = ""
            for ep, rec in self._subscriptions.items():
                cur_id = str(rec.get("endpoint_id") or self._endpoint_id(ep))
                if cur_id == target_id:
                    if principal.is_admin or rec.get("token_id") == principal.token_id:
                        matched_ep = ep
                    break
            if matched_ep:
                self._subscriptions.pop(matched_ep, None)
                self._save_state()
                return {"ok": True, "removed": True, "endpoint_id": target_id}
        return {"ok": True, "removed": False, "endpoint_id": target_id}

    def clear_all_subscriptions(
        self,
        principal: AuthPrincipal,
        *,
        web_only: bool = False,
    ) -> dict[str, Any]:
        """Admin-only reset: disconnect all (or only legacy web) push subscriptions."""
        if not principal.is_admin:
            raise PermissionError("admin role required")
        with self._lock:
            if web_only:
                targets = [ep for ep in list(self._subscriptions.keys()) if not ep.startswith("fcm://")]
                for ep in targets:
                    self._subscriptions.pop(ep, None)
                removed = len(targets)
            else:
                removed = len(self._subscriptions)
                self._subscriptions.clear()
            self._save_state()
            remaining = len(self._subscriptions)
        return {
            "ok": True,
            "removed": removed,
            "remaining": remaining,
            "web_only": bool(web_only),
        }

    def _record_history(
        self,
        *,
        category: str,
        title: str,
        body: str,
        url: str,
        store_id: str,
        roles: tuple[str, ...],
        urgent: bool = False,
        target_token_id: str = "",
    ) -> dict[str, Any]:
        now_iso = kst_now().isoformat(timespec="seconds")
        entry_id = hashlib.sha256(
            f"{now_iso}|{category}|{store_id}|{title}|{body}|{len(self._history)}".encode()
        ).hexdigest()[:14]
        entry: dict[str, Any] = {
            "id": entry_id,
            "category": category,
            "title": title,
            "body": body,
            "url": url,
            "store_id": store_id,
            "roles": list(roles),
            "target_token_id": str(target_token_id or "").strip(),
            "urgent": bool(urgent),
            "created_at": now_iso,
            "read_by": [],
        }
        with self._lock:
            self._history.insert(0, entry)
            if len(self._history) > self._max_history_items:
                self._history = self._history[: self._max_history_items]
            self._save_state()
        return entry

    def _history_visible_to(self, entry: dict[str, Any], principal: AuthPrincipal) -> bool:
        target_tid = str(entry.get("target_token_id") or "").strip()
        if target_tid and target_tid != "all_pickup":
            if not principal.is_admin and principal.token_id != target_tid:
                return False
        roles = entry.get("roles") or []
        if roles and principal.role not in roles:
            return False
        store_id = str(entry.get("store_id") or "")
        if (
            not principal.is_admin
            and store_id
            and store_id not in {"all", "hub"}
            and principal.store_scope != "all"
            and principal.allowed_stores
            and store_id not in principal.allowed_stores
        ):
            return False
        return True

    def list_history(self, principal: AuthPrincipal, *, limit: int = 40) -> dict[str, Any]:
        cap = max(1, min(100, int(limit)))
        tid = principal.token_id
        with self._lock:
            visible = [e for e in self._history if self._history_visible_to(e, principal)]
            unread_count = sum(1 for e in visible if tid not in (e.get("read_by") or []))
            items = [
                {
                    "id": str(e.get("id") or ""),
                    "category": str(e.get("category") or ""),
                    "title": str(e.get("title") or ""),
                    "body": str(e.get("body") or ""),
                    "url": str(e.get("url") or "/admin"),
                    "store_id": str(e.get("store_id") or ""),
                    "urgent": bool(e.get("urgent", False)),
                    "created_at": str(e.get("created_at") or ""),
                    "read": tid in (e.get("read_by") or []),
                }
                for e in visible[:cap]
            ]
        return {"items": items, "unread_count": unread_count, "total": len(visible)}

    def mark_history_read(
        self,
        principal: AuthPrincipal,
        item_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        tid = principal.token_id
        target_ids = {str(x).strip() for x in item_ids if str(x).strip()} if item_ids else None
        marked = 0
        with self._lock:
            for e in self._history:
                if not self._history_visible_to(e, principal):
                    continue
                if target_ids is not None and str(e.get("id") or "") not in target_ids:
                    continue
                read_by = list(e.get("read_by") or [])
                if tid not in read_by:
                    read_by.append(tid)
                    e["read_by"] = read_by
                    marked += 1
            if marked > 0:
                self._save_state()
        return {"ok": True, "marked": marked}

    def unsubscribe(self, principal: AuthPrincipal, endpoint: str) -> dict[str, Any]:
        ep = str(endpoint or "").strip()
        if not ep:
            raise ValueError("endpoint is required")
        with self._lock:
            existing = self._subscriptions.get(ep)
            if existing and (principal.is_admin or existing.get("token_id") == principal.token_id):
                self._subscriptions.pop(ep, None)
                self._save_state()
                return {"ok": True, "removed": True}
        return {"ok": True, "removed": False}

    def should_deliver(
        self,
        sub: dict[str, Any],
        spec: dict[str, Any],
        *,
        now_kst: datetime | None = None,
    ) -> bool:
        role = str(sub.get("role") or ROLE_PICKUP)
        if role not in spec["roles"]:
            return False
        store_id = str(spec.get("store_id") or "")
        scope = str(sub.get("store_scope") or "all")
        allowed = sub.get("allowed_stores") or []
        if role != ROLE_ADMIN and scope != "all" and allowed and store_id not in allowed:
            return False
        tid = str(sub.get("token_id") or "")
        base = default_preferences_for_role(role)
        prefs = {**base, **(self._preferences.get(tid) or {})}
        if not prefs.get("enabled", True):
            return False
        cats = {**base["categories"], **(prefs.get("categories") or {})}
        if not cats.get(spec["category"], False):
            return False
        if is_in_quiet_hours(prefs, now_kst=now_kst):
            if not (spec.get("urgent") and prefs.get("quiet_allow_urgent", True)):
                return False
        return True

    def dispatch_event(self, event: HubEvent) -> int:
        spec = map_hub_event_to_push(event)
        if spec is None:
            return 0
        if event.event_type == "closing_result":
            store_key = str(event.store_id or "").strip() or "unknown"
            today_kst = kst_now().date().isoformat()
            with self._lock:
                if self._closing_result_notified.get(store_key) == today_kst:
                    logger.debug(
                        "Suppressing duplicate closing_result notification for %s on %s",
                        store_key,
                        today_kst,
                    )
                    return 0
                self._closing_result_notified[store_key] = today_kst
                self._save_state()
        self._record_history(
            category=str(spec["category"]),
            title=str(spec["title"]),
            body=str(spec["body"]),
            url=str(spec["url"]),
            store_id=str(spec.get("store_id") or ""),
            roles=tuple(spec["roles"]),
            urgent=bool(spec.get("urgent", False)),
        )
        with self._lock:
            targets = [s for s in self._subscriptions.values() if self.should_deliver(s, spec)]
        if not targets:
            return 0
        payload = {
            "title": spec["title"],
            "body": spec["body"],
            "url": spec["url"],
            "tag": spec["tag"],
            "category": spec["category"],
            "icon": "/icons/pickup-192.png" if spec["url"] == "/pickup" else "/icons/admin-192.png",
        }
        return self._send_to_targets(targets, payload)

    def send_custom_push(
        self,
        target_token_id: str,
        *,
        title: str,
        body: str,
        urgent: bool = True,
        url: str = "/pickup",
        caller_token_id: str = "",
    ) -> dict[str, Any]:
        """Send an admin-authored custom push alert to admin_self, pickup token, or all pickup."""
        target = str(target_token_id or "all_pickup").strip() or "all_pickup"
        clean_title = str(title or "").strip()[:80] or "99 OS 매장 안내"
        clean_body = str(body or "").strip()[:400]
        if not clean_body:
            raise ValueError("알림 메시지 내용을 입력해 주세요.")

        is_admin_only = target == "admin_self"
        resolved_url = "/admin" if is_admin_only else url
        resolved_roles = (ROLE_ADMIN,) if is_admin_only else (ROLE_ADMIN, ROLE_PICKUP)
        resolved_target_id = (caller_token_id or "admin_self") if is_admin_only else target

        entry = self._record_history(
            category="custom_alert",
            title=clean_title,
            body=clean_body,
            url=resolved_url,
            store_id="all",
            roles=resolved_roles,
            urgent=bool(urgent),
            target_token_id=resolved_target_id,
        )

        with self._lock:
            if is_admin_only:
                if caller_token_id:
                    targets = [
                        s
                        for s in self._subscriptions.values()
                        if s.get("token_id") == caller_token_id
                    ]
                else:
                    targets = [
                        s for s in self._subscriptions.values() if s.get("role") == ROLE_ADMIN
                    ]
            elif target == "all_pickup":
                targets = [
                    s for s in self._subscriptions.values() if s.get("role") == ROLE_PICKUP
                ]
            else:
                targets = [
                    s for s in self._subscriptions.values() if s.get("token_id") == target
                ]

        payload = {
            "title": clean_title,
            "body": clean_body,
            "url": resolved_url,
            "tag": f"custom-{entry['id']}",
            "category": "custom_alert",
            "icon": "/icons/admin-192.png" if is_admin_only else "/icons/pickup-192.png",
        }
        sent = 0
        errors: list[str] = []
        stale_count = 0
        if targets:
            sent, errors, stale_count = self._send_to_targets_detailed(targets, payload)
        return {
            "ok": True,
            "target_token_id": target,
            "history_id": entry["id"],
            "sent": sent,
            "total": len(targets),
            "stale_removed": stale_count,
            "errors": errors[:3],
            "title": clean_title,
            "body": clean_body,
        }

    def send_test_push(
        self,
        principal: AuthPrincipal,
        *,
        delay_seconds: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            targets = [
                dict(s)
                for s in self._subscriptions.values()
                if s.get("token_id") == principal.token_id
            ]
        if not targets:
            return {
                "ok": False,
                "sent": 0,
                "total": 0,
                "error": "등록된 푸시 기기가 없습니다. 먼저 [🔔 푸시 켜기]를 눌러주세요.",
            }
        delay = max(0, min(30, int(delay_seconds or 0)))
        payload = {
            "title": "99 OS 테스트 알림",
            "body": f"{principal.label or principal.role} 기기 백그라운드 푸시가 정상 작동합니다.",
            "url": principal.entry_path,
            "tag": f"test-{principal.token_id}-{int(time.time())}",
            "icon": "/icons/pickup-192.png"
            if principal.role == ROLE_PICKUP
            else "/icons/admin-192.png",
        }
        if delay > 0:
            timer = threading.Timer(
                delay,
                self._send_to_targets_detailed,
                args=(targets, payload),
            )
            timer.daemon = True
            timer.start()
            return {
                "ok": True,
                "scheduled": True,
                "delay_seconds": delay,
                "sent": 0,
                "total": len(targets),
                "stale_removed": 0,
            }
        sent, errors, stale_count = self._send_to_targets_detailed(targets, payload)
        result: dict[str, Any] = {
            "ok": sent > 0,
            "sent": sent,
            "total": len(targets),
            "stale_removed": stale_count,
        }
        if sent == 0:
            if stale_count > 0:
                result["error"] = (
                    "만료된 푸시 구독을 정리했습니다. [🔔 푸시 켜기]를 다시 누른 뒤 테스트하세요."
                )
            elif errors:
                result["error"] = f"발송 실패 ({errors[0]})"
            else:
                result["error"] = "발송 실패 (VAPID 키 또는 네트워크 확인 필요)"
        return result

    def _send_to_targets(self, targets: list[dict[str, Any]], payload: dict[str, Any]) -> int:
        sent, _errors, _stale = self._send_to_targets_detailed(targets, payload)
        return sent

    def _load_firebase_service_account(self) -> dict[str, Any] | None:
        env_path = os.environ.get("NNOS_FIREBASE_SERVICE_ACCOUNT", "").strip()
        candidates: list[Path] = []
        if env_path:
            candidates.append(Path(env_path))
        if self._data_dir is not None:
            candidates.append(self._data_dir / "firebase_service_account.json")
        for cand in candidates:
            if cand.is_file():
                try:
                    return json.loads(cand.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to parse Firebase service account %s: %s", cand, exc)
        return None

    def _send_fcm_v1(self, fcm_token: str, payload: dict[str, Any]) -> tuple[bool, int, str]:
        import httpx

        sa_info = self._load_firebase_service_account()
        if not sa_info:
            return False, 503, "firebase_service_account.json 미설정"
        project_id = str(sa_info.get("project_id") or "").strip()
        if not project_id:
            return False, 500, "Firebase project_id 누락"
        if not self._fcm_access_token or time.time() >= self._fcm_token_expiry:
            tok, exp = _mint_fcm_access_token(sa_info)
            self._fcm_access_token = tok
            self._fcm_token_expiry = exp
        url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
        resp = httpx.post(
            url,
            json=_build_fcm_v1_payload(fcm_token, payload),
            headers={
                "Authorization": f"Bearer {self._fcm_access_token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            timeout=12.0,
        )
        if 200 <= resp.status_code < 300:
            return True, resp.status_code, ""
        detail = (resp.text or "").strip().replace("\n", " ")[:180]
        return False, resp.status_code, f"FCM HTTP {resp.status_code}" + (
            f": {detail}" if detail else ""
        )

    def _send_to_targets_detailed(
        self,
        targets: list[dict[str, Any]],
        payload: dict[str, Any],
    ) -> tuple[int, list[str], int]:
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        sent = 0
        stale: list[str] = []
        errors: list[str] = []
        for sub in targets:
            endpoint = str(sub.get("endpoint") or "")
            is_fcm = sub.get("kind") == "fcm" or endpoint.startswith("fcm://")
            if is_fcm:
                fcm_token = str(sub.get("fcm_token") or endpoint.removeprefix("fcm://"))
                try:
                    ok, status, err_msg = self._send_fcm_v1(fcm_token, payload)
                    if ok:
                        sent += 1
                    elif status == 404 or "UNREGISTERED" in err_msg.upper():
                        stale.append(endpoint)
                        errors.append("FCM 만료 토큰 정리")
                    else:
                        logger.warning("FCM delivery failed (%s): %s", status, err_msg)
                        errors.append(err_msg or f"FCM HTTP {status}")
                except Exception as exc:
                    logger.warning("FCM unexpected error: %s", exc)
                    errors.append(str(exc)[:140])
                continue

            if not self._vapid_private_pem or not self._vapid_public_key:
                errors.append("VAPID 키가 초기화되지 않았습니다")
                continue
            keys = sub.get("keys") or {}
            p256dh = str(keys.get("p256dh") or "")
            auth = str(keys.get("auth") or "")
            try:
                ok, status, err_msg = _send_webpush_native(
                    endpoint=endpoint,
                    p256dh=p256dh,
                    auth=auth,
                    payload_bytes=raw_bytes,
                    vapid_private_pem=self._vapid_private_pem,
                    vapid_public_key=self._vapid_public_key,
                    subject=self._vapid_subject,
                    ttl=3600,
                )
                if ok:
                    sent += 1
                elif status in (404, 410):
                    stale.append(endpoint)
                    errors.append(f"HTTP {status} 만료 구독")
                else:
                    logger.warning("WebPush delivery failed (%s): %s", status, err_msg)
                    errors.append(err_msg or f"HTTP {status}")
            except Exception as exc:
                logger.warning("WebPush unexpected error: %s", exc)
                errors.append(str(exc)[:140])
        if stale:
            with self._lock:
                for ep in stale:
                    self._subscriptions.pop(ep, None)
                self._save_state()
        return sent, errors, len(stale)

    def start_event_listener(self, event_bus: HubEventBus) -> None:
        if self._bus_thread is not None and self._bus_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            with event_bus.subscribe() as sub_q:
                while not self._stop_event.is_set():
                    try:
                        ev = sub_q.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    try:
                        self.dispatch_event(ev)
                    except Exception as exc:
                        logger.debug("WebPush dispatch error: %s", exc)

        self._bus_thread = threading.Thread(
            target=_loop,
            name="nnos-hub-webpush",
            daemon=True,
        )
        self._bus_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._bus_thread is not None and self._bus_thread.is_alive():
            self._bus_thread.join(timeout=2.0)
        self._bus_thread = None

    def _load_or_init_vapid(self) -> None:
        vapid_path = self._data_dir / "hub_vapid.json" if self._data_dir else None
        if vapid_path and vapid_path.is_file():
            try:
                data = json.loads(vapid_path.read_text(encoding="utf-8"))
                pub = str(data.get("public_key") or "").strip()
                priv = str(data.get("private_pem") or "").strip()
                if pub and priv:
                    self._vapid_public_key = pub
                    self._vapid_private_pem = priv
                    return
            except Exception as exc:
                logger.warning("Failed to load VAPID keys: %s", exc)
        try:
            pub, priv = _generate_vapid_keypair()
            self._vapid_public_key = pub
            self._vapid_private_pem = priv
            if vapid_path:
                vapid_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = vapid_path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"public_key": pub, "private_pem": priv}, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp, vapid_path)
        except Exception as exc:
            logger.warning("VAPID key generation unavailable: %s", exc)

    def _load_state(self) -> None:
        if self._data_dir is None:
            return
        state_path = self._data_dir / "hub_push_subscriptions.json"
        if not state_path.is_file():
            return
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data.get("preferences"), dict):
                self._preferences = dict(data["preferences"])
            if isinstance(data.get("subscriptions"), dict):
                self._subscriptions = dict(data["subscriptions"])
            if isinstance(data.get("history"), list):
                self._history = [
                    x for x in data["history"] if isinstance(x, dict)
                ][: self._max_history_items]
            if isinstance(data.get("closing_result_notified"), dict):
                self._closing_result_notified = {
                    str(k): str(v)
                    for k, v in data["closing_result_notified"].items()
                    if str(k).strip() and str(v).strip()
                }
        except Exception as exc:
            logger.warning("Failed to load push state: %s", exc)

    def _save_state(self) -> None:
        if self._data_dir is None:
            return
        try:
            state_path = self._data_dir / "hub_push_subscriptions.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "preferences": self._preferences,
                        "subscriptions": self._subscriptions,
                        "history": self._history[: self._max_history_items],
                        "closing_result_notified": self._closing_result_notified,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, state_path)
        except Exception as exc:
            logger.error("Failed to persist push state: %s", exc)


__all__ = [
    "ADMIN_CATEGORIES",
    "HubWebPushManager",
    "PICKUP_CATEGORIES",
    "categories_for_role",
    "default_preferences_for_role",
    "is_in_quiet_hours",
    "map_hub_event_to_push",
]
