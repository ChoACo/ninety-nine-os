"""Unit tests for PR-40: Bunjang single-item instant upload (m.bunjang.co.kr/products/new)."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any

from PyQt6.QtWidgets import QApplication

from nnos.channels.base import PublishRequest
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.instant_upload import InstantUploadMixin
from nnos.channels.bunjang.selectors import BUNJANG_INSTANT_UPLOAD_URL
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.views.bunjang_studio_view import BunjangStudioView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.bunjang_service import BunjangServiceMixin

_APP: QApplication | None = None


def _app() -> QApplication:
    global _APP
    inst = QApplication.instance()
    if isinstance(inst, QApplication):
        _APP = inst
        return inst
    _APP = QApplication([])
    return _APP


def test_instant_upload_helpers_parse_pid_condition_and_tags() -> None:
    assert (
        InstantUploadMixin._extract_pid_from_url("https://m.bunjang.co.kr/products/412345678?ref=1")
        == "412345678"
    )
    assert InstantUploadMixin._extract_pid_from_url(BUNJANG_INSTANT_UPLOAD_URL) is None
    assert InstantUploadMixin._map_instant_condition("새상품") == "새 상품(미사용)"
    assert InstantUploadMixin._map_instant_condition("사용감 없음") == "사용감 없음"
    assert InstantUploadMixin._map_instant_condition("") == "사용감 적음"
    tags = InstantUploadMixin._normalize_instant_tags(
        "#빈티지, 자켓, 오버핏, 빈티지, 아우터, 매우긴태그이름초과테스트, 여섯번째"
    )
    assert tags == ["빈티지", "자켓", "오버핏", "아우터", "매우긴태그이름초과"]
    assert InstantUploadMixin._category_tokens("아우터/자켓", "남성") == [
        "남성의류",
        "아우터",
        "자켓",
    ]


class _FakeLocator:
    def __init__(self, on_click: Any = None, on_files: Any = None) -> None:
        self._on_click = on_click
        self._on_files = on_files
        self.first = self
        self.last = self

    def set_input_files(self, files: list[str]) -> None:
        if self._on_files is not None:
            self._on_files(files)

    def click(self) -> None:
        if self._on_click is not None:
            self._on_click()


class _FakeInstantPage:
    def __init__(self, redirect_url: str) -> None:
        self.url = BUNJANG_INSTANT_UPLOAD_URL
        self._redirect_url = redirect_url
        self.uploaded_files: list[str] = []
        self.form_payload: dict[str, Any] = {}
        self.submitted = False

    def goto(self, url: str) -> None:
        self.url = url

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def locator(self, selector: str) -> _FakeLocator:
        if "file" in selector:
            return _FakeLocator(on_files=lambda files: self.uploaded_files.extend(files))
        return _FakeLocator(on_click=self._do_submit)

    def _do_submit(self) -> None:
        self.submitted = True
        self.url = self._redirect_url

    def evaluate(self, _script: str, payload: dict[str, Any]) -> dict[str, bool]:
        self.form_payload = dict(payload)
        return {"title": True, "price": True, "description": True}


def test_publish_instant_submits_and_extracts_pid_from_redirect_url(tmp_path: Path) -> None:
    img = tmp_path / "01.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    with db.write_transaction():
        sku = SkuRepository(db).create_sku(
            sku_code="NN-INST-1",
            content_uid="uid-inst-1",
            title="[M] Nike 나이키 윈드브레이커 자켓",
            brand="Nike",
            category="아우터",
            base_list_price_krw=35000,
            description="깨끗한 컨디션입니다.",
            state=SkuState.ANALYZED,
        )

    fake_page = _FakeInstantPage("https://m.bunjang.co.kr/products/412345678")

    class _StubTransport:
        def register_role_tabs(self, _urls: Any) -> None:
            return None

        def acquire_session(self, _name: str) -> Any:
            return nullcontext()

        def acquire_role_page(
            self,
            _role: str,
            _url: str | None = None,
            *,
            navigate: bool = False,
        ) -> _FakeInstantPage:
            return fake_page

    class _StubAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._transport = _StubTransport()  # type: ignore[assignment]

    adapter = _StubAdapter()
    req = PublishRequest(
        sku=sku,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        price_krw=35000,
        media_paths=(img,),
        idempotency_key="instant:1",
        extra_payload={"bunjang_tags": ["나이키", "바람막이"]},
    )

    outcome = adapter.publish_instant(req, submit=True)
    assert outcome.succeeded is True
    assert outcome.verified is True
    assert outcome.listing_status == ListingStatus.ACTIVE
    assert outcome.remote_listing_id == "412345678"
    assert outcome.remote_url == "https://m.bunjang.co.kr/products/412345678"
    assert fake_page.submitted is True
    assert fake_page.uploaded_files == [str(img)]
    assert fake_page.form_payload["price"] == 35000
    assert fake_page.form_payload["tags"] == ["나이키", "바람막이"]


def test_publish_bunjang_instant_service_updates_ledger_and_transitions_sku(
    tmp_path: Path,
) -> None:
    img = tmp_path / "01.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    uow = LedgerUnitOfWork(db)

    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code="NN-INST-SVC",
            content_uid="uid-inst-svc",
            title="[L] Polo Ralph Lauren 셔츠",
            brand="Polo Ralph Lauren",
            category="셔츠",
            base_list_price_krw=29000,
            description="상태 좋습니다.",
            state=SkuState.ANALYZED,
        )
        sku_repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(img),
            original_sha256="deadbeef01",
            sort_order=0,
            is_primary=True,
        )

    fake_page = _FakeInstantPage("https://m.bunjang.co.kr/products/498765432")

    class _StubTransport:
        def register_role_tabs(self, _urls: Any) -> None:
            return None

        def acquire_session(self, _name: str) -> Any:
            return nullcontext()

        def acquire_role_page(
            self,
            _role: str,
            _url: str | None = None,
            *,
            navigate: bool = False,
        ) -> _FakeInstantPage:
            return fake_page

    class _StubAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._transport = _StubTransport()  # type: ignore[assignment]

    stub_adapter = _StubAdapter()

    class _StubRegistry:
        def list_by_channel(self, channel: ChannelCode) -> list[Any]:
            return [stub_adapter] if channel == ChannelCode.BUNJANG else []

    class _Harness(BunjangServiceMixin):
        def __init__(self) -> None:
            self.db = db
            self.unit_of_work = uow
            self.channel_registry = _StubRegistry()

    progress: list[tuple[int, int, str]] = []
    summary = _Harness().publish_bunjang_instant(
        [sku.sku_id],
        submit=True,
        progress_callback=lambda c, t, m: progress.append((c, t, m)),
    )

    assert "성공 1벌" in summary
    assert len(progress) == 2
    updated = sku_repo.get_sku(sku.sku_id)
    assert updated is not None
    assert updated.state == SkuState.LISTED
    assert updated.sku_code == "498765432"
    assert updated.attributes["bunjang_pid"] == "498765432"
    assert updated.attributes["bunjang_queue_status"] == "PUBLISHED"
    active_listings = [
        item
        for item in listing_repo.list_for_sku(sku.sku_id)
        if item.listing_status == ListingStatus.ACTIVE
    ]
    assert len(active_listings) == 1
    assert active_listings[0].remote_listing_id == "498765432"


def test_bunjang_studio_view_exposes_instant_upload_button(tmp_path: Path) -> None:
    _app()
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    view = BunjangStudioView(db, runtime=None, defer_initial_load=True)
    assert hasattr(view, "bunjang_instant_button")
    assert "즉시 올리기" in view.bunjang_instant_button.text()
