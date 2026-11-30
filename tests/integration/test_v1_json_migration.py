from __future__ import annotations

import hashlib
import json
from pathlib import Path

from nnos.ledger.connection import LedgerDatabase
from nnos.migration.v1_migrator import migrate_v1_inventory


def test_import_preserves_all_v1_rotation_fields_and_is_idempotent(tmp_path: Path) -> None:
    inventory = tmp_path / "legacy" / "band_inventory.json"
    inventory.parent.mkdir()
    expected: dict[str, dict[str, object]] = {}
    statuses = ("ACTIVE", "SOLD", "EXPIRED")
    for index in range(100):
        uid = f"legacy-item-{index:03d}"
        expected[uid] = {
            "item_uid": uid,
            "status": statuses[index % len(statuses)],
            "exposure_count": index % 9,
            "first_posted_at": f"2025-01-{(index % 28) + 1:02d}T10:00:00+09:00",
            "last_posted_at": f"2025-02-{(index % 28) + 1:02d}T10:00:00+09:00",
            "post_urls": [f"https://band.us/post/{index}", f"legacy-key-{index}"],
            "photos": [f"photos/item-{index}.jpg"],
            "snapshot": {"brand": f"brand-{index}", "price": 12_000 + index},
        }
    raw_bytes = json.dumps(
        {
            "schema_version": 1,
            "settings": {"expire_days": 14},
            "items": expected,
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    inventory.write_bytes(raw_bytes)
    source_digest = hashlib.sha256(inventory.read_bytes()).hexdigest()

    with LedgerDatabase(tmp_path / "destination.sqlite3") as db:
        preview = migrate_v1_inventory(inventory.parent, db, dry_run=True)
        assert preview.imported == 100
        with db.read_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM skus;").fetchone()[0] == 0
        first = migrate_v1_inventory(inventory.parent, db)
        assert first.discovered == 100
        assert first.imported == 100
        assert first.skipped_existing == 0
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT s.content_uid, b.exposure_count, b.first_posted_at,
                       b.last_posted_at, b.legacy_status, b.post_urls_json
                FROM skus AS s
                JOIN band_rotation_state AS b ON b.sku_id = s.sku_id;
                """
            ).fetchall()
            media_count = conn.execute("SELECT COUNT(*) FROM sku_media;").fetchone()[0]
            event_count = conn.execute(
                "SELECT COUNT(*) FROM sku_events WHERE event_type = 'V1_INVENTORY_IMPORTED';"
            ).fetchone()[0]
        actual = {str(row["content_uid"]): row for row in rows}
        assert set(actual) == set(expected)
        for item_uid, source in expected.items():
            migrated = actual[item_uid]
            assert migrated["content_uid"] == source["item_uid"]
            assert migrated["exposure_count"] == source["exposure_count"]
            assert migrated["first_posted_at"] == source["first_posted_at"]
            assert migrated["last_posted_at"] == source["last_posted_at"]
            assert migrated["legacy_status"] == source["status"]
            assert json.loads(migrated["post_urls_json"]) == source["post_urls"]
        assert media_count == 100
        assert event_count == 100

        second = migrate_v1_inventory(inventory.parent, db)
        assert second.discovered == 100
        assert second.imported == 0
        assert second.skipped_existing == 100
        with db.read_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM skus;").fetchone()[0] == 100
            assert conn.execute("SELECT COUNT(*) FROM sku_media;").fetchone()[0] == 100
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM sku_events WHERE event_type = 'V1_INVENTORY_IMPORTED';"
                ).fetchone()[0]
                == 100
            )

    assert hashlib.sha256(inventory.read_bytes()).hexdigest() == source_digest
    assert inventory.read_bytes() == raw_bytes
