"""Tests for live GPU telemetry and automatic external-load yielding."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from nnos.domain.entities import KST
from nnos.gpu.studio.segmenter_birefnet import (
    BiRefNetSegmenter,
    RmbgBiRefNetBackend,
)
from nnos.gpu.telemetry import (
    SystemGpuMetrics,
    is_external_gpu_busy,
    parse_nvidia_smi_csv,
)
from nnos.gpu.visual_embedder import (
    FALLBACK_VISUAL_MODEL,
    FallbackVisualEmbedder,
    LocalSiglipVisualEmbedder,
)
from nnos.hud.app import format_gpu_label
from nnos.hud.viewmodels.mission_control_vm import (
    BudgetBucketSnapshot,
    ChannelHealthSnapshot,
    CheckpointSnapshot,
    InventorySnapshot,
    MissionControlSnapshot,
)


def test_nvidia_smi_csv_parsing_returns_exact_integer_mib_values() -> None:
    metrics = parse_nvidia_smi_csv(
        "NVIDIA GeForce RTX 5060 Ti, 84, 11400, 16384\n"
    )

    assert metrics == SystemGpuMetrics(
        gpu_name="NVIDIA GeForce RTX 5060 Ti",
        util_pct=84,
        vram_used_mb=11_400,
        vram_total_mb=16_384,
        vram_free_mb=4_984,
        source="nvidia-smi",
    )


@pytest.mark.parametrize(
    "metrics",
    [
        SystemGpuMetrics("RTX 5060 Ti", 5, 3_000, 16_384, 13_384, "test"),
        SystemGpuMetrics("RTX 5060 Ti", 55, 900, 16_384, 15_484, "test"),
    ],
    ids=("external-vram-threshold", "gpu-utilization-when-os-idle"),
)
def test_external_gpu_load_yields_siglip_to_cpu_fallback(
    monkeypatch: pytest.MonkeyPatch,
    metrics: SystemGpuMetrics,
) -> None:
    import nnos.gpu.visual_embedder as visual_embedder_module

    monkeypatch.setattr(visual_embedder_module, "read_system_gpu_metrics", lambda: metrics)
    monkeypatch.setattr(visual_embedder_module, "current_process_gpu_allocated_mb", lambda: 0)
    embedder = LocalSiglipVisualEmbedder()
    cuda_load_attempts: list[bool] = []

    def forbidden_cuda_load() -> bool:
        cuda_load_attempts.append(True)
        raise AssertionError("CUDA model load must not be attempted during external GPU use")

    monkeypatch.setattr(embedder, "_load_model", forbidden_cuda_load)
    vectors = embedder.embed_images([Image.new("RGB", (8, 8), color="red")])

    assert is_external_gpu_busy(metrics, os_allocated_mb=0) is True
    assert vectors.shape == (1, FallbackVisualEmbedder._dimension())
    assert embedder.model_id == FALLBACK_VISUAL_MODEL
    assert cuda_load_attempts == []


def test_siglip_retries_cuda_on_next_task_after_external_load_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nnos.gpu.visual_embedder as visual_embedder_module

    busy = SystemGpuMetrics("RTX 5060 Ti", 70, 4_000, 16_384, 12_384, "test")
    idle = SystemGpuMetrics("RTX 5060 Ti", 5, 800, 16_384, 15_584, "test")
    active_metrics = [busy]
    monkeypatch.setattr(
        visual_embedder_module,
        "read_system_gpu_metrics",
        lambda: active_metrics[0],
    )
    monkeypatch.setattr(visual_embedder_module, "current_process_gpu_allocated_mb", lambda: 0)

    class FakeTensor:
        def to(self, *_args: object, **_kwargs: object) -> FakeTensor:
            return self

        def float(self) -> FakeTensor:
            return self

        def detach(self) -> FakeTensor:
            return self

        def cpu(self) -> FakeTensor:
            return self

        def numpy(self) -> np.ndarray:
            # SigLIP now embeds the full image and 70% center crop as two views.
            return np.asarray([[0.6, 0.8], [0.8, 0.6]], dtype=np.float32)

    class FakeProcessor:
        def __call__(self, **_kwargs: object) -> dict[str, FakeTensor]:
            return {"pixel_values": FakeTensor()}

    class FakeModel:
        def __init__(self) -> None:
            self.inference_count = 0

        def get_image_features(self, **_kwargs: object) -> FakeTensor:
            self.inference_count += 1
            return FakeTensor()

    fake_model = FakeModel()
    fake_torch = SimpleNamespace(
        float16="float16",
        inference_mode=nullcontext,
        nn=SimpleNamespace(
            functional=SimpleNamespace(normalize=lambda value, **_kwargs: value)
        ),
    )
    embedder = LocalSiglipVisualEmbedder()
    load_attempts: list[str] = []

    def load_cuda() -> bool:
        load_attempts.append("cuda")
        embedder._torch = fake_torch
        embedder._processor = FakeProcessor()
        embedder._model = fake_model
        embedder._device = "cuda"
        embedder._active_model_id = embedder._configured_model_id
        return True

    monkeypatch.setattr(embedder, "_load_model", load_cuda)
    image = Image.new("RGB", (8, 8), color="blue")
    embedder.embed_images([image])
    assert embedder.model_id == FALLBACK_VISUAL_MODEL
    assert fake_model.inference_count == 0

    active_metrics[0] = idle
    vectors = embedder.embed_images([image])

    assert load_attempts == ["cuda"]
    assert embedder.model_id == "google/siglip-so400m-patch14-384"
    assert fake_model.inference_count == 1
    assert vectors.shape == (1, 2)


def test_birefnet_switches_to_cpu_during_external_load_then_resumes_cuda(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nnos.gpu.studio.segmenter_birefnet as segmenter_module

    busy = SystemGpuMetrics("RTX 5060 Ti", 62, 3_800, 16_384, 12_584, "test")
    idle = SystemGpuMetrics("RTX 5060 Ti", 5, 800, 16_384, 15_584, "test")
    active_metrics = [busy]
    monkeypatch.setattr(
        segmenter_module,
        "read_system_gpu_metrics",
        lambda: active_metrics[0],
    )
    monkeypatch.setattr(segmenter_module, "current_process_gpu_allocated_mb", lambda: 0)

    class FakeCudaBiRefNet(RmbgBiRefNetBackend):
        def __init__(self) -> None:
            super().__init__()
            self.load_count = 0

        def load(self) -> None:
            self.load_count += 1

        def unload(self) -> None:
            return None

        def segment_rgba(self, image: Image.Image) -> Image.Image:
            return image.convert("RGBA")

    class FakeCpuBackend:
        def __init__(self) -> None:
            self.loaded = False

        def load(self) -> None:
            self.loaded = True

        def unload(self) -> None:
            self.loaded = False

        def segment_rgba(self, image: Image.Image) -> Image.Image:
            return image.convert("RGBA")

    primary = FakeCudaBiRefNet()
    fallback = FakeCpuBackend()
    segmenter = BiRefNetSegmenter(primary_backend=primary, fallback_backend=fallback)
    image = Image.new("RGB", (16, 16), color="white")

    segmenter.segment_rgba(image)
    assert segmenter.using_cpu_fallback is True
    assert primary.load_count == 0
    assert fallback.loaded is True

    active_metrics[0] = idle
    segmenter.segment_rgba(image)
    assert segmenter.using_cpu_fallback is False
    assert primary.load_count == 1
    assert fallback.loaded is False


def test_master_bar_gpu_label_shows_live_metrics_and_automatic_yield() -> None:
    snapshot = MissionControlSnapshot(
        captured_at=datetime(2026, 12, 8, tzinfo=KST),
        inventory=InventorySnapshot((), 0, 0, 0),
        budgets=(
            BudgetBucketSnapshot("intake", 0, 5_000_000, "NORMAL"),
            BudgetBucketSnapshot("ops", 0, 5_000_000, "NORMAL"),
        ),
        gpu_tier="NONE",
        gpu_allocated_mb=1_240,
        gpu_total_mb=16_384,
        checkpoints=(CheckpointSnapshot("IDLE", "IDLE", False, None),),
        next_day_10am_reserved=False,
        exceptions=(),
        channel_health=(ChannelHealthSnapshot("bunjang", "idle"),),
        gpu_util_pct=12,
        gpu_name="NVIDIA GeForce RTX 5060 Ti",
    )

    assert format_gpu_label(snapshot) == "RTX 5060 Ti · GPU 12% · 1,240/16,384 MB"
    busy_snapshot = replace(
        snapshot,
        gpu_allocated_mb=11_400,
        gpu_util_pct=84,
        gpu_external_busy=True,
    )
    assert format_gpu_label(busy_snapshot) == (
        "RTX 5060 Ti · GPU 84% · 11,400/16,384 MB · GPU 자동 양보"
    )
