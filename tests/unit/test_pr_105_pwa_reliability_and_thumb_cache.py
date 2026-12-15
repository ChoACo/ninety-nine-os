"""PR-105 unit tests: disk thumbnail cache, hub diagnostics, and PWA wakeup/SSE recovery."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.media_proxy import clear_media_cache, render_media_bytes


def test_render_media_bytes_persists_disk_thumbnail_cache(tmp_path: Path) -> None:
    clear_media_cache()
    src_img = tmp_path / "sample.jpg"
    Image.new("RGB", (600, 400), color=(20, 80, 140)).save(src_img, format="JPEG")
    cache_dir = tmp_path / ".thumb_cache"

    raw1, mime1 = render_media_bytes(src_img, size="thumb", max_dim=200, cache_dir=cache_dir)
    assert mime1 == "image/jpeg"
    assert len(raw1) > 0
    cached_files = list(cache_dir.glob("*.jpg"))
    assert len(cached_files) == 1

    clear_media_cache()
    raw2, mime2 = render_media_bytes(src_img, size="thumb", max_dim=200, cache_dir=cache_dir)
    assert mime2 == "image/jpeg"
    assert raw2 == raw1


def test_daemon_hub_diagnostics_reports_media_vault_and_disk(tmp_path: Path) -> None:
    vault = tmp_path / "media_vault"
    vault.mkdir()
    (vault / "a.jpg").write_bytes(b"123")
    (vault / "b.jpg").write_bytes(b"456")

    rt = SimpleNamespace(storage=SimpleNamespace(app_root=tmp_path), db=MagicMock())
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt}, engines={"ninety_nine": MagicMock()})
    diag = daemon.get_hub_diagnostics()
    assert diag["media_vault_counts"]["ninety_nine"] == 2
    assert diag["disk_total_gb"] > 0
    assert diag["uptime_sec"] >= 0


def test_pwa_index_includes_hub_diagnostics_and_visibility_wakeup() -> None:
    html = (
        Path(__file__).resolve().parents[2] / "src/nnos/hub/web/index.html"
    ).read_text(encoding="utf-8")
    assert "/api/hub/diagnostics" in html
    assert "/api/hub/chrome/cleanup" in html
    assert "visibilitychange" in html
    assert "sseWasDisconnected" in html
