from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import re
from difflib import SequenceMatcher
from typing import cast

from . import (
    _BUNJANG_FOLDER_NAME,
    _BUNJANG_IMAGE_SUFFIXES,
    CONDITION_CODES,
    DEFAULT_MARKDOWN_RULES,
    DEFAULT_MIN_MARKDOWN_PRICE_KRW,
    IMAGE_LIMIT_PER_PRODUCT,
    KST,
    PRIORITY_PUBLISH,
    UTC,
    Any,
    BandRotationRepository,
    BunjangAdapter,
    BunjangEditItem,
    BunjangManualBatchExportResult,
    Callable,
    ChannelCode,
    ChannelListing,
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
    SaleOutcomeRepository,
    Sequence,
    Sku,
    SkuMedia,
    SkuRepository,
    SkuState,
    _recovery_image_sort_key,
    _sha256_path,
    date,
    datetime,
    effective_media,
    ingest_paths_to_vault_parallel,
    json,
    logger,
    next_band_schedule,
    normalize_exact_match_title,
    normalize_product_title,
    replace,
    resolve_category_id,
    season_status_for_month,
    shutil,
    stage_upload_bundle,
    tempfile,
)


def kst_now() -> datetime:
    """Resolve the facade clock dynamically for existing monkeypatch callers."""
    from nnos import bootstrap

    return bootstrap.kst_now()


_TITLE_SEPARATOR_RE = re.compile(r"[\[\]()/,·_-]+")
_TITLE_TOKEN_RE = re.compile(r"[0-9a-z가-힣]{2,}")


def _normalize_similarity_title(value: object) -> str:
    """Normalize title separators, case, and whitespace for similarity scoring."""
    text = _TITLE_SEPARATOR_RE.sub(" ", str(value or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _title_similarity_metrics(
    left: str, right: str
) -> tuple[float, float, float, int]:
    """Return ``(sequence_ratio, jaccard, containment, shared_token_count)``."""
    left_tokens = set(_TITLE_TOKEN_RE.findall(left))
    right_tokens = set(_TITLE_TOKEN_RE.findall(right))
    shared = left_tokens & right_tokens
    union = left_tokens | right_tokens
    jaccard = len(shared) / len(union) if union else 0.0
    smaller = min(len(left_tokens), len(right_tokens))
    containment = len(shared) / smaller if smaller else 0.0
    ratio = SequenceMatcher(None, left, right).ratio()
    return ratio, jaccard, containment, len(shared)



class BunjangServiceMixin(RuntimeServiceMixin):
    def _mark_bunjang_session_verified(self) -> None:
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker("bunjang", "default")
            except Exception:
                pass

    @staticmethod
    def _minimum_bunjang_markdown_price(sku: Sku) -> int:
        attributes = sku.attributes
        evidence = attributes.get("bunjang_price_evidence")
        sample_count = evidence.get("sample_count", 0) if isinstance(evidence, Mapping) else 0
        sold_count = evidence.get("sold_count", 0) if isinstance(evidence, Mapping) else 0
        reliable_market = (
            isinstance(sample_count, int)
            and not isinstance(sample_count, bool)
            and isinstance(sold_count, int)
            and not isinstance(sold_count, bool)
            and (sample_count >= 5 or (sold_count >= 2 and sample_count >= 3))
        )
        if (
            str(attributes.get("rarity_class") or "").upper() == "CHEAP_NOBRAND"
            or sku.base_list_price_krw < 15_000
            or reliable_market
        ):
            return 5_000
        return DEFAULT_MIN_MARKDOWN_PRICE_KRW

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
        newly_sold_sku_ids: list[str] = []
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
                    newly_sold_sku_ids.append(listing.sku_id)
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
        if newly_sold_sku_ids and getattr(self, "storage", None) is not None:
            band_scan = self._dispatch_band_sale_cleanup(newly_sold_sku_ids)
            if band_scan is not None:
                result["band_scan"] = band_scan
        return result

    def _dispatch_band_sale_cleanup(self, sold_sku_ids: list[str]) -> dict[str, object] | None:
        """Finish queued BAND delists through the existing fail-closed adapter, then scan."""
        listings = ListingRepository(self.db)
        related_band_rows = [
            listing
            for sku_id in dict.fromkeys(sold_sku_ids)
            for listing in listings.list_for_sku(sku_id)
            if listing.channel_code == ChannelCode.BAND
            and listing.listing_status
            in {ListingStatus.ACTIVE, ListingStatus.RESERVED, ListingStatus.DELIST_QUEUED}
        ]
        if not related_band_rows:
            return None

        try:
            scan = self.scan_and_mark_sold(tuple(dict.fromkeys(sold_sku_ids)))
        except Exception as exc:
            scan = {"error": f"{type(exc).__name__}: {exc}"}

        outbox = OutboxRepository(self.db)
        dispatch_errors: list[str] = []
        for sku_id in dict.fromkeys(sold_sku_ids):
            jobs = outbox.list_jobs(sku_id=sku_id)
            for job in jobs:
                if (
                    job.channel_code != ChannelCode.BAND
                    or job.job_type not in {OutboxJobType.DELIST, OutboxJobType.LIQUIDATE_DELIST}
                    or job.status != OutboxJobStatus.PENDING
                ):
                    continue
                report = self.outbox_dispatcher.drain(
                    max_jobs=1,
                    worker_id="bunjang-sold-band-cleanup",
                    job_types=(job.job_type,),
                    job_id=job.job_id,
                )
                if report.failed or report.quarantined:
                    refreshed = outbox.get_job(job.job_id)
                    dispatch_errors.append(
                        refreshed.last_error if refreshed is not None else job.job_id
                    )

        if dispatch_errors:
            scan["delist_failures"] = tuple(dispatch_errors)
        return cast(dict[str, object], scan)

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
            minimum_price = max(
                self._minimum_bunjang_markdown_price(sku), sku.sourcing_cost_krw
            )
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

    @staticmethod
    def _match_bunjang_unlinked_products(
        local_skus: Sequence[Sku],
        remote_products: Sequence[Mapping[str, Any]],
    ) -> list[tuple[Sku, Mapping[str, Any]]]:
        """Return safe one-to-one exact, upload-title, and similarity matches."""
        remaining_skus = list(local_skus)
        remaining_products: list[Mapping[str, Any]] = []
        for product in remote_products:
            remote_id = str(product.get("remote_listing_id") or "").strip()
            title_value = product.get("bunjang_remote_title")
            hidden = product.get("bunjang_hidden")
            price = product.get("bunjang_remote_price_krw")
            if (
                remote_id
                and isinstance(title_value, str)
                and isinstance(hidden, bool)
                and isinstance(price, int)
                and not isinstance(price, bool)
            ):
                remaining_products.append(product)

        matches: list[tuple[Sku, Mapping[str, Any]]] = []

        def match_title_groups(
            local_key: Callable[[Sku], str],
            remote_key: Callable[[str], str],
        ) -> None:
            nonlocal remaining_skus, remaining_products
            local_by_title: dict[str, list[Sku]] = {}
            remote_by_title: dict[str, list[Mapping[str, Any]]] = {}
            for sku in remaining_skus:
                title = local_key(sku)
                if title:
                    local_by_title.setdefault(title, []).append(sku)
            for product in remaining_products:
                title = remote_key(str(product.get("bunjang_remote_title") or ""))
                if title:
                    remote_by_title.setdefault(title, []).append(product)
            matched_sku_ids: set[str] = set()
            matched_remote_ids: set[str] = set()
            for title, candidates in local_by_title.items():
                remote = remote_by_title.get(title, [])
                if len(candidates) == 1 and len(remote) == 1:
                    sku, product = candidates[0], remote[0]
                    matches.append((sku, product))
                    matched_sku_ids.add(sku.sku_id)
                    matched_remote_ids.add(
                        str(product.get("remote_listing_id") or "")
                    )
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
                            remote_id = str(
                                product.get("remote_listing_id") or ""
                            )
                            edges.append((sku, product))
                            local_degrees[sku.sku_id] = (
                                local_degrees.get(sku.sku_id, 0) + 1
                            )
                            remote_degrees[remote_id] = (
                                remote_degrees.get(remote_id, 0) + 1
                            )
                for sku, product in edges:
                    remote_id = str(product.get("remote_listing_id") or "")
                    if (
                        local_degrees.get(sku.sku_id) == 1
                        and remote_degrees.get(remote_id) == 1
                    ):
                        matches.append((sku, product))
                        matched_sku_ids.add(sku.sku_id)
                        matched_remote_ids.add(remote_id)
            remaining_skus = [
                sku for sku in remaining_skus if sku.sku_id not in matched_sku_ids
            ]
            remaining_products = [
                product
                for product in remaining_products
                if str(product.get("remote_listing_id") or "")
                not in matched_remote_ids
            ]

        match_title_groups(
            lambda sku: normalize_exact_match_title(sku.title),
            normalize_exact_match_title,
        )
        match_title_groups(
            lambda sku: normalize_exact_match_title(
                normalize_product_title(sku.title, max_length=40)
            ),
            normalize_exact_match_title,
        )
        matches.extend(
            BunjangServiceMixin._similar_title_matches(
                remaining_skus, remaining_products
            )
        )
        return matches

    @staticmethod
    def _similar_title_matches(
        local_skus: Sequence[Sku],
        remote_products: Sequence[Mapping[str, Any]],
    ) -> list[tuple[Sku, Mapping[str, Any]]]:
        """Match only mutually-unique best same-price similarity candidates."""
        product_by_id = {
            str(product.get("remote_listing_id") or ""): product
            for product in remote_products
        }
        sku_by_id = {sku.sku_id: sku for sku in local_skus}
        edges_by_sku: dict[str, list[tuple[str, float]]] = {}
        edges_by_remote: dict[str, list[tuple[str, float]]] = {}
        for sku in local_skus:
            local_title = _normalize_similarity_title(sku.title)
            for product in remote_products:
                remote_price = product.get("bunjang_remote_price_krw")
                if (
                    not isinstance(remote_price, int)
                    or isinstance(remote_price, bool)
                    or remote_price <= 0
                    or sku.base_list_price_krw != remote_price
                ):
                    continue
                remote_id = str(product.get("remote_listing_id") or "")
                ratio, jaccard, containment, shared = _title_similarity_metrics(
                    local_title,
                    _normalize_similarity_title(
                        str(product.get("bunjang_remote_title") or "")
                    ),
                )
                if not (
                    ratio >= 0.72
                    or jaccard >= 0.50
                    or (shared >= 2 and containment >= 0.75)
                ):
                    continue
                score = max(
                    ratio,
                    jaccard,
                    containment if shared >= 2 else 0.0,
                )
                edges_by_sku.setdefault(sku.sku_id, []).append((remote_id, score))
                edges_by_remote.setdefault(remote_id, []).append(
                    (sku.sku_id, score)
                )

        matches: list[tuple[Sku, Mapping[str, Any]]] = []
        for sku_id, edges in edges_by_sku.items():
            best_score = max(score for _remote_id, score in edges)
            best_remote_ids = [
                remote_id for remote_id, score in edges if score == best_score
            ]
            if len(best_remote_ids) != 1:
                continue
            remote_id = best_remote_ids[0]
            remote_edges = edges_by_remote.get(remote_id, [])
            if not remote_edges:
                continue
            remote_best_score = max(score for _sku_id, score in remote_edges)
            remote_best_sku_ids = [
                candidate_id
                for candidate_id, score in remote_edges
                if score == remote_best_score
            ]
            if remote_best_sku_ids != [sku_id]:
                continue
            matches.append((sku_by_id[sku_id], product_by_id[remote_id]))
        return matches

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

    def _close_background_bunjang_transport(self) -> None:
        """Shut down the Bunjang Chrome process after a background batch completes."""
        registry = getattr(self, "channel_registry", None)
        if registry is None:
            return
        try:
            adapter = registry.get(ChannelCode.BUNJANG, "default")
        except Exception:
            return
        transport = getattr(adapter, "transport", None)
        if transport is None:
            return
        is_bg = bool(
            getattr(transport, "_running_background", False)
            or getattr(transport, "_background", False)
        )
        if not is_bg:
            return
        close_fn = getattr(transport, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception as exc:
                logger.debug("Background Bunjang browser cleanup skipped: %s", exc)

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
            if progress_callback is not None and selected:
                done_so_far = min(len(selected), len(outcomes))
                progress_callback(
                    done_so_far,
                    len(selected),
                    f"번개장터 삭제 반영 중 ({done_so_far:,}/{len(selected):,}벌)",
                )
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

    def _find_sold_protected_sku_ids(self, sku_ids: Sequence[str]) -> set[str]:
        """Return SKU IDs that must NEVER be unhidden because a Bunjang/Band/OS sale exists."""
        cleaned = [str(sku_id).strip() for sku_id in sku_ids if str(sku_id).strip()]
        if not cleaned:
            return set()
        placeholders = ",".join("?" for _ in cleaned)
        protected: set[str] = set()
        with self.db.read_connection() as conn:
            for row in conn.execute(
                f"SELECT sku_id FROM skus WHERE sku_id IN ({placeholders}) "
                "AND state IN ('SOLD', 'LIQUIDATED');",
                tuple(cleaned),
            ).fetchall():
                protected.add(str(row[0]))
            for row in conn.execute(
                f"SELECT sku_id FROM sale_outcomes WHERE sku_id IN ({placeholders});",
                tuple(cleaned),
            ).fetchall():
                protected.add(str(row[0]))
            for row in conn.execute(
                f"SELECT DISTINCT sku_id FROM channel_listings "
                f"WHERE sku_id IN ({placeholders}) "
                "AND channel_code = 'bunjang' AND listing_status = 'SOLD';",
                tuple(cleaned),
            ).fetchall():
                protected.add(str(row[0]))
            has_band_ledger = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'band_ledger_posts' LIMIT 1;"
            ).fetchone()
            if has_band_ledger is not None:
                for row in conn.execute(
                    f"""
                    SELECT DISTINCT cl.sku_id
                    FROM cross_channel_links AS cl
                    JOIN band_ledger_posts AS bp ON bp.band_pid = cl.remote_pid
                    WHERE cl.sku_id IN ({placeholders})
                      AND LOWER(cl.channel_code) = 'band'
                      AND cl.match_status != 'UNLINKED'
                      AND bp.post_status = 'SOLD';
                    """,
                    tuple(cleaned),
                ).fetchall():
                    protected.add(str(row[0]))
        return protected

    def set_bunjang_hidden_batch(
        self,
        sku_ids: list[str],
        *,
        hidden: bool,
        allow_sold_override: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Hide/unhide selected remote listings in page batches and commit each page."""
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        selected = list(dict.fromkeys(sku_ids))
        if progress_callback is not None and selected:
            action_label = "숨김" if hidden else "숨김 해제"
            progress_callback(
                0, len(selected), f"번개장터 {action_label} 준비 · 총 {len(selected):,}벌"
            )
        changed: list[str] = []
        failed: list[dict[str, str]] = []
        skipped: list[str] = []
        skipped_details: list[dict[str, str]] = []
        sold_protected_ids: list[str] = []
        if not hidden and not allow_sold_override:
            protected_set = self._find_sold_protected_sku_ids(selected)
            if protected_set:
                sold_protected_ids = [s for s in selected if s in protected_set]
                for s in sold_protected_ids:
                    skipped.append(s)
                    skipped_details.append(
                        {
                            "sku_id": s,
                            "reason": "판매완료 보호(번장/밴드 판매기록 존재 — 숨김·판매완료 유지)",
                        }
                    )
        else:
            protected_set = set()
        eligible_selected = [s for s in selected if s not in protected_set]
        desired_status = ListingStatus.DELISTED if hidden else ListingStatus.ACTIVE
        target_listings = [
            listing
            for sku_id in eligible_selected
            for listing in listings.list_for_sku(sku_id)
            if listing.channel_code == ChannelCode.BUNJANG
            and listing.remote_listing_id
            and listing.listing_status in {ListingStatus.ACTIVE, ListingStatus.DELISTED}
        ]
        by_sku: dict[str, list[Any]] = {}
        for listing in target_listings:
            by_sku.setdefault(listing.sku_id, []).append(listing)
        outcomes: dict[str, MutationOutcome] = {}
        adapter_batches: list[tuple[BunjangAdapter, list[Any]]] = []
        for sku_id in eligible_selected:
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
                            if listing.listing_status != desired_status:
                                listings.transition_listing(
                                    listing.listing_id,
                                    desired_status,
                                    expected_from=listing.listing_status,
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
                                expected_from=listing.listing_status,
                                error_detail=outcome.error_detail or outcome.detail,
                            )
                    except Exception:
                        pass
            outcomes.update(page_outcomes)
            outcomes.update(replacements)
            if progress_callback is not None and selected:
                done_so_far = min(len(selected), len(outcomes))
                action_label = "숨김" if hidden else "숨김 해제"
                progress_callback(
                    done_so_far,
                    len(selected),
                    f"번개장터 {action_label} 반영 중 ({done_so_far:,}/{len(selected):,}벌)",
                )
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
        result = {
            "changed_count": len(changed),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "sold_protected_count": len(sold_protected_ids),
            "sold_protected_sku_ids": sold_protected_ids,
            "changed_sku_ids": changed,
            "failed": failed,
            "skipped_sku_ids": skipped,
            "skipped_details": skipped_details,
            "hidden": hidden,
        }
        if changed and not failed:
            self._mark_bunjang_session_verified()
        return result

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
        sold_detected_count = 0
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

            missing_active = {
                remote_id: listing
                for remote_id, listing in by_pid.items()
                if remote_id not in remote_pids
                and listing.listing_status
                in {ListingStatus.ACTIVE, ListingStatus.DELISTED}
            }
            recent_sold_pids: set[str] = set()
            if missing_active:
                try:
                    fetch_sold = getattr(adapter, "fetch_recent_sold_pids", None)
                    if not callable(fetch_sold):
                        raise RuntimeError("최근 판매완료 PID 조회 기능이 연결되지 않았습니다.")
                    fetched_pids = fetch_sold(days=7)
                    if not isinstance(fetched_pids, (set, frozenset, list, tuple)):
                        raise RuntimeError("최근 판매완료 PID 조회 결과 형식이 올바르지 않습니다.")
                    recent_sold_pids = {
                        str(pid).strip() for pid in fetched_pids if str(pid).strip()
                    }
                except Exception as exc:
                    failures.append(
                        {
                            "account_id": adapter.account_id,
                            "error": (
                                "최근 7일 판매완료 PID 조회 실패: "
                                f"{type(exc).__name__}: {exc}"
                            ),
                        }
                    )

            detected_sold_pids: set[str] = set()
            for remote_id, missing_listing in missing_active.items():
                if remote_id not in recent_sold_pids:
                    continue
                synced_at = datetime.now(UTC).isoformat(timespec="milliseconds")
                try:
                    with self.db.write_transaction():
                        current_listing = listings.get_listing(
                            missing_listing.listing_id
                        )
                        current_sku = skus.get_sku(missing_listing.sku_id)
                        if current_listing is None or current_sku is None:
                            raise RuntimeError("판매완료 PID의 원장 상품/리스팅을 찾지 못했습니다.")
                        if current_listing.listing_status not in {
                            ListingStatus.ACTIVE,
                            ListingStatus.DELISTED,
                            ListingStatus.RECONCILE_REQUIRED,
                        }:
                            continue
                        payload = dict(current_listing.channel_payload)
                        payload.update(
                            {
                                "bunjang_sale_status": "판매완료",
                                "bunjang_sold_detected_at": synced_at,
                                "bunjang_sold_price_source": (
                                    "EXISTING_FINAL_PRICE"
                                    if current_sku.final_sold_price is not None
                                    else "LISTED_PRICE_FALLBACK"
                                ),
                            }
                        )
                        listings.update_listing(
                            current_listing.listing_id,
                            channel_payload=payload,
                            last_synced_at=synced_at,
                            error_detail="",
                        )
                        listings.transition_listing(
                            current_listing.listing_id,
                            ListingStatus.SOLD_HERE,
                            expected_from=current_listing.listing_status,
                            error_detail="",
                            now=synced_at,
                        )
                        skus.update_sku(
                            current_sku.sku_id,
                            expected_lock_version=current_sku.lock_version,
                            state=SkuState.SOLD,
                            sold_channel=ChannelCode.BUNJANG,
                            sold_account_id=adapter.account_id,
                            sold_reference_url=(
                                current_listing.remote_url
                                or f"https://m.bunjang.co.kr/products/{remote_id}"
                            ),
                            final_sold_price=(
                                current_sku.final_sold_price
                                if current_sku.final_sold_price is not None
                                else current_listing.listed_price_krw
                            ),
                            sold_at=current_sku.sold_at or synced_at,
                        )
                    detected_sold_pids.add(remote_id)
                    synced_sku_ids.add(missing_listing.sku_id)
                except Exception as exc:
                    failures.append(
                        {
                            "account_id": adapter.account_id,
                            "error": (
                                f"판매완료 원장 반영 실패 ({remote_id}): "
                                f"{type(exc).__name__}: {exc}"
                            ),
                        }
                    )
            sold_detected_count += len(detected_sold_pids)
            unconfirmed_count += len(set(missing_active).difference(detected_sold_pids))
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
            "sold_detected_count": sold_detected_count,
            "scanned_pages": scanned_pages,
            "scanned_rows": scanned_rows,
            "synced_sku_ids": sorted(synced_sku_ids),
        }
        if failures:
            result["failed_count"] = len(failures)
            result["failed"] = failures
        if matched_count and not failures:
            self._mark_bunjang_session_verified()
        return result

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
                    self._minimum_bunjang_markdown_price(sku),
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


    @staticmethod
    def _parse_title_brand_and_size(title: str) -> tuple[str, str]:
        """Extract bracketed [BRAND] and [SIZE] hints from a Bunjang listing title."""
        tokens = [m.strip() for m in re.findall(r"\[([^\]]+)\]", title) if m.strip()]
        skip_tags = {"당일발송", "무료배송", "정품", "새상품", "택포", "급처", "할인", "세일"}
        size_pattern = re.compile(
            r"^(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|FREE|F|ONE|\d{2,3}(?:[-~]\d{2,3})?|\d{2}x\d{2}|W\d{2}(?:L\d{2})?)$",
            re.IGNORECASE,
        )
        brand = ""
        size = "Free"
        for token in tokens:
            if token in skip_tags:
                continue
            if size == "Free" and size_pattern.fullmatch(token):
                size = token.upper()
            elif not brand:
                brand = token
        return brand, size

    @staticmethod
    def _sanitize_backup_folder_name(pid: str, title: str) -> str:
        safe = re.sub(r'[\\/:*?"<>|]+', " ", title).strip()
        safe = re.sub(r"\s+", " ", safe)[:64].strip(" .")
        return f"{pid}_{safe}" if safe else pid

    @staticmethod
    def _download_bunjang_image(url: str, dest: Path) -> bool:
        import io
        import urllib.request
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        from PIL import Image, ImageOps

        if dest.is_file() and dest.stat().st_size > 0:
            try:
                with Image.open(dest) as existing:
                    orientation = existing.getexif().get(274, 1)
                    if (
                        existing.format == "JPEG"
                        and existing.mode == "RGB"
                        and orientation in (None, 1)
                    ):
                        existing.verify()
                        return True
            except Exception:
                pass

        resize_keys = {
            "w",
            "h",
            "width",
            "height",
            "q",
            "quality",
            "resize",
            "thumb",
            "thumbnail",
            "fit",
            "fm",
            "format",
            "dpr",
            "auto",
        }
        parsed = urlsplit(url)
        original_query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                if key.casefold() not in resize_keys
            ]
        )
        original_url = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, original_query, parsed.fragment)
        )
        candidates = [original_url]
        if original_url != url:
            candidates.append(url)

        dest.parent.mkdir(parents=True, exist_ok=True)
        temp_path = dest.with_suffix(".jpg.part")
        for candidate in candidates:
            req = urllib.request.Request(
                candidate,
                headers={
                    "User-Agent": "NinetyNineOS/2.0",
                    "Referer": "https://m.bunjang.co.kr/",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
                    data = resp.read()
                if not data:
                    raise ValueError("empty image response")

                with Image.open(io.BytesIO(data)) as opened:
                    image = ImageOps.exif_transpose(opened)
                    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                        rgba = image.convert("RGBA")
                        background = Image.new("RGB", rgba.size, "white")
                        background.paste(rgba, mask=rgba.getchannel("A"))
                        image = background
                    else:
                        image = image.convert("RGB")
                    image.save(temp_path, format="JPEG", quality=95, optimize=True)
                temp_path.replace(dest)
                return True
            except Exception as exc:
                temp_path.unlink(missing_ok=True)
                logger.warning(
                    "Failed to download Bunjang image %s from %s: %s",
                    url,
                    candidate,
                    exc,
                )
        return False

    def crawl_and_rebuild_bunjang_ledger(
        self,
        *,
        backup_root: Path | None = None,
        include_sold: bool = False,
        sold_days: int = 90,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, object]:
        """Crawl live Bunjang Proshop listings, build a fresh backup folder, and populate ledger."""
        self._managed_media_roots()
        adapters = [
            adapter
            for adapter in self.channel_registry.list_by_channel(ChannelCode.BUNJANG)
            if isinstance(adapter, BunjangAdapter) and adapter.account_id == "default"
        ]
        if not adapters:
            raise RuntimeError("번개장터 기본 계정 어댑터가 연결되지 않았습니다.")
        adapter = adapters[0]

        if progress_callback is not None:
            progress_callback(0, 0, "번개장터 프로샵 전체 목록(판매중·숨김) 스캔 중…")
        live = adapter.sync_proshop_listings()
        products = [
            item
            for item in live.get("listings", ())
            if isinstance(item, Mapping)
            and str(item.get("remote_listing_id") or "").strip().isdigit()
        ]
        if not products:
            return {
                "imported_count": 0,
                "visible_count": 0,
                "hidden_count": 0,
                "skipped_existing": 0,
                "failed_count": 0,
                "backup_dir": "",
                "sku_ids": (),
                "total_photos": 0,
                "empty_photo_count": 0,
            }

        with self.db.read_connection() as conn:
            existing_pids = {
                str(row["remote_listing_id"]).strip()
                for row in conn.execute(
                    "SELECT remote_listing_id FROM channel_listings "
                    "WHERE channel_code = ? AND remote_listing_id IS NOT NULL;",
                    (ChannelCode.BUNJANG.value,),
                ).fetchall()
            }

        missing_products = [
            item
            for item in products
            if str(item.get("remote_listing_id") or "").strip() not in existing_pids
        ]
        existing_products = [
            item
            for item in products
            if str(item.get("remote_listing_id") or "").strip() in existing_pids
        ]
        refreshed_existing = self._refresh_existing_bunjang_metrics(
            existing_products, account_id=adapter.account_id
        )
        skipped_existing = len(products) - len(missing_products)
        if not missing_products:
            sold_import = (
                self.import_bunjang_sold_orders(
                    days=sold_days, progress_callback=progress_callback
                )
                if include_sold
                else None
            )
            payload_res: dict[str, object] = {
                "imported_count": 0,
                "visible_count": 0,
                "hidden_count": 0,
                "skipped_existing": skipped_existing,
                "refreshed_existing": refreshed_existing,
                "failed_count": 0,
                "backup_dir": "",
                "sku_ids": (),
                "total_photos": 0,
                "empty_photo_count": 0,
            }
            if sold_import is not None:
                payload_res["sold_import"] = sold_import
            return payload_res

        missing_pids = [
            str(item["remote_listing_id"]).strip() for item in missing_products
        ]
        details_by_pid = adapter.fetch_proshop_product_details(
            missing_pids,
            progress_callback=progress_callback,
        )

        target_backup_dir = (
            Path(backup_root)
            if backup_root is not None
            else Path(self.storage.app_root) / "bunjang_backup" / f"{kst_now():%Y%m%d}"
        )
        target_backup_dir.mkdir(parents=True, exist_ok=True)

        repository = SkuRepository(self.db)
        imported_ids: list[str] = []
        visible_count = 0
        hidden_count = 0
        failed_count = 0
        total_photos = 0
        empty_photo_count = 0
        total = len(missing_products)

        for idx, raw in enumerate(missing_products, start=1):
            pid = str(raw["remote_listing_id"]).strip()
            detail = details_by_pid.get(pid, {})
            title = str(
                raw.get("bunjang_remote_title") or detail.get("title") or f"번개상품 {pid}"
            ).strip()
            price_krw = raw.get("bunjang_remote_price_krw")
            if not isinstance(price_krw, int) or isinstance(price_krw, bool) or price_krw < 0:
                price_krw = detail.get("price_krw")
            if not isinstance(price_krw, int) or isinstance(price_krw, bool) or price_krw < 0:
                price_krw = 0
            hidden = bool(raw.get("bunjang_hidden", False))
            description = str(detail.get("description") or "").strip()
            image_urls = tuple(detail.get("image_urls") or ())
            raw_image_candidates = detail.get("image_url_candidates")
            if (
                isinstance(raw_image_candidates, (tuple, list))
                and len(raw_image_candidates) == len(image_urls)
            ):
                image_candidates = tuple(
                    (
                        tuple(
                            str(url)
                            for url in candidates
                            if str(url).startswith("http")
                        )
                        or (str(image_urls[index]),)
                    )
                    if isinstance(candidates, (tuple, list))
                    else (str(image_urls[index]),)
                    for index, candidates in enumerate(raw_image_candidates)
                )
            else:
                image_candidates = tuple((str(url),) for url in image_urls)

            if progress_callback is not None:
                progress_callback(
                    idx,
                    total,
                    f"백업 폴더 생성 및 원장 등록 중 ({idx}/{total}) · {title[:24]}",
                )

            folder = target_backup_dir / self._sanitize_backup_folder_name(pid, title)
            folder.mkdir(parents=True, exist_ok=True)
            downloaded_images = self._download_bunjang_images_parallel(
                folder, image_candidates
            )
            total_photos += len(downloaded_images)
            if not downloaded_images:
                empty_photo_count += 1

            metadata_payload = {
                "pid": pid,
                "title": title,
                "price": price_krw,
                "description": description,
                "bunjang_hidden": hidden,
                "category_id": str(detail.get("category_id") or ""),
                "brand_name": str(detail.get("brand_name") or ""),
                "keywords": list(detail.get("keywords") or ()),
                "views": int(raw.get("bunjang_views") or 0),
                "likes": raw.get("bunjang_likes"),
                "registered_at": raw.get("bunjang_registered_at"),
                "modified_at": raw.get("bunjang_modified_at"),
                "image_urls": list(image_urls),
                "crawled_at": kst_now().isoformat(timespec="seconds"),
            }
            (folder / "metadata.json").write_text(
                json.dumps(metadata_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            try:
                image_data: tuple[tuple[str, str], ...] = ()
                if downloaded_images:
                    digests = [_sha256_path(p) for p in downloaded_images]
                    vault_paths = ingest_paths_to_vault_parallel(
                        downloaded_images, self._media_vault_dir()
                    )
                    image_data = tuple(
                        (str(vault_paths[p]), digest)
                        for p, digest in zip(downloaded_images, digests, strict=True)
                    )
                from nnos.domain.metadata_repair import infer_sku_metadata

                title_brand, title_size = self._parse_title_brand_and_size(title)
                raw_brand = str(detail.get("brand_name") or "").strip() or title_brand
                inferred = infer_sku_metadata(
                    title=title,
                    description=description,
                    current_brand=raw_brand,
                    current_size=title_size,
                    bunjang_category_id=str(detail.get("category_id") or ""),
                    price_krw=price_krw,
                )
                sku_id = repository.import_bunjang_recovery_sku(
                    pid=pid,
                    title=title,
                    price_krw=price_krw,
                    description=description,
                    images=image_data,
                    account_id=adapter.account_id,
                    bunjang_hidden=hidden,
                    brand=inferred.brand,
                    size=inferred.size,
                    category=inferred.category,
                    gender_target=inferred.gender_target,
                    garment_season=inferred.garment_season,
                    market_tier=inferred.market_tier,
                    bunjang_category_id=str(detail.get("category_id") or ""),
                    bunjang_views=int(raw.get("bunjang_views") or 0),
                    bunjang_likes=(
                        int(raw["bunjang_likes"])
                        if isinstance(raw.get("bunjang_likes"), int)
                        and not isinstance(raw.get("bunjang_likes"), bool)
                        else None
                    ),
                    bunjang_registered_at=(
                        str(raw["bunjang_registered_at"])
                        if raw.get("bunjang_registered_at")
                        else None
                    ),
                    bunjang_modified_at=(
                        str(raw["bunjang_modified_at"])
                        if raw.get("bunjang_modified_at")
                        else None
                    ),
                    synced_now=True,
                    allow_empty_images=True,
                )
            except Exception as exc:
                logger.warning("Failed to ingest live Bunjang product %s: %s", pid, exc)
                failed_count += 1
                continue

            if sku_id is None:
                skipped_existing += 1
            else:
                imported_ids.append(sku_id)
                if hidden:
                    hidden_count += 1
                else:
                    visible_count += 1

        sold_import = (
            self.import_bunjang_sold_orders(
                days=sold_days, progress_callback=progress_callback
            )
            if include_sold
            else None
        )
        summary_out: dict[str, object] = {
            "imported_count": len(imported_ids),
            "visible_count": visible_count,
            "hidden_count": hidden_count,
            "skipped_existing": skipped_existing,
            "refreshed_existing": refreshed_existing,
            "failed_count": failed_count,
            "backup_dir": str(target_backup_dir),
            "sku_ids": tuple(imported_ids),
            "total_photos": total_photos,
            "empty_photo_count": empty_photo_count,
        }
        if sold_import is not None:
            summary_out["sold_import"] = sold_import
        return summary_out

    def _download_bunjang_images_parallel(
        self,
        folder: Path,
        image_candidates: Sequence[Sequence[str]],
        *,
        max_workers: int = 4,
    ) -> list[Path]:
        """Download product images concurrently while preserving 01.jpg..NN.jpg order."""
        if not image_candidates:
            return []
        from concurrent.futures import ThreadPoolExecutor

        def _fetch_one(index_and_urls: tuple[int, Sequence[str]]) -> tuple[int, Path | None]:
            idx, urls = index_and_urls
            dest = folder / f"{idx:02d}.jpg"
            for url in urls:
                if self._download_bunjang_image(url, dest):
                    return idx, dest
            return idx, None

        indexed = list(enumerate(image_candidates, start=1))
        if len(indexed) == 1:
            _, path_out = _fetch_one(indexed[0])
            return [path_out] if path_out is not None else []
        results: list[tuple[int, Path | None]] = []
        with ThreadPoolExecutor(max_workers=min(max_workers, len(indexed))) as pool:
            results = list(pool.map(_fetch_one, indexed))
        ordered: list[Path] = []
        for _idx, path_out in sorted(results, key=lambda pair: pair[0]):
            if path_out is not None:
                ordered.append(path_out)
        return ordered

    def _refresh_existing_bunjang_metrics(
        self,
        existing_products: Sequence[Mapping[str, Any]],
        *,
        account_id: str = "default",
    ) -> int:
        """Refresh live views/likes/hidden/remote_price for already-imported PIDs."""
        if not existing_products:
            return 0
        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        now_iso = kst_now().isoformat(timespec="seconds")
        refreshed = 0
        for raw in existing_products:
            pid = str(raw.get("remote_listing_id") or "").strip()
            if not pid:
                continue
            listing = listings.find_by_remote_listing(
                channel_code=ChannelCode.BUNJANG,
                account_id=account_id,
                remote_listing_id=pid,
            )
            if listing is None:
                continue
            sku = skus.get_sku(listing.sku_id)
            if sku is None:
                continue
            hidden = bool(raw.get("bunjang_hidden", False))
            views = int(raw.get("bunjang_views") or 0)
            likes = raw.get("bunjang_likes")
            remote_price = raw.get("bunjang_remote_price_krw")
            attrs = dict(sku.attributes)
            attrs["bunjang_views"] = views
            attrs["bunjang_hidden"] = hidden
            if isinstance(likes, int) and not isinstance(likes, bool):
                attrs["bunjang_likes"] = likes
            if (
                isinstance(remote_price, int)
                and not isinstance(remote_price, bool)
                and remote_price > 0
            ):
                attrs["bunjang_remote_price_krw"] = remote_price
            if raw.get("bunjang_modified_at"):
                attrs["bunjang_modified_at"] = str(raw["bunjang_modified_at"])
            payload = dict(listing.channel_payload)
            payload["bunjang_views"] = views
            payload["bunjang_hidden"] = hidden
            if isinstance(likes, int) and not isinstance(likes, bool):
                payload["bunjang_likes"] = likes
            if (
                isinstance(remote_price, int)
                and not isinstance(remote_price, bool)
                and remote_price > 0
            ):
                payload["bunjang_remote_price_krw"] = remote_price
            try:
                skus.update_sku(
                    sku.sku_id,
                    expected_lock_version=sku.lock_version,
                    attributes=attrs,
                )
                listings.update_listing(
                    listing.listing_id,
                    last_synced_at=now_iso,
                    channel_payload=payload,
                )
                refreshed += 1
            except Exception:
                continue
        return refreshed

    def import_bunjang_sold_orders(
        self,
        *,
        days: int = 90,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Import Bunjang sold orders (both ledger-known & historical) into the OS ledger."""
        from nnos.domain.metadata_repair import infer_sku_metadata

        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        outcomes = SaleOutcomeRepository(self.db)
        adapters = [
            adapter
            for adapter in self.channel_registry.list_by_channel(ChannelCode.BUNJANG)
            if isinstance(adapter, BunjangAdapter) and adapter.account_id == "default"
        ]
        if not adapters:
            raise RuntimeError("번개장터 기본 계정 어댑터가 연결되지 않았습니다.")
        adapter = adapters[0]

        if progress_callback is not None:
            progress_callback(0, 0, f"번개장터 최근 {days}일 판매완료 주문 수집 중…")
        sold_orders = adapter.fetch_sold_orders(days=days)
        updated_existing = 0
        imported_new = 0
        skipped_already_sold = 0
        failed_count = 0
        newly_sold_sku_ids: list[str] = []
        total = len(sold_orders)

        for idx, order in enumerate(sold_orders, start=1):
            pid = str(order.get("remote_listing_id") or "").strip()
            title = str(order.get("title") or "").strip() or f"번개 판매상품 {pid}"
            price_krw = int(order.get("price_krw") or 0)
            sold_at = str(order.get("sold_at") or kst_now().isoformat(timespec="seconds"))
            remote_url = str(
                order.get("remote_url") or f"https://m.bunjang.co.kr/products/{pid}"
            )
            if progress_callback is not None:
                progress_callback(idx, total, f"번장 판매완료 반영 ({idx}/{total}) · {title[:20]}")
            if not pid or price_krw <= 0:
                failed_count += 1
                continue

            existing_listing = listings.find_by_remote_listing(
                channel_code=ChannelCode.BUNJANG,
                account_id=adapter.account_id,
                remote_listing_id=pid,
            )
            if existing_listing is not None:
                existing_sku = skus.get_sku(existing_listing.sku_id)
                if existing_sku is None:
                    failed_count += 1
                    continue
                if existing_sku.state == SkuState.SOLD:
                    skipped_already_sold += 1
                    continue
                try:
                    skus.update_sku(
                        existing_sku.sku_id,
                        expected_lock_version=existing_sku.lock_version,
                        state=SkuState.SOLD,
                        sold_channel=ChannelCode.BUNJANG,
                        sold_account_id=adapter.account_id,
                        sold_reference_url=remote_url,
                        final_sold_price=price_krw,
                        sold_at=sold_at,
                    )
                    if existing_listing.listing_status != ListingStatus.SOLD_HERE:
                        try:
                            listings.transition_listing(
                                existing_listing.listing_id,
                                ListingStatus.SOLD_HERE,
                                expected_from=existing_listing.listing_status,
                                now=sold_at,
                            )
                        except Exception:
                            pass
                    if outcomes.get_for_sku(existing_sku.sku_id) is None and price_krw > 0:
                        existing_gender = getattr(
                            existing_sku.gender_target,
                            "value",
                            str(existing_sku.gender_target or ""),
                        )
                        existing_tier = str(
                            existing_sku.attributes.get("market_tier") or "MAINSTREAM"
                        )
                        existing_season = str(
                            existing_sku.attributes.get("garment_season") or "ALL_SEASON"
                        )
                        outcomes.upsert_sale_outcome(
                            sku_id=existing_sku.sku_id,
                            channel_code=ChannelCode.BUNJANG.value,
                            final_sold_price_krw=price_krw,
                            initial_list_price_krw=existing_sku.base_list_price_krw or price_krw,
                            brand=existing_sku.brand,
                            category=existing_sku.category,
                            size=existing_sku.size,
                            gender_target=existing_gender,
                            market_tier=existing_tier,
                            garment_season=existing_season,
                            sold_at=sold_at,
                            source="BUNJANG_SYNC",
                        )
                    updated_existing += 1
                    newly_sold_sku_ids.append(existing_sku.sku_id)
                except Exception:
                    failed_count += 1
                continue

            # Historical / post-reset sold order not yet in OS ledger -> import as SOLD SKU
            try:
                title_brand, title_size = self._parse_title_brand_and_size(title)
                inferred = infer_sku_metadata(
                    title=title,
                    current_brand=title_brand,
                    current_size=title_size,
                    price_krw=price_krw,
                )
                sku_id = skus.import_bunjang_recovery_sku(
                    pid=pid,
                    title=title,
                    price_krw=price_krw,
                    description="",
                    images=(),
                    account_id=adapter.account_id,
                    bunjang_hidden=True,
                    brand=inferred.brand,
                    size=inferred.size,
                    category=inferred.category,
                    gender_target=inferred.gender_target,
                    garment_season=inferred.garment_season,
                    market_tier=inferred.market_tier,
                    synced_now=True,
                    allow_empty_images=True,
                )
                if sku_id is None:
                    skipped_already_sold += 1
                    continue
                created_sku = skus.get_sku(sku_id)
                if created_sku is not None:
                    skus.update_sku(
                        created_sku.sku_id,
                        expected_lock_version=created_sku.lock_version,
                        state=SkuState.SOLD,
                        sold_channel=ChannelCode.BUNJANG,
                        sold_account_id=adapter.account_id,
                        sold_reference_url=remote_url,
                        final_sold_price=price_krw,
                        sold_at=sold_at,
                    )
                created_listing = listings.find_by_remote_listing(
                    channel_code=ChannelCode.BUNJANG,
                    account_id=adapter.account_id,
                    remote_listing_id=pid,
                )
                if (
                    created_listing is not None
                    and created_listing.listing_status != ListingStatus.SOLD_HERE
                ):
                    try:
                        listings.transition_listing(
                            created_listing.listing_id,
                            ListingStatus.SOLD_HERE,
                            expected_from=created_listing.listing_status,
                            now=sold_at,
                        )
                    except Exception:
                        pass
                if outcomes.get_for_sku(sku_id) is None and price_krw > 0:
                    inferred_gender = getattr(
                        inferred.gender_target,
                        "value",
                        str(inferred.gender_target or ""),
                    )
                    inferred_tier = getattr(
                        inferred.market_tier,
                        "value",
                        str(inferred.market_tier or "MAINSTREAM"),
                    )
                    inferred_season = getattr(
                        inferred.garment_season,
                        "value",
                        str(inferred.garment_season or "ALL_SEASON"),
                    )
                    outcomes.upsert_sale_outcome(
                        sku_id=sku_id,
                        channel_code=ChannelCode.BUNJANG.value,
                        final_sold_price_krw=price_krw,
                        initial_list_price_krw=price_krw,
                        brand=inferred.brand,
                        category=inferred.category,
                        size=inferred.size,
                        gender_target=inferred_gender,
                        market_tier=inferred_tier,
                        garment_season=inferred_season,
                        sold_at=sold_at,
                        source="BUNJANG_SYNC",
                    )
                imported_new += 1
                newly_sold_sku_ids.append(sku_id)
            except Exception as exc:
                logger.warning("Failed to import Bunjang sold order %s: %s", pid, exc)
                failed_count += 1

        band_cleanup = None
        if newly_sold_sku_ids and getattr(self, "storage", None) is not None:
            try:
                band_cleanup = self._dispatch_band_sale_cleanup(newly_sold_sku_ids)
            except Exception:
                band_cleanup = None

        return {
            "scanned_orders": total,
            "updated_existing_sold": updated_existing,
            "imported_new_sold": imported_new,
            "skipped_already_sold": skipped_already_sold,
            "failed_count": failed_count,
            "band_cleanup": band_cleanup,
        }

    def repair_inventory_metadata(
        self,
        sku_ids: Sequence[str] | None = None,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, int]:
        """Deterministically repair brand, category, gender, size, season, and 3-tier."""
        from nnos.domain.metadata_repair import infer_sku_metadata

        repository = SkuRepository(self.db)
        if sku_ids:
            targets = [
                sku
                for sid in dict.fromkeys(str(s) for s in sku_ids if str(s))
                if (sku := repository.get_sku(sid)) is not None
            ]
        else:
            targets = [
                sku
                for state in SkuState
                if state != SkuState.LIQUIDATED
                for sku in repository.list_by_state(state)
            ]

        total = len(targets)
        updated = 0
        skipped_locked = 0
        for index, sku in enumerate(targets, start=1):
            if progress_callback is not None:
                progress_callback(
                    index, total, f"메타 보정 중 ({index}/{total}) · {sku.title[:22]}"
                )
            attrs = dict(sku.attributes or {})
            raw_locked = attrs.get("manual_locked_fields", [])
            locked = {
                str(item)
                for item in (raw_locked if isinstance(raw_locked, list) else [])
            }
            inferred = infer_sku_metadata(
                title=sku.title,
                description=sku.description,
                current_brand=sku.brand,
                current_category=sku.category,
                current_gender=sku.gender_target,
                current_size=sku.size,
                bunjang_category_id=str(attrs.get("bunjang_category_id") or ""),
                price_krw=sku.base_list_price_krw,
                attributes=attrs,
            )
            changes: dict[str, object] = {}
            if "brand" not in locked and inferred.brand != sku.brand:
                changes["brand"] = inferred.brand
            if "category" not in locked and inferred.category != sku.category:
                changes["category"] = inferred.category
            if "gender_target" not in locked and inferred.gender_target != sku.gender_target:
                changes["gender_target"] = inferred.gender_target
            if "size" not in locked and inferred.size != sku.size:
                changes["size"] = inferred.size

            attr_changed = False
            if str(attrs.get("garment_season") or "").upper() != inferred.garment_season:
                attrs["garment_season"] = inferred.garment_season
                attr_changed = True
            if str(attrs.get("market_tier") or "").upper() != inferred.market_tier:
                attrs["market_tier"] = inferred.market_tier
                attr_changed = True
            if "category" in changes or "gender_target" in changes:
                final_cat = str(changes.get("category", sku.category))
                final_gender = changes.get("gender_target", sku.gender_target)
                new_cat_id = resolve_category_id(final_cat, final_gender)
                if new_cat_id and str(attrs.get("bunjang_category_id") or "") != str(new_cat_id):
                    attrs["bunjang_category_id"] = str(new_cat_id)
                    attr_changed = True
                attrs["bunjang_dirty"] = True
                attr_changed = True
            if attr_changed:
                changes["attributes"] = attrs

            if not changes:
                if locked:
                    skipped_locked += 1
                continue
            repository.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                **changes,
            )
            updated += 1

        return {
            "scanned": total,
            "updated": updated,
            "skipped_locked": skipped_locked,
        }

    def strip_phrases_from_skus(
        self,
        sku_ids: Sequence[str] | None,
        phrases: Sequence[str],
        *,
        clean_os: bool = True,
        clean_bunjang: bool = True,
        clean_band: bool = True,
        mark_bunjang_dirty: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Remove unwanted phrases (e.g. 당일배송/급매) across OS, Bunjang, and Band copies."""
        cleaned_phrases = [
            str(phrase).strip()
            for phrase in dict.fromkeys(phrases)
            if str(phrase).strip()
        ]
        if not cleaned_phrases:
            return {
                "scanned": 0,
                "updated": 0,
                "applied_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "changed_sku_ids": [],
                "bunjang_ready_sku_ids": [],
            }

        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        if sku_ids:
            targets = [
                sku
                for sid in dict.fromkeys(str(s) for s in sku_ids if str(s))
                if (sku := repository.get_sku(sid)) is not None
            ]
        else:
            targets = [
                sku
                for state in SkuState
                if state not in {SkuState.SOLD, SkuState.LIQUIDATED}
                for sku in repository.list_by_state(state)
            ]

        def _strip_text(value: str) -> str:
            text = value
            for phrase in cleaned_phrases:
                text = re.sub(re.escape(phrase), "", text, flags=re.IGNORECASE)
            # Clean empty brackets/parens left behind after stripping phrases
            text = re.sub(r"[\[\(\【\<]\s*[\]\)\】\>]", "", text)
            lines = [re.sub(r"[ 	]{2,}", " ", line).strip() for line in text.splitlines()]
            # Collapse consecutive blank lines
            compact: list[str] = []
            for line in lines:
                if not line and (not compact or not compact[-1]):
                    continue
                compact.append(line)
            while compact and not compact[-1]:
                compact.pop()
            return "\n".join(compact).strip()

        def _strip_single_line(value: str) -> str:
            cleaned = _strip_text(value).replace("\n", " ")
            cleaned = re.sub(r"\s{2,}", " ", cleaned)
            cleaned = re.sub(r"^[\s·/\-_|]+|[\s·/\-_|]+$", "", cleaned)
            return cleaned.strip()

        total = len(targets)
        updated_ids: list[str] = []
        bunjang_ready_ids: list[str] = []
        skipped_count = 0
        if progress_callback is not None and total > 0:
            progress_callback(0, total, f"문구 정리 준비 · 총 {total:,}벌")

        for index, sku in enumerate(targets, start=1):
            if progress_callback is not None:
                short_title = (sku.title or sku.sku_code).strip()[:24]
                progress_callback(index, total, f"문구 정리 · {short_title}")

            changes: dict[str, Any] = {}
            dirty_additions: set[str] = set()
            attrs = dict(sku.attributes or {})
            attrs_changed = False

            if clean_os:
                new_title = _strip_single_line(sku.title)
                if new_title != sku.title and new_title:
                    changes["title"] = new_title
                    dirty_additions.add("title")
                new_desc = _strip_text(sku.description)
                if new_desc != sku.description:
                    changes["description"] = new_desc
                    dirty_additions.add("description")

            copies_raw = attrs.get("platform_copies")
            copies = dict(copies_raw) if isinstance(copies_raw, Mapping) else {}
            copies_changed = False

            for channel_key, enabled in (("bunjang", clean_bunjang), ("band", clean_band)):
                if not enabled:
                    continue
                entry_raw = copies.get(channel_key)
                if not isinstance(entry_raw, Mapping):
                    continue
                entry = dict(entry_raw)
                entry_changed = False
                if isinstance(entry.get("title"), str):
                    stripped = _strip_single_line(entry["title"])
                    if stripped != entry["title"] and stripped:
                        entry["title"] = stripped
                        entry_changed = True
                        if channel_key == "bunjang":
                            dirty_additions.add("title")
                if isinstance(entry.get("body"), str):
                    stripped = _strip_text(entry["body"])
                    if stripped != entry["body"]:
                        entry["body"] = stripped
                        entry_changed = True
                        if channel_key == "bunjang":
                            dirty_additions.add("description")
                if entry_changed:
                    copies[channel_key] = entry
                    copies_changed = True

            if copies_changed:
                attrs["platform_copies"] = copies
                attrs_changed = True

            if not changes and not attrs_changed:
                skipped_count += 1
                continue

            has_bunjang_listing = any(
                listing.channel_code == ChannelCode.BUNJANG and listing.remote_listing_id
                for listing in listings.list_for_sku(sku.sku_id)
            )
            if mark_bunjang_dirty and has_bunjang_listing:
                existing_dirty = attrs.get("bunjang_dirty_fields", [])
                merged_dirty = set(
                    str(field) for field in existing_dirty
                ) if isinstance(existing_dirty, list) else set()
                merged_dirty.update(dirty_additions or {"title", "description"})
                attrs["bunjang_dirty_fields"] = sorted(merged_dirty)
                attrs_changed = True
                bunjang_ready_ids.append(sku.sku_id)

            if attrs_changed:
                changes["attributes"] = attrs

            repository.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                **changes,
            )
            updated_ids.append(sku.sku_id)

        return {
            "scanned": total,
            "updated": len(updated_ids),
            "applied_count": len(updated_ids),
            "failed_count": 0,
            "skipped_count": skipped_count,
            "changed_sku_ids": updated_ids,
            "bunjang_ready_sku_ids": bunjang_ready_ids,
        }

    def warm_bunjang_role_tabs(
        self,
        *,
        stagger_sec: float = 0.5,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, str]:
        """Pre-warm Bunjang role tabs (sync, bulk, manage, instant) without bottlenecking."""
        from nnos.channels.bunjang.selectors import BUNJANG_ROLE_URLS

        adapters = [
            adapter
            for adapter in self.channel_registry.list_by_channel(ChannelCode.BUNJANG)
            if isinstance(adapter, BunjangAdapter)
        ]
        if not adapters:
            raise RuntimeError("번개장터 어댑터가 연결되지 않았습니다.")
        transport = adapters[0].transport
        with transport.acquire_session("bunjang_warmup"):
            return transport.warm_role_tabs(
                BUNJANG_ROLE_URLS,
                stagger_sec=stagger_sec,
                progress_callback=progress_callback,
            )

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

    @staticmethod
    def _parse_band_sold_datetime(raw: str, fallback: datetime) -> datetime:
        cleaned = str(raw or "").strip()
        if not cleaned:
            return fallback
        normalized = cleaned.replace(".", "-").replace("/", "-").replace("Z", "+00:00")
        for candidate in (normalized, normalized[:19], normalized[:10]):
            try:
                parsed = datetime.fromisoformat(candidate)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=fallback.tzinfo)
                return parsed
            except ValueError:
                continue
        return fallback

    def list_band_sold_bunjang_cleanup_targets(
        self,
        *,
        grace_days: int = 7,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """List non-Bunjang sold SKUs still on Bunjang past the 7-day grace window."""
        from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

        try:
            CoreSyncOrchestrator(self.db).reconcile_band_sold_to_os(
                grace_days=grace_days
            )
        except Exception:
            pass

        current_now = now or kst_now()
        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        band_posted_by_sku: dict[str, str] = {}
        try:
            with self.db.read_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT x.sku_id, bp.posted_at
                    FROM cross_channel_links AS x
                    JOIN band_ledger_posts AS bp ON bp.band_pid = x.remote_pid
                    WHERE LOWER(x.channel_code) = 'band'
                      AND x.match_status != 'UNLINKED'
                      AND COALESCE(bp.posted_at, '') != '';
                    """
                ).fetchall()
            for row in rows:
                sid = str(row["sku_id"] or "").strip()
                pat = str(row["posted_at"] or "").strip()
                if sid and pat and sid not in band_posted_by_sku:
                    band_posted_by_sku[sid] = pat
        except Exception:
            pass

        targets: list[dict[str, Any]] = []
        for sku in repository.list_by_state(SkuState.SOLD):
            if sku.sold_channel in {None, ChannelCode.BUNJANG}:
                continue
            if bool(sku.attributes.get("bunjang_deleted_after_3d")):
                continue
            bj_listings = [
                item
                for item in listings.list_for_sku(sku.sku_id)
                if item.channel_code == ChannelCode.BUNJANG
                and item.remote_listing_id
                and item.listing_status != ListingStatus.DELISTED
            ]
            if not bj_listings:
                continue
            sold_raw = str(
                sku.attributes.get("band_sold_at")
                or band_posted_by_sku.get(sku.sku_id)
                or sku.sold_at
                or ""
            ).strip()
            sold_dt = self._parse_band_sold_datetime(sold_raw, current_now)
            days_elapsed = max(0.0, (current_now - sold_dt).total_seconds() / 86400.0)
            targets.append(
                {
                    "sku_id": sku.sku_id,
                    "sku_code": sku.sku_code,
                    "title": sku.title,
                    "sold_at": sold_raw,
                    "days_elapsed": round(days_elapsed, 1),
                    "eligible": days_elapsed >= float(max(1, int(grace_days))),
                    "remote_listing_ids": [
                        str(item.remote_listing_id) for item in bj_listings
                    ],
                }
            )
        targets.sort(key=lambda item: float(item["days_elapsed"]), reverse=True)
        return targets

    def cleanup_band_sold_bunjang_after_grace(
        self,
        *,
        grace_days: int = 7,
        dry_run: bool = False,
        now: datetime | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Remove Bunjang listings for non-Bunjang sold SKUs past 7-day grace, keeping OS SOLD."""
        current_now = now or kst_now()
        now_iso = current_now.isoformat(timespec="seconds")
        targets = self.list_band_sold_bunjang_cleanup_targets(
            grace_days=grace_days, now=current_now
        )
        eligible = [item for item in targets if item["eligible"]]
        waiting = [item for item in targets if not item["eligible"]]
        if dry_run or not eligible:
            return {
                "checked_count": len(targets),
                "eligible_count": len(eligible),
                "waiting_grace_count": len(waiting),
                "deleted_count": 0,
                "failed_count": 0,
                "deleted_sku_ids": [],
                "failed": [],
            }

        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        adapter_batches: list[tuple[BunjangAdapter, list[Any]]] = []
        failed: list[dict[str, str]] = []
        for idx, entry in enumerate(eligible, start=1):
            sku_id = str(entry["sku_id"])
            if progress_callback is not None:
                progress_callback(
                    idx - 1,
                    len(eligible),
                    f"3일 경과 정리 준비 · {entry['title'][:20]}",
                )
            for listing in listings.list_for_sku(sku_id):
                if (
                    listing.channel_code != ChannelCode.BUNJANG
                    or not listing.remote_listing_id
                    or listing.listing_status == ListingStatus.DELISTED
                ):
                    continue
                adapter = self.channel_registry.find(ChannelCode.BUNJANG, listing.account_id)
                if not isinstance(adapter, BunjangAdapter):
                    failed.append({"sku_id": sku_id, "error": "번개장터 어댑터 미연결"})
                    continue
                batch = next(
                    (items for cur, items in adapter_batches if cur is adapter),
                    None,
                )
                if batch is None:
                    batch = []
                    adapter_batches.append((adapter, batch))
                batch.append(listing)

        deleted_sku_ids: list[str] = []
        for adapter, batch in adapter_batches:
            outcomes = adapter.delete_listings_remote_batch(batch)
            for listing in batch:
                outcome = outcomes.get(listing.listing_id)
                if outcome is not None and outcome.succeeded and outcome.verified:
                    with self.db.write_transaction():
                        listings.transition_listing(
                            listing.listing_id,
                            ListingStatus.DELISTED,
                            expected_from=listing.listing_status,
                            now=now_iso,
                            error_detail="",
                        )
                        sku = repository.get_sku(listing.sku_id)
                        if sku is not None:
                            attrs = dict(sku.attributes)
                            attrs["bunjang_deleted_after_3d"] = True
                            attrs["bunjang_deleted_at"] = now_iso
                            attrs["bunjang_hidden"] = True
                            repository.update_sku(
                                sku.sku_id,
                                expected_lock_version=sku.lock_version,
                                attributes=attrs,
                            )
                    if listing.sku_id not in deleted_sku_ids:
                        deleted_sku_ids.append(listing.sku_id)
                else:
                    detail = outcome.error_detail if outcome is not None else "삭제 응답 미확인"
                    failed.append({"sku_id": listing.sku_id, "error": detail})

        if progress_callback is not None:
            progress_callback(len(eligible), len(eligible), "밴드 판매 3일 경과 번장 정리 완료")
        return {
            "checked_count": len(targets),
            "eligible_count": len(eligible),
            "waiting_grace_count": len(waiting),
            "deleted_count": len(deleted_sku_ids),
            "failed_count": len(failed),
            "deleted_sku_ids": deleted_sku_ids,
            "failed": failed,
        }
