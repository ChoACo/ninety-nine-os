"""Thin bridge from the Ninety-Nine OS ledger to the shell's verified BAND engine."""

from __future__ import annotations

import hashlib
import logging
import shutil
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from nnos.channels.band.post_content import band_post_body
from nnos.channels.band.shell_band.band_accounts import BandAccounts
from nnos.channels.band.shell_band.band_batch import BandBatch
from nnos.channels.band.shell_band.band_inventory import BandInventoryStore
from nnos.channels.band.shell_band.band_jobs import BandJob
from nnos.channels.band.shell_band.band_permission import set_band_comment_permission
from nnos.channels.band.shell_band.band_publisher import BandPublisher
from nnos.channels.band.shell_band.band_sold_scanner import BandSoldScanner
from nnos.channels.band.shell_band.band_winner_mention import (
    WinnerMentionResult,
    WinnerMentionTarget,
    assert_damine_leader_scope,
    post_winner_mention_comment,
    post_winner_mentions_batch,
)
from nnos.channels.band.staging_media import BandStagingMedia, cleanup_staging_for_paths
from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.domain.entities import KST
from nnos.domain.enums import BandRotationStatus, ChannelCode, ListingStatus
from nnos.domain.media_order import effective_media
from nnos.intelligence.band_disposal_selector import BandDisposalSelector
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import DuplicateMediaError, SkuRepository
from nnos.media.working_master import _is_within

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int, str], None]
_PHOTO_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})


class ShellBandBridge:
    """Run shell BAND logins, reservation publishing and comment scans for OS data."""

    def __init__(
        self,
        storage: StorageConfig,
        db: LedgerDatabase,
        channel_registry: Any | None = None,
        *,
        accounts_store: BandAccounts | None = None,
        batch_factory: Callable[..., Any] = BandBatch,
        publisher_factory: Callable[[Any], Any] = BandPublisher,
        staging_factory: Callable[[StorageConfig, Any], BandStagingMedia] = BandStagingMedia,
        background_mode: bool = False,
    ) -> None:
        self.storage = storage
        self.db = db
        self.channel_registry = channel_registry
        self.accounts_store = accounts_store or BandAccounts(storage.app_root / "band")
        self._batch_factory = batch_factory
        self._publisher_factory = publisher_factory
        self._staging_factory = staging_factory
        self._background_mode = bool(background_mode)

    @staticmethod
    def _account_id(account_slot: int) -> str:
        if account_slot not in (1, 2):
            raise ValueError("네이버밴드 계정 슬롯은 1 또는 2여야 합니다.")
        return "default" if account_slot == 1 else "slot2"

    def open_account_login(self, account_slot: int) -> str:
        """Open the same isolated shell profile later used by BandBatch."""
        account_id = self._account_id(account_slot)
        account = next(
            (item for item in self.accounts_store.load() if item.id == account_id), None
        )
        if account is None:
            raise RuntimeError(f"밴드 계정 프로필을 찾을 수 없습니다: {account_id}")
        session = self.accounts_store.session(account)
        if session.status().get("connected"):
            session.close()
        state = session.open(background=False)
        if not state.get("connected"):
            raise RuntimeError("밴드 전용 Chrome 연결을 확인하지 못했습니다.")
        return f"네이버밴드 계정 {account_slot} 전용 로그인 창 열림"

    def publish_cashflow_reservations(
        self,
        reservations: Sequence[Mapping[str, Any]],
        *,
        progress_callback: ProgressCallback | None = None,
        background: bool | None = None,
    ) -> dict[str, Any]:
        """Publish already-ledgered cashflow reservations through the shell batch engine."""
        from nnos.channels.band.shell_band.band_jobs import BandJob

        selected = [dict(item) for item in reservations[:60]]
        if not selected:
            return {"queued_count": 0, "failed_count": 0, "succeeded_sku_ids": ()}
        bunjang_transport = None
        if self.channel_registry is not None:
            try:
                bunjang_transport = self.channel_registry.get(
                    ChannelCode.BUNJANG, "default"
                ).transport
            except Exception:
                bunjang_transport = None
        staging = (
            self._staging_factory(self.storage, bunjang_transport)
            if bunjang_transport is not None
            else None
        )
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        rotations = BandRotationRepository(self.db)
        jobs: list[BandJob] = []
        staged_paths: list[Path] = []
        failed: list[dict[str, str]] = []
        succeeded_accounts: set[str] = set()
        total_selected = len(selected)
        for index, item in enumerate(selected, start=1):
            sku_id = str(item.get("sku_id") or "")
            if progress_callback is not None:
                title_hint = str(item.get("title") or sku_id)[:24]
                progress_callback(
                    index,
                    total_selected,
                    f"밴드 사진 준비 중 ({index}/{total_selected}) · {title_hint}",
                )
            try:
                sku = skus.get_sku(sku_id)
                listing_id = str(item.get("listing_id") or "")
                if sku is None:
                    raise ValueError("예약할 SKU를 원장에서 찾을 수 없습니다.")
                self._last_photo_source = ""
                photos, folder = self._photos_for_sku(
                    sku_id, sku.attributes, listings, staging
                )
                staged_paths.extend(photos)
                if progress_callback is not None:
                    title_hint = str(item.get("title") or sku_id)[:24]
                    src_label = (
                        "번장 사진 최초 캐싱 완료"
                        if getattr(self, "_last_photo_source", "") == "bunjang_cached"
                        else "로컬 서버 사진 사용"
                    )
                    progress_callback(
                        index,
                        total_selected,
                        f"{src_label} ({index}/{total_selected}) · {title_hint}",
                    )
                job = BandJob(
                    photos=[str(path) for path in photos],
                    content=str(item.get("body") or ""),
                    scheduled_at=str(item.get("scheduled_for_kst") or ""),
                    brand=sku.brand,
                    size=sku.size,
                    category=sku.category,
                    audience=_audience_label(sku.gender_target.value),
                    price=int(item.get("price_krw") or 0),
                    catalog_data={
                        "nnos_sku_id": sku_id,
                        "cashflow_listing_id": listing_id,
                        "cashflow_channel_payload": (
                            dict(item.get("channel_payload"))
                            if isinstance(item.get("channel_payload"), dict)
                            else {}
                        ),
                    },
                )
                if folder is not None:
                    self._assert_staged_paths(photos)
                jobs.append(job)
            except Exception as exc:
                failed.append({"sku_id": sku_id, "error": f"{type(exc).__name__}: {exc}"})
        if not jobs:
            self._cleanup_staging(staging, staged_paths)
            return {"queued_count": 0, "failed_count": len(failed), "failed": failed}

        requested_account_ids = {
            str(item.get("account_id") or "").strip()
            for item in selected
            if str(item.get("account_id") or "").strip()
        }
        allowed_account_ids = (
            requested_account_ids & {"default", "slot2"}
            if requested_account_ids
            else {"default", "slot2"}
        ) or {"default"}
        accounts = [
            account for account in self.accounts_store.load()
            if account.enabled and account.id in allowed_account_ids
        ]
        accounts.sort(key=lambda account: 0 if account.id == "default" else 1)
        if not accounts:
            self._cleanup_staging(staging, staged_paths)
            message = "활성화된 네이버밴드 계정(계정1/계정2)이 없습니다."
            failed.extend(
                {"sku_id": str(job.catalog_data.get("nnos_sku_id") or ""), "error": message}
                for job in jobs
            )
            return {"queued_count": 0, "failed_count": len(failed), "failed": failed}

        band_root = self.storage.app_root / "band"
        journal = band_root / "jobs.json"
        inventory = BandInventoryStore(band_root / "band_inventory.json")
        inventory.sync_from_jobs(jobs)
        succeeded: list[str] = []
        messages: list[str] = []
        bridge = self

        class LedgerPublisher:
            def __init__(self, session: Any) -> None:
                self.publisher = bridge._publisher_factory(session)

            def run(self, queued_jobs: list[BandJob], **kwargs: Any) -> dict[str, Any]:
                shell_callback = kwargs.get("on_completed")

                def on_completed(job: BandJob) -> None:
                    if callable(shell_callback):
                        shell_callback(job)
                    if job.status != "완료":
                        return
                    sku_id = str(job.catalog_data.get("nnos_sku_id") or "")
                    listing_id = str(job.catalog_data.get("cashflow_listing_id") or "")
                    if not sku_id:
                        raise RuntimeError("밴드 예약 원장 연결 SKU 키를 찾을 수 없습니다.")
                    remote_key = str(job.post_key or "").strip()
                    parts = urlsplit(remote_key)
                    remote_url = (
                        remote_key
                        if parts.scheme in {"http", "https"}
                        and (parts.hostname or "").casefold() in {"band.us", "www.band.us"}
                        else None
                    )
                    current = listings.get_listing(listing_id) if listing_id else None
                    if current is not None:
                        listing_fields = {
                            "account_id": job.account_id or current.account_id,
                            "remote_listing_id": remote_key or None,
                            "remote_url": remote_url,
                            "channel_payload": {
                                **current.channel_payload,
                                "shell_band": True,
                                "cashflow_sale": True,
                            },
                        }
                        if current.listing_status is ListingStatus.DRAFT:
                            listings.transition_listing(
                                listing_id,
                                ListingStatus.RESERVED,
                                expected_from=ListingStatus.DRAFT,
                                remote_listing_id=remote_key or None,
                                remote_url=remote_url,
                            )
                            listings.update_listing(
                                listing_id,
                                account_id=listing_fields["account_id"],
                                channel_payload=listing_fields["channel_payload"],
                            )
                        else:
                            listings.update_listing(listing_id, **listing_fields)
                    else:
                        base_payload = job.catalog_data.get("cashflow_channel_payload")
                        merged_payload = {
                            **(base_payload if isinstance(base_payload, dict) else {}),
                            "price_krw": int(job.price or 0),
                            "scheduled_for_kst": str(job.scheduled_at or ""),
                            "body": str(job.content or ""),
                            "shell_band": True,
                            "cashflow_sale": True,
                        }
                        listings.create_listing(
                            sku_id=sku_id,
                            channel_code=ChannelCode.BAND,
                            account_id=str(job.account_id or "default"),
                            listed_price_krw=int(job.price or 0),
                            listing_status=ListingStatus.RESERVED,
                            remote_listing_id=remote_key or None,
                            remote_url=remote_url,
                            channel_payload=merged_payload,
                        )
                    posted_at = str(job.scheduled_at)
                    account_id = str(job.account_id or "default")
                    next_slot = "slot2" if account_id == "default" else "default"
                    rotation = rotations.get_rotation(sku_id)
                    if rotation is None:
                        rotations.create_rotation(
                            sku_id,
                            rotation_status=BandRotationStatus.SCHEDULED,
                            next_account_slot=next_slot,
                            exposure_count=1,
                            first_posted_at=posted_at,
                            last_posted_at=posted_at,
                        )
                    else:
                        rotations.update_rotation(
                            sku_id,
                            now=posted_at,
                            rotation_status=BandRotationStatus.SCHEDULED,
                            next_account_slot=next_slot,
                            exposure_count=rotation.exposure_count + 1,
                            first_posted_at=rotation.first_posted_at or posted_at,
                            last_posted_at=posted_at,
                        )
                    succeeded.append(sku_id)
                    if job.account_id:
                        succeeded_accounts.add(str(job.account_id))

                kwargs["on_completed"] = on_completed
                result = self.publisher.run(queued_jobs, **kwargs)
                if not isinstance(result, dict):
                    raise TypeError("shell BandPublisher returned a non-dictionary result")
                return cast(dict[str, Any], result)

        try:
            batch = self._batch_factory(
                self.accounts_store, accounts, journal,
                publisher=LedgerPublisher, inventory_store=inventory,
            )

            total_jobs = len(jobs)
            expected_sku_ids = [
                str(job.catalog_data.get("nnos_sku_id") or "")
                for job in jobs
                if str(job.catalog_data.get("nnos_sku_id") or "")
            ]
            if progress_callback is not None:
                progress_callback(
                    0,
                    total_jobs,
                    f"밴드 전용 크롬 연결 및 예약 시작 ({total_jobs}건)...",
                )

            def batch_progress(percent: int) -> None:
                if progress_callback is not None:
                    current = min(total_jobs, percent * total_jobs // 100)
                    progress_callback(
                        current,
                        total_jobs,
                        f"밴드 예약 발행 중 ({current}/{total_jobs})...",
                    )

            def batch_log(message: str) -> None:
                text = str(message or "").strip()
                if text and progress_callback is not None:
                    progress_callback(len(succeeded), total_jobs, text)

            batch_result = batch.run(
                jobs,
                submit=True,
                progress_callback=batch_progress if progress_callback is not None else None,
                log_callback=batch_log if progress_callback is not None else None,
                background=(
                    bool(getattr(self, "_background_mode", False))
                    if background is None
                    else bool(background)
                ),
            )
            messages.extend(str(item) for item in batch_result.get("messages", ()))
            result_jobs = batch_result.get("jobs", jobs)
            succeeded_set = set(succeeded)
            failed_sku_ids = {str(item.get("sku_id") or "") for item in failed}
            fallback_reason = (
                " / ".join(messages[:2])
                if messages
                else "밴드 예약이 완료되지 않았습니다. 전용 크롬 로그인·예약 한도를 확인해 주세요."
            )
            for job in result_jobs if isinstance(result_jobs, list) else jobs:
                job_sku_id = str(job.catalog_data.get("nnos_sku_id") or "")
                if job.status == "완료" or job_sku_id in succeeded_set:
                    continue
                if job_sku_id not in failed_sku_ids:
                    failed.append({
                        "sku_id": job_sku_id,
                        "error": job.detail or fallback_reason,
                    })
                    if job_sku_id:
                        failed_sku_ids.add(job_sku_id)
            for expected_sku_id in expected_sku_ids:
                if (
                    expected_sku_id not in succeeded_set
                    and expected_sku_id not in failed_sku_ids
                ):
                    failed.append({
                        "sku_id": expected_sku_id,
                        "error": fallback_reason,
                    })
                    failed_sku_ids.add(expected_sku_id)
        finally:
            self._cleanup_staging(staging, staged_paths)
        return {
            "queued_count": len(succeeded),
            "failed_count": len(failed),
            "succeeded_sku_ids": tuple(succeeded),
            "failed": failed,
            "messages": messages,
            "account_order": ("default", "slot2"),
            "succeeded_accounts": tuple(sorted(succeeded_accounts)),
        }

    def set_comment_permission(
        self,
        target_label: str,
        *,
        account_id: str = "default",
        background: bool | None = None,
        execute_at_kst: datetime | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Change one account's band-wide comment-writing permission."""
        account = next(
            (item for item in self.accounts_store.load() if item.id == account_id), None
        )
        if account is None:
            raise RuntimeError(f"밴드 계정 프로필을 찾을 수 없습니다: {account_id}")
        session = self.accounts_store.session(account)
        return set_band_comment_permission(
            session,
            target_label,
            background=(
                bool(getattr(self, "_background_mode", False))
                if background is None
                else bool(background)
            ),
            execute_at_kst=execute_at_kst,
            progress_callback=progress_callback,
        )

    def post_winner_mentions(
        self,
        targets: Sequence[WinnerMentionTarget],
        *,
        store_profile_id: str,
        account_id: str = "default",
        background: bool | None = None,
    ) -> tuple[WinnerMentionResult, ...]:
        """Post winner comments using only the guarded account's isolated profile."""
        assert_damine_leader_scope(store_profile_id, account_id)
        use_background = (
            bool(getattr(self, "_background_mode", False))
            if background is None
            else bool(background)
        )
        if not targets:
            return post_winner_mentions_batch(
                targets,
                store_profile_id=store_profile_id,
                account_id=account_id,
                background=use_background,
            )

        from nnos.channels.band.shell_band.band_session import (
            DEFAULT_BAND_URL,
            acquire_band_page,
        )

        account = next(
            (item for item in self.accounts_store.load() if item.id == account_id), None
        )
        if account is None:
            raise RuntimeError(f"밴드 계정 프로필을 찾을 수 없습니다: {account_id}")
        session = self.accounts_store.session(account)
        state = session.open(background=use_background)
        if not state.get("connected"):
            raise RuntimeError("밴드 전용 Chrome 연결을 확인하지 못했습니다.")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            try:
                page = acquire_band_page(browser.contexts[0], DEFAULT_BAND_URL)
                page.set_default_timeout(15_000)
                return post_winner_mentions_batch(
                    targets,
                    store_profile_id=store_profile_id,
                    account_id=account_id,
                    page_poster=lambda target: post_winner_mention_comment(page, target),
                    background=use_background,
                )
            finally:
                browser.close()

    def account_status(self, account_slot: int) -> str:
        """Report the live BAND session or persisted profile-cookie status."""
        account_id = self._account_id(account_slot)
        account = next(
            (item for item in self.accounts_store.load() if item.id == account_id), None
        )
        if account is None:
            return "로그인 필요"
        session = self.accounts_store.session(account)
        live_status = session.status()
        profile = session.profile
        has_cookies = any(
            path.is_file()
            for path in (
                profile / "Default" / "Network" / "Cookies",
                profile / "Default" / "Cookies",
            )
        )
        timestamp = SecureStore(default_secure_store_path(self.storage)).get(
            f"session_verified:band:{account_id}"
        )
        if live_status.get("connected"):
            if live_status.get("auth_wall") or account.logged_in is False:
                return "로그인 필요 (인증 화면 대기)"
            if timestamp or account.logged_in is True or live_status.get("logged_in_page"):
                return "로그인됨 · 전용 Chrome 실행 중"
            return "로그인 미확인 (전용 Chrome 대기)"
        if timestamp and has_cookies:
            return f"대기 중 (세션 유효 · {timestamp})"
        if account.logged_in is True and has_cookies:
            return "대기 중 (세션 유효)"
        if has_cookies and account.logged_in is not False:
            return "대기 중 (세션 유효)"
        return "로그인 필요"

    def publish_disposal_batch(
        self,
        starting_prices: Mapping[str, int],
        *,
        now_kst: datetime | None = None,
        progress_callback: ProgressCallback | None = None,
        background: bool | None = None,
    ) -> dict[str, object]:
        """Stage selected SKU photos, submit verified shell reservations, then commit SSOT."""
        if not starting_prices:
            return {
                "queued_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "scheduled_for_kst": None,
                "job_ids": (),
            }

        recommendation = BandDisposalSelector(self.db, clock=now_kst).recommend()
        candidates = {item.sku_id: item for item in recommendation.candidates}
        unknown = sorted(set(starting_prices) - set(candidates))
        if unknown:
            raise ValueError(
                "밴드 처분 대상에서 제외되었거나 최신 추천에 없는 상품: "
                + ", ".join(unknown)
            )

        bunjang_transport = None
        if self.channel_registry is not None:
            bunjang_adapter = self.channel_registry.get(ChannelCode.BUNJANG, "default")
            bunjang_transport = bunjang_adapter.transport
        staging = (
            self._staging_factory(self.storage, bunjang_transport)
            if bunjang_transport is not None
            else None
        )

        jobs: list[BandJob] = []
        staged_paths: list[Path] = []
        failed: list[dict[str, str]] = []
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        first_schedule: str | None = None

        for index, (sku_id, price) in enumerate(starting_prices.items(), start=1):
            candidate = candidates[sku_id]
            try:
                minimum, maximum = _disposal_price_range(candidate.sku.gender_target.value)
                if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
                    raise ValueError("경매 시작가는 양의 정수 KRW여야 합니다.")
                if not minimum <= price <= maximum:
                    raise ValueError(
                        f"경매 시작가는 {minimum:,}~{maximum:,}원이어야 합니다."
                    )
                sku = skus.get_sku(sku_id)
                if sku is None:
                    raise ValueError("원장에서 상품을 찾을 수 없습니다.")
                if sku.state.value in {"SOLD", "LIQUIDATED"}:
                    raise ValueError("판매 또는 폐기 완료 상품은 밴드 예약할 수 없습니다.")
                photos, folder = self._photos_for_sku(sku_id, sku.attributes, listings, staging)
                staged_paths.extend(photos)
                when_text = candidate.scheduled_for_kst
                if not when_text:
                    raise ValueError("예정 예약 시각을 확인할 수 없습니다.")
                when = datetime.fromisoformat(when_text).astimezone(KST)
                if when.minute % 10 != 0:
                    raise ValueError(
                        "shell 예약 엔진은 10분 단위 예약만 지원합니다. 추천 일정을 확인하세요."
                    )
                first_schedule = first_schedule or when.isoformat(timespec="seconds")
                body = band_post_body(sku, price)
                catalog_data = {"nnos_sku_id": sku.sku_id}
                jobs.append(
                    BandJob(
                        photos=[str(path) for path in photos],
                        content=body,
                        scheduled_at=when.isoformat(timespec="seconds"),
                        brand=sku.brand,
                        size=sku.size,
                        category=sku.category,
                        audience=_audience_label(sku.gender_target.value),
                        price=price,
                        catalog_data=catalog_data,
                    )
                )
                if folder is not None:
                    self._assert_staged_paths(photos)
            except Exception as exc:
                failed.append({"sku_id": sku_id, "error": f"{type(exc).__name__}: {exc}"})
            if progress_callback is not None:
                progress_callback(index, len(starting_prices), "밴드 사진 준비 중...")

        if not jobs:
            self._cleanup_staging(staging, staged_paths)
            return {
                "queued_count": 0,
                "failed_count": len(failed),
                "skipped_count": 0,
                "scheduled_for_kst": first_schedule,
                "job_ids": (),
                "failed": failed,
            }

        band_root = self.storage.app_root / "band"
        journal = band_root / "jobs.json"
        inventory = BandInventoryStore(band_root / "band_inventory.json")
        inventory.sync_from_jobs(jobs)
        succeeded_sku_ids: list[str] = []

        def record_success(job: BandJob) -> None:
            if job.status != "완료":
                return
            sku_id = str(job.catalog_data.get("nnos_sku_id") or "")
            if not sku_id:
                raise RuntimeError("예약 완료 작업에서 OS SKU ID를 찾을 수 없습니다.")
            self._record_reservation(job, sku_id)
            succeeded_sku_ids.append(sku_id)

        bridge = self

        class LedgerPublisher:
            def __init__(self, session: Any) -> None:
                self._publisher = bridge._publisher_factory(session)

            def run(self, queued_jobs: list[BandJob], **kwargs: Any) -> dict[str, Any]:
                shell_callback = kwargs.get("on_completed")

                def on_completed(job: BandJob) -> None:
                    if callable(shell_callback):
                        shell_callback(job)
                    record_success(job)

                kwargs["on_completed"] = on_completed
                result = self._publisher.run(queued_jobs, **kwargs)
                if not isinstance(result, dict):
                    raise TypeError("shell BandPublisher returned a non-dictionary result")
                return cast(dict[str, Any], result)

        try:
            accounts = self.accounts_store.load()
            batch = self._batch_factory(
                self.accounts_store,
                accounts,
                journal,
                publisher=LedgerPublisher,
                inventory_store=inventory,
            )

            def batch_progress(percent: int) -> None:
                if progress_callback is not None:
                    current = min(len(jobs), max(0, (percent * len(jobs)) // 100))
                    progress_callback(current, len(jobs), "밴드 예약 발행 중...")

            result = batch.run(
                jobs,
                submit=True,
                progress_callback=batch_progress if progress_callback is not None else None,
                background=(
                    bool(getattr(self, "_background_mode", False))
                    if background is None
                    else bool(background)
                ),
            )
            result_jobs = result.get("jobs", jobs)
            succeeded_accounts: set[str] = set()
            for job in result_jobs if isinstance(result_jobs, list) else jobs:
                if job.status == "실패":
                    failed.append(
                        {
                            "sku_id": str(job.catalog_data.get("nnos_sku_id") or ""),
                            "error": job.detail or "예약 발행에 실패했습니다.",
                        }
                    )
                elif job.status == "확인 필요":
                    failed.append(
                        {
                            "sku_id": str(job.catalog_data.get("nnos_sku_id") or ""),
                            "error": job.detail or "예약 결과 확인이 필요합니다.",
                        }
                    )
                elif job.status == "완료" and job.account_id:
                    succeeded_accounts.add(str(job.account_id))
        finally:
            self._cleanup_staging(staging, staged_paths)

        return {
            "queued_count": len(succeeded_sku_ids),
            "failed_count": len(failed),
            "skipped_count": len(starting_prices) - len(jobs),
            "scheduled_for_kst": first_schedule,
            "job_ids": tuple(job.id for job in jobs),
            "succeeded_sku_ids": tuple(succeeded_sku_ids),
            "failed": failed,
            "succeeded_accounts": tuple(sorted(succeeded_accounts)),
        }

    def scan_and_mark_sold(
        self,
        sold_sku_ids: Sequence[str] | None = None,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
        log_callback: Callable[[str], None] | None = None,
        background: bool | None = None,
    ) -> dict[str, object]:
        """Run the shell own-post/comment scanner and sync recognized OS rotations."""
        root = self.storage.app_root / "band"
        accounts = self.accounts_store.load()
        inventory = BandInventoryStore(root / "band_inventory.json")
        scanner = BandSoldScanner(self.accounts_store, inventory)
        report = scanner.scan(
            accounts,
            progress_callback=(
                None
                if progress_callback is None
                else lambda value: progress_callback(value, 100, "밴드 판매완료 스캔 중...")
            ),
            log_callback=log_callback,
            jobs_path=root / "jobs.json",
            background=(
                bool(getattr(self, "_background_mode", False))
                if background is None
                else bool(background)
            ),
        )

        allowed = None if sold_sku_ids is None else {str(value) for value in sold_sku_ids}
        marked: list[str] = []
        rotations = BandRotationRepository(self.db)
        for item_uid in report.get("newly_sold_uids", []):
            item = inventory.get(str(item_uid))
            catalog = item.snapshot.get("catalog_data", {}) if item is not None else {}
            sku_id = str(catalog.get("nnos_sku_id") or "") if isinstance(catalog, dict) else ""
            if not sku_id or (allowed is not None and sku_id not in allowed):
                continue
            if rotations.get_rotation(sku_id) is not None:
                rotations.update_rotation(
                    sku_id,
                    rotation_status=BandRotationStatus.SOLD,
                )
            marked.append(sku_id)

        listings = ListingRepository(self.db)
        for item in inventory.all_items():
            catalog = item.snapshot.get("catalog_data", {})
            sku_id = str(catalog.get("nnos_sku_id") or "") if isinstance(catalog, dict) else ""
            if not sku_id or not item.post_urls:
                continue
            canonical_url = item.post_urls[-1]
            for listing in listings.list_for_sku(sku_id):
                if (
                    listing.channel_code == ChannelCode.BAND
                    and not listing.remote_url
                    and listing.listing_status in {ListingStatus.ACTIVE, ListingStatus.RESERVED}
                ):
                    listings.update_listing(listing.listing_id, remote_url=canonical_url)

        return {**report, "marked_sku_ids": tuple(marked)}

    def _photos_for_sku(
        self,
        sku_id: str,
        attributes: Mapping[str, object],
        listings: ListingRepository,
        staging: BandStagingMedia | None,
        *,
        skus: SkuRepository | None = None,
    ) -> tuple[tuple[Path, ...], Path | None]:
        stage_root = (self.storage.app_root / ".band_staging").resolve(strict=False)
        listing_rows = listings.list_for_sku(sku_id)
        bunjang_listing = next(
            (
                item
                for item in listing_rows
                if item.channel_code == ChannelCode.BUNJANG
                and item.remote_listing_id
            ),
            None,
        )
        pid = str(
            (bunjang_listing.remote_listing_id if bunjang_listing is not None else "")
            or attributes.get("bunjang_pid")
            or ""
        ).strip()
        for folder_name in dict.fromkeys((sku_id, pid)):
            if not folder_name or any(char in folder_name for char in "\\/:\x00"):
                continue
            existing_folder = (stage_root / folder_name).resolve(strict=False)
            if _is_within(existing_folder, stage_root) and existing_folder.is_dir():
                existing = self._list_stage_photos(existing_folder)
                if 3 <= len(existing) <= 10:
                    self._assert_staged_paths(existing)
                    self._last_photo_source = "local"
                    return existing, existing_folder

        local_staged = self._stage_local_sku_media(
            sku_id, stage_root, skus=skus
        )
        if local_staged is not None:
            self._last_photo_source = "local"
            return local_staged

        if staging is None:
            raise ValueError(
                "밴드 사진 준비를 위한 로컬 사진(3장 이상) 또는 번개장터 채널 연결이 없습니다."
            )
        if not pid.isdigit():
            raise ValueError("번개장터 원격 상품 PID를 찾을 수 없습니다.")
        generated_folder = (stage_root / pid).resolve(strict=False)
        try:
            folder, paths = staging.stage(sku_id=sku_id, pid=pid)
        except Exception:
            if (
                generated_folder.parent == stage_root
                and _is_within(generated_folder, stage_root)
                and generated_folder.exists()
            ):
                try:
                    staging.cleanup(generated_folder)
                except Exception:
                    logger.warning("Partial BAND staging cleanup was refused", exc_info=True)
            raise
        resolved = tuple(Path(path).resolve(strict=False) for path in paths)
        self._assert_staged_paths(resolved)
        if not 3 <= len(resolved) <= 10:
            raise ValueError("밴드 예약 사진은 3~10장이 필요합니다.")
        self._persist_staged_photos_to_vault(sku_id, resolved, skus=skus)
        self._last_photo_source = "bunjang_cached"
        return resolved, folder

    def _persist_staged_photos_to_vault(
        self,
        sku_id: str,
        staged_paths: Sequence[Path],
        *,
        skus: SkuRepository | None = None,
    ) -> int:
        """Persist newly scraped Bunjang photos into media_vault & sku_media."""
        if not sku_id or not staged_paths:
            return 0
        try:
            vault_dir = getattr(self.storage, "media_vault_dir", None)
            if vault_dir is None:
                vault_dir = Path(self.storage.app_root) / "media_vault"
            vault_dir = Path(vault_dir).resolve(strict=False)
            vault_dir.mkdir(parents=True, exist_ok=True)
            repo = skus or SkuRepository(self.db)
            existing_rows = repo.list_media(sku_id)
            existing_hashes = {
                str(row.original_sha256)
                for row in existing_rows
                if getattr(row, "original_sha256", None)
            }
            next_order = max((int(row.sort_order) for row in existing_rows), default=-1) + 1
            has_primary = any(bool(row.is_primary) for row in existing_rows)
            saved = 0
            safe_sku = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in sku_id)
            for src in staged_paths[:10]:
                src_path = Path(src).resolve(strict=False)
                if not src_path.is_file() or src_path.suffix.casefold() not in _PHOTO_SUFFIXES:
                    continue
                digest = hashlib.sha256(src_path.read_bytes()).hexdigest()
                if digest in existing_hashes:
                    continue
                fname = f"band_{safe_sku}_{digest[:12]}{src_path.suffix.casefold()}"
                dest = (vault_dir / fname).resolve(strict=False)
                if not dest.is_file():
                    shutil.copy2(src_path, dest)
                try:
                    repo.add_media(
                        sku_id=sku_id,
                        original_path=str(dest),
                        original_sha256=digest,
                        sort_order=next_order,
                        is_primary=not has_primary,
                    )
                except DuplicateMediaError:
                    existing_hashes.add(digest)
                    continue
                existing_hashes.add(digest)
                next_order += 1
                has_primary = True
                saved += 1
            return saved
        except Exception as exc:
            logger.debug(
                "Ignored %s persisting Band photos to media_vault: %s",
                type(exc).__name__,
                exc,
            )
            return 0

    def _stage_local_sku_media(
        self,
        sku_id: str,
        stage_root: Path,
        *,
        skus: SkuRepository | None = None,
    ) -> tuple[tuple[Path, ...], Path] | None:
        """Copy 3..10 local OS SKU photos into isolated ``.band_staging/{sku_id}``."""
        if not sku_id or any(char in sku_id for char in "\\/:\x00"):
            return None
        repo = skus or SkuRepository(self.db)
        try:
            media_rows = effective_media(repo.list_media(sku_id))
        except Exception:
            return None
        from nnos.hub.media_proxy import resolve_safe_media_path

        allowed_roots = [
            root
            for root in (
                getattr(self.storage, "app_root", None),
                getattr(self.storage, "hot_media_root", None),
                getattr(self.storage, "cold_archive_root", None),
            )
            if root is not None
        ]
        local_sources: list[Path] = []
        seen_paths: set[Path] = set()
        for media in media_rows:
            for raw in (media.studio_path, media.original_path):
                if not raw:
                    continue
                candidate = Path(raw).expanduser().resolve(strict=False)
                if not candidate.is_file() and allowed_roots:
                    rebased = resolve_safe_media_path(str(raw), allowed_roots)
                    if rebased is not None:
                        candidate = rebased
                if (
                    candidate in seen_paths
                    or not candidate.is_file()
                    or candidate.suffix.casefold() not in _PHOTO_SUFFIXES
                ):
                    continue
                seen_paths.add(candidate)
                local_sources.append(candidate)
                break
            if len(local_sources) >= 10:
                break
        if len(local_sources) < 3:
            return None
        target_folder = (stage_root / sku_id).resolve(strict=False)
        if target_folder.parent != stage_root or not _is_within(target_folder, stage_root):
            return None
        target_folder.mkdir(parents=True, exist_ok=True)
        copied: list[Path] = []
        for idx, source in enumerate(local_sources[:10], start=1):
            suffix = source.suffix.casefold()
            dest = (target_folder / f"{idx:02d}{suffix}").resolve(strict=False)
            if not dest.is_file():
                shutil.copy2(source, dest)
            copied.append(dest)
        resolved = tuple(copied)
        self._assert_staged_paths(resolved)
        return resolved, target_folder

    def _assert_staged_paths(self, paths: Sequence[Path]) -> None:
        root = (self.storage.app_root / ".band_staging").resolve(strict=False)
        for raw_path in paths:
            path = Path(raw_path).resolve(strict=False)
            if not _is_within(path, root) or path == root:
                raise ValueError(f"밴드 예약 사진이 격리된 스태이징 폴더 밖에 있습니다: {path}")
            if not path.is_file() or path.suffix.casefold() not in _PHOTO_SUFFIXES:
                raise ValueError(f"밴드 예약 사진을 찾을 수 없거나 지원하지 않습니다: {path.name}")

    def _cleanup_staging(
        self, staging: BandStagingMedia | None, paths: Sequence[Path]
    ) -> None:
        if not paths:
            return
        folders: dict[Path, list[Path]] = {}
        for photo in paths:
            folders.setdefault(photo.parent, []).append(photo)
        if staging is not None:
            for folder_paths in folders.values():
                try:
                    cleanup_staging_for_paths(staging, tuple(folder_paths))
                except Exception:
                    logger.warning("BAND staging cleanup was refused", exc_info=True)
            return
        root = (self.storage.app_root / ".band_staging").resolve(strict=False)
        for folder in folders:
            target = Path(folder).expanduser().resolve(strict=False)
            if (
                target != root
                and target.parent == root
                and _is_within(target, root)
                and target.exists()
            ):
                try:
                    shutil.rmtree(target)
                except Exception:
                    logger.warning("Local BAND staging cleanup failed", exc_info=True)

    @staticmethod
    def _list_stage_photos(folder: Path) -> tuple[Path, ...]:
        return tuple(
            sorted(
                (
                    path.resolve(strict=False)
                    for path in folder.iterdir()
                    if path.is_file() and path.suffix.casefold() in _PHOTO_SUFFIXES
                ),
                key=lambda path: path.name.casefold(),
            )
        )

    def _record_reservation(self, job: BandJob, sku_id: str) -> None:
        when = datetime.fromisoformat(job.scheduled_at).astimezone(KST)
        remote_key = str(job.post_key or "").strip()
        parts = urlsplit(remote_key)
        remote_url = (
            remote_key
            if parts.scheme in {"http", "https"}
            and (parts.hostname or "").casefold() in {"band.us", "www.band.us"}
            else None
        )
        body = job.content
        lines = body.splitlines()
        payload: dict[str, Any] = {
            "title": lines[0] if lines else body,
            "body": body,
            "price_krw": job.price,
            "scheduled_for_kst": when.isoformat(timespec="seconds"),
            "media_paths": list(job.photos),
            "disposal_sale": True,
            "shell_band": True,
        }
        listings = ListingRepository(self.db)
        rotations = BandRotationRepository(self.db)
        skus = SkuRepository(self.db)
        existing = [
            item
            for item in listings.list_for_sku(sku_id)
            if item.channel_code == ChannelCode.BAND
            and item.account_id == (job.account_id or "default")
            and item.listing_status in {ListingStatus.ACTIVE, ListingStatus.RESERVED}
        ]
        if existing:
            raise ValueError(
                f"이미 밴드 노출 중인 상품이라 중복 원장 기록을 차단했습니다: {sku_id}"
            )

        rotation = rotations.get_rotation(sku_id)
        posted_at = when.isoformat(timespec="seconds")
        cooldown = (when + timedelta(days=14)).isoformat(timespec="seconds")
        next_account = "slot2" if (job.account_id or "default") == "default" else "default"
        with self.db.write_transaction():
            sku = skus.get_sku(sku_id)
            if sku is None:
                raise ValueError(f"원장에서 상품을 찾을 수 없습니다: {sku_id}")
            skus.update_sku(
                sku_id,
                expected_lock_version=sku.lock_version,
                band_list_price_krw=job.price,
            )
            listings.create_listing(
                sku_id=sku_id,
                channel_code=ChannelCode.BAND,
                account_id=job.account_id or "default",
                listed_price_krw=job.price,
                listing_status=ListingStatus.RESERVED,
                remote_listing_id=remote_key or None,
                remote_url=remote_url,
                channel_payload=payload,
            )
            if rotation is None:
                rotations.create_rotation(
                    sku_id,
                    rotation_status=BandRotationStatus.SCHEDULED,
                    next_account_slot=next_account,
                    exposure_count=1,
                    first_posted_at=posted_at,
                    last_posted_at=posted_at,
                    cooldown_until_kst=cooldown,
                    expires_at_kst=cooldown,
                    band_body_text=body,
                )
            else:
                rotations.update_rotation(
                    sku_id,
                    rotation_status=BandRotationStatus.SCHEDULED,
                    next_account_slot=next_account,
                    exposure_count=rotation.exposure_count + 1,
                    first_posted_at=rotation.first_posted_at or posted_at,
                    last_posted_at=posted_at,
                    cooldown_until_kst=cooldown,
                    expires_at_kst=cooldown,
                    band_body_text=body,
                )


def _audience_label(value: str) -> str:
    return {"MEN": "남성", "WOMEN": "여성", "KIDS": "아동"}.get(value, "남성")


def _disposal_price_range(gender_target: str) -> tuple[int, int]:
    if gender_target in {"WOMEN", "KIDS"}:
        return 3_000, 7_000
    return 7_000, 10_000


__all__ = ["ShellBandBridge"]
