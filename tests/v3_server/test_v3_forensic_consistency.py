"""Forensic regression coverage for canonical Band counts and closing safety."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.domain.enums import ChannelCode, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.dashboard_telemetry_repo import read_platform_status_snapshots
from nnos.ledger.mobile_band_repo import read_band_monitor_snapshot
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.store_snapshot import read_store_snapshot
from nnos.v3_server.config import StoreConfig
from nnos.v3_server.daemon_bridge import DaemonBridge

KST = timezone(timedelta(hours=9))


def _band_post(
    pid: str,
    *,
    status: str = "ACTIVE",
    title: str = "POLO 셔츠 L",
    price: int = 25000,
    brand: str = "POLO",
) -> BandLedgerPost:
    return BandLedgerPost(
        band_pid=f"72376285_{pid}",
        post_uid=pid,
        post_url=f"https://www.band.us/band/72376285/post/{pid}",
        title=title,
        body_text=title,
        brand=brand,
        size="L",
        list_price_krw=price,
        post_status=status,
        posted_at=kst_now_for_test(),
    )


def kst_now_for_test() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def test_band_active_count_matches_monitor_and_dashboard_ssot(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "forensic_band_counts.db")
    skus = SkuRepository(db)
    linked = skus.create_sku(
        sku_id="sku-live-band",
        content_uid="cnt-live-band",
        sku_code="LIVE-BAND-01",
        title="나이키 재킷 L",
        brand="NIKE",
        category="OUTER",
        size="L",
        base_list_price_krw=30000,
        state=SkuState.LISTED,
    )
    sold = skus.create_sku(
        sku_id="sku-sold-band",
        content_uid="cnt-sold-band",
        sku_code="SOLD-BAND-01",
        title="판매 완료 재킷",
        brand="NIKE",
        category="OUTER",
        size="L",
        base_list_price_krw=30000,
        final_sold_price=28000,
        sold_channel=ChannelCode.BAND,
        state=SkuState.SOLD,
    )
    repo = BandLedgerRepository(db)
    repo.upsert_posts(
        [
            _band_post("4001", title="폴로 셔츠 L"),
            _band_post("4002", status="BIDDING", title="66-77가능 상태굿"),
            _band_post("4003", title="좋은아침입니다 ~~^^", price=0, brand=""),
            _band_post("4004", title="나이키 재킷 L"),
            _band_post("4005", title="나이키 재킷 L"),
            _band_post("4006", title="판매 완료 재킷 L"),
        ]
    )
    for pid in ("4004", "4005"):
        repo.upsert_cross_link(
            sku_id=linked.sku_id,
            channel_code=ChannelCode.BAND.value,
            remote_pid=f"72376285_{pid}",
            remote_url=f"https://www.band.us/band/72376285/post/{pid}",
        )
    repo.upsert_cross_link(
        sku_id=sold.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="72376285_4006",
        remote_url="https://www.band.us/band/72376285/post/4006",
    )

    captured = datetime.now(KST)
    monitor = read_band_monitor_snapshot(db, store_id="ninety_nine", captured_at=captured)
    with db.read_connection() as conn:
        store = read_store_snapshot(conn, now=captured)
        band_status = read_platform_status_snapshots(conn, captured)[1]

    # Live posts include BIDDING, exclude notices/sold SKUs, and retain one post per linked SKU.
    assert monitor["counts"]["active"] == 3, [
        row["band_pid"] for row in monitor["active_posts"]
    ]
    assert store.band_active == monitor["counts"]["active"]
    assert band_status.active_count == monitor["counts"]["active"]


def test_unconfirmed_sold_count_uses_band_ledger_schema(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "forensic_unconfirmed.db")
    repo = BandLedgerRepository(db)
    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="band-unconfirmed",
                post_uid="unconfirmed",
                post_url="https://www.band.us/band/1/post/501",
                title="NIKE 재킷 L",
                post_status="SOLD",
                buyer_name="",
            ),
            BandLedgerPost(
                band_pid="band-confirmed",
                post_uid="confirmed",
                post_url="https://www.band.us/band/1/post/502",
                title="POLO 셔츠 L",
                post_status="SOLD",
                buyer_name="buyer",
            ),
        ]
    )
    with db.read_connection() as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_events';"
        ).fetchone() is None

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    runtime = SimpleNamespace(db=db)
    assert daemon._count_today_unconfirmed_band_sold(runtime) == 1


def test_missing_band_ledger_count_fails_closed_before_reopening() -> None:
    @contextmanager
    def read_connection() -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._runtimes = {
        "damine": SimpleNamespace(db=SimpleNamespace(read_connection=read_connection))
    }
    daemon._event_bus = HubEventBus()
    assert daemon._count_today_unconfirmed_band_sold(daemon._runtimes["damine"]) is None

    opened: list[bool] = []
    daemon.list_damine_winner_review_queue = lambda *_args, **_kwargs: {
        "pending_count": 0,
        "unconfirmed_sold_count": None,
        "unconfirmed_count_available": False,
    }
    daemon.set_damine_band_comment_permission = lambda *_args, **_kwargs: opened.append(True)

    result = daemon._check_damine_unconfirmed_and_maybe_reopen(
        "damine", trigger_sync=False
    )
    assert result["reason"] == "UNCONFIRMED_COUNT_UNAVAILABLE"
    assert result["reopened"] is False
    assert opened == []


def test_daemon_bridge_rejects_split_or_shared_store_database_paths(tmp_path: Path) -> None:
    ninety_nine = StoreConfig("ninety_nine", "99", tmp_path / "ninety_nine")
    damine = StoreConfig("damine", "Damine", tmp_path / "damine", True)
    opened: dict[Path, str] = {}

    DaemonBridge._validate_runtime_database_path(
        "ninety_nine",
        ninety_nine,
        SimpleNamespace(db=SimpleNamespace(db_path=ninety_nine.db_path)),
        opened,
    )
    DaemonBridge._validate_runtime_database_path(
        "damine",
        damine,
        SimpleNamespace(db=SimpleNamespace(db_path=damine.db_path)),
        opened,
    )

    with pytest.raises(RuntimeError, match="Store DB path mismatch"):
        DaemonBridge._validate_runtime_database_path(
            "ninety_nine",
            ninety_nine,
            SimpleNamespace(db=SimpleNamespace(db_path=tmp_path / "other.sqlite3")),
            {},
        )
    with pytest.raises(RuntimeError, match="same SQLite database"):
        DaemonBridge._validate_runtime_database_path(
            "damine",
            damine,
            SimpleNamespace(db=SimpleNamespace(db_path=ninety_nine.db_path)),
            {ninety_nine.db_path.resolve(strict=False): "ninety_nine"},
        )
