"""Production composition root for the Ninety-Nine OS runtime."""

# ruff: noqa: F405

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from nnos.budget.governor import BudgetGovernor
from nnos.channels.band.channel_adapter import BandAdapter
from nnos.channels.band.planner import (
    next_band_reservation_datetime,
    next_band_schedule,
)
from nnos.channels.band.shell_bridge import ShellBandBridge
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
from nnos.intelligence.openrouter_lookbook import OpenRouterLookbookClient
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.pricing_engine_v2 import (
    PublicWebRetailPriceClient,
    RetailPriceProvider,
    calculate_price_v2,
    resolve_market_tier,
    season_status_for_month,
)
from nnos.intelligence.sales_learner import SalesPricingLearner
from nnos.ledger.backup_service import LedgerBackupResult, LedgerBackupService
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.grouping_cache_repo import GroupingCacheRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository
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
from nnos.orchestrator.session_coordinator import ChannelSessionCoordinator
from nnos.services import *  # noqa: F403
from nnos.services.market_harvester import MarketWarehouseHarvester
from nnos.transports.sleep_guard import PowerEvent, SleepGuard
from nnos.transports.web_cdp import (
    DEFAULT_BAND_URL,
    DEFAULT_BUNJANG_URL,
    DEFAULT_FRUITS_URL,
    WebCDPTransport,
)


def _profile_has_cookies(profile_dir: object) -> bool:
    if not isinstance(profile_dir, (str, Path)):
        return False
    profile = Path(profile_dir)
    return any(
        path.is_file()
        for path in (
            profile / "Default" / "Network" / "Cookies",
            profile / "Default" / "Cookies",
        )
    )


@dataclass(slots=True)
class NnosRuntime(
    BunjangServiceMixin,
    AnalysisServiceMixin,
    OptimizationServiceMixin,
    SalesServiceMixin,
    CashflowServiceMixin,
):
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
    secure_store: SecureStore | None = None
    store_id: str = "ninety_nine"
    fal_vton_backend: FalFashnVtonBackend | None = None
    lookbook_client: OpenRouterLookbookClient | None = None
    studio_background_preset: str = "AUTO"
    studio_watermark: bool = True
    plain_description: bool = False
    chrome_background_mode: bool = False
    force_disable_watermark: bool = False
    use_local_siglip: bool = False
    bunjang_price_client: BunjangMarketPriceClient | None = None
    retail_price_provider: RetailPriceProvider | None = None
    market_warehouse_repository: MarketWarehouseRepository | None = None
    market_warehouse_harvester: MarketWarehouseHarvester | None = None
    session_coordinator: ChannelSessionCoordinator = field(
        default_factory=ChannelSessionCoordinator
    )

    def open_channel_login(self, channel: str, account: str) -> str:
        """Open or inspect the dedicated Chrome profile for a marketplace account."""
        status_only = account.startswith("status:")
        account_id = account.removeprefix("status:")
        if ChannelCode(channel) == ChannelCode.BAND:
            bridge = ShellBandBridge(
                self.storage,
                self.db,
                self.channel_registry,
                background_mode=self.chrome_background_mode,
            )
            account_slot = 1 if account_id == "default" else 2 if account_id == "slot2" else 0
            if status_only:
                return bridge.account_status(account_slot)
            return bridge.open_account_login(account_slot)
        adapter = self.channel_registry.get(ChannelCode(channel), account_id)
        transport = adapter.transport
        health = transport.check_transport()
        if status_only:
            if health.connected:
                return "로그인됨 · 전용 Chrome 실행 중"
            profile_dir = getattr(transport, "profile_dir", None)
            has_cookies = _profile_has_cookies(profile_dir)
            timestamp = self._secure_store().get(
                f"session_verified:{channel}:{account_id}"
            )
            if timestamp and has_cookies:
                return f"로그인됨 ({timestamp})"
            if has_cookies:
                return "세션 저장됨 (작업 시 자동 로그인)"
            return "로그인 필요"
        if not isinstance(transport, WebCDPTransport):
            raise RuntimeError("이 채널은 전용 WebCDP Chrome 로그인을 지원하지 않습니다.")
        opened = transport.open(background=False)
        transport.bring_to_foreground()
        return "전용 Chrome 로그인 창 열림" if opened.connected else "연결 확인 필요"

    def _secure_store(self) -> SecureStore:
        if self.secure_store is None:
            return SecureStore(default_secure_store_path(self.storage))
        return self.secure_store

    def run_db_backup(self, force: bool = False) -> LedgerBackupResult | None:
        """Run a verified ledger backup and persist its successful KST timestamp."""
        secure_store = self._secure_store()
        if not force and secure_store.get("db_backup_enabled") == "false":
            return None
        configured_root = secure_store.get("db_backup_dir").strip()
        target_root = Path(configured_root).expanduser() if configured_root else None
        store_id = str(getattr(self, "store_id", "ninety_nine"))
        last_key = f"db_backup_last_run_{store_id}"
        fallback_root = Path(self.storage.app_root) / "backups"
        if force:
            result = LedgerBackupService.create_backup(
                Path(self.storage.ledger_db_path),
                store_id=store_id,
                target_root=target_root,
                fallback_root=fallback_root,
            )
        else:
            result = LedgerBackupService.run_daily_if_due(
                Path(self.storage.ledger_db_path),
                store_id=store_id,
                target_root=target_root,
                fallback_root=fallback_root,
                last_success=secure_store.get(last_key),
            )
        if result is not None:
            secure_store.set(
                last_key,
                f"{result.created_at_kst.isoformat(timespec='seconds')}|"
                f"{result.backup_path}",
            )
        return result

    def mark_channel_session_verified(self, channel: str, account: str) -> None:
        """Record the most recent successful channel-session verification time."""
        timestamp = datetime.now(KST).strftime("%m-%d %H:%M")
        self._secure_store().set(
            f"session_verified:{channel}:{account}", timestamp
        )

    def scan_and_mark_sold(
        self,
        sold_sku_ids: Sequence[str] | None = None,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
        log_callback: Callable[[str], None] | None = None,
        background: bool | None = None,
    ) -> dict[str, object]:
        """Run shell's BAND own-post scanner against the shared account profiles."""
        bridge = ShellBandBridge(
            self.storage,
            self.db,
            self.channel_registry,
            background_mode=self.chrome_background_mode,
        )
        result = bridge.scan_and_mark_sold(
            sold_sku_ids,
            progress_callback=progress_callback,
            log_callback=log_callback,
            background=(
                self.chrome_background_mode if background is None else bool(background)
            ),
        )
        unlogged = {str(account) for account in result.get("unlogged_accounts", ())}
        for account in bridge.accounts_store.load():
            if account.enabled and account.id not in unlogged:
                try:
                    self.mark_channel_session_verified("band", account.id)
                except Exception:
                    logger.exception("Failed to persist BAND session verification time")
        return result

    def post_band_winner_mentions(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        account_id: str = "default",
    ) -> tuple[Any, ...]:
        """Post confirmed Damine winner comments through the scoped shell bridge."""
        from nnos.channels.band.shell_band.band_winner_mention import (
            assert_damine_leader_scope,
            build_winner_mention_targets,
        )

        store_profile_id = str(getattr(self, "store_id", "ninety_nine"))
        assert_damine_leader_scope(store_profile_id, account_id)
        targets = build_winner_mention_targets(rows)
        bridge = ShellBandBridge(
            self.storage,
            self.db,
            self.channel_registry,
            background_mode=self.chrome_background_mode,
        )
        return bridge.post_winner_mentions(
            targets,
            store_profile_id=store_profile_id,
            account_id=account_id,
            background=self.chrome_background_mode,
        )

    def set_chrome_background_mode(self, enabled: bool) -> None:
        """Set the default launch mode on runtime and every registered WebCDP transport."""
        self.chrome_background_mode = bool(enabled)
        for transport in self.channel_registry.transports():
            if isinstance(transport, WebCDPTransport):
                transport.set_background_mode(self.chrome_background_mode)

    def set_openrouter_api_key(self, api_key: str) -> None:
        """Replace the optional governed OpenRouter client after secure settings change."""
        self.openrouter_client = (
            OpenRouterClient(
                api_key=api_key,
                governor=self.budget_governor,
                grouping_cache_repo=GroupingCacheRepository(self.db),
            )
            if api_key.strip()
            else None
        )
        self.lookbook_client = OpenRouterLookbookClient(api_key) if api_key.strip() else None

    def configure_studio_preferences(self, preferences: dict[str, object]) -> None:
        """Apply persisted editorial defaults from the settings view."""
        preset = str(preferences.get("background_preset", "AUTO")).upper()
        if preset in {"AUTO", "EDITORIAL_OFFWHITE", "SOFT_COOL_GRAY", "WARM_STONE", "PURE_WHITE"}:
            self.studio_background_preset = preset
        if getattr(self, "force_disable_watermark", False):
            self.studio_watermark = False
        else:
            self.studio_watermark = bool(preferences.get("watermark", True))

    def _media_vault_dir(self) -> Path:
        storage = getattr(self, "storage", None)
        configured = getattr(storage, "media_vault_dir", None)
        if configured is not None:
            return Path(configured)
        roots = self._managed_media_roots()
        return next(root for root in roots if root.name == "media_vault")

    def close_transports(self) -> None:
        """Close all registered browser sessions (in parallel for active Chrome profiles)."""
        errors: list[str] = []
        active_cdp: list[WebCDPTransport] = []
        other_transports: list[object] = []
        for transport in self.channel_registry.transports():
            close = getattr(transport, "close", None)
            if not callable(close):
                continue
            if isinstance(transport, WebCDPTransport):
                if transport.has_live_or_stale_session():
                    active_cdp.append(transport)
            else:
                other_transports.append(transport)

        if len(active_cdp) >= 2:
            def _close_one(item: WebCDPTransport) -> str | None:
                try:
                    item.close()
                except Exception as exc:
                    return f"{getattr(item, 'transport_id', item)}: {exc}"
                return None

            with ThreadPoolExecutor(
                max_workers=min(6, len(active_cdp)),
                thread_name_prefix="nnos-cdp-close",
            ) as pool:
                for error in pool.map(_close_one, active_cdp):
                    if error is not None:
                        errors.append(error)
        else:
            other_transports = [*active_cdp, *other_transports]

        for transport in other_transports:
            try:
                transport.close()  # type: ignore[attr-defined]
            except Exception as exc:
                errors.append(f"{getattr(transport, 'transport_id', transport)}: {exc}")
        if errors:
            raise RuntimeError(
                "일부 전용 Chrome 세션 종료를 확인하지 못했습니다: " + "; ".join(errors)
            )

    def shutdown(self, *, close_transports: bool = True) -> None:
        errors: list[str] = []
        try:
            self.gpu_worker.shutdown(wait=True)
        except Exception as exc:
            errors.append(f"GPU worker: {exc}")
        if close_transports:
            try:
                self.close_transports()
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError("안전 종료를 확인하지 못했습니다: " + "; ".join(errors))
        self.db.close()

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

    def set_fal_api_key(self, api_key: str) -> None:
        """Apply a fal.ai key saved from the settings UI without restarting the HUD."""
        cleaned = api_key.strip()
        if self.fal_vton_backend is None:
            if not cleaned:
                return
            self.fal_vton_backend = FalFashnVtonBackend(api_key=cleaned)
            return
        self.fal_vton_backend.set_api_key(cleaned)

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

    def run_catchup(self, wake_reason: PowerEvent = PowerEvent.COLD_BOOT) -> object:
        return self.catchup_scheduler.run_catchup_cycle(wake_reason)


def build_runtime(
    storage_config: StorageConfig | None = None,
    *,
    plain_description: bool = False,
    force_disable_watermark: bool = False,
    shared_secrets_path: Path | None = None,
    store_id: str = "ninety_nine",
) -> NnosRuntime:
    """Build one coherent runtime graph, with no browser or model loaded eagerly.

    ``plain_description`` and ``force_disable_watermark`` are per-instance store
    policies so an isolated shop can coexist in the same process without
    mutating global environment variables. ``shared_secrets_path`` enables
    read-only API-key fallback to the master secret store.
    """
    storage = storage_config or StorageConfig.load()
    storage.ensure_directories()
    apply_model_cache_environment(storage)
    db = LedgerDatabase(storage.ledger_db_path)
    try:
        from nnos.ledger.hub_sync_repo import (
            backfill_band_ledger_photos_from_market_posts,
            cleanup_ghost_bunjang_sold_skus,
            deduplicate_historical_sale_records,
        )

        cleanup_ghost_bunjang_sold_skus(db)
        deduplicate_historical_sale_records(db)
        backfill_band_ledger_photos_from_market_posts(db)
    except Exception:
        pass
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
                owned_hosts = (
                    ("seller.bunjang.co.kr", "m.bunjang.co.kr")
                    if channel == ChannelCode.BUNJANG
                    else ()
                )
                transport = WebCDPTransport(
                    channel_name=channel.value,
                    account_id=account_id,
                    target_url=url,
                    owned_hosts=owned_hosts,
                    profile_root=(
                        storage.app_root / "band" / account_id
                        if channel == ChannelCode.BAND
                        else storage.app_root / "profiles" / channel.value / account_id
                    ),
                    forensics_root=storage.forensics_root,
                )
                if channel == ChannelCode.BUNJANG:
                    from nnos.channels.bunjang.selectors import BUNJANG_ROLE_URLS

                    transport.register_role_tabs(BUNJANG_ROLE_URLS)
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
        dispatcher = OutboxDispatcher(uow, outbox, registry, sleep_guard, storage=storage)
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
        secure_store = SecureStore(
            default_secure_store_path(storage),
            fallback_path=shared_secrets_path,
        )
        remote_hub_delegated = (
            str(secure_store.get("remote_hub_enabled") or "").strip().lower()
            in {"1", "true", "yes", "on"}
            or os.getenv("NNOS_SERVER_FIRST", "").strip().lower() in {"1", "true", "yes"}
        )
        if not remote_hub_delegated:
            sleep_guard.register_hook(
                PowerEvent.RESUMED_FROM_SLEEP,
                lambda: scheduler.run_catchup_cycle(PowerEvent.RESUMED_FROM_SLEEP),
                name="wake_catchup_scheduler",
            )
        stored_background_mode = secure_store.get("chrome_background_mode") == "true"
        for transport in registry.transports():
            if isinstance(transport, WebCDPTransport):
                transport.set_background_mode(stored_background_mode)
        api_key = (
            os.environ.get("OPENROUTER_API_KEY", "").strip()
            or secure_store.get("openrouter_api_key")
        )
        openrouter = (
            OpenRouterClient(
                api_key=api_key,
                governor=budget,
                grouping_cache_repo=GroupingCacheRepository(db),
            )
            if api_key
            else None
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
        market_warehouse = MarketWarehouseRepository(db)
        market_price_client = BunjangMarketPriceClient(
            warehouse_repository=market_warehouse
        )
        market_harvester = MarketWarehouseHarvester(
            db,
            BunjangMarketPriceClient(
                warehouse_repository=market_warehouse,
                request_interval_seconds=1.5,
            ),
            market_warehouse,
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
            secure_store=secure_store,
            store_id=store_id,
            lookbook_client=OpenRouterLookbookClient(api_key) if api_key else None,
            studio_background_preset=secure_store.get("studio_background_preset") or "AUTO",
            studio_watermark=(
                False
                if force_disable_watermark
                else secure_store.get("studio_watermark") != "false"
            ),
            plain_description=plain_description,
            chrome_background_mode=(
                stored_background_mode
            ),
            force_disable_watermark=force_disable_watermark,
            fal_vton_backend=fal_backend,
            use_local_siglip=use_local_siglip,
            bunjang_price_client=market_price_client,
            market_warehouse_repository=market_warehouse,
            market_warehouse_harvester=market_harvester,
        )
    except BaseException:
        if gpu is not None:
            gpu.shutdown(wait=True)
        db.close()
        raise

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
    'CatVTONPlugin',
    'ChannelAdapter',
    'ChannelCode',
    'ChannelListing',
    'ChannelRegistry',
    'CheckpointRepository',
    'CrossChannelLock',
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
    'LedgerBackupResult',
    'LedgerBackupService',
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
    'NnosRuntime',
    'OpenRouterClient',
    'OpenRouterLookbookClient',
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
    'SaleRecoveryItem',
    'SaleRecoverySummary',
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
    'build_runtime',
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
    'stage_upload_bundle',
    'standard_media_sort_orders',
    'studio_shadow_original_map',
    'tempfile',
    'timedelta',
]
