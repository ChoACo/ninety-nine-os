"""PR-38: No-flash startup, 12-worker AI + 10-worker grouping + dual AI/cutout + phrase strip."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.intelligence.bunjang_market_pricing import _BUNJANG_PRICE_SEMAPHORE
from nnos.intelligence.openrouter_client import OpenRouterClient
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.bunjang_service import BunjangServiceMixin
from nnos.transports.web_cdp import DefaultChromeProcessLauncher

_APP: QApplication | None = None


def _app() -> QApplication:
    global _APP
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    _APP = QApplication([])
    return _APP


def _db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr38.sqlite3")
    db.migrate()
    return db


class _DummyBunjangService(BunjangServiceMixin):
    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db


def test_take_bunjang_session_tab_does_not_flash_visible_when_parentless(
    tmp_path: Path,
) -> None:
    _app()
    db = _db(tmp_path)
    try:
        view = InventoryMatrixView(db, defer_initial_load=True)
        panel = view.take_bunjang_session_tab()
        assert panel.parent() is None
        assert panel.isVisible() is False
    finally:
        db.close()


def test_web_cdp_launcher_passes_create_no_window_on_windows() -> None:
    launcher = DefaultChromeProcessLauncher()
    with (
        patch("nnos.transports.web_cdp.os.name", "nt"),
        patch("nnos.transports.web_cdp.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
        patch("nnos.transports.web_cdp.subprocess.Popen") as mock_popen,
        patch("nnos.transports.web_cdp.subprocess.run") as mock_run,
    ):
        mock_popen.return_value = SimpleNamespace(pid=4242, poll=lambda: None)
        launcher.spawn(["chrome.exe", "--headless=new"])
        assert mock_popen.call_args.kwargs.get("creationflags") == 0x08000000

        launcher.terminate(4242)
        assert mock_run.call_args.kwargs.get("creationflags") == 0x08000000

        launcher.kill(4242)
        assert mock_run.call_args.kwargs.get("creationflags") == 0x08000000


def test_classify_shots_runs_chunks_in_parallel(tmp_path: Path) -> None:
    from PIL import Image

    paths: list[Path] = []
    for idx in range(12):
        img_path = tmp_path / f"photo_{idx:02d}.jpg"
        Image.new("RGB", (64, 64), (100, 120, 140)).save(img_path, format="JPEG")
        paths.append(img_path)

    active = 0
    max_active = 0
    lock = threading.Lock()

    client = OpenRouterClient(api_key="test-key", governor=SimpleNamespace())

    def fake_call_role(_role: str, _prompt: str, **kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        n = int(kwargs.get("max_images", 6))
        return SimpleNamespace(
            role="grouping",
            model="test-vlm",
            data={
                "results": [
                    {
                        "index": i,
                        "shot_type": "FRONT" if i == 0 else "DETAIL",
                        "confidence": 0.95,
                        "rotation_degrees": 0,
                        "rotation_confidence": 0.9,
                    }
                    for i in range(n)
                ]
            },
            cost_usd=0.0,
            prompt_tokens=0,
            completion_tokens=0,
            cached=False,
        )

    with patch.object(client, "call_role", side_effect=fake_call_role):
        result = client.classify_shots(paths)

    assert len(result) == 12
    assert max_active >= 2


def test_strip_phrases_from_skus_cleans_os_bunjang_band_and_marks_dirty(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    try:
        uow = LedgerUnitOfWork(db)
        repo = SkuRepository(db)
        listings = ListingRepository(db)
        with db.write_transaction():
            sku = uow.register_sku(
                sku_code="NN-STRIP01",
                content_uid="uid-strip-01",
                title="[당일배송] 급매 폴로 랄프로렌 니트",
                actor="test",
            )
            repo.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                description="당일배송 가능합니다!\n상태 좋은 급매 상품입니다.",
                attributes={
                    "platform_copies": {
                        "bunjang": {
                            "title": "[당일배송] 폴로 니트 급매",
                            "body": "오늘 급매 당일배송 특가\n실측 확인",
                        },
                        "band": {
                            "title": "급매 폴로 니트",
                            "body": "당일배송 바로 발송\n실측 확인",
                        },
                    }
                },
            )
            listings.create_listing(
                sku_id=sku.sku_id,
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                remote_listing_id="99887766",
                listing_status=ListingStatus.ACTIVE,
                listed_price_krw=39000,
            )

        svc = _DummyBunjangService(db)
        out = svc.strip_phrases_from_skus(
            None,
            ["당일배송", "급매"],
            clean_os=True,
            clean_bunjang=True,
            clean_band=True,
            mark_bunjang_dirty=True,
        )
        assert out["updated"] == 1
        assert out["bunjang_ready_sku_ids"] == [sku.sku_id]

        refreshed = repo.get_sku(sku.sku_id)
        assert refreshed is not None
        assert "당일배송" not in refreshed.title
        assert "급매" not in refreshed.title
        assert "폴로 랄프로렌 니트" in refreshed.title
        assert "당일배송" not in refreshed.description
        assert "급매" not in refreshed.description

        copies = refreshed.attributes["platform_copies"]
        assert "당일배송" not in copies["bunjang"]["title"]
        assert "급매" not in copies["bunjang"]["body"]
        assert "급매" not in copies["band"]["title"]
        assert "당일배송" not in copies["band"]["body"]

        dirty = refreshed.attributes["bunjang_dirty_fields"]
        assert "title" in dirty
        assert "description" in dirty
    finally:
        db.close()


def test_studio_workspace_and_matrix_have_pr38_controls_and_semaphore(
    tmp_path: Path,
) -> None:
    _app()
    db = _db(tmp_path)
    try:
        studio = StudioWorkspace(db, defer_initial_load=True)
        assert hasattr(studio, "analyze_and_cutout_button")
        assert "AI 분석+누끼" in studio.analyze_and_cutout_button.text()

        matrix = InventoryMatrixView(db, defer_initial_load=True)
        assert hasattr(matrix, "strip_phrases_button")
        assert "문구 일괄 정리" in matrix.strip_phrases_button.text()

        # Verify process-wide Bunjang price semaphore is active and acquirable
        assert _BUNJANG_PRICE_SEMAPHORE.acquire(blocking=False) is True
        _BUNJANG_PRICE_SEMAPHORE.release()
    finally:
        db.close()
