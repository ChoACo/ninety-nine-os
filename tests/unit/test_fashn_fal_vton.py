"""Unit tests for PR-4.14 commercial fal.ai FASHN try-on backend."""

from __future__ import annotations

import base64
import hashlib
import io
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import GenderTarget, MediaRole, ShotType
from nnos.gpu._studio_types import (
    StudioRenderResult,
    StudioRenderSpec,
    VtonRenderOutcome,
)
from nnos.gpu.studio.vton_catvton import CatVTONPlugin, ModelTemplateRegistry
from nnos.gpu.studio.vton_fashn_fal import (
    DEFAULT_FASHN_ENDPOINT_URL,
    DEFAULT_FASHN_MODEL_ID,
    FASHN_ESTIMATED_COST_KRW,
    FASHN_ESTIMATED_COST_USD,
    FASHN_LOCAL_VRAM_MB,
    FalFashnVtonBackend,
    FashnHttpError,
    encode_jpeg_data_uri,
    map_fashn_category,
    resolve_fal_api_key,
)
from nnos.gpu.vram_orchestrator import GPUTier
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

_FAL_KEY = "key_id:key_secret"


class FakeTransport:
    """Deterministic JSON POST/GET transport that records every request."""

    def __init__(
        self,
        response: Mapping[str, Any] | None = None,
        *,
        image_bytes: bytes | None = None,
        error: Exception | None = None,
    ) -> None:
        self.response = dict(response or {})
        self.image_bytes = image_bytes
        self.error = error
        self.posts: list[tuple[str, dict[str, str], dict[str, Any], float]] = []
        self.downloads: list[tuple[str, float]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        self.posts.append((url, dict(headers), dict(payload), timeout_sec))
        if self.error is not None:
            raise self.error
        return self.response

    def get_bytes(self, url: str, *, timeout_sec: float) -> bytes:
        self.downloads.append((url, timeout_sec))
        assert self.image_bytes is not None
        return self.image_bytes


def _jpeg_bytes(
    *,
    size: tuple[int, int] = (96, 128),
    color: tuple[int, int, int] = (35, 70, 110),
    orientation: int | None = None,
) -> bytes:
    image = Image.new("RGB", size, color)
    exif = Image.Exif()
    if orientation is not None:
        exif[274] = orientation
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()


def _template(tmp_path: Path) -> Path:
    registry = ModelTemplateRegistry.seed_minimal_templates(tmp_path / "templates")
    return registry.resolve("mens_minimal_01")


def _write_garment(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (320, 420), (170, 180, 190))
    image.save(path, format="JPEG", quality=92)
    return path


def _data_uri(payload: str) -> bytes:
    _, separator, encoded = payload.partition(",")
    assert separator == "," and payload.startswith("data:image/jpeg;base64,")
    return base64.b64decode(encoded)


def _data_uri_response(image_bytes: bytes) -> dict[str, Any]:
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return {"images": [{"url": f"data:image/jpeg;base64,{encoded}"}]}


def test_backend_is_zero_vram_remote_tier_and_implements_vton_lifecycle(
    tmp_path: Path,
) -> None:
    backend = FalFashnVtonBackend(api_key=_FAL_KEY, transport=FakeTransport())

    assert backend.tier == GPUTier.NONE
    assert backend.estimated_vram_mb == FASHN_LOCAL_VRAM_MB == 0
    assert backend.fashn_model_id == DEFAULT_FASHN_MODEL_ID
    assert backend.endpoint_url == DEFAULT_FASHN_ENDPOINT_URL
    assert backend.is_loaded is False
    backend.load()
    assert backend.is_loaded is True
    backend.unload()
    assert backend.is_loaded is False
    _ = tmp_path


def test_generate_tryon_sends_key_auth_data_uri_and_quality_payload(
    tmp_path: Path,
) -> None:
    expected_result = _jpeg_bytes()
    transport = FakeTransport(_data_uri_response(expected_result))
    backend = FalFashnVtonBackend(api_key=_FAL_KEY, transport=transport)
    template_path = _template(tmp_path)

    result = backend.generate_tryon(
        Image.new("RGB", (320, 420), (10, 20, 30)),
        template_path,
        "upper",
    )

    assert isinstance(result, Image.Image)
    assert result.size == (96, 128)
    assert len(transport.posts) == 1
    url, headers, payload, timeout_sec = transport.posts[0]
    assert url == "https://fal.run/fal-ai/fashn/tryon/v1.5"
    assert headers["Authorization"] == f"Key {_FAL_KEY}"
    assert headers["Content-Type"] == "application/json"
    assert timeout_sec > 0
    assert payload["category"] == "tops"
    assert payload["mode"] == "quality"
    assert payload["garment_photo_type"] == "flat-lay"
    assert payload["num_samples"] == 1
    assert payload["output_format"] == "jpeg"
    assert payload["sync_mode"] is True
    model_image = _data_uri(str(payload["model_image"]))
    garment_image = _data_uri(str(payload["garment_image"]))
    with Image.open(io.BytesIO(model_image)) as opened:
        assert opened.size == (768, 1_024)
    with Image.open(io.BytesIO(garment_image)) as opened:
        assert opened.size == (320, 420)


@pytest.mark.parametrize(
    ("garment_part", "expected"),
    [
        ("upper", "tops"),
        ("lower", "bottoms"),
        ("overall", "one-pieces"),
        ("원피스", "one-pieces"),
        ("unknown-part", "auto"),
    ],
)
def test_category_mapping_matches_fashn_contract(garment_part: str, expected: str) -> None:
    assert map_fashn_category(garment_part) == expected


def test_encode_jpeg_data_uri_applies_exif_orientation() -> None:
    raw = _jpeg_bytes(size=(40, 80), orientation=6)
    with Image.open(io.BytesIO(raw)) as opened:
        data_uri = encode_jpeg_data_uri(opened)
    assert data_uri.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(_data_uri(data_uri))) as decoded:
        assert decoded.size == (80, 40)


def test_https_result_url_is_downloaded_and_decoded(tmp_path: Path) -> None:
    result_bytes = _jpeg_bytes(size=(70, 90), color=(200, 10, 10))
    transport = FakeTransport(
        {"images": [{"url": "https://fal.media/files/result.jpg"}]},
        image_bytes=result_bytes,
    )
    backend = FalFashnVtonBackend(api_key=_FAL_KEY, transport=transport)

    result = backend.generate_tryon(
        Image.new("RGB", (64, 64), (1, 2, 3)),
        _template(tmp_path),
        "lower",
    )

    assert result.size == (70, 90)
    assert transport.downloads == [("https://fal.media/files/result.jpg", 120.0)]
    assert transport.posts[0][2]["category"] == "bottoms"


def test_secure_store_key_precedes_environment_key() -> None:
    class Store:
        def get(self, name: str) -> str:
            assert name == "fal_api_key"
            return "stored-key"

    assert resolve_fal_api_key(Store(), environ={"FAL_KEY": "env-key"}) == "stored-key"  # type: ignore[arg-type]
    assert resolve_fal_api_key(None, environ={"FAL_KEY": "env-key"}) == "env-key"
    assert resolve_fal_api_key(None, environ={}) == ""


def test_missing_key_fails_before_any_http_call_and_preserves_studio_cuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FAL_KEY", raising=False)
    template_path = _template(tmp_path)
    source = _write_garment(tmp_path / "raw" / "front.jpg")
    studio_cut = _write_garment(tmp_path / "studio" / "front.jpg")
    source_bytes = source.read_bytes()
    studio_bytes = studio_cut.read_bytes()
    out_dir = tmp_path / "studio"
    transport = FakeTransport(_data_uri_response(_jpeg_bytes()))
    backend = FalFashnVtonBackend(transport=transport)
    plugin = CatVTONPlugin(
        backend=backend,
        template_registry=ModelTemplateRegistry(templates={"mens_minimal_01": template_path}),
        output_dir=out_dir,
        tier=GPUTier.NONE,
        estimated_vram_mb=0,
    )
    spec = StudioRenderSpec(
        sku_id="sku_missing_key",
        source_image_path=source,
        output_image_path=out_dir / "vton_front.jpg",
        media_role=MediaRole.STUDIO_VTON,
        enable_virtual_tryon=True,
        model_template_id="mens_minimal_01",
        garment_category="상의",
        output_dir=out_dir,
    )

    outcome = plugin.execute_tryon(spec, protected_paths=(studio_cut,))

    assert outcome.succeeded is False
    assert outcome.error_type == "FashnConfigurationError"
    assert outcome.fallback_preserved is True
    assert transport.posts == []
    assert source.read_bytes() == source_bytes
    assert studio_cut.read_bytes() == studio_bytes
    assert not (out_dir / "vton_front.jpg").exists()


def test_http_error_is_isolated_and_never_overwrites_studio_cuts(tmp_path: Path) -> None:
    template_path = _template(tmp_path)
    source = _write_garment(tmp_path / "raw" / "coat.jpg")
    studio_cut = _write_garment(tmp_path / "studio" / "coat.jpg")
    source_bytes = source.read_bytes()
    studio_bytes = studio_cut.read_bytes()
    out_dir = tmp_path / "studio"
    transport = FakeTransport(error=FashnHttpError(429, "rate limit exceeded"))
    backend = FalFashnVtonBackend(api_key=_FAL_KEY, transport=transport)
    plugin = CatVTONPlugin(
        backend=backend,
        template_registry=ModelTemplateRegistry(templates={"mens_minimal_01": template_path}),
        output_dir=out_dir,
        tier=GPUTier.NONE,
        estimated_vram_mb=0,
    )
    spec = StudioRenderSpec(
        sku_id="sku_http_error",
        source_image_path=source,
        output_image_path=out_dir / "vton_coat.jpg",
        media_role=MediaRole.STUDIO_VTON,
        enable_virtual_tryon=True,
        model_template_id="mens_minimal_01",
        garment_category="코트",
        output_dir=out_dir,
    )

    outcome = plugin.execute_tryon(spec, protected_paths=(studio_cut,))

    assert outcome.succeeded is False
    assert outcome.skipped is False
    assert outcome.error_type == "FashnHttpError"
    assert outcome.error_detail is not None and "429" in outcome.error_detail
    assert outcome.fallback_preserved is True
    assert len(transport.posts) == 1
    assert source.read_bytes() == source_bytes
    assert studio_cut.read_bytes() == studio_bytes
    assert not (out_dir / "vton_coat.jpg").exists()


def test_plugin_success_writes_only_vton_file_and_preserves_sources(tmp_path: Path) -> None:
    result_bytes = _jpeg_bytes(size=(70, 90), color=(12, 200, 80))
    transport = FakeTransport(_data_uri_response(result_bytes))
    backend = FalFashnVtonBackend(api_key=_FAL_KEY, transport=transport)
    template_path = _template(tmp_path)
    source = _write_garment(tmp_path / "raw" / "front.jpg")
    studio_cut = _write_garment(tmp_path / "studio" / "front.jpg")
    source_bytes = source.read_bytes()
    studio_bytes = studio_cut.read_bytes()
    out_dir = tmp_path / "studio"
    plugin = CatVTONPlugin(
        backend=backend,
        template_registry=ModelTemplateRegistry(templates={"mens_minimal_01": template_path}),
        output_dir=out_dir,
        model_id="vton_fashn_fal",
        estimated_vram_mb=0,
        tier=GPUTier.NONE,
    )
    spec = StudioRenderSpec(
        sku_id="sku_success",
        source_image_path=studio_cut,
        output_image_path=out_dir / "vton_front.jpg",
        media_role=MediaRole.STUDIO_VTON,
        enable_virtual_tryon=True,
        model_template_id="mens_minimal_01",
        garment_category="상의",
        output_dir=out_dir,
    )

    outcome = plugin.execute_tryon(spec, protected_paths=(source, studio_cut))

    assert outcome.succeeded is True
    assert outcome.skipped is False
    assert outcome.fallback_preserved is True
    assert outcome.vram_released is True
    assert outcome.output_image_path == out_dir / "vton_front.jpg"
    assert outcome.render_result is not None
    assert outcome.render_result.tier == GPUTier.NONE
    assert outcome.render_result.plugin_id == "vton_fashn_fal"
    assert (out_dir / "vton_front.jpg").is_file()
    assert source.read_bytes() == source_bytes
    assert studio_cut.read_bytes() == studio_bytes
    with Image.open(out_dir / "vton_front.jpg") as rendered:
        assert rendered.size == (70, 90)
    assert plugin.is_loaded is False


def test_fashn_cost_constants_match_manual_confirmation_copy() -> None:
    assert FASHN_ESTIMATED_COST_USD == pytest.approx(0.075)
    assert FASHN_ESTIMATED_COST_KRW == 100


class _StubPremiumWorker:
    def __init__(self) -> None:
        self.specs: list[StudioRenderSpec] = []
        self.protected_paths: list[tuple[Path, ...]] = []

    def run_virtual_tryon(
        self,
        spec: StudioRenderSpec,
        *,
        plugin: object,
        release_after_batch: bool,
        protected_paths: tuple[Path, ...],
    ) -> VtonRenderOutcome:
        assert isinstance(plugin, CatVTONPlugin)
        assert plugin.tier == GPUTier.NONE
        assert release_after_batch is True
        self.specs.append(spec)
        self.protected_paths.append(protected_paths)
        spec.output_image_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (9, 9, 9)).save(spec.output_image_path, format="JPEG")
        digest = hashlib.sha256(spec.output_image_path.read_bytes()).hexdigest()
        return VtonRenderOutcome(
            succeeded=True,
            fallback_preserved=True,
            render_result=StudioRenderResult(
                output_image_path=spec.output_image_path,
                output_sha256=digest,
                media_role=MediaRole.STUDIO_VTON,
                plugin_id="vton_fashn_fal",
                tier=GPUTier.NONE,
            ),
            output_image_path=spec.output_image_path,
            template_id="womens_minimal_01",
            vram_released=True,
        )


def test_runtime_prefers_studio_cutout_registers_vton_and_preserves_existing_media(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "premium-runtime.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        repository = SkuRepository(db)
        sku = uow.register_sku(
            sku_code="NN-PREMIUM-001",
            content_uid="premium-runtime-content-001",
            title="프리미엄 코트",
            category="코트",
            gender_target=GenderTarget.WOMEN,
        )
        original = _write_garment(tmp_path / "raw" / "front.jpg")
        studio_cut = _write_garment(tmp_path / "studio" / "front.jpg")
        original_digest = hashlib.sha256(original.read_bytes()).hexdigest()
        studio_digest = hashlib.sha256(studio_cut.read_bytes()).hexdigest()
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(original),
            original_sha256=original_digest,
            shot_type=ShotType.FRONT,
            sort_order=0,
            is_primary=True,
        )
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(studio_cut),
            original_sha256=studio_digest,
            shot_type=ShotType.FRONT,
            media_role=MediaRole.STUDIO_SHADOW,
            sort_order=1,
            studio_path=str(studio_cut),
            studio_sha256=studio_digest,
        )
        original_bytes = original.read_bytes()
        studio_bytes = studio_cut.read_bytes()
        worker = _StubPremiumWorker()
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")
        runtime.gpu_worker = worker
        runtime.fal_vton_backend = FalFashnVtonBackend(
            api_key=_FAL_KEY,
            transport=FakeTransport(_data_uri_response(_jpeg_bytes())),
        )

        first = runtime.render_premium_tryon(sku.sku_id)
        second = runtime.render_premium_tryon(sku.sku_id)

        rendered_path = Path(first[0])
        assert first == second == (str(rendered_path),)
        assert rendered_path.name == "vton_front.jpg"
        assert rendered_path.parent == tmp_path / "media" / sku.sku_code / "studio"
        assert rendered_path.is_file()
        assert worker.specs[0].source_image_path == studio_cut
        assert worker.specs[0].garment_part == "upper"
        assert worker.specs[0].extra_options["gender_target"] == GenderTarget.WOMEN
        assert original in worker.protected_paths[0]
        assert studio_cut in worker.protected_paths[0]
        assert original.read_bytes() == original_bytes
        assert studio_cut.read_bytes() == studio_bytes

        media = repository.list_media(sku.sku_id)
        roles = [item.media_role for item in media]
        assert roles.count(MediaRole.ORIGINAL) == 1
        assert roles.count(MediaRole.STUDIO_SHADOW) == 1
        assert roles.count(MediaRole.STUDIO_VTON) == 1
        vton_media = next(item for item in media if item.media_role == MediaRole.STUDIO_VTON)
        assert vton_media.original_path == str(rendered_path)
        assert vton_media.original_sha256 == hashlib.sha256(rendered_path.read_bytes()).hexdigest()

