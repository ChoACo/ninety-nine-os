"""Phase 0 hardening regression tests: updater, security headers/token scope, and shipping copy."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from nnos.services.cashflow_models import (
    FORBIDDEN_SHIPPING_PHRASES,
    SAME_DAY_TAG,
    STANDARD_SHIPPING_NOTICE,
    URGENT_SALE_NOTICE,
)
from nnos.v3_server import self_update
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


def _make_settings(tmp_path: Path) -> ServerSettings:
    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    nn_dir.mkdir(parents=True, exist_ok=True)
    dm_dir.mkdir(parents=True, exist_ok=True)
    return ServerSettings(
        host="127.0.0.1",
        port=8799,
        env="test",
        auth_token="phase0-admin-secret",
        attach_daemon=False,
        dry_run=True,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="Ninety-Nine Vintage",
                data_dir=nn_dir,
            ),
            "damine": StoreConfig(
                store_id="damine",
                display_name="Damine",
                data_dir=dm_dir,
            ),
        },
    )


def test_self_update_resolves_monorepo_root_and_defaults_to_main(monkeypatch) -> None:
    monkeypatch.delenv("NNOS_UPDATE_BRANCH", raising=False)
    root = self_update._repo_root()
    assert (root / ".git").exists()
    assert self_update._default_update_branch() == "main"


def test_security_headers_and_query_token_restriction(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        # Bearer header succeeds and includes CSP header
        ok = client.get(
            "/api/stores",
            headers={
                "Authorization": "Bearer phase0-admin-secret",
                "x-forwarded-proto": "https",
            },
        )
        assert ok.status_code == 200
        assert "content-security-policy" in ok.headers
        assert "strict-transport-security" in ok.headers

        # Query ?token= must be rejected on standard JSON API routes
        blocked = client.get("/api/stores?token=phase0-admin-secret")
        assert blocked.status_code == 401


def test_no_forbidden_same_day_shipping_phrases_in_outbound_copy() -> None:
    for copy_text in (URGENT_SALE_NOTICE, STANDARD_SHIPPING_NOTICE, SAME_DAY_TAG):
        for phrase in FORBIDDEN_SHIPPING_PHRASES:
            assert phrase not in copy_text, f"Forbidden phrase {phrase!r} found in {copy_text!r}"
    assert "1~3영업일" in URGENT_SALE_NOTICE
    assert "1~3영업일" in STANDARD_SHIPPING_NOTICE
