"""Process-wide GPU serialization lock to prevent PyTorch <-> ONNXRuntime CUDA collisions."""

from __future__ import annotations

import gc
import logging
import threading

logger = logging.getLogger(__name__)

# Single process-wide re-entrant mutex shared by PyTorch CUDA models
# (SigLIP visual embedder, BGE semantic reranker) and ONNXRuntime-GPU
# (BiRefNet / rembg studio cutout) so native CUDA/cuDNN calls never race
# across threads on Windows.
PROCESS_GPU_LOCK = threading.RLock()


def release_cuda_cache_safely() -> None:
    """Release cached PyTorch CUDA memory without raising if torch is absent."""
    with PROCESS_GPU_LOCK:
        try:
            import sys

            torch = sys.modules.get("torch")
            if torch is not None and callable(getattr(torch.cuda, "is_available", None)):
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
        except Exception as exc:
            logger.debug("Ignored %s in release_cuda_cache_safely: %s", type(exc).__name__, exc)
        gc.collect()


__all__ = ["PROCESS_GPU_LOCK", "release_cuda_cache_safely"]
