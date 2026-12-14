"""Tests for PR-101: cross-drive media path rebasing, headless Chrome background mode, live PWA."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_media_proxy():
    spec = importlib.util.spec_from_file_location(
        "nnos_media_proxy_isolated",
        REPO_ROOT / "src" / "nnos" / "hub" / "media_proxy.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_resolve_safe_media_path_rebases_windows_drive_paths(tmp_path: Path) -> None:
    mp = _load_media_proxy()
    laptop_root = tmp_path / "C_OS_data"
    hot_dir = laptop_root / "hot_media" / "sku_001"
    hot_dir.mkdir(parents=True, exist_ok=True)
    img_file = hot_dir / "front.jpg"
    img_file.write_bytes(b"\xff\xd8\xff\xe0TEST")

    # Main PC stored D:\OS\data\hot_media\sku_001\front.jpg in SQLite
    resolved = mp.resolve_safe_media_path(
        r"D:\OS\data\hot_media\sku_001\front.jpg",
        allowed_roots=[laptop_root, laptop_root / "hot_media"],
    )
    assert resolved == img_file.resolve()

    # Path traversal outside allowed_roots must still be blocked
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"\xff\xd8\xff\xe0SECRET")
    blocked = mp.resolve_safe_media_path(
        str(outside),
        allowed_roots=[laptop_root],
    )
    assert blocked is None


def test_pr101_headless_chrome_background_and_live_pwa_invariants() -> None:
    cli_src = (REPO_ROOT / "src/nnos/hub/cli.py").read_text(encoding="utf-8")
    api_src = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    html_src = (REPO_ROOT / "src/nnos/hub/web/index.html").read_text(encoding="utf-8")

    assert 'NNOS_CHROME_BACKGROUND_MODE' in cli_src
    assert 'set_chrome_background_mode' in cli_src
    assert 'X-Accel-Buffering' in api_src
    assert 'startLiveClockAndJobPoller' in html_src
    assert 'updateLiveKstClock' in html_src
