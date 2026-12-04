from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from openpyxl import Workbook
from scripts.qa_bunjang_golden import ProductRecord, validate_product

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "qa_bunjang_golden.py"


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
