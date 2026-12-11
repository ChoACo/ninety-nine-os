"""PR-18.5: bulk action popups must surface the real per-item failure reason."""

from __future__ import annotations

from nnos.hud.views.inventory_matrix_view import InventoryMatrixView


def test_result_summary_includes_unique_failed_reasons() -> None:
    summary = InventoryMatrixView._result_summary(
        {
            "applied_count": 7,
            "failed_count": 7,
            "skipped_count": 2,
            "skipped_details": [
                {"sku_id": "sku-skip", "reason": "이미 숨김 상태입니다."}
            ],
            "failed": [
                {"sku_id": "sku-1", "error": "TimeoutError: 숨김해제 응답 없음"},
                {"sku_id": "sku-2", "error": "TimeoutError: 숨김해제 응답 없음"},
                {"sku_id": "sku-3", "error": "RuntimeError: 전체 목록 렌더링 실패"},
                {"sku_id": "sku-4", "error": "ValueError: 잘못된 PID"},
                {"sku_id": "sku-5", "error": "KeyError: 상품 행 없음"},
                {"sku_id": "sku-6", "error": "PermissionError: 세션 만료"},
                {"sku_id": "sku-7", "error": "ConnectionError: 관리 페이지 응답 없음"},
            ],
        }
    )

    assert "완료 7건 · 실패 7건 · 건너뜀 2건" in summary
    assert "이미 숨김 상태입니다." in summary
    assert summary.count("TimeoutError: 숨김해제 응답 없음") == 1
    assert "RuntimeError: 전체 목록 렌더링 실패" in summary
    assert "ValueError: 잘못된 PID" in summary
    assert "KeyError: 상품 행 없음" in summary
    assert "PermissionError: 세션 만료" in summary
    assert "ConnectionError: 관리 페이지 응답 없음" not in summary
    assert summary.count("\n- ") == 5


def test_result_summary_without_failures_keeps_compact_header() -> None:
    summary = InventoryMatrixView._result_summary(
        {
            "changed_count": 3,
            "failed_count": 0,
            "skipped_count": 0,
            "failed": [],
        }
    )

    assert summary == "완료 3건 · 실패 0건 · 건너뜀 0건"


def test_result_summary_reports_bunjang_live_listing_counts_not_hidden_as_completed() -> None:
    summary = InventoryMatrixView._result_summary(
        {
            "matched_count": 5,
            "scanned_rows": 10,
            "visible_count": 3,
            "hidden_count": 2,
            "auto_linked_count": 1,
            "unregistered_count": 2,
            "unconfirmed_count": 1,
            "failed_count": 1,
            "failed": [
                {"account_id": "default", "error": "TimeoutError: 목록 스캔 실패"}
            ],
        }
    )

    assert summary.startswith(
        "스캔 10건 · 동기화 5건 (노출 3 · 숨김 2) · 자동연결 1건 "
        "· 미등록 2건 · 미확인 1건 · 실패 1건"
    )
    assert "완료 2건" not in summary
    assert "TimeoutError: 목록 스캔 실패" in summary


def test_result_summary_bunjang_live_listing_omits_zero_optional_sections() -> None:
    summary = InventoryMatrixView._result_summary(
        {
            "matched_count": 4,
            "scanned_rows": 8,
            "visible_count": 4,
            "hidden_count": 0,
            "auto_linked_count": 0,
            "unregistered_count": 0,
            "unconfirmed_count": 0,
        }
    )

    assert summary == "스캔 8건 · 동기화 4건 (노출 4 · 숨김 0)"
