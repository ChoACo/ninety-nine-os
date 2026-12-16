"""Bunjang duplicate-batch & daily safety-limit registration guard (PR-196).

Ported from ninety-nine-seller-mvp's ``BunjangRegistrationGuard`` to protect
ProShop accounts against accidental double-submission, overlapping publish runs,
and daily rate-limit bursts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_KST = timezone(timedelta(hours=9))


class BunjangRegistrationGuardError(RuntimeError):
    """Raised when a Bunjang registration run violates a safety policy."""

    def __init__(self, message: str, *, code: str = "guard_rejected") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class BunjangRegistrationPolicy:
    max_items_per_run: int = 50
    max_items_per_day: int = 200
    duplicate_window_hours: float = 24.0
    ledger_retention_days: int = 14


@dataclass(frozen=True)
class BunjangRegistrationPermit:
    batch_fingerprint: str
    product_count: int
    date_key: str
    mode: str


class BunjangRegistrationGuard:
    """Enforces single-run lock, SHA-256 duplicate batch detection, and daily cap."""

    def __init__(
        self,
        ledger_path: Path,
        *,
        policy: BunjangRegistrationPolicy | None = None,
        clock: Any | None = None,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        if policy is None:
            env_cap = os.environ.get("NNOS_BUNJANG_MAX_ITEMS_PER_DAY", "").strip()
            daily_cap = int(env_cap) if env_cap.isdigit() and int(env_cap) > 0 else 200
            policy = BunjangRegistrationPolicy(max_items_per_day=daily_cap)
        self.policy = policy
        self._clock = clock or (lambda: datetime.now(_KST))
        self._lock = threading.Lock()
        self._busy = False

    @staticmethod
    def compute_fingerprint(items: list[tuple[str, str, int]], *, mode: str = "batch") -> str:
        normalized = sorted(
            (str(sku_id).strip(), str(title).strip(), int(price_krw or 0))
            for sku_id, title, price_krw in items
        )
        canonical = json.dumps(
            {"mode": str(mode or "batch"), "items": normalized},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _read_entries(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        entries = raw.get("entries") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            return []
        return [dict(e) for e in entries if isinstance(e, dict)]

    def _write_entries(self, entries: list[dict[str, Any]]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        cutoff_ts = time.time() - (self.policy.ledger_retention_days * 86400.0)
        pruned = [e for e in entries if float(e.get("ts") or 0.0) >= cutoff_ts]
        encoded = json.dumps({"entries": pruned}, ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=".bjguard_", suffix=".tmp", dir=str(self.ledger_path.parent)
        )
        try:
            os.write(fd, encoded)
            os.close(fd)
            os.replace(tmp_name, self.ledger_path)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def prepare(
        self,
        items: list[tuple[str, str, int]],
        *,
        mode: str = "batch",
        submit: bool = True,
    ) -> BunjangRegistrationPermit:
        if not items:
            raise BunjangRegistrationGuardError(
                "등록할 번개장터 상품이 없습니다.", code="empty_batch"
            )
        count = len(items)
        if count > self.policy.max_items_per_run:
            raise BunjangRegistrationGuardError(
                f"한 번에 {self.policy.max_items_per_run}개 이하만 등록할 수 있습니다. "
                f"(요청: {count}개)",
                code="run_limit",
            )
        now_dt = self._clock()
        today = now_dt.strftime("%Y-%m-%d")
        fingerprint = self.compute_fingerprint(items, mode=mode)
        if not submit:
            return BunjangRegistrationPermit(
                batch_fingerprint=fingerprint,
                product_count=count,
                date_key=today,
                mode=mode,
            )

        with self._lock:
            if self._busy:
                raise BunjangRegistrationGuardError(
                    "다른 번개장터 등록 작업이 이미 진행 중입니다.", code="busy"
                )
            self._busy = True

        try:
            entries = self._read_entries()
            dup_cutoff = time.time() - (self.policy.duplicate_window_hours * 3600.0)
            for entry in entries:
                if (
                    entry.get("fingerprint") == fingerprint
                    and float(entry.get("ts") or 0.0) >= dup_cutoff
                ):
                    raise BunjangRegistrationGuardError(
                        "동일한 상품 묶음이 최근 24시간 내에 이미 등록 완료되었습니다. "
                        "중복 등록을 방지하기 위해 중단했습니다.",
                        code="duplicate_batch",
                    )

            registered_today = sum(
                int(e.get("product_count") or 0)
                for e in entries
                if str(e.get("date") or "") == today
            )
            if registered_today + count > self.policy.max_items_per_day:
                raise BunjangRegistrationGuardError(
                    f"일일 번개장터 안전 등록 한도({self.policy.max_items_per_day}개)를 "
                    f"초과하여 중단했습니다. (금일 누적 {registered_today}개 + 요청 {count}개)",
                    code="daily_limit",
                )
            return BunjangRegistrationPermit(
                batch_fingerprint=fingerprint,
                product_count=count,
                date_key=today,
                mode=mode,
            )
        except Exception:
            self.release()
            raise

    def record_commit(self, permit: BunjangRegistrationPermit, committed_count: int) -> None:
        if committed_count <= 0:
            return
        with self._lock:
            entries = self._read_entries()
            entries.append(
                {
                    "fingerprint": permit.batch_fingerprint,
                    "product_count": int(committed_count),
                    "date": permit.date_key,
                    "mode": permit.mode,
                    "ts": time.time(),
                }
            )
            try:
                self._write_entries(entries)
            except OSError as exc:
                logger.warning("Failed to persist Bunjang registration guard ledger: %s", exc)

    def release(self) -> None:
        with self._lock:
            self._busy = False


__all__ = [
    "BunjangRegistrationGuard",
    "BunjangRegistrationGuardError",
    "BunjangRegistrationPermit",
    "BunjangRegistrationPolicy",
]
