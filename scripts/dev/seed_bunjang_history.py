"""One-off CLI to seed historical Bunjang completed-sale records."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "정산 엑셀의 입금완료 판매와 (선택) 번개장터 상점 판매완료 이력을 "
            "로컬 ledger에 1회성 학습 데이터로 적재합니다."
        )
    )
    parser.add_argument(
        "--xlsx",
        nargs="+",
        required=True,
        metavar="FILE",
        help="정산 내역 .xlsx 파일 한 개 이상",
    )
    parser.add_argument(
        "--shop-id",
        help="판매완료 이력을 보강할 번개장터 상점 ID (예: 3089880)",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        help="ledger SQLite 경로 (기본값: 앱 StorageConfig 경로)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    from nnos.config.paths import StorageConfig
    from nnos.intelligence.settlement_importer import seed_historical_sales
    from nnos.ledger.connection import LedgerDatabase

    args = build_parser().parse_args(argv)
    missing = [str(path) for path in args.xlsx if not Path(path).is_file()]
    if missing:
        print("파일을 찾을 수 없습니다: " + ", ".join(missing), file=sys.stderr)
        return 2
    storage = StorageConfig.load(ledger_db_path=args.db_path)
    with LedgerDatabase(storage.ledger_db_path) as db:
        summary = seed_historical_sales(
            db=db,
            xlsx_paths=args.xlsx,
            shop_id=args.shop_id,
        )
    print(f"정산 엑셀 유효 행: {summary.settlement_rows}건")
    if args.shop_id:
        print(
            f"상점 판매완료 조회: {summary.shop_sales_found}건 · "
            f"정산 매칭 보강: {summary.matched_rows}건"
        )
        if summary.shop_fetch_error:
            print(
                "상점 조회 실패 — 엑셀 데이터만 시딩했습니다: "
                f"{summary.shop_fetch_error}",
                file=sys.stderr,
            )
    print(
        f"과거 판매 학습 적재: 신규 {summary.inserted_rows}건 · "
        f"중복 건너뜀 {summary.duplicate_rows}건"
    )
    print(f"ledger: {storage.ledger_db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
