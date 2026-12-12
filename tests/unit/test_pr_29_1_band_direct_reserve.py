from __future__ import annotations

import hashlib
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from nnos.bootstrap import NnosRuntime
from nnos.config.paths import StorageConfig
from nnos.domain.entities import KST
from nnos.domain.enums import (
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    ShotType,
    SkuState,
)
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import CashflowService


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-29-1-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "band-direct-reserve.sqlite3")
    yield db
    db.close()


def _make_sku(
    db: LedgerDatabase,
    tmp_path: Path,
    suffix: str,
    title: str,
    *,
    brand: str = "테스트 브랜드",
    category: str = "상의",
    photo_count: int = 3,
    state: SkuState = SkuState.ANALYZED,
    band_price: int = 0,
) -> str:
    sku = LedgerUnitOfWork(db).register_sku(
        sku_code=f"NN-PR291-{suffix}",
        content_uid=f"pr291-content-{suffix}",
        title=title,
        brand=brand,
        category=category,
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=40_000,
        band_list_price_krw=band_price,
    )
    repository = SkuRepository(db)
    repository.update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        state=state,
        attributes={"market_tier": "HIGH_END"},
    )
    for index in range(photo_count):
        path = tmp_path / f"{suffix}-{index}.jpg"
        path.write_bytes(f"test photo {suffix} {index}".encode())
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(path),
            original_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            shot_type=(ShotType.FRONT, ShotType.BACK, ShotType.DETAIL)[index % 3],
            media_role=MediaRole.ORIGINAL,
            sort_order=index,
            is_primary=index == 0,
        )
    return sku.sku_id


def test_direct_band_reservations_bypass_bunjang_and_cashflow_filters(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
) -> None:
    padded_id = _make_sku(
        ledger_db,
        tmp_path,
        "padding",
        "프리미엄 패딩",
        brand="샤넬",
        category="아우터",
    )
    regular_id = _make_sku(
        ledger_db,
        tmp_path,
        "regular",
        "면 티셔츠",
        brand="고가 브랜드",
        category="상의",
    )
    now = datetime(2026, 12, 12, 8, 0, tzinfo=KST)
    service = CashflowService(ledger_db, clock=lambda: now)

    result = service.enqueue_band_direct_reservations(
        [padded_id, regular_id],
        accounts=("default", "slot2"),
        start_hour_kst=10,
        start_minute_kst=0,
        interval_minutes=10,
    )

    assert result["queued_count"] == 2
    assert result["skipped_count"] == 0
    assert result["failed_count"] == 0
    rows = {row["sku_id"]: row for row in result["queued"]}
    assert rows[padded_id]["price_krw"] == 10_000
    assert rows[padded_id]["body"] == "프리미엄 패딩\n10,000"
    assert rows[regular_id]["price_krw"] == 5_000
    assert rows[regular_id]["body"] == "면 티셔츠\n5,000"
    assert rows[padded_id]["scheduled_for_kst"] == "2026-12-12T10:00:00+09:00"
    assert rows[regular_id]["scheduled_for_kst"] == "2026-12-12T10:10:00+09:00"
    assert rows[padded_id]["account_id"] == "default"

    repository = SkuRepository(ledger_db)
    assert repository.get_sku(padded_id).state is SkuState.LISTED  # type: ignore[union-attr]
    assert repository.get_sku(regular_id).state is SkuState.LISTED  # type: ignore[union-attr]
    with ledger_db.read_connection() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM channel_listings WHERE channel_code = 'bunjang';"
        ).fetchone()[0] == 0
        assert conn.execute(
            """
            SELECT COUNT(*) FROM channel_listings
            WHERE channel_code = 'band' AND listing_status = 'DRAFT';
            """
        ).fetchone()[0] == 2


def test_direct_band_reservations_skip_missing_photos_and_existing_band_rows(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
) -> None:
    no_photos = _make_sku(
        ledger_db, tmp_path, "no-photos", "사진 없음", photo_count=0
    )
    already_listed = _make_sku(
        ledger_db, tmp_path, "already-band", "이미 밴드 예약됨"
    )
    ListingRepository(ledger_db).create_listing(
        sku_id=already_listed,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5_000,
        listing_status=ListingStatus.ACTIVE,
    )

    result = CashflowService(ledger_db).enqueue_band_direct_reservations(
        [no_photos, already_listed], accounts=("default",)
    )

    assert result["queued_count"] == 0
    assert result["skipped_count"] == 2
    assert all(item["reason"] for item in result["skipped"])


def test_runtime_uses_shell_bridge_background_mode_and_selected_account(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sku_id = _make_sku(ledger_db, tmp_path, "runtime", "밴드 단독 자켓")
    storage = StorageConfig.load(app_root=tmp_path / "app")
    account_slots = [
        SimpleNamespace(id="default", enabled=True),
        SimpleNamespace(id="slot2", enabled=True),
    ]
    calls: list[tuple[list[dict[str, Any]], bool]] = []

    class AccountStore:
        def load(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(id=account.id, enabled=account.enabled)
                for account in account_slots
            ]

        def session(self, account: object) -> object:
            return account

        def save(self, _items: object) -> None:
            return None

    class FakeBridge:
        def __init__(
            self,
            _storage: object,
            _db: object,
            _registry: object,
            *,
            background_mode: bool,
        ) -> None:
            self.accounts_store = AccountStore()
            self._batch_factory = lambda *_args, **_kwargs: None
            self.background_mode = background_mode

        def publish_cashflow_reservations(
            self,
            reservations: list[dict[str, Any]],
            *,
            progress_callback: object,
            background: bool,
        ) -> dict[str, object]:
            del progress_callback
            calls.append((reservations, background))
            return {
                "succeeded_sku_ids": tuple(
                    item["sku_id"] for item in reservations
                ),
                "succeeded_accounts": (reservations[0]["account_id"],),
                "failed": [],
            }

    monkeypatch.setattr(
        "nnos.channels.band.shell_bridge.ShellBandBridge", FakeBridge
    )
    marked: list[tuple[str, str]] = []
    runtime = SimpleNamespace(
        db=ledger_db,
        storage=storage,
        channel_registry=None,
        chrome_background_mode=True,
        mark_channel_session_verified=lambda channel, account: marked.append(
            (channel, account)
        ),
    )

    result = NnosRuntime.enqueue_band_direct_reservations(
        runtime,
        [sku_id],
        accounts=("slot2",),
        start_hour_kst=10,
        start_minute_kst=0,
        interval_minutes=10,
    )

    assert result["queued_count"] == 1
    assert result["failed_count"] == 0
    assert len(calls) == 1
    assert calls[0][0][0]["account_id"] == "slot2"
    assert calls[0][1] is True
    assert marked == [("band", "slot2")]


def test_studio_band_button_passes_selected_skus_and_scheduling_options(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def reserve(sku_ids: list[str], **options: Any) -> dict[str, object]:
        calls.append((sku_ids, options))
        return {
            "queued_count": len(sku_ids),
            "skipped_count": 0,
            "failed_count": 0,
            "queued": [{"sku_id": sku_id} for sku_id in sku_ids],
            "failed": [],
        }

    workspace = StudioWorkspace(
        ledger_db,
        band_direct_reserve_command=reserve,
    )
    workspace._selected_sku_ids = lambda: ["sku-selected-1", "sku-selected-2"]  # type: ignore[method-assign]
    workspace._band_direct_reservation_options = lambda _count: {  # type: ignore[method-assign]
        "accounts": ("slot2",),
        "start_hour_kst": 12,
        "start_minute_kst": 20,
        "interval_minutes": 30,
    }
    summaries: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, _title, text: summaries.append(str(text)),
    )

    try:
        assert workspace.publish_band_selected_button.text() == "🟢 선택 밴드 단독 예약"
        workspace.publish_band_selected_button.click()
        deadline = time.monotonic() + 5
        while workspace.has_running_task() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()

        assert len(calls) == 1
        assert calls[0][0] == ["sku-selected-1", "sku-selected-2"]
        assert calls[0][1]["accounts"] == ("slot2",)
        assert calls[0][1]["start_hour_kst"] == 12
        assert calls[0][1]["start_minute_kst"] == 20
        assert calls[0][1]["interval_minutes"] == 30
        assert callable(calls[0][1]["progress_callback"])
        assert summaries == ["예약 완료 2건 · 건너뜀 0건 · 실패 0건"]
    finally:
        task = workspace._active_task
        if task is not None and task.isRunning():
            task.wait()
        workspace.close()
    _ = qapp
