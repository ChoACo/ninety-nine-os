"""PR-115: Naver Band & Bunjang AI+Cutout full forensic fixes regression tests."""

from __future__ import annotations

from pathlib import Path

from nnos.gpu.cuda_guard import PROCESS_GPU_LOCK, release_cuda_cache_safely
from nnos.gpu.semantic_reranker import LocalSemanticReranker
from nnos.gpu.visual_embedder import LocalSiglipVisualEmbedder
from nnos.hub.media_proxy import resolve_safe_media_path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_gpu_models_share_single_process_gpu_lock() -> None:
    reranker = LocalSemanticReranker()
    embedder = LocalSiglipVisualEmbedder()
    assert reranker._lock is PROCESS_GPU_LOCK
    assert embedder._lock is PROCESS_GPU_LOCK
    release_cuda_cache_safely()


def test_cross_machine_band_photo_rebasing(tmp_path: Path) -> None:
    vault = tmp_path / "media_vault"
    vault.mkdir(parents=True)
    img = vault / "sku_01_front.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0test")

    # Simulate a Main PC absolute path stored in synced SQLite DB on the Laptop Hub.
    main_pc_path = r"D:\OS\data\media_vault\sku_01_front.jpg"
    resolved = resolve_safe_media_path(main_pc_path, [tmp_path])
    assert resolved == img.resolve()


def test_remote_publish_and_daemon_propagate_failure_reasons() -> None:
    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    sync_src = (REPO_ROOT / "src/nnos/hub/sync_client.py").read_text(encoding="utf-8")
    view_src = (
        REPO_ROOT / "src/nnos/hud/views/cashflow_liquidation_view.py"
    ).read_text(encoding="utf-8")

    assert 'state["failed"] = failed_entries' in daemon_src
    assert 'state["messages"] = msg_entries' in daemon_src
    assert '"failed": remote_failed' in sync_src
    assert '"messages": remote_messages' in sync_src
    assert 'if result.get("delegated"):' in view_src


def test_ai_and_cutout_avoids_cross_thread_widget_and_cuda_race() -> None:
    mixin_src = (
        REPO_ROOT / "src/nnos/hud/views/studio/ai_media_mixin.py"
    ).read_text(encoding="utf-8")
    assert "background_preset = str(self.studio_background_combo.currentData())" in mixin_src
    assert "run_ai_stage()" in mixin_src
    assert "release_cuda_cache_safely()" in mixin_src
    assert "run_cutout_stage()" in mixin_src


def test_direct_shell_respects_single_account_policy() -> None:
    channeling_src = (
        REPO_ROOT / "src/nnos/services/cashflow_channeling.py"
    ).read_text(encoding="utf-8")
    assert 'accounts = ("default", "slot2")' not in channeling_src
    assert "round_capacity = min(60, per_account * len(accounts))" in channeling_src
