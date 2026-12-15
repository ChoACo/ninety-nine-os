"""Studio photo import, grouping, saving, cutout/try-on/lookbook mixin for AnalysisServiceMixin."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from typing import Any
from uuid import uuid4

from nnos.intelligence.grouping import (
    DERIVED_IMAGE_SUFFIXES,
    IGNORED_FOLDER_NAMES,
    discover_images,
)
from nnos.intelligence.openrouter_lookbook import (
    DEFAULT_LOOKBOOK_MODEL,
    normalize_lookbook_jpeg,
)
from nnos.ledger.ai_pricing_cache_repo import AiPricingCacheRepository
from nnos.ledger.grouping_cache_repo import GroupingCacheRepository
from nnos.ledger.user_correction_repo import UserCorrectionRepository

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from . import (
    BudgetBucket,
    CatVTONPlugin,
    FashnConfigurationError,
    GpuError,
    GPUTier,
    LiquidateTransitionCommand,
    MediaRole,
    ModelTemplateError,
    ModelTemplateNotFoundError,
    ModelTemplateRegistry,
    Path,
    ShotType,
    Sku,
    SkuMedia,
    SkuRepository,
    SkuState,
    StudioFolderImportResult,
    VisionCacheRepository,
    _sha256_path,
    build_vton_output_filename,
    capture_time_for_path,
    compute_item_uid,
    group_images_by_capture_time,
    infer_garment_part,
    ingest_paths_to_vault_parallel,
    logger,
    protect_vintage_price,
    remove_title_color_words,
    sort_images_chronologically,
    studio_shadow_original_map,
)

_LOCAL_AI_LOCK = Lock()
_RERANKER_WRAP_LOCK = Lock()


def _run_local_ai(
    operation: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    """Serialize expensive local inference and yield briefly to the UI scheduler."""
    try:
        with _LOCAL_AI_LOCK:
            return operation(*args, **kwargs)
    finally:
        time.sleep(0.01)


STUDIO_VISION_MAX_IMAGE_COUNT = 6
CLEAN_REANALYZE_VISION_MODEL = "google/gemini-2.5-flash"


class AnalysisStudioMediaMixin:
    def _classify_studio_shots(self, paths: list[Path]) -> dict[str, str] | None:
        """Classify thumbnails through the governed Flash-Lite vision path.

        Local SigLIP is opt-in (``NNOS_USE_LOCAL_SIGLIP=1``) so the default
        folder import never loads the multi-gigabyte GPU model. The remote
        ``grouping`` role is the curated Flash-Lite vision shot classifier and
        runs through ``BudgetGovernor`` plus ``AiCacheStore``.
        """
        if self._local_siglip_enabled():
            worker = getattr(self, "gpu_worker", None)
            classifier = getattr(worker, "classify_shots", None)
            if callable(classifier):
                try:
                    local_results = _run_local_ai(classifier, paths)
                    return {
                        str(Path(path)): shot_type.value for path, shot_type, _ in local_results
                    }
                except Exception as exc:
                    logger.warning(
                        "Local SigLIP shot classification unavailable; trying OpenRouter: %s",
                        exc,
                    )
        client = getattr(self, "openrouter_client", None)
        remote_classifier = getattr(client, "classify_shots", None)
        if callable(remote_classifier):
            try:
                remote_results = remote_classifier(paths, bucket=BudgetBucket.INTAKE)
                return {
                    str(Path(path)): str(shot_type) for path, shot_type in remote_results.items()
                }
            except Exception as exc:
                logger.warning("OpenRouter shot classification unavailable: %s", exc)
        return None


    def _group_studio_photos(
        self,
        paths: list[Path],
        *,
        fallback_shot_types: dict[str, str] | None = None,
        captured_times: dict[Path, datetime] | None = None,
    ) -> tuple[list[list[Path]], dict[str, str] | None]:
        shot_types = self._classify_studio_shots(paths) or fallback_shot_types
        ordered_paths = sort_images_chronologically(paths, captured_times)
        type_by_path = shot_types or {}
        cache = GroupingCacheRepository(self.db)
        learned_decisions = cache.get_learned_decisions(
            (cache.sha256_file(path) for path in ordered_paths),
            (type_by_path.get(str(path), ShotType.ETC.value) for path in ordered_paths),
        )
        return (
            group_images_by_capture_time(
                paths,
                shot_types=shot_types,
                captured_times=captured_times,
                learned_decisions=learned_decisions,
            )
            if shot_types is not None
            else group_images_by_capture_time(
                paths,
                captured_times=captured_times,
                learned_decisions=learned_decisions,
            ),
            shot_types,
        )


    def regroup_studio_sku(self, sku_id: str) -> tuple[str, ...]:
        """Rebuild a mistakenly merged SKU as multiple photographed products."""
        repository = SkuRepository(self.db)
        source = repository.get_sku(sku_id)
        if source is None:
            raise ValueError(f"SKU not found: {sku_id}")
        if source.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            raise ValueError("판매/폐기된 상품은 자동 재분할할 수 없습니다.")
        originals = [
            item for item in repository.list_media(sku_id) if item.media_role == MediaRole.ORIGINAL
        ]
        if len(originals) < 2:
            raise ValueError("자동 재분할에는 원본 사진이 2장 이상 필요합니다.")
        by_path = {str(Path(item.original_path)): item for item in originals}
        paths = [Path(item.original_path) for item in originals]
        existing_shot_types = {
            str(Path(item.original_path)): item.shot_type.value for item in originals
        }
        if all(
            value in {ShotType.ETC.value, ShotType.UNKNOWN.value}
            for value in existing_shot_types.values()
        ):
            existing_shot_types = {}
        captured_times: dict[Path, datetime] = {}
        for item in originals:
            if item.captured_at is None:
                continue
            try:
                captured_at = datetime.fromisoformat(item.captured_at)
            except ValueError:
                continue
            if captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=UTC)
            captured_times[Path(item.original_path)] = captured_at
        groups, shot_types = self._group_studio_photos(
            paths,
            fallback_shot_types=existing_shot_types or None,
            captured_times=captured_times,
        )
        if len(groups) < 2:
            raise ValueError("촬영 시각 간격을 찾지 못해 여러 상품으로 나누지 않았습니다.")

        created_ids: list[str] = []
        with self.db.write_transaction():
            for photos in groups:
                content_uid = compute_item_uid(photos)
                existing = repository.get_by_content_uid(content_uid)
                if existing is not None:
                    raise ValueError(
                        f"분할 대상 사진으로 이미 등록된 SKU가 있습니다: {existing.sku_code}"
                    )
                sku_code = f"NN-{content_uid.upper()}"
                created = self.unit_of_work.register_sku(
                    sku_code=sku_code,
                    content_uid=content_uid,
                    title=source.title,
                    brand=source.brand,
                    size=source.size,
                    category=source.category,
                    gender_target=source.gender_target,
                    base_list_price_krw=source.base_list_price_krw,
                    band_list_price_krw=source.band_list_price_krw,
                    actor="studio_auto_regroup",
                )
                first_front_index = next(
                    (
                        photo_index
                        for photo_index, photo in enumerate(photos)
                        if shot_types is not None
                        and shot_types.get(str(photo)) == ShotType.FRONT.value
                    ),
                    0,
                )
                for index, path in enumerate(photos):
                    media = by_path[str(path)]
                    shot_type_value = (
                        shot_types.get(str(path))
                        if shot_types is not None
                        else media.shot_type.value
                    )
                    shot_type = ShotType(shot_type_value or media.shot_type.value)
                    repository.add_media(
                        sku_id=created.sku_id,
                        original_path=media.original_path,
                        original_sha256=media.original_sha256,
                        shot_type=shot_type,
                        media_role=MediaRole.ORIGINAL,
                        sort_order=index,
                        phash_hex=media.phash_hex,
                        local_ocr_text=media.local_ocr_text,
                        rotation_degrees=media.rotation_degrees,
                        is_primary=index == first_front_index,
                        captured_at=media.captured_at or capture_time_for_path(path),
                    )
                self.unit_of_work.transition_sku_state(
                    created.sku_id,
                    SkuState.PHOTOGRAPHED,
                    event_type="SKU_PHOTOGRAPHED",
                    actor="studio_auto_regroup",
                    payload={
                        "photo_count": len(photos),
                        "content_uid": content_uid,
                        "regrouped_from": sku_id,
                    },
                )
                created_ids.append(created.sku_id)
            self.unit_of_work.liquidate_sku_and_delist_all(
                LiquidateTransitionCommand(
                    sku_id=sku_id,
                    actor="studio_auto_regroup",
                    reason="automatic_capture_time_regroup",
                )
            )
        return tuple(created_ids)


    def render_premium_tryon(self, sku_id: str) -> tuple[str, ...]:
        """Render exactly one commercial FASHN try-on for the explicitly selected SKU.

        This is manual-only: no intake/batch path calls it. Existing originals and Tier-B
        studio cuts are passed as protected paths so only a new ``vton_<stem>.jpg`` is written.
        """
        from nnos.gpu._studio_types import StudioRenderSpec

        backend = self.fal_vton_backend
        if backend is None:
            raise FashnConfigurationError(
                "fal.ai API 키가 설정되지 않았습니다. "
                "[⚙ 설정 · 로그인]에서 'fal.ai API 키 (프리미엄 착샷 전용)'를 저장하세요."
            )
        repository = SkuRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        media = repository.list_media(sku_id)
        if not media:
            raise ValueError("프리미엄 착샷을 생성할 사진이 없습니다.")
        primary = next((item for item in media if item.is_primary), media[0])
        studio_cut = next(
            (
                item
                for item in media
                if item.media_role == MediaRole.STUDIO_SHADOW
                and Path(item.studio_path or item.original_path).is_file()
            ),
            None,
        )
        garment_media = studio_cut if studio_cut is not None else primary
        garment_source = Path(garment_media.studio_path or garment_media.original_path)
        if not garment_source.is_file():
            raise FileNotFoundError(f"프리미엄 착샷 원본을 찾을 수 없습니다: {garment_source}")

        output_dir = self.storage.hot_media_root / sku.sku_code / "studio"
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / build_vton_output_filename(
            garment_source,
            fallback_stem=sku.sku_code or sku_id,
        )
        spec = StudioRenderSpec(
            sku_id=sku_id,
            source_image_path=garment_source,
            output_image_path=output_path,
            media_role=MediaRole.STUDIO_VTON,
            garment_category=sku.category,
            garment_part=infer_garment_part(sku.category),
            enable_virtual_tryon=True,
            extra_options={"gender_target": sku.gender_target},
            release_after_batch=True,
            output_dir=output_dir,
        )
        plugin = CatVTONPlugin(
            backend=backend,
            template_registry=ModelTemplateRegistry(),
            output_dir=output_dir,
            model_id="vton_fashn_fal",
            estimated_vram_mb=0,
            release_after_batch=True,
            tier=GPUTier.NONE,
        )
        protected_paths = tuple(
            Path(raw) for item in media for raw in (item.original_path, item.studio_path) if raw
        )
        outcome = self.gpu_worker.run_virtual_tryon(
            spec,
            plugin=plugin,
            release_after_batch=True,
            protected_paths=protected_paths,
        )
        if not outcome.succeeded or outcome.render_result is None:
            detail = outcome.error_detail or "Unknown FASHN try-on failure"
            error_type = outcome.error_type or "FashnVtonError"
            if error_type == "FashnConfigurationError":
                raise FashnConfigurationError(detail)
            if error_type in {"ModelTemplateNotFoundError", "ModelTemplateError"}:
                if error_type == "ModelTemplateNotFoundError":
                    raise ModelTemplateNotFoundError(detail)
                raise ModelTemplateError(detail)
            raise RuntimeError(f"{error_type}: {detail}")

        rendered_path = outcome.render_result.output_image_path
        digest = _sha256_path(rendered_path)
        existing = next(
            (item for item in media if item.media_role == MediaRole.STUDIO_VTON),
            None,
        )
        if existing is not None:
            repository.update_media(
                existing.media_id,
                original_path=str(rendered_path),
                original_sha256=digest,
                studio_path=str(rendered_path),
                studio_sha256=digest,
            )
        else:
            repository.add_media(
                sku_id=sku_id,
                original_path=str(rendered_path),
                original_sha256=digest,
                media_role=MediaRole.STUDIO_VTON,
                shot_type=primary.shot_type,
                sort_order=max((item.sort_order for item in media), default=-1) + 1,
                studio_path=str(rendered_path),
                studio_sha256=digest,
            )
        return (str(rendered_path),)


    def import_studio_folder(self, directory: Path) -> StudioFolderImportResult:
        """Group and register photos as PHOTOGRAPHED SKUs without publishing them."""
        if not directory.is_dir():
            raise ValueError(f"촬영 폴더를 찾을 수 없습니다: {directory}")
        supported = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic"}
        ignored_markers = (*IGNORED_FOLDER_NAMES, "확인 요망 상품")
        derived_suffixes = (*DERIVED_IMAGE_SUFFIXES, "_studio_tmp.jpg")

        def image_files(folder: Path, *, recursive: bool = True) -> list[Path]:
            if folder.name.casefold() in {marker.casefold() for marker in ignored_markers}:
                return []
            candidates = discover_images(folder) if recursive else folder.iterdir()
            return sorted(
                path
                for path in candidates
                if (
                    path.is_file()
                    and path.suffix.casefold() in supported
                    and not path.name.casefold().endswith(derived_suffixes)
                    and not any(
                        marker.casefold() in part.casefold()
                        for part in path.relative_to(folder).parts[:-1]
                        for marker in ignored_markers
                    )
                )
            )

        groups: list[list[Path]] = []
        classified_shots: dict[str, str] = {}
        subfolders = sorted(path for path in directory.iterdir() if path.is_dir())
        for folder in subfolders:
            files = image_files(folder)
            if files:
                folder_groups, shot_types = self._group_studio_photos(files)
                # A child folder represents one recovered product. Retain its
                # established within-group ordering, but never split that SKU
                # again because of capture-time or visual differences.
                groups.append([photo for group in folder_groups for photo in group])
                if shot_types is not None:
                    classified_shots.update(shot_types)
        root_files = image_files(directory, recursive=False)
        if root_files:
            root_groups, shot_types = self._group_studio_photos(root_files)
            if (directory / "metadata.json").is_file():
                # Recovery metadata identifies the root images as one product.
                groups.append([photo for group in root_groups for photo in group])
            else:
                groups.extend(root_groups)
            if shot_types is not None:
                classified_shots.update(shot_types)
        if not groups:
            files = image_files(directory)
            if files:
                groups, shot_types = self._group_studio_photos(files)
                if shot_types is not None:
                    classified_shots.update(shot_types)
        if not groups:
            raise ValueError("촬영 폴더에 지원되는 이미지가 없습니다.")

        self._managed_media_roots()
        repository = SkuRepository(self.db)
        classification_cache = GroupingCacheRepository(self.db)
        created: list[str] = []
        duplicate_count = 0
        liquidated_duplicate_count = 0
        errors: list[str] = []
        for photos in groups:
            try:
                uid = compute_item_uid(photos)
                existing = repository.get_by_content_uid(uid)
                if existing is not None:
                    duplicate_count += 1
                    if existing.state == SkuState.LIQUIDATED:
                        liquidated_duplicate_count += 1
                    elif existing.state in {
                        SkuState.SOURCED,
                        SkuState.PHOTOGRAPHED,
                        SkuState.ANALYZED,
                    }:
                        with self.db.write_transaction() as conn:
                            conn.execute(
                                """
                                DELETE FROM channel_listings
                                WHERE sku_id = ?
                                  AND listing_status = 'DRAFT'
                                  AND (
                                    remote_listing_id IS NULL
                                    OR remote_listing_id = ''
                                  );
                                """,
                                (existing.sku_id,),
                            )
                    continue
                sku_code = f"NN-{uid.upper()}"
                vault_paths = ingest_paths_to_vault_parallel(photos, self._media_vault_dir())
                with self.db.write_transaction():
                    sku = self.unit_of_work.register_sku(
                        sku_code=sku_code,
                        content_uid=uid,
                        title=(photos[0].parent.name if photos[0].parent != directory else ""),
                        actor="studio_folder_import",
                    )
                    for index, source in enumerate(photos):
                        destination = vault_paths[source]
                        digest = _sha256_path(destination)
                        source_classification = classification_cache.get_classification(
                            classification_cache.sha256_file(source)
                        )
                        if source_classification is not None:
                            classification_cache.cache_classification(
                                sha256=digest,
                                shot_type=source_classification["shot_type"],
                                confidence=float(source_classification["confidence"]),
                                rotation_degrees=int(source_classification["rotation_degrees"]),
                                rotation_confidence=float(
                                    source_classification["rotation_confidence"]
                                ),
                                model=str(source_classification["model"]),
                            )
                        shot_type = ShotType(
                            classified_shots.get(str(source), ShotType.UNKNOWN.value)
                        )
                        first_front_index = next(
                            (
                                shot_index
                                for shot_index, photo in enumerate(photos)
                                if classified_shots.get(str(photo)) == ShotType.FRONT.value
                            ),
                            0,
                        )
                        repository.add_media(
                            sku_id=sku.sku_id,
                            original_path=str(destination),
                            original_sha256=digest,
                            shot_type=shot_type,
                            media_role=MediaRole.ORIGINAL,
                            sort_order=index,
                            is_primary=index == first_front_index,
                            captured_at=capture_time_for_path(source),
                        )
                    self.unit_of_work.transition_sku_state(
                        sku.sku_id,
                        SkuState.PHOTOGRAPHED,
                        event_type="SKU_PHOTOGRAPHED",
                        actor="studio_folder_import",
                        payload={"photo_count": len(photos), "content_uid": uid},
                    )
                created.append(sku.sku_id)
            except Exception as exc:
                errors.append(
                    f"{photos[0].parent.name}/{photos[0].name}: {type(exc).__name__}: {exc}"
                )
        return StudioFolderImportResult(
            created_sku_ids=tuple(created),
            duplicate_count=duplicate_count,
            liquidated_duplicate_count=liquidated_duplicate_count,
            errors=tuple(errors),
        )


    def save_studio_sku(
        self, sku_id: str, expected_lock_version: int, fields: dict[str, object]
    ) -> Sku:
        """Persist a reviewed catalog edit using repository optimistic locking."""
        repository = SkuRepository(self.db)
        current = repository.get_sku(sku_id)
        if current is None:
            raise ValueError(f"SKU not found: {sku_id}")
        fields = dict(fields)
        if "condition_grade" in fields:
            fields["condition"] = fields["condition_grade"]
        lockable_fields = (
            "title",
            "brand",
            "category",
            "gender_target",
            "size",
            "base_list_price_krw",
            "model_line",
            "style_code",
            "condition",
            "color",
            "material",
        )
        manually_changed = {
            name
            for name in lockable_fields
            if name in fields
            and fields[name]
            != (
                current.condition_grade
                if name == "condition"
                else getattr(current, name, None)
            )
        }
        attributes_value = fields.get("attributes")
        attributes = (
            dict(attributes_value)
            if isinstance(attributes_value, dict)
            else dict(current.attributes)
        )
        if "condition" in fields:
            attributes["condition"] = fields["condition"]
            fields["attributes"] = attributes
        pending_user_corrections: list[tuple[str, object, object, object, object]] = []
        for name in ("model_line", "style_code", "condition"):
            if name in attributes and attributes.get(name) != current.attributes.get(name):
                manually_changed.add(name)
        if manually_changed:
            existing_locked = attributes.get("manual_locked_fields", [])
            existing_locked_names = existing_locked if isinstance(existing_locked, list) else []
            locked = {
                str(item)
                for item in existing_locked_names
                if str(item) in lockable_fields
            }
            attributes["manual_locked_fields"] = sorted(locked | manually_changed)
            fields["attributes"] = attributes
        raw_ai_values = current.attributes.get("analysis_field_values", {})
        if isinstance(raw_ai_values, dict):
            user_corrections = UserCorrectionRepository(self.db)
            correction_fields = {"brand", "size", "gender_target", "category"}
            raw_brand = raw_ai_values.get("brand", current.brand)
            raw_size = raw_ai_values.get("size", current.size)
            submitted_values = dict(fields)
            if "condition" in submitted_values:
                submitted_values["condition"] = submitted_values.get(
                    "condition_grade", submitted_values["condition"]
                )
            for field_name in correction_fields & manually_changed:
                ai_value = raw_ai_values.get(field_name)
                user_value = submitted_values.get(field_name, getattr(current, field_name))
                pending_user_corrections.append(
                    (field_name, ai_value, user_value, raw_brand, raw_size)
                )
        fields.pop("condition", None)
        if "measurements" in fields:
            attributes_value = fields.get("attributes")
            attributes = (
                dict(attributes_value)
                if isinstance(attributes_value, dict)
                else dict(current.attributes)
            )
            attributes["measurements_source"] = "manual"
            fields["attributes"] = attributes
        reviewed_price = fields.get("base_list_price_krw")
        if isinstance(reviewed_price, int) and not isinstance(reviewed_price, bool):
            attributes_value = fields.get("attributes")
            attributes = (
                dict(attributes_value)
                if isinstance(attributes_value, dict)
                else dict(current.attributes)
            )
            if attributes.get("price_review_required") is True:
                attributes["price_review_required"] = False
                attributes.pop("price_review_reason", None)
                fields["attributes"] = attributes
        if "title" in fields:
            fields["title"] = remove_title_color_words(
                fields["title"], fields.get("brand", current.brand)
            )
        tier = current.attributes.get("vintage_tier", "standard")
        for price_field in ("base_list_price_krw", "band_list_price_krw"):
            price = fields.get(price_field)
            if isinstance(price, int) and not isinstance(price, bool):
                fields[price_field] = protect_vintage_price(price, tier)
        changed_fields: list[str] = []
        field_aliases = {
            "base_list_price_krw": "price",
            "band_list_price_krw": "price",
        }
        current_values = {
            "measurements": current.measurements,
            "attributes": current.attributes,
        }
        for name, value in fields.items():
            old_value = current_values.get(name, getattr(current, name, None))
            if old_value != value:
                changed_fields.append(field_aliases.get(name, name))
        if "attributes" in fields:
            old_attributes = current.attributes
            new_attributes = fields["attributes"]
            if isinstance(new_attributes, dict) and old_attributes.get(
                "hashtags"
            ) != new_attributes.get("hashtags"):
                changed_fields.append("tags")

        repository = SkuRepository(self.db)
        with self.db.write_transaction():
            if pending_user_corrections:
                user_corrections = UserCorrectionRepository(self.db)
                for field_name, ai_value, user_value, context_brand, context_size_raw in (
                    pending_user_corrections
                ):
                    user_corrections.record_correction(
                        field_name=field_name,
                        ai_value=ai_value,
                        user_value=user_value,
                        context_brand=context_brand,
                        context_size_raw=context_size_raw,
                    )
            if "brand" in manually_changed:
                VisionCacheRepository(self.db).learn_brand_alias(
                    current.brand, fields.get("brand", "")
                )
            updated = repository.update_sku(
                sku_id,
                expected_lock_version=expected_lock_version,
                **fields,
            )
            repository.mark_bunjang_sync_dirty(sku_id, changed_fields)
            refreshed = repository.get_sku(sku_id)
            return refreshed or updated


    def clear_all_ai_caches(self) -> dict[str, int]:
        """Clear all durable vision, comparable-judgment, and web-anchor caches."""
        vision_count = VisionCacheRepository(self.db).clear_all()
        pricing_counts = AiPricingCacheRepository(self.db).clear_all()
        return {"vision_analysis_cache": vision_count, **pricing_counts}


    def update_studio_shot_type(self, media_id: str, shot_type: ShotType) -> SkuMedia:
        """Persist a manually reviewed media shot classification."""
        return SkuRepository(self.db).update_media(media_id, shot_type=shot_type)


    def render_studio_sku(
        self, sku_id: str, mode: str, background_preset: str | None = None
    ) -> tuple[str, ...]:
        """Create studio cutout and optional CatVTON media through the serialized GPU worker."""
        from nnos.gpu._studio_types import StudioPipelineSpec

        repository = SkuRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        media = repository.list_media(sku_id)
        originals = [item for item in media if item.media_role == MediaRole.ORIGINAL]
        front_back = [
            item
            for shot_type in (ShotType.FRONT, ShotType.BACK)
            for item in originals
            if item.shot_type == shot_type
        ]
        source_media: SkuMedia | None = (
            front_back[0]
            if front_back
            else next(
                (item for item in originals if item.is_primary),
                originals[0] if originals else None,
            )
        )
        if not front_back and source_media is not None:
            front_back = [source_media]
        if not front_back:
            raise ValueError("스튜디오 처리할 원본 사진이 없습니다.")
        source_paths = [Path(item.original_path) for item in front_back]
        output_dir = self.storage.hot_media_root / sku.sku_code / "studio"
        output_dir.mkdir(parents=True, exist_ok=True)
        app_root = getattr(self.storage, "app_root", None)
        if not isinstance(app_root, str | Path):
            app_root = self.storage.hot_media_root.parent
        classification_cache = GroupingCacheRepository(self.db)
        studio_sources = [
            classification_cache.apply_rotation_correction(
                path,
                output_path=output_dir / f".{path.stem}_upright{path.suffix}",
            )
            for path in source_paths
        ]
        try:
            bundle = self.gpu_worker.render_studio_assets(
                sku_id,
                studio_sources,
                StudioPipelineSpec(
                    output_dir=output_dir,
                    enable_virtual_tryon=mode == "vton",
                    garment_category=sku.category,
                    extra_options={
                        "gender_target": sku.gender_target,
                        "background_preset": background_preset
                        or getattr(self, "studio_background_preset", "AUTO"),
                        "watermark": getattr(self, "studio_watermark", True),
                        "market_tier": str(sku.attributes.get("market_tier", "")),
                        "base_list_price_krw": sku.base_list_price_krw,
                        "backgrounds_dir": str(Path(app_root) / "studio_backgrounds"),
                    },
                ),
            )
        except GpuError as exc:
            if mode != "shadow":
                raise
            logger.warning("Studio cutout failed; CPU fallback may be unavailable: %s", exc)
            raise RuntimeError(
                "CUDA 누끼를 사용할 수 없고 u2net.onnx CPU 폴백도 실패했습니다. "
                "onnxruntime와 numpy를 설치하고 u2net.onnx 모델을 "
                "~/.u2net/u2net.onnx에 두거나 U2NET_HOME을 설정하세요. "
                f"상세 오류: {exc}"
            ) from exc
        finally:
            for corrected, original in zip(studio_sources, source_paths, strict=True):
                if corrected != original:
                    corrected.unlink(missing_ok=True)
        results = list(bundle.studio_results)
        if bundle.vton_result is not None:
            results.append(bundle.vton_result)
        created: list[str] = []
        current_media = repository.list_media(sku_id)
        shadow_sources = studio_shadow_original_map(current_media)
        for order, result in enumerate(results):
            output_path = result.output_image_path
            digest = result.output_sha256 or _sha256_path(output_path)
            source_index = min(order, len(front_back) - 1)
            source_item = front_back[source_index]
            is_vton = result.media_role == MediaRole.STUDIO_VTON
            shot_type = (
                source_media.shot_type
                if is_vton and source_media is not None
                else source_item.shot_type
            )
            is_primary = not is_vton and source_item == front_back[0]
            paired_shadow = next(
                (
                    media_item
                    for shadow_id, source in shadow_sources.items()
                    if source.media_id == source_item.media_id
                    and (
                        media_item := next(
                            (item for item in current_media if item.media_id == shadow_id),
                            None,
                        )
                    )
                    is not None
                    and media_item.media_role == result.media_role
                ),
                None,
            )
            existing = paired_shadow or next(
                (
                    item
                    for item in current_media
                    if item.media_role == result.media_role
                    and item.shot_type == shot_type
                    and item.original_sha256 == digest
                ),
                None,
            )
            if existing is not None:
                updated = repository.update_media(
                    existing.media_id,
                    original_path=str(output_path),
                    studio_path=str(output_path),
                    studio_sha256=digest,
                    shot_type=shot_type,
                    sort_order=source_item.sort_order,
                    is_primary=is_primary,
                )
                current_media = [
                    updated if item.media_id == updated.media_id else item for item in current_media
                ]
                shadow_sources = studio_shadow_original_map(current_media)
                created.append(str(output_path))
                continue
            added = repository.add_media(
                sku_id=sku_id,
                original_path=str(output_path),
                original_sha256=digest,
                media_role=result.media_role,
                shot_type=shot_type,
                sort_order=source_item.sort_order,
                studio_path=str(output_path),
                studio_sha256=digest,
                is_primary=is_primary,
            )
            current_media.append(added)
            shadow_sources = studio_shadow_original_map(current_media)
            created.append(str(output_path))
        repository.mark_bunjang_sync_dirty(sku_id, ("images",))
        if mode == "vton" and bundle.vton_outcome.error_type == "ModelTemplateNotFoundError":
            raise ModelTemplateNotFoundError(
                bundle.vton_outcome.error_detail or "CatVTON model template image was not found."
            )
        self._persist_standard_media_order(repository, sku_id)
        return tuple(created)


    def render_studio_with_background(self, sku_id: str, background_preset: str) -> tuple[str, ...]:
        """Re-render an item's local cutout with a one-off selected background."""
        return self.render_studio_sku(sku_id, "shadow", background_preset)


    def render_openrouter_lookbook(
        self, sku_id: str, model: str = DEFAULT_LOOKBOOK_MODEL
    ) -> tuple[str, ...]:
        """Generate one extra STUDIO_VTON editorial image without changing originals."""
        client = getattr(self, "lookbook_client", None)
        if client is None:
            raise RuntimeError("OpenRouter API 키를 설정한 뒤 고가 착샷 생성을 실행하세요.")
        repository = SkuRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        media = repository.list_media(sku_id)
        originals = [item for item in media if item.media_role == MediaRole.ORIGINAL]
        front = next((item for item in originals if item.shot_type == ShotType.FRONT), None)
        if front is None:
            front = next((item for item in originals if item.is_primary), None)
        if front is None and originals:
            front = originals[0]
        if front is None:
            raise ValueError("착샷을 생성할 원본 사진이 없습니다.")
        front_shadow = next(
            (
                item
                for item in media
                if item.media_role == MediaRole.STUDIO_SHADOW
                and item.shot_type == ShotType.FRONT
                and (item.studio_path or item.original_path)
                and Path(item.studio_path or item.original_path).is_file()
            ),
            None,
        )
        front_path = Path(
            (front_shadow.studio_path or front_shadow.original_path)
            if front_shadow is not None
            else front.original_path
        )
        detail = next(
            (
                item
                for item in originals
                if item.shot_type in {ShotType.DETAIL, ShotType.UPPER}
                and Path(item.original_path) != front_path
            ),
            None,
        )
        references: tuple[Path, ...] = (front_path,)
        if detail is not None and Path(detail.original_path).is_file():
            references = (*references, Path(detail.original_path))
        generated = client.generate(
            reference_paths=references,
            model=model,
            gender_target=sku.gender_target.value,
            brand=sku.brand,
            category=sku.category,
            garment_season=str(sku.attributes.get("garment_season") or "ALL_SEASON"),
        )
        vault = Path(self.storage.media_vault_dir)
        vault.mkdir(parents=True, exist_ok=True)
        destination = vault / f"lookbook_{sku.sku_code}_{uuid4().hex}.jpg"
        normalize_lookbook_jpeg(generated, destination)
        digest = _sha256_path(destination)
        lookbook_media = repository.add_media(
            sku_id=sku_id,
            original_path=str(destination),
            original_sha256=digest,
            media_role=MediaRole.STUDIO_VTON,
            shot_type=ShotType.FRONT,
            sort_order=0,
            studio_path=str(destination),
            studio_sha256=digest,
            is_primary=True,
        )
        # Preserve every existing photo while promoting this generated lookbook
        # to the first persisted position and representative image.
        existing_ids = tuple(
            item.media_id
            for item in sorted(media, key=lambda item: (item.sort_order, item.media_id))
        )
        repository.reorder_media(sku_id, (lookbook_media.media_id, *existing_ids))
        repository.mark_bunjang_sync_dirty(sku_id, ("images",))
        return (str(destination),)
