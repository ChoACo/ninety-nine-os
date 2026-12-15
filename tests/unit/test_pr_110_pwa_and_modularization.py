"""Unit tests for PR-110: PWA complete diagnostics/backup/logs/alerts & analysis helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from nnos.services.analysis_helpers import web_anchor_allowed


def test_pwa_index_contains_backup_logs_alerts_and_offline_controls() -> None:
    html = Path("src/nnos/hub/web/index.html").read_text(encoding="utf-8")
    for marker in (
        "hubBackupRunBtn",
        "hubLogsBtn",
        "hubBandAlertBanner",
        "hubLogsWrap",
        "/api/hub/backup/run",
        "/api/hub/logs/tail",
        "band_session_alert",
        "hub_backup_completed",
        'addEventListener("offline"',
        'addEventListener("online"',
    ):
        assert marker in html, f"Missing PWA marker: {marker}"


def test_web_anchor_allowed_respects_mode_and_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NNOS_WEB_ANCHOR_MODE", "high_end")
    assert web_anchor_allowed(market_tier="LUXURY", style_code="") is True
    assert web_anchor_allowed(market_tier="MASS", style_code="NF0A3C8D") is True
    assert web_anchor_allowed(market_tier="MASS", style_code="") is False

    monkeypatch.setenv("NNOS_WEB_ANCHOR_MODE", "off")
    assert web_anchor_allowed(market_tier="LUXURY", style_code="NF0A3C8D") is False

    monkeypatch.setenv("NNOS_WEB_ANCHOR_MODE", "all")
    assert web_anchor_allowed(market_tier="MASS", style_code="") is True
