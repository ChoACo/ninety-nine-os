"""Bunjang daily free UP (5/day) + user-managed paid UP credit scheduler (Q37/Q86)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))
DEFAULT_FREE_DAILY_LIMIT = 5


@dataclass(frozen=True, slots=True)
class UpCandidate:
    """Candidate Bunjang listing scored for UP priority."""

    sku_id: str
    title: str
    price_krw: int
    margin_krw: int
    age_days: int
    recent_72h_interest: int = 0
    recently_marked_down: bool = False


@dataclass(frozen=True, slots=True)
class UpExecutionPlan:
    """Planned free vs paid UP selections respecting daily limits and user credits."""

    free_sku_ids: tuple[str, ...]
    paid_sku_ids: tuple[str, ...]
    requires_l2_approval_for_paid: bool
    free_remaining_after: int
    paid_remaining_after: int


def score_up_candidate(c: UpCandidate) -> float:
    """Rank Bunjang UP priority:
    1) Rising 72h interest on high-margin items
    2) 5~10 day items right after markdown
    3) Freshly listed items (<= 3 days)
    """
    score = 0.0
    if c.recent_72h_interest > 0:
        score += 100.0 + min(50.0, c.recent_72h_interest * 5.0) + min(40.0, c.margin_krw / 1000.0)
    if c.recently_marked_down and 5 <= c.age_days <= 15:
        score += 80.0
    if c.age_days <= 3:
        score += 50.0
    score += min(20.0, max(0.0, c.margin_krw / 2000.0))
    return round(score, 2)


class BunjangUpCreditStore:
    """Atomic JSON-backed store for daily free UP usage and user-entered paid UP credits."""

    def __init__(self, state_path: Path) -> None:
        self._path = Path(state_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    @staticmethod
    def _today_kst(now: datetime | None = None) -> str:
        return (now or datetime.now(KST)).astimezone(KST).date().isoformat()

    def _load(self, now: datetime | None = None) -> dict[str, Any]:
        today = self._today_kst(now)
        default: dict[str, Any] = {
            "date_kst": today,
            "free_daily_limit": DEFAULT_FREE_DAILY_LIMIT,
            "free_used_today": 0,
            "paid_credits_remaining": 0,
            "auto_use_paid_enabled": False,
            "auto_paid_daily_cap": 0,
            "paid_used_today": 0,
        }
        if self._path.is_file():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    default.update(raw)
            except (OSError, ValueError):
                pass
        if str(default.get("date_kst") or "") != today:
            default["date_kst"] = today
            default["free_used_today"] = 0
            default["paid_used_today"] = 0
        return default

    def _save(self, state: dict[str, Any]) -> None:
        encoded = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".up_", suffix=".tmp", dir=str(self._path.parent))
        try:
            os.write(fd, encoded)
            os.close(fd)
            os.replace(tmp, self._path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get_state(self, *, now: datetime | None = None) -> dict[str, Any]:
        with self._lock:
            st = self._load(now)
            st["free_remaining_today"] = max(
                0, int(st["free_daily_limit"]) - int(st["free_used_today"])
            )
            return st

    def set_paid_credits(
        self,
        *,
        paid_credits_remaining: int,
        auto_use_paid_enabled: bool | None = None,
        auto_paid_daily_cap: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Set remaining paid UP credits entered by the owner."""
        with self._lock:
            st = self._load(now)
            st["paid_credits_remaining"] = max(0, int(paid_credits_remaining))
            if auto_use_paid_enabled is not None:
                st["auto_use_paid_enabled"] = bool(auto_use_paid_enabled)
            if auto_paid_daily_cap is not None:
                st["auto_paid_daily_cap"] = max(0, min(50, int(auto_paid_daily_cap)))
            self._save(st)
            st["free_remaining_today"] = max(
                0, int(st["free_daily_limit"]) - int(st["free_used_today"])
            )
            return st

    def record_consumption(
        self,
        *,
        free_used: int = 0,
        paid_used: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            st = self._load(now)
            st["free_used_today"] = min(
                int(st["free_daily_limit"]),
                int(st["free_used_today"]) + max(0, int(free_used)),
            )
            actual_paid = min(int(st["paid_credits_remaining"]), max(0, int(paid_used)))
            st["paid_credits_remaining"] = max(0, int(st["paid_credits_remaining"]) - actual_paid)
            st["paid_used_today"] = int(st["paid_used_today"]) + actual_paid
            self._save(st)
            st["free_remaining_today"] = max(
                0, int(st["free_daily_limit"]) - int(st["free_used_today"])
            )
            return st

    def plan_up_batch(
        self,
        candidates: list[UpCandidate],
        *,
        now: datetime | None = None,
    ) -> UpExecutionPlan:
        """Select top candidates for free UP (L1 auto) and optional paid UP (L2 or capped L1)."""
        st = self.get_state(now=now)
        ranked = sorted(candidates, key=score_up_candidate, reverse=True)
        free_rem = int(st["free_remaining_today"])
        free_selected = tuple(c.sku_id for c in ranked[:free_rem])
        rest = ranked[len(free_selected) :]

        paid_rem = int(st["paid_credits_remaining"])
        auto_paid = bool(st["auto_use_paid_enabled"])
        paid_cap_left = max(0, int(st["auto_paid_daily_cap"]) - int(st["paid_used_today"]))
        if auto_paid and paid_rem > 0 and paid_cap_left > 0:
            take_paid = min(paid_rem, paid_cap_left, len(rest))
            paid_selected = tuple(c.sku_id for c in rest[:take_paid])
            requires_l2 = False
        elif paid_rem > 0 and rest:
            # Suggest up to 5 paid candidates for L2 one-click approval
            paid_selected = tuple(c.sku_id for c in rest[: min(5, paid_rem)])
            requires_l2 = True
        else:
            paid_selected = ()
            requires_l2 = False

        return UpExecutionPlan(
            free_sku_ids=free_selected,
            paid_sku_ids=paid_selected,
            requires_l2_approval_for_paid=requires_l2,
            free_remaining_after=max(0, free_rem - len(free_selected)),
            paid_remaining_after=max(0, paid_rem - (0 if requires_l2 else len(paid_selected))),
        )
