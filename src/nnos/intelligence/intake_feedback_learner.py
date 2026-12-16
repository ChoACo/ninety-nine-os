"""Grouping boundary & product recognition user-correction learning loops (PR-198).

Ported from ninety-nine-seller-mvp's ``BoundaryLearningService`` and
``ProductRecognitionLearningService`` so manual split/merge cuts in the intake
timeline and brand/category/size edits continuously improve future runs.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".learn_", suffix=".tmp", dir=str(path.parent))
    try:
        os.write(fd, encoded)
        os.close(fd)
        os.replace(tmp_name, path)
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


@dataclass(frozen=True)
class BoundaryThresholds:
    time_gap_sec: float = 45.0
    similarity_threshold: float = 0.68
    split_samples: int = 0
    merge_samples: int = 0


class GroupingBoundaryLearner:
    """Calibrates photo-grouping split/merge thresholds from user timeline cuts."""

    def __init__(
        self,
        profile_path: Path,
        *,
        default_time_gap_sec: float = 45.0,
        default_similarity: float = 0.68,
        max_history: int = 400,
    ) -> None:
        self.profile_path = Path(profile_path)
        self.default_time_gap_sec = float(default_time_gap_sec)
        self.default_similarity = float(default_similarity)
        self.max_history = max(20, int(max_history))
        self._lock = threading.Lock()

    def _load_raw(self) -> dict[str, Any]:
        if not self.profile_path.is_file():
            return {"events": []}
        try:
            data = json.loads(self.profile_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("events"), list):
                return data
        except (OSError, ValueError):
            pass
        return {"events": []}

    def record_feedback(
        self,
        *,
        is_cut: bool,
        time_gap_sec: float,
        visual_similarity: float,
    ) -> BoundaryThresholds:
        """Record a user split (is_cut=True) or merge (is_cut=False) decision."""
        event = {
            "action": "cut" if is_cut else "merge",
            "time_gap_sec": max(0.0, float(time_gap_sec)),
            "visual_similarity": max(0.0, min(1.0, float(visual_similarity))),
            "ts": time.time(),
        }
        with self._lock:
            data = self._load_raw()
            events = list(data.get("events") or ())
            events.append(event)
            if len(events) > self.max_history:
                events = events[-self.max_history :]
            data["events"] = events
            thresholds = self._compute_thresholds(events)
            data["thresholds"] = {
                "time_gap_sec": thresholds.time_gap_sec,
                "similarity_threshold": thresholds.similarity_threshold,
                "split_samples": thresholds.split_samples,
                "merge_samples": thresholds.merge_samples,
            }
            try:
                _atomic_write_json(self.profile_path, data)
            except OSError as exc:
                logger.debug("GroupingBoundaryLearner save skipped: %s", exc)
            return thresholds

    def _compute_thresholds(self, events: list[dict[str, Any]]) -> BoundaryThresholds:
        cuts = [e for e in events if e.get("action") == "cut"]
        merges = [e for e in events if e.get("action") == "merge"]

        gap = self.default_time_gap_sec
        sim = self.default_similarity

        if cuts and merges:
            avg_cut_gap = sum(float(e.get("time_gap_sec") or 0.0) for e in cuts) / len(cuts)
            avg_merge_gap = sum(float(e.get("time_gap_sec") or 0.0) for e in merges) / len(merges)
            gap = (avg_cut_gap + avg_merge_gap) / 2.0

            avg_cut_sim = sum(float(e.get("visual_similarity") or 0.0) for e in cuts) / len(cuts)
            avg_merge_sim = (
                sum(float(e.get("visual_similarity") or 0.0) for e in merges) / len(merges)
            )
            sim = (avg_cut_sim + avg_merge_sim) / 2.0
        elif cuts:
            avg_cut_gap = sum(float(e.get("time_gap_sec") or 0.0) for e in cuts) / len(cuts)
            avg_cut_sim = sum(float(e.get("visual_similarity") or 0.0) for e in cuts) / len(cuts)
            gap = 0.7 * self.default_time_gap_sec + 0.3 * avg_cut_gap
            sim = 0.7 * self.default_similarity + 0.3 * avg_cut_sim
        elif merges:
            avg_merge_gap = sum(float(e.get("time_gap_sec") or 0.0) for e in merges) / len(merges)
            avg_merge_sim = (
                sum(float(e.get("visual_similarity") or 0.0) for e in merges) / len(merges)
            )
            gap = 0.7 * self.default_time_gap_sec + 0.3 * (avg_merge_gap * 1.25)
            sim = 0.7 * self.default_similarity + 0.3 * (avg_merge_sim * 0.9)

        return BoundaryThresholds(
            time_gap_sec=round(max(10.0, min(180.0, gap)), 2),
            similarity_threshold=round(max(0.35, min(0.92, sim)), 3),
            split_samples=len(cuts),
            merge_samples=len(merges),
        )

    def recommend_thresholds(self) -> BoundaryThresholds:
        with self._lock:
            data = self._load_raw()
            return self._compute_thresholds(list(data.get("events") or ()))

    def classify_boundary(self, *, time_gap_sec: float, visual_similarity: float) -> str:
        th = self.recommend_thresholds()
        if time_gap_sec >= th.time_gap_sec and visual_similarity <= th.similarity_threshold:
            return "CUT"
        if time_gap_sec < th.time_gap_sec * 0.6 and visual_similarity >= th.similarity_threshold:
            return "KEEP"
        return "REVIEW"


class RecognitionFeedbackLearner:
    """Learns canonical brand/category/size corrections from repeated user edits."""

    _SUPPORTED_FIELDS = frozenset({"brand", "category", "size", "gender_target"})

    def __init__(
        self,
        profile_path: Path,
        *,
        min_hits_to_promote: int = 2,
    ) -> None:
        self.profile_path = Path(profile_path)
        self.min_hits_to_promote = max(1, int(min_hits_to_promote))
        self._lock = threading.Lock()

    @staticmethod
    def _norm(value: str) -> str:
        return " ".join(str(value or "").strip().lower().split())

    def _load_raw(self) -> dict[str, Any]:
        if not self.profile_path.is_file():
            return {"rules": {}}
        try:
            data = json.loads(self.profile_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("rules"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"rules": {}}

    def record_correction(
        self,
        field_name: str,
        ai_value: str,
        user_value: str,
        *,
        context_brand: str = "",
    ) -> dict[str, Any] | None:
        field = str(field_name or "").strip().lower()
        if field not in self._SUPPORTED_FIELDS:
            return None
        ai_norm = self._norm(ai_value)
        user_clean = " ".join(str(user_value or "").strip().split())
        if not ai_norm or not user_clean or ai_norm == self._norm(user_clean):
            return None
        ctx_norm = self._norm(context_brand)
        rule_key = f"{field}|{ai_norm}|{ctx_norm}"

        with self._lock:
            data = self._load_raw()
            rules: dict[str, dict[str, Any]] = dict(data.get("rules") or {})
            entry = dict(rules.get(rule_key) or {})
            if entry.get("user_value") == user_clean:
                hits = int(entry.get("hits") or 0) + 1
            else:
                hits = 1
            updated = {
                "field": field,
                "ai_value_norm": ai_norm,
                "user_value": user_clean,
                "context_brand": ctx_norm,
                "hits": hits,
                "promoted": hits >= self.min_hits_to_promote,
                "updated_at": time.time(),
            }
            rules[rule_key] = updated
            data["rules"] = rules
            try:
                _atomic_write_json(self.profile_path, data)
            except OSError as exc:
                logger.debug("RecognitionFeedbackLearner save skipped: %s", exc)
            return updated

    def apply_learned_corrections(
        self,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], list[str]]:
        """Apply promoted user-confirmed correction rules to an AI analysis payload."""
        out = dict(payload)
        applied: list[str] = []
        with self._lock:
            rules = dict(self._load_raw().get("rules") or {})

        ctx_brand = self._norm(str(out.get("brand") or ""))
        for field in ("brand", "category", "size", "gender_target"):
            raw_val = str(out.get(field) or "").strip()
            if not raw_val:
                continue
            ai_norm = self._norm(raw_val)
            # Context-specific rule first, then global rule
            matched = rules.get(f"{field}|{ai_norm}|{ctx_brand}") or rules.get(
                f"{field}|{ai_norm}|"
            )
            if not isinstance(matched, dict) or not matched.get("promoted"):
                continue
            new_val = str(matched.get("user_value") or "").strip()
            if new_val and new_val != raw_val:
                out[field] = new_val
                applied.append(f"{field}: {raw_val} -> {new_val}")
                if field == "brand":
                    ctx_brand = self._norm(new_val)
        return out, applied


__all__ = [
    "BoundaryThresholds",
    "GroupingBoundaryLearner",
    "RecognitionFeedbackLearner",
]
