"""Production composition root for the Ninety-Nine OS runtime."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nnos.budget.governor import BudgetGovernor
from nnos.channels.band.adapter import BandAdapter
from nnos.channels.base import ChannelAdapter
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.fruits.adapter import FruitsAdapter
from nnos.channels.registry import ChannelRegistry
from nnos.config.paths import StorageConfig, apply_model_cache_environment
from nnos.domain.enums import ChannelCode
from nnos.gpu.label_ocr import PaddleLabelOcrEngine
from nnos.gpu.shot_and_rag import EmbeddingRepository, SiglipShotAndRagEngine
from nnos.gpu.worker import LocalGPUWorker
from nnos.intelligence.openrouter_client import OpenRouterClient
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.lifecycle.media_archiver import StorageLifecycleManager
from nnos.orchestrator.catchup_scheduler import WakeCatchUpScheduler
from nnos.orchestrator.cross_channel_lock import CrossChannelLock, OutboxDispatcher
from nnos.orchestrator.intake_pipeline import IntakePipeline
from nnos.transports.sleep_guard import PowerEvent, SleepGuard
from nnos.transports.web_cdp import (
    DEFAULT_BAND_URL,
    DEFAULT_BUNJANG_URL,
    DEFAULT_FRUITS_URL,
    WebCDPTransport,
)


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

    def run_catchup(self, wake_reason: PowerEvent = PowerEvent.COLD_BOOT) -> object:
        return self.catchup_scheduler.run_catchup_cycle(wake_reason)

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
        return self.intake_pipeline.ingest_garment_groups(
            groups,
            sourcing_cost_krw=int(payload.get("sourcing_cost_krw", 0)),
            target_channels=channels,
            enable_studio=bool(payload.get("enable_studio", True)),
            enable_vton=bool(payload.get("enable_vton", False)),
        )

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
    gpu: LocalGPUWorker | None = None
    try:
        uow = LedgerUnitOfWork(db)
        budget = BudgetGovernor(db)
        gpu = LocalGPUWorker()
        gpu.configure_perception_engines(
            perception_engine=SiglipShotAndRagEngine(
                embedding_repository=EmbeddingRepository(db)
            ),
            label_ocr_engine=PaddleLabelOcrEngine(),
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
            archive_hook=lambda: lifecycle.archive_terminal_skus(
                archive_after_days=storage.archive_after_days
            ),
        )
        sleep_guard.register_hook(
            PowerEvent.RESUMED_FROM_SLEEP,
            lambda: scheduler.run_catchup_cycle(PowerEvent.RESUMED_FROM_SLEEP),
            name="wake_catchup_scheduler",
        )
        api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
        openrouter = (
            OpenRouterClient(api_key=api_key, governor=budget) if api_key else None
        )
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
        )
    except BaseException:
        if gpu is not None:
            gpu.shutdown(wait=True)
        db.close()
        raise


__all__ = ["NnosRuntime", "build_runtime"]
