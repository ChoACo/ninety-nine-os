"""Unit tests for PR-42: full multi-tab wiring, m.bunjang.co.kr ownership, and hardening."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nnos.bootstrap import build_runtime
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.instant_upload import InstantUploadMixin
from nnos.channels.bunjang.selectors import BUNJANG_INSTANT_UPLOAD_URL, BUNJANG_ROLE_URLS
from nnos.config import StorageConfig
from nnos.domain.enums import ChannelCode


def test_bootstrap_registers_bunjang_role_tabs_and_mobile_host(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    try:
        adapter = runtime.channel_registry.get(ChannelCode.BUNJANG, "default")
        transport = adapter.transport
        assert transport.is_owned_page_url("https://seller.bunjang.co.kr/proshop/feature/products")
        assert transport.is_owned_page_url(BUNJANG_INSTANT_UPLOAD_URL)
        assert set(transport._role_urls.keys()) == set(BUNJANG_ROLE_URLS.keys())  # noqa: SLF001
    finally:
        runtime.shutdown()


def test_proshop_role_tab_helper_uses_acquire_role_page_when_available() -> None:
    calls: list[tuple[str, str | None, bool]] = []

    class _FakePage:
        url = "https://seller.bunjang.co.kr/proshop/feature/products"

        def locator(self, _s: str) -> Any:
            return self

        def get_by_role(self, *_a: Any, **_k: Any) -> Any:
            return self

    class _RoleTransport:
        def acquire_role_page(
            self,
            role: str,
            target_url: str | None = None,
            *,
            navigate: bool = False,
        ) -> _FakePage:
            calls.append((role, target_url, navigate))
            return _FakePage()

    class _Harness(BunjangAdapter):
        def __init__(self) -> None:
            self._transport = _RoleTransport()  # type: ignore[assignment]

    page = _Harness()._acquire_role_page(
        "manage", "https://seller.bunjang.co.kr/proshop/feature/products"
    )
    assert page is not None
    assert calls == [("manage", "https://seller.bunjang.co.kr/proshop/feature/products", False)]


def test_instant_form_clicks_category_tokens_step_by_step_with_wait() -> None:
    waits: list[int] = []
    clicked_tokens: list[str] = []

    class _StepPage:
        def evaluate(self, _script: str, arg: Any) -> Any:
            if isinstance(arg, dict):
                return {"title": True, "price": True, "description": True}
            clicked_tokens.append(str(arg))
            return True

        def wait_for_timeout(self, ms: int) -> None:
            waits.append(ms)

    res = InstantUploadMixin._fill_instant_form(
        _StepPage(),
        title="나이키 윈드브레이커",
        price_krw=35000,
        description="깨끗합니다",
        condition_label="사용감 없음",
        tags=["나이키"],
        category_tokens=["남성의류", "아우터", "바람막이"],
    )
    assert res["category"] is True
    assert clicked_tokens == ["남성의류", "아우터", "바람막이"]
    assert waits == [200, 200, 200]
