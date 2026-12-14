"""PR-78: Verify Bunjang & Cashflow service monolith decomposition & backward compatibility."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_bunjang_service_modular_decomposition_and_facade_compat() -> None:
    import nnos.bootstrap as bootstrap
    from nnos.services.bunjang import (
        BunjangCommonMixin,
        BunjangLifecycleMixin,
        BunjangPublishMixin,
        BunjangSyncMixin,
        _normalize_similarity_title,
        _title_similarity_metrics,
        kst_now,
    )
    from nnos.services.bunjang_service import BunjangServiceMixin

    assert issubclass(BunjangServiceMixin, BunjangPublishMixin)
    assert issubclass(BunjangServiceMixin, BunjangSyncMixin)
    assert issubclass(BunjangServiceMixin, BunjangLifecycleMixin)
    assert issubclass(BunjangServiceMixin, BunjangCommonMixin)
    assert issubclass(bootstrap.NnosRuntime, BunjangServiceMixin)
    assert callable(kst_now)
    assert _normalize_similarity_title("[XL] Nike/나이키") == "xl nike 나이키"
    ratio, _jaccard, _cont, shared = _title_similarity_metrics("nike jacket", "nike jacket")
    assert ratio == 1.0 and shared == 2

    # Key public methods remain directly bound on BunjangServiceMixin
    for method_name in (
        "run_bunjang_sync_sold",
        "prepare_channel_listing",
        "publish_bunjang_batch",
        "publish_bunjang_instant",
        "push_bunjang_updates",
        "sync_bunjang_live_listings",
        "import_bunjang_sold_orders",
        "apply_bunjang_markdowns",
        "set_bunjang_hidden_batch",
        "delete_bunjang_remote_and_ledger",
        "list_band_sold_bunjang_cleanup_targets",
        "cleanup_band_sold_bunjang_after_grace",
        "warm_bunjang_role_tabs",
    ):
        assert hasattr(BunjangServiceMixin, method_name), f"Missing {method_name}"

    facade_lines = len(
        (REPO_ROOT / "src/nnos/services/bunjang_service.py")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert facade_lines < 100

    for sub in ("common.py", "publish_mixin.py", "sync_mixin.py", "lifecycle_mixin.py"):
        sub_path = REPO_ROOT / "src/nnos/services/bunjang" / sub
        assert sub_path.exists()
        line_count = len(sub_path.read_text(encoding="utf-8").splitlines())
        assert line_count < 1350, f"{sub} too large: {line_count} lines"


def test_cashflow_service_modular_decomposition_and_facade_compat() -> None:
    import nnos.bootstrap as bootstrap
    from nnos.services.cashflow_candidates import CashflowCandidateMixin
    from nnos.services.cashflow_channeling import CashflowChannelingMixin
    from nnos.services.cashflow_service import CashflowService, CashflowServiceMixin

    assert issubclass(CashflowService, CashflowCandidateMixin)
    assert issubclass(CashflowService, CashflowChannelingMixin)
    assert issubclass(bootstrap.NnosRuntime, CashflowServiceMixin)

    for method_name in (
        "list_candidates",
        "list_band_rotation_pool",
        "apply_bunjang_urgent_prices",
        "restore_bunjang_backup_prices",
        "enqueue_band_channeling_reservations",
        "enqueue_band_solo_reservations",
        "build_band_copy_text",
        "reconcile_band_sales_and_hide_bunjang",
        "reconcile_band_sales_and_delete_bunjang",
    ):
        assert hasattr(CashflowService, method_name), f"Missing {method_name}"

    for rel in (
        "src/nnos/services/cashflow_service.py",
        "src/nnos/services/cashflow_candidates.py",
        "src/nnos/services/cashflow_channeling.py",
    ):
        line_count = len((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines())
        assert line_count < 1350, f"{rel} too large: {line_count} lines"
