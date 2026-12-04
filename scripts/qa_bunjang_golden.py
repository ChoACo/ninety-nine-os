#!/usr/bin/env python3
"""Read-only QA for Bunjang catalog rows in the ledger or an official workbook."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from nnos.config.paths import StorageConfig  # noqa: E402
from nnos.domain.catalog_copy import build_bunjang_hashtags  # noqa: E402
from nnos.domain.normalization import remove_title_color_words  # noqa: E402

DATA_START_ROW = 6
TITLE_COLUMN = 1
DESCRIPTION_COLUMN = 24
PRICE_COLUMN = 25
TAGS_COLUMN = 33  # Official column AG (33rd column).
_SIZE_WORDS = re.compile(r"(?<![A-Za-z0-9])(?:4XL|3XL|2XL|XXL|XL|XS|S|M|L)(?![A-Za-z0-9])", re.I)
_NUMBERED_SIZE = re.compile(r"(?<!\d)(\d{2,3})\s*사이즈(?![가-힣])", re.I)
_LEADING_SIZE = re.compile(r"^\[\s*([^\]]+)\s*\]\s+(.+?)\s+([^\s]+)\s*$")
_TRAILING_SIZE = re.compile(
    r"(?:\d{1,3}\s*[-–]\s*\d{1,3}\s*세|\d{2,3}\s*사이즈|"
    r"2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|\d{1,3})",
    re.I,
)
_FORBIDDEN_COPY = ("사진 속 모델은", "사진상으로 확인되는 부분은 없으나")
_AI_MEASUREMENTS = re.compile(r"•\s*Measurements\s*:", re.I)
_INVALID_TAG_CHARACTERS = re.compile(r"[^0-9A-Za-z가-힣]")


@dataclass(frozen=True, slots=True)
class ProductRecord:
    product_id: str
    title: str
    description: str
    price_krw: int | None
    tags: str
    brand: str = ""


def _canonical_size(value: str) -> str:
    return re.sub(r"\s+", "", value).casefold().removesuffix("사이즈")


def _has_duplicate_size(title: str) -> bool:
    leading = _LEADING_SIZE.match(title.strip())
    if leading:
        marker = _canonical_size(leading.group(1))
        trailing = _TRAILING_SIZE.fullmatch(leading.group(3))
        if trailing and marker == _canonical_size(trailing.group(0)):
            return True

    numbered = list(_NUMBERED_SIZE.finditer(title))
    without_labels = _NUMBERED_SIZE.sub(" ", title)
    for match in numbered:
        number = match.group(1)
        if re.search(rf"(?<!\d){re.escape(number)}(?!\d)", without_labels):
            return True

    words = [match.group(0).casefold() for match in _SIZE_WORDS.finditer(title)]
    return len(words) != len(set(words))


def validate_product(product: ProductRecord) -> list[str]:
    """Return all SPEC violations for one product without repairing its values."""
    issues: list[str] = []
    title = product.title.strip()
    description = product.description
    if not 2 <= len(title) <= 40:
        issues.append("상품명은 2~40자여야 함")
    if title and re.sub(r"\s+", "", remove_title_color_words(title, product.brand)) != re.sub(
        r"\s+", "", title
    ):
        issues.append("상품명에 색상어가 포함됨")
    if title and _has_duplicate_size(title):
        issues.append("상품명에 중복 사이즈가 포함됨")
    if _AI_MEASUREMENTS.search(description):
        issues.append("AI 실측 문구(• Measurements :)가 남아 있음")
    for forbidden in _FORBIDDEN_COPY:
        if forbidden in description:
            issues.append(f"금지 문구 포함: {forbidden}")
    if "[ STYLING ]" not in description:
        issues.append("[ STYLING ] 섹션이 없음")
    tag_values = product.tags.split()
    if not 1 <= len(tag_values) <= 5:
        issues.append("AG열 태그는 1~5개여야 함")
    for tag in tag_values:
        body = tag[1:] if tag.startswith("#") else ""
        if not body or len(body) > 9 or _INVALID_TAG_CHARACTERS.search(body):
            issues.append(f"잘못된 태그: {tag!r} (본문 1~9자 #태그 필요)")
    if product.price_krw is None or product.price_krw < 15_000:
        issues.append("가격은 15,000원 이상이어야 함")
    return issues


def _workbook_products(path: Path) -> list[ProductRecord]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        products: list[ProductRecord] = []
        for row_number in range(DATA_START_ROW, sheet.max_row + 1):
            title_value = sheet.cell(row_number, TITLE_COLUMN).value
            description_value = sheet.cell(row_number, DESCRIPTION_COLUMN).value
            price_value = sheet.cell(row_number, PRICE_COLUMN).value
            tags_value = sheet.cell(row_number, TAGS_COLUMN).value
            if all(
                value is None
                for value in (title_value, description_value, price_value, tags_value)
            ):
                continue
            title = "" if title_value is None else str(title_value)
            description = "" if description_value is None else str(description_value)
            tags = "" if tags_value is None else str(tags_value)
            price: int | None
            if isinstance(price_value, bool):
                price = None
            elif isinstance(price_value, (int, float)) and int(price_value) == price_value:
                price = int(price_value)
            elif isinstance(price_value, str):
                digits = re.sub(r"[^0-9]", "", price_value)
                price = int(digits) if digits else None
            else:
                price = None
            products.append(
                ProductRecord(f"엑셀 {row_number}행", title, description, price, tags)
            )
        return products
    finally:
        workbook.close()


def _database_products(
    path: Path, *, include_analyzed: bool = False
) -> list[ProductRecord]:
    """Read active listings and, when requested or needed, analyzed SKUs read-only."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        active_rows = connection.execute(
            """
            SELECT s.sku_id, s.sku_code, s.title, s.description, s.brand, s.category,
                   s.material, s.gender_target, s.attributes_json,
                   l.remote_listing_id, l.listed_price_krw
            FROM channel_listings AS l
            JOIN skus AS s ON s.sku_id = l.sku_id
            WHERE l.channel_code = 'bunjang' AND l.listing_status = 'ACTIVE'
            ORDER BY l.listing_id;
            """
        ).fetchall()
        products: list[ProductRecord] = []
        active_sku_ids = {str(row["sku_id"]) for row in active_rows}
        for row in active_rows:
            products.append(
                _product_from_row(
                    row,
                    price=int(row["listed_price_krw"]),
                    listing_id=(
                        str(row["remote_listing_id"])
                        if row["remote_listing_id"] is not None
                        else None
                    ),
                    analyzed=False,
                )
            )

        if include_analyzed or not active_rows:
            if not active_rows:
                print(
                    "안내: ACTIVE 번개장터 리스팅이 없어 ANALYZED 등록 대기 상품을 검사합니다."
                )
            analyzed_rows = connection.execute(
                """
                SELECT sku_id, sku_code, title, description, brand, category,
                       material, gender_target, attributes_json,
                       base_list_price_krw
                FROM skus
                WHERE state = 'ANALYZED'
                ORDER BY sku_code;
                """
            ).fetchall()
            for row in analyzed_rows:
                if str(row["sku_id"]) in active_sku_ids:
                    continue
                products.append(
                    _product_from_row(
                        row,
                        price=int(row["base_list_price_krw"]),
                        listing_id=None,
                        analyzed=True,
                    )
                )
        return products
    finally:
        connection.close()


def _product_from_row(
    row: sqlite3.Row,
    *,
    price: int,
    listing_id: str | None,
    analyzed: bool,
) -> ProductRecord:
    attributes = json.loads(str(row["attributes_json"]))
    if not isinstance(attributes, dict):
        raise ValueError(f"SKU {row['sku_id']}의 attributes_json이 객체가 아닙니다.")
    tags = build_bunjang_hashtags(
        brand=row["brand"],
        category=row["category"],
        title=row["title"],
        material=row["material"],
        features=attributes.get("features", ()),
        gender_target=row["gender_target"],
        hashtags=attributes.get("hashtags", ()),
    )
    if listing_id is not None:
        product_label = f"PID {listing_id} · {row['title']}"
    elif analyzed:
        product_label = f"{row['sku_code']} · {row['title']} / ANALYZED"
    else:
        product_label = f"{row['sku_code']} · {row['title']} / listing"
    return ProductRecord(
        product_id=product_label,
        title=str(row["title"]),
        description=str(row["description"]),
        price_krw=price,
        tags=" ".join(f"#{tag}" for tag in tags),
        brand=str(row["brand"]),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="번개장터 DB 또는 공식 XLSX 상품 데이터의 SPEC.md 준수 여부를 검사합니다."
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path, help="검사할 SQLite 원장 DB 경로")
    source.add_argument("--xlsx", type=Path, help="검사할 번개장터 배치 .xlsx 경로")
    parser.add_argument(
        "--include-analyzed",
        action="store_true",
        help="ACTIVE 리스팅과 함께 ANALYZED 등록 대기 SKU도 검사",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.xlsx is not None:
            if not args.xlsx.is_file():
                parser.error(f"XLSX 파일을 찾을 수 없습니다: {args.xlsx}")
            products = _workbook_products(args.xlsx)
        else:
            db_path = args.db or StorageConfig.load().ledger_db_path
            if not db_path.is_file():
                parser.error(f"원장 DB를 찾을 수 없습니다: {db_path}")
            products = _database_products(db_path, include_analyzed=args.include_analyzed)
    except (OSError, sqlite3.Error, ValueError, OverflowError, json.JSONDecodeError) as exc:
        print(f"QA 실행 실패: {exc}", file=sys.stderr)
        return 2

    if not products:
        print("검사할 번개장터 상품 데이터가 없습니다.", file=sys.stderr)
        return 2

    print(f"{'상품':<60} | {'결과':<4} | 사유")
    print("-" * 118)
    violation_count = 0
    for product in products:
        issues = validate_product(product)
        label = product.product_id[:60]
        if issues:
            violation_count += len(issues)
            for issue in issues:
                print(f"{label:<42} | FAIL | {issue}")
        else:
            print(f"{label:<42} | PASS | -")
    print(f"검사 상품 {len(products)}건 / 위반 {violation_count}건")
    return 1 if violation_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
