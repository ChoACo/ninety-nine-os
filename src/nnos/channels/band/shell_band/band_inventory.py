"""Durable product inventory and deterministic BAND rotation planning."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Iterable
from uuid import uuid4

from .band_jobs import BandJob, KST, earliest_schedule
from ._profile_bridge import app_data_root

ACTIVE = "ACTIVE"
SOLD = "SOLD"
EXPIRED = "EXPIRED"
VALID_STATUSES = {ACTIVE, SOLD, EXPIRED}


def _as_kst(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)


def _photo_fingerprint(photo: str | Path) -> str:
    path = Path(photo).expanduser()
    digest = hashlib.sha256()
    try:
        stat = path.stat()
        digest.update(str(stat.st_size).encode("ascii"))
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        normalized = str(path.resolve(strict=False)).replace("\\", "/").casefold()
        digest.update(normalized.encode("utf-8", errors="replace"))
    return digest.hexdigest()


def compute_item_uid(photos: Iterable[str | Path]) -> str:
    """Return a stable, order-independent UID derived from all photo bytes."""
    fingerprints = sorted(_photo_fingerprint(photo) for photo in photos)
    if not fingerprints:
        raise ValueError("상품 UID를 계산할 사진이 없습니다.")
    payload = "\n".join(fingerprints).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


@dataclass
class InventoryItem:
    item_uid: str
    status: str = ACTIVE
    status_reason: str = ""
    manual_override: bool = False
    first_posted_at: str | None = None
    last_posted_at: str | None = None
    exposure_count: int = 0
    post_urls: list[str] = field(default_factory=list)
    sold_at: str | None = None
    expired_at: str | None = None
    folder: str = ""
    photos: list[str] = field(default_factory=list)
    snapshot: dict = field(default_factory=dict)

    @property
    def first_posted_date(self) -> date | None:
        value = _as_kst(self.first_posted_at)
        return value.date() if value else None

    @property
    def last_posted_date(self) -> date | None:
        value = _as_kst(self.last_posted_at)
        return value.date() if value else None


@dataclass
class PlannedSlot:
    item: InventoryItem
    scheduled_at: str


@dataclass
class RotationPlan:
    assignments: dict[date, list[PlannedSlot]]
    warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(len(slots) for slots in self.assignments.values())


def _snapshot_from_job(job: BandJob) -> dict:
    return {
        name: getattr(job, name)
        for name in ("brand", "size", "category", "audience", "outerwear", "padding",
                     "luxury", "price", "content", "manual_fields", "analysis_required",
                     "account_id", "catalog_data")
    }


class BandInventoryStore:
    """JSON-backed inventory. Callers serialize cross-process writes with the UI lock."""

    def __init__(self, path: Path | str | None = None, *, expire_days: int = 14):
        self.path = Path(path) if path else app_data_root() / "band" / "band_inventory.json"
        self.expire_days = max(1, int(expire_days))
        self._lock = threading.RLock()

    def _read(self) -> dict[str, InventoryItem]:
        if not self.path.is_file():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        records = raw.get("items", {}) if isinstance(raw, dict) else raw
        if not isinstance(records, (dict, list)):
            raise ValueError("밴드 인벤토리 파일 구조가 올바르지 않습니다.")
        if isinstance(records, list):
            records = {str(row.get("item_uid", "")): row for row in records if isinstance(row, dict)}
        items = {}
        for uid, payload in records.items():
            if not isinstance(payload, dict):
                continue
            values = {key: value for key, value in payload.items()
                      if key in InventoryItem.__dataclass_fields__}
            values.setdefault("item_uid", str(uid))
            values["status"] = values.get("status") if values.get("status") in VALID_STATUSES else ACTIVE
            values["exposure_count"] = max(0, int(values.get("exposure_count", 0) or 0))
            values["post_urls"] = list(dict.fromkeys(str(v) for v in values.get("post_urls", []) if v))
            values["photos"] = list(values.get("photos") or [])
            values["snapshot"] = dict(values.get("snapshot") or {})
            items[str(uid)] = InventoryItem(**values)
        return items

    def _write(self, items: dict[str, InventoryItem]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "updated_at": datetime.now(KST).isoformat(),
            "settings": {"expire_days": self.expire_days},
            "items": {uid: asdict(item) for uid, item in sorted(items.items())},
        }
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def all_items(self) -> list[InventoryItem]:
        with self._lock:
            return sorted(self._read().values(), key=lambda item: item.item_uid)

    def get(self, item_uid: str) -> InventoryItem | None:
        with self._lock:
            return self._read().get(str(item_uid))

    def sync_from_jobs(self, jobs: Iterable[BandJob], folder: str = "") -> list[InventoryItem]:
        with self._lock:
            items = self._read()
            synced = []
            changed = False
            for job in jobs:
                uid = str(job.item_uid or "")
                current = items.get(uid) if uid else None
                old_paths = {str(Path(path).expanduser().resolve(strict=False)).casefold()
                             for path in (current.photos if current else [])}
                new_paths = {str(Path(path).expanduser().resolve(strict=False)).casefold()
                             for path in job.photos}
                if not uid or current is None or old_paths != new_paths:
                    uid = compute_item_uid(job.photos)
                job.item_uid = uid
                item = items.get(uid)
                if item is None:
                    item = InventoryItem(item_uid=uid)
                    items[uid] = item
                    changed = True
                next_folder = str(folder or item.folder)
                next_snapshot = _snapshot_from_job(job)
                if item.photos != list(job.photos) or item.folder != next_folder or item.snapshot != next_snapshot:
                    changed = True
                item.photos = list(job.photos)
                item.folder = next_folder
                item.snapshot = next_snapshot
                synced.append(item)
            if changed:
                self._write(items)
            return synced

    def sync_job(self, job: BandJob, folder: str = "") -> InventoryItem:
        return self.sync_from_jobs([job], folder)[0]

    def refresh_expirations(self, now: datetime | None = None) -> list[InventoryItem]:
        when = _as_kst(now or datetime.now(KST))
        assert when is not None
        changed = []
        with self._lock:
            items = self._read()
            for item in items.values():
                first = item.first_posted_date
                if item.status == ACTIVE and first and (when.date() - first).days >= self.expire_days:
                    item.status = EXPIRED
                    item.expired_at = when.isoformat()
                    item.status_reason = f"최초 노출 후 {self.expire_days}일 경과"
                    changed.append(item)
            if changed:
                self._write(items)
        return changed

    def record_posted(self, job: BandJob, post_url_or_key: str = "",
                      posted_at: datetime | None = None) -> InventoryItem:
        uid = job.item_uid or compute_item_uid(job.photos)
        job.item_uid = uid
        when = _as_kst(posted_at or _as_kst(job.scheduled_at) or datetime.now(KST))
        assert when is not None
        with self._lock:
            items = self._read()
            item = items.get(uid) or InventoryItem(item_uid=uid)
            if item.status != ACTIVE:
                return item
            if not item.first_posted_at:
                item.first_posted_at = when.isoformat()
            item.last_posted_at = when.isoformat()
            item.exposure_count += 1
            key = str(post_url_or_key or job.post_key or "").strip()
            if key and key not in item.post_urls:
                item.post_urls.append(key)
            item.photos = list(job.photos)
            item.snapshot = _snapshot_from_job(job)
            items[uid] = item
            self._write(items)
            return item

    def set_status(self, item_uids: Iterable[str], status: str, reason: str = "", *,
                   manual_override: bool = True, restart_expiration: bool = False) -> list[InventoryItem]:
        status = str(status).upper()
        if status not in VALID_STATUSES:
            raise ValueError(f"지원하지 않는 인벤토리 상태입니다: {status}")
        now = datetime.now(KST).isoformat()
        updated = []
        with self._lock:
            items = self._read()
            for uid in dict.fromkeys(str(value) for value in item_uids):
                item = items.get(uid)
                if item is None:
                    raise KeyError(f"인벤토리 상품을 찾을 수 없습니다: {uid}")
                item.status = status
                item.status_reason = reason or f"수동 {status} 처리"
                item.manual_override = manual_override
                if status == SOLD:
                    item.sold_at = now
                    item.expired_at = None
                elif status == EXPIRED:
                    item.expired_at = now
                    item.sold_at = None
                else:
                    item.sold_at = None
                    item.expired_at = None
                    if restart_expiration:
                        item.first_posted_at = None
                updated.append(item)
            if updated:
                self._write(items)
        return updated

    def mark_sold(self, item_uid: str, *, reason: str = "댓글 감지", post_url: str = "") -> InventoryItem:
        with self._lock:
            items = self._read()
            item = items.get(item_uid)
            if item is None:
                raise KeyError(f"인벤토리 상품을 찾을 수 없습니다: {item_uid}")
            if post_url and post_url not in item.post_urls:
                item.post_urls.append(post_url)
            item.status = SOLD
            item.status_reason = reason
            item.manual_override = False
            item.sold_at = datetime.now(KST).isoformat()
            item.expired_at = None
            self._write(items)
            return item

    def add_post_url(self, item_uid: str, post_url: str) -> InventoryItem:
        value = str(post_url or "").strip()
        if not value:
            raise ValueError("게시글 URL/키가 비어 있습니다.")
        with self._lock:
            items = self._read()
            item = items.get(item_uid)
            if item is None:
                raise KeyError(f"인벤토리 상품을 찾을 수 없습니다: {item_uid}")
            if value not in item.post_urls:
                item.post_urls.append(value)
                self._write(items)
            return item


def next_weekdays(start: date, count: int) -> list[date]:
    result = []
    cursor = start
    while len(result) < count:
        if cursor.weekday() < 5:
            result.append(cursor)
        cursor += timedelta(days=1)
    return result


def select_rotation_batch(
    items: Iterable[InventoryItem], *, start_dt: datetime | None = None,
    days_count: int = 5, daily_target: int = 10, cooldown_days: int = 2,
    expire_days: int = 14, slot_interval_minutes: int = 0,
    weekdays_only: bool = True, existing_pending_jobs: Iterable[BandJob] = (),
    store: BandInventoryStore | None = None,
) -> RotationPlan:
    """Greedily assign the least-exposed eligible items to deterministic slots."""
    start = _as_kst(start_dt or earliest_schedule())
    assert start is not None
    if days_count < 1 or daily_target < 1:
        raise ValueError("배정 일수와 일일 목표 수량은 1 이상이어야 합니다.")
    if cooldown_days < 2:
        raise ValueError("연속 날짜 중복 방지를 위해 쿨다운은 최소 2일이어야 합니다.")
    if slot_interval_minutes not in (0, 10):
        raise ValueError("같은 날 시간 간격은 0분 또는 10분만 지원합니다.")
    if start.minute % 10 or start.second or start.microsecond:
        raise ValueError("첫 예약 시각은 초 없이 10분 단위여야 합니다.")
    expired_uids = {item.item_uid for item in store.refresh_expirations()} if store else set()
    catalog = {item.item_uid: item for item in items
               if item.status == ACTIVE and item.item_uid not in expired_uids}
    sim_exposure = {uid: max(0, item.exposure_count) for uid, item in catalog.items()}
    sim_first = {uid: item.first_posted_date for uid, item in catalog.items()}
    sim_last_date = {uid: item.last_posted_date for uid, item in catalog.items()}
    sim_last_ts = {}
    for uid, item in catalog.items():
        posted = _as_kst(item.last_posted_at)
        sim_last_ts[uid] = posted.timestamp() if posted else -1.0
    reserved: dict[str, list[date]] = {uid: [] for uid in catalog}
    queued_events: dict[date, list[str]] = {}
    for job in existing_pending_jobs:
        uid = job.item_uid
        if uid not in catalog:
            continue
        try:
            queued_date = _as_kst(job.scheduled_at).date()
        except (ValueError, TypeError, AttributeError):
            continue
        reserved[uid].append(queued_date)
        queued_events.setdefault(queued_date, []).append(uid)

    target_dates = (next_weekdays(start.date(), days_count) if weekdays_only else
                    [start.date() + timedelta(days=offset) for offset in range(days_count)])
    applied_queue_dates: set[date] = set()
    if target_dates:
        for queued_day in sorted(day for day in queued_events if day < target_dates[0]):
            for uid in queued_events[queued_day]:
                sim_exposure[uid] += 1
                sim_first[uid] = sim_first[uid] or queued_day
                sim_last_date[uid] = max(sim_last_date[uid] or queued_day, queued_day)
                sim_last_ts[uid] = max(sim_last_ts[uid], datetime.combine(queued_day, start.time(), KST).timestamp())
            applied_queue_dates.add(queued_day)
    assignments = {day: [] for day in target_dates}
    warnings = []
    for day in target_dates:
        # Pending queue entries contribute to fairness and first/last dates,
        # but never mutate the persisted exposure count before a real submit.
        for queued_day in sorted(value for value in queued_events
                                 if value <= day and value not in applied_queue_dates):
            for uid in queued_events[queued_day]:
                sim_exposure[uid] += 1
                sim_first[uid] = sim_first[uid] or queued_day
                sim_last_date[uid] = max(sim_last_date[uid] or queued_day, queued_day)
                sim_last_ts[uid] = max(sim_last_ts[uid], datetime.combine(queued_day, start.time(), KST).timestamp())
            applied_queue_dates.add(queued_day)
        used_today = set(queued_events.get(day, []))
        eligible = []
        for uid, item in catalog.items():
            if (item.status != ACTIVE or item.snapshot.get("analysis_required", False)
                    or not 3 <= len(item.photos) <= 10
                    or not str(item.snapshot.get("content", "")).strip()):
                continue
            first = sim_first[uid]
            if first and (day - first).days >= expire_days:
                continue
            if any(abs((day - reserved_day).days) < cooldown_days for reserved_day in reserved[uid]):
                continue
            last = sim_last_date[uid]
            if last and (day - last).days < cooldown_days:
                continue
            eligible.append(item)

        def priority(item: InventoryItem):
            uid = item.item_uid
            first = sim_first[uid]
            remaining = expire_days - (day - first).days if first else 999
            return (sim_exposure[uid], sim_last_ts[uid], remaining, uid)

        chosen = sorted(eligible, key=priority)[:daily_target]
        if len(chosen) < daily_target:
            warnings.append(
                f"{day.isoformat()}: 가용 상품 부족 {len(chosen)}/{daily_target}벌 · 쿨다운 {cooldown_days}일 유지"
            )
        for index, item in enumerate(chosen):
            scheduled = datetime.combine(day, start.time(), KST) + timedelta(minutes=index * slot_interval_minutes)
            if scheduled.date() != day:
                warnings.append(f"{day.isoformat()}: 예약 가능 시간 초과로 나머지 슬롯을 생략했습니다.")
                break
            assignments[day].append(PlannedSlot(item, scheduled.isoformat()))
            uid = item.item_uid
            sim_exposure[uid] += 1
            sim_first[uid] = sim_first[uid] or day
            sim_last_date[uid] = day
            sim_last_ts[uid] = scheduled.timestamp()
            reserved[uid].append(day)
    return RotationPlan(assignments, warnings)


def build_jobs_from_plan(plan: RotationPlan) -> list[BandJob]:
    """Convert a plan to ordinary, still-unsubmitted BandJobs."""
    jobs = []
    for day in sorted(plan.assignments):
        for slot in plan.assignments[day]:
            item, snapshot = slot.item, slot.item.snapshot
            job = BandJob(
                photos=list(item.photos), content=str(snapshot.get("content", "")),
                scheduled_at=slot.scheduled_at, item_uid=item.item_uid,
                brand=str(snapshot.get("brand", "")), size=str(snapshot.get("size", "")),
                category=str(snapshot.get("category", "")), audience=str(snapshot.get("audience", "")),
                outerwear=bool(snapshot.get("outerwear", False)), padding=bool(snapshot.get("padding", False)),
                luxury=bool(snapshot.get("luxury", False)), price=int(snapshot.get("price", 0) or 0),
                account_id=str(snapshot.get("account_id", "")),
                analysis_required=bool(snapshot.get("analysis_required", False)),
                manual_fields=list(snapshot.get("manual_fields", [])),
                catalog_data=dict(snapshot.get("catalog_data", {})),
            )
            jobs.append(job)
    return jobs


__all__ = [
    "ACTIVE", "SOLD", "EXPIRED", "VALID_STATUSES", "InventoryItem", "PlannedSlot",
    "RotationPlan", "BandInventoryStore", "compute_item_uid", "next_weekdays",
    "select_rotation_batch", "build_jobs_from_plan",
]
