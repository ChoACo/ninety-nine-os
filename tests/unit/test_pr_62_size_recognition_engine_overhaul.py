"""PR-62: Precision overhaul of Band Studio and OS core AI size recognition."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nnos.domain.enums import MediaRole, ShotType, SkuState
from nnos.gpu.tag_ocr import LocalTagOcrEngine, parse_tag_ocr
from nnos.intelligence.openrouter_client import select_vision_image_indices
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.band_studio_ai import analyze_band_studio_skus

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_select_vision_image_indices_always_includes_neck_and_care_tags() -> None:
    shots = [
        "FRONT",       # 0
        "BACK",        # 1
        "UPPER",       # 2
        "DETAIL",      # 3
        "TAG",         # 4 (neck tag)
        "CARE_LABEL",  # 5 (care/size tag)
        "TAG",         # 6 (secondary size tag)
        "ETC",         # 7
    ]
    # Even under tight limit=4 or limit=5, FRONT + TAG + CARE_LABEL MUST be selected!
    idx4 = select_vision_image_indices(shots, limit=4)
    assert 0 in idx4
    assert 4 in idx4
    assert 5 in idx4

    idx5 = select_vision_image_indices(shots, limit=5)
    assert {0, 4, 5}.issubset(set(idx5))

    # Under limit=6, both primary TAG/CARE_LABEL are guaranteed included
    idx6 = select_vision_image_indices(shots, limit=6)
    assert {0, 4, 5}.issubset(set(idx6))


def test_parse_tag_ocr_rejects_fabric_percentages_temps_years_and_phones() -> None:
    noisy = (
        "면 100% / 폴리에스터 65% / 나일론 35%\n"
        "물세탁 30℃ / 40도 이하 중성세제\n"
        "제조년월 2023-08 / A/S 02-123-4567\n"
        "S/S 2024 / F/W 컬렉션 / GB18401-2010 C"
    )
    assert parse_tag_ocr(noisy).ocr_sizes == ()

    labeled = "면 100% / 물세탁 30도 / SIZE: 95 / 폴리에스터 50%"
    assert parse_tag_ocr(labeled).ocr_sizes == ("95",)

    shoes = "日本製\nMEXICO 66 NM\n1183C522-200\n270mm\n울 80% 캐시미어 20%"
    assert parse_tag_ocr(shoes).ocr_sizes == ("270mm",)

    denim = "100% COTTON / W32 L30 / 30℃ WASH"
    assert parse_tag_ocr(denim).ocr_sizes == ("W32 L30",)

    kids = "면 100% / 호칭: 110호 / 30도 물세탁"
    assert parse_tag_ocr(kids).ocr_sizes == ("110호",)


def test_local_tag_ocr_scans_tail_photos_first_when_unclassified(tmp_path: Path) -> None:
    scanned_names: list[str] = []

    class _FakeBackend:
        def recognize(self, _arr: Any) -> list[Any]:
            return []

    engine = LocalTagOcrEngine(backend=_FakeBackend())
    paths: list[Path] = []
    for idx in range(8):
        p = tmp_path / f"photo_{idx + 1}.png"
        p.write_bytes(_TINY_PNG)
        paths.append(p)

    orig_open = engine._backend.recognize

    def _spy(arr: Any) -> list[Any]:
        return orig_open(arr)

    # Spy via shot_types all UNKNOWN: tail photos (8, 7, 6, 5, 4, 3) must be scanned first
    ordered_input = list(paths)
    shot_map = {str(p): "UNKNOWN" for p in ordered_input}

    import nnos.gpu.tag_ocr as tag_ocr_mod

    real_open = tag_ocr_mod.Image.open

    def _tracking_open(fp: Any, *args: Any, **kwargs: Any) -> Any:
        scanned_names.append(Path(fp).name)
        return real_open(fp, *args, **kwargs)

    tag_ocr_mod.Image.open = _tracking_open  # type: ignore[assignment]
    try:
        engine.scan(ordered_input, shot_types=shot_map)
    finally:
        tag_ocr_mod.Image.open = real_open  # type: ignore[assignment]

    assert scanned_names[:2] == ["photo_8.png", "photo_7.png"]
    assert "photo_6.png" in scanned_names


def test_band_studio_ai_classifies_before_ocr_and_blocks_guessed_sizes(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "pr62.sqlite3")
    db.migrate()
    repo = SkuRepository(db)

    p_front = tmp_path / "01_front.png"
    p_tag = tmp_path / "06_tag.png"
    p_front.write_bytes(_TINY_PNG)
    p_tag.write_bytes(_TINY_PNG)

    sku_guess = repo.create_sku(
        sku_code="NN-GUESS-SIZE",
        content_uid="uid-guess-size",
        title="IMG_001",
        state=SkuState.PHOTOGRAPHED,
    )
    sku_ocr_rescue = repo.create_sku(
        sku_code="NN-OCR-RESCUE",
        content_uid="uid-ocr-rescue",
        title="IMG_002",
        state=SkuState.PHOTOGRAPHED,
    )
    for sku in (sku_guess, sku_ocr_rescue):
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(p_front),
            original_sha256=f"sha-f-{sku.sku_id}",
            media_role=MediaRole.ORIGINAL,
            shot_type=ShotType.UNKNOWN,
            sort_order=0,
            is_primary=True,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(p_tag),
            original_sha256=f"sha-t-{sku.sku_id}",
            media_role=MediaRole.ORIGINAL,
            shot_type=ShotType.UNKNOWN,
            sort_order=1,
            is_primary=False,
        )

    events: list[str] = []
    ocr_call_idx = 0

    class _FakeOcr:
        def scan(self, _paths: list[str], **_kwargs: Any) -> Any:
            nonlocal ocr_call_idx
            ocr_call_idx += 1
            events.append("ocr")
            if ocr_call_idx == 1:
                # Only care instructions (100% cotton, 30C) -> NO real size!
                return parse_tag_ocr("면 100% 물세탁 30℃")
            return parse_tag_ocr("면 100% SIZE 105")

    vision_call_idx = 0

    class _FakeClient:
        def call_role(self, _role: str, _prompt: str, **_kwargs: Any) -> Any:
            nonlocal vision_call_idx
            vision_call_idx += 1
            if vision_call_idx == 1:
                # AI tried to GUESS size='M' without tag provenance!
                return SimpleNamespace(
                    data={
                        "brand": "ZARA",
                        "category": "상의 > 맨투맨",
                        "size": "M",
                        "size_source": "none",
                        "gender_target": "WOMEN",
                        "title": "ZARA 크루넥 맨투맨",
                        "features": "크루넥",
                    }
                )
            return SimpleNamespace(
                data={
                    "brand": "나이키",
                    "category": "아우터 > 패딩",
                    "size": "확인 필요",
                    "size_source": "none",
                    "gender_target": "MEN",
                    "title": "나이키 숏패딩",
                    "features": "숏패딩",
                }
            )

    def _classify(paths: list[Path]) -> dict[str, str]:
        events.append("classify")
        return {
            str(p): ("TAG" if "06_tag" in p.name else "FRONT")
            for p in paths
        }

    runtime = SimpleNamespace(
        db=db,
        openrouter_client=_FakeClient(),
        _get_local_tag_ocr_engine=lambda: _FakeOcr(),
        _classify_studio_shots=_classify,
    )

    analyze_band_studio_skus(
        runtime,
        (sku_guess.sku_id, sku_ocr_rescue.sku_id),
        force_refresh=True,
    )

    # Shot classification MUST execute BEFORE OCR!
    assert events[0] == "classify"
    assert events[1] == "ocr"

    # Guessed size without tag provenance MUST fail closed to '확인 필요'
    saved_guess = repo.get_sku(sku_guess.sku_id)
    assert saved_guess is not None
    assert saved_guess.size == "확인 필요"

    # Clean OCR 'SIZE 105' rescues size cleanly (NOT '100' from '면 100%')
    saved_rescue = repo.get_sku(sku_ocr_rescue.sku_id)
    assert saved_rescue is not None
    assert saved_rescue.size == "105"
    assert saved_rescue.title.startswith("[105] 나이키")
    db.close()
