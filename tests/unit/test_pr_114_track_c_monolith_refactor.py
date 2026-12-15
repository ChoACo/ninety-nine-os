"""PR-114 (Track C-1): Core monolith modularization & silent-except cleanup tests."""

from __future__ import annotations

import ast
from pathlib import Path

from nnos.intelligence import (
    bunjang_market_pricing,
    bunjang_pricing_filters,
    bunjang_pricing_models,
    bunjang_pricing_stats,
    openrouter_client,
    openrouter_schemas,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_monolith_line_counts_reduced_below_2000() -> None:
    bmp_lines = (
        REPO_ROOT / "src/nnos/intelligence/bunjang_market_pricing.py"
    ).read_text(encoding="utf-8").splitlines()
    orc_lines = (
        REPO_ROOT / "src/nnos/intelligence/openrouter_client.py"
    ).read_text(encoding="utf-8").splitlines()
    assert len(bmp_lines) < 2000, f"bunjang_market_pricing.py still {len(bmp_lines)} lines"
    assert len(orc_lines) < 2000, f"openrouter_client.py still {len(orc_lines)} lines"


def test_bunjang_pricing_reexports_preserve_identity() -> None:
    assert bunjang_market_pricing.ListingStatus is bunjang_pricing_models.ListingStatus
    assert bunjang_market_pricing.MarketListing is bunjang_pricing_models.MarketListing
    assert (
        bunjang_market_pricing.BunjangPriceEstimate
        is bunjang_pricing_models.BunjangPriceEstimate
    )
    assert bunjang_market_pricing.PriceDecision is bunjang_pricing_models.PriceDecision
    assert bunjang_market_pricing.clean_prices is bunjang_pricing_stats.clean_prices
    assert bunjang_market_pricing.remove_iqr_outliers is bunjang_pricing_stats.remove_iqr_outliers
    assert (
        bunjang_market_pricing._calculate_statistics
        is bunjang_pricing_stats._calculate_statistics
    )
    assert bunjang_market_pricing.build_clean_query is bunjang_pricing_filters.build_clean_query
    assert bunjang_market_pricing.parse_price is bunjang_pricing_filters.parse_price
    assert bunjang_market_pricing.infer_status is bunjang_pricing_filters.infer_status


def test_openrouter_schemas_reexports_preserve_identity() -> None:
    assert (
        openrouter_client.PRODUCT_ANALYSIS_SCHEMA
        is openrouter_schemas.PRODUCT_ANALYSIS_SCHEMA
    )
    assert (
        openrouter_client.WEB_MARKET_ANCHOR_SCHEMA
        is openrouter_schemas.WEB_MARKET_ANCHOR_SCHEMA
    )
    assert openrouter_client.role_schema is openrouter_schemas.role_schema
    assert (
        openrouter_client.validate_against_schema
        is openrouter_schemas.validate_against_schema
    )
    assert (
        openrouter_client.ensure_korean_catalog_copy
        is openrouter_schemas.ensure_korean_catalog_copy
    )


def test_extracted_helpers_runtime_behavior() -> None:
    assert bunjang_pricing_stats.clean_prices([100, 15_000, 20_000, 999_999_999]) == [
        15_000,
        20_000,
    ]
    filtered = bunjang_pricing_stats.remove_iqr_outliers(
        [10_000, 12_000, 13_000, 14_000, 15_000, 500_000]
    )
    assert 500_000 not in filtered
    assert len(filtered) == 5
    assert bunjang_pricing_filters.parse_price("3만 5천원") == 35_000

    schema = openrouter_schemas.role_schema("band")
    assert schema["type"] == "object"
    assert (
        openrouter_schemas.validate_against_schema({"title": "테스트"}, {"type": "object"})
        is None
    )


def test_hardened_backend_files_have_zero_silent_except_pass() -> None:
    hardened = [
        "src/nnos/services/band_rotation_queries.py",
        "src/nnos/ledger/dashboard_telemetry_repo.py",
        "src/nnos/services/bunjang/lifecycle_mixin.py",
        "src/nnos/hub/daemon.py",
        "src/nnos/channels/band/shell_band/band_sold_scanner.py",
        "src/nnos/ledger/connection.py",
        "src/nnos/hub/api_server.py",
        "src/nnos/services/bunjang/sync_mixin.py",
        "src/nnos/services/bunjang/common.py",
        "src/nnos/services/band_studio_ai.py",
        "src/nnos/services/band_ledger_service.py",
        "src/nnos/ledger/hub_sync_repo.py",
        "src/nnos/intelligence/channel_cross_linker.py",
        "src/nnos/hub/media_proxy.py",
        "src/nnos/hub/cli.py",
        "src/nnos/channels/bunjang/bulk_upload.py",
    ]
    for rel in hardened:
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        silent = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.ExceptHandler)
            and len(node.body) == 1
            and isinstance(node.body[0], ast.Pass)
        ]
        assert not silent, f"{rel} still has silent except:pass at lines {silent}"
