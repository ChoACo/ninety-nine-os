from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from openpyxl import Workbook
from scripts.qa_bunjang_golden import ProductRecord, validate_product
from scripts.qa_bunjang_golden import main as qa_main

from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger import LedgerDatabase, LedgerUnitOfWork

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "qa_bunjang_golden.py"


def _make_db_product(
    uow: LedgerUnitOfWork, *, suffix: str, state: SkuState
) -> str:
    sku = uow.register_sku(
        sku_code=f"NN-QA-{suffix}",
        content_uid=f"qa-content-{suffix}",
        title=f"Vintage Coat {suffix}",
        brand="Ninety Nine",
        category="여성의류 코트",
        base_list_price_krw=20_000,
    )
    for next_state in (SkuState.PHOTOGRAPHED, SkuState.ANALYZED):
        uow.transition_sku_state(
            sku.sku_id,
            next_state,
            event_type=f"QA_{next_state.value}",
            actor="qa_test",
        )
    if state == SkuState.LISTED:
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.LISTED,
            event_type="QA_LISTED",
            actor="qa_test",
        )
        uow.upsert_channel_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            listed_price_krw=20_000,
            listing_status=ListingStatus.ACTIVE,
        )
    with uow.db.write_transaction() as conn:
        conn.execute(
            "UPDATE skus SET description = ? WHERE sku_id = ?;",
            ("[ STYLING ]\n니트와 함께 연출해 주세요.", sku.sku_id),
        )
    return sku.sku_id


def _write_workbook(
    path: Path,
    *,
    title: str,
    description: str,
    price: int,
    tags: str,
) -> None:
    workbook = Workbook()
    sheet = workbook.active
    for row in range(1, 6):
        sheet.cell(row, 1, f"header {row}")
    sheet.cell(6, 1, title)
    sheet.cell(6, 24, description)
    sheet.cell(6, 25, price)
    sheet.cell(6, 33, tags)
    workbook.save(path)


def test_bunjang_golden_validator_accepts_compliant_product() -> None:
    product = ProductRecord(
        product_id="good-1",
        title="Vintage Wool Coat",
        description="[ STYLING ]\n셔츠와 함께 연출해 주세요.",
        price_krw=15_000,
        tags="#코트 #빈티지",
    )
    assert validate_product(product) == []


def test_bunjang_golden_validator_reports_each_violation() -> None:
    product = ProductRecord(
        product_id="bad-1",
        title="Red Coat [M] M",
        description=(
            "• Measurements : 어깨 40cm\n사진 속 모델은 참고 이미지입니다. "
            "사진상으로 확인되는 부분은 없으나 확인이 필요합니다."
        ),
        price_krw=14_999,
        tags="#toolongtag10 #alsoverylong #thirdtoolong #fourthlong #fifthlong #sixthtag",
    )
    issues = validate_product(product)
    assert any("색상어" in issue for issue in issues)
    assert any("중복 사이즈" in issue for issue in issues)
    assert any("AI 실측" in issue for issue in issues)
    assert any("사진 속 모델은" in issue for issue in issues)
    assert any("사진상으로 확인되는 부분은 없으나" in issue for issue in issues)
    assert any("STYLING" in issue for issue in issues)
    assert any("AG열 태그" in issue for issue in issues)
    assert any("잘못된 태그" in issue for issue in issues)
    assert any("15,000원" in issue for issue in issues)


def test_bunjang_golden_cli_help_and_xlsx_pass_fail(tmp_path: Path) -> None:
    help_result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_result.returncode == 0
    assert "--xlsx" in help_result.stdout
    assert "--include-analyzed" in help_result.stdout

    valid_path = tmp_path / "valid.xlsx"
    _write_workbook(
        valid_path,
        title="Vintage Wool Coat",
        description="[ STYLING ]\n셔츠와 함께 연출해 주세요.",
        price=15_000,
        tags="#코트 #빈티지",
    )
    valid_result = subprocess.run(
        [sys.executable, str(SCRIPT), "--xlsx", str(valid_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert valid_result.returncode == 0
    assert "위반 0건" in valid_result.stdout

    invalid_path = tmp_path / "invalid.xlsx"
    _write_workbook(
        invalid_path,
        title="Red Coat [M] M",
        description="사진 속 모델은 참고 이미지입니다.",
        price=14_999,
        tags="#toolongtag10",
    )
    invalid_result = subprocess.run(
        [sys.executable, str(SCRIPT), "--xlsx", str(invalid_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert invalid_result.returncode != 0
    assert "FAIL" in invalid_result.stdout
    assert "15,000원" in invalid_result.stdout


def test_bunjang_db_qa_falls_back_to_analyzed_when_no_active_listings(
    tmp_path: Path, capsys: object
) -> None:
    db_path = tmp_path / "analyzed-only.sqlite3"
    with LedgerDatabase(db_path) as db:
        sku_id = _make_db_product(
            LedgerUnitOfWork(db), suffix="analyzed-only", state=SkuState.ANALYZED
        )
        assert qa_main(["--db", str(db_path)]) == 0
        output = capsys.readouterr().out  # type: ignore[attr-defined]
        assert "ACTIVE 번개장터 리스팅이 없어 ANALYZED" in output
        assert "NN-QA-analyzed-only · Vintage Coat analyzed-only / ANALYZED" in output
        assert sku_id not in output
        assert "위반 0건" in output


def test_bunjang_db_qa_include_analyzed_adds_pending_products(
    tmp_path: Path, capsys: object
) -> None:
    db_path = tmp_path / "active-and-analyzed.sqlite3"
    with LedgerDatabase(db_path) as db:
        uow = LedgerUnitOfWork(db)
        active_id = _make_db_product(uow, suffix="active", state=SkuState.LISTED)
        analyzed_id = _make_db_product(uow, suffix="pending", state=SkuState.ANALYZED)

        assert qa_main(["--db", str(db_path)]) == 0
        active_output = capsys.readouterr().out  # type: ignore[attr-defined]
        assert "NN-QA-active · Vintage Coat active / listing" in active_output
        assert active_id not in active_output
        assert analyzed_id not in active_output

        assert qa_main(["--db", str(db_path), "--include-analyzed"]) == 0
        included_output = capsys.readouterr().out  # type: ignore[attr-defined]
        assert "NN-QA-active · Vintage Coat active / listing" in included_output
        assert "NN-QA-pending · Vintage Coat pending / ANALYZED" in included_output
        assert active_id not in included_output and analyzed_id not in included_output
        assert "검사 상품 2건" in included_output
