"""Integration coverage for immutable Bunjang manual-batch exports."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from openpyxl import load_workbook

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import MediaRole, ShotType, SkuState
from nnos.domain.media_order import effective_media
from nnos.ledger.sku_repo import SkuRepository


def _runtime(db: object) -> NnosRuntime:
    runtime = object.__new__(NnosRuntime)
    runtime.db = db  # type: ignore[assignment]
    return runtime


def _add_sku(
    repository: SkuRepository,
    tmp_path: Path,
    index: int,
    *,
    with_cutout: bool = False,
    ready: bool = True,
) -> tuple[str, dict[Path, bytes]]:
    sku = repository.create_sku(
        sku_id=f"manual-batch-{index}",
        sku_code=f"NN-MANUAL-{index:03d}",
        content_uid=f"manual-batch-content-{index}",
        state=SkuState.PHOTOGRAPHED if index % 2 else SkuState.ANALYZED,
        title=f"기본 상품명 {index} 을 길게 입력해 40자 내 정제 확인",
        category="남성의류 맨투맨" if ready else "미분류",
        size="M",
        condition_grade="사용감 없음",
        description="사진으로 상태를 확인할 수 있는 상품 설명입니다.",
        base_list_price_krw=12_500,
    )
    assets = tmp_path / f"source-{index}"
    assets.mkdir()
    front = assets / "01.jpg"
    detail = assets / "02.jpg"
    front.write_bytes(f"front original {index}".encode())
    detail.write_bytes(f"detail original {index}".encode())
    repository.add_media(
        sku_id=sku.sku_id,
        media_id=f"front-original-{index}",
        original_path=str(front),
        original_sha256=hashlib.sha256(front.read_bytes()).hexdigest(),
        shot_type=ShotType.FRONT,
        sort_order=0,
        is_primary=True,
    )
    repository.add_media(
        sku_id=sku.sku_id,
        media_id=f"detail-{index}",
        original_path=str(detail),
        original_sha256=hashlib.sha256(detail.read_bytes()).hexdigest(),
        shot_type=ShotType.DETAIL,
        sort_order=1,
    )
    sources = {front: front.read_bytes(), detail: detail.read_bytes()}
    if with_cutout:
        cutout = assets / "01-cutout.jpg"
        cutout.write_bytes(f"studio cutout {index}".encode())
        repository.add_media(
            sku_id=sku.sku_id,
            media_id=f"front-cutout-{index}",
            original_path=str(cutout),
            original_sha256=hashlib.sha256(cutout.read_bytes()).hexdigest(),
            media_role=MediaRole.STUDIO_SHADOW,
            shot_type=ShotType.FRONT,
            sort_order=2,
            studio_path=str(cutout),
        )
        sources[cutout] = cutout.read_bytes()
    return sku.sku_id, sources


def _image_names(workbook_path: Path) -> list[list[str]]:
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        return [
            [
                name.strip()
                for name in str(sheet.cell(row, 34).value or "").split(",")
                if name.strip()
            ]
            for row in range(6, sheet.max_row + 1)
        ]
    finally:
        workbook.close()


def test_manual_batch_export_splits_workbooks_and_matches_images(
    ledger_db: object, tmp_path: Path
) -> None:
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku_ids: list[str] = []
    source_bytes: dict[Path, bytes] = {}
    for index in range(5):
        sku_id, sources = _add_sku(
            repository, tmp_path, index, with_cutout=index == 0
        )
        sku_ids.append(sku_id)
        source_bytes.update(sources)
    missing_id, _ = _add_sku(repository, tmp_path, 99, ready=False)
    states_before = {sku_id: repository.get_sku(sku_id).state for sku_id in sku_ids}  # type: ignore[union-attr]
    media_before = {sku_id: repository.list_media(sku_id) for sku_id in sku_ids}

    result = _runtime(ledger_db).export_bunjang_manual_batches(
        [*sku_ids, missing_id], tmp_path / "manual-export", batch_size=2
    )

    assert len(result.batch_roots) == 3
    assert [path.name for path in result.batch_roots] == [
        "batch_01_001-002",
        "batch_02_003-004",
        "batch_03_005-005",
    ]
    assert result.exported_sku_ids == tuple(sku_ids)
    assert len(result.skipped) == 1
    assert result.skipped[0][0] == "NN-MANUAL-099"
    expected_batch_sizes = (2, 2, 1)
    for batch_root, expected_size in zip(
        result.batch_roots, expected_batch_sizes, strict=True
    ):
        workbooks = list(batch_root.glob("*.xlsx"))
        images_dir = batch_root / "images"
        assert len(workbooks) == 1
        assert images_dir.is_dir()
        workbook_names = _image_names(workbooks[0])
        workbook = load_workbook(workbooks[0], read_only=True, data_only=True)
        try:
            tag_rows = [
                str(workbook.active.cell(row, 33).value or "").split()
                for row in range(6, workbook.active.max_row + 1)
            ]
        finally:
            workbook.close()
        assert len(workbook_names) == expected_size
        assert len(tag_rows) == expected_size
        assert all(
            len(tags) == 5
            and all(re.fullmatch(r"#[0-9A-Za-z가-힣]{1,9}", tag) for tag in tags)
            for tags in tag_rows
        )
        for names in workbook_names:
            assert names
            assert all((images_dir / name).is_file() for name in names)

    first_workbook = result.batch_roots[0] / "bunjang_batch_01.xlsx"
    first_names = _image_names(first_workbook)
    first_images_dir = result.batch_roots[0] / "images"
    assert first_names[0][0].endswith("_01.jpg")
    assert (first_images_dir / first_names[0][0]).read_bytes() == source_bytes[
        tmp_path / "source-0" / "01-cutout.jpg"
    ]
    assert (first_images_dir / first_names[0][0]).read_bytes() != source_bytes[
        tmp_path / "source-0" / "01.jpg"
    ]
    for path, before in source_bytes.items():
        assert path.read_bytes() == before
    assert {sku_id: repository.get_sku(sku_id).state for sku_id in sku_ids} == states_before  # type: ignore[union-attr]
    assert {sku_id: repository.list_media(sku_id) for sku_id in sku_ids} == media_before


def test_manual_batch_export_names_every_image_uniquely_per_batch(
    ledger_db: object, tmp_path: Path
) -> None:
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku_ids = [_add_sku(repository, tmp_path, index)[0] for index in range(3)]
    result = _runtime(ledger_db).export_bunjang_manual_batches(
        sku_ids, tmp_path / "unique-export", batch_size=3
    )
    image_names = _image_names(result.batch_roots[0] / "bunjang_batch_01.xlsx")
    flattened = [name for row in image_names for name in row]
    assert len(flattened) == len(set(flattened))
    assert all((result.batch_roots[0] / "images" / name).is_file() for name in flattened)


def test_manual_batch_export_preserves_filmstrip_cutout_order(
    ledger_db: object, tmp_path: Path
) -> None:
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = repository.create_sku(
        sku_id="filmstrip-order-test",
        sku_code="NN-FILMSTRIP-001",
        content_uid="filmstrip-order-content",
        state=SkuState.ANALYZED,
        title="필름스트립 사진 순서 확인 상품",
        category="남성의류 맨투맨",
        size="M",
        condition_grade="사용감 없음",
        description="사진 순서를 확인하기 위한 충분한 상품 설명입니다.",
        base_list_price_krw=15_000,
    )
    media_specs = (
        ("front-original", "front-original.jpg", ShotType.FRONT, MediaRole.ORIGINAL, 0),
        ("back-original", "back-original.jpg", ShotType.BACK, MediaRole.ORIGINAL, 1),
        ("front-cutout", "front-cutout.jpg", ShotType.FRONT, MediaRole.STUDIO_SHADOW, 0),
        ("back-cutout", "back-cutout.jpg", ShotType.BACK, MediaRole.STUDIO_SHADOW, 1),
        ("upper", "upper.jpg", ShotType.UPPER, MediaRole.ORIGINAL, 2),
        ("tag", "tag.jpg", ShotType.TAG, MediaRole.ORIGINAL, 3),
        ("care", "care.jpg", ShotType.CARE_LABEL, MediaRole.ORIGINAL, 4),
    )
    expected_content = [
        b"front cutout bytes",
        b"back cutout bytes",
        b"upper photo bytes",
        b"tag photo bytes",
        b"care photo bytes",
    ]
    image_bytes = {
        "front-original": b"front raw bytes",
        "back-original": b"back raw bytes",
        "front-cutout": expected_content[0],
        "back-cutout": expected_content[1],
        "upper": expected_content[2],
        "tag": expected_content[3],
        "care": expected_content[4],
    }
    for media_id, filename, shot_type, role, sort_order in media_specs:
        source = tmp_path / filename
        source.write_bytes(image_bytes[media_id])
        repository.add_media(
            sku_id=sku.sku_id,
            media_id=media_id,
            original_path=str(source),
            original_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            shot_type=shot_type,
            media_role=role,
            sort_order=sort_order,
            is_primary=media_id == "front-original",
            studio_path=str(source) if role == MediaRole.STUDIO_SHADOW else None,
        )

    filmstrip_media = effective_media(
        repository.list_media(sku.sku_id), preserve_order=True
    )
    assert [Path(item.original_path).name for item in filmstrip_media] == [
        "front-cutout.jpg",
        "back-cutout.jpg",
        "upper.jpg",
        "tag.jpg",
        "care.jpg",
    ]
    result = _runtime(ledger_db).export_bunjang_manual_batches(
        [sku.sku_id], tmp_path / "filmstrip-export"
    )

    workbook_path = result.batch_roots[0] / "bunjang_batch_01.xlsx"
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        image_cell = str(workbook.active.cell(6, 34).value)
    finally:
        workbook.close()
    filenames = image_cell.split(",")
    image_directory = result.batch_roots[0] / "images"
    assert [Path(name).suffix for name in filenames] == [".jpg"] * 5
    assert [name[-7:-4] for name in filenames] == ["_01", "_02", "_03", "_04", "_05"]
    assert sorted(path.name for path in image_directory.iterdir()) == filenames
    assert [(image_directory / name).read_bytes() for name in filenames] == expected_content
