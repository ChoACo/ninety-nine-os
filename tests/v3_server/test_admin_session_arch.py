"""Architecture and regression tests for Admin Session (auth, SSE, remote login)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from nnos.hub.auth_tokens import HubTokenRegistry
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_session_app(tmp_path: Path) -> tuple[TestClient, object]:
    store_dir = tmp_path / "ninety_nine"
    store_dir.mkdir(parents=True, exist_ok=True)
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="admin-master-token-1234",
        state_dir=tmp_path / "state",
        stores={"ninety_nine": StoreConfig("ninety_nine", "나인티나인", store_dir, False)},
    )
    app = create_app(settings)
    app.state.token_registry = HubTokenRegistry(
        master_token="admin-master-token-1234",
        storage_path=tmp_path / "state" / "tokens.json",
    )
    return TestClient(app), app


def test_sub_token_lifecycle_publishes_sse_events(tmp_path: Path) -> None:
    client, app = _make_session_app(tmp_path)
    headers = {"Authorization": "Bearer admin-master-token-1234"}
    seen: list[tuple[str, str]] = []
    with client:
        with app.state.event_bus.subscribe() as q:
            r1 = client.post(
                "/api/hub/tokens",
                json={"label": "매장폰", "role": "pickup", "store_scope": "ninety_nine"},
                headers=headers,
            )
            assert r1.status_code == 200
            tid = r1.json()["token"]["token_id"]

            r2 = client.post(f"/api/hub/tokens/{tid}/rotate", headers=headers)
            assert r2.status_code == 200

            r3 = client.post(f"/api/hub/tokens/{tid}/revoke", headers=headers)
            assert r3.status_code == 200

            while not q.empty():
                ev = q.get_nowait()
                seen.append((ev.event_type, ev.store_id))

    assert ("hub_token_created", "system") in seen
    assert ("hub_token_rotated", "system") in seen
    assert ("hub_token_revoked", "system") in seen


def test_events_py_contains_token_revalidation_and_auth_revoked() -> None:
    events_py = (REPO_ROOT / "src/nnos/v3_server/routers/events.py").read_text(encoding="utf-8")
    assert "_TOKEN_LIFECYCLE_EVENTS" in events_py
    assert "auth_revoked" in events_py
    assert "reg.authenticate(raw_tok)" in events_py


def test_admin_session_frontend_static_invariants() -> None:
    api_js = (REPO_ROOT / "src/nnos/hub/web/shared/api.js").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    idx_html = (REPO_ROOT / "src/nnos/hub/web/admin/index.html").read_text(encoding="utf-8")
    remote_html = (REPO_ROOT / "src/nnos/hub/web/admin/remote_login.html").read_text(
        encoding="utf-8"
    )

    assert "localStorage.removeItem(LEGACY_TOKEN_KEY)" in api_js
    assert "responseCache.clear()" in api_js
    assert "onAuthError" in api_js
    assert 'addEventListener("auth_revoked"' in api_js

    assert "handleSessionExpired" in app_js
    assert 'kind: "warn"' not in app_js
    assert "hub_token_revoked" in app_js
    assert "token_rotated" in app_js
    assert "adminLogoutBtn" in app_js
    assert "adminLogoutBtn" in idx_html

    assert "nnos_token_admin" in remote_html
    assert "history.replaceState" in remote_html
