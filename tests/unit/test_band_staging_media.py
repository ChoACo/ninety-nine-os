from __future__ import annotations

import io
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from nnos.channels.band.staging_media import (
    BandStagingMedia,
    cleanup_staging_for_paths,
)
from nnos.config.paths import StorageConfig


class _Page:
    url = "https://m.bunjang.co.kr/products/123456789"

    def set_default_timeout(self, _timeout: int) -> None:
        pass

    def goto(self, _url: str, **_kwargs: object) -> None:
        pass

    def wait_for_timeout(self, _timeout: int) -> None:
        pass

    def evaluate(self, expression: str) -> object:
        if "window.scrollTo" in expression:
            return None
        return [
            f"https://media.bunjang.co.kr/product/123456789_{index}_1_w1200.jpg"
            for index in range(1, 4)
        ]


class _Transport:
    def __init__(self) -> None:
        self.page = _Page()

    def open(self, *, background: bool) -> SimpleNamespace:
        assert background is False
        return SimpleNamespace(connected=True)

    def acquire_session(self, _purpose: str) -> object:
        return nullcontext()

    def ensure_single_tab(self) -> None:
        pass

    def acquire_primary_page(self) -> _Page:
        return self.page


class _ImageResponse(io.BytesIO):
    def __enter__(self) -> _ImageResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def _jpeg_bytes() -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (20, 20), "navy").save(stream, format="JPEG")
    return stream.getvalue()


@pytest.fixture
def staging(tmp_path: Path) -> BandStagingMedia:
    storage = StorageConfig.load(app_root=tmp_path / "app")
    return BandStagingMedia(storage, _Transport())


def test_stages_ordered_bunjang_photos_and_cleans_only_after_verified_success(
    staging: BandStagingMedia,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nnos.channels.band.staging_media.urlopen",
        lambda *_args, **_kwargs: _ImageResponse(_jpeg_bytes()),
    )

    folder, paths = staging.stage(sku_id="sku-001", pid="123456789")

    assert folder == folder.parent / "123456789"
    assert [path.name for path in paths] == ["01.jpg", "02.jpg", "03.jpg"]
    assert all(path.is_file() for path in paths)
    assert cleanup_staging_for_paths(staging, paths)
    assert not folder.exists()


def test_failed_download_keeps_hidden_staging_folder_for_retry(
    staging: BandStagingMedia,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_download(*_args: object, **_kwargs: object) -> _ImageResponse:
        raise OSError("simulated CDN failure")

    monkeypatch.setattr("nnos.channels.band.staging_media.urlopen", fail_download)

    with pytest.raises(RuntimeError, match="사진 다운로드 실패"):
        staging.stage(sku_id="sku-002", pid="123456789")

    assert (staging._root / "123456789").is_dir()


def test_cleanup_rejects_any_directory_outside_internal_staging(
    staging: BandStagingMedia, tmp_path: Path
) -> None:
    external = tmp_path / "Desktop" / "originals"
    external.mkdir(parents=True)

    with pytest.raises(ValueError, match="허용된 경로 밖"):
        staging.cleanup(external)

    assert external.is_dir()
