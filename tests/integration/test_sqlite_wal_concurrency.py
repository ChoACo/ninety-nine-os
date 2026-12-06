from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from nnos.domain.enums import SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_wal_pragmas_and_idempotent_migrations(tmp_path: Path) -> None:
    db_file = tmp_path / "ledger" / "nnos.sqlite3"
    with LedgerDatabase(db_file) as db:
        snap = db.pragma_snapshot()
        assert snap["journal_mode"] == "wal"
        assert snap["foreign_keys"] == 1
        assert snap["busy_timeout"] >= 10_000
        assert snap["synchronous"] == 1
        assert snap["cache_size"] == -64_000
        assert snap["temp_store"] == 2

        # Re-running migrate() on an already-migrated DB must be a clean no-op
        assert db.migrate() == []


def test_multithreaded_wal_writers_and_concurrent_readers(tmp_path: Path) -> None:
    db_file = tmp_path / "ledger" / "concurrent.sqlite3"
    writer_count = 8
    skus_per_writer = 15
    total_expected = writer_count * skus_per_writer

    with LedgerDatabase(db_file) as db:
        uow = LedgerUnitOfWork(db)
        stop_readers = threading.Event()
        read_errors: list[BaseException] = []
        observed_snapshots: list[int] = []

        def writer_task(worker_idx: int) -> int:
            completed = 0
            for seq in range(skus_per_writer):
                code = f"NN-W{worker_idx:02d}-{seq:04d}"
                uid = f"sha256_worker_{worker_idx:02d}_item_{seq:04d}"
                sku = uow.register_sku(
                    sku_code=code,
                    content_uid=uid,
                    actor=f"writer_{worker_idx}",
                    sourcing_cost_krw=3_000,
                    base_list_price_krw=25_000,
                    band_list_price_krw=8_000,
                )
                uow.transition_sku_state(
                    sku.sku_id,
                    SkuState.PHOTOGRAPHED,
                    event_type="PHOTOS_GROUPED",
                    actor=f"writer_{worker_idx}",
                )
                uow.transition_sku_state(
                    sku.sku_id,
                    SkuState.ANALYZED,
                    event_type="LOCAL_GPU_PERCEIVED",
                    actor=f"writer_{worker_idx}",
                )
                completed += 1
            return completed

        def reader_task() -> None:
            while not stop_readers.is_set():
                try:
                    with db.read_connection() as conn:
                        cnt = int(conn.execute("SELECT COUNT(*) FROM skus;").fetchone()[0])
                        evt_cnt = int(
                            conn.execute("SELECT COUNT(*) FROM sku_events;").fetchone()[0]
                        )
                    assert evt_cnt >= cnt
                    observed_snapshots.append(cnt)
                except BaseException as exc:  # pragma: no cover
                    read_errors.append(exc)
                    return

        readers = [threading.Thread(target=reader_task, daemon=True) for _ in range(4)]
        for r in readers:
            r.start()

        try:
            with ThreadPoolExecutor(max_workers=writer_count) as pool:
                futures = [pool.submit(writer_task, idx) for idx in range(writer_count)]
                written_sum = sum(f.result() for f in as_completed(futures))
        finally:
            stop_readers.set()
            for r in readers:
                r.join(timeout=5)

        assert read_errors == []
        assert written_sum == total_expected
        assert len(observed_snapshots) > 0

        with db.read_connection() as conn:
            final_skus = int(conn.execute("SELECT COUNT(*) FROM skus;").fetchone()[0])
            final_events = int(conn.execute("SELECT COUNT(*) FROM sku_events;").fetchone()[0])
            analyzed_skus = int(
                conn.execute(
                    "SELECT COUNT(*) FROM skus WHERE state = 'ANALYZED' AND lock_version = 3;"
                ).fetchone()[0]
            )

        assert final_skus == total_expected
        assert analyzed_skus == total_expected
        # 3 events per SKU: SKU_SOURCED + PHOTOS_GROUPED + LOCAL_GPU_PERCEIVED
        assert final_events == total_expected * 3

        busy, _, _ = db.wal_checkpoint("TRUNCATE")
        assert busy == 0
