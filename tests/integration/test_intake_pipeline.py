from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from nnos.bootstrap import NnosRuntime
from nnos.config.paths import StorageConfig
from nnos.domain.enums import (
    BudgetBucket,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    ShotType,
    SkuState,
)
from nnos.gpu._studio_types import (
    StudioAssetBundle,
    StudioPipelineSpec,
    StudioRenderResult,
    VtonRenderOutcome,
)
from nnos.gpu.label_ocr import LocalLabelFacts
from nnos.gpu.shot_and_rag import encode_f16_vector
from nnos.gpu.vram_orchestrator import GpuError, GPUTier
from nnos.gpu.worker import LocalPerceptionResult
from nnos.ledger import (
    LedgerDatabase,
    LedgerUnitOfWork,
    ListingRepository,
    OutboxRepository,
    SkuRepository,
)
from nnos.orchestrator.intake_pipeline import IntakePipeline


class FakeGpuWorker:
    def __init__(self) -> None:
        self.perception_calls = 0
        self.studio_calls = 0

    def perceive_product(
        self,
        image_paths: Sequence[str | Path],
        *,
        top_k: int = 3,
        min_similarity: float = 0.8,
        timeout_sec: float | None = None,
    ) -> tuple[LocalPerceptionResult, ...]:
        self.perception_calls += 1
        values: list[LocalPerceptionResult] = []
        facts = LocalLabelFacts(
            brand="BARBOUR",
            size="L",
            category="자켓",
            gender_target=GenderTarget.MEN,
            material="면",
            confidence=0.99,
        )
        for index, path in enumerate(image_paths):
            shot = ShotType.FRONT if index == 0 else ShotType.BACK
            values.append(
                LocalPerceptionResult(
                    image_path=str(path),
                    shot_type=shot,
                    shot_confidence=0.99,
                    detected_brand_hint="BARBOUR",
                    detected_size_hint="L",
                    detected_category_hint="자켓",
                    detected_gender_hint=GenderTarget.MEN,
                    detected_material_hint="면",
                    can_skip_paid_ai_for_band=True,
                    label_facts=facts,
                    embedding_model_id="test-siglip" if index == 0 else None,
                    embedding_f16=(
                        encode_f16_vector((1.0, 0.0, 0.0, 0.0)) if index == 0 else None
                    ),
                )
            )
        return tuple(values)

    def render_studio_assets(
        self,
        sku_id: str,
        front_back_paths: Sequence[str | Path] | str | Path,
        spec: StudioPipelineSpec,
        *,
        timeout_sec: float | None = None,
    ) -> StudioAssetBundle:
        self.studio_calls += 1
        paths = (
            [front_back_paths]
            if isinstance(front_back_paths, str | Path)
            else list(front_back_paths)
        )
        results: list[StudioRenderResult] = []
        for path in paths:
            output = spec.output_dir / f"{Path(path).stem}_studio.jpg"
            Image.new("RGB", (128, 128), (200, 200, 200)).save(output, format="JPEG")
            results.append(
                StudioRenderResult(
                    output_image_path=output,
                    output_sha256="b" * 64,
                    media_role=MediaRole.STUDIO_SHADOW,
                    plugin_id="fake-studio",
                    tier=GPUTier.TIER_B_STUDIO,
                )
            )
        return StudioAssetBundle(
            sku_id=sku_id,
            studio_results=tuple(results),
            vton_outcome=VtonRenderOutcome(succeeded=False, skipped=True),
        )


class MissingGpuDependenciesWorker(FakeGpuWorker):
    def perceive_product(
        self,
        image_paths: Sequence[str | Path],
        *,
        top_k: int = 3,
        min_similarity: float = 0.8,
        timeout_sec: float | None = None,
    ) -> tuple[LocalPerceptionResult, ...]:
        self.perception_calls += 1
        raise GpuError("SigLIP requires optional dependencies 'torch' and 'transformers'")


class FakeOpenRouter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def call_role(self, role: str, prompt: str, **kwargs: Any) -> SimpleNamespace:
        self.calls.append({"role": role, "prompt": prompt, **kwargs})
        return SimpleNamespace(
            data={
                "brand": "BARBOUR",
                "gender_target": "MEN",
                "category": "자켓",
                "size": "L",
                "size_source": "neck_tag",
                "material": "면",
                "measurements": {"chest_cm": 99, "length_cm": 88},
                "measurement_source": "tape_measure",
                "item_comment": (
                    "카라와 포켓 플랩 디테일이 보입니다. "
                    "균형 잡힌 실루엣이 돋보입니다."
                ),
                "styling": "데님 팬츠와 로퍼를 매치해 단정하게 연출할 수 있습니다.",
                "condition": "사용감 적음",
                "condition_notes": "양호",
                "seo_title": "바버 자켓 L",
                "description": "바버 브랜드의 상태 좋은 자켓입니다.",
                "ai_suggested_price": 55_000,
                "estimated_measurements": {},
            }
        )


def _photos(root: Path) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    paths = [root / "front.jpg", root / "back.jpg"]
    Image.new("RGB", (320, 240), (120, 80, 50)).save(paths[0], format="JPEG")
    Image.new("RGB", (320, 240), (50, 80, 120)).save(paths[1], format="JPEG")
    return paths


def _storage(root: Path) -> StorageConfig:
    return StorageConfig.load(
        app_root=root / "app",
        ledger_db_path=root / "ledger.sqlite3",
        hot_media_root=root / "hot",
        cold_archive_root=root / "cold",
        model_cache_root=root / "models",
        forensics_root=root / "forensics",
    )


def test_intake_runs_local_then_intake_bucket_and_enqueues_all_channels(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "intake.sqlite3") as db:
        gpu = FakeGpuWorker()
        openrouter = FakeOpenRouter()
        pipeline = IntakePipeline(
            db,
            _storage(tmp_path),
            gpu,
            openrouter,  # type: ignore[arg-type]
        )
        result = pipeline.ingest_garment_groups(
            [_photos(tmp_path / "incoming")],
            sourcing_cost_krw=12_000,
        )

        assert len(result.created_sku_ids) == 1
        assert result.errors == ()
        assert gpu.perception_calls == 1
        assert gpu.studio_calls == 1
        assert result.local_perception_count == 2
        assert result.paid_ai_calls == 1
        assert len(openrouter.calls) == 1
        assert openrouter.calls[0]["role"] == "writing"
        assert openrouter.calls[0]["bucket"] == BudgetBucket.INTAKE

        sku_id = result.created_sku_ids[0]
        sku = SkuRepository(db).get_sku(sku_id)
        assert sku is not None
        assert sku.state == SkuState.ANALYZED
        assert sku.base_list_price_krw == 55_000
        assert sku.title.startswith("[L] BARBOUR")
        assert sku.measurements == {}
        assert "Measurements" not in sku.description
        assert "[ STYLING ]" in sku.description
        assert sku.attributes["ai_suggested_price_krw"] == 55_000
        assert sku.attributes["bunjang_category_id"] == 320300400
        listings = ListingRepository(db).list_for_sku(sku_id)
        assert {item.channel_code for item in listings} == {
            ChannelCode.BUNJANG,
            ChannelCode.FRUITS,
            ChannelCode.BAND,
        }
        assert all(item.listing_status == ListingStatus.DRAFT for item in listings)
        jobs = OutboxRepository(db).list_jobs(sku_id=sku_id)
        assert len(jobs) == 3
        assert all(job.priority == 100 for job in jobs)
        assert all(job.job_type.value == "PUBLISH" for job in jobs)
        band_job = next(job for job in jobs if job.channel_code == ChannelCode.BAND)
        fruits_job = next(job for job in jobs if job.channel_code == ChannelCode.FRUITS)
        assert band_job.payload["scheduled_for_kst"].endswith("+09:00")
        assert fruits_job.payload["extra_payload"]["dry_run"] is False

        duplicate = pipeline.ingest_garment_groups([_photos(tmp_path / "incoming")])
        assert duplicate.created_sku_ids == ()
        assert len(duplicate.skipped_duplicate_uids) == 1
        assert duplicate.paid_ai_calls == 0
        assert gpu.perception_calls == 1
        assert len(openrouter.calls) == 1
        assert len(SkuRepository(db).list_by_state(SkuState.ANALYZED)) == 1


def test_band_with_complete_local_facts_skips_paid_ai(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "band-intake.sqlite3") as db:
        gpu = FakeGpuWorker()
        result = IntakePipeline(
            db,
            _storage(tmp_path),
            gpu,
            None,
        ).ingest_garment_groups(
            [_photos(tmp_path / "band-incoming")],
            target_channels=(ChannelCode.BAND,),
        )

        assert result.errors == ()
        assert len(result.created_sku_ids) == 1
        assert result.paid_ai_calls == 0
        assert gpu.perception_calls == 1
        assert gpu.studio_calls == 1
        sku_id = result.created_sku_ids[0]
        assert len(ListingRepository(db).list_for_sku(sku_id)) == 1
        assert len(OutboxRepository(db).list_jobs(sku_id=sku_id)) == 1


def test_gpu_dependency_error_falls_back_to_openrouter_intake(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "gpu-fallback.sqlite3") as db:
        gpu = MissingGpuDependenciesWorker()
        openrouter = FakeOpenRouter()
        result = IntakePipeline(
            db,
            _storage(tmp_path),
            gpu,
            openrouter,  # type: ignore[arg-type]
        ).ingest_garment_groups(
            [_photos(tmp_path / "gpu-fallback-incoming")],
            sourcing_cost_krw=12_000,
            enable_studio=True,
        )

        assert result.errors == ()
        assert len(result.created_sku_ids) == 1
        assert result.paid_ai_calls == 1
        assert result.local_perception_count == 0
        assert gpu.studio_calls == 0
        assert len(openrouter.calls) == 1
        assert openrouter.calls[0]["bucket"] == BudgetBucket.INTAKE

        sku = SkuRepository(db).get_sku(result.created_sku_ids[0])
        assert sku is not None
        assert sku.state == SkuState.ANALYZED
        assert sku.brand == "BARBOUR"
        assert sku.category == "자켓"
        assert sku.size == "L"
        assert sku.base_list_price_krw == 55_000


def test_intake_persists_standard_shot_order_and_prioritizes_studio_front(
    tmp_path: Path,
) -> None:
    shot_sequence = (
        ("care", ShotType.CARE_LABEL),
        ("tag", ShotType.TAG),
        ("defect", ShotType.DEFECT),
        ("detail", ShotType.DETAIL),
        ("upper", ShotType.UPPER),
        ("back", ShotType.BACK),
        ("front", ShotType.FRONT),
    )
    shot_by_digest: dict[str, ShotType] = {}

    class OutOfOrderGpu(FakeGpuWorker):
        def perceive_product(
            self,
            image_paths: Sequence[str | Path],
            *,
            top_k: int = 3,
            min_similarity: float = 0.8,
            timeout_sec: float | None = None,
        ) -> tuple[LocalPerceptionResult, ...]:
            result: list[LocalPerceptionResult] = []
            for path in image_paths:
                shot = shot_by_digest[Path(path).stem.removesuffix("_1200")]
                is_front = shot == ShotType.FRONT
                result.append(
                    LocalPerceptionResult(
                        image_path=str(path),
                        shot_type=shot,
                        shot_confidence=0.99,
                        detected_brand_hint="BARBOUR" if is_front else "",
                        detected_size_hint="L" if is_front else "",
                        detected_category_hint="코트" if is_front else "",
                        embedding_model_id="test-siglip" if is_front else None,
                        embedding_f16=(
                            encode_f16_vector((1.0, 0.0, 0.0, 0.0)) if is_front else None
                        ),
                    )
                )
            return tuple(result)

    with LedgerDatabase(tmp_path / "shot-order.sqlite3") as db:
        gpu = OutOfOrderGpu()
        photos = [
            _write_named_photo(tmp_path / "incoming", f"{name}.jpg", index)
            for index, (name, _shot) in enumerate(shot_sequence)
        ]
        shot_by_digest.update(
            {
                hashlib.sha256(photo.read_bytes()).hexdigest()[:16]: shot
                for photo, (_name, shot) in zip(photos, shot_sequence, strict=True)
            }
        )
        result = IntakePipeline(
            db,
            _storage(tmp_path),
            gpu,
            FakeOpenRouter(),  # type: ignore[arg-type]
        ).ingest_garment_groups(
            [photos],
            enable_studio=True,
        )

        assert result.errors == ()
        sku_id = result.created_sku_ids[0]
        media = SkuRepository(db).list_media(sku_id)
        originals = [item for item in media if item.media_role == MediaRole.ORIGINAL]
        assert [item.shot_type for item in originals] == [
            ShotType.FRONT,
            ShotType.BACK,
            ShotType.UPPER,
            ShotType.DETAIL,
            ShotType.TAG,
            ShotType.CARE_LABEL,
            ShotType.DEFECT,
        ]
        assert [item.sort_order for item in originals] == list(range(7))
        assert media[0].media_role == MediaRole.STUDIO_SHADOW
        assert media[0].shot_type == ShotType.FRONT
        assert media[0].is_primary
        assert Path(media[0].original_path).is_file()
        assert all(Path(item.original_path).is_file() for item in originals)
        listing = ListingRepository(db).list_for_sku(sku_id)[0]
        assert listing.channel_payload["media_paths"][0] == media[0].original_path


def test_regroup_orders_vault_hash_files_by_media_capture_time(tmp_path: Path) -> None:
    names = sorted(
        f"{hashlib.sha256(f'vault-{index}'.encode()).hexdigest()}_1200.jpg"
        for index in range(6)
    )
    capture_order = [names[3], names[0], names[5], names[2], names[1], names[4]]
    captured_at = [
        datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC) + timedelta(seconds=30 * index)
        for index in range(3)
    ] + [
        datetime(2026, 12, 2, 15, 0, 0, tzinfo=UTC) + timedelta(seconds=30 * index)
        for index in range(3)
    ]
    shot_types = (
        ShotType.FRONT,
        ShotType.BACK,
        ShotType.DETAIL,
        ShotType.FRONT,
        ShotType.BACK,
        ShotType.DETAIL,
    )
    vault = tmp_path / "media_vault"
    photo_specs = [
        (_write_named_photo(vault, name, index), moment, shot_type)
        for index, (name, moment, shot_type) in enumerate(
            zip(capture_order, captured_at, shot_types, strict=True)
        )
    ]

    with LedgerDatabase(tmp_path / "regroup.sqlite3") as db:
        source_id = _create_photographed_sku(db, "VAULT", photo_specs)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = LedgerUnitOfWork(db)

        created_ids = runtime.regroup_studio_sku(source_id)

        assert len(created_ids) == 2
        repository = SkuRepository(db)
        grouped_names = [
            [Path(item.original_path).name for item in repository.list_media(sku_id)]
            for sku_id in created_ids
        ]
        assert grouped_names == [capture_order[:3], capture_order[3:]]
        source = repository.get_sku(source_id)
        assert source is not None
        assert source.state == SkuState.LIQUIDATED


def _create_photographed_sku(
    db: LedgerDatabase,
    suffix: str,
    photo_specs: Sequence[tuple[Path, datetime, ShotType]],
) -> str:
    uow = LedgerUnitOfWork(db)
    repository = SkuRepository(db)
    sku = uow.register_sku(
        sku_code=f"NN-REGROUP-{suffix}",
        content_uid=f"regroup-content-{suffix}",
        title=f"Regroup item {suffix}",
        brand="Test Brand",
        size="M",
        base_list_price_krw=25_000,
    )
    for index, (path, captured_at, shot_type) in enumerate(photo_specs):
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(path),
            original_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            shot_type=shot_type,
            sort_order=index,
            is_primary=index == 0,
            captured_at=captured_at.isoformat(),
        )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.PHOTOGRAPHED,
        event_type="SKU_PHOTOGRAPHED",
        actor="intake_test",
    )
    return sku.sku_id


def _write_named_photo(root: Path, name: str, color_index: int) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    Image.new("RGB", (100, 120), ((color_index * 20) % 255, 40, 80)).save(path, format="JPEG")
    return path
