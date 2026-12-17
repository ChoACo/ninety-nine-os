"""Regression unit tests for the 5 live-server production fixes."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.band_ledger_service import BandLedgerServiceMixin
from nnos.services.bunjang.common import BunjangCommonMixin, kst_now
from nnos.services.bunjang.sync_mixin import BunjangSyncMixin
from nnos.transports.chrome_guard import block_heavy_resources
from nnos.transports.web_cdp import WebCDPTransport
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.daemon_bridge import DaemonBridge


def test_chrome_guard_absorbs_route_exception_and_unblocks() -> None:
    captured_handler = {}

    class FakePage:
        def __init__(self) -> None:
            self.unrouted = []

        def route(self, pattern: str, handler) -> None:
            captured_handler["fn"] = handler

        def unroute_all(self, *, behavior: str = "default") -> None:
            self.unrouted.append(behavior)

    page = FakePage()
    block_heavy_resources(page)
    handler = captured_handler["fn"]

    class FakeRoute:
        request = SimpleNamespace(resource_type="image")

        def abort(self) -> None:
            raise RuntimeError("Target closed")

        def continue_(self) -> None:
            raise RuntimeError("Target closed")

    handler(FakeRoute())


def test_web_cdp_idle_close_and_manual_login_preservation(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BAND_CHROME_IDLE_SEC", "0.05")
    transport = WebCDPTransport(
        channel_name="bunjang",
        account_id="default",
        target_url="https://pro.bunjang.co.kr",
        profile_root=tmp_path / "profiles" / "bunjang" / "default",
        background=True,
    )
    closed_calls: list[str] = []
    monkeypatch.setattr(transport, "close", lambda: closed_calls.append("closed"))

    with transport.acquire_session("test_bg_sync"):
        pass

    deadline = time.monotonic() + 2.0
    while not closed_calls and time.monotonic() < deadline:
        time.sleep(0.02)
    assert closed_calls == ["closed"]

    # Manual GUI mode (background=False) must NOT auto-close on idle
    gui_transport = WebCDPTransport(
        channel_name="bunjang",
        account_id="default",
        target_url="https://pro.bunjang.co.kr",
        profile_root=tmp_path / "profiles" / "bunjang" / "gui",
        background=False,
    )
    gui_closed: list[str] = []
    monkeypatch.setattr(gui_transport, "close", lambda: gui_closed.append("closed"))
    with gui_transport.acquire_session("manual_login"):
        pass
    time.sleep(0.12)
    assert gui_closed == []


def test_daemon_stop_and_bridge_cleanup_bunjang_orphans(monkeypatch, tmp_path: Path) -> None:
    rt = SimpleNamespace(
        db=LedgerDatabase(tmp_path / "rt.db"),
        close_transports=MagicMock(),
    )
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt}, tick_interval_sec=60.0)
    daemon.stop()
    rt.close_transports.assert_called_once()

    cleaned_calls: list[tuple[list[Path], bool]] = []

    def _fake_cleanup(roots: list[Path], *, dry_run: bool = True) -> dict[str, object]:
        cleaned_calls.append((list(roots), dry_run))
        return {"ok": True, "dry_run": dry_run, "matched_pids": [], "terminated_pids": []}

    monkeypatch.setattr(
        "nnos.v3_server.maintenance.cleanup_stale_chrome_processes",
        _fake_cleanup,
    )
    settings = ServerSettings(
        env="test",
        attach_daemon=True,
        dry_run=False,
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="나인티나인",
                data_dir=tmp_path / "nn",
            ),
            "damine": StoreConfig(
                store_id="damine",
                display_name="다미네",
                data_dir=tmp_path / "dm",
                is_damine=True,
            ),
        },
    )
    bridge = DaemonBridge(settings, HubEventBus(), daemon=daemon)
    bridge.stop()
    assert len(cleaned_calls) == 1
    roots, dry_run = cleaned_calls[0]
    assert dry_run is False
    assert roots == [
        tmp_path / "nn" / "profiles" / "bunjang",
        tmp_path / "dm" / "profiles" / "bunjang",
    ]


def test_count_today_unconfirmed_band_sold_uses_runtime_db(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "sold.db")
    today = kst_now().date().isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sales_events (
                sale_event_id TEXT PRIMARY KEY,
                channel_code TEXT,
                account_id TEXT,
                buyer_nickname TEXT,
                sold_price_krw INTEGER,
                sold_at TEXT,
                created_at TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO sales_events (
                sale_event_id, channel_code, account_id, buyer_nickname,
                sold_price_krw, sold_at, created_at
            ) VALUES
                ('s1', 'band', 'default', '', 15000, ?, ?),
                ('s2', 'band', 'default', '미확인 낙찰자', 20000, ?, ?),
                ('s3', 'band', 'default', '홍길동', 25000, ?, ?),
                ('s4', 'bunjang', 'default', '', 30000, ?, ?)
            """,
            (
                f"{today}T10:00:00+09:00",
                f"{today}T10:00:00+09:00",
                f"{today}T11:00:00+09:00",
                f"{today}T11:00:00+09:00",
                f"{today}T12:00:00+09:00",
                f"{today}T12:00:00+09:00",
                f"{today}T13:00:00+09:00",
                f"{today}T13:00:00+09:00",
            ),
        )

    rt = SimpleNamespace(db=db)
    daemon = HeadlessHubDaemon(runtimes={"damine": rt}, tick_interval_sec=60.0)
    assert daemon._count_today_unconfirmed_band_sold(rt) == 2


def test_get_inventory_catalog_filters_unlisted_in_sql_before_limit(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "inv.db")
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    # Create 5 newer SKUs with Bunjang active listings
    for idx in range(5):
        sku_id = f"sku-bj-{idx}"
        skus.create_sku(
            sku_id=sku_id,
            content_uid=f"cnt-{sku_id}",
            sku_code=f"BJ{idx:03d}",
            title=f"번장상품 {idx}",
            brand="NIKE",
            category="TOP",
            size="L",
            base_list_price_krw=30000,
            state=SkuState.LISTED,
        )
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET updated_at = ? WHERE sku_id = ?",
                (f"2026-12-17T10:0{idx}:00+09:00", sku_id),
            )
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id,
                    remote_listing_id, listing_status, listed_price_krw, updated_at
                ) VALUES (?, ?, 'bunjang', 'default', ?, 'ACTIVE', 30000, ?)
                """,
                (f"lst-{idx}", sku_id, f"900{idx}", f"2026-12-17T10:0{idx}:00+09:00"),
            )

    # Create 2 older UNLISTED SKUs that would be cut off by LIMIT 5 if filtered client-side
    for idx in range(2):
        ul_id = f"sku-unlisted-{idx}"
        skus.create_sku(
            sku_id=ul_id,
            content_uid=f"cnt-ul-{idx}",
            sku_code=f"UL{idx:03d}",
            title=f"미발행상품 {idx}",
            brand="POLO",
            category="OUTER",
            size="M",
            base_list_price_krw=45000,
            state=SkuState.ANALYZED,
        )
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET updated_at = ? WHERE sku_id = ?",
                (f"2026-12-01T09:0{idx}:00+09:00", ul_id),
            )

    assert listings is not None
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": SimpleNamespace(db=db)}, tick_interval_sec=60.0
    )
    res = daemon.get_inventory_catalog("ninety_nine", state="ACTIVE", channel="UNLISTED", limit=5)
    assert res["counts"]["unlisted"] == 2
    assert len(res["items"]) == 2
    assert {item["sku_id"] for item in res["items"]} == {"sku-unlisted-0", "sku-unlisted-1"}


def test_sync_bunjang_live_listings_links_draft_and_reports_scanned_counts(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "bj_sync.db")
    skus = SkuRepository(db)
    skus.create_sku(
        sku_id="sku-draft-1",
        content_uid="cnt-draft-1",
        sku_code="DR001",
        title="폴로 랄프로렌 셔츠",
        brand="POLO",
        category="TOP",
        size="L",
        base_list_price_krw=35000,
        state=SkuState.SOURCED,
        attributes={"bunjang_pid": "123456"},
    )

    from nnos.channels.bunjang.adapter import BunjangAdapter

    class FakeAdapter(BunjangAdapter):
        def __init__(self) -> None:
            pass

        @property
        def account_id(self) -> str:
            return "default"

        def sync_proshop_listings(self) -> dict[str, object]:
            return {
                "scanned_pages": 1,
                "scanned_rows": 2,
                "listings": [
                    {
                        "remote_listing_id": "123456",
                        "bunjang_remote_title": "폴로 랄프로렌 셔츠",
                        "bunjang_remote_price_krw": 35000,
                        "bunjang_hidden": False,
                    },
                    {
                        "remote_listing_id": "999999",
                        "bunjang_remote_title": "원장외 상품",
                        "bunjang_remote_price_krw": 20000,
                        "bunjang_hidden": False,
                    },
                ],
            }

        def fetch_recent_sold_pids(self, *, days: int = 7) -> set[str]:
            return set()

    class FakeRegistry:
        def list_by_channel(self, channel: ChannelCode):
            if channel == ChannelCode.BUNJANG:
                return [FakeAdapter()]
            return []

    class DummyRuntime(BunjangSyncMixin, BunjangCommonMixin):
        def __init__(self) -> None:
            from nnos.ledger.unit_of_work import LedgerUnitOfWork

            self.db = db
            self.unit_of_work = LedgerUnitOfWork(db)
            self.channel_registry = FakeRegistry()

        def _mark_bunjang_session_verified(self) -> None:
            pass

    res = DummyRuntime().sync_bunjang_live_listings()
    assert res["matched_count"] == 1
    assert res["visible_count"] == 1
    assert res["scanned_visible_count"] == 2
    assert res["unregistered_count"] == 1
    assert res["auto_linked_count"] == 1
    assert res["total"] == 1


def test_band_30d_scan_marks_deleted_posts_and_delists_channel_listing(
    monkeypatch, tmp_path: Path
) -> None:
    db = LedgerDatabase(tmp_path / "band_del.db")
    skus = SkuRepository(db)
    skus.create_sku(
        sku_id="sku-test-1",
        content_uid="cnt-test-1",
        sku_code="TST001",
        title="Test",
        brand="TEST",
        category="TOP",
        size="M",
        base_list_price_krw=10000,
        state=SkuState.LISTED,
    )
    now_iso = kst_now().isoformat(timespec="seconds")
    band_repo = BandLedgerRepository(db)
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="1_1001",
                post_uid="uid-keep",
                post_url="https://band.us/band/1/post/1001",
                account_id="default",
                title="정상 게시물",
                post_status="ACTIVE",
                posted_at=now_iso,
            ),
            BandLedgerPost(
                band_pid="1_1002",
                post_uid="uid-deleted",
                post_url="https://band.us/band/1/post/1002",
                account_id="default",
                title="Test",
                post_status="ACTIVE",
                posted_at=now_iso,
            ),
        ]
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, remote_url, verified_at
            ) VALUES (
                'lnk-1', 'sku-test-1', 'BAND', '1_1002',
                'https://band.us/band/1/post/1002', ?
            )
            """,
            (now_iso,),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id,
                remote_listing_id, remote_url, listing_status, listed_price_krw, updated_at
            ) VALUES (
                'lst-band-1', 'sku-test-1', 'band', 'default',
                '1_1002', 'https://band.us/band/1/post/1002', 'ACTIVE', 10000, ?
            )
            """,
            (now_iso,),
        )

    class DummyBandService(BandLedgerServiceMixin):
        def __init__(self) -> None:
            self.db = db
            self.storage = None

        def scan_band_own_posts_with_matches(self, **kwargs):
            return {
                "total": 1,
                "confirmed": 0,
                "candidates": 0,
                "rows": [
                    {
                        "account_id": "default",
                        "post_uid": "uid-keep",
                        "post_url": "https://band.us/band/1/post/1001",
                        "title": "정상 게시물",
                        "list_price_krw": 20000,
                        "status_label": "진행중",
                        "posted_at": now_iso,
                    }
                ],
            }

    res = DummyBandService().import_band_30d_ledger(days=30, background=True)
    assert res["deleted_posts"] == 1

    with db.read_connection() as conn:
        deleted_row = conn.execute(
            "SELECT post_status FROM band_ledger_posts WHERE band_pid = '1_1002';"
        ).fetchone()
        keep_row = conn.execute(
            "SELECT post_status FROM band_ledger_posts WHERE band_pid = '1_1001';"
        ).fetchone()
        lst_row = conn.execute(
            "SELECT listing_status FROM channel_listings WHERE listing_id = 'lst-band-1';"
        ).fetchone()
    assert deleted_row["post_status"] == "DELETED"
    assert keep_row["post_status"] == "ACTIVE"
    assert lst_row["listing_status"] == ListingStatus.DELISTED.value


def test_bunjang_auto_match_links_analyzed_sku_with_price_diff_and_kst_sync(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "bj_analyzed.db")
    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_id="sku-an-1",
        content_uid="cnt-an-1",
        sku_code="NN-B0BB026E61FA63F7",
        title="미샤 울 모직 테일러드 자켓 블랙",
        brand="MICHAA",
        category="OUTER",
        size="55",
        base_list_price_krw=89000,
        state=SkuState.ANALYZED,
    )
    from nnos.services.bunjang.common import BunjangCommonMixin

    matches = BunjangCommonMixin._match_bunjang_unlinked_products(
        [sku],
        [
            {
                "remote_listing_id": "311223344",
                "bunjang_remote_title": "미샤 울 모직 테일러드 자켓 블랙 55",
                "bunjang_remote_price_krw": 79000,
                "bunjang_hidden": False,
            }
        ],
    )
    assert len(matches) == 1
    assert matches[0][0].sku_id == "sku-an-1"


def test_bunjang_status_snapshot_counts_all_hidden_and_kst_last_synced(
    tmp_path: Path,
) -> None:
    from nnos.ledger.dashboard_telemetry_repo import read_platform_status_snapshots

    db = LedgerDatabase(tmp_path / "bj_snap.db")
    skus = SkuRepository(db)
    skus.create_sku(
        sku_id="sku-hid-sold",
        content_uid="cnt-hs-1",
        sku_code="HS001",
        title="숨김 판매완료 상품",
        brand="COS",
        category="TOP",
        size="M",
        base_list_price_krw=50000,
        state=SkuState.SOLD,
        final_sold_price=50000,
        sold_channel=ChannelCode.BAND,
    )
    kst_ts = kst_now().isoformat(timespec="seconds")
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id,
                remote_listing_id, listing_status, listed_price_krw,
                channel_payload_json, last_synced_at, updated_at
            ) VALUES (
                'lst-hs-1', 'sku-hid-sold', 'bunjang', 'default',
                '555001', 'DELISTED', 50000,
                '{"bunjang_hidden": true}', ?, ?
            )
            """,
            (kst_ts, kst_ts),
        )
    with db.read_connection() as conn:
        bj_snap, _ = read_platform_status_snapshots(conn, kst_now())
    assert bj_snap.hidden_or_reserved_count == 1
    assert bj_snap.last_synced_at == kst_ts

