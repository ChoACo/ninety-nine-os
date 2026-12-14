"""PR-89: Verify Mobile Web connection card in SettingsView and app.py live sync."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_settings_view_contains_mobile_web_card_and_pairing_helpers() -> None:
    sv_src = (REPO_ROOT / "src/nnos/hud/views/settings_view.py").read_text(encoding="utf-8")
    ast.parse(sv_src)
    for token in (
        "모바일 관제 웹 (PWA) 연결",
        "mobile_web_enabled_checkbox",
        "mobile_web_port_input",
        "mobile_web_public_url_input",
        "mobile_web_token_input",
        "mobile_web_qr_label",
        "def build_mobile_pairing_url",
        "def refresh_mobile_web_card",
        "def _copy_mobile_pairing_url",
        "def _rotate_mobile_web_token",
    ):
        assert token in sv_src, f"Missing {token} in settings_view.py"


def test_app_syncs_live_mobile_hub_state_to_settings_view() -> None:
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    ast.parse(app_src)
    assert "refresh_mobile_web_card" in app_src
