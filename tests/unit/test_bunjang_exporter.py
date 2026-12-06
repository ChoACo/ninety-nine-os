"""Contract tests for the official Bunjang 35-column workbook and staging."""

from __future__ import annotations

import re
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

from nnos.channels.base import PublishRequest
from nnos.channels.bunjang.exporter import (
    DATA_START_ROW,
    OFFICIAL_COLUMN_COUNT,
    export_bunjang_excel,
    stage_upload_bundle,
)
from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import ChannelCode, GenderTarget, MediaRole, ShotType, SkuState


def _sku() -> Sku:
    return Sku(
        sku_id="sku-test-1",
        sku_code="NN-TEST-001",
        content_uid="content-test-1",
        state=SkuState.ANALYZED,
        title="[기타] 테스트 맨투맨",
        category="남성의류 맨투맨",
        gender_target=GenderTarget.MEN,
        size="M",
        condition_grade="사용감 없음",
        description="상태 좋은 상품입니다.",
        base_list_price_krw=12500,
        attributes={"hashtags": ["빈티지", "#맨투맨"]},
    )


def _request(sku: Sku, images: tuple[Path, ...]) -> PublishRequest:
    return PublishRequest(
        sku=sku,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        price_krw=12500,
        media_paths=images,
        idempotency_key="test-key",
    )


def test_official_workbook_has_35_columns_and_sorted_ah_filenames(tmp_path: Path) -> None:
    from dataclasses import replace

    front = tmp_path / "front.jpg"
    detail = tmp_path / "detail.jpg"
    front.write_bytes(b"jpeg-front")
    detail.write_bytes(b"jpeg-detail")
    sku = replace(_sku(), description="상태\x01 좋은 상품입니다.")
    media = [
        SkuMedia(
            media_id="detail",
            sku_id=sku.sku_id,
            sort_order=2,
            shot_type=ShotType.DETAIL,
            original_path=str(detail),
            original_sha256="d" * 64,
        ),
        SkuMedia(
            media_id="front",
            sku_id=sku.sku_id,
            sort_order=1,
            shot_type=ShotType.FRONT,
            original_path=str(front),
            original_sha256="f" * 64,
            media_role=MediaRole.ORIGINAL,
            is_primary=True,
        ),
    ]
    destination = export_bunjang_excel(
        [sku],
        tmp_path / "official.xlsx",
        media_by_sku={sku.sku_id: media},
    )
    template = load_workbook(
        Path(__file__).parents[2] / "assets" / "catalogs" / "bunjang_template.xlsx",
        read_only=True,
        data_only=True,
    )
    workbook = load_workbook(destination, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        template_sheet = template.active
        assert [
            [sheet.cell(row, column).value for column in range(1, 36)] for row in range(1, 6)
        ] == [
            [template_sheet.cell(row, column).value for column in range(1, 36)]
            for row in range(1, 6)
        ]
        assert [sheet.cell(1, column).value for column in (1, 2, 34)] == [
            "상품명",
            "카테고리 ID",
            "이미지 파일명",
        ]
        assert sheet.max_column == 36  # Official file includes a trailing blank/template column.
        assert sheet.cell(DATA_START_ROW, 1).value == "[기타] 테스트 맨투맨"
        assert sheet.cell(DATA_START_ROW, 2).value == 320210500
        assert sheet.cell(DATA_START_ROW, 25).value == 12500
        assert sheet.cell(DATA_START_ROW, 34).value == "front.jpg,detail.jpg"
        tag_text = str(sheet.cell(DATA_START_ROW, 33).value)
        tags = tag_text.split()
        assert len(tags) == 5
        assert all(tag.startswith("#") and 1 <= len(tag[1:]) <= 9 for tag in tags)
        assert all(re.fullmatch(r"#[0-9A-Za-z가-힣]{1,9}", tag) for tag in tags)
        assert sheet.cell(DATA_START_ROW, 35).value == 1
        assert "\x01" not in str(sheet.cell(DATA_START_ROW, 24).value)
        assert len([sheet.cell(DATA_START_ROW, column).value for column in range(1, 36)]) == (
            OFFICIAL_COLUMN_COUNT
        )
    finally:
        workbook.close()
        template.close()
    with ZipFile(destination) as archive:
        assert "xl/sharedStrings.xml" in archive.namelist()
        assert b't="s"' in archive.read("xl/worksheets/sheet1.xml")


def test_overlong_category_path_title_is_safely_cleaned_in_export(tmp_path: Path) -> None:
    from dataclasses import replace

    sku = replace(
        _sku(),
        title=(
            "[130] 나이키 130사이즈 빈티지 윈드브레이커 "
            "아동복 > 아우터 > 바람막이/방풍자켓 더 긴 부가 설명"
        ),
    )
    workbook_path = export_bunjang_excel([sku], tmp_path / "clean-title.xlsx")
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        title = str(workbook.active.cell(DATA_START_ROW, 1).value)
        assert len(title) <= 40
        assert ">" not in title
        assert "130사이즈" not in title
        assert title.count("130") == 1
    finally:
        workbook.close()


def test_export_folds_legacy_latin_diacritics_in_title_description_and_tags(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    sku = replace(
        _sku(),
        title="agnès b. striped knit",
        brand="agnès b.",
        description="Hermès · Chloé · Maison Kitsuné 상세 설명입니다.",
        attributes={"hashtags": ["café"]},
    )
    workbook_path = export_bunjang_excel([sku], tmp_path / "latin-fold.xlsx")
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        assert sheet.cell(DATA_START_ROW, 1).value == "agnes b. striped knit"
        assert sheet.cell(DATA_START_ROW, 24).value == (
            "Hermes · Chloe · Maison Kitsune 상세 설명입니다."
        )
        tags = str(sheet.cell(DATA_START_ROW, 33).value)
        assert "agnesb" in tags
        assert "cafe" in tags
    finally:
        workbook.close()


def test_stage_bundle_copies_files_and_ah_exactly_matches_staging(tmp_path: Path) -> None:
    source_dir = tmp_path / "originals"
    source_dir.mkdir()
    first = source_dir / "front.jpg"
    second = source_dir / "detail.png"
    first.write_bytes(b"front-original")
    second.write_bytes(b"detail-original")
    before = {path.name: path.read_bytes() for path in (first, second)}
    bundle = stage_upload_bundle(
        [_request(_sku(), (first, second))],
        output_root=tmp_path / "prepared",
    )
    workbook = load_workbook(bundle.excel_path, read_only=True, data_only=True)
    try:
        ah_names = {
            name.strip()
            for name in str(workbook.active.cell(DATA_START_ROW, 34).value).split(",")
            if name.strip()
        }
    finally:
        workbook.close()
    assert ah_names == {path.name for path in bundle.image_paths}
    assert {path.name: path.read_bytes() for path in (first, second)} == before
    assert all(path.parent == bundle.root / "images" for path in bundle.image_paths)
    assert len(bundle.skus[0].attributes["hashtags"]) == 5


def test_studio_shadow_front_is_first_exported_image_even_if_original_is_primary(
    tmp_path: Path,
) -> None:
    original = tmp_path / "front-original.jpg"
    shadow = tmp_path / "front-studio.jpg"
    detail = tmp_path / "detail.jpg"
    for path in (original, shadow, detail):
        path.write_bytes(path.name.encode())
    sku = _sku()
    media = (
        SkuMedia(
            media_id="original-front",
            sku_id=sku.sku_id,
            sort_order=0,
            shot_type=ShotType.FRONT,
            original_path=str(original),
            original_sha256="a" * 64,
            is_primary=True,
        ),
        SkuMedia(
            media_id="studio-front",
            sku_id=sku.sku_id,
            sort_order=10,
            shot_type=ShotType.FRONT,
            original_path=str(shadow),
            original_sha256="b" * 64,
            media_role=MediaRole.STUDIO_SHADOW,
            studio_path=str(shadow),
        ),
        SkuMedia(
            media_id="detail",
            sku_id=sku.sku_id,
            sort_order=1,
            shot_type=ShotType.DETAIL,
            original_path=str(detail),
            original_sha256="c" * 64,
        ),
    )

    bundle = stage_upload_bundle(
        [_request(sku, (original, shadow, detail))],
        output_root=tmp_path / "stage",
        media_by_sku={sku.sku_id: media},
    )

    assert bundle.image_paths[0].name.endswith("_01.jpg")
    assert bundle.image_paths[1].name.endswith("_02.jpg")
    assert [path.read_bytes() for path in bundle.image_paths] == [
        shadow.read_bytes(),
        detail.read_bytes(),
    ]
    workbook = load_workbook(bundle.excel_path, read_only=True, data_only=True)
    try:
        names = [
            name.strip()
            for name in str(workbook.active.cell(DATA_START_ROW, 34).value).split(",")
        ]
    finally:
        workbook.close()
    assert names == [path.name for path in bundle.image_paths]


def test_request_with_raw_original_path_still_exports_matching_cutout(
    tmp_path: Path,
) -> None:
    original = tmp_path / "front-original.jpg"
    shadow = tmp_path / "front-studio.jpg"
    detail = tmp_path / "detail.jpg"
    for path in (original, shadow, detail):
        path.write_bytes(path.name.encode())
    sku = _sku()
    media = (
        SkuMedia(
            media_id="original-front",
            sku_id=sku.sku_id,
            sort_order=0,
            shot_type=ShotType.FRONT,
            original_path=str(original),
            original_sha256="a" * 64,
            is_primary=True,
        ),
        SkuMedia(
            media_id="studio-front",
            sku_id=sku.sku_id,
            sort_order=0,
            shot_type=ShotType.FRONT,
            original_path=str(shadow),
            original_sha256="b" * 64,
            media_role=MediaRole.STUDIO_SHADOW,
            studio_path=str(shadow),
        ),
        SkuMedia(
            media_id="detail",
            sku_id=sku.sku_id,
            sort_order=1,
            shot_type=ShotType.DETAIL,
            original_path=str(detail),
            original_sha256="c" * 64,
        ),
    )

    bundle = stage_upload_bundle(
        [_request(sku, (original, detail))],
        output_root=tmp_path / "stage",
        media_by_sku={sku.sku_id: media},
    )

    assert bundle.image_paths[0].name.endswith("_01.jpg")
    assert [path.read_bytes() for path in bundle.image_paths] == [
        shadow.read_bytes(),
        detail.read_bytes(),
    ]


def test_etc_only_upload_preserves_order_with_cutout_in_primary_slot(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.jpg"
    second = tmp_path / "second.jpg"
    third = tmp_path / "third.jpg"
    shadow = tmp_path / "first-studio.jpg"
    for path in (first, second, third, shadow):
        path.write_bytes(path.name.encode())
    sku = _sku()
    media = (
        SkuMedia(
            media_id="first",
            sku_id=sku.sku_id,
            sort_order=5,
            shot_type=ShotType.ETC,
            original_path=str(first),
            original_sha256="a" * 64,
            is_primary=True,
        ),
        SkuMedia(
            media_id="second",
            sku_id=sku.sku_id,
            sort_order=2,
            shot_type=ShotType.ETC,
            original_path=str(second),
            original_sha256="b" * 64,
        ),
        SkuMedia(
            media_id="third",
            sku_id=sku.sku_id,
            sort_order=7,
            shot_type=ShotType.ETC,
            original_path=str(third),
            original_sha256="c" * 64,
        ),
        SkuMedia(
            media_id="studio",
            sku_id=sku.sku_id,
            sort_order=5,
            shot_type=ShotType.ETC,
            original_path=str(shadow),
            original_sha256="d" * 64,
            media_role=MediaRole.STUDIO_SHADOW,
            studio_path=str(shadow),
        ),
    )

    bundle = stage_upload_bundle(
        [_request(sku, (shadow, second, third))],
        output_root=tmp_path / "stage",
        media_by_sku={sku.sku_id: media},
    )

    assert [path.read_bytes() for path in bundle.image_paths] == [
        shadow.read_bytes(),
        second.read_bytes(),
        third.read_bytes(),
    ]
    assert first.name not in {path.name for path in bundle.image_paths}


def test_staged_file_name_collision_is_resolved_without_overwriting(tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    first, second = a / "same.jpg", b / "same.jpg"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    bundle = stage_upload_bundle(
        [_request(_sku(), (first, second))],
        output_root=tmp_path / "prepared",
    )
    assert len({path.name for path in bundle.image_paths}) == 2


def test_non_clothing_category_removes_leading_etc_title_marker(tmp_path: Path) -> None:
    image = tmp_path / "bag.jpg"
    image.write_bytes(b"jpeg")
    sku = Sku(
        sku_id="sku-bag",
        sku_code="NN-BAG-001",
        content_uid="content-bag",
        state=SkuState.ANALYZED,
        title="[기타] 가방",
        category="가방",
        gender_target=GenderTarget.MEN,
        size="기타",
        description="상태 좋은 가방입니다.",
        base_list_price_krw=500,
    )
    workbook_path = export_bunjang_excel(
        [sku],
        tmp_path / "bag.xlsx",
        media_paths_by_sku={sku.sku_id: [image]},
    )
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        assert workbook.active.cell(DATA_START_ROW, 1).value == "가방"
        assert "사이즈: 기타" not in str(workbook.active.cell(DATA_START_ROW, 24).value)
    finally:
        workbook.close()
