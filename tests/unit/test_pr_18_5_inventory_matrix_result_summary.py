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
