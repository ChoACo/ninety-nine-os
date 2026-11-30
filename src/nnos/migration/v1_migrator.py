"""Read-only importer for the v1 JSON Band inventory into the v2 SSOT ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from nnos.domain.entities import generate_id, kst_now_iso
from nnos.ledger.connection import LedgerDatabase

_STATUSES = {"ACTIVE", "SOLD", "EXPIRED"}
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


@dataclass(frozen=True, slots=True)
class MigrationReport:
    source_files: tuple[Path, ...]
    discovered: int
    imported: int
    skipped_existing: int
    media_imported: int
    dry_run: bool


def _find_inventory_files(source: Path) -> tuple[Path, ...]:
    if source.is_file():
        if source.name.casefold() != "band_inventory.json":
            raise ValueError("The source file must be named band_inventory.json")
        return (source,)
    if not source.is_dir():
        raise FileNotFoundError(f"v1 source does not exist: {source}")
    return tuple(sorted(source.rglob("band_inventory.json")))


def _load_items(files: tuple[Path, ...]) -> list[tuple[str, dict[str, Any]]]:
    rows: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for file in files:
        # Open only for reading: neither source content nor metadata is ever rewritten.
        raw = json.loads(file.read_text(encoding="utf-8"))
        records = raw.get("items", {}) if isinstance(raw, dict) else raw
        if isinstance(records, list):
            source_rows = [
                (str(item.get("item_uid", "")), item)
                for item in records
                if isinstance(item, dict)
            ]
        elif isinstance(records, dict):
            source_rows = [
                (str(uid), payload)
                for uid, payload in records.items()
                if isinstance(payload, dict)
            ]
        else:
            raise ValueError(f"Invalid inventory structure in {file}")
        for key, payload in source_rows:
            uid = str(payload.get("item_uid") or key).strip()
            if not uid:
                raise ValueError(f"Inventory item has no item_uid in {file}")
            if uid in seen:
                continue
            seen.add(uid)
            rows.append((uid, payload))
    return rows


def _expiration_days(files: tuple[Path, ...]) -> int:
    for file in files:
        raw = json.loads(file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            settings = raw.get("settings")
            if isinstance(settings, dict):
                try:
                    return max(1, int(settings.get("expire_days", 14)))
                except (TypeError, ValueError):
                    pass
    return 14


def _active_expiry(first_posted_at: str | None, expire_days: int) -> str | None:
    if first_posted_at is None:
        return None
    try:
        posted = datetime.fromisoformat(first_posted_at)
    except ValueError:
        return None
    return (posted + timedelta(days=expire_days)).isoformat()


def _nonnegative_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        result = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return max(0, result)


def _safe_sku_id(item_uid: str) -> str:
    return "v1_" + hashlib.sha256(item_uid.encode("utf-8")).hexdigest()[:32]


def _photo_digest(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        digest.update(str(path.resolve(strict=False)).replace("\\", "/").encode("utf-8"))
    return digest.hexdigest()


def _photo_paths(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(path) for path in value]


def migrate_v1_inventory(
    source: str | Path,
    db: LedgerDatabase,
    *,
    dry_run: bool = False,
) -> MigrationReport:
    """Import inventory JSON exactly once per legacy ``item_uid`` / ``content_uid``."""
    source_path = Path(source).expanduser().resolve(strict=False)
    files = _find_inventory_files(source_path)
    items = _load_items(files)
    expire_days = _expiration_days(files)
    imported = skipped = media_imported = 0

    for item_uid, item in items:
        raw_status = str(item.get("status") or "ACTIVE").upper()
        status = raw_status if raw_status in _STATUSES else "ACTIVE"
        exposure = _nonnegative_int(item.get("exposure_count"))
        first_posted = item.get("first_posted_at")
        last_posted = item.get("last_posted_at")
        first_posted_at = str(first_posted) if first_posted else None
        last_posted_at = str(last_posted) if last_posted else None
        photos = _photo_paths(item.get("photos"))
        snapshot = item.get("snapshot")
        snapshot_data = snapshot if isinstance(snapshot, dict) else {}
        state = {"ACTIVE": "ROTATING", "SOLD": "SOLD", "EXPIRED": "LIQUIDATED"}[status]
        rotation_status = {
            "ACTIVE": "ELIGIBLE",
            "SOLD": "SOLD",
            "EXPIRED": "EXPIRED_14D",
        }[status]
        sold_price = _nonnegative_int(
            item.get("final_sold_price", snapshot_data.get("final_sold_price"))
        )
        sku_id = _safe_sku_id(item_uid)
        safe_uid = re.sub(r"[^A-Za-z0-9._-]", "_", item_uid)[:48] or "item"
        suffix = hashlib.sha256(item_uid.encode("utf-8")).hexdigest()[:12]
        sku_code = f"V1-{safe_uid}-{suffix}"
        now = kst_now_iso()

        with db.read_connection() as conn:
            exists = conn.execute(
                "SELECT 1 FROM skus WHERE content_uid = ?;", (item_uid,)
            ).fetchone()
        if exists is not None:
            skipped += 1
            continue
        if dry_run:
            imported += 1
            media_imported += len(photos)
            continue

        correlation_id = f"v1-migration:{hashlib.sha256(item_uid.encode()).hexdigest()}"
        payload = {
            "item_uid": item_uid,
            "legacy_status": raw_status,
            "exposure_count": exposure,
            "first_posted_at": first_posted_at,
            "last_posted_at": last_posted_at,
            "post_urls": item.get("post_urls", []),
            "photos": photos,
            "folder": item.get("folder", ""),
            "status_reason": item.get("status_reason", ""),
            "manual_override": bool(item.get("manual_override", False)),
            "sold_at": item.get("sold_at"),
            "expired_at": item.get("expired_at"),
            "snapshot": snapshot_data,
            "source_fields": item,
        }
        post_urls = item.get("post_urls", [])
        if not isinstance(post_urls, list):
            post_urls = []
        post_urls = [str(url) for url in post_urls]
        final_sold_price = sold_price if status == "SOLD" else None
        sold_at = str(item.get("sold_at") or last_posted_at or now) if status == "SOLD" else None
        liquidated_at = (
            str(item.get("expired_at") or last_posted_at or now)
            if status == "EXPIRED"
            else None
        )
        expiry_at = (
            str(item.get("expired_at") or now)
            if status == "EXPIRED"
            else _active_expiry(first_posted_at, expire_days)
            if status == "ACTIVE"
            else None
        )
        sourcing_cost = _nonnegative_int(
            snapshot_data.get("sourcing_cost_krw", snapshot_data.get("cost"))
        )
        list_price = _nonnegative_int(snapshot_data.get("price"))

        with db.write_transaction() as conn:
            # Recheck inside BEGIN IMMEDIATE to protect concurrent migration invocations.
            existing = conn.execute(
                "SELECT 1 FROM skus WHERE content_uid = ?;", (item_uid,)
            ).fetchone()
            if existing is not None:
                skipped += 1
                continue
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, state, lock_version, title,
                    brand, size, category, sourcing_cost_krw, base_list_price_krw,
                    band_list_price_krw, final_sold_price, sold_channel, sold_account_id,
                    sold_at, liquidated_at, sourced_at, first_listed_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sku_id,
                    sku_code,
                    item_uid,
                    state,
                    str(snapshot_data.get("title") or ""),
                    str(snapshot_data.get("brand") or ""),
                    str(snapshot_data.get("size") or "Free"),
                    str(snapshot_data.get("category") or "기타"),
                    sourcing_cost,
                    list_price,
                    list_price,
                    final_sold_price,
                    "band" if status == "SOLD" else None,
                    str(snapshot_data.get("account_id") or "default")
                    if status == "SOLD"
                    else None,
                    sold_at,
                    liquidated_at,
                    str(item.get("created_at") or now),
                    first_posted_at,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO band_rotation_state (
                    sku_id, rotation_status, exposure_count, first_posted_at,
                    last_posted_at, expires_at_kst, winning_post_url,
                    legacy_status, post_urls_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sku_id,
                    rotation_status,
                    exposure,
                    first_posted_at,
                    last_posted_at,
                    expiry_at,
                    post_urls[-1] if post_urls else None,
                    raw_status,
                    json.dumps(post_urls, ensure_ascii=False),
                    now,
                ),
            )
            for index, photo in enumerate(photos):
                photo_path = Path(photo).expanduser()
                conn.execute(
                    """
                    INSERT INTO sku_media (
                        media_id, sku_id, sort_order, shot_type, media_role,
                        original_path, original_sha256, is_primary, storage_tier, created_at
                    ) VALUES (?, ?, ?, ?, 'ORIGINAL', ?, ?, ?, 'HOT_SSD', ?);
                    """,
                    (
                        generate_id("media"),
                        sku_id,
                        index,
                        "FRONT" if index == 0 else "ETC",
                        photo,
                        _photo_digest(photo_path),
                        int(index == 0),
                        now,
                    ),
                )
            conn.execute(
                """
                INSERT INTO sku_events (
                    event_id, sku_id, from_state, to_state, event_type, actor,
                    correlation_id, payload_json, created_at
                ) VALUES (?, ?, NULL, ?, 'V1_INVENTORY_IMPORTED', 'v1_migrator', ?, ?, ?);
                """,
                (
                    generate_id("evt"),
                    sku_id,
                    state,
                    correlation_id,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
        imported += 1
        media_imported += len(photos)

    return MigrationReport(
        source_files=files,
        discovered=len(items),
        imported=imported,
        skipped_existing=skipped,
        media_imported=media_imported,
        dry_run=dry_run,
    )


def _format_report(report: MigrationReport) -> str:
    mode = "DRY RUN" if report.dry_run else "IMPORT"
    return (
        f"v1 inventory migration [{mode}]\n"
        f"  source files: {len(report.source_files)}\n"
        f"  records discovered: {report.discovered}\n"
        f"  records imported: {report.imported}\n"
        f"  existing records skipped: {report.skipped_existing}\n"
        f"  media rows imported: {report.media_imported}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nnos.migration.v1_migrator")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--database", type=Path, help="Optional destination SQLite path")
    args = parser.parse_args(argv)
    if args.database is None:
        from nnos.config.paths import StorageConfig

        storage = StorageConfig.load()
        storage.ensure_directories()
        db_path = storage.ledger_db_path
    else:
        db_path = args.database
    with LedgerDatabase(db_path) as db:
        report = migrate_v1_inventory(args.source, db, dry_run=args.dry_run)
    print(_format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
