"""Integration coverage for immutable Bunjang manual-batch exports."""

from __future__ import annotations

import hashlib
from pathlib import Path

from openpyxl import load_workbook

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import MediaRole, ShotType, SkuState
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
        assert len(workbook_names) == expected_size
        for names in workbook_names:
            assert names
            assert all((images_dir / name).is_file() for name in names)

    first_workbook = result.batch_roots[0] / "bunjang_batch_01.xlsx"
    first_names = _image_names(first_workbook)
    assert Path(first_names[0][0]).name.startswith("01-cutout")
    assert "01.jpg" not in first_names[0]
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
