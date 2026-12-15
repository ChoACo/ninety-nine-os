"""PR-119 Track C-3 unit tests: analysis_service & band_market_learner modularization."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _class_methods(rel_path: str, class_name: str) -> set[str]:
    tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    return {
        n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_analysis_service_split_preserves_api_and_line_budget() -> None:
    core_path = REPO_ROOT / "src/nnos/services/analysis_service.py"
    mixin_path = REPO_ROOT / "src/nnos/services/analysis_studio_media_mixin.py"

    assert len(core_path.read_text(encoding="utf-8").splitlines()) < 1_450
    assert mixin_path.is_file()

    combined = _class_methods(
        "src/nnos/services/analysis_service.py", "AnalysisServiceMixin"
    ) | _class_methods(
        "src/nnos/services/analysis_studio_media_mixin.py", "AnalysisStudioMediaMixin"
    )
    expected = {
        "analyze_sku",
        "analyze_band_studio_skus",
        "analyze_studio_skus",
        "import_studio_folder",
        "save_studio_sku",
        "regroup_studio_sku",
        "render_studio_sku",
        "render_studio_with_background",
        "render_premium_tryon",
        "render_openrouter_lookbook",
        "clear_all_ai_caches",
    }
    assert expected.issubset(combined)


def test_band_market_learner_split_preserves_reexports_and_line_budget() -> None:
    core_path = REPO_ROOT / "src/nnos/intelligence/band_market_learner.py"
    parser_path = REPO_ROOT / "src/nnos/intelligence/band_market_parser.py"
    pricer_path = REPO_ROOT / "src/nnos/intelligence/band_market_pricer.py"

    core_text = core_path.read_text(encoding="utf-8")
    assert len(core_text.splitlines()) < 750
    assert parser_path.is_file()
    assert pricer_path.is_file()
    assert r'Path(r"D:\OS\data\band_learning_thumbs")' not in core_text

    for symbol in (
        "BandHistoryCollector",
        "BandLearnedPricer",
        "BandPriceRecommendation",
        "BandSaleSignal",
        "parse_band_posts_html",
        "diagnose_unsold_posts",
        "evaluate_band_sale_signal",
        "parse_price_krw",
    ):
        assert f'"{symbol}"' in core_text
