"""Service types imported by the runtime composition facade."""

# ruff: noqa: E402


from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from nnos.budget.governor import BudgetGovernor
from nnos.channels.band.channel_adapter import BandAdapter
from nnos.channels.band.planner import (
    next_band_reservation_datetime,
    next_band_schedule,
)
from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.bunjang.adapter import BunjangAdapter, BunjangEditItem
from nnos.channels.bunjang.exporter import (
    CONDITION_CODES,
    IMAGE_LIMIT_PER_PRODUCT,
    stage_upload_bundle,
)
from nnos.channels.fruits.adapter import FruitsAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.config.paths import StorageConfig, apply_model_cache_environment
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.domain.catalog_copy import (
    build_bunjang_hashtags,
    format_ninety_nine_description,
    protect_vintage_price,
)
from nnos.domain.categories import BUNJANG_LEAVES_BY_ID, resolve_category_id
from nnos.domain.entities import (
    KST,
    PRIORITY_PUBLISH,
    ChannelListing,
    LiquidateTransitionCommand,
    Sku,
    SkuMedia,
    SoldTransitionCommand,
    kst_now,
    kst_now_iso,
)
from nnos.domain.enums import (
    BandRotationStatus,
    BudgetBucket,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobStatus,
    OutboxJobType,
    ShotType,
    SkuState,
)
from nnos.domain.media_order import (
    effective_media,
    sort_media_standard,
    standard_media_sort_orders,
    studio_shadow_original_map,
)
from nnos.domain.normalization import (
    canonical_brand,
    enforce_size_measurement_evidence,
    normalize_exact_match_title,
    normalize_product_title,
    preserve_printed_size,
    remove_title_color_words,
)
from nnos.domain.uid import compute_item_uid
from nnos.gpu.label_ocr import PaddleLabelOcrEngine, PaddleOcrBackend
from nnos.gpu.shot_and_rag import EmbeddingRepository, SiglipShotAndRagEngine
from nnos.gpu.studio.vton_catvton import (
    CatVTONPlugin,
    ModelTemplateError,
    ModelTemplateNotFoundError,
    ModelTemplateRegistry,
    build_vton_output_filename,
    infer_garment_part,
)
from nnos.gpu.studio.vton_fashn_fal import (
    FalFashnVtonBackend,
    FashnConfigurationError,
    resolve_fal_api_key,
)
from nnos.gpu.vram_orchestrator import GpuError, GPUTier
from nnos.gpu.worker import LocalGPUWorker, LocalPerceptionResult
from nnos.intelligence.band_disposal_selector import BandDisposalSelector
from nnos.intelligence.bunjang_market_pricing import (
    BunjangMarketPriceClient,
    BunjangPriceEstimate,
    BunjangPriceProvider,
)
from nnos.intelligence.grouping import (
    capture_time_for_path,
    group_images_by_capture_time,
    sort_images_chronologically,
)
from nnos.intelligence.openrouter_client import (
    KOREAN_COPY_REQUIREMENT,
    ImagePayload,
    OpenRouterClient,
    ensure_korean_catalog_copy,
    select_vision_image_indices,
)
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.pricing_engine_v2 import (
    PublicWebRetailPriceClient,
    RetailPriceProvider,
    calculate_price_v2,
    resolve_market_tier,
    season_status_for_month,
)
from nnos.intelligence.sales_learner import SalesPricingLearner
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.optimization_repo import (
    OptimizationProposal,
    OptimizationProposalRepository,
    ProposalStatus,
)
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sale_outcome_repo import SaleOutcome, SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.ledger.vision_cache_repo import VisionCacheRepository
from nnos.lifecycle.media_archiver import StorageLifecycleManager
from nnos.media.working_master import (
    MediaVaultMaintenance,
    ingest_paths_to_vault_parallel,
    managed_media_roots,
    managed_roots_for_db,
    safe_delete_managed_files,
)
from nnos.orchestrator.catchup_scheduler import (
    DEFAULT_MARKDOWN_RULES,
    DEFAULT_MIN_MARKDOWN_PRICE_KRW,
    WakeCatchUpScheduler,
)
from nnos.orchestrator.cross_channel_lock import CrossChannelLock, OutboxDispatcher
from nnos.orchestrator.intake_pipeline import IntakePipeline, _catalog_title
from nnos.transports.sleep_guard import PowerEvent, SleepGuard
from nnos.transports.web_cdp import (
    DEFAULT_BAND_URL,
    DEFAULT_BUNJANG_URL,
    DEFAULT_FRUITS_URL,
    WebCDPTransport,
)

logger = logging.getLogger("nnos.bootstrap")
_BUNJANG_FOLDER_NAME = re.compile(r"^(\d+)_(.+)$")
_BUNJANG_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def _band_disposal_price_range(gender_target: GenderTarget) -> tuple[int, int]:
    if gender_target in {GenderTarget.WOMEN, GenderTarget.KIDS}:
        return 3_000, 7_000
    return 7_000, 10_000


def _recovery_image_sort_key(path: Path) -> tuple[tuple[int, object], ...]:
    """Sort recovery filenames naturally, including zero-padded numeric names."""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", path.name)
        if part
    )


def _live_market_pricing_disabled() -> bool:
    """Keep automated tests deterministic and allow an explicit offline switch."""

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return os.environ.get(
        "NNOS_DISABLE_LIVE_MARKET_PRICING", ""
    ).strip().casefold() in {"1", "true", "yes", "on"}


_MANUAL_SALE_CHANNEL_MAP: dict[str, ChannelCode] = {
    "BUNJANG": ChannelCode.BUNJANG,
    "DIRECT_CHAT": ChannelCode.BUNJANG,
    "DIRECT": ChannelCode.OTHER,
    "OFFLINE": ChannelCode.OFFLINE,
    "FRUITS": ChannelCode.FRUITS,
    "BAND": ChannelCode.BAND,
    "KARROT": ChannelCode.KARROT,
    "OTHER": ChannelCode.OTHER,
}


def _sale_int(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else None
    )


def _sale_datetime(value: object) -> datetime | None:
    """Parse Bunjang/ledger sale anchors without ever failing the settlement flow."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    match = re.fullmatch(
        r"(\d{4})[./-]\s*(\d{1,2})[./-]\s*(\d{1,2})\.?", text
    )
    if match:
        try:
            parsed = datetime(
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
                tzinfo=KST,
            )
        except ValueError:
            return None
        return parsed
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def _sale_days_to_sell(anchor: object, sold_at: str) -> int | None:
    anchor_dt = _sale_datetime(anchor)
    sold_dt = _sale_datetime(sold_at)
    if anchor_dt is None or sold_dt is None:
        return None
    return max(0, (sold_dt - anchor_dt).days)


def _sale_metadata_for_sku(sku: Sku) -> dict[str, str]:
    attributes = sku.attributes
    return {
        "brand": sku.brand.strip(),
        "category": sku.category.strip(),
        "size": sku.size.strip(),
        "gender_target": sku.gender_target.value,
        "market_tier": str(attributes.get("market_tier") or "MAINSTREAM").strip(),
        "visual_condition_grade": str(
            attributes.get("visual_condition_grade") or "A"
        ).strip(),
        "garment_season": str(
            attributes.get("garment_season") or "ALL_SEASON"
        ).strip(),
    }


def _sale_initial_list_price(sku: Sku, fallback: int = 0) -> int:
    """Prefer the pre-markdown Bunjang anchor so realization ratios stay honest."""
    raw_anchor = sku.attributes.get("bunjang_markdown_base_price_krw")
    if (
        isinstance(raw_anchor, int)
        and not isinstance(raw_anchor, bool)
        and raw_anchor > 0
    ):
        return raw_anchor
    if fallback > 0:
        return fallback
    return sku.base_list_price_krw if sku.base_list_price_krw > 0 else fallback


def _snapshot_bunjang_sale_outcome(
    db: LedgerDatabase,
    signal: SoldSignal,
    sku: Sku,
    listing: ChannelListing | None = None,
) -> SaleOutcome | None:
    """Snapshot one Bunjang sale for local self-learning; never fail the sync."""
    if signal.channel_code is not ChannelCode.BUNJANG:
        return None
    try:
        if listing is None:
            listing = ListingRepository(db).find_by_remote_listing(
                channel_code=ChannelCode.BUNJANG,
                account_id=signal.account_id,
                remote_listing_id=signal.remote_listing_id,
            )
        outcomes = SaleOutcomeRepository(db)
        existing = outcomes.get_for_sku(sku.sku_id)
        if existing is not None and existing.source == "MANUAL_CONFIRM":
            return None
        sold_at = sku.sold_at or signal.detected_at or kst_now_iso()
        initial_price = _sale_initial_list_price(
            sku,
            listing.listed_price_krw if listing is not None else 0,
        )
        if initial_price <= 0:
            initial_price = signal.final_sold_price_krw
        attributes = sku.attributes
        metadata = _sale_metadata_for_sku(sku)
        views = _sale_int(signal.raw_metadata.get("views"))
        if views is None:
            views = _sale_int(attributes.get("bunjang_views"))
        likes = _sale_int(signal.raw_metadata.get("likes"))
        if likes is None:
            likes = _sale_int(attributes.get("bunjang_likes"))
        return outcomes.upsert_sale_outcome(
            sku_id=sku.sku_id,
            channel_code="BUNJANG",
            initial_list_price_krw=initial_price,
            final_sold_price_krw=signal.final_sold_price_krw,
            sold_at=sold_at,
            source="BUNJANG_SYNC",
            days_to_sell=_sale_days_to_sell(
                signal.raw_metadata.get("registered_at")
                or attributes.get("bunjang_registered_at")
                or sku.first_listed_at,
                sold_at,
            ),
            views_at_sale=views,
            likes_at_sale=likes,
            brand=metadata["brand"],
            category=metadata["category"],
            size=metadata["size"],
            gender_target=metadata["gender_target"],
            market_tier=metadata["market_tier"],
            visual_condition_grade=metadata["visual_condition_grade"],
            garment_season=metadata["garment_season"],
        )
    except Exception as exc:
        # A learning snapshot must never turn a verified sale into a failed sync.
        logger.warning("Sale outcome snapshot failed for %s: %s", sku.sku_id, exc)
        return None


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class StudioFolderImportResult:
    """Counts and diagnostics for one studio-folder import attempt."""

    created_sku_ids: tuple[str, ...]
    duplicate_count: int
    liquidated_duplicate_count: int
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BunjangManualBatchExportResult:
    """Result summary for immutable, manually uploaded Bunjang batches."""

    output_root: Path
    batch_roots: tuple[Path, ...]
    exported_sku_ids: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]



class RuntimeServiceMixin:
    """Shared base for the runtime's domain-specific service method groups."""

    __slots__ = ()


__all__ = [
    'AnalysisServiceMixin',
    'Any',
    'BUNJANG_LEAVES_BY_ID',
    'BandAdapter',
    'BandDisposalSelector',
    'BandRotationRepository',
    'BandRotationStatus',
    'BudgetBucket',
    'BudgetGovernor',
    'BunjangAdapter',
    'BunjangEditItem',
    'BunjangManualBatchExportResult',
    'BunjangMarketPriceClient',
    'BunjangPriceEstimate',
    'BunjangPriceProvider',
    'BunjangServiceMixin',
    'CONDITION_CODES',
    'Callable',
    'CashflowCandidate',
    'CashflowPolicy',
    'CashflowService',
    'CashflowServiceMixin',
    'BunjangSoldBandAction',
    'CatVTONPlugin',
    'ChannelAdapter',
    'ChannelCode',
    'ChannelListing',
    'ChannelRegistry',
    'CheckpointRepository',
    'CrossChannelLock',
    'CrossChannelActionItem',
    'CrossChannelReconcileService',
    'CrossChannelReconcileSummary',
    'SaleRecoveryItem',
    'SaleRecoverySummary',
    'DEFAULT_BAND_URL',
    'DEFAULT_BUNJANG_URL',
    'DEFAULT_FRUITS_URL',
    'DEFAULT_MARKDOWN_RULES',
    'DEFAULT_MIN_MARKDOWN_PRICE_KRW',
    'EmbeddingRepository',
    'FalFashnVtonBackend',
    'FashnConfigurationError',
    'FruitsAdapter',
    'GPUTier',
    'GenderTarget',
    'GpuError',
    'IMAGE_LIMIT_PER_PRODUCT',
    'ImagePayload',
    'IntakePipeline',
    'KOREAN_COPY_REQUIREMENT',
    'KST',
    'LedgerDatabase',
    'LedgerUnitOfWork',
    'LiquidateTransitionCommand',
    'ListingRepository',
    'ListingStatus',
    'LocalGPUWorker',
    'LocalPerceptionResult',
    'Mapping',
    'MediaRole',
    'MediaVaultMaintenance',
    'ModelTemplateError',
    'ModelTemplateNotFoundError',
    'ModelTemplateRegistry',
    'MutationOutcome',
    'OpenRouterClient',
    'OptimizationAdvisor',
    'OptimizationProposal',
    'OptimizationProposalRepository',
    'OptimizationServiceMixin',
    'OutboxDispatcher',
    'OutboxJobStatus',
    'OutboxJobType',
    'OutboxRepository',
    'PRIORITY_PUBLISH',
    'PaddleLabelOcrEngine',
    'PaddleOcrBackend',
    'Path',
    'PowerEvent',
    'ProposalStatus',
    'PublicWebRetailPriceClient',
    'PublishRequest',
    'RetailPriceProvider',
    'RuntimeServiceMixin',
    'SaleOutcome',
    'SaleOutcomeRepository',
    'SalesPricingLearner',
    'SalesServiceMixin',
    'SecureStore',
    'Sequence',
    'ShotType',
    'SiglipShotAndRagEngine',
    'Sku',
    'SkuMedia',
    'SkuRepository',
    'SkuState',
    'SleepGuard',
    'SoldSignal',
    'SoldTransitionCommand',
    'StorageConfig',
    'StorageLifecycleManager',
    'StudioFolderImportResult',
    'UTC',
    'WakeCatchUpScheduler',
    'WebCDPTransport',
    'VisionCacheRepository',
    '_BUNJANG_FOLDER_NAME',
    '_BUNJANG_IMAGE_SUFFIXES',
    '_MANUAL_SALE_CHANNEL_MAP',
    '__all__',
    '_band_disposal_price_range',
    '_catalog_title',
    '_live_market_pricing_disabled',
    '_recovery_image_sort_key',
    '_sale_datetime',
    '_sale_days_to_sell',
    '_sale_initial_list_price',
    '_sale_int',
    '_sale_metadata_for_sku',
    '_sha256_path',
    '_snapshot_bunjang_sale_outcome',
    'apply_model_cache_environment',
    'build_bunjang_hashtags',
    'build_vton_output_filename',
    'calculate_price_v2',
    'canonical_brand',
    'capture_time_for_path',
    'compute_item_uid',
    'dataclass',
    'date',
    'datetime',
    'default_secure_store_path',
    'effective_media',
    'enforce_size_measurement_evidence',
    'ensure_korean_catalog_copy',
    'format_ninety_nine_description',
    'group_images_by_capture_time',
    'hashlib',
    'infer_garment_part',
    'ingest_paths_to_vault_parallel',
    'json',
    'kst_now',
    'kst_now_iso',
    'logger',
    'logging',
    'managed_media_roots',
    'managed_roots_for_db',
    'next_band_reservation_datetime',
    'next_band_schedule',
    'normalize_exact_match_title',
    'normalize_product_title',
    'os',
    'preserve_printed_size',
    'protect_vintage_price',
    're',
    'remove_title_color_words',
    'replace',
    'resolve_category_id',
    'resolve_fal_api_key',
    'resolve_market_tier',
    'safe_delete_managed_files',
    'season_status_for_month',
    'select_vision_image_indices',
    'shutil',
    'sort_media_standard',
    'sort_images_chronologically',
    'stage_upload_bundle',
    'standard_media_sort_orders',
    'studio_shadow_original_map',
    'tempfile',
    'timedelta',
]

from .analysis_service import AnalysisServiceMixin
from .bunjang_service import BunjangServiceMixin
from .cashflow_service import (
    CashflowCandidate,
    CashflowPolicy,
    CashflowService,
    CashflowServiceMixin,
)
from .cross_channel_reconcile_service import (
    BunjangSoldBandAction,
    CrossChannelActionItem,
    CrossChannelReconcileService,
    CrossChannelReconcileSummary,
    SaleRecoveryItem,
    SaleRecoverySummary,
)
from .optimization_service import OptimizationServiceMixin
from .sales_service import SalesServiceMixin
