from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from typing import Any
from uuid import uuid4

from nnos.budget.pricing_table import NORMAL_ROLE_MODELS
from nnos.domain.enums import ChannelCode
from nnos.domain.normalization import enforce_audience_guardrail, normalize_gbt_adult_size
from nnos.gpu.tag_ocr import LocalTagOcrEngine, parse_tag_ocr
from nnos.intelligence.comparable_judge import (
    ComparableJudge,
    lookup_web_market_anchor_if_needed,
)
from nnos.intelligence.deterministic_query import (
    extract_model_line,
    sanitize_style_code,
)
from nnos.intelligence.grouping import (
    DERIVED_IMAGE_SUFFIXES,
    IGNORED_FOLDER_NAMES,
    discover_images,
)
from nnos.intelligence.openrouter_lookbook import (
    DEFAULT_LOOKBOOK_MODEL,
    normalize_lookbook_jpeg,
)
from nnos.intelligence.pricing_engine_v2 import resolve_rarity_class
from nnos.ledger.ai_pricing_cache_repo import AiPricingCacheRepository
from nnos.ledger.grouping_cache_repo import GroupingCacheRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository
from nnos.ledger.user_correction_repo import UserCorrectionRepository

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from . import (
    BUNJANG_LEAVES_BY_ID,
    KOREAN_COPY_REQUIREMENT,
    BudgetBucket,
    BunjangMarketPriceClient,
    BunjangPriceEstimate,
    BunjangPriceProvider,
    CatVTONPlugin,
    FashnConfigurationError,
    GpuError,
    GPUTier,
    ImagePayload,
    LiquidateTransitionCommand,
    LocalPerceptionResult,
    MediaRole,
    ModelTemplateError,
    ModelTemplateNotFoundError,
    ModelTemplateRegistry,
    Path,
    RetailPriceProvider,
    RuntimeServiceMixin,
    SalesPricingLearner,
    ShotType,
    Sku,
    SkuMedia,
    SkuRepository,
    SkuState,
    StudioFolderImportResult,
    VisionCacheRepository,
    _catalog_title,
    _live_market_pricing_disabled,
    _sha256_path,
    build_bunjang_hashtags,
    build_vton_output_filename,
    calculate_price_v2,
    canonical_brand,
    capture_time_for_path,
    compute_item_uid,
    effective_media,
    enforce_size_measurement_evidence,
    ensure_korean_catalog_copy,
    format_ninety_nine_description,
    group_images_by_capture_time,
    infer_garment_part,
    ingest_paths_to_vault_parallel,
    logger,
    preserve_printed_size,
    protect_vintage_price,
    re,
    remove_title_color_words,
    resolve_category_id,
    resolve_market_tier,
    select_vision_image_indices,
    sort_images_chronologically,
    sort_media_standard,
    standard_media_sort_orders,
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


class AnalysisServiceMixin(RuntimeServiceMixin):
    bunjang_price_client: BunjangMarketPriceClient | None
    retail_price_provider: RetailPriceProvider | None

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

    def _bunjang_market_estimate(
        self,
        *,
        brand: str,
        category: str,
        search_keywords: str | list[str] | None,
        style_code: str,
        features: list[str] | None,
        gender_target: str,
        model_line: str = "",
        size: str = "",
        bunjang_pid: str | None = None,
        market_tier: str = "",
        reference_image_path: str | None = None,
        ocr_summary: str = "",
    ) -> BunjangPriceEstimate:
        """Fetch live Bunjang evidence without ever failing catalog analysis."""
        provider = self._market_price_provider()
        if provider is None:
            return BunjangPriceEstimate()
        try:
            if isinstance(provider, BunjangMarketPriceClient):
                return provider.estimate(
                    brand=brand,
                    category=category,
                    search_keywords=search_keywords,
                    style_code=style_code,
                    model_line=model_line,
                    size=size,
                    bunjang_pid=bunjang_pid,
                    features=features,
                    gender_target=gender_target,
                    market_tier=market_tier,
                    reference_image_path=reference_image_path,
                    ocr_summary=ocr_summary,
                )
            try:
                return provider.estimate(
                    brand=brand,
                    category=category,
                    search_keywords=search_keywords,
                    style_code=style_code,
                    model_line=model_line,
                    size=size,
                    bunjang_pid=bunjang_pid,
                    features=features,
                    gender_target=gender_target,
                    market_tier=market_tier,
                )
            except TypeError:
                # Preserve compatibility with older injected pricing providers.
                return provider.estimate(
                    brand=brand,
                    category=category,
                    search_keywords=search_keywords,
                    style_code=style_code,
                    model_line=model_line,
                    bunjang_pid=bunjang_pid,
                    features=features,
                    gender_target=gender_target,
                    market_tier=market_tier,
                )
        except Exception as exc:
            logger.warning("Bunjang market pricing unavailable: %s", exc)
            return BunjangPriceEstimate()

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

    def _retail_price_provider(self) -> RetailPriceProvider | None:
        """Return only a custom injected retail provider; never crawl Google by default."""
        injected = getattr(self, "retail_price_provider", None)
        if isinstance(injected, RetailPriceProvider):
            return injected
        return None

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

    def _local_siglip_enabled(self) -> bool:
        """Return whether the optional local Tier-A SigLIP pipeline is enabled."""
        return bool(getattr(self, "use_local_siglip", False))

    @staticmethod
    def _web_anchor_allowed(*, market_tier: str, style_code: str) -> bool:
        """Gate expensive `:online` web-search anchor calls (default: high-end/style-code)."""
        import os

        mode = os.environ.get("NNOS_WEB_ANCHOR_MODE", "high_end").strip().lower()
        if mode in {"off", "0", "false", "disabled", "none"}:
            return False
        if mode in {"all", "1", "true", "always"}:
            return True
        normalized_tier = str(market_tier or "").strip().upper()
        if normalized_tier in {"HIGH_END", "LUXURY", "DESIGNER", "PREMIUM"}:
            return True
        return bool(str(style_code or "").strip())

    def _market_price_provider(self) -> BunjangPriceProvider | None:
        """Return an injected live-pricing provider, or a bounded default client."""
        injected = getattr(self, "bunjang_price_client", None)
        if isinstance(injected, BunjangPriceProvider):
            if isinstance(injected, BunjangMarketPriceClient):
                self._serialize_market_rerankers(injected)
            return injected
        if _live_market_pricing_disabled():
            return None
        provider = BunjangMarketPriceClient(warehouse_repository=MarketWarehouseRepository(self.db))
        self._serialize_market_rerankers(provider)
        self.bunjang_price_client = provider
        return provider

    @staticmethod
    def _serialize_market_rerankers(provider: BunjangMarketPriceClient) -> None:
        """Guard local visual/BGE reranking without serializing platform network I/O."""
        with _RERANKER_WRAP_LOCK:
            if getattr(provider, "_nnos_local_ai_lock_applied", False):
                return
            for name, method_name in (
                ("visual_reranker", "rerank"),
                ("semantic_reranker", "score"),
            ):
                reranker = getattr(provider, name, None)
                method = getattr(reranker, method_name, None)
                if not callable(method):
                    continue
                callable_method: Callable[..., Any] = method

                def serialized(
                    *args: Any, _method: Callable[..., Any] = callable_method, **kwargs: Any
                ) -> Any:
                    return _run_local_ai(_method, *args, **kwargs)

                setattr(reranker, method_name, serialized)
            provider._nnos_local_ai_lock_applied = True

    @staticmethod
    def _persist_standard_media_order(repository: SkuRepository, sku_id: str) -> None:
        """Persist canonical shot order after a studio render batch."""
        media = repository.list_media(sku_id)
        orders = standard_media_sort_orders(media)
        for item in media:
            sort_order = orders.get(item.media_id)
            if sort_order is not None and item.sort_order != sort_order:
                repository.update_media(item.media_id, sort_order=sort_order)
        refreshed = repository.list_media(sku_id)
        visible = sort_media_standard(effective_media(refreshed))
        primary_id = next(
            (item.media_id for item in visible if item.media_role != MediaRole.STUDIO_VTON),
            None,
        )
        for item in refreshed:
            should_be_primary = item.media_id == primary_id
            if item.is_primary != should_be_primary:
                repository.update_media(item.media_id, is_primary=should_be_primary)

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

    def analyze_sku(self, sku_id: str, *, force_refresh: bool = False) -> tuple[str, ...]:
        """Analyze one SKU through the same learned-pricing path as the studio batch."""
        return self.analyze_studio_skus((sku_id,), force_refresh=force_refresh)

    def analyze_band_studio_skus(
        self, sku_ids: tuple[str, ...], *, force_refresh: bool = False
    ) -> tuple[str, ...]:
        """Run the independent ultra-lightweight Naver Band Studio AI pipeline."""
        from nnos.services.band_studio_ai import analyze_band_studio_skus

        return analyze_band_studio_skus(self, sku_ids, force_refresh=force_refresh)

    def _get_local_tag_ocr_engine(self) -> LocalTagOcrEngine:
        """Return a process-wide reusable LocalTagOcrEngine (load ONNX models once)."""
        engine = getattr(self, "local_tag_ocr_engine", None)
        if engine is not None:
            return engine
        with _LOCAL_AI_LOCK:
            engine = getattr(self, "local_tag_ocr_engine", None)
            if engine is None:
                engine = LocalTagOcrEngine()
                self.local_tag_ocr_engine = engine
            return engine

    def analyze_studio_skus(
        self, sku_ids: tuple[str, ...], *, force_refresh: bool = False
    ) -> tuple[str, ...]:
        """Classify missing shots cheaply, then run budget-governed catalog analysis."""
        if self.openrouter_client is None:
            raise RuntimeError("OpenRouter API 키를 설정한 뒤 분석을 실행하세요.")
        repository = SkuRepository(self.db)
        updated_ids: list[str] = []
        use_local_siglip = self._local_siglip_enabled()
        for sku_id in sku_ids:
            sku = repository.get_sku(sku_id)
            if sku is None:
                continue
            if force_refresh:
                VisionCacheRepository(self.db).invalidate_for_sku(sku_id)
                AiPricingCacheRepository(self.db).invalidate_for_sku(sku_id)
            raw_locked_fields = (
                [] if force_refresh else sku.attributes.get("manual_locked_fields", [])
            )
            locked_field_names = raw_locked_fields if isinstance(raw_locked_fields, list) else []
            locked_fields = {
                str(item)
                for item in locked_field_names
                if str(item)
                in {
                    "title", "brand", "gender_target", "size", "category",
                    "base_list_price_krw", "model_line", "style_code", "condition",
                    "color", "material",
                }
            }
            locked_values: dict[str, str] = {
                "title": sku.title,
                "brand": sku.brand,
                "gender_target": sku.gender_target.value,
                "size": sku.size,
                "category": sku.category,
                "base_list_price_krw": str(sku.base_list_price_krw),
                "model_line": str(sku.attributes.get("model_line") or ""),
                "style_code": str(sku.attributes.get("style_code") or ""),
                "condition": sku.condition_grade,
                "color": sku.color,
                "material": sku.material,
            }
            lock_prompt = ""
            if locked_fields:
                lock_labels = {
                    "brand": "브랜드",
                    "gender_target": "성별",
                    "size": "사이즈",
                    "category": "카테고리",
                    "model_line": "모델명/라인",
                    "style_code": "품번",
                    "title": "상품명",
                    "base_list_price_krw": "판매가",
                    "condition": "상태",
                    "color": "색상",
                    "material": "소재",
                }
                confirmed = ", ".join(
                    f"{lock_labels[name]}={locked_values[name]}"
                    for name in (
                        "title",
                        "brand",
                        "gender_target",
                        "size",
                        "category",
                        "model_line",
                        "style_code",
                        "condition",
                        "color",
                        "material",
                        "base_list_price_krw",
                    )
                    if name in locked_fields
                )
                lock_prompt = (
                    f"[사용자 확정 정보 - 절대 변경·무시 금지] {confirmed}. "
                    f"[사용자 확정 값 — 절대 변경 금지] {confirmed}. "
                    "이 값들은 사용자가 사진을 직접 검토해 확정했으므로 "
                    "응답에서도 그대로 유지하세요.\n"
                )
            media = repository.list_media(sku_id)
            originals = [item for item in media if item.media_role == MediaRole.ORIGINAL]
            if not originals:
                raise ValueError(f"{sku.sku_code}: 분석할 원본 사진이 없습니다.")
            paths = [Path(item.original_path) for item in originals]
            stored_ocr_chunks = [
                str(item.local_ocr_text or "").strip()
                for item in originals
                if str(item.local_ocr_text or "").strip()
            ]
            if not force_refresh and stored_ocr_chunks:
                tag_facts = parse_tag_ocr("\n".join(stored_ocr_chunks))
            else:
                tag_ocr = self._get_local_tag_ocr_engine()
                try:
                    tag_facts = _run_local_ai(
                        tag_ocr.scan,
                        [item.original_path for item in originals],
                        shot_types={
                            item.original_path: item.shot_type.value for item in originals
                        },
                    )
                except Exception as exc:
                    logger.info("High-resolution local tag OCR skipped safely: %s", exc)
                    tag_facts = parse_tag_ocr("")
            ocr_summary = tag_facts.summary
            local_results: tuple[LocalPerceptionResult, ...] = ()
            result_by_path: dict[str, LocalPerceptionResult] = {}
            facts: list[dict[str, object]] = []
            analysis_bucket = BudgetBucket.INTAKE

            if use_local_siglip:
                gpu_fallback = False
                try:
                    local_results = _run_local_ai(self.gpu_worker.perceive_product, paths)
                except GpuError as exc:
                    gpu_fallback = True
                    logger.warning(
                        "Local GPU perception unavailable for studio SKU %s; "
                        "falling back to OpenRouter INTAKE analysis: %s",
                        sku_id,
                        exc,
                    )
                    local_results = ()
                result_by_path = {str(Path(item.image_path)): item for item in local_results}
                primary_result = next(
                    (result for result in local_results if result.shot_type == ShotType.FRONT),
                    None,
                )
                primary_path = (
                    Path(primary_result.image_path)
                    if primary_result is not None
                    else Path(
                        next(
                            (item.original_path for item in originals if item.is_primary),
                            originals[0].original_path,
                        )
                    )
                )
                updated_originals: list[SkuMedia] = []
                for item in originals:
                    local = result_by_path.get(str(Path(item.original_path)))
                    if local is None:
                        updated_originals.append(item)
                        continue
                    updated_originals.append(
                        repository.update_media(
                            item.media_id,
                            shot_type=local.shot_type,
                            local_ocr_text=local.ocr_text,
                            rotation_degrees=local.rotation_degrees,
                            phash_hex=local.phash_hex,
                            is_primary=Path(local.image_path) == primary_path,
                        )
                    )
                ordered_originals = sort_media_standard(updated_originals)
                for sort_order, item in enumerate(ordered_originals):
                    repository.update_media(item.media_id, sort_order=sort_order)

                shot_types = [
                    local.shot_type.value
                    if (local := result_by_path.get(str(Path(item.original_path)))) is not None
                    else item.shot_type.value
                    for item in originals
                ]
                payloads: list[ImagePayload] = []
                for index in select_vision_image_indices(
                    shot_types, limit=STUDIO_VISION_MAX_IMAGE_COUNT
                ):
                    item = originals[index]
                    local = result_by_path.get(str(Path(item.original_path)))
                    payloads.append(
                        ImagePayload.from_file(
                            Path(item.original_path),
                            shot_type=(
                                local.shot_type.value if local is not None else item.shot_type.value
                            ),
                        )
                    )
                facts = [
                    {
                        "shot_type": result.shot_type.value,
                        "brand_hint": result.detected_brand_hint,
                        "size_hint": result.detected_size_hint,
                        "category_hint": result.detected_category_hint,
                        "material_hint": result.detected_material_hint,
                        "ocr": result.ocr_text,
                        "tag_ocr_summary": ocr_summary,
                    }
                    for result in local_results
                ]
                analysis_bucket = BudgetBucket.INTAKE if gpu_fallback else BudgetBucket.OPS
            else:
                # The import step already persisted Flash-Lite shot types. Only
                # unclassified rows are retried so a second click never bills
                # the same folder classification twice.
                unclassified = [item for item in originals if item.shot_type == ShotType.UNKNOWN]
                if unclassified:
                    classified = self._classify_studio_shots(
                        [Path(item.original_path) for item in unclassified]
                    )
                    if classified:
                        remote_by_path = {
                            str(Path(path)): str(value) for path, value in classified.items()
                        }
                        refreshed: list[SkuMedia] = []
                        for item in originals:
                            value = remote_by_path.get(str(Path(item.original_path)))
                            if value is None:
                                value = remote_by_path.get(str(Path(item.original_path).resolve()))
                            if value is None:
                                refreshed.append(item)
                                continue
                            try:
                                shot_type = ShotType(value)
                            except ValueError:
                                refreshed.append(item)
                                continue
                            refreshed.append(
                                repository.update_media(item.media_id, shot_type=shot_type)
                            )
                        originals = refreshed
                        ordered_originals = sort_media_standard(originals)
                        front_media = next(
                            (
                                item
                                for item in ordered_originals
                                if item.shot_type == ShotType.FRONT
                            ),
                            None,
                        )
                        primary_id = (
                            front_media.media_id
                            if front_media is not None
                            else next(
                                (item.media_id for item in originals if item.is_primary),
                                originals[0].media_id,
                            )
                        )
                        for sort_order, item in enumerate(ordered_originals):
                            repository.update_media(
                                item.media_id,
                                sort_order=sort_order,
                                is_primary=item.media_id == primary_id,
                            )
                        originals = ordered_originals

                shot_types = [item.shot_type.value for item in originals]
                selected_indices = select_vision_image_indices(
                    shot_types, limit=STUDIO_VISION_MAX_IMAGE_COUNT
                )
                if len(selected_indices) >= 3:
                    from concurrent.futures import ThreadPoolExecutor

                    targets = [
                        (Path(originals[idx].original_path), originals[idx].shot_type.value)
                        for idx in selected_indices
                    ]
                    with ThreadPoolExecutor(
                        max_workers=min(STUDIO_VISION_MAX_IMAGE_COUNT, len(targets))
                    ) as pool:
                        payloads = list(
                            pool.map(
                                lambda pair: ImagePayload.from_file(pair[0], shot_type=pair[1]),
                                targets,
                            )
                        )
                else:
                    payloads = [
                        ImagePayload.from_file(
                            Path(originals[index].original_path),
                            shot_type=originals[index].shot_type.value,
                        )
                        for index in selected_indices
                    ]
                facts = [
                    {
                        "shot_type": item.shot_type.value,
                        "ocr": "" if force_refresh else item.local_ocr_text,
                    }
                    for item in originals
                ]

            vision_cache = VisionCacheRepository(self.db)
            model_name = (
                CLEAN_REANALYZE_VISION_MODEL
                if force_refresh
                else NORMAL_ROLE_MODELS["writing"]
            )
            locked_cache_values = {name: locked_values[name] for name in sorted(locked_fields)}
            image_hashes = [payload.sha256_hex for payload in payloads]
            vision_cache_key = vision_cache.make_cache_key(
                model_name, image_hashes, locked_cache_values
            )
            cached_analysis = None if force_refresh else vision_cache.get_analysis(vision_cache_key)
            if cached_analysis is None:
                response = self.openrouter_client.call_role(
                    "writing",
                    KOREAN_COPY_REQUIREMENT
                    + lock_prompt
                    + (
                        f"[고해상도 로컬 택 OCR — 판독 보조 근거] {ocr_summary}\n"
                        if ocr_summary
                        else ""
                    )
                    + (
                        " 사진에 실제로 보이는 목택·케어택 글자와 의류 실루엣만 근거로 판독하고, "
                        "프롬프트의 규칙 단어나 사진에 없는 패턴·사이즈·브랜드 문구를 "
                        "절대 출력에 복사하거나 지어내지 마세요. "
                        "목택에 실제 인쇄된 영문·한글 브랜드 글자를 케어택 제조사·판매원이나 "
                        "의류 외관보다 최우선으로 읽으세요. "
                        "유아·아동 전문 브랜드(베베드피노·블루독·밍크뮤 등)나 바디수트·"
                        "우주복·롬퍼, 또는 목택·케어택의 연령/신장/아동 표기가 확인되면 "
                        "반드시 gender_target을 KIDS로 판정하고, 성인 신장/둘레 슬래시"
                        "(예: 165/88A)나 성인·프리 표기(F, F1, Free, 55, 66 등)는 "
                        "절대 KIDS로 분류하지 마세요. "
                        "사이즈(size)는 목택·케어택에 실제 인쇄된 값만 그대로 기록하고, "
                        "숫자 없는 단위 문자열만 단독 반환하지 마세요. "
                        "목택이 없거나 훼손되어 브랜드 글자를 전혀 읽을 수 없을 때만 "
                        "brand를 노브랜드로 반환하세요. "
                        "작은 목택 보조 사이즈를 확인하세요. "
                        "상품명은 의류의 경우 [사이즈], 브랜드, 디자인 특징, 품목 순서로 작성하고 "
                        "(안내어 자체를 복사하지 말고) 색상은 쓰지 마세요. "
                        "소재와 실측은 케어택/줄자에서 실제 확인된 경우만 쓰고, 편집샵 코멘트는 "
                        "사진의 실루엣·봉제·로고·핏 중심으로 2~3문장 작성하세요. "
                        "사진 장수가 아니라 실제 마모·보풀·변색·이염·목늘어짐·택 상태를 근거로 "
                        "visual_condition_grade와 한국어 condition_signals(최대 3개)를 정하고, "
                        "상태 등급은 S(미사용 증거), A+(사용감 거의 없음), A(미세 사용감), "
                        "B(눈에 띄는 사용감), C(뚜렷한 하자) 기준으로 판단하세요. "
                        "garment_season 및 브랜드/시세 근거에 맞는 market_tier를 함께 반환하세요. "
                        "고가 디자이너/아카이브는 HIGH_END, 대중 인지도 브랜드는 MAINSTREAM, "
                        "그 외는 NON_MAINSTREAM으로 분류하고, "
                        "확인 근거가 부족하면 과장하지 마세요. "
                        "세부 카테고리는 668개 공식 번개장터 리프에 매핑 가능한 "
                        "한국어 품목으로 작성하세요.\n"
                    )
                    + str(facts),
                    bucket=analysis_bucket,
                    images=payloads,
                    max_images=STUDIO_VISION_MAX_IMAGE_COUNT,
                    max_tokens=2_400 if force_refresh else 1_200,
                    sku_id=sku_id,
                    extra_cache_context={"studio_review": True},
                    force_refresh=force_refresh,
                    model_override=CLEAN_REANALYZE_VISION_MODEL if force_refresh else None,
                )
                response_data = response.data
                usage_id = response.usage_id
                vision_cache.save_analysis(
                    cache_key=vision_cache_key,
                    model_name=model_name,
                    image_sha256_sequence=image_hashes,
                    locked_fields=locked_cache_values,
                    payload=response_data,
                    sku_id=sku_id,
                )
            else:
                response_data = cached_analysis
                usage_id = "vision_analysis_cache"
            data = enforce_size_measurement_evidence(ensure_korean_catalog_copy(response_data))
            data["ocr_summary"] = ocr_summary
            data["ocr_style_codes"] = list(tag_facts.ocr_style_codes)
            data["ocr_origin_signals"] = list(tag_facts.ocr_origin_signals)
            data["ocr_materials"] = list(tag_facts.ocr_materials)
            data["ocr_sizes"] = list(tag_facts.ocr_sizes)
            if "style_code" not in locked_fields and tag_facts.style_code:
                data["style_code"] = tag_facts.style_code
            if "model_line" not in locked_fields and not str(data.get("model_line") or ""):
                data["model_line"] = extract_model_line(
                    str(data.get("title") or "") if force_refresh else sku.title,
                    brand=str(data.get("brand") or ("" if force_refresh else sku.brand)),
                    category=str(data.get("category") or ("" if force_refresh else sku.category)),
                ) or next(
                    (
                        token
                        for token in ("MEXICO 66 NM", "MEXICO 66")
                        if token.casefold() in ocr_summary.casefold()
                    ),
                    "",
                )
            if not str(data.get("material") or "") and tag_facts.material:
                data["material"] = tag_facts.material
            if (
                "size" not in locked_fields
                and str(data.get("size") or "").strip() in {"", "확인 필요"}
                and tag_facts.ocr_sizes
            ):
                data["size"] = tag_facts.ocr_sizes[0]
                if str(data.get("size_source") or "none") == "none":
                    data["size_source"] = "care_tag"
            origin_signals = list(tag_facts.ocr_origin_signals)
            if origin_signals:
                existing_signals = data.get("vintage_signals")
                signal_values = existing_signals if isinstance(existing_signals, list) else []
                data["vintage_signals"] = list(dict.fromkeys([*signal_values, *origin_signals]))
            label_ocr_text = " ".join(
                str(fact.get("ocr") or "") for fact in facts if fact.get("ocr")
            )
            if "brand" not in locked_fields and re.search(
                r"(?:목|브랜드)?택.{0,12}(?:찢어|찢김|훼손).{0,12}"
                r"(?:판독\s*불가|읽을\s*수\s*없|글자.{0,5}(?:안\s*보|확인\s*불가))",
                label_ocr_text,
                flags=re.IGNORECASE,
            ):
                data["brand"] = "노브랜드"
            current = repository.get_sku(sku_id)
            if current is None:
                continue
            # Apply the lock again after parsing: model output must never replace a
            # user-confirmed catalog identity, even if it ignored the prompt.
            raw_locked_fields = (
                [] if force_refresh else current.attributes.get("manual_locked_fields", [])
            )
            locked_field_names = raw_locked_fields if isinstance(raw_locked_fields, list) else []
            locked_fields = {
                str(item)
                for item in locked_field_names
                if str(item)
                in {
                    "title", "brand", "gender_target", "size", "category",
                    "base_list_price_krw", "model_line", "style_code", "condition",
                    "color", "material",
                }
            }
            if "brand" in locked_fields:
                data["brand"] = current.brand
            if "gender_target" in locked_fields:
                data["gender_target"] = current.gender_target.value
            if "size" in locked_fields:
                data["size"] = current.size
            if "category" in locked_fields:
                data["category"] = current.category
            if "model_line" in locked_fields:
                data["model_line"] = str(current.attributes.get("model_line") or "")
            if "style_code" in locked_fields:
                data["style_code"] = str(current.attributes.get("style_code") or "")
            if "title" in locked_fields:
                data["title"] = current.title
            if "condition" in locked_fields:
                data["condition"] = current.condition_grade
            if "color" in locked_fields:
                data["color"] = current.color
            if "material" in locked_fields:
                data["material"] = current.material

            raw_field_values = {
                field_name: response_data.get(field_name, data.get(field_name, ""))
                for field_name in ("brand", "size", "gender_target", "category")
            }
            raw_brand = str(raw_field_values.get("brand") or "")
            raw_size = str(raw_field_values.get("size") or "")
            learned_user_fields: set[str] = set()
            applied_user_corrections: list[dict[str, str]] = []
            if not force_refresh:
                corrections = UserCorrectionRepository(self.db)
                for field_name in ("brand", "size", "gender_target", "category"):
                    if field_name in locked_fields:
                        continue
                    correction = corrections.find_correction(
                        field_name=field_name,
                        ai_value=raw_field_values.get(field_name),
                        brand=raw_brand,
                        size_raw=raw_size,
                        evidence=ocr_summary,
                    )
                    if correction is None:
                        continue
                    corrected_value = str(correction["user_value"])
                    data[field_name] = corrected_value
                    learned_user_fields.add(field_name)
                    applied_user_corrections.append(
                        {
                            "field_name": field_name,
                            "ai_value": str(raw_field_values.get(field_name) or ""),
                            "user_value": corrected_value,
                        }
                    )
            locked_category = str(
                data.get("category") or ("기타" if force_refresh else current.category)
            )
            evidence = [
                *facts,
                *[
                    str(value)
                    for value in (
                        ocr_summary,
                        label_ocr_text,
                        "" if force_refresh else current.title,
                        data.get("title"),
                        data.get("seo_title"),
                        data.get("model_line"),
                        data.get("size"),
                        response_data.get("size"),
                    )
                ],
            ]
            guarded_gender, guarded_category = enforce_audience_guardrail(
                data.get("gender_target")
                or ("UNISEX" if force_refresh else current.gender_target),
                locked_category,
                brand=data.get("brand") or ("" if force_refresh else current.brand),
                size=data.get("size") or ("Free" if force_refresh else current.size),
                evidence=evidence,
                manual_locked_fields=locked_fields,
            )
            data["gender_target"] = guarded_gender
            data["category"] = current.category if "category" in locked_fields else guarded_category
            if "size" not in locked_fields and "size" not in learned_user_fields:
                gbt_size = normalize_gbt_adult_size(
                    data.get("size"),
                    data.get("gender_target") or current.gender_target,
                    evidence=(
                        ocr_summary,
                        label_ocr_text,
                        str(data.get("category") or ""),
                        str(data.get("title") or ""),
                    ),
                )
                if gbt_size:
                    data["size"] = gbt_size
                    data["size_source"] = "care_tag"
            price = data.get("ai_suggested_price")
            learned_brand = (
                None
                if force_refresh
                else vision_cache.match_learned_brand(data.get("brand"), label_ocr_text)
            )
            brand = (
                current.brand
                if "brand" in locked_fields
                else learned_brand
                or canonical_brand(
                    str(data.get("brand") or ("" if force_refresh else current.brand))
                )
            )
            category = (
                current.category
                if "category" in locked_fields
                else str(data.get("category") or ("기타" if force_refresh else current.category))
            )
            size = (
                current.size
                if "size" in locked_fields
                else (
                    str(data.get("size") or "")
                    if "size" in learned_user_fields
                    else preserve_printed_size(data.get("size"), data.get("size_source"))
                )
            )
            if "brand" in locked_fields:
                # Do not let the model's conflicting brand survive in the title.
                data["title"] = ""
                data["seo_title"] = ""
            category_id = resolve_category_id(
                category, data.get("gender_target") or current.gender_target
            )
            title, seo_title = _catalog_title(
                data,
                brand=brand,
                category=category,
                size=size,
                color="",
            )
            if "title" in locked_fields:
                title = current.title
                seo_title = current.seo_title or current.title
            vintage_tier = str(
                data.get("vintage_tier")
                or ("" if force_refresh else current.attributes.get("vintage_tier"))
                or "standard"
            )
            raw_signals = data.get(
                "vintage_signals",
                [] if force_refresh else current.attributes.get("vintage_signals", []),
            )
            vintage_signals = list(raw_signals) if isinstance(raw_signals, list) else []
            rarity_class = resolve_rarity_class(
                brand=brand,
                rarity_class=(
                    data.get("rarity_class")
                    or ("" if force_refresh else current.attributes.get("rarity_class"))
                    or "STANDARD"
                ),
                vintage_signals=vintage_signals,
            )
            condition = (
                current.condition_grade
                if "condition" in locked_fields
                else str(
                    data.get("condition")
                    or ("사용감 적음" if force_refresh else current.condition_grade)
                )
            )
            visual_grade = str(
                data.get("visual_condition_grade")
                or ("" if force_refresh else current.attributes.get("visual_condition_grade"))
                or "A"
            )
            raw_condition_signals = data.get(
                "condition_signals",
                [] if force_refresh else current.attributes.get("condition_signals", []),
            )
            condition_signals = (
                [str(item) for item in raw_condition_signals[:3]]
                if isinstance(raw_condition_signals, list)
                else []
            )
            garment_season = str(
                data.get("garment_season")
                or ("" if force_refresh else current.attributes.get("garment_season"))
                or "ALL_SEASON"
            )
            ai_market_tier = str(
                data.get("market_tier")
                or ("" if force_refresh else current.attributes.get("market_tier"))
                or "MAINSTREAM"
            )
            material = (
                current.material
                if "material" in locked_fields
                else str(data.get("material") or "")
            )
            llm_price = (
                price
                if isinstance(price, int) and not isinstance(price, bool) and price >= 0
                else (0 if force_refresh else current.attributes.get("ai_suggested_price_krw"))
            )
            llm_price_krw = (
                llm_price if isinstance(llm_price, int) and not isinstance(llm_price, bool) else 0
            )
            raw_keywords = data.get("clean_search_query") or data.get("search_keywords") or title
            if isinstance(raw_keywords, list):
                search_keywords: str | list[str] | None = [str(item) for item in raw_keywords]
            elif isinstance(raw_keywords, str):
                search_keywords = raw_keywords
            else:
                search_keywords = title
            raw_features = data.get("features")
            features = (
                [str(item) for item in raw_features] if isinstance(raw_features, list) else None
            )
            reference_media = repository.list_media(sku_id)
            front_cutout = next(
                (
                    item
                    for item in reference_media
                    if item.media_role == MediaRole.STUDIO_SHADOW
                    and item.shot_type == ShotType.FRONT
                    and Path(item.studio_path or item.original_path).is_file()
                ),
                None,
            )
            if front_cutout is not None:
                reference_image_path = front_cutout.studio_path or front_cutout.original_path
            else:
                reference_image_path = None
            front_media = next(
                (
                    item
                    for item in reference_media
                    if item.media_role == MediaRole.ORIGINAL and item.shot_type == ShotType.FRONT
                ),
                None,
            )
            if front_media is None:
                front_media = next(
                    (
                        item
                        for item in reference_media
                        if item.media_role == MediaRole.ORIGINAL and item.is_primary
                    ),
                    next(
                        (item for item in reference_media if item.media_role == MediaRole.ORIGINAL),
                        None,
                    ),
                )
            if reference_image_path is None and front_media is not None:
                reference_image_path = front_media.original_path
            style_code = sanitize_style_code(
                data.get("style_code")
                or ("" if force_refresh else current.attributes.get("style_code"))
                or "",
                brand=brand,
            )
            model_line = str(
                data.get("model_line")
                or ("" if force_refresh else current.attributes.get("model_line"))
                or ""
            ) or extract_model_line(title, brand=brand, category=category)
            if locked_fields.intersection(
                {"brand", "category", "gender_target", "size", "model_line", "style_code"}
            ):
                search_keywords = [
                    value
                    for value in (brand, category, model_line, style_code, size)
                    if value
                ]
            market_estimate = self._bunjang_market_estimate(
                brand=brand,
                category=category,
                search_keywords=search_keywords,
                style_code=style_code,
                model_line=model_line,
                bunjang_pid=next(
                    (
                        listing.remote_listing_id
                        for listing in ListingRepository(self.db).list_for_sku(sku_id)
                        if listing.channel_code == ChannelCode.BUNJANG and listing.remote_listing_id
                    ),
                    None,
                ),
                features=features,
                gender_target=str(data.get("gender_target") or current.gender_target.value),
                size=size,
                market_tier=resolve_market_tier(
                    brand=brand,
                    ai_market_tier=ai_market_tier,
                ),
                reference_image_path=reference_image_path,
                ocr_summary=ocr_summary,
            )
            retail_price = None
            retail_provider = self._retail_price_provider()
            if retail_provider is not None:
                try:
                    try:
                        retail_price = retail_provider.get_retail_price(
                            brand=brand,
                            product=title,
                            category=category,
                            style_code=style_code,
                            model_line=model_line,
                        )
                    except TypeError:
                        # Preserve compatibility with older injected providers.
                        retail_price = retail_provider.get_retail_price(
                            brand=brand,
                            product=title,
                            category=category,
                        )
                except Exception as exc:
                    logger.debug("Retail price anchor unavailable: %s", exc)

            ai_pricing_cache = AiPricingCacheRepository(self.db)
            if force_refresh:
                web_anchor_key = AiPricingCacheRepository.web_anchor_key(
                    brand=brand,
                    model_line=model_line,
                    style_code=style_code,
                    category=category,
                    gender_target=str(data.get("gender_target") or current.gender_target.value),
                    size=size,
                )
                ai_pricing_cache.invalidate_web_anchor_key(web_anchor_key)
            judge_result = ComparableJudge(
                getattr(self, "openrouter_client", None), ai_pricing_cache
            ).review_estimate(
                market_estimate,
                brand=brand,
                model_line=model_line,
                style_code=style_code,
                category=category,
                gender_target=str(data.get("gender_target") or current.gender_target.value),
                size=size,
                title=title,
                ocr_summary=ocr_summary,
                sku_id=sku_id,
                force_refresh=force_refresh,
            )
            market_estimate = judge_result.estimate
            resolved_tier = resolve_market_tier(
                brand=brand,
                p50_krw=market_estimate.p50_krw,
                median_krw=market_estimate.median_krw,
                sample_count=market_estimate.sample_count,
                ai_market_tier=ai_market_tier,
            )

            if self._web_anchor_allowed(
                market_tier=resolved_tier, style_code=style_code
            ):
                web_anchor, web_anchor_invoked = lookup_web_market_anchor_if_needed(
                    getattr(self, "openrouter_client", None),
                    domestic_sample_count=market_estimate.sample_count,
                    market_tier=resolved_tier,
                    style_code=style_code,
                    model_line=model_line,
                    retail_price_krw=retail_price,
                    brand=brand,
                    category=category,
                    gender_target=str(data.get("gender_target") or current.gender_target.value),
                    size=size,
                    cache=ai_pricing_cache,
                    sku_id=sku_id,
                    force_refresh=force_refresh,
                )
            else:
                web_anchor, web_anchor_invoked = None, False

            anchor_confidence = str((web_anchor or {}).get("confidence") or "").upper()
            anchor_sources_value = (web_anchor or {}).get("sources")
            anchor_has_sources = isinstance(anchor_sources_value, list | tuple) and any(
                isinstance(source, dict)
                and str(source.get("url") or "").startswith(("http://", "https://"))
                for source in anchor_sources_value
            )
            anchor_is_trusted = anchor_confidence in {"HIGH", "MEDIUM"} and anchor_has_sources
            _c2c_domains = (
                "bunjang.co.kr",
                "daangn.com",
                "joongna.com",
                "hellomarket.com",
                "fruitsfamily.com",
                "secondwear.co.kr",
            )
            anchor_has_non_c2c_source = isinstance(anchor_sources_value, list | tuple) and any(
                isinstance(source, dict)
                and str(source.get("url") or "").startswith(("http://", "https://"))
                and not any(
                    domain in str(source.get("url") or "").casefold()
                    for domain in _c2c_domains
                )
                for source in anchor_sources_value
            )
            if retail_price is None and anchor_is_trusted and anchor_has_non_c2c_source:
                for retail_key in ("retail_price_krw", "resale_new_krw"):
                    candidate_price = (web_anchor or {}).get(retail_key)
                    if (
                        isinstance(candidate_price, int)
                        and not isinstance(candidate_price, bool)
                        and candidate_price > 0
                    ):
                        retail_price = candidate_price
                        break
            used_mid_value = (web_anchor or {}).get("used_mid_krw")
            web_used_market_price = (
                used_mid_value
                if market_estimate.sample_count < 3
                and anchor_is_trusted
                and isinstance(used_mid_value, int)
                and not isinstance(used_mid_value, bool)
                and used_mid_value > 0
                else None
            )
            pricing_fallback_krw = web_used_market_price or llm_price_krw

            learning = SalesPricingLearner(self.db).learn(
                brand=brand,
                category=category,
                market_tier=resolved_tier,
                market_price_krw=(
                    market_estimate.p50_krw or market_estimate.median_krw or pricing_fallback_krw
                ),
            )
            pricing_result = calculate_price_v2(
                estimate=market_estimate,
                brand=brand,
                size=size,
                gender_target=(data.get("gender_target") or current.gender_target.value),
                visual_condition_grade=visual_grade,
                market_tier=ai_market_tier,
                garment_season=garment_season,
                llm_price_krw=pricing_fallback_krw,
                retail_price_krw=retail_price,
                learned_multiplier=learning.learned_multiplier,
                learned_sample_count=learning.sample_count,
                learned_avg_days_to_sell=learning.learned_avg_days_to_sell,
                learned_basis=learning.learned_basis,
                learned_historical_median_krw=learning.historical_median_krw,
                vintage_tier=vintage_tier,
                rarity_class=rarity_class,
                vintage_signals=vintage_signals,
                category=category,
                material=material,
                title=title,
                design_appeal=str(data.get("design_appeal") or "MEDIUM"),
                ai_suggested_price_krw=llm_price_krw,
            )
            suggested_price: int | None = (
                pricing_result.recommended_krw if pricing_result.recommended_krw > 0 else None
            )
            market_samples_sufficient = market_estimate.sample_count >= 3 or (
                market_estimate.sample_count >= 2
                and (
                    market_estimate.sold_count >= 1
                    or (market_estimate.avg_visual_similarity or 0.0) >= 0.72
                    or (market_estimate.avg_semantic_similarity or 0.0) >= 0.78
                )
            )
            price_evidence: dict[str, object] = {
                "recommended_krw": pricing_result.recommended_krw,
                "market_recommended_krw": (
                    pricing_result.market_price_krw if market_samples_sufficient else 0
                ),
                "min_krw": market_estimate.min_krw,
                "median_krw": market_estimate.median_krw,
                "max_krw": market_estimate.max_krw,
                "p25_krw": market_estimate.p25_krw,
                "p50_krw": market_estimate.p50_krw,
                "p75_krw": market_estimate.p75_krw,
                "recent_sold_count": market_estimate.recent_sold_count,
                "sample_count": market_estimate.sample_count,
                "ai_judge_applied": market_estimate.judge_applied,
                "ai_judge_status": market_estimate.judge_status,
                "ai_judge_candidate_count": market_estimate.judge_candidate_count,
                "ai_judge_kept_count": market_estimate.judge_kept_count,
                "ai_judge_rejected_count": market_estimate.judge_rejected_count,
                "ai_judge_rejections": [dict(item) for item in market_estimate.judge_rejections],
                "web_anchor_invoked": web_anchor_invoked,
                "web_anchor": web_anchor or {},
                "web_used_market_price_krw": web_used_market_price,
                "sold_count": market_estimate.sold_count,
                "ask_to_sold_ratio": market_estimate.ask_to_sold_ratio,
                "warehouse_sample_count": market_estimate.warehouse_sample_count,
                "warehouse_sold_count": market_estimate.warehouse_sold_count,
                "visual_reranked": market_estimate.visual_reranked,
                "visual_matched_count": market_estimate.visual_matched_count,
                "avg_visual_similarity": market_estimate.avg_visual_similarity,
                "avg_semantic_similarity": market_estimate.avg_semantic_similarity,
                "semantic_reranked": market_estimate.semantic_reranked,
                "semantic_matched_count": market_estimate.semantic_matched_count,
                "comparables": [dict(listing) for listing in market_estimate.sample_listings],
                "query": market_estimate.query,
                "source": (
                    market_estimate.source if market_samples_sufficient else "global_ai_fallback"
                ),
                "platforms_used": list(market_estimate.platforms_used),
                "global_ai_estimated_price_krw": llm_price_krw,
                "llm_suggested_price_krw": llm_price_krw,
                "vintage_tier": vintage_tier,
                "rarity_class": rarity_class,
                "market_tier": pricing_result.market_tier,
                "visual_condition_grade": pricing_result.visual_condition_grade,
                "condition_grade": condition,
                "condition_signals": condition_signals,
                "garment_season": pricing_result.garment_season,
                "season_status": pricing_result.season_status,
                "size_liquidity_factor": pricing_result.size_liquidity_factor,
                "retail_price_krw": pricing_result.retail_price_krw,
                "defer_markdown_until_season": (pricing_result.defer_markdown_until_season),
                "percentile_used": pricing_result.percentile_used,
                "retail_anchor_warning": pricing_result.retail_anchor_warning,
                "learned_multiplier": pricing_result.learned_multiplier,
                "learned_sample_count": pricing_result.learned_sample_count,
                "learned_avg_days_to_sell": pricing_result.learned_avg_days_to_sell,
                "learned_basis": pricing_result.learned_basis,
                "learned_historical_median_krw": (pricing_result.learned_historical_median_krw),
                "pricing_steps": [dict(step) for step in pricing_result.pricing_steps],
            }
            remote_price = current.attributes.get("bunjang_remote_price_krw")
            previous_price = (
                remote_price
                if (
                    isinstance(remote_price, int)
                    and not isinstance(remote_price, bool)
                    and remote_price >= 30_000
                )
                else current.base_list_price_krw
            )
            review_reason: str | None = None
            if pricing_result.retail_anchor_warning:
                review_reason = pricing_result.retail_anchor_warning
            elif (
                market_estimate.judge_applied
                and market_estimate.judge_kept_count == 0
                and web_used_market_price is None
            ):
                review_reason = (
                    "AI 매물 검수 후 동급 표본 0건이며 확인 가능한 웹검색 중고 실측가가 없어 "
                    "수동 검토가 필요합니다."
                )
            elif (
                isinstance(previous_price, int)
                and previous_price >= 30_000
                and suggested_price is not None
                and suggested_price <= previous_price * 0.7
            ):
                review_reason = (
                    f"기존가 {previous_price:,}원 대비 추천가 {suggested_price:,}원으로 "
                    "30% 이상 하락했습니다."
                )
            elif (
                pricing_result.market_tier == "HIGH_END"
                and isinstance(previous_price, int)
                and suggested_price is not None
                and suggested_price < previous_price
            ):
                review_reason = (
                    f"고가 브랜드 추천가가 기존가 {previous_price:,}원보다 "
                    f"낮습니다 ({suggested_price:,}원)."
                )
            # Only workroom-entered measurements have an approved provenance.
            measurements = (
                current.measurements
                if current.attributes.get("measurements_source") == "manual"
                else None
            )
            features_value = data.get("features")
            features = features_value if isinstance(features_value, list) else []
            hashtags = build_bunjang_hashtags(
                brand=brand,
                category=category,
                title=title,
                material=material,
                features=features,
                gender_target=data.get("gender_target") or current.gender_target,
                hashtags=data.get("hashtags", current.attributes.get("hashtags", [])),
            )
            description = format_ninety_nine_description(
                brand=brand,
                size=size,
                condition=condition,
                material=material,
                measurements=measurements,
                check=current.condition_notes,
                item_comment=data.get("item_comment", ""),
                styling_comment=data.get("styling", ""),
                vintage_tier=vintage_tier,
                vintage_signals=vintage_signals,
                plain_mode=getattr(self, "plain_description", False),
            )
            fields: dict[str, object] = {
                "title": title,
                "seo_title": seo_title,
                "brand": brand,
                "category": category,
                "size": size,
                "gender_target": str(data.get("gender_target") or current.gender_target.value),
                "condition_grade": condition,
                "color": (
                    current.color
                    if "color" in locked_fields
                    else str(data.get("color") or current.color)
                ),
                "material": material,
                "measurements": measurements or {},
                "description": description,
                "attributes": {
                    **current.attributes,
                    "ai_suggested_price_krw": suggested_price,
                    "ai_recommended_price_krw": suggested_price,
                    "bunjang_price_evidence": price_evidence,
                    "vintage_tier": vintage_tier,
                    "vintage_signals": vintage_signals,
                    "rarity_class": rarity_class,
                    "market_tier": pricing_result.market_tier,
                    "visual_condition_grade": pricing_result.visual_condition_grade,
                    "condition_signals": condition_signals,
                    "garment_season": pricing_result.garment_season,
                    "season_status": pricing_result.season_status,
                    "size_liquidity_factor": pricing_result.size_liquidity_factor,
                    "retail_price_krw": pricing_result.retail_price_krw,
                    "model_line": model_line,
                    "style_code": style_code,
                    "analysis_field_values": raw_field_values,
                    "applied_user_corrections": applied_user_corrections,
                    "ocr_summary": ocr_summary,
                    "ocr_style_codes": list(tag_facts.ocr_style_codes),
                    "ocr_origin_signals": list(tag_facts.ocr_origin_signals),
                    "ocr_materials": list(tag_facts.ocr_materials),
                    "ocr_sizes": list(tag_facts.ocr_sizes),
                    "defer_markdown_until_season": (pricing_result.defer_markdown_until_season),
                    "percentile_used": pricing_result.percentile_used,
                    "hashtags": hashtags,
                    "measurements_source": current.attributes.get("measurements_source"),
                    "bunjang_category_id": category_id,
                    "bunjang_category_path": BUNJANG_LEAVES_BY_ID[category_id].path,
                    "price_review_required": review_reason is not None,
                    "price_review_reason": review_reason or "",
                },
            }
            if isinstance(suggested_price, int) and not isinstance(suggested_price, bool):
                if "base_list_price_krw" not in locked_fields:
                    fields["base_list_price_krw"] = suggested_price
                    fields["band_list_price_krw"] = suggested_price
            with self.db.write_transaction():
                repository.update_sku(sku_id, expected_lock_version=current.lock_version, **fields)
                repository.mark_bunjang_sync_dirty(
                    sku_id,
                    ("title", "price", "description", "tags", "category", "brand"),
                )
                current = repository.get_sku(sku_id)
                if current is not None and current.state == SkuState.PHOTOGRAPHED:
                    self.unit_of_work.transition_sku_state(
                        sku_id,
                        SkuState.ANALYZED,
                        event_type="SKU_ANALYZED",
                        actor="studio_workspace",
                        payload={
                            "bucket": analysis_bucket.value,
                            "usage_id": usage_id,
                        },
                    )
            updated_ids.append(sku_id)
        return tuple(updated_ids)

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
