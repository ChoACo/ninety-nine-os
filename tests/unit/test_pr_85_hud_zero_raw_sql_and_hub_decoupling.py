"""PR-85: Enforce zero raw SQL in Layer-5 HUD and zero HUD reverse-imports in Hub."""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HUD_ROOT = REPO_ROOT / "src" / "nnos" / "hud"
HUB_ROOT = REPO_ROOT / "src" / "nnos" / "hub"

_SQL_CALL_PATTERN = re.compile(
    r"(?:sqlite3\.connect|\bread_connection\s*\(|\.execute\s*\(\s*[\"'](?:SELECT|INSERT|UPDATE|DELETE|WITH))",
    re.IGNORECASE,
)


def test_hud_layer_has_zero_sqlite3_imports_and_zero_raw_sql() -> None:
    """No file under src/nnos/hud/ may import sqlite3 or execute raw SQL directly."""
    violations: list[str] = []
    for py_file in sorted(HUD_ROOT.rglob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlite3" or alias.name.startswith("sqlite3."):
                        violations.append(f"{rel}: imports sqlite3")
            elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                violations.append(f"{rel}: imports from sqlite3")
        if _SQL_CALL_PATTERN.search(src):
            violations.append(f"{rel}: direct SQL / read_connection call")
    assert violations == [], f"HUD raw SQL / sqlite3 violations: {violations}"


def test_hub_layer_does_not_import_hud_or_pyqt6() -> None:
    """Zero-Qt Hub package must never depend on Layer-5 HUD or PyQt6."""
    violations: list[str] = []
    for py_file in sorted(HUB_ROOT.rglob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("nnos.hud", "PyQt6")):
                        violations.append(f"{rel}: imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith(("nnos.hud", "PyQt6")):
                    violations.append(f"{rel}: imports from {node.module}")
    assert violations == [], f"Hub decoupling violations: {violations}"


def test_mission_control_repo_and_telemetry_repo_exist_and_parse() -> None:
    """Extracted ledger read repositories parse cleanly and expose expected symbols."""
    for rel, expected in (
        (
            "src/nnos/ledger/dashboard_telemetry_repo.py",
            (
                "PlatformStatusSnapshot",
                "DailyPlatformSalesRow",
                "read_platform_status_snapshots",
                "read_daily_platform_sales",
                "read_other_channel_month_sales",
                "read_ops_health_summary",
            ),
        ),
        (
            "src/nnos/ledger/mission_control_repo.py",
            (
                "MissionControlReadRepository",
                "MissionControlLedgerData",
                "InventorySnapshot",
                "BusinessKpiSnapshot",
                "ChannelHealthSnapshot",
                "ExceptionItem",
            ),
        ),
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(src, filename=rel)
        for symbol in expected:
            assert symbol in src, f"Missing {symbol} in {rel}"
