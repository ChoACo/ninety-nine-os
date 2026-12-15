"""Zero-Qt VAPID Web Push & Per-Token Notification Manager for Ninety-Nine OS Hub (PR-125)."""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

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
        "key": "closing_result",
        "label": "다미네 21시 마감 결과",
        "description": "21:00 마감 / 21:30 열기 실행 결과 알림",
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
            "categories": {"pickup_new": True},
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


def _generate_vapid_keypair() -> tuple[str, str]:
    """Generate an EC P-256 VAPID keypair returning ``(public_b64url, private_pem)``."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    pub_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return pub_b64, priv_pem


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
    if et in ("hub_backup_completed", "band_scan_finished", "rotation_publish_finished"):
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
    ) -> dict[str, Any]:
        endpoint = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys")
        if not endpoint or not isinstance(keys, dict):
            raise ValueError("Valid PushSubscription (endpoint + keys) is required")
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        if not p256dh or not auth:
            raise ValueError("PushSubscription keys.p256dh and keys.auth are required")
        rec = {
            "endpoint": endpoint,
            "keys": {"p256dh": p256dh, "auth": auth},
            "token_id": principal.token_id,
            "role": principal.role,
            "store_scope": principal.store_scope,
            "allowed_stores": list(principal.allowed_stores),
            "updated_at": kst_now().isoformat(),
        }
        with self._lock:
            self._subscriptions[endpoint] = rec
            self._save_state()
        return {"ok": True, "endpoint": endpoint, "token_id": principal.token_id}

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

    def send_test_push(self, principal: AuthPrincipal) -> dict[str, Any]:
        with self._lock:
            targets = [
                s for s in self._subscriptions.values() if s.get("token_id") == principal.token_id
            ]
        if not targets:
            return {
                "ok": False,
                "sent": 0,
                "error": "등록된 푸시 기기가 없습니다. 먼저 푸시를 켜세요.",
            }
        payload = {
            "title": "99 OS 테스트 알림",
            "body": f"{principal.label or principal.role} 기기 백그라운드 푸시가 정상 작동합니다.",
            "url": principal.entry_path,
            "tag": f"test-{principal.token_id}",
            "icon": "/icons/pickup-192.png"
            if principal.role == ROLE_PICKUP
            else "/icons/admin-192.png",
        }
        sent = self._send_to_targets(targets, payload)
        return {"ok": sent > 0, "sent": sent, "total": len(targets)}

    def _send_to_targets(self, targets: list[dict[str, Any]], payload: dict[str, Any]) -> int:
        try:
            from pywebpush import WebPushException, webpush  # type: ignore[import-not-found]
        except ImportError:
            logger.debug("pywebpush is not installed; skipping Web Push delivery")
            return 0
        if not self._vapid_private_pem:
            return 0
        raw_data = json.dumps(payload, ensure_ascii=False)
        sent = 0
        stale: list[str] = []
        for sub in targets:
            try:
                webpush(
                    subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
                    data=raw_data,
                    vapid_private_key=self._vapid_private_pem,
                    vapid_claims={"sub": self._vapid_subject},
                    ttl=3600,
                )
                sent += 1
            except WebPushException as exc:
                status = getattr(getattr(exc, "response", None), "status_code", 0)
                if status in (404, 410):
                    stale.append(sub["endpoint"])
                else:
                    logger.warning("WebPush delivery failed (%s): %s", status, exc)
            except Exception as exc:
                logger.warning("WebPush unexpected error: %s", exc)
        if stale:
            with self._lock:
                for ep in stale:
                    self._subscriptions.pop(ep, None)
                self._save_state()
        return sent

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
                        "version": 1,
                        "preferences": self._preferences,
                        "subscriptions": self._subscriptions,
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
