"""Production composition root for the Ninety-Nine OS runtime."""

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
from nnos.channels.band.adapter import BandAdapter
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

logger = logging.getLogger(__name__)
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
    "FRUITS": ChannelCode.FRUITS,
    "BAND": ChannelCode.BAND,
    "KARROT": ChannelCode.KARROT,
    "OTHER": ChannelCode.BUNJANG,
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


@dataclass(slots=True)
class NnosRuntime:
    """Owned application services and their shared SSOT infrastructure."""

    storage: StorageConfig
    db: LedgerDatabase
    unit_of_work: LedgerUnitOfWork
    budget_governor: BudgetGovernor
    gpu_worker: LocalGPUWorker
    sleep_guard: SleepGuard
    channel_registry: ChannelRegistry
    cross_channel_lock: CrossChannelLock
    outbox_dispatcher: OutboxDispatcher
    storage_lifecycle: StorageLifecycleManager
    catchup_scheduler: WakeCatchUpScheduler
    intake_pipeline: IntakePipeline
    openrouter_client: OpenRouterClient | None
    fal_vton_backend: FalFashnVtonBackend | None = None
    use_local_siglip: bool = False
    bunjang_price_client: BunjangMarketPriceClient | None = None
    retail_price_provider: RetailPriceProvider | None = None

    def _managed_media_roots(self) -> tuple[Path, ...]:
        """Register the runtime's strictly managed filesystem roots on the DB."""
        roots: tuple[Path, ...]
        storage = getattr(self, "storage", None)
        if storage is not None and hasattr(storage, "app_root"):
            roots = managed_media_roots(storage)
        else:
            inferred = list(managed_roots_for_db(self.db))
            hot_root = getattr(storage, "hot_media_root", None)
            if hot_root is not None:
                inferred.extend(
                    path.resolve(strict=False)
                    for path in Path(hot_root).glob("*/studio")
                    if path.is_dir()
                )
            roots = tuple(dict.fromkeys(inferred))
        self.db.managed_media_roots = roots
        hot_root = getattr(storage, "hot_media_root", None)
        self.db.managed_hot_media_root = Path(hot_root) if hot_root is not None else None
        return roots

    def _media_vault_dir(self) -> Path:
        storage = getattr(self, "storage", None)
        configured = getattr(storage, "media_vault_dir", None)
        if configured is not None:
            return Path(configured)
        roots = self._managed_media_roots()
        return next(root for root in roots if root.name == "media_vault")

    def cleanup_sold_media_vault(
        self, retention_days: int = 7
    ) -> dict[str, int]:
        self._managed_media_roots()
        return MediaVaultMaintenance(self.db, self.storage).cleanup_sold_media_vault(
            retention_days
        )

    def cleanup_orphan_vault_files(self) -> int:
        self._managed_media_roots()
        return MediaVaultMaintenance(self.db, self.storage).cleanup_orphan_vault_files()

    def export_bunjang_manual_batches(
        self,
        sku_ids: list[str],
        output_root: Path,
        batch_size: int = 50,
    ) -> BunjangManualBatchExportResult:
        """Export ready SKUs into numbered manual-upload bundles without DB writes."""
        if batch_size < 1:
            raise ValueError("batch_size는 1 이상이어야 합니다.")
        destination_root = Path(output_root).expanduser().resolve()
        repository = SkuRepository(self.db)
        ready: list[tuple[Sku, list[SkuMedia]]] = []
        skipped: list[tuple[str, str]] = []

        for sku_id in dict.fromkeys(sku_ids):
            sku = repository.get_sku(sku_id)
            sku_label = sku.sku_code if sku is not None else sku_id
            if sku is None:
                skipped.append((sku_label, "상품을 찾을 수 없습니다."))
                continue
            if len(normalize_product_title(sku.title, max_length=40).strip()) < 2:
                skipped.append((sku_label, "번개장터 상품명이 없거나 2자 미만입니다."))
                continue
            if sku.base_list_price_krw < 500:
                skipped.append((sku_label, "번개장터 등록 가격은 500원 이상이어야 합니다."))
                continue
            try:
                if sku.category.strip().casefold() in {"기타", "미분류", "unknown"}:
                    raise ValueError("번개장터 세부 카테고리를 확인해 주세요.")
                resolve_category_id(sku.category, sku.gender_target)
            except (KeyError, ValueError) as exc:
                skipped.append((sku_label, f"번개장터 카테고리를 확인해 주세요: {exc}"))
                continue
            if sku.condition_grade.strip() not in CONDITION_CODES:
                skipped.append((sku_label, "번개장터 상품 상태를 확인해 주세요."))
                continue
            if not 10 <= len(sku.description.strip()) <= 2_500:
                skipped.append((sku_label, "상품 설명은 10~2,500자여야 합니다."))
                continue
            media = [
                item
                for item in repository.list_media(sku_id)
                if item.media_role != MediaRole.STUDIO_VTON
            ]
            photos = effective_media(media, preserve_order=True)
            if not photos or len(photos) > IMAGE_LIMIT_PER_PRODUCT:
                skipped.append(
                    (sku_label, f"업로드 사진은 1~{IMAGE_LIMIT_PER_PRODUCT}장이어야 합니다.")
                )
                continue
            missing = [
                Path(item.original_path)
                for item in photos
                if not Path(item.original_path).is_file()
            ]
            if missing:
                skipped.append((sku_label, f"사진 파일을 찾을 수 없습니다: {missing[0]}"))
                continue
            ready.append((sku, media))

        if not ready:
            return BunjangManualBatchExportResult(
                output_root=destination_root,
                batch_roots=(),
                exported_sku_ids=(),
                skipped=tuple(skipped),
            )

        destination_root.mkdir(parents=True, exist_ok=True)
        batch_roots: list[Path] = []
        exported_ids: list[str] = []
        for offset in range(0, len(ready), batch_size):
            batch_index = len(batch_roots) + 1
            batch = ready[offset : offset + batch_size]
            start_number = offset + 1
            end_number = offset + len(batch)
            batch_root = destination_root / (
                f"batch_{batch_index:02d}_{start_number:03d}-{end_number:03d}"
            )
            batch_root.mkdir(parents=False, exist_ok=False)
            try:
                requests: list[PublishRequest] = []
                media_by_sku: dict[str, list[SkuMedia]] = {}
                for sku, media in batch:
                    photos = effective_media(media, preserve_order=True)
                    requests.append(
                        PublishRequest(
                            sku=sku,
                            channel_code=ChannelCode.BUNJANG,
                            account_id="default",
                            price_krw=sku.base_list_price_krw,
                            media_paths=tuple(Path(item.original_path) for item in photos),
                            idempotency_key=f"manual-export:{sku.sku_id}",
                            title_override=sku.title,
                            body_override=sku.description,
                        )
                    )
                    media_by_sku[sku.sku_id] = media

                with tempfile.TemporaryDirectory(
                    prefix="bunjang-manual-stage-"
                ) as staging_directory:
                    bundle = stage_upload_bundle(
                        requests,
                        output_root=Path(staging_directory),
                        media_by_sku=media_by_sku,
                    )
                    workbook_path = batch_root / f"bunjang_batch_{batch_index:02d}.xlsx"
                    shutil.move(str(bundle.excel_path), str(workbook_path))
                    shutil.move(str(bundle.root / "images"), str(batch_root / "images"))
                batch_roots.append(batch_root)
                exported_ids.extend(sku.sku_id for sku, _media in batch)
            except Exception:
                shutil.rmtree(batch_root)
                raise

        return BunjangManualBatchExportResult(
            output_root=destination_root,
            batch_roots=tuple(batch_roots),
            exported_sku_ids=tuple(exported_ids),
            skipped=tuple(skipped),
        )

    def run_catchup(self, wake_reason: PowerEvent = PowerEvent.COLD_BOOT) -> object:
        return self.catchup_scheduler.run_catchup_cycle(wake_reason)

    def run_bunjang_sync_sold(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Scan all Bunjang seller pages and commit only ledger-known sales."""
        listings = ListingRepository(self.db)
        outcomes = SaleOutcomeRepository(self.db)
        bunjang_listings = listings.list_sync_targets(
            channel_code=ChannelCode.BUNJANG,
            statuses=frozenset(ListingStatus),
        )
        account_ids = {listing.account_id for listing in bunjang_listings}
        initial_default_only = not account_ids
        targets_by_adapter: list[tuple[BunjangAdapter, list[Any]]] = []
        for candidate in self.channel_registry.list_by_channel(ChannelCode.BUNJANG):
            if not isinstance(candidate, BunjangAdapter):
                continue
            if initial_default_only:
                if candidate.account_id != "default":
                    continue
            elif candidate.account_id not in account_ids:
                continue
            targets = listings.list_sync_targets(
                channel_code=ChannelCode.BUNJANG,
                account_id=candidate.account_id,
                statuses=frozenset({ListingStatus.ACTIVE, ListingStatus.DELISTED}),
            )
            targets_by_adapter.append((candidate, targets))

        scanned_pages = 0
        scanned_rows = 0
        newly_sold_titles: list[str] = []
        failures: list[dict[str, str]] = []
        for adapter_index, (adapter, targets) in enumerate(targets_by_adapter, start=1):
            try:
                signals = adapter.sync_sold(targets)
            except Exception as exc:
                failures.append(
                    {
                        "account_id": adapter.account_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                if progress_callback is not None:
                    progress_callback(
                        adapter_index, len(targets_by_adapter), adapter.account_id
                    )
                continue
            stats = adapter.last_sync_sold_stats
            scanned_pages += stats.get("scanned_pages", 0)
            scanned_rows += stats.get("scanned_rows", 0)
            if progress_callback is not None:
                progress_callback(
                    adapter_index,
                    len(targets_by_adapter),
                    f"{adapter.account_id} · {stats.get('scanned_pages', 0)}페이지",
                )
            for signal in signals:
                # Seller accounts can contain products imported outside this ledger.
                # Count their rows, but never create phantom inventory for them.
                listing = listings.find_by_remote_listing(
                    channel_code=ChannelCode.BUNJANG,
                    account_id=adapter.account_id,
                    remote_listing_id=signal.remote_listing_id,
                )
                if listing is None and signal.sku_id:
                    fallback_listings = [
                        candidate_listing
                        for candidate_listing in listings.list_for_sku(signal.sku_id)
                        if candidate_listing.channel_code == ChannelCode.BUNJANG
                        and candidate_listing.account_id == adapter.account_id
                        and candidate_listing.listing_status
                        in {ListingStatus.ACTIVE, ListingStatus.DELISTED}
                    ]
                    if len(fallback_listings) == 1:
                        listing = fallback_listings[0]
                if listing is None:
                    continue
                outcome = self.cross_channel_lock.handle_sold_signal(signal)
                if outcome.result is not None:
                    title = str(signal.raw_metadata.get("title", "")).strip()
                    newly_sold_titles.append(title or signal.remote_listing_id)
                    self._record_bunjang_sale_outcome(
                        signal=signal,
                        listing=listing,
                        sku=outcome.result.sku,
                    )
                elif outcomes.get_for_sku(listing.sku_id) is None:
                    # Backfill sales committed before this learning ledger existed,
                    # without ever overwriting a manual negotiated-price record.
                    sold_sku = SkuRepository(self.db).get_sku(listing.sku_id)
                    if sold_sku is not None and sold_sku.state == SkuState.SOLD:
                        self._record_bunjang_sale_outcome(
                            signal=signal,
                            listing=listing,
                            sku=sold_sku,
                        )

        result: dict[str, Any] = {
            "scanned_pages": scanned_pages,
            "scanned_rows": scanned_rows,
            "newly_sold_count": len(newly_sold_titles),
            "newly_sold_titles": newly_sold_titles,
        }
        if failures:
            result["failed_count"] = len(failures)
            result["failed"] = failures
        return result

    def _record_bunjang_sale_outcome(
        self,
        *,
        signal: SoldSignal,
        listing: ChannelListing,
        sku: Sku,
    ) -> SaleOutcome | None:
        """Snapshot one Bunjang sale for local self-learning; never fail the sync."""
        return _snapshot_bunjang_sale_outcome(self.db, signal, sku, listing)

    def record_manual_sale_outcome(
        self,
        sku_id: str,
        final_sold_price_krw: int,
        channel_code: str,
        notes: str = "",
    ) -> SaleOutcome:
        """Record an optional external/negotiated sale, or correct an existing one."""
        if (
            isinstance(final_sold_price_krw, bool)
            or not isinstance(final_sold_price_krw, int)
            or final_sold_price_krw <= 0
        ):
            raise ValueError("final_sold_price_krw must be a positive integer")
        normalized_channel = channel_code.strip().upper()
        if normalized_channel not in _MANUAL_SALE_CHANNEL_MAP:
            raise ValueError(f"Unsupported sale channel: {channel_code}")
        repository = SkuRepository(self.db)
        outcomes = SaleOutcomeRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        if sku.state == SkuState.LIQUIDATED:
            raise ValueError("폐기된 상품은 판매 확정할 수 없습니다.")
        existing = outcomes.get_for_sku(sku_id)
        initial_price = (
            existing.initial_list_price_krw
            if existing is not None
            else _sale_initial_list_price(sku)
        )
        if initial_price <= 0:
            initial_price = final_sold_price_krw
        sold_at = (
            existing.sold_at
            if existing is not None
            else sku.sold_at or kst_now_iso()
        )
        attributes = sku.attributes
        days_to_sell = (
            existing.days_to_sell
            if existing is not None and existing.days_to_sell is not None
            else _sale_days_to_sell(
                attributes.get("bunjang_registered_at") or sku.first_listed_at,
                sold_at,
            )
        )
        metadata = _sale_metadata_for_sku(sku)
        with self.db.write_transaction():
            if sku.state == SkuState.SOLD:
                corrected = self.unit_of_work.correct_sold_price(
                    sku_id,
                    final_sold_price_krw,
                    actor="manual_sale_outcome",
                )
                if existing is None:
                    sold_at = corrected.sold_at or sold_at
            else:
                # Manual confirmations can arrive before a listing exists. Walk
                # the canonical lifecycle with audited UoW transitions instead
                # of trying an illegal direct transition to SOLD.
                current = repository.get_sku(sku_id)
                if current is None:
                    raise ValueError(f"SKU not found: {sku_id}")
                next_state = {
                    SkuState.SOURCED: SkuState.PHOTOGRAPHED,
                    SkuState.PHOTOGRAPHED: SkuState.ANALYZED,
                    SkuState.ANALYZED: SkuState.LISTED,
                }
                while current.state not in {SkuState.LISTED, SkuState.ROTATING}:
                    destination = next_state.get(current.state)
                    if destination is None:
                        raise ValueError(
                            f"{current.state.value} 상태의 상품은 판매 확정할 수 없습니다."
                        )
                    current = self.unit_of_work.transition_sku_state(
                        sku_id,
                        destination,
                        event_type="MANUAL_SALE_PREPARATION",
                        actor="manual_sale_outcome",
                    )
                locked = self.unit_of_work.record_sold_and_lock_channels(
                    SoldTransitionCommand(
                        sku_id=sku_id,
                        sold_channel=_MANUAL_SALE_CHANNEL_MAP[normalized_channel],
                        final_sold_price=final_sold_price_krw,
                        actor="manual_sale_outcome",
                        sold_account_id="default",
                        price_source="MANUAL_CONFIRM",
                        sold_at=sold_at,
                    )
                )
                sold_at = locked.sku.sold_at or sold_at
            return outcomes.upsert_sale_outcome(
                sku_id=sku_id,
                channel_code=normalized_channel,
                initial_list_price_krw=initial_price,
                final_sold_price_krw=final_sold_price_krw,
                sold_at=sold_at,
                source="MANUAL_CONFIRM",
                days_to_sell=days_to_sell,
                views_at_sale=_sale_int(attributes.get("bunjang_views")),
                likes_at_sale=_sale_int(attributes.get("bunjang_likes")),
                notes=notes,
                brand=metadata["brand"],
                category=metadata["category"],
                size=metadata["size"],
                gender_target=metadata["gender_target"],
                market_tier=metadata["market_tier"],
                visual_condition_grade=metadata["visual_condition_grade"],
                garment_season=metadata["garment_season"],
            )

    @staticmethod
    def _match_bunjang_unlinked_products(
        local_skus: Sequence[Sku],
        remote_products: Sequence[Mapping[str, Any]],
    ) -> list[tuple[Sku, Mapping[str, Any]]]:
        """Return only title-exact one-to-one candidates, using price to break ties."""
        local_by_title: dict[str, list[Sku]] = {}
        remote_by_title: dict[str, list[Mapping[str, Any]]] = {}
        for sku in local_skus:
            title = normalize_exact_match_title(sku.title)
            if title:
                local_by_title.setdefault(title, []).append(sku)
        for product in remote_products:
            remote_id = str(product.get("remote_listing_id") or "").strip()
            title_value = product.get("bunjang_remote_title")
            hidden = product.get("bunjang_hidden")
            price = product.get("bunjang_remote_price_krw")
            if (
                not remote_id
                or not isinstance(title_value, str)
                or not isinstance(hidden, bool)
                or not isinstance(price, int)
                or isinstance(price, bool)
            ):
                continue
            title = normalize_exact_match_title(title_value)
            if title:
                remote_by_title.setdefault(title, []).append(product)

        matches: list[tuple[Sku, Mapping[str, Any]]] = []
        for title, candidates in local_by_title.items():
            remote = remote_by_title.get(title, [])
            if len(candidates) == 1 and len(remote) == 1:
                matches.append((candidates[0], remote[0]))
                continue
            edges: list[tuple[Sku, Mapping[str, Any]]] = []
            local_degrees: dict[str, int] = {}
            remote_degrees: dict[str, int] = {}
            for sku in candidates:
                for product in remote:
                    price = product.get("bunjang_remote_price_krw")
                    if (
                        isinstance(price, int)
                        and not isinstance(price, bool)
                        and sku.base_list_price_krw == price
                    ):
                        remote_id = str(product.get("remote_listing_id") or "")
                        edges.append((sku, product))
                        local_degrees[sku.sku_id] = local_degrees.get(sku.sku_id, 0) + 1
                        remote_degrees[remote_id] = remote_degrees.get(remote_id, 0) + 1
            matches.extend(
                (sku, product)
                for sku, product in edges
                if local_degrees[sku.sku_id] == 1
                and remote_degrees[str(product.get("remote_listing_id") or "")] == 1
            )
        return matches

    def _link_bunjang_auto_match(
        self,
        *,
        sku: Sku,
        product: Mapping[str, Any],
        account_id: str,
        listings: ListingRepository,
        skus: SkuRepository,
        allow_existing_pid_match: bool = False,
    ) -> ChannelListing | None:
        remote_id = str(product.get("remote_listing_id") or "").strip()
        title = str(product.get("bunjang_remote_title") or "").strip()
        hidden = product.get("bunjang_hidden")
        price = product.get("bunjang_remote_price_krw")
        if (
            not remote_id
            or not remote_id.isdigit()
            or not title
            or not isinstance(hidden, bool)
            or not isinstance(price, int)
            or isinstance(price, bool)
            or price <= 0
        ):
            return None
        remote_url = f"https://m.bunjang.co.kr/products/{remote_id}"
        target_status = ListingStatus.DELISTED if hidden else ListingStatus.ACTIVE
        now = datetime.now(UTC).isoformat(timespec="milliseconds")
        initial_payload: dict[str, Any] = {
            "bunjang_auto_matched": True,
            "bunjang_hidden": hidden,
            "bunjang_remote_title": title,
            "bunjang_remote_price_krw": price,
            "bunjang_metrics_synced_at": now,
        }
        with self.db.write_transaction():
            current_sku = skus.get_sku(sku.sku_id)
            matches_remote_pid = current_sku is not None and (
                str(current_sku.attributes.get("bunjang_pid") or "").strip()
                == remote_id
                or current_sku.sku_code.strip() == remote_id
            )
            if (
                current_sku is None
                or current_sku.state
                not in {
                    SkuState.PHOTOGRAPHED,
                    SkuState.ANALYZED,
                    SkuState.LISTED,
                    SkuState.ROTATING,
                }
                or (
                    not matches_remote_pid
                    if allow_existing_pid_match
                    else bool(
                        str(current_sku.attributes.get("bunjang_pid") or "").strip()
                    )
                )
            ):
                return None
            if (
                listings.find_by_remote_listing(
                    channel_code=ChannelCode.BUNJANG,
                    account_id=account_id,
                    remote_listing_id=remote_id,
                )
                is not None
            ):
                return None
            existing = [
                listing
                for listing in listings.list_for_sku(sku.sku_id)
                if listing.channel_code == ChannelCode.BUNJANG
                and listing.account_id == account_id
                and not listing.remote_listing_id
            ]
            if len(existing) > 1:
                return None
            if existing:
                current_listing = existing[0]
                if current_listing.listing_status not in {
                    ListingStatus.DRAFT,
                    ListingStatus.ACTIVE,
                    ListingStatus.DELISTED,
                }:
                    return None
                listing = listings.transition_listing(
                    current_listing.listing_id,
                    target_status,
                    expected_from=current_listing.listing_status,
                    remote_listing_id=remote_id,
                    remote_url=remote_url,
                    error_detail="",
                    now=now,
                )
                listing = listings.update_listing(
                    listing.listing_id,
                    listed_price_krw=price,
                    channel_payload={**listing.channel_payload, **initial_payload},
                    last_synced_at=now,
                    now=now,
                )
            else:
                listing = listings.create_listing(
                    sku_id=sku.sku_id,
                    channel_code=ChannelCode.BUNJANG,
                    account_id=account_id,
                    remote_listing_id=remote_id,
                    remote_url=remote_url,
                    listed_price_krw=price,
                    listing_status=target_status,
                    channel_payload=initial_payload,
                    last_synced_at=now,
                    published_at=str(product.get("bunjang_registered_at") or now),
                )
            attributes = dict(current_sku.attributes)
            attributes.update(
                {
                    "bunjang_pid": remote_id,
                    "bunjang_hidden": hidden,
                    "bunjang_remote_title": title,
                    "bunjang_remote_price_krw": price,
                    "bunjang_metrics_synced_at": now,
                }
            )
            skus.update_sku(
                current_sku.sku_id,
                expected_lock_version=current_sku.lock_version,
                attributes=attributes,
            )
            current_state = current_sku.state
            if current_state == SkuState.PHOTOGRAPHED:
                self.unit_of_work.transition_sku_state(
                    current_sku.sku_id,
                    SkuState.ANALYZED,
                    event_type="BUNJANG_AUTO_PID_MATCH_ANALYZED",
                    actor="bunjang_live_sync",
                    payload={"remote_listing_id": remote_id},
                )
                current_state = SkuState.ANALYZED
            if current_state == SkuState.ANALYZED:
                self.unit_of_work.transition_sku_state(
                    current_sku.sku_id,
                    SkuState.LISTED,
                    event_type="BUNJANG_AUTO_PID_MATCH_LISTED",
                    actor="bunjang_live_sync",
                    payload={
                        "listing_id": listing.listing_id,
                        "remote_listing_id": remote_id,
                    },
                )
        return listing

    def sync_bunjang_live_listings(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Refresh Bunjang remote references/status without replacing local edits."""
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        adapters = [
            adapter
            for adapter in self.channel_registry.list_by_channel(ChannelCode.BUNJANG)
            if isinstance(adapter, BunjangAdapter)
        ]
        if not adapters:
            raise RuntimeError("번개장터 실시간 목록 어댑터가 연결되지 않았습니다.")

        bunjang_listings = listings.list_sync_targets(
            channel_code=ChannelCode.BUNJANG,
            statuses=frozenset(ListingStatus),
        )
        linked_sku_ids = {
            listing.sku_id for listing in bunjang_listings if listing.remote_listing_id
        }
        eligible_skus = [
            sku
            for state in (
                SkuState.PHOTOGRAPHED,
                SkuState.ANALYZED,
                SkuState.LISTED,
                SkuState.ROTATING,
            )
            for sku in skus.list_by_state(state)
        ]
        local_match_skus = [
            sku
            for sku in eligible_skus
            if not str(sku.attributes.get("bunjang_pid") or "").strip()
            and sku.sku_id not in linked_sku_ids
        ]
        account_ids = {listing.account_id for listing in bunjang_listings}
        initial_default_only = not account_ids
        adapters = [
            adapter
            for adapter in adapters
            if (
                adapter.account_id == "default"
                if initial_default_only
                else adapter.account_id in account_ids
            )
        ]

        matched_count = 0
        visible_count = 0
        hidden_count = 0
        unregistered_count = 0
        auto_linked_count = 0
        unconfirmed_count = 0
        scanned_pages = 0
        scanned_rows = 0
        synced_sku_ids: set[str] = set()
        failures: list[dict[str, str]] = []
        for adapter_index, adapter in enumerate(adapters, start=1):
            account_listings = listings.list_sync_targets(
                channel_code=ChannelCode.BUNJANG,
                account_id=adapter.account_id,
                statuses=frozenset(ListingStatus),
            )
            if not account_listings and not initial_default_only:
                continue
            try:
                live = adapter.sync_proshop_listings()
            except Exception as exc:
                failures.append(
                    {
                        "account_id": adapter.account_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                if progress_callback is not None:
                    progress_callback(adapter_index, len(adapters), adapter.account_id)
                continue
            products = live.get("listings", ())
            scanned_pages += int(live.get("scanned_pages", 0))
            scanned_rows += int(live.get("scanned_rows", 0))
            if not isinstance(products, (list, tuple)):
                raise RuntimeError("번개장터 목록 스캔 결과 형식이 올바르지 않습니다.")

            by_pid = {
                item.remote_listing_id: item for item in account_listings if item.remote_listing_id
            }
            unmatched_products = [
                raw_product
                for raw_product in products
                if isinstance(raw_product, Mapping)
                and str(raw_product.get("remote_listing_id") or "").strip()
                and str(raw_product.get("remote_listing_id") or "").strip() not in by_pid
            ]
            exact_pid_matches: list[tuple[Sku, Mapping[str, Any]]] = []
            exact_match_sku_ids: set[str] = set()
            for raw_product in unmatched_products:
                remote_id = str(raw_product.get("remote_listing_id") or "").strip()
                candidates = [
                    sku
                    for sku in eligible_skus
                    if str(sku.attributes.get("bunjang_pid") or "").strip()
                    == remote_id
                    or sku.sku_code.strip() == remote_id
                ]
                exact_match_sku_ids.update(sku.sku_id for sku in candidates)
                # Do not guess when stale PID metadata makes the match ambiguous.
                if len(candidates) == 1:
                    exact_pid_matches.append((candidates[0], raw_product))
            for sku, raw_product in exact_pid_matches:
                remote_id = str(raw_product.get("remote_listing_id") or "").strip()
                try:
                    auto_listing = self._link_bunjang_auto_match(
                        sku=sku,
                        product=raw_product,
                        account_id=adapter.account_id,
                        listings=listings,
                        skus=skus,
                        allow_existing_pid_match=True,
                    )
                except Exception as exc:
                    failures.append(
                        {
                            "account_id": adapter.account_id,
                            "error": (
                                f"정확 PID 재연결 실패 ({sku.sku_code}/{remote_id}): "
                                f"{type(exc).__name__}: {exc}"
                            ),
                        }
                    )
                    continue
                if auto_listing is not None:
                    by_pid[remote_id] = auto_listing
                    linked_sku_ids.add(sku.sku_id)
                    auto_linked_count += 1
            current_candidates = [
                sku
                for sku in local_match_skus
                if sku.sku_id not in linked_sku_ids
                and sku.sku_id not in exact_match_sku_ids
                and not str(sku.attributes.get("bunjang_pid") or "").strip()
                and not any(
                    listing.remote_listing_id
                    for listing in listings.list_for_sku(sku.sku_id)
                    if listing.channel_code == ChannelCode.BUNJANG
                )
            ]
            for sku, raw_product in self._match_bunjang_unlinked_products(
                current_candidates, unmatched_products
            ):
                remote_id = str(raw_product.get("remote_listing_id") or "").strip()
                try:
                    auto_listing = self._link_bunjang_auto_match(
                        sku=sku,
                        product=raw_product,
                        account_id=adapter.account_id,
                        listings=listings,
                        skus=skus,
                    )
                except Exception as exc:
                    failures.append(
                        {
                            "account_id": adapter.account_id,
                            "error": (
                                f"자동 PID 연결 실패 ({sku.sku_code}/{remote_id}): "
                                f"{type(exc).__name__}: {exc}"
                            ),
                        }
                    )
                    continue
                if auto_listing is not None:
                    by_pid[remote_id] = auto_listing
                    linked_sku_ids.add(sku.sku_id)
                    auto_linked_count += 1
            remote_pids: set[str] = set()
            for raw_product in products:
                if not isinstance(raw_product, Mapping):
                    continue
                remote_id = str(raw_product.get("remote_listing_id") or "").strip()
                if not remote_id:
                    continue
                remote_pids.add(remote_id)
                listing = by_pid.get(remote_id)
                if listing is None:
                    unregistered_count += 1
                    continue
                hidden = raw_product.get("bunjang_hidden")
                if not isinstance(hidden, bool):
                    continue
                matched_count += 1
                hidden_count += int(hidden)
                visible_count += int(not hidden)
                synced_sku_ids.add(listing.sku_id)

                synced_at = datetime.now(UTC).isoformat(timespec="milliseconds")
                payload = dict(listing.channel_payload)
                payload.update(
                    {
                        "bunjang_hidden": hidden,
                        "bunjang_metrics_synced_at": synced_at,
                    }
                )
                remote_title = raw_product.get("bunjang_remote_title")
                if isinstance(remote_title, str) and remote_title.strip():
                    payload["bunjang_remote_title"] = remote_title.strip()
                remote_price = raw_product.get("bunjang_remote_price_krw")
                if isinstance(remote_price, int) and not isinstance(remote_price, bool):
                    payload["bunjang_remote_price_krw"] = remote_price
                views = raw_product.get("bunjang_views")
                if isinstance(views, int) and not isinstance(views, bool):
                    payload["bunjang_views"] = views
                likes = raw_product.get("bunjang_likes")
                payload["bunjang_likes"] = (
                    likes
                    if isinstance(likes, int) and not isinstance(likes, bool) and likes >= 0
                    else None
                )
                registered = raw_product.get("bunjang_registered_at")
                if isinstance(registered, str) and registered:
                    payload["bunjang_registered_at"] = registered
                modified = raw_product.get("bunjang_modified_at")
                if isinstance(modified, str) and modified:
                    payload["bunjang_modified_at"] = modified

                with self.db.write_transaction():
                    current = listings.get_listing(listing.listing_id)
                    if current is None:
                        continue
                    listings.update_listing(
                        current.listing_id,
                        channel_payload=payload,
                        last_synced_at=synced_at,
                    )
                    target_status = ListingStatus.DELISTED if hidden else ListingStatus.ACTIVE
                    if (
                        current.listing_status
                        in {
                            ListingStatus.ACTIVE,
                            ListingStatus.DELISTED,
                            ListingStatus.RECONCILE_REQUIRED,
                        }
                        and current.listing_status != target_status
                    ):
                        listings.transition_listing(
                            current.listing_id,
                            target_status,
                            expected_from=current.listing_status,
                            error_detail="",
                            now=synced_at,
                        )
                    synced_sku = skus.get_sku(current.sku_id)
                    if synced_sku is not None:
                        attributes = dict(synced_sku.attributes)
                        attributes.update(
                            {
                                "bunjang_hidden": hidden,
                                "bunjang_metrics_synced_at": synced_at,
                            }
                        )
                        if isinstance(remote_title, str) and remote_title.strip():
                            attributes["bunjang_remote_title"] = remote_title.strip()
                        if isinstance(views, int) and not isinstance(views, bool):
                            attributes["bunjang_views"] = views
                        attributes["bunjang_likes"] = payload["bunjang_likes"]
                        if isinstance(registered, str) and registered:
                            attributes["bunjang_registered_at"] = registered
                        if isinstance(modified, str) and modified:
                            attributes["bunjang_modified_at"] = modified
                        if isinstance(remote_price, int) and not isinstance(remote_price, bool):
                            attributes["bunjang_remote_price_krw"] = remote_price
                        # Local title/price/description/tags are deliberately not
                        # replaced, regardless of the dirty marker.
                        skus.update_sku(
                            synced_sku.sku_id,
                            expected_lock_version=synced_sku.lock_version,
                            attributes=attributes,
                        )

            unconfirmed_count += sum(
                1
                for remote_id, listing in by_pid.items()
                if remote_id not in remote_pids
                and listing.listing_status in {ListingStatus.ACTIVE, ListingStatus.DELISTED}
            )
            if progress_callback is not None:
                progress_callback(
                    adapter_index,
                    len(adapters),
                    f"{adapter.account_id} · {len(products):,}건",
                )

        result: dict[str, Any] = {
            "matched_count": matched_count,
            "visible_count": visible_count,
            "hidden_count": hidden_count,
            "unregistered_count": unregistered_count,
            "auto_linked_count": auto_linked_count,
            "unconfirmed_count": unconfirmed_count,
            "scanned_pages": scanned_pages,
            "scanned_rows": scanned_rows,
            "synced_sku_ids": sorted(synced_sku_ids),
        }
        if failures:
            result["failed_count"] = len(failures)
            result["failed"] = failures
        return result

    def preview_bunjang_markdowns(self) -> list[dict[str, Any]]:
        """Preview D+3/D+6 markdowns for currently active Bunjang listings."""
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        rotations = BandRotationRepository(self.db)
        now = kst_now().astimezone(KST)
        preview: list[dict[str, Any]] = []
        for listing in listings.list_sync_targets(
            channel_code=ChannelCode.BUNJANG,
            statuses=frozenset({ListingStatus.ACTIVE}),
        ):
            sku = skus.get_sku(listing.sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            if sku.attributes.get("defer_markdown_until_season") is True:
                garment_season = str(
                    sku.attributes.get("garment_season") or "ALL_SEASON"
                )
                if season_status_for_month(garment_season, now.month) == "OFF_SEASON":
                    continue
            remote_modified = listing.channel_payload.get("bunjang_modified_at")
            if isinstance(remote_modified, str) and remote_modified[:10] == now.date().isoformat():
                continue
            rotation = rotations.get_rotation(sku.sku_id)
            remote_registered = listing.channel_payload.get("bunjang_registered_at")
            registered_date: date | None = None
            if isinstance(remote_registered, str) and remote_registered.strip():
                try:
                    registered_date = date.fromisoformat(remote_registered[:10])
                except ValueError:
                    registered_date = None
            if registered_date is not None:
                anchor_date = registered_date
            else:
                anchor = sku.first_listed_at or (
                    rotation.first_posted_at if rotation is not None else None
                )
                if not anchor:
                    continue
                try:
                    anchor_dt = datetime.fromisoformat(anchor)
                except ValueError:
                    continue
                if anchor_dt.tzinfo is None:
                    anchor_dt = anchor_dt.replace(tzinfo=KST)
                anchor_date = anchor_dt.astimezone(KST).date()
            age_days = (now.date() - anchor_date).days
            applicable = [rule for rule in DEFAULT_MARKDOWN_RULES if age_days >= rule.after_days]
            if not applicable:
                continue
            rule = applicable[-1]
            stored_base = sku.attributes.get("bunjang_markdown_base_price_krw")
            base_price = (
                stored_base
                if isinstance(stored_base, int) and not isinstance(stored_base, bool)
                else sku.base_list_price_krw
            )
            target_price = rule.price_after_markdown(
                base_price,
                cost_floor_krw=sku.sourcing_cost_krw,
                minimum_price_krw=max(
                    DEFAULT_MIN_MARKDOWN_PRICE_KRW,
                    sku.sourcing_cost_krw,
                    rule.minimum_price_krw or 0,
                ),
            )
            if target_price >= listing.listed_price_krw:
                continue
            preview.append(
                {
                    "sku_id": sku.sku_id,
                    "sku_code": sku.sku_code,
                    "listing_id": listing.listing_id,
                    "account_id": listing.account_id,
                    "remote_listing_id": listing.remote_listing_id,
                    "title": sku.title,
                    "current_price_krw": listing.listed_price_krw,
                    "target_price_krw": target_price,
                    "age_days": age_days,
                    "markdown_after_days": rule.after_days,
                    "markdown_amount_krw": rule.markdown_amount_krw,
                }
            )
        return preview

    def apply_bunjang_markdowns(
        self,
        sku_ids: list[str] | None = None,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Apply only selected preview candidates using verified Bunjang updates."""
        requested = None if sku_ids is None else set(sku_ids)
        candidates = self.preview_bunjang_markdowns()
        if requested is not None:
            candidates = [item for item in candidates if str(item["sku_id"]) in requested]
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        updated: list[str] = []
        failed: list[dict[str, str]] = []
        skipped: list[str] = []
        for candidate_index, candidate in enumerate(candidates, start=1):
            if progress_callback is not None:
                progress_callback(
                    candidate_index,
                    len(candidates),
                    str(candidate.get("title") or candidate.get("sku_id") or "가격인하"),
                )
            listing = listings.get_listing(str(candidate["listing_id"]))
            if listing is None or listing.listing_status != ListingStatus.ACTIVE:
                skipped.append(str(candidate["sku_id"]))
                continue
            sku = skus.get_sku(listing.sku_id)
            if sku is None:
                failed.append(
                    {"sku_id": listing.sku_id, "error": "원장에서 SKU를 찾을 수 없습니다."}
                )
                continue
            adapter = self.channel_registry.find(ChannelCode.BUNJANG, listing.account_id)
            if not isinstance(adapter, BunjangAdapter):
                failed.append(
                    {
                        "sku_id": listing.sku_id,
                        "error": "번개장터 어댑터를 찾을 수 없습니다.",
                    }
                )
                continue
            minimum_price = max(DEFAULT_MIN_MARKDOWN_PRICE_KRW, sku.sourcing_cost_krw)
            new_price = max(int(candidate["target_price_krw"]), minimum_price)
            if new_price >= listing.listed_price_krw:
                skipped.append(listing.sku_id)
                continue
            try:
                outcome = adapter.update_price(listing, new_price)
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                try:
                    listings.transition_listing(
                        listing.listing_id,
                        ListingStatus.RECONCILE_REQUIRED,
                        expected_from=ListingStatus.ACTIVE,
                        error_detail=detail,
                    )
                except Exception as ledger_exc:
                    detail += f" · 원장 재조정 상태 기록 실패: {ledger_exc}"
                failed.append({"sku_id": listing.sku_id, "error": detail})
                continue
            if not (
                outcome.succeeded
                and outcome.verified
                and outcome.updated_price_krw == new_price
            ):
                detail = outcome.error_detail or outcome.detail or "가격 변경 확인 실패"
                listings.transition_listing(
                    listing.listing_id,
                    ListingStatus.RECONCILE_REQUIRED,
                    expected_from=ListingStatus.ACTIVE,
                    error_detail=detail,
                )
                failed.append({"sku_id": listing.sku_id, "error": detail})
                continue

            attributes = dict(sku.attributes)
            attributes.setdefault("bunjang_markdown_base_price_krw", sku.base_list_price_krw)
            channel_payload = dict(listing.channel_payload)
            channel_payload["bunjang_remote_price_krw"] = new_price
            try:
                with self.db.write_transaction():
                    listings.update_listing(
                        listing.listing_id,
                        listed_price_krw=new_price,
                        last_synced_at=outcome.mutated_at,
                        channel_payload=channel_payload,
                    )
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        base_list_price_krw=new_price,
                        attributes=attributes,
                    )
            except Exception as exc:
                detail = f"원격 가격은 변경되었지만 원장 저장에 실패했습니다: {exc}"
                try:
                    listings.transition_listing(
                        listing.listing_id,
                        ListingStatus.RECONCILE_REQUIRED,
                        expected_from=ListingStatus.ACTIVE,
                        error_detail=detail,
                    )
                except Exception as ledger_exc:
                    detail += f" · 재조정 상태 기록 실패: {ledger_exc}"
                failed.append({"sku_id": sku.sku_id, "error": detail})
                continue
            updated.append(sku.sku_id)
        return {
            "applied_count": len(updated),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "applied_sku_ids": updated,
            "failed": failed,
            "skipped_sku_ids": skipped,
        }

    def hide_bunjang_skus(self, sku_ids: list[str]) -> dict[str, Any]:
        """Hide selected active Bunjang listings; never alter sale status."""
        result = self.set_bunjang_hidden_batch(sku_ids, hidden=True)
        return {
            "hidden_count": result["changed_count"],
            "failed_count": result["failed_count"],
            "skipped_count": result["skipped_count"],
            "hidden_sku_ids": result["changed_sku_ids"],
            "failed": result["failed"],
            "skipped_sku_ids": result["skipped_sku_ids"],
        }

    def adjust_bunjang_prices(
        self,
        sku_ids: list[str],
        *,
        amount_krw: int | None = None,
        percent: float | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Apply a validated local batch price change and mark it for sync."""
        if (amount_krw is None) == (percent is None):
            raise ValueError("금액 또는 비율 조정 중 하나만 지정해야 합니다.")
        if amount_krw is not None and (
            isinstance(amount_krw, bool) or not isinstance(amount_krw, int)
        ):
            raise TypeError("가격 조정 금액은 정수 KRW여야 합니다.")
        if percent is not None and not (-90.0 <= float(percent) <= 500.0):
            raise ValueError("가격 조정 비율은 -90%~500% 범위여야 합니다.")
        selected = list(dict.fromkeys(str(sku_id) for sku_id in sku_ids if str(sku_id)))
        if not selected:
            return {"changed_count": 0, "failed_count": 0, "skipped_count": 0, "failed": []}
        changed: list[str] = []
        skipped: list[str] = []
        failed: list[dict[str, str]] = []
        placeholders = ",".join("?" for _ in selected)
        completed = 0

        def report(sku_id: str) -> None:
            nonlocal completed
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, len(selected), sku_id)

        with self.db.write_transaction() as conn:
            rows = conn.execute(
                f"SELECT sku_id, lock_version, base_list_price_krw, attributes_json "
                f"FROM skus WHERE sku_id IN ({placeholders});",
                selected,
            ).fetchall()
            by_id = {str(row["sku_id"]): row for row in rows}
            for sku_id in selected:
                row = by_id.get(sku_id)
                if row is None:
                    skipped.append(sku_id)
                    report(sku_id)
                    continue
                current_price = int(row["base_list_price_krw"])
                if amount_krw is not None:
                    requested = current_price + amount_krw
                else:
                    if percent is None:
                        raise ValueError("가격 조정 비율이 지정되지 않았습니다.")
                    requested = round(current_price * (1.0 + float(percent) / 100.0))
                target = max(
                    15_000,
                    min(100_000_000, int((requested + 500) // 1_000) * 1_000),
                )
                if target == current_price:
                    skipped.append(sku_id)
                    report(sku_id)
                    continue
                try:
                    raw_attributes = json.loads(str(row["attributes_json"] or "{}"))
                except (TypeError, ValueError):
                    raw_attributes = {}
                attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
                raw_dirty_fields = attributes.get("bunjang_dirty_fields", [])
                dirty_fields = (
                    [str(value) for value in raw_dirty_fields]
                    if isinstance(raw_dirty_fields, list)
                    else []
                )
                attributes["bunjang_sync_dirty"] = True
                attributes["bunjang_dirty_fields"] = list(
                    dict.fromkeys([*dirty_fields, "price"])
                )
                cursor = conn.execute(
                    """
                    UPDATE skus
                    SET base_list_price_krw = ?, band_list_price_krw = ?,
                        attributes_json = ?, lock_version = lock_version + 1, updated_at = ?
                    WHERE sku_id = ? AND lock_version = ?;
                    """,
                    (
                        target,
                        target,
                        json.dumps(attributes, ensure_ascii=False, sort_keys=True),
                        kst_now_iso(),
                        sku_id,
                        int(row["lock_version"]),
                    ),
                )
                if cursor.rowcount != 1:
                    failed.append(
                        {"sku_id": sku_id, "error": "동시 수정으로 가격을 저장하지 못했습니다."}
                    )
                    report(sku_id)
                    continue
                conn.execute(
                    """
                    UPDATE channel_listings SET listed_price_krw = ?, updated_at = ?
                    WHERE sku_id = ? AND channel_code = 'bunjang'
                      AND listing_status NOT IN ('SOLD_HERE', 'DELISTED');
                    """,
                    (target, kst_now_iso(), sku_id),
                )
                changed.append(sku_id)
                report(sku_id)
        return {
            "changed_count": len(changed),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "changed_sku_ids": changed,
            "failed": failed,
            "skipped_sku_ids": skipped,
        }

    def push_bunjang_updates(
        self,
        sku_ids: list[str],
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Batch selected remote edits by Proshop page and commit each saved page."""
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        selected = list(dict.fromkeys(sku_ids))
        applied: list[str] = []
        failed: list[dict[str, str]] = []
        skipped: list[str] = []
        batches: list[tuple[BunjangAdapter, list[BunjangEditItem]]] = []
        outcomes: dict[str, MutationOutcome | str] = {}
        completed_ids: set[str] = set()
        completed = 0

        def report_done(sku_id: str) -> None:
            nonlocal completed
            if sku_id in completed_ids:
                return
            completed_ids.add(sku_id)
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, len(selected), sku_id)

        def fail(sku_id: str, detail: str) -> None:
            outcomes[sku_id] = detail
            failed.append({"sku_id": sku_id, "error": detail})

        for sku_id in selected:
            sku = skus.get_sku(sku_id)
            sku_listings = [
                listing
                for listing in listings.list_for_sku(sku_id)
                if listing.channel_code == ChannelCode.BUNJANG
                and listing.remote_listing_id
            ]
            if sku is None or not sku_listings:
                skipped.append(sku_id)
                report_done(sku_id)
                continue
            sku, _remote_title = self._resolve_bunjang_remote_title(sku, skus)
            listing = sku_listings[0]
            adapter = self.channel_registry.find(ChannelCode.BUNJANG, listing.account_id)
            if not isinstance(adapter, BunjangAdapter):
                fail(sku_id, "번개장터 어댑터를 찾을 수 없습니다.")
                report_done(sku_id)
                continue

            dirty_fields_raw = sku.attributes.get("bunjang_dirty_fields", [])
            dirty_fields = (
                [str(field) for field in dirty_fields_raw]
                if isinstance(dirty_fields_raw, list)
                else []
            )
            media_paths: list[Path] = []
            if "images" in dirty_fields:
                source_media = [
                    item
                    for item in skus.list_media(sku_id)
                    if item.media_role != MediaRole.STUDIO_VTON
                ]
                media_paths = [
                    Path(item.studio_path or item.original_path)
                    for item in effective_media(source_media)
                ]
            item = BunjangEditItem(
                listing=listing,
                sku=sku,
                media_paths=tuple(media_paths),
                update_images="images" in dirty_fields,
            )
            batch = next(
                (items for current_adapter, items in batches if current_adapter is adapter),
                None,
            )
            if batch is None:
                batch = []
                batches.append((adapter, batch))
            batch.append(item)

        for adapter, batch_items in batches:
            def commit_saved_page(
                page_items: Sequence[BunjangEditItem],
                page_outcomes: Mapping[str, MutationOutcome],
            ) -> Mapping[str, MutationOutcome] | None:
                successful = [
                    (item, page_outcomes.get(item.sku.sku_id))
                    for item in page_items
                    if page_outcomes.get(item.sku.sku_id) is not None
                    and page_outcomes[item.sku.sku_id].succeeded
                    and page_outcomes[item.sku.sku_id].verified
                ]
                commit_error: str | None = None
                if successful:
                    try:
                        with self.db.write_transaction():
                            for item, outcome in successful:
                                if outcome is None:
                                    raise RuntimeError(
                                        f"페이지 결과에 SKU {item.sku.sku_id}의 "
                                        "저장 확인이 없습니다."
                                    )
                                attributes = dict(item.sku.attributes)
                                attributes["bunjang_sync_dirty"] = False
                                attributes["bunjang_dirty_fields"] = []
                                attributes["bunjang_remote_title"] = item.sku.title
                                channel_payload = dict(item.listing.channel_payload)
                                if outcome.mutated_at:
                                    attributes["bunjang_modified_at"] = outcome.mutated_at
                                    channel_payload["bunjang_modified_at"] = outcome.mutated_at
                                actual_hidden = outcome.metadata.get("actual_hidden")
                                if isinstance(actual_hidden, bool):
                                    attributes["bunjang_hidden"] = actual_hidden
                                skus.update_sku(
                                    item.sku.sku_id,
                                    expected_lock_version=item.sku.lock_version,
                                    attributes=attributes,
                                )
                                listings.update_listing(
                                    item.listing.listing_id,
                                    listed_price_krw=item.sku.base_list_price_krw,
                                    last_synced_at=outcome.mutated_at,
                                    channel_payload=channel_payload,
                                )
                    except Exception as exc:
                        commit_error = f"원장 페이지 동기화 상태 커밋 실패: {exc}"
                for item in page_items:
                    report_done(item.sku.sku_id)
                if commit_error is not None:
                    return {
                        item.sku.sku_id: MutationOutcome.quarantine_reconcile(
                            remote_listing_id=item.listing.remote_listing_id,
                            error_detail=commit_error,
                            metadata={"remote_page_save_succeeded": True},
                        )
                        for item, _outcome in successful
                    }
                return None

            try:
                outcomes.update(
                    adapter.update_listings_in_proshop_edit_mode(
                        batch_items,
                        page_saved_callback=commit_saved_page,
                    )
                )
            except Exception as exc:
                for item in batch_items:
                    if item.sku.sku_id not in outcomes:
                        outcomes[item.sku.sku_id] = str(exc)
                    report_done(item.sku.sku_id)

        for sku_id in selected:
            if sku_id not in completed_ids:
                report_done(sku_id)
            outcome = outcomes.get(sku_id)
            if outcome is None:
                continue
            if getattr(outcome, "succeeded", False) and getattr(outcome, "verified", False):
                applied.append(sku_id)
                continue
            if isinstance(outcome, str):
                reason = outcome
            else:
                reason = (
                    getattr(outcome, "error_detail", "")
                    or getattr(outcome, "detail", "")
                    or "전체 수정 검증 실패"
                )
            if not any(entry["sku_id"] == sku_id for entry in failed):
                failed.append({"sku_id": sku_id, "error": reason})
        return {
            "applied_count": len(applied),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "applied_sku_ids": applied,
            "failed": failed,
            "skipped_sku_ids": skipped,
        }

    def push_all_dirty_bunjang_updates(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Find dirty Bunjang SKUs with one query and use the verified edit flow."""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT s.sku_id
                FROM skus AS s
                WHERE json_extract(s.attributes_json, '$.bunjang_sync_dirty') = 1
                  AND EXISTS (
                      SELECT 1 FROM channel_listings AS l
                      WHERE l.sku_id = s.sku_id AND l.channel_code = 'bunjang'
                        AND l.remote_listing_id IS NOT NULL AND l.remote_listing_id != ''
                  )
                ORDER BY s.sku_code;
                """
            ).fetchall()
        sku_ids = [str(row["sku_id"]) for row in rows]
        return self.push_bunjang_updates(sku_ids, progress_callback=progress_callback)

    def diagnose_bunjang_optimizations(
        self,
        *,
        ignore_recent_modified: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[OptimizationProposal]:
        """Run deterministic zero-AI-cost diagnostics for active Proshop listings."""
        return OptimizationAdvisor(self.db).diagnose(
            ignore_recent_modified=ignore_recent_modified,
            progress_callback=progress_callback,
        )

    def list_optimization_proposals(
        self, status: ProposalStatus | str | None = None
    ) -> list[OptimizationProposal]:
        return OptimizationProposalRepository(self.db).list_proposals(status)

    def optimization_pending_count(self) -> int:
        return OptimizationProposalRepository(self.db).pending_count()

    def approve_optimization_proposal(
        self,
        proposal_id: str,
        edited_payload: Mapping[str, Any] | None = None,
        *,
        apply_immediately: bool = False,
    ) -> dict[str, Any]:
        """Persist approved edits, mark the SKU dirty, and optionally push immediately."""
        proposals = OptimizationProposalRepository(self.db)
        proposal = proposals.get_proposal(proposal_id)
        if proposal is None or proposal.status != "PENDING":
            raise ValueError(f"Pending optimization proposal not found: {proposal_id}")
        skus = SkuRepository(self.db)
        sku = skus.get_sku(proposal.sku_id)
        if sku is None:
            raise ValueError(f"Optimization proposal SKU not found: {proposal.sku_id}")

        values: dict[str, object] = dict(proposal.proposed_payload)
        if edited_payload is not None:
            for key in ("title", "description", "hashtags", "base_list_price_krw"):
                if key in edited_payload:
                    values[key] = edited_payload[key]
        fields: dict[str, object] = {}
        changed: list[str] = []
        title = values.get("title", sku.title)
        if isinstance(title, str) and title.strip():
            safe_title = remove_title_color_words(title.strip(), sku.brand)
            if safe_title and safe_title != sku.title:
                fields["title"] = safe_title
                changed.append("title")
        description = values.get("description", sku.description)
        if isinstance(description, str) and description != sku.description:
            fields["description"] = description[:2_000]
            changed.append("description")
        raw_tags = values.get("hashtags", sku.attributes.get("hashtags", []))
        if isinstance(raw_tags, str):
            hashtags = [tag.strip().removeprefix("#") for tag in raw_tags.split(",") if tag.strip()]
        elif isinstance(raw_tags, (list, tuple)):
            hashtags = [str(tag).strip().removeprefix("#") for tag in raw_tags if str(tag).strip()]
        else:
            current_tags = sku.attributes.get("hashtags", [])
            hashtags = (
                [str(tag) for tag in current_tags]
                if isinstance(current_tags, (list, tuple))
                else []
            )
        if sku.attributes.get("hashtags", []) != hashtags:
            changed.append("tags")
        target_price = values.get("base_list_price_krw", sku.base_list_price_krw)
        if isinstance(target_price, bool) or not isinstance(target_price, int):
            raise ValueError("제안 가격은 정수 KRW여야 합니다.")
        if target_price != sku.base_list_price_krw and target_price < 15_000:
            raise ValueError("번개 가격 제안은 15,000원 미만으로 승인할 수 없습니다.")
        if target_price != sku.base_list_price_krw:
            target_price = ((target_price + 500) // 1_000) * 1_000
            target_price = max(15_000, target_price)
        if target_price != sku.base_list_price_krw:
            fields["base_list_price_krw"] = target_price
            fields["band_list_price_krw"] = target_price
            changed.append("price")

        attributes = dict(sku.attributes)
        attributes["hashtags"] = hashtags
        attributes["bunjang_sync_dirty"] = True
        dirty_fields_raw = attributes.get("bunjang_dirty_fields", [])
        dirty_fields = (
            [str(field) for field in dirty_fields_raw]
            if isinstance(dirty_fields_raw, list)
            else []
        )
        attributes["bunjang_dirty_fields"] = list(
            dict.fromkeys([*dirty_fields, *changed])
        )
        fields["attributes"] = attributes

        with self.db.write_transaction():
            skus.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                **fields,
            )
            approved = proposals.approve_proposal(proposal_id, values)

        result: dict[str, Any] = {
            "proposal": approved,
            "applied": False,
        }
        if apply_immediately:
            applied = self.apply_approved_optimization_proposals([proposal_id])
            result["apply_result"] = applied
            result["applied"] = proposal_id in applied["applied_proposal_ids"]
        return result

    def reject_optimization_proposal(
        self, proposal_id: str, reason: str = ""
    ) -> OptimizationProposal:
        return OptimizationProposalRepository(self.db).reject_proposal(
            proposal_id, reason
        )

    def apply_approved_optimization_proposals(
        self, proposal_ids: list[str] | None = None
    ) -> dict[str, Any]:
        """Use the verified Proshop edit-mode pipeline for approved SKU changes."""
        proposals_repo = OptimizationProposalRepository(self.db)
        approved = proposals_repo.list_proposals("APPROVED")
        requested = None if proposal_ids is None else set(proposal_ids)
        candidates = [
            proposal
            for proposal in approved
            if requested is None or proposal.proposal_id in requested
        ]
        sku_ids = list(dict.fromkeys(proposal.sku_id for proposal in candidates))
        if not sku_ids:
            return {
                "applied_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "applied_sku_ids": [],
                "applied_proposal_ids": [],
                "failed": [],
                "skipped_sku_ids": [],
            }
        result = self.push_bunjang_updates(sku_ids)
        applied_skus = set(str(sku_id) for sku_id in result["applied_sku_ids"])
        applied_proposal_ids: list[str] = []
        for proposal in candidates:
            if proposal.sku_id in applied_skus:
                proposals_repo.mark_applied(proposal.proposal_id)
                applied_proposal_ids.append(proposal.proposal_id)
        return {**result, "applied_proposal_ids": applied_proposal_ids}

    @staticmethod
    def _resolve_bunjang_remote_title(
        sku: Sku, repository: SkuRepository
    ) -> tuple[Sku, str]:
        """Resolve a safe Proshop title-search term and persist recovered metadata."""
        current = sku.attributes.get("bunjang_remote_title")
        if isinstance(current, str) and current.strip():
            return sku, current.strip()

        metadata_title: str | None = None
        checked_metadata: set[Path] = set()
        for media in repository.list_media(sku.sku_id):
            for raw_path in (media.original_path, media.studio_path):
                if not raw_path:
                    continue
                metadata_path = Path(raw_path).parent / "metadata.json"
                if metadata_path in checked_metadata:
                    continue
                checked_metadata.add(metadata_path)
                if not metadata_path.is_file():
                    continue
                try:
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    continue
                if not isinstance(metadata, dict):
                    continue
                raw_title = metadata.get("title")
                if isinstance(raw_title, str) and raw_title.strip():
                    metadata_title = raw_title.strip()
                    break
            if metadata_title is not None:
                break

        if metadata_title is not None:
            attributes = dict(sku.attributes)
            attributes["bunjang_remote_title"] = metadata_title
            updated = repository.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                attributes=attributes,
            )
            return updated, metadata_title

        fallback_title = sku.brand.strip() or sku.title.strip()
        if fallback_title:
            attributes = dict(sku.attributes)
            attributes["bunjang_remote_title"] = fallback_title
            sku = replace(sku, attributes=attributes)
        return sku, fallback_title

    def set_bunjang_hidden_batch(
        self,
        sku_ids: list[str],
        *,
        hidden: bool,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Hide/unhide selected remote listings in page batches and commit each page."""
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        selected = list(dict.fromkeys(sku_ids))
        changed: list[str] = []
        failed: list[dict[str, str]] = []
        skipped: list[str] = []
        expected_status = ListingStatus.ACTIVE if hidden else ListingStatus.DELISTED
        target_listings = [
            listing
            for sku_id in selected
            for listing in listings.list_for_sku(sku_id)
            if listing.channel_code == ChannelCode.BUNJANG
            and listing.remote_listing_id
            and listing.listing_status == expected_status
        ]
        by_sku: dict[str, list[Any]] = {}
        for listing in target_listings:
            by_sku.setdefault(listing.sku_id, []).append(listing)
        outcomes: dict[str, MutationOutcome] = {}
        adapter_batches: list[tuple[BunjangAdapter, list[Any]]] = []
        for sku_id in selected:
            sku = skus.get_sku(sku_id)
            targets = by_sku.get(sku_id, [])
            if sku is None or not targets:
                skipped.append(sku_id)
                continue
            sku, remote_title = self._resolve_bunjang_remote_title(sku, skus)
            for listing in targets:
                adapter = self.channel_registry.find(ChannelCode.BUNJANG, listing.account_id)
                if not isinstance(adapter, BunjangAdapter):
                    failed.append(
                        {"sku_id": sku_id, "error": "번개장터 어댑터를 찾을 수 없습니다."}
                    )
                    continue
                batch = next(
                    (
                        items
                        for current_adapter, items in adapter_batches
                        if current_adapter is adapter
                    ),
                    None,
                )
                if batch is None:
                    batch = []
                    adapter_batches.append((adapter, batch))
                batch.append(
                    replace(
                        listing,
                        channel_payload={
                            **listing.channel_payload,
                            **(
                                {"bunjang_remote_title": remote_title}
                                if isinstance(remote_title, str) and remote_title.strip()
                                else {}
                            ),
                        },
                    )
                )

        def commit_hidden_page(
            page_listings: Sequence[Any],
            page_outcomes: Mapping[str, MutationOutcome],
        ) -> Mapping[str, MutationOutcome] | None:
            replacements: dict[str, MutationOutcome] = {}
            for listing in page_listings:
                outcome = page_outcomes.get(listing.listing_id)
                if outcome is None:
                    continue
                if outcome.succeeded and outcome.verified:
                    try:
                        with self.db.write_transaction():
                            listings.transition_listing(
                                listing.listing_id,
                                ListingStatus.DELISTED if hidden else ListingStatus.ACTIVE,
                                expected_from=expected_status,
                                error_detail="",
                            )
                            current_sku = skus.get_sku(listing.sku_id)
                            if current_sku is None:
                                raise RuntimeError(f"SKU {listing.sku_id}를 찾을 수 없습니다.")
                            attributes = dict(current_sku.attributes)
                            attributes["bunjang_hidden"] = hidden
                            skus.update_sku(
                                current_sku.sku_id,
                                expected_lock_version=current_sku.lock_version,
                                attributes=attributes,
                            )
                    except Exception as exc:
                        replacements[listing.listing_id] = MutationOutcome.quarantine_reconcile(
                            remote_listing_id=listing.remote_listing_id,
                            error_detail=f"원장 숨김 상태 페이지 커밋 실패: {exc}",
                            metadata={"mutation_attempted": True, "remote_mutation_verified": True},
                        )
                        continue
                elif outcome.metadata.get("mutation_attempted") is True:
                    try:
                        with self.db.write_transaction():
                            listings.transition_listing(
                                listing.listing_id,
                                ListingStatus.RECONCILE_REQUIRED,
                                expected_from=expected_status,
                                error_detail=outcome.error_detail or outcome.detail,
                            )
                    except Exception:
                        pass
            outcomes.update(page_outcomes)
            outcomes.update(replacements)
            return replacements

        for adapter, batch in adapter_batches:
            try:
                outcomes.update(
                    adapter.set_listings_hidden_batch(
                        batch, hidden=hidden, page_callback=commit_hidden_page
                    )
                )
            except Exception as exc:
                for listing in batch:
                    outcomes.setdefault(
                        listing.listing_id,
                        MutationOutcome.quarantine_reconcile(
                            remote_listing_id=listing.remote_listing_id,
                            error_detail=f"번개장터 일괄 숨김 작업 실패: {exc}",
                            metadata={"mutation_attempted": False},
                        ),
                    )

        changed_skus: set[str] = set()
        for listing in target_listings:
            outcome = outcomes.get(listing.listing_id)
            if outcome is None:
                continue
            if outcome.succeeded and outcome.verified:
                changed_skus.add(listing.sku_id)
            else:
                detail = outcome.error_detail or outcome.detail or "숨김 상태 변경 검증 실패"
                failed.append({"sku_id": listing.sku_id, "error": detail})
        changed = [sku_id for sku_id in selected if sku_id in changed_skus]
        if progress_callback is not None:
            for index, sku_id in enumerate(selected, start=1):
                progress_callback(index, len(selected), sku_id)
        return {
            "changed_count": len(changed),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "changed_sku_ids": changed,
            "failed": failed,
            "skipped_sku_ids": skipped,
            "hidden": hidden,
        }

    def delete_bunjang_remote_and_ledger(
        self,
        sku_ids: list[str],
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Delete remote PIDs in page batches and remove only verified ledger rows."""
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        selected = list(dict.fromkeys(sku_ids))
        deleted: list[str] = []
        failed: list[dict[str, str]] = []
        skipped: list[str] = []
        targets_by_sku = {
            sku_id: [
                listing
                for listing in listings.list_for_sku(sku_id)
                if listing.channel_code == ChannelCode.BUNJANG and listing.remote_listing_id
            ]
            for sku_id in selected
        }
        outcomes: dict[str, MutationOutcome] = {}
        adapter_batches: list[tuple[BunjangAdapter, list[Any]]] = []
        for sku_id in selected:
            targets = targets_by_sku[sku_id]
            if not targets:
                skipped.append(sku_id)
                continue
            for listing in targets:
                adapter = self.channel_registry.find(ChannelCode.BUNJANG, listing.account_id)
                if not isinstance(adapter, BunjangAdapter):
                    failed.append(
                        {"sku_id": sku_id, "error": "번개장터 어댑터를 찾을 수 없습니다."}
                    )
                    continue
                batch = next(
                    (
                        items
                        for current_adapter, items in adapter_batches
                        if current_adapter is adapter
                    ),
                    None,
                )
                if batch is None:
                    batch = []
                    adapter_batches.append((adapter, batch))
                sku = skus.get_sku(sku_id)
                if sku is not None:
                    sku, remote_title = self._resolve_bunjang_remote_title(sku, skus)
                else:
                    remote_title = None
                batch.append(
                    replace(
                        listing,
                        channel_payload={
                            **listing.channel_payload,
                            **(
                                {"bunjang_remote_title": remote_title}
                                if isinstance(remote_title, str) and remote_title.strip()
                                else {}
                            ),
                        },
                    )
                )

        def commit_deleted_page(
            page_listings: Sequence[Any],
            page_outcomes: Mapping[str, MutationOutcome],
        ) -> Mapping[str, MutationOutcome] | None:
            replacements: dict[str, MutationOutcome] = {}
            for listing in page_listings:
                outcome = page_outcomes.get(listing.listing_id)
                if outcome is None:
                    continue
                if outcome.succeeded and outcome.verified:
                    try:
                        with self.db.write_transaction():
                            listings.delete_listing(listing.listing_id)
                    except Exception as exc:
                        replacements[listing.listing_id] = MutationOutcome.quarantine_reconcile(
                            remote_listing_id=listing.remote_listing_id,
                            error_detail=f"원장 상품 연결 페이지 정리 실패: {exc}",
                            metadata={"mutation_attempted": True, "remote_mutation_verified": True},
                        )
                elif outcome.metadata.get("mutation_attempted") is True:
                    try:
                        with self.db.write_transaction():
                            listings.transition_listing(
                                listing.listing_id,
                                ListingStatus.RECONCILE_REQUIRED,
                                expected_from=listing.listing_status,
                                error_detail=outcome.error_detail or outcome.detail,
                            )
                    except Exception:
                        pass
            outcomes.update(page_outcomes)
            outcomes.update(replacements)
            return replacements

        for adapter, batch in adapter_batches:
            try:
                outcomes.update(
                    adapter.delete_listings_remote_batch(batch, page_callback=commit_deleted_page)
                )
            except Exception as exc:
                for listing in batch:
                    outcomes.setdefault(
                        listing.listing_id,
                        MutationOutcome.quarantine_reconcile(
                            remote_listing_id=listing.remote_listing_id,
                            error_detail=f"번개장터 일괄 삭제 작업 실패: {exc}",
                            metadata={"mutation_attempted": False},
                        ),
                    )

        deleted_skus: set[str] = set()
        for sku_id in selected:
            for listing in targets_by_sku[sku_id]:
                outcome = outcomes.get(listing.listing_id)
                if outcome is None:
                    continue
                if outcome.succeeded and outcome.verified:
                    deleted_skus.add(sku_id)
                else:
                    failed.append(
                        {
                            "sku_id": sku_id,
                            "error": outcome.error_detail
                            or outcome.detail
                            or "원격 삭제 검증 실패",
                        }
                    )
        deleted = [sku_id for sku_id in selected if sku_id in deleted_skus]
        if progress_callback is not None:
            for index, sku_id in enumerate(selected, start=1):
                progress_callback(index, len(selected), sku_id)
        return {
            "deleted_count": len(deleted),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "deleted_sku_ids": deleted,
            "failed": failed,
            "skipped_sku_ids": skipped,
        }

    def reset_inventory_ledger(self) -> dict[str, int]:
        """Clear inventory, listing, shipping, exception, and checkpoint rows.

        Credential files, browser profiles, external source media, AI cache, and
        weekly API usage records are intentionally outside the reset scope.
        """
        roots = self._managed_media_roots()
        managed_files = tuple(
            path
            for root in roots
            if root.is_dir()
            for path in root.rglob("*")
            if path.is_file()
        )
        deleted: dict[str, int] = {}
        with self.db.write_transaction() as conn:
            # Find current and future Band-rotation ledger tables without touching
            # unrelated tables. The current schema's table is band_rotation_state.
            rotation_tables = [
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name LIKE 'band_rotation%';"
                ).fetchall()
            ]
            table_order = [
                "outbox_jobs",
                *rotation_tables,
                "channel_listings",
                "sku_media",
                "sku_embeddings",
                "sku_events",
                "skus",
                "scheduler_checkpoints",
            ]
            # The immutable-event trigger permits event deletion only for draft and
            # liquidated states. Move rows to an allowed transient state inside this
            # transaction; no intermediate state is ever visible to readers.
            conn.execute("UPDATE skus SET state = 'ANALYZED';")
            for table in dict.fromkeys(table_order):
                quoted_table = '"' + table.replace('"', '""') + '"'
                cursor = conn.execute(f"DELETE FROM {quoted_table};")
                deleted[table] = cursor.rowcount
            self.db.after_commit(
                lambda: safe_delete_managed_files(
                    managed_files, roots, db=self.db
                )
            )
        return deleted

    def run_intake(self, payload: dict[str, Any]) -> object:
        directory = Path(str(payload.get("photo_directory", ""))).expanduser()
        if not directory.is_dir():
            raise ValueError(f"촬영 폴더를 찾을 수 없습니다: {directory}")
        supported = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}

        def images(folder: Path) -> list[Path]:
            return sorted(
                path for path in folder.iterdir()
                if path.is_file() and path.suffix.casefold() in supported
            )

        subfolders = sorted(path for path in directory.iterdir() if path.is_dir())
        groups = [items for folder in subfolders if (items := images(folder))]
        if not groups:
            items = images(directory)
            if items:
                groups = [items]
        if not groups:
            raise ValueError("촬영 폴더에 지원되는 이미지가 없습니다.")
        raw_channels = payload.get("target_channels", ("bunjang", "fruits", "band"))
        if not isinstance(raw_channels, (tuple, list)):
            raise TypeError("target_channels must be a list or tuple")
        channels = tuple(ChannelCode(str(code)) for code in raw_channels)
        result = self.intake_pipeline.ingest_garment_groups(
            groups,
            sourcing_cost_krw=int(payload.get("sourcing_cost_krw", 0)),
            target_channels=channels,
            enable_studio=bool(payload.get("enable_studio", True)),
            enable_vton=bool(payload.get("enable_vton", False)),
        )
        reports = tuple(
            self.outbox_dispatcher.drain(
                max_jobs=1,
                worker_id="intake-pipeline",
                job_types=(OutboxJobType.PUBLISH,),
                job_id=job_id,
            )
            for job_id in result.outbox_job_ids
        )
        return {"intake": result, "dispatch_reports": reports}

    def _local_siglip_enabled(self) -> bool:
        """Return whether the optional local Tier-A SigLIP pipeline is enabled."""
        return bool(getattr(self, "use_local_siglip", False))

    def _market_price_provider(self) -> BunjangPriceProvider | None:
        """Return an injected live-pricing provider, or a bounded default client."""
        injected = getattr(self, "bunjang_price_client", None)
        if isinstance(injected, BunjangPriceProvider):
            return injected
        if _live_market_pricing_disabled():
            return None
        provider = BunjangMarketPriceClient()
        self.bunjang_price_client = provider
        return provider

    def _retail_price_provider(self) -> RetailPriceProvider:
        """Reuse the bounded public retail client across product-analysis batches."""
        injected = getattr(self, "retail_price_provider", None)
        if isinstance(injected, RetailPriceProvider):
            return injected
        provider = PublicWebRetailPriceClient()
        self.retail_price_provider = provider
        return provider

    def _bunjang_market_estimate(
        self,
        *,
        brand: str,
        category: str,
        search_keywords: str | list[str] | None,
        style_code: str,
        features: list[str] | None,
        gender_target: str,
    ) -> BunjangPriceEstimate:
        """Fetch live Bunjang evidence without ever failing catalog analysis."""
        provider = self._market_price_provider()
        if provider is None:
            return BunjangPriceEstimate()
        try:
            return provider.estimate(
                brand=brand,
                category=category,
                search_keywords=search_keywords,
                style_code=style_code,
                features=features,
                gender_target=gender_target,
            )
        except Exception as exc:
            logger.warning("Bunjang market pricing unavailable: %s", exc)
            return BunjangPriceEstimate()

    def _classify_studio_shots(
        self, paths: list[Path]
    ) -> dict[str, str] | None:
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
                    local_results = classifier(paths)
                    return {
                        str(Path(path)): shot_type.value
                        for path, shot_type, _ in local_results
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
                    str(Path(path)): str(shot_type)
                    for path, shot_type in remote_results.items()
                }
            except Exception as exc:
                logger.warning("OpenRouter shot classification unavailable: %s", exc)
        return None

    def _group_studio_photos(
        self,
        paths: list[Path],
        *,
        fallback_shot_types: dict[str, str] | None = None,
    ) -> tuple[list[list[Path]], dict[str, str] | None]:
        shot_types = self._classify_studio_shots(paths) or fallback_shot_types
        return (
            group_images_by_capture_time(paths, shot_types=shot_types)
            if shot_types is not None
            else group_images_by_capture_time(paths),
            shot_types,
        )

    def import_bunjang_recovery_folder(self, root_dir: Path) -> dict[str, object]:
        """Import immediate Bunjang recovery subfolders as PID-linked SKUs."""
        root = Path(root_dir)
        if not root.is_dir():
            raise NotADirectoryError(f"복구 폴더를 찾을 수 없습니다: {root}")

        self._managed_media_roots()
        repository = SkuRepository(self.db)
        imported_ids: list[str] = []
        skipped_existing = 0
        skipped_invalid = 0

        for product_dir in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
            if not product_dir.is_dir():
                continue
            folder_match = _BUNJANG_FOLDER_NAME.fullmatch(product_dir.name)
            folder_pid = folder_match.group(1) if folder_match else None
            folder_title = folder_match.group(2).strip() if folder_match else ""

            metadata: dict[str, object] = {}
            metadata_path = product_dir / "metadata.json"
            if metadata_path.is_file():
                try:
                    loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    loaded = None
                if isinstance(loaded, dict):
                    metadata = loaded

            metadata_pid = metadata.get("pid")
            pid = (
                metadata_pid
                if isinstance(metadata_pid, str) and metadata_pid.isdigit()
                else folder_pid
            )
            if not pid:
                skipped_invalid += 1
                continue

            images = sorted(
                (
                    path
                    for path in product_dir.iterdir()
                    if path.is_file() and path.suffix.casefold() in _BUNJANG_IMAGE_SUFFIXES
                ),
                key=_recovery_image_sort_key,
            )
            if not images:
                skipped_invalid += 1
                continue

            with self.db.read_connection() as conn:
                existing = conn.execute(
                    """
                    SELECT 1 FROM channel_listings
                    WHERE channel_code = ? AND remote_listing_id = ? LIMIT 1;
                    """,
                    (ChannelCode.BUNJANG.value, pid),
                ).fetchone()
            if existing is not None:
                skipped_existing += 1
                continue

            metadata_title = metadata.get("title")
            title = (
                metadata_title.strip()
                if isinstance(metadata_title, str) and metadata_title.strip()
                else folder_title
            )
            raw_price = metadata.get("price")
            if (
                not title
                or isinstance(raw_price, bool)
                or not isinstance(raw_price, int)
                or raw_price < 0
            ):
                skipped_invalid += 1
                continue
            raw_description = metadata.get("description")
            description = raw_description if isinstance(raw_description, str) else ""

            try:
                image_data = tuple(
                    (str(path), _sha256_path(path)) for path in images
                )
            except OSError:
                skipped_invalid += 1
                continue
            try:
                vault_paths = ingest_paths_to_vault_parallel(
                    images, self._media_vault_dir()
                )
            except (OSError, ValueError) as exc:
                logger.warning("Recovery image vault ingest failed for %s: %s", pid, exc)
                skipped_invalid += 1
                continue
            image_data = tuple(
                (str(vault_paths[path]), digest) for path, (_source, digest) in zip(
                    images, image_data, strict=True
                )
            )
            sku_id = repository.import_bunjang_recovery_sku(
                pid=pid,
                title=title,
                price_krw=raw_price,
                description=description,
                images=image_data,
            )
            if sku_id is None:
                skipped_existing += 1
            else:
                imported_ids.append(sku_id)

        return {
            "imported_count": len(imported_ids),
            "skipped_existing": skipped_existing,
            "skipped_invalid": skipped_invalid,
            "sku_ids": tuple(imported_ids),
        }

    def import_studio_folder(self, directory: Path) -> StudioFolderImportResult:
        """Group and register photos as PHOTOGRAPHED SKUs without publishing them."""
        if not directory.is_dir():
            raise ValueError(f"촬영 폴더를 찾을 수 없습니다: {directory}")
        supported = {".jpg", ".jpeg", ".png", ".webp"}
        ignored_markers = ("원본사진", "확인요망", "확인 요망 상품", ".ninety-nine-studio")
        derived_suffixes = ("_studio.jpg", "_studio.png", "_studio_tmp.jpg", "_clean.jpg")

        def image_files(folder: Path, *, recursive: bool = True) -> list[Path]:
            candidates = folder.rglob("*") if recursive else folder.iterdir()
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
                    continue
                sku_code = f"NN-{uid.upper()}"
                vault_paths = ingest_paths_to_vault_parallel(
                    photos, self._media_vault_dir()
                )
                with self.db.write_transaction():
                    sku = self.unit_of_work.register_sku(
                        sku_code=sku_code,
                        content_uid=uid,
                        title=(
                            photos[0].parent.name
                            if photos[0].parent != directory
                            else ""
                        ),
                        actor="studio_folder_import",
                    )
                    for index, source in enumerate(photos):
                        destination = vault_paths[source]
                        digest = _sha256_path(destination)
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

    def analyze_studio_skus(self, sku_ids: tuple[str, ...]) -> tuple[str, ...]:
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
            raw_locked_fields = sku.attributes.get("manual_locked_fields", [])
            locked_field_names = raw_locked_fields if isinstance(raw_locked_fields, list) else []
            locked_fields = {
                str(item)
                for item in locked_field_names
                if str(item) in {"brand", "gender_target", "size", "category"}
            }
            locked_values: dict[str, str] = {
                "brand": sku.brand,
                "gender_target": sku.gender_target.value,
                "size": sku.size,
                "category": sku.category,
            }
            lock_prompt = ""
            if locked_fields:
                lock_labels = {
                    "brand": "브랜드",
                    "gender_target": "성별",
                    "size": "사이즈",
                    "category": "카테고리",
                }
                confirmed = ", ".join(
                    f"{lock_labels[name]}={locked_values[name]}"
                    for name in ("brand", "gender_target", "size", "category")
                    if name in locked_fields
                )
                lock_prompt = (
                    f"[사용자 확정 값 — 절대 변경 금지] {confirmed}. "
                    "이 값들은 사용자가 사진을 직접 검토해 확정했으므로 "
                    "응답에서도 그대로 유지하세요.\n"
                )
            media = repository.list_media(sku_id)
            originals = [item for item in media if item.media_role == MediaRole.ORIGINAL]
            if not originals:
                raise ValueError(f"{sku.sku_code}: 분석할 원본 사진이 없습니다.")
            paths = [Path(item.original_path) for item in originals]
            local_results: tuple[LocalPerceptionResult, ...] = ()
            result_by_path: dict[str, LocalPerceptionResult] = {}
            facts: list[dict[str, object]] = []
            analysis_bucket = BudgetBucket.INTAKE

            if use_local_siglip:
                gpu_fallback = False
                try:
                    local_results = self.gpu_worker.perceive_product(paths)
                except GpuError as exc:
                    gpu_fallback = True
                    logger.warning(
                        "Local GPU perception unavailable for studio SKU %s; "
                        "falling back to OpenRouter INTAKE analysis: %s",
                        sku_id,
                        exc,
                    )
                    local_results = ()
                result_by_path = {
                    str(Path(item.image_path)): item for item in local_results
                }
                primary_result = next(
                    (result for result in local_results if result.shot_type == ShotType.FRONT),
                    None,
                )
                primary_path = (
                    Path(primary_result.image_path)
                    if primary_result is not None
                    else Path(
                        next(
                            (
                                item.original_path
                                for item in originals
                                if item.is_primary
                            ),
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
                for index in select_vision_image_indices(shot_types):
                    item = originals[index]
                    local = result_by_path.get(str(Path(item.original_path)))
                    payloads.append(
                        ImagePayload.from_file(
                            Path(item.original_path),
                            shot_type=(
                                local.shot_type.value
                                if local is not None
                                else item.shot_type.value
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
                    }
                    for result in local_results
                ]
                analysis_bucket = (
                    BudgetBucket.INTAKE if gpu_fallback else BudgetBucket.OPS
                )
            else:
                # The import step already persisted Flash-Lite shot types. Only
                # unclassified rows are retried so a second click never bills
                # the same folder classification twice.
                unclassified = [
                    item for item in originals if item.shot_type == ShotType.UNKNOWN
                ]
                if unclassified:
                    classified = self._classify_studio_shots(
                        [Path(item.original_path) for item in unclassified]
                    )
                    if classified:
                        remote_by_path = {
                            str(Path(path)): str(value)
                            for path, value in classified.items()
                        }
                        refreshed: list[SkuMedia] = []
                        for item in originals:
                            value = remote_by_path.get(str(Path(item.original_path)))
                            if value is None:
                                value = remote_by_path.get(
                                    str(Path(item.original_path).resolve())
                                )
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
                payloads = [
                    ImagePayload.from_file(
                        Path(originals[index].original_path),
                        shot_type=originals[index].shot_type.value,
                    )
                    for index in select_vision_image_indices(shot_types)
                ]
                facts = [{"shot_type": item.shot_type.value} for item in originals]

            response = self.openrouter_client.call_role(
                "writing",
                KOREAN_COPY_REQUIREMENT
                + lock_prompt
                + (
                    " 목택 브랜드를 케어택 제조사/판매원보다 우선하고, "
                    "목택에 실제 인쇄된 영문/한글 브랜드 글자를 "
                    "체크 패턴 등 외관보다 절대 우선하세요. "
                    "목택에 YRS, YR, 13-15Y, 10-12Y, 158-170CM, 140, 150, 160, BOYS, GIRLS, "
                    "YOUTH, JUNIOR, KIDS 등 아동/주니어 표기가 확인되면 XL/L 같은 성인 문자 표기가 "
                    "함께 있어도 반드시 gender_target을 KIDS로 판정하세요. "
                    "목택이 찢어지거나 훼손되어 브랜드 글자를 판독할 수 없으면 "
                    "유명 브랜드를 추측하지 말고 brand를 노브랜드(또는 빈티지)로 반환하세요. "
                    "작은 목택 보조 사이즈를 확인하세요. "
                    "상품명은 의류 '[사이즈] 브랜드 핵심 디테일/패턴 아이템' 순서로 작성하고 "
                    "색상은 쓰지 마세요. "
                    "소재와 실측은 케어택/줄자에서 실제 확인된 경우만 쓰고, 편집샵 코멘트는 "
                    "사진의 실루엣·봉제·로고·핏 중심으로 2~3문장 작성하세요. "
                    "사진 장수가 아니라 실제 마모·보풀·변색·이염·목늘어짐·택 상태를 근거로 "
                    "visual_condition_grade와 한국어 condition_signals(최대 3개)를 정하고, "
                    "상태 등급은 S(미사용 증거), A+(사용감 거의 없음), A(미세 사용감), "
                    "B(눈에 띄는 사용감), C(뚜렷한 하자) 기준으로 판단하세요. "
                    "garment_season 및 브랜드/시세 근거에 맞는 market_tier를 함께 반환하세요. "
                    "고가 디자이너/아카이브는 HIGH_END, 대중 인지도 브랜드는 MAINSTREAM, "
                    "그 외는 NON_MAINSTREAM으로 분류하고, 확인 근거가 부족하면 과장하지 마세요. "
                    "세부 카테고리는 668개 공식 번개장터 리프에 매핑 가능한 "
                    "한국어 품목으로 작성하세요.\n"
                )
                + str(facts),
                bucket=analysis_bucket,
                images=payloads,
                max_tokens=1_200,
                sku_id=sku_id,
                extra_cache_context={"studio_review": True},
            )
            data = enforce_size_measurement_evidence(
                ensure_korean_catalog_copy(response.data)
            )
            label_ocr_text = " ".join(
                str(fact.get("ocr") or "") for fact in facts if fact.get("ocr")
            )
            if "gender_target" not in locked_fields and re.search(
                r"(?<![A-Z0-9])(?:YRS?|\d{1,2}\s*-\s*\d{1,2}\s*Y|"
                r"\d{3}\s*-\s*\d{3}\s*CM|140|150|160|BOYS|GIRLS|YOUTH|JUNIOR|KIDS)"
                r"(?![A-Z0-9])",
                label_ocr_text.upper(),
            ):
                data["gender_target"] = "KIDS"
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
            raw_locked_fields = current.attributes.get("manual_locked_fields", [])
            locked_field_names = raw_locked_fields if isinstance(raw_locked_fields, list) else []
            locked_fields = {
                str(item)
                for item in locked_field_names
                if str(item) in {"brand", "gender_target", "size", "category"}
            }
            if "brand" in locked_fields:
                data["brand"] = current.brand
            if "gender_target" in locked_fields:
                data["gender_target"] = current.gender_target.value
            if "size" in locked_fields:
                data["size"] = current.size
            if "category" in locked_fields:
                data["category"] = current.category
            price = data.get("ai_suggested_price")
            brand = (
                current.brand
                if "brand" in locked_fields
                else canonical_brand(str(data.get("brand") or current.brand))
            )
            category = (
                current.category
                if "category" in locked_fields
                else str(data.get("category") or current.category)
            )
            size = (
                current.size
                if "size" in locked_fields
                else preserve_printed_size(data.get("size"), data.get("size_source"))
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
            vintage_tier = str(
                data.get("vintage_tier") or current.attributes.get("vintage_tier") or "standard"
            )
            raw_signals = data.get("vintage_signals", current.attributes.get("vintage_signals", []))
            vintage_signals = (
                list(raw_signals)
                if isinstance(raw_signals, list)
                else []
            )
            condition = str(data.get("condition") or current.condition_grade)
            visual_grade = str(
                data.get("visual_condition_grade")
                or current.attributes.get("visual_condition_grade")
                or "A"
            )
            raw_condition_signals = data.get(
                "condition_signals", current.attributes.get("condition_signals", [])
            )
            condition_signals = (
                [str(item) for item in raw_condition_signals[:3]]
                if isinstance(raw_condition_signals, list)
                else []
            )
            garment_season = str(
                data.get("garment_season")
                or current.attributes.get("garment_season")
                or "ALL_SEASON"
            )
            ai_market_tier = str(
                data.get("market_tier")
                or current.attributes.get("market_tier")
                or "MAINSTREAM"
            )
            material = str(data.get("material") or "")
            llm_price = (
                price
                if isinstance(price, int) and not isinstance(price, bool) and price >= 0
                else current.attributes.get("ai_suggested_price_krw")
            )
            llm_price_krw = (
                llm_price
                if isinstance(llm_price, int) and not isinstance(llm_price, bool)
                else 0
            )
            raw_keywords = (
                data.get("clean_search_query")
                or data.get("search_keywords")
                or title
            )
            if isinstance(raw_keywords, list):
                search_keywords: str | list[str] | None = [
                    str(item) for item in raw_keywords
                ]
            elif isinstance(raw_keywords, str):
                search_keywords = raw_keywords
            else:
                search_keywords = title
            if "brand" in locked_fields:
                search_keywords = [brand, category]
            raw_features = data.get("features")
            features = (
                [str(item) for item in raw_features]
                if isinstance(raw_features, list)
                else None
            )
            market_estimate = self._bunjang_market_estimate(
                brand=brand,
                category=category,
                search_keywords=search_keywords,
                style_code=str(data.get("style_code") or ""),
                features=features,
                gender_target=str(
                    data.get("gender_target") or current.gender_target.value
                ),
            )
            try:
                retail_price = self._retail_price_provider().get_retail_price(
                    brand=brand,
                    product=title,
                    category=category,
                )
            except Exception as exc:
                logger.debug("Retail price anchor unavailable: %s", exc)
                retail_price = None
            resolved_tier = resolve_market_tier(
                brand=brand,
                p50_krw=market_estimate.p50_krw,
                median_krw=market_estimate.median_krw,
                sample_count=market_estimate.sample_count,
                ai_market_tier=ai_market_tier,
            )
            learning = SalesPricingLearner(self.db).learn(
                brand=brand,
                category=category,
                market_tier=resolved_tier,
                market_price_krw=(
                    market_estimate.p50_krw
                    or market_estimate.median_krw
                    or llm_price_krw
                ),
            )
            pricing_result = calculate_price_v2(
                estimate=market_estimate,
                brand=brand,
                size=size,
                gender_target=(
                    data.get("gender_target") or current.gender_target.value
                ),
                visual_condition_grade=visual_grade,
                market_tier=ai_market_tier,
                garment_season=garment_season,
                llm_price_krw=llm_price_krw,
                retail_price_krw=retail_price,
                learned_multiplier=learning.learned_multiplier,
                learned_sample_count=learning.sample_count,
                learned_avg_days_to_sell=learning.learned_avg_days_to_sell,
                learned_basis=learning.learned_basis,
                learned_historical_median_krw=learning.historical_median_krw,
                vintage_tier=vintage_tier,
            )
            suggested_price: int | None = (
                pricing_result.recommended_krw
                if pricing_result.recommended_krw > 0
                else None
            )
            price_evidence: dict[str, object] = {
                "recommended_krw": pricing_result.recommended_krw,
                "market_recommended_krw": (
                    pricing_result.market_price_krw
                    if market_estimate.sample_count >= 3
                    else 0
                ),
                "min_krw": market_estimate.min_krw,
                "median_krw": market_estimate.median_krw,
                "max_krw": market_estimate.max_krw,
                "p25_krw": market_estimate.p25_krw,
                "p50_krw": market_estimate.p50_krw,
                "p75_krw": market_estimate.p75_krw,
                "recent_sold_count": market_estimate.recent_sold_count,
                "sample_count": market_estimate.sample_count,
                "sold_count": market_estimate.sold_count,
                "comparables": [
                    dict(listing) for listing in market_estimate.sample_listings
                ],
                "query": market_estimate.query,
                "source": (
                    market_estimate.source
                    if market_estimate.sample_count >= 3
                    else "global_ai_fallback"
                ),
                "platforms_used": list(market_estimate.platforms_used),
                "global_ai_estimated_price_krw": llm_price_krw,
                "llm_suggested_price_krw": llm_price_krw,
                "vintage_tier": vintage_tier,
                "market_tier": pricing_result.market_tier,
                "visual_condition_grade": pricing_result.visual_condition_grade,
                "condition_grade": condition,
                "condition_signals": condition_signals,
                "garment_season": pricing_result.garment_season,
                "season_status": pricing_result.season_status,
                "size_liquidity_factor": pricing_result.size_liquidity_factor,
                "retail_price_krw": pricing_result.retail_price_krw,
                "defer_markdown_until_season": (
                    pricing_result.defer_markdown_until_season
                ),
                "percentile_used": pricing_result.percentile_used,
                "retail_anchor_warning": pricing_result.retail_anchor_warning,
                "learned_multiplier": pricing_result.learned_multiplier,
                "learned_sample_count": pricing_result.learned_sample_count,
                "learned_avg_days_to_sell": pricing_result.learned_avg_days_to_sell,
                "learned_basis": pricing_result.learned_basis,
                "learned_historical_median_krw": (
                    pricing_result.learned_historical_median_krw
                ),
                "pricing_steps": [
                    dict(step) for step in pricing_result.pricing_steps
                ],
            }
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
            )
            fields: dict[str, object] = {
                "title": title,
                "seo_title": seo_title,
                "brand": brand,
                "category": category,
                "size": size,
                "gender_target": str(data.get("gender_target") or current.gender_target.value),
                "condition_grade": condition,
                "color": str(data.get("color") or current.color),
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
                    "market_tier": pricing_result.market_tier,
                    "visual_condition_grade": pricing_result.visual_condition_grade,
                    "condition_signals": condition_signals,
                    "garment_season": pricing_result.garment_season,
                    "season_status": pricing_result.season_status,
                    "size_liquidity_factor": pricing_result.size_liquidity_factor,
                    "retail_price_krw": pricing_result.retail_price_krw,
                    "defer_markdown_until_season": (
                        pricing_result.defer_markdown_until_season
                    ),
                    "percentile_used": pricing_result.percentile_used,
                    "hashtags": hashtags,
                    "measurements_source": current.attributes.get("measurements_source"),
                    "bunjang_category_id": category_id,
                    "bunjang_category_path": BUNJANG_LEAVES_BY_ID[category_id].path,
                },
            }
            if isinstance(suggested_price, int) and not isinstance(suggested_price, bool):
                fields["base_list_price_krw"] = suggested_price
                fields["band_list_price_krw"] = suggested_price
            repository.update_sku(
                sku_id, expected_lock_version=current.lock_version, **fields
            )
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
                        "usage_id": response.usage_id,
                    },
                )
            updated_ids.append(sku_id)
        return tuple(updated_ids)

    def analyze_sku(self, sku_id: str) -> tuple[str, ...]:
        """Analyze one SKU through the same learned-pricing path as the studio batch."""
        return self.analyze_studio_skus((sku_id,))

    def save_studio_sku(
        self, sku_id: str, expected_lock_version: int, fields: dict[str, object]
    ) -> Sku:
        """Persist a reviewed catalog edit using repository optimistic locking."""
        repository = SkuRepository(self.db)
        current = repository.get_sku(sku_id)
        if current is None:
            raise ValueError(f"SKU not found: {sku_id}")
        fields = dict(fields)
        lockable_fields = ("brand", "gender_target", "size", "category")
        manually_changed = {
            name
            for name in lockable_fields
            if name in fields and fields[name] != getattr(current, name)
        }
        if manually_changed:
            attributes_value = fields.get("attributes")
            attributes = (
                dict(attributes_value)
                if isinstance(attributes_value, dict)
                else dict(current.attributes)
            )
            existing_locked = attributes.get("manual_locked_fields", [])
            existing_locked_names = existing_locked if isinstance(existing_locked, list) else []
            locked = {
                str(item)
                for item in existing_locked_names
                if str(item) in lockable_fields
            }
            attributes["manual_locked_fields"] = sorted(locked | manually_changed)
            fields["attributes"] = attributes
        if "measurements" in fields:
            attributes_value = fields.get("attributes")
            attributes = (
                dict(attributes_value)
                if isinstance(attributes_value, dict)
                else dict(current.attributes)
            )
            attributes["measurements_source"] = "manual"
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
            if (
                isinstance(new_attributes, dict)
                and old_attributes.get("hashtags") != new_attributes.get("hashtags")
            ):
                changed_fields.append("tags")

        repository = SkuRepository(self.db)
        with self.db.write_transaction():
            updated = repository.update_sku(
                sku_id,
                expected_lock_version=expected_lock_version,
                **fields,
            )
            repository.mark_bunjang_sync_dirty(sku_id, changed_fields)
            refreshed = repository.get_sku(sku_id)
            return refreshed or updated

    def update_studio_shot_type(self, media_id: str, shot_type: ShotType) -> SkuMedia:
        """Persist a manually reviewed media shot classification."""
        return SkuRepository(self.db).update_media(media_id, shot_type=shot_type)

    def regroup_studio_sku(self, sku_id: str) -> tuple[str, ...]:
        """Rebuild a mistakenly merged SKU as multiple photographed products."""
        repository = SkuRepository(self.db)
        source = repository.get_sku(sku_id)
        if source is None:
            raise ValueError(f"SKU not found: {sku_id}")
        if source.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            raise ValueError("판매/폐기된 상품은 자동 재분할할 수 없습니다.")
        originals = [
            item for item in repository.list_media(sku_id)
            if item.media_role == MediaRole.ORIGINAL
        ]
        if len(originals) < 2:
            raise ValueError("자동 재분할에는 원본 사진이 2장 이상 필요합니다.")
        by_path = {str(Path(item.original_path)): item for item in originals}
        paths = [Path(item.original_path) for item in originals]
        existing_shot_types = {
            str(Path(item.original_path)): item.shot_type.value
            for item in originals
        }
        if all(
            value in {ShotType.ETC.value, ShotType.UNKNOWN.value}
            for value in existing_shot_types.values()
        ):
            existing_shot_types = {}
        groups, shot_types = self._group_studio_photos(
            paths,
            fallback_shot_types=existing_shot_types or None,
        )
        if len(groups) < 2:
            raise ValueError(
                "촬영 시각 간격을 찾지 못해 여러 상품으로 나누지 않았습니다."
            )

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

    def render_studio_sku(self, sku_id: str, mode: str) -> tuple[str, ...]:
        """Create studio cutout and optional CatVTON media through the serialized GPU worker."""
        from nnos.gpu._studio_types import StudioPipelineSpec

        repository = SkuRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        media = repository.list_media(sku_id)
        originals = [
            item for item in media if item.media_role == MediaRole.ORIGINAL
        ]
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
        try:
            bundle = self.gpu_worker.render_studio_assets(
                sku_id,
                source_paths,
                StudioPipelineSpec(
                    output_dir=output_dir,
                    enable_virtual_tryon=mode == "vton",
                    garment_category=sku.category,
                    extra_options={"gender_target": sku.gender_target},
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
                    ) is not None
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
                    updated if item.media_id == updated.media_id else item
                    for item in current_media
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
        if (
            mode == "vton"
            and bundle.vton_outcome.error_type == "ModelTemplateNotFoundError"
        ):
            raise ModelTemplateNotFoundError(
                bundle.vton_outcome.error_detail
                or "CatVTON model template image was not found."
            )
        self._persist_standard_media_order(repository, sku_id)
        return tuple(created)

    @staticmethod
    def _persist_standard_media_order(
        repository: SkuRepository, sku_id: str
    ) -> None:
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
            (
                item.media_id
                for item in visible
                if item.media_role != MediaRole.STUDIO_VTON
            ),
            None,
        )
        for item in refreshed:
            should_be_primary = item.media_id == primary_id
            if item.is_primary != should_be_primary:
                repository.update_media(item.media_id, is_primary=should_be_primary)

    def open_channel_login(self, channel: str, account: str) -> str:
        """Open or inspect the dedicated Chrome profile for a marketplace account."""
        status_only = account.startswith("status:")
        account_id = account.removeprefix("status:")
        adapter = self.channel_registry.get(ChannelCode(channel), account_id)
        transport = adapter.transport
        health = transport.check_transport()
        if status_only:
            return "로그인됨 · 전용 Chrome 연결" if health.connected else "로그인 필요"
        if not isinstance(transport, WebCDPTransport):
            raise RuntimeError("이 채널은 전용 WebCDP Chrome 로그인을 지원하지 않습니다.")
        opened = transport.open(background=False)
        return "전용 Chrome 로그인 창 열림" if opened.connected else "연결 확인 필요"

    def approve_band_disposal_reservations(
        self,
        starting_prices: dict[str, int],
        *,
        now_kst: datetime | None = None,
    ) -> dict[str, object]:
        """Persist approved disposal prices and enqueue BAND reservation jobs.

        This is intentionally a queue-only operation: the existing outbox
        dispatcher and BandAdapter retain responsibility for remote submission,
        comment protection, and reconciliation.
        """
        if not starting_prices:
            return {"queued_count": 0, "skipped_count": 0, "scheduled_for_kst": None}
        now = now_kst or kst_now()
        target = next_band_reservation_datetime(now)
        recommendation = BandDisposalSelector(self.db, clock=now).recommend()
        candidates = {item.sku_id: item for item in recommendation.candidates}
        unknown = sorted(set(starting_prices) - set(candidates))
        if unknown:
            raise ValueError(
                "밴드 처분 대상에서 제외되었거나 최신 추천에 없는 상품: "
                + ", ".join(unknown)
            )

        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        rotations = BandRotationRepository(self.db)
        outbox = OutboxRepository(self.db)
        queued_ids: list[str] = []
        base_now = now.isoformat(timespec="milliseconds")
        with self.db.write_transaction():
            for index, (sku_id, price) in enumerate(starting_prices.items()):
                candidate = candidates[sku_id]
                minimum, maximum = _band_disposal_price_range(candidate.sku.gender_target)
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or not minimum <= price <= maximum
                ):
                    raise ValueError(
                        f"{sku_id} 경매 시작가는 {minimum:,}~{maximum:,}원이어야 합니다."
                    )
                sku = repository.get_sku(sku_id)
                if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                    raise ValueError(f"예약할 수 없는 상품 상태입니다: {sku_id}")
                repository.update_sku(
                    sku_id,
                    expected_lock_version=sku.lock_version,
                    band_list_price_krw=price,
                )

                scheduled = target + timedelta(minutes=index * 10)
                account_id = "default" if index % 2 == 0 else "slot2"
                body = (
                    f"🏷 저가 처분 경매\n{sku.title}\n"
                    f"경매 시작가 ₩{price:,}\n"
                    f"상태: {sku.condition_grade}\n댓글로 입찰해 주세요."
                )
                payload: dict[str, Any] = {
                    "price_krw": price,
                    "scheduled_for_kst": scheduled.isoformat(timespec="seconds"),
                    "title": sku.title,
                    "body": body,
                    "extra_payload": {"disposal_sale": True},
                }
                listing = listings.create_listing(
                    sku_id=sku_id,
                    channel_code=ChannelCode.BAND,
                    account_id=account_id,
                    listed_price_krw=price,
                    listing_status=ListingStatus.DRAFT,
                    channel_payload=payload,
                )
                job, _created = outbox.enqueue(
                    idempotency_key=f"band-disposal:{sku_id}:{target.date().isoformat()}",
                    job_type=OutboxJobType.PUBLISH,
                    sku_id=sku_id,
                    listing_id=listing.listing_id,
                    channel_code=ChannelCode.BAND,
                    account_id=account_id,
                    priority=PRIORITY_PUBLISH,
                    payload=payload,
                    now=base_now,
                )
                current_rotation = rotations.get_rotation(sku_id)
                exposure_count = (
                    current_rotation.exposure_count + 1 if current_rotation is not None else 1
                )
                first_posted_at = (
                    current_rotation.first_posted_at
                    if current_rotation is not None and current_rotation.first_posted_at
                    else scheduled.isoformat(timespec="seconds")
                )
                rotation_fields: dict[str, object] = {
                    "rotation_status": BandRotationStatus.SCHEDULED,
                    "next_account_slot": "slot2" if account_id == "default" else "default",
                    "exposure_count": exposure_count,
                    "first_posted_at": first_posted_at,
                    "last_posted_at": scheduled.isoformat(timespec="seconds"),
                    "cooldown_until_kst": (scheduled + timedelta(days=2)).isoformat(
                        timespec="seconds"
                    ),
                    "expires_at_kst": (scheduled + timedelta(days=14)).isoformat(
                        timespec="seconds"
                    ),
                    "band_body_text": body,
                }
                if current_rotation is None:
                    rotations.create_rotation(
                        sku_id,
                        rotation_status=BandRotationStatus.SCHEDULED,
                        next_account_slot=str(rotation_fields["next_account_slot"]),
                        exposure_count=exposure_count,
                        first_posted_at=first_posted_at,
                        last_posted_at=str(rotation_fields["last_posted_at"]),
                        cooldown_until_kst=str(rotation_fields["cooldown_until_kst"]),
                        expires_at_kst=str(rotation_fields["expires_at_kst"]),
                        band_body_text=body,
                    )
                else:
                    rotations.update_rotation(sku_id, now=base_now, **rotation_fields)
                queued_ids.append(job.job_id)

        return {
            "queued_count": len(queued_ids),
            "skipped_count": 0,
            "job_ids": tuple(queued_ids),
            "scheduled_for_kst": target.isoformat(timespec="seconds"),
        }

    def prepare_channel_listing(self, sku_id: str, channel: str) -> str:
        """Queue and dispatch one operator-requested listing via its real adapter."""
        repository = SkuRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        channel_code = ChannelCode(channel)
        if sku.state not in {SkuState.ANALYZED, SkuState.LISTED, SkuState.ROTATING}:
            raise ValueError(f"상품 상태 {sku.state.value}에서는 채널 출고를 시작할 수 없습니다.")
        channel_listings = ListingRepository(self.db).list_for_sku(sku_id)
        matching_listings = [
            item
            for item in channel_listings
            if item.channel_code == channel_code and item.account_id == "default"
        ]
        active_listing = next(
            (
                item
                for item in matching_listings
                if item.listing_status in {ListingStatus.ACTIVE, ListingStatus.RESERVED}
            ),
            None,
        )
        if active_listing is not None:
            remote = active_listing.remote_url or active_listing.remote_listing_id or ""
            return f"{channel_code.value} 등록 상태 확인됨 ({remote or active_listing.listing_id})"
        # Clear stale failed/quarantined publish artifacts before checking for a
        # pending attempt. A retry from the workspace must not require exception
        # queue approval for an ordinary publish failure.
        repository.supersede_publish_attempts(sku_id, channel_code)
        pending_jobs = OutboxRepository(self.db).list_jobs(sku_id=sku_id)
        pending_listing = next(
            (
                item
                for item in matching_listings
                if item.listing_status == ListingStatus.DRAFT
                and any(
                    job.listing_id == item.listing_id
                    and job.channel_code == channel_code
                    and job.account_id == "default"
                    and job.job_type == OutboxJobType.PUBLISH
                    and job.status in {OutboxJobStatus.PENDING, OutboxJobStatus.IN_FLIGHT}
                    for job in pending_jobs
                )
            ),
            None,
        )
        if pending_listing is not None:
            pending_job = next(
                job
                for job in pending_jobs
                if job.listing_id == pending_listing.listing_id
                and job.job_type == OutboxJobType.PUBLISH
                and job.channel_code == channel_code
                and job.account_id == "default"
            )
            report = self.outbox_dispatcher.drain(
                max_jobs=1,
                worker_id="studio-workspace",
                job_types=(OutboxJobType.PUBLISH,),
                job_id=pending_job.job_id,
            )
            if report.failed:
                failed = OutboxRepository(self.db).get_job(pending_job.job_id)
                raise RuntimeError(
                    failed.last_error if failed is not None else "채널 등록에 실패했습니다."
                )
            if report.quarantined:
                failed = OutboxRepository(self.db).get_job(pending_job.job_id)
                detail = (
                    failed.last_error if failed is not None else "출고 결과를 확인할 수 없습니다."
                )
                raise RuntimeError(detail)
            refreshed = ListingRepository(self.db).get_listing(pending_listing.listing_id)
            if report.completed and refreshed is not None:
                remote = refreshed.remote_url or refreshed.remote_listing_id or refreshed.listing_id
                state = repository.get_sku(sku_id)
                state_label = state.state.value if state is not None else "확인 필요"
                return f"{channel_code.value} 출고 완료 · {state_label} · {remote}"
            return f"{channel_code.value} 출고 작업 대기 중 ({pending_job.job_id})"
        media_paths = [
            item.original_path
            for item in effective_media(
                [
                    media
                    for media in repository.list_media(sku_id)
                    if media.media_role != MediaRole.STUDIO_VTON
                ]
            )
        ]
        if not media_paths:
            raise ValueError("채널 등록에 사용할 사진이 없습니다.")
        price = (
            sku.band_list_price_krw or sku.base_list_price_krw
            if channel_code == ChannelCode.BAND
            else sku.base_list_price_krw
        )
        extra_payload = {**sku.attributes, "dry_run": False}
        payload: dict[str, Any] = {
            "sku_id": sku.sku_id,
            "sku_code": sku.sku_code,
            "title": sku.title,
            "description": sku.description,
            "brand": sku.brand,
            "size": sku.size,
            "category": sku.category,
            "price_krw": price,
            "media_paths": media_paths,
            "extra_payload": extra_payload,
        }
        if channel_code == ChannelCode.BAND:
            payload["scheduled_for_kst"] = next_band_schedule()
        with self.db.write_transaction():
            listing = ListingRepository(self.db).create_listing(
                sku_id=sku_id,
                channel_code=channel_code,
                listed_price_krw=price,
                listing_status=ListingStatus.DRAFT,
                channel_payload=payload,
            )
            outbox_job, _created = OutboxRepository(self.db).enqueue(
                idempotency_key=f"publish:{listing.listing_id}",
                job_type=OutboxJobType.PUBLISH,
                sku_id=sku_id,
                channel_code=channel_code,
                account_id="default",
                listing_id=listing.listing_id,
                priority=PRIORITY_PUBLISH,
                payload=payload,
            )
        report = self.outbox_dispatcher.drain(
            max_jobs=1,
            worker_id="studio-workspace",
            job_types=(OutboxJobType.PUBLISH,),
            job_id=outbox_job.job_id,
        )
        if report.failed:
            failed = OutboxRepository(self.db).get_job(outbox_job.job_id)
            raise RuntimeError(
                failed.last_error if failed is not None else "채널 등록에 실패했습니다."
            )
        if report.quarantined:
            failed = OutboxRepository(self.db).get_job(outbox_job.job_id)
            detail = failed.last_error if failed is not None else "출고 결과를 확인할 수 없습니다."
            raise RuntimeError(detail)
        completed = ListingRepository(self.db).get_listing(listing.listing_id)
        if not report.completed or completed is None:
            return f"{channel_code.value} 출고 작업 대기 중 ({outbox_job.job_id})"
        remote = completed.remote_url or completed.remote_listing_id or completed.listing_id
        state = repository.get_sku(sku_id)
        state_label = state.state.value if state is not None else "확인 필요"
        return f"{channel_code.value} 출고 완료 · {state_label} · {remote}"

    def publish_bunjang_batch(
        self,
        sku_ids: list[str],
        *,
        batch_size: int = 50,
        submit: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> str:
        """Publish eligible SKUs in sequential ``batch_size`` chunks.

        Each chunk is committed immediately, so a later network/session failure
        never loses listings that already verified in an earlier chunk. With
        ``submit=False`` the adapter performs the official Excel/image upload and
        full row inspection without pressing the final registration button, and
        no database state is changed.
        """
        if batch_size < 1:
            raise ValueError("batch_size는 1 이상이어야 합니다.")
        requested = tuple(dict.fromkeys(sku_ids))
        if not requested:
            return "번개장터 일괄 등록 대상이 없습니다."
        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        failures: list[tuple[str, str]] = []
        already_active = 0
        succeeded = 0
        prepared = 0
        publish_batch_callable: Any | None = None
        chunks = [
            requested[offset : offset + batch_size]
            for offset in range(0, len(requested), batch_size)
        ]

        for chunk_index, chunk in enumerate(chunks, start=1):
            action = "등록" if submit else "준비 테스트"
            label = (
                f"[배치 {chunk_index}/{len(chunks)}] "
                f"{len(chunk)}벌 {action} 중..."
            )
            logger.info(label)
            if progress_callback is not None:
                progress_callback(chunk_index, len(chunks), label)

            requests: list[PublishRequest] = []
            draft_listings: dict[str, str] = {}
            for sku_id in chunk:
                sku = repository.get_sku(sku_id)
                if sku is None:
                    failures.append((sku_id, "상품을 찾을 수 없습니다."))
                    continue
                channel_rows = [
                    listing
                    for listing in listings.list_for_sku(sku_id)
                    if listing.channel_code == ChannelCode.BUNJANG
                    and listing.account_id == "default"
                ]
                active = next(
                    (
                        item
                        for item in channel_rows
                        if item.listing_status == ListingStatus.ACTIVE
                    ),
                    None,
                )
                if active is not None:
                    already_active += 1
                    continue
                if submit:
                    try:
                        repository.supersede_publish_attempts(
                            sku_id, ChannelCode.BUNJANG
                        )
                    except ValueError as exc:
                        failures.append((sku.sku_code, str(exc)))
                        continue
                if sku.state not in {
                    SkuState.ANALYZED,
                    SkuState.LISTED,
                    SkuState.ROTATING,
                }:
                    failures.append(
                        (sku.sku_code, f"등록할 수 없는 상품 상태입니다: {sku.state.value}")
                    )
                    continue
                title = sku.title.strip()
                price = sku.base_list_price_krw
                if not title:
                    failures.append((sku.sku_code, "상품명이 없습니다."))
                    continue
                if price <= 0:
                    failures.append((sku.sku_code, "등록 가격이 없습니다."))
                    continue
                if not sku.category.strip():
                    failures.append((sku.sku_code, "번개장터 카테고리가 없습니다."))
                    continue
                try:
                    resolve_category_id(sku.category, sku.gender_target)
                except (KeyError, ValueError) as exc:
                    failures.append(
                        (sku.sku_code, f"번개장터 카테고리를 확인할 수 없습니다: {exc}")
                    )
                    continue
                media_paths = tuple(
                    Path(item.original_path)
                    for item in effective_media(
                        [
                            media
                            for media in repository.list_media(sku_id)
                            if media.media_role != MediaRole.STUDIO_VTON
                        ]
                    )
                )
                if (
                    not media_paths
                    or len(media_paths) > IMAGE_LIMIT_PER_PRODUCT
                    or any(not path.is_file() for path in media_paths)
                ):
                    failures.append(
                        (
                            sku.sku_code,
                            "사진이 없거나 파일을 찾을 수 없거나 상품당 사진 제한을 초과했습니다.",
                        )
                    )
                    continue
                idempotency_key = f"prepare:{sku_id}"
                if submit:
                    listing = listings.create_listing(
                        sku_id=sku_id,
                        channel_code=ChannelCode.BUNJANG,
                        account_id="default",
                        listed_price_krw=price,
                        listing_status=ListingStatus.DRAFT,
                        channel_payload={"batch_publish": True},
                    )
                    draft_listings[sku_id] = listing.listing_id
                    idempotency_key = f"publish:{listing.listing_id}"
                requests.append(
                    PublishRequest(
                        sku=sku,
                        channel_code=ChannelCode.BUNJANG,
                        account_id="default",
                        price_krw=price,
                        media_paths=media_paths,
                        idempotency_key=idempotency_key,
                        title_override=title,
                        body_override=sku.description,
                        extra_payload={**sku.attributes, "dry_run": not submit},
                    )
                )

            if not requests:
                continue
            if publish_batch_callable is None:
                adapter = self.channel_registry.get(ChannelCode.BUNJANG, "default")
                candidate = getattr(adapter, "publish_batch", None)
                if not callable(candidate):
                    raise RuntimeError("번개장터 일괄 등록 어댑터가 연결되지 않았습니다.")
                publish_batch_callable = candidate
            try:
                outcomes = publish_batch_callable(
                    tuple(requests), dry_run=False, submit=submit
                )
                if len(outcomes) != len(requests):
                    raise RuntimeError("번개장터 일괄 등록 결과 건수가 요청과 다릅니다.")
            except Exception as exc:
                batch_error = f"{type(exc).__name__}: {exc}"
                for request in requests:
                    failures.append((request.sku.sku_code, batch_error))
                continue

            for request, outcome in zip(requests, outcomes, strict=True):
                sku_id = request.sku.sku_id
                if not submit:
                    if (
                        outcome.verified
                        and not outcome.reconcile_required
                        and outcome.listing_status == ListingStatus.DRAFT
                    ):
                        prepared += 1
                    else:
                        detail = (
                            outcome.error_detail
                            or "번개장터 준비 테스트 검수 결과를 확인하지 못했습니다."
                        )
                        failures.append((request.sku.sku_code, detail))
                    continue
                listing_id = draft_listings[sku_id]
                if (
                    outcome.succeeded
                    and outcome.verified
                    and not outcome.reconcile_required
                    and outcome.listing_status == ListingStatus.ACTIVE
                    and outcome.remote_listing_id
                    and outcome.remote_listing_id.strip()
                ):
                    try:
                        with self.db.write_transaction():
                            listings.transition_listing(
                                listing_id,
                                ListingStatus.ACTIVE,
                                expected_from=ListingStatus.DRAFT,
                                remote_listing_id=outcome.remote_listing_id,
                                remote_url=outcome.remote_url,
                                error_detail="",
                                now=outcome.published_at,
                            )
                            current = repository.get_sku(sku_id)
                            if current is None:
                                raise ValueError(
                                    f"등록 완료 상품이 사라졌습니다: {sku_id}"
                                )
                            attributes = dict(current.attributes)
                            attributes["bunjang_pid"] = outcome.remote_listing_id
                            attributes["bunjang_remote_title"] = current.title
                            existing_pid_owner = repository.get_by_sku_code(
                                outcome.remote_listing_id
                            )
                            target_sku_code = (
                                current.sku_code
                                if existing_pid_owner is not None
                                and existing_pid_owner.sku_id != current.sku_id
                                else outcome.remote_listing_id
                            )
                            repository.update_sku(
                                sku_id,
                                expected_lock_version=current.lock_version,
                                sku_code=target_sku_code,
                                attributes=attributes,
                            )
                            target_state = (
                                SkuState.ROTATING
                                if current.state == SkuState.ROTATING
                                else SkuState.LISTED
                            )
                            if current.state != target_state:
                                self.unit_of_work.transition_sku_state(
                                    sku_id,
                                    target_state,
                                    event_type=(
                                        "SKU_BAND_RESERVED"
                                        if target_state == SkuState.ROTATING
                                        else "SKU_LISTED"
                                    ),
                                    actor="outbox_publish:bunjang_batch",
                                    payload={
                                        "listing_id": listing_id,
                                        "remote_listing_id": outcome.remote_listing_id,
                                        "remote_url": outcome.remote_url,
                                        "listing_status": ListingStatus.ACTIVE.value,
                                    },
                                )
                        succeeded += 1
                    except Exception as exc:
                        failures.append(
                            (
                                request.sku.sku_code,
                                f"등록 결과 DB 커밋 실패: {type(exc).__name__}: {exc}",
                            )
                        )
                else:
                    detail = (
                        outcome.error_detail or "마켓 상품번호를 확인하지 못했습니다."
                    )
                    failures.append((request.sku.sku_code, detail))

        if submit:
            message = (
                f"번개장터 일괄 등록 완료 · 성공 {succeeded}벌 · "
                f"실패/미준비 {len(failures)}벌 · 기존 등록 건너뜀 {already_active}벌"
            )
        else:
            message = (
                f"번개장터 준비 테스트 완료 · 검수 통과 {prepared}벌 · "
                f"실패/미준비 {len(failures)}벌 · 기존 등록 건너뜀 {already_active}벌"
            )
        if len(chunks) > 1:
            message += f" · 배치 {len(chunks)}개"
        if failures:
            details: list[str] = []
            for sku_code, reason in failures[:5]:
                sku = repository.get_by_sku_code(sku_code)
                display = (
                    f"{sku_code} · {sku.title}" if sku is not None and sku.title else sku_code
                )
                details.append(f"{display}: {reason}")
            detail = " / ".join(details)
            if len(failures) > 5:
                detail += f" / 외 {len(failures) - 5}건"
            message += f" · {detail}"
        return message

    def set_openrouter_api_key(self, api_key: str) -> None:
        """Replace the optional governed OpenRouter client after secure settings change."""
        self.openrouter_client = (
            OpenRouterClient(api_key=api_key, governor=self.budget_governor)
            if api_key.strip()
            else None
        )

    def set_fal_api_key(self, api_key: str) -> None:
        """Apply a fal.ai key saved from the settings UI without restarting the HUD."""
        cleaned = api_key.strip()
        if self.fal_vton_backend is None:
            if not cleaned:
                return
            self.fal_vton_backend = FalFashnVtonBackend(api_key=cleaned)
            return
        self.fal_vton_backend.set_api_key(cleaned)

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
        garment_source = Path(
            garment_media.studio_path or garment_media.original_path
        )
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
            Path(raw)
            for item in media
            for raw in (item.original_path, item.studio_path)
            if raw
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

    def shutdown(self) -> None:
        self.gpu_worker.shutdown(wait=True)
        for transport in self.channel_registry.transports():
            close = getattr(transport, "close", None)
            if callable(close):
                close()
        self.db.close()


def build_runtime(storage_config: StorageConfig | None = None) -> NnosRuntime:
    """Build one coherent runtime graph, with no browser or model loaded eagerly."""
    storage = storage_config or StorageConfig.load()
    storage.ensure_directories()
    apply_model_cache_environment(storage)
    db = LedgerDatabase(storage.ledger_db_path)
    db.managed_media_roots = managed_media_roots(storage)
    db.managed_hot_media_root = storage.hot_media_root
    gpu: LocalGPUWorker | None = None
    use_local_siglip = os.environ.get("NNOS_USE_LOCAL_SIGLIP", "").strip() == "1"
    try:
        uow = LedgerUnitOfWork(db)
        budget = BudgetGovernor(db)
        gpu = LocalGPUWorker()
        if use_local_siglip:
            # Local SigLIP/PaddleOCR are opt-in. When PaddleOCR is not
            # installed, leave the OCR handle unconfigured instead of emitting
            # the same unavailable warning on every perception run.
            gpu.configure_perception_engines(
                perception_engine=SiglipShotAndRagEngine(
                    embedding_repository=EmbeddingRepository(db)
                ),
                label_ocr_engine=(
                    PaddleLabelOcrEngine()
                    if PaddleOcrBackend.is_available()
                    else None
                ),
            )
        registry = ChannelRegistry()
        urls = {
            ChannelCode.BUNJANG: DEFAULT_BUNJANG_URL,
            ChannelCode.FRUITS: DEFAULT_FRUITS_URL,
            ChannelCode.BAND: DEFAULT_BAND_URL,
        }
        for channel, url in urls.items():
            for account_id in ("default", "slot2"):
                transport = WebCDPTransport(
                    channel_name=channel.value,
                    account_id=account_id,
                    target_url=url,
                    profile_root=(
                        storage.app_root / "profiles" / channel.value / account_id
                    ),
                    forensics_root=storage.forensics_root,
                )
                adapter: ChannelAdapter[Any]
                if channel == ChannelCode.BUNJANG:
                    adapter = BunjangAdapter(
                        transport=transport,
                        account_id=account_id,
                        output_root=storage.app_root / "bunjang" / "prepared",
                    )
                elif channel == ChannelCode.FRUITS:
                    adapter = FruitsAdapter(
                        transport=transport,
                        account_id=account_id,
                        preview_root=storage.app_root / "fruits" / "previews",
                    )
                else:
                    adapter = BandAdapter(transport=transport, account_id=account_id)
                registry.register(adapter)

        sleep_guard = SleepGuard(
            wal_checkpoint=lambda: db.wal_checkpoint("PASSIVE"),
            vram_unload=gpu.unload_all,
            transports=registry.transports(),
        )
        outbox = OutboxRepository(db)
        dispatcher = OutboxDispatcher(uow, outbox, registry, sleep_guard)
        cross_channel = CrossChannelLock(uow)
        lifecycle = StorageLifecycleManager(
            db,
            storage.cold_archive_root,
            embedding_repository=None,
        )
        scheduler = WakeCatchUpScheduler(
            uow,
            outbox,
            CheckpointRepository(db),
            BandRotationRepository(db),
            registry,
            cross_channel,
            dispatcher,
            sold_signal_hook=lambda signal, sku: _snapshot_bunjang_sale_outcome(
                db, signal, sku
            ),
            sold_media_cleanup_hook=lambda: MediaVaultMaintenance(
                db, storage
            ).cleanup_sold_media_vault(retention_days=7),
            orphan_media_cleanup_hook=lambda: MediaVaultMaintenance(
                db, storage
            ).cleanup_orphan_vault_files(),
            archive_hook=lambda: lifecycle.archive_terminal_skus(
                archive_after_days=storage.archive_after_days
            ),
        )
        sleep_guard.register_hook(
            PowerEvent.RESUMED_FROM_SLEEP,
            lambda: scheduler.run_catchup_cycle(PowerEvent.RESUMED_FROM_SLEEP),
            name="wake_catchup_scheduler",
        )
        secure_store = SecureStore(default_secure_store_path(storage))
        api_key = (
            os.environ.get("OPENROUTER_API_KEY", "").strip()
            or secure_store.get("openrouter_api_key")
        )
        openrouter = (
            OpenRouterClient(api_key=api_key, governor=budget) if api_key else None
        )
        fal_key = resolve_fal_api_key(secure_store)
        fal_backend = FalFashnVtonBackend(
            api_key=fal_key or None,
            secure_store=secure_store,
        )
        if fal_key:
            logger.info("Commercial FASHN premium try-on is available via fal.ai")
        intake = IntakePipeline(
            db,
            storage,
            gpu,
            openrouter,
            unit_of_work=uow,
            outbox_repository=outbox,
        )
        return NnosRuntime(
            storage=storage,
            db=db,
            unit_of_work=uow,
            budget_governor=budget,
            gpu_worker=gpu,
            sleep_guard=sleep_guard,
            channel_registry=registry,
            cross_channel_lock=cross_channel,
            outbox_dispatcher=dispatcher,
            storage_lifecycle=lifecycle,
            catchup_scheduler=scheduler,
            intake_pipeline=intake,
            openrouter_client=openrouter,
            fal_vton_backend=fal_backend,
            use_local_siglip=use_local_siglip,
        )
    except BaseException:
        if gpu is not None:
            gpu.shutdown(wait=True)
        db.close()
        raise


__all__ = ["NnosRuntime", "build_runtime"]
