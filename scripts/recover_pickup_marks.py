"""Inspect and safely recover mobile_pickup_marks from SQLite backups (PR-199).

Usage (dry-run inspection first):
    python scripts/recover_pickup_marks.py

Apply recovery into live Server PC DBs (creates a safety backup first):
    python scripts/recover_pickup_marks.py --apply
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_LOCAL_ROOT = Path(os.environ.get("LOCALAPPDATA", "")) / "NinetyNineOS"
DEFAULT_GDRIVE_BACKUP = Path(r"G:\내 드라이브\NinetyNineOS_Backups")


def _read_marks(db_path: Path) -> list[tuple[str, str, int, str]]:
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(db_path))
        except sqlite3.Error:
            return []
    try:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mobile_pickup_marks'"
        ).fetchone()
        if not has_tbl:
            return []
        rows = conn.execute(
            "SELECT channel_code, item_key, picked_up, updated_at FROM mobile_pickup_marks"
        ).fetchall()
        return [(str(r[0]), str(r[1]), int(r[2] or 0), str(r[3] or "")) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _find_candidate_dbs(store_id: str, extra_dirs: list[Path]) -> list[Path]:
    candidates: list[Path] = []
    search_roots = [
        DEFAULT_LOCAL_ROOT / "backups" / store_id,
        DEFAULT_LOCAL_ROOT / "stores" / store_id / "backups",
        DEFAULT_GDRIVE_BACKUP / store_id,
        DEFAULT_GDRIVE_BACKUP,
        *extra_dirs,
    ]
    seen: set[Path] = set()
    for root in search_roots:
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*.sqlite*"), reverse=True):
            if p.name.endswith(("-wal", "-shm")):
                continue
            if store_id not in str(p).lower() and root == DEFAULT_GDRIVE_BACKUP:
                continue
            res = p.resolve(strict=False)
            if res not in seen and p.is_file():
                seen.add(res)
                candidates.append(p)
    return candidates


def _resolve_live_db(store_id: str) -> Path | None:
    for rel in (
        DEFAULT_LOCAL_ROOT / "stores" / store_id / "nnos.sqlite3",
        DEFAULT_LOCAL_ROOT / "stores" / store_id / "ledger.sqlite3",
        DEFAULT_LOCAL_ROOT / f"{store_id}.sqlite3",
    ):
        if rel.is_file():
            return rel
    # Fallback search under DEFAULT_LOCAL_ROOT/stores/<store_id>
    sdir = DEFAULT_LOCAL_ROOT / "stores" / store_id
    if sdir.is_dir():
        for p in sdir.glob("*.sqlite*"):
            if not p.name.endswith(("-wal", "-shm")) and p.is_file():
                return p
    return None


def recover_store(
    store_id: str,
    *,
    apply: bool = False,
    extra_dirs: list[Path] | None = None,
) -> dict[str, int]:
    live_db = _resolve_live_db(store_id)
    print(f"\n=== [{store_id}] ===")
    print(f"Live DB: {live_db or 'NOT FOUND'}")

    live_marks = _read_marks(live_db) if live_db else []
    live_done = sum(1 for _, _, pu, _ in live_marks if pu == 1)
    print(f"Live mobile_pickup_marks: total={len(live_marks)}, picked_up=1: {live_done}")

    merged: dict[tuple[str, str], tuple[int, str]] = {}
    for ch, key, pu, ts in live_marks:
        merged[(ch, key)] = (pu, ts)

    candidates = _find_candidate_dbs(store_id, extra_dirs or [])
    print(f"Found {len(candidates)} backup candidate DB(s):")
    recovered_from_backups = 0
    for cand in candidates:
        rows = _read_marks(cand)
        done_cnt = sum(1 for _, _, pu, _ in rows if pu == 1)
        print(f"  - {cand} -> total={len(rows)}, picked_up=1: {done_cnt}")
        for ch, key, pu, ts in rows:
            if pu != 1:
                continue
            prev = merged.get((ch, key))
            if prev is None or prev[0] == 0 or ts > prev[1]:
                if prev is None or prev[0] == 0:
                    recovered_from_backups += 1
                merged[(ch, key)] = (1, ts)

    total_done_after = sum(1 for pu, _ in merged.values() if pu == 1)
    print(
        f"Summary [{store_id}]: recoverable picked_up=1 marks = {recovered_from_backups} "
        f"(final picked_up=1 total = {total_done_after})"
    )

    if apply and live_db is not None and recovered_from_backups > 0:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak_copy = live_db.with_suffix(f".before_pickup_recover_{stamp}.sqlite3")
        shutil.copy2(live_db, bak_copy)
        print(f"Safety backup written: {bak_copy}")
        conn = sqlite3.connect(str(live_db))
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mobile_pickup_marks (
                    channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang')),
                    item_key     TEXT NOT NULL,
                    picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
                    updated_at   TEXT NOT NULL,
                    PRIMARY KEY (channel_code, item_key)
                );
                """
            )
            for (ch, key), (pu, ts) in merged.items():
                if pu == 1:
                    conn.execute(
                        """
                        INSERT INTO mobile_pickup_marks (
                            channel_code, item_key, picked_up, updated_at
                        )
                        VALUES (?, ?, 1, ?)
                        ON CONFLICT(channel_code, item_key) DO UPDATE SET
                            picked_up = 1,
                            updated_at = CASE
                                WHEN excluded.updated_at > mobile_pickup_marks.updated_at
                                THEN excluded.updated_at
                                ELSE mobile_pickup_marks.updated_at
                            END;
                        """,
                        (ch, key, ts),
                    )
            conn.commit()
            print(f"Applied {recovered_from_backups} recovered pickup marks to {live_db}")
        finally:
            conn.close()

    return {
        "live_done": live_done,
        "recovered": recovered_from_backups,
        "final_done": total_done_after,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and recover mobile_pickup_marks.")
    parser.add_argument("--apply", action="store_true", help="Write recovered marks to live DBs.")
    parser.add_argument(
        "--extra-dir",
        action="append",
        default=[],
        help="Additional directory to scan for SQLite backups.",
    )
    args = parser.parse_args(argv)
    extra = [Path(d) for d in args.extra_dir if d]
    for store_id in ("ninety_nine", "damine"):
        recover_store(store_id, apply=bool(args.apply), extra_dirs=extra)
    if not args.apply:
        print("\n[DRY-RUN] Re-run with --apply to restore the recovered pickup marks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
