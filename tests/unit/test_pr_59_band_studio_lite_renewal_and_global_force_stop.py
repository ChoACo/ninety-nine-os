"""PR-59: Band Studio ultra-lightweight renewal, no-brand stripping, and global force-stop."""

from __future__ import annotations

import ast
import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nnos.channels.band.post_content import (
    band_post_body,
    clean_band_title,
    is_no_brand,
    strip_no_brand_from_band_title,
)
from nnos.domain.enums import GenderTarget, MediaRole, ShotType, SkuState
from nnos.gpu.tag_ocr import parse_tag_ocr
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.band_studio_ai import (
    analyze_band_studio_skus,
    build_band_studio_title,
    compute_band_fixed_price_krw,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_no_brand_detection_and_title_stripping() -> None:
    tokens = (
        "노브랜드",
        "NO BRAND",
        "nobrand",
        "Unbranded",
        "무브랜드",
        "브랜드 미상",
        "unknown",
    )
    for token in tokens:
        assert is_no_brand(token) is True
    assert is_no_brand("BEBE DE PINO") is False
    assert is_no_brand("나이키") is False

    raw_title = "[L] 노브랜드 여성 롱패딩 색 후드 퍼 탈부착 가능 아우터"
    cleaned = strip_no_brand_from_band_title(raw_title)
    assert "노브랜드" not in cleaned
    assert cleaned.startswith("[L] 여성 롱패딩")

    assert clean_band_title("[S] NO BRAND 여성 트위드 자켓") == "[S] 여성 트위드 자켓"
    fake_sku = SimpleNamespace(
        title="[L] 노브랜드 여성 롱패딩 후드 퍼",
        attributes={},
    )
    body = band_post_body(fake_sku, 10_000)
    assert body == "[L] 여성 롱패딩 후드 퍼\n10,000"
    assert "노브랜드" not in body


def test_band_fixed_price_and_title_builder() -> None:
    price_pad, reason_pad = compute_band_fixed_price_krw(
        SimpleNamespace(category="아우터 > 패딩/점퍼 > 롱패딩", title="여성 롱패딩 후드 퍼")
    )
    assert price_pad == 10_000
    assert "10,000" in reason_pad

    price_coat, _ = compute_band_fixed_price_krw(
        SimpleNamespace(category="아우터 > 코트", title="울 더블 코트")
    )
    assert price_coat == 10_000

    price_general, reason_general = compute_band_fixed_price_krw(
        SimpleNamespace(category="상의 > 맨투맨/스웨트셔츠", title="코튼 크루넥 맨투맨")
    )
    assert price_general == 5_000
    assert "5,000" in reason_general

    assert (
        build_band_studio_title(
            raw_title="노브랜드 여성 롱패딩 후드 퍼 탈부착",
            size="L",
            brand="노브랜드",
            category="아우터 > 패딩/점퍼 > 롱패딩",
            features="후드 퍼 탈부착",
            gender_target=GenderTarget.WOMEN,
        )
        == "[L] 여성 롱패딩 후드 퍼 탈부착"
    )
    assert (
        build_band_studio_title(
            raw_title="BEBE DE PINO 베베드피노 플라워 원피스",
            size="110",
            brand="BEBE DE PINO",
            category="아동복 > 원피스",
            features="플라워",
            gender_target=GenderTarget.KIDS,
        )
        == "[110] BEBE DE PINO 베베드피노 플라워 원피스"
    )


def test_analyze_band_studio_skus_skips_market_pricing_and_description(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "band_lite.sqlite3")
    db.migrate()
    repo = SkuRepository(db)

    front_img = tmp_path / "front.png"
    tag_img = tmp_path / "tag.png"
    front_img.write_bytes(_TINY_PNG)
    tag_img.write_bytes(_TINY_PNG)

    pad_sku = repo.create_sku(
        sku_code="NN-BAND-PAD",
        content_uid="uid-band-pad-1",
        title="IMG_001",
        state=SkuState.PHOTOGRAPHED,
    )
    kids_sku = repo.create_sku(
        sku_code="NN-BAND-KIDS",
        content_uid="uid-band-kids-1",
        title="IMG_002",
        state=SkuState.PHOTOGRAPHED,
    )
    for sku in (pad_sku, kids_sku):
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(front_img),
            original_sha256=f"sha-front-{sku.sku_id}",
            media_role=MediaRole.ORIGINAL,
            shot_type=ShotType.FRONT,
            sort_order=0,
            is_primary=True,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(tag_img),
            original_sha256=f"sha-tag-{sku.sku_id}",
            media_role=MediaRole.ORIGINAL,
            shot_type=ShotType.CARE_LABEL,
            sort_order=1,
            is_primary=False,
        )

    vision_calls: list[dict[str, Any]] = []
    ocr_calls: list[list[str]] = []
    market_pricing_called = False

    class _FakeOcr:
        def scan(self, paths: list[str], **_kwargs: Any) -> Any:
            ocr_calls.append(list(paths))
            return parse_tag_ocr("SIZE L 100% POLYESTER")

    class _FakeOpenRouterClient:
        def call_role(self, role: str, prompt: str, **kwargs: Any) -> Any:
            vision_calls.append({"role": role, "prompt": prompt, "kwargs": kwargs})
            if len(vision_calls) == 1:
                return SimpleNamespace(
                    data={
                        "brand": "노브랜드",
                        "category": "아우터 > 패딩/점퍼 > 롱패딩",
                        "size": "L",
                        "size_source": "neck_tag",
                        "gender_target": "WOMEN",
                        "title": "노브랜드 여성 롱패딩 후드 퍼 탈부착",
                        "features": "후드 퍼 탈부착",
                    }
                )
            return SimpleNamespace(
                data={
                    "brand": "BEBE DE PINO",
                    "category": "원피스",
                    "size": "110",
                    "size_source": "neck_tag",
                    "gender_target": "WOMEN",
                    "title": "BEBE DE PINO 베베드피노 플라워 원피스",
                    "features": "플라워",
                }
            )

    def _forbidden_market_search(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal market_pricing_called
        market_pricing_called = True
        raise AssertionError("Band Studio lite analysis must never call market price search!")

    fake_runtime = SimpleNamespace(
        db=db,
        openrouter_client=_FakeOpenRouterClient(),
        _get_local_tag_ocr_engine=lambda: _FakeOcr(),
        _search_market_prices=_forbidden_market_search,
    )

    updated = analyze_band_studio_skus(
        fake_runtime,
        (pad_sku.sku_id, kids_sku.sku_id),
        force_refresh=True,
    )
    assert updated == (pad_sku.sku_id, kids_sku.sku_id)
    assert market_pricing_called is False
    assert len(ocr_calls) == 2
    assert len(vision_calls) == 2
    assert all(
        call["kwargs"].get("extra_cache_context") == {"band_studio_lite": True}
        for call in vision_calls
    )

    saved_pad = repo.get_sku(pad_sku.sku_id)
    assert saved_pad is not None
    assert "노브랜드" not in saved_pad.title
    assert saved_pad.title == "[L] 여성 롱패딩 후드 퍼 탈부착"
    assert saved_pad.brand == ""
    assert saved_pad.base_list_price_krw == 10_000
    assert saved_pad.band_list_price_krw == 10_000
    assert saved_pad.description == ""
    assert saved_pad.gender_target == GenderTarget.WOMEN
    assert saved_pad.state == SkuState.READY

    saved_kids = repo.get_sku(kids_sku.sku_id)
    assert saved_kids is not None
    assert saved_kids.base_list_price_krw == 5_000
    assert saved_kids.band_list_price_krw == 5_000
    assert saved_kids.description == ""
    assert saved_kids.gender_target == GenderTarget.KIDS
    assert saved_kids.title.startswith("[110] BEBE DE PINO")
    db.close()


def test_band_studio_renewal_and_global_force_stop_wiring() -> None:
    app_src = (
        (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
        + "\n"
        + (REPO_ROOT / "src/nnos/hud/app_navigation_mixin.py").read_text(encoding="utf-8")
    )
    studio_src = (
        (REPO_ROOT / "src/nnos/hud/views/studio_workspace.py").read_text(encoding="utf-8")
        + "\n"
        + (REPO_ROOT / "src/nnos/hud/views/studio/panel_builders_mixin.py").read_text(
            encoding="utf-8"
        )
        + "\n"
        + (REPO_ROOT / "src/nnos/hud/views/studio/review_mixin.py").read_text(encoding="utf-8")
    )
    inv_src = (REPO_ROOT / "src/nnos/hud/views/inventory_matrix_view.py").read_text(
        encoding="utf-8"
    )
    cash_src = (REPO_ROOT / "src/nnos/hud/views/cashflow_liquidation_view.py").read_text(
        encoding="utf-8"
    )
    for src in (app_src, studio_src, inv_src, cash_src):
        ast.parse(src)

    # Band Studio independent wiring & removal of redundant Band detail subtab
    assert "analyze_band_studio_skus" in app_src
    assert "🟢 밴드 시작가 · 문구 · 예약 상세" not in app_src
    assert "self.band_studio_tabs" not in app_src
    assert "studio_view=self.band_intake_studio" in app_src

    # Global force-stop button in top master bar + cancel hooks across views
    assert "self.force_stop_button" in app_src
    assert "⏹ 작업 중지" in app_src
    assert "def _force_stop_active_tasks" in app_src
    assert "def cancel_running_task" in studio_src
    assert "def cancel_running_task" in inv_src
    assert "def cancel_running_task" in cash_src

    # Band Studio UI hides Bunjang-only clutter and adds live 2-line preview & fixed presets
    assert "self.band_post_preview" in studio_src
    assert "5천 (일반)" in studio_src
    assert "1만 (패딩·코트)" in studio_src
    assert "compute_band_fixed_price_krw" in studio_src
