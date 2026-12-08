"""Download the three local AI models into the OS-managed Hugging Face cache.

Run once with the project's local AI dependencies installed::

    .venv\\Scripts\\python.exe scripts\\download_local_ai_models.py

Model weights are kept under ``NNOS_APP_ROOT/models`` (or the configured model
cache root), never in the Git checkout. Hugging Face's resumable progress bars
are enabled by default.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from nnos.config.paths import StorageConfig
from nnos.gpu.model_loading import model_downloads_allowed

MODEL_REPOSITORIES = (
    "google/siglip-so400m-patch14-384",
    "BAAI/bge-reranker-v2-m3",
    "BAAI/bge-m3",
)


def _directory_size(root: Path) -> int:
    """Return the physical bytes for unique files, following HF cache symlinks."""
    total = 0
    seen: set[str] = set()
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            resolved = str(path.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            total += path.stat().st_size
        except OSError:
            continue
    return total


def _configure_cache(models_root: Path) -> None:
    """Point Hugging Face and Torch to the selected OS models directory."""
    models_root.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = str(models_root)
    os.environ["HUGGINGFACE_HUB_CACHE"] = str(models_root / "hub")
    os.environ["TORCH_HOME"] = str(models_root / "torch")
    os.environ["RAPIDOCR_HOME"] = str(models_root / "rapidocr")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models-dir",
        type=Path,
        help="Models/cache directory (default: NNOS_APP_ROOT/models).",
    )
    parser.add_argument(
        "--model",
        choices=MODEL_REPOSITORIES,
        action="append",
        help="Download only this repository; may be repeated (default: all three).",
    )
    args = parser.parse_args(argv)

    if not model_downloads_allowed():
        print(
            "Model downloads are disabled in offline/test mode. Unset "
            "NNOS_OFFLINE_MODELS and run outside pytest to download.",
            file=sys.stderr,
        )
        return 2

    config = StorageConfig.load()
    models_root = (args.models_dir or config.model_cache_root).expanduser().resolve()
    _configure_cache(models_root)

    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print(
            "huggingface_hub is missing; install the optional models extra with "
            "'.venv\\Scripts\\python.exe -m pip install -e \".[local-ai]\"'.",
            file=sys.stderr,
        )
        return 2

    repositories = args.model or list(MODEL_REPOSITORIES)
    cache_dir = Path(os.environ["HUGGINGFACE_HUB_CACHE"])
    print(f"Model cache: {models_root}")
    for repository in repositories:
        print(f"\nDownloading {repository} …", flush=True)
        try:
            snapshot = Path(snapshot_download(repo_id=repository, cache_dir=str(cache_dir)))
        except Exception as exc:
            print(f"Download failed for {repository}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        repository_cache = cache_dir / f"models--{repository.replace('/', '--')}"
        size_bytes = _directory_size(repository_cache if repository_cache.exists() else snapshot)
        print(f"Saved: {snapshot}")
        print(f"Cache size: {size_bytes:,} bytes ({size_bytes / (1024**3):.2f} GiB)")

    total_bytes = _directory_size(cache_dir)
    print(f"\nAll requested models are cached under {models_root}")
    print(f"Hugging Face cache size: {total_bytes:,} bytes ({total_bytes / (1024**3):.2f} GiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
