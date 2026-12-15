"""PR-121 unit tests: Band login fast-fail, profile path alignment, shared thumbs, and IMV split."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_band_publisher_fast_fails_on_auth_login_redirect() -> None:
    src = (
        REPO_ROOT / "src/nnos/channels/band/shell_band/band_publisher.py"
    ).read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in {
            "_assert_band_logged_in",
            "_wait_for_band_write_button",
        }:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, "<band_publisher>", "exec"), ns)

    assert_fn = ns["_assert_band_logged_in"]
    wait_fn = ns["_wait_for_band_write_button"]
    assert callable(assert_fn)
    assert callable(wait_fn)

    assert_fn(SimpleNamespace(url="https://www.band.us/band/72376285/post"))

    redirected = SimpleNamespace(
        url="https://auth.band.us/login?next_url=https%3A%2F%2Fwww.band.us%2Fmy%2Fpost"
    )
    with pytest.raises(RuntimeError, match="네이버밴드 로그인이 만료되었습니다"):
        wait_fn(redirected)


def test_hub_daemon_band_media_includes_shared_store_roots() -> None:
    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "Band learning thumbnails are shared across stores" in daemon_src
    assert "other_runtimes" in daemon_src


def test_inventory_matrix_split_preserves_invariants() -> None:
    imv = REPO_ROOT / "src/nnos/hud/views/inventory_matrix_view.py"
    imv_actions = REPO_ROOT / "src/nnos/hud/views/inventory_matrix_actions_mixin.py"
    assert len(imv.read_text(encoding="utf-8").splitlines()) < 1_400
    assert imv_actions.is_file()
    for path in (imv, imv_actions):
        text = path.read_text(encoding="utf-8")
        assert "import sqlite3" not in text
        assert "from sqlite3" not in text


def test_login_hub_sessions_ps1_matches_actual_band_profile_paths() -> None:
    ps1 = (REPO_ROOT / "scripts/login_hub_sessions.ps1").read_bytes()
    assert ps1.startswith(b"\xef\xbb\xbf")
    text = ps1.decode("utf-8-sig")
    assert r"\profiles\band" not in text
    assert r"$DataRoot\band\default\chrome-profile" in text
    assert r"$DataRoot\band\slot2\chrome-profile" in text
    assert r"$DamineRoot\band\default\chrome-profile" in text
