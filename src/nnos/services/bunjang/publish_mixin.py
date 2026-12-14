from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from .. import (
    CONDITION_CODES,
    IMAGE_LIMIT_PER_PRODUCT,
    PRIORITY_PUBLISH,
    Any,
    BunjangAdapter,
    BunjangEditItem,
    BunjangManualBatchExportResult,
    Callable,
    ChannelCode,
    ListingRepository,
    ListingStatus,
    Mapping,
    MutationOutcome,
    OutboxJobStatus,
    OutboxJobType,
    OutboxRepository,
    Path,
    PublishRequest,
    RuntimeServiceMixin,
    Sequence,
    Sku,
    SkuMedia,
    SkuRepository,
    SkuState,
    effective_media,
    logger,
    next_band_schedule,
    normalize_product_title,
    resolve_category_id,
    shutil,
    stage_upload_bundle,
    tempfile,
)
from .common import kst_now


class BunjangPublishMixin(RuntimeServiceMixin):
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
            item.studio_path or item.original_path
            for item in effective_media(repository.list_media(sku_id))
        ]
        if channel_code == ChannelCode.BUNJANG:
            media_paths = media_paths[:IMAGE_LIMIT_PER_PRODUCT]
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
                    Path(item.studio_path or item.original_path)
                    for item in effective_media(repository.list_media(sku_id))[
                        :IMAGE_LIMIT_PER_PRODUCT
                    ]
                )
                if not media_paths or any(not path.is_file() for path in media_paths):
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
                    and isinstance(outcome.channel_payload, Mapping)
                    and outcome.channel_payload.get("bunjang_queue_status") == "QUEUED"
                ):
                    try:
                        with self.db.write_transaction():
                            current = repository.get_sku(sku_id)
                            if current is not None:
                                attrs = dict(current.attributes)
                                attrs["bunjang_queue_status"] = "QUEUED"
                                attrs["bunjang_queued_at"] = str(
                                    outcome.channel_payload.get("bunjang_queued_at")
                                    or kst_now().isoformat()
                                )
                                repository.update_sku(
                                    sku_id,
                                    expected_lock_version=current.lock_version,
                                    attributes=attrs,
                                )
                        succeeded += 1
                    except Exception as exc:
                        failures.append((request.sku.sku_code, f"대기열 기록 실패: {exc}"))
                    continue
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
                            attributes["price_review_required"] = False
                            attributes["price_review_reason"] = ""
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
        self._close_background_bunjang_transport()
        return message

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
            media = repository.list_media(sku_id)
            photos = effective_media(media, preserve_order=True)[:IMAGE_LIMIT_PER_PRODUCT]
            if not photos:
                skipped.append(
                    (sku_label, f"업로드 사진은 1~{IMAGE_LIMIT_PER_PRODUCT}장이어야 합니다.")
                )
                continue
            missing = [
                Path(item.studio_path or item.original_path)
                for item in photos
                if not Path(item.studio_path or item.original_path).is_file()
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
                            media_paths=tuple(
                                Path(item.studio_path or item.original_path)
                                for item in photos
                            ),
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
        skipped_details: list[dict[str, str]] = []
        batches: list[tuple[BunjangAdapter, list[BunjangEditItem]]] = []
        outcomes: dict[str, MutationOutcome | str] = {}
        completed_ids: set[str] = set()
        completed = 0
        step_scale = 4
        total_steps = max(1, len(selected) * step_scale)
        highest_step = 0
        sku_labels: dict[str, str] = {}

        def emit_steps(step_units: int, label: str) -> None:
            nonlocal highest_step
            if progress_callback is None or not selected:
                return
            clamped = min(max(int(step_units), highest_step), total_steps)
            highest_step = clamped
            progress_callback(clamped, total_steps, label)

        if progress_callback is not None and selected:
            emit_steps(0, f"번개장터 수정 준비 · 총 {len(selected):,}벌")

        def report_done(sku_id: str) -> None:
            nonlocal completed
            if sku_id in completed_ids:
                return
            completed_ids.add(sku_id)
            completed += 1
            display = sku_labels.get(sku_id, sku_id)
            emit_steps(
                completed * step_scale,
                f"번개 수정 반영 ({completed:,}/{len(selected):,}벌) · {display}",
            )

        def fail(sku_id: str, detail: str) -> None:
            outcomes[sku_id] = detail
            failed.append({"sku_id": sku_id, "error": detail})

        for sku_id in selected:
            sku = skus.get_sku(sku_id)
            if sku is not None:
                short_title = (sku.title or sku.sku_code).strip()[:28]
                sku_labels[sku_id] = f"{short_title} ({sku.sku_code})" 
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
                source_media = skus.list_media(sku_id)
                media_paths = [
                    Path(item.studio_path or item.original_path)
                    for item in effective_media(source_media)[:IMAGE_LIMIT_PER_PRODUCT]
                ]
            from nnos.domain.bunjang_validator import validate_bunjang_listing

            validation = validate_bunjang_listing(
                title=sku.title,
                price_krw=sku.base_list_price_krw,
                tags=sku.attributes.get("hashtags", ()),
                media_paths=media_paths,
                update_images="images" in dirty_fields,
            )
            if not validation.ok:
                fail(sku_id, f"사전 규격 검증 실패: {validation.summary_text}")
                report_done(sku_id)
                continue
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
                                attributes["price_review_required"] = False
                                attributes["price_review_reason"] = ""
                                channel_payload = dict(item.listing.channel_payload)
                                synced_at = (
                                    outcome.mutated_at or kst_now().isoformat()
                                )
                                if outcome.mutated_at:
                                    attributes["bunjang_modified_at"] = outcome.mutated_at
                                    channel_payload["bunjang_modified_at"] = outcome.mutated_at
                                actual_hidden = outcome.metadata.get("actual_hidden")
                                if isinstance(actual_hidden, bool):
                                    attributes["bunjang_hidden"] = actual_hidden
                                latest_sku = skus.get_sku(item.sku.sku_id)
                                effective_lock = (
                                    latest_sku.lock_version
                                    if latest_sku is not None
                                    else item.sku.lock_version
                                )
                                if latest_sku is not None:
                                    merged_attrs = dict(latest_sku.attributes)
                                    merged_attrs.update(
                                        {
                                            "bunjang_sync_dirty": False,
                                            "bunjang_dirty_fields": [],
                                            "bunjang_remote_title": item.sku.title,
                                            "price_review_required": False,
                                            "price_review_reason": "",
                                        }
                                    )
                                    if outcome.mutated_at:
                                        merged_attrs["bunjang_modified_at"] = outcome.mutated_at
                                    if isinstance(actual_hidden, bool):
                                        merged_attrs["bunjang_hidden"] = actual_hidden
                                    attributes = merged_attrs
                                skus.update_sku(
                                    item.sku.sku_id,
                                    expected_lock_version=effective_lock,
                                    attributes=attributes,
                                )
                                listings.update_listing(
                                    item.listing.listing_id,
                                    listed_price_krw=item.sku.base_list_price_krw,
                                    last_synced_at=synced_at,
                                    error_detail="",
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

            batch_start_steps = completed * step_scale

            def _on_proshop_progress(
                sub_current: int, _sub_total: int, sub_label: str, base: int = batch_start_steps
            ) -> None:
                emit_steps(base + int(sub_current), sub_label)

            try:
                try:
                    batch_outcomes = adapter.update_listings_in_proshop_edit_mode(
                        batch_items,
                        page_saved_callback=commit_saved_page,
                        progress_callback=_on_proshop_progress,
                    )
                except TypeError:
                    batch_outcomes = adapter.update_listings_in_proshop_edit_mode(
                        batch_items,
                        page_saved_callback=commit_saved_page,
                    )
                outcomes.update(batch_outcomes)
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
        result = {
            "applied_count": len(applied),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "applied_sku_ids": applied,
            "failed": failed,
            "skipped_sku_ids": skipped,
            "skipped_details": skipped_details,
        }
        if applied:
            try:
                from nnos.ledger.optimization_repo import OptimizationProposalRepository

                opt_repo = OptimizationProposalRepository(self.db)
                applied_set = {str(sid) for sid in applied}
                for prop in opt_repo.list_proposals("APPROVED"):
                    if prop.sku_id in applied_set:
                        opt_repo.mark_applied(prop.proposal_id)
            except Exception:
                pass
        if applied and not failed:
            self._mark_bunjang_session_verified()
        return result

    def sync_bunjang_registration_queue(
        self,
        *,
        lookback_days: int = 2,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Check Bunjang registration queue first, then 2-day recent listings for promoted SKUs."""
        from nnos.channels.bunjang.selectors import (
            BULK_UPLOAD_QUEUE_URL,
            BUNJANG_MANAGE_URL,
            BUNJANG_ROLE_URLS,
        )

        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        queued_skus = [
            sku
            for state in SkuState
            if state not in {SkuState.SOLD, SkuState.LIQUIDATED}
            for sku in repository.list_by_state(state)
            if str(sku.attributes.get("bunjang_queue_status") or "").upper() == "QUEUED"
        ]
        adapters = [
            adapter
            for adapter in self.channel_registry.list_by_channel(ChannelCode.BUNJANG)
            if isinstance(adapter, BunjangAdapter)
        ]
        if not adapters:
            raise RuntimeError("번개장터 어댑터가 연결되지 않았습니다.")
        adapter = adapters[0]
        transport = adapter.transport
        transport.register_role_tabs(BUNJANG_ROLE_URLS)

        if progress_callback is not None:
            progress_callback(0, max(1, len(queued_skus) + 1), "번장 등록 대기 목록 확인 중…")

        promoted_ids: list[str] = []
        still_queued_ids: list[str] = []
        with transport.acquire_session("bunjang_queue_sync"):
            bulk_page = transport.acquire_role_page(
                "bulk", BULK_UPLOAD_QUEUE_URL, navigate=True
            )
            queue_snapshot = adapter.read_registration_queue_snapshot(bulk_page)
            body_folded = str(queue_snapshot.get("body_folded") or "")

            missing_from_queue: list[Sku] = []
            for sku in queued_skus:
                norm_title = " ".join((sku.title or "").split()).casefold()
                if norm_title and norm_title in body_folded:
                    still_queued_ids.append(sku.sku_id)
                else:
                    missing_from_queue.append(sku)

            if missing_from_queue:
                if progress_callback is not None:
                    progress_callback(
                        1,
                        len(queued_skus) + 1,
                        f"즉시 등록분 최근 {lookback_days}일 상품관리 대조 중…",
                    )
                manage_page = transport.acquire_role_page(
                    "manage", BUNJANG_MANAGE_URL, navigate=True
                )
                recent_rows = (
                    adapter._managed_product_rows(
                        manage_page,
                        wait_for_rows=False,
                        max_rows=max(20, len(missing_from_queue) * 2),
                        lookback_days=lookback_days,
                    )
                    or []
                )
                by_title_price: dict[tuple[str, int], str] = {}
                by_title: dict[str, str] = {}
                for remote_id, title, price in recent_rows:
                    norm = " ".join(title.split()).casefold()
                    by_title_price.setdefault((norm, price), remote_id)
                    by_title.setdefault(norm, remote_id)

                for idx, sku in enumerate(missing_from_queue, start=1):
                    norm = " ".join((sku.title or "").split()).casefold()
                    remote_id = by_title_price.get(
                        (norm, sku.base_list_price_krw)
                    ) or by_title.get(norm)
                    if not remote_id:
                        still_queued_ids.append(sku.sku_id)
                        continue
                    with self.db.write_transaction():
                        current = repository.get_sku(sku.sku_id)
                        if current is not None:
                            attrs = dict(current.attributes)
                            attrs["bunjang_pid"] = remote_id
                            attrs["bunjang_queue_status"] = "PUBLISHED"
                            repository.update_sku(
                                current.sku_id,
                                expected_lock_version=current.lock_version,
                                attributes=attrs,
                            )
                            sku_listings = [
                                item
                                for item in listings.list_for_sku(current.sku_id)
                                if item.channel_code == ChannelCode.BUNJANG
                            ]
                            if sku_listings:
                                listings.transition_listing(
                                    sku_listings[0].listing_id,
                                    ListingStatus.ACTIVE,
                                    expected_from=sku_listings[0].listing_status,
                                    remote_listing_id=remote_id,
                                    remote_url=f"https://m.bunjang.co.kr/products/{remote_id}",
                                    error_detail="",
                                )
                            if current.state in {SkuState.PHOTOGRAPHED, SkuState.ANALYZED}:
                                self.unit_of_work.transition_sku_state(
                                    current.sku_id,
                                    SkuState.LISTED,
                                    event_type="SKU_LISTED",
                                    actor="bunjang_queue_sync",
                                    payload={"remote_listing_id": remote_id},
                                )
                    promoted_ids.append(sku.sku_id)
                    if progress_callback is not None:
                        progress_callback(
                            idx + 1,
                            len(queued_skus) + 1,
                            f"노출 확인 완료 · {sku.title[:22]}",
                        )

        if progress_callback is not None:
            progress_callback(
                max(1, len(queued_skus) + 1),
                max(1, len(queued_skus) + 1),
                "번장 등록 대기열 대조 완료",
            )
        return {
            "checked_count": len(queued_skus),
            "promoted_count": len(promoted_ids),
            "still_queued_count": len(still_queued_ids),
            "promoted_sku_ids": promoted_ids,
            "still_queued_sku_ids": still_queued_ids,
            "queue_snapshot": {
                k: v for k, v in queue_snapshot.items() if k != "body_folded"
            },
        }

    def publish_bunjang_instant(
        self,
        sku_ids: Sequence[str],
        *,
        submit: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> str:
        """Publish selected SKUs immediately via https://m.bunjang.co.kr/products/new."""
        unique_ids = tuple(dict.fromkeys(sku_ids))
        if not unique_ids:
            raise ValueError("즉시 올릴 상품을 선택하세요.")

        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        adapters = [
            adapter
            for adapter in self.channel_registry.list_by_channel(ChannelCode.BUNJANG)
            if isinstance(adapter, BunjangAdapter)
        ]
        if not adapters:
            raise RuntimeError("번개장터 어댑터가 연결되지 않았습니다.")
        adapter = adapters[0]

        succeeded = 0
        prepared = 0
        already_active = 0
        failures: list[tuple[str, str]] = []
        total = len(unique_ids)

        for idx, sku_id in enumerate(unique_ids, start=1):
            sku = repository.get_sku(sku_id)
            if sku is None:
                failures.append((sku_id, "SKU를 찾을 수 없습니다."))
                continue
            short_title = (sku.title or sku.sku_code)[:22]
            if progress_callback is not None:
                progress_callback(idx - 1, total, f"단건 즉시 올리기 준비 · {short_title}")

            channel_rows = [
                item
                for item in listings.list_for_sku(sku_id)
                if item.channel_code == ChannelCode.BUNJANG
            ]
            if any(item.listing_status == ListingStatus.ACTIVE for item in channel_rows):
                already_active += 1
                continue
            if sku.state not in {SkuState.ANALYZED, SkuState.LISTED, SkuState.ROTATING}:
                failures.append((sku.sku_code, f"등록 불가 상태입니다: {sku.state.value}"))
                continue
            title = sku.title.strip()
            price = sku.base_list_price_krw
            if not title:
                failures.append((sku.sku_code, "상품명이 없습니다."))
                continue
            if price <= 0:
                failures.append((sku.sku_code, "등록 가격이 없습니다."))
                continue
            media_paths = tuple(
                Path(item.studio_path or item.original_path)
                for item in effective_media(repository.list_media(sku_id))[
                    :IMAGE_LIMIT_PER_PRODUCT
                ]
            )
            if not media_paths or any(not path.is_file() for path in media_paths):
                failures.append((sku.sku_code, "사진 파일이 없거나 접근할 수 없습니다."))
                continue

            listing_id: str | None = None
            idempotency_key = f"instant_prepare:{sku_id}"
            if submit:
                try:
                    with self.db.write_transaction():
                        repository.supersede_publish_attempts(sku_id, ChannelCode.BUNJANG)
                        draft = listings.create_listing(
                            sku_id=sku_id,
                            channel_code=ChannelCode.BUNJANG,
                            account_id="default",
                            listed_price_krw=price,
                            listing_status=ListingStatus.DRAFT,
                            channel_payload={"instant_upload": True},
                        )
                        listing_id = draft.listing_id
                        idempotency_key = f"instant_publish:{listing_id}"
                except Exception as exc:
                    failures.append((sku.sku_code, f"초안 생성 실패: {exc}"))
                    continue

            request = PublishRequest(
                sku=sku,
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                price_krw=price,
                media_paths=media_paths,
                idempotency_key=idempotency_key,
                title_override=title,
                body_override=sku.description,
                extra_payload={**sku.attributes, "dry_run": not submit, "instant_upload": True},
            )
            try:
                outcome = adapter.publish_instant(request, submit=submit)
            except Exception as exc:
                failures.append((sku.sku_code, f"{type(exc).__name__}: {exc}"))
                continue

            if not submit:
                if outcome.succeeded and outcome.verified:
                    prepared += 1
                else:
                    failures.append((sku.sku_code, outcome.error_detail or "즉시 등록 검수 실패"))
                continue

            if (
                outcome.succeeded
                and outcome.verified
                and not outcome.reconcile_required
                and outcome.listing_status == ListingStatus.ACTIVE
                and outcome.remote_listing_id
                and listing_id is not None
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
                        if current is not None:
                            attrs = dict(current.attributes)
                            attrs["bunjang_pid"] = outcome.remote_listing_id
                            attrs["bunjang_remote_title"] = current.title
                            attrs["bunjang_queue_status"] = "PUBLISHED"
                            attrs["price_review_required"] = False
                            attrs["price_review_reason"] = ""
                            existing_owner = repository.get_by_sku_code(
                                outcome.remote_listing_id
                            )
                            target_code = (
                                current.sku_code
                                if existing_owner is not None
                                and existing_owner.sku_id != current.sku_id
                                else outcome.remote_listing_id
                            )
                            repository.update_sku(
                                sku_id,
                                expected_lock_version=current.lock_version,
                                sku_code=target_code,
                                attributes=attrs,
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
                                    actor="outbox_publish:bunjang_instant",
                                    payload={
                                        "listing_id": listing_id,
                                        "remote_listing_id": outcome.remote_listing_id,
                                        "remote_url": outcome.remote_url,
                                        "listing_status": ListingStatus.ACTIVE.value,
                                    },
                                )
                    succeeded += 1
                except Exception as exc:
                    failures.append((sku.sku_code, f"등록 DB 반영 실패: {exc}"))
            else:
                failures.append(
                    (sku.sku_code, outcome.error_detail or "즉시 등록 결과를 확인하지 못했습니다.")
                )

            if progress_callback is not None:
                progress_callback(idx, total, f"단건 즉시 올리기 완료 · {short_title}")

        if submit:
            summary = (
                f"번개장터 즉시 올리기 완료 · 성공 {succeeded}벌 · "
                f"실패/미준비 {len(failures)}벌 · 기존 등록 건너뜀 {already_active}벌"
            )
        else:
            summary = (
                f"번개장터 즉시 올리기 검수 완료 · 통과 {prepared}벌 · "
                f"실패/미준비 {len(failures)}벌 · 기존 등록 건너뜀 {already_active}벌"
            )
        if failures:
            details = [f"{code}: {reason}" for code, reason in failures[:5]]
            summary += " | " + " / ".join(details)
        return summary
