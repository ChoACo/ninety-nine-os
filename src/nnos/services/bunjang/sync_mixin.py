from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from typing import cast

from .. import (
    _BUNJANG_FOLDER_NAME,
    _BUNJANG_IMAGE_SUFFIXES,
    Any,
    BunjangAdapter,
    Callable,
    ChannelCode,
    ListingRepository,
    ListingStatus,
    Mapping,
    OutboxJobStatus,
    OutboxJobType,
    OutboxRepository,
    Path,
    RuntimeServiceMixin,
    SaleOutcomeRepository,
    Sku,
    SkuRepository,
    SkuState,
    _recovery_image_sort_key,
    _sha256_path,
    ingest_paths_to_vault_parallel,
    json,
    logger,
)
from .common import kst_now


class BunjangSyncMixin(RuntimeServiceMixin):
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
            listing.sku_id
            for listing in bunjang_listings
            if str(listing.remote_listing_id or "").strip()
            and listing.listing_status != ListingStatus.DRAFT
        }
        draft_or_unlinked_sku_ids = {
            listing.sku_id
            for listing in bunjang_listings
            if not str(listing.remote_listing_id or "").strip()
            or listing.listing_status == ListingStatus.DRAFT
        }
        eligible_skus = [
            sku
            for state in (
                SkuState.SOURCED,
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
            if sku.sku_id not in linked_sku_ids
            and (
                not str(sku.attributes.get("bunjang_pid") or "").strip()
                or sku.sku_id in draft_or_unlinked_sku_ids
            )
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
        scanned_visible_count = 0
        scanned_hidden_count = 0
        unregistered_count = 0
        auto_linked_count = 0
        unconfirmed_count = 0
        sold_detected_count = 0
        remote_absent_count = 0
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
                and (
                    not str(sku.attributes.get("bunjang_pid") or "").strip()
                    or sku.sku_id in draft_or_unlinked_sku_ids
                )
                and not any(
                    str(listing.remote_listing_id or "").strip()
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
                hidden = raw_product.get("bunjang_hidden")
                if isinstance(hidden, bool):
                    scanned_hidden_count += int(hidden)
                    scanned_visible_count += int(not hidden)
                listing = by_pid.get(remote_id)
                if listing is None:
                    unregistered_count += 1
                    continue
                if not isinstance(hidden, bool):
                    continue
                matched_count += 1
                hidden_count += int(hidden)
                visible_count += int(not hidden)
                synced_sku_ids.add(listing.sku_id)

                synced_at = kst_now().isoformat(timespec="seconds")
                payload = dict(listing.channel_payload)
                payload.update(
                    {
                        "bunjang_hidden": hidden,
                        "bunjang_remote_absent": False,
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
                remote_img = str(
                    raw_product.get("bunjang_image_url") or raw_product.get("image_url") or ""
                ).strip()
                if remote_img.startswith(("http://", "https://")):
                    payload["bunjang_image_url"] = remote_img
                    existing_imgs = payload.get("image_urls")
                    if not isinstance(existing_imgs, list) or not existing_imgs:
                        payload["image_urls"] = [remote_img]
                raw_img_list = raw_product.get("image_urls")
                if isinstance(raw_img_list, (list, tuple)):
                    clean_imgs = [
                        str(u).strip()
                        for u in raw_img_list
                        if str(u).strip().startswith(("http://", "https://"))
                    ]
                    if clean_imgs:
                        payload["image_urls"] = clean_imgs
                        if not payload.get("bunjang_image_url"):
                            payload["bunjang_image_url"] = clean_imgs[0]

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
                                "bunjang_remote_absent": False,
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
                    fetched_pids = fetch_sold(days=30)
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
                synced_at = kst_now().isoformat(timespec="seconds")
                try:
                    with self.db.write_transaction():
                        current_listing = listings.get_listing(
                            missing_listing.listing_id
                        )
                        current_sku = skus.get_sku(missing_listing.sku_id)
                        if current_listing is None or current_sku is None:
                            raise RuntimeError("판매완료 PID의 원장 상품/리스팅을 찾지 못했습니다.")
                        if current_sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                            continue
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
            if remote_pids and not failures:
                from nnos.ledger.bunjang_head import mark_remote_absent_listings

                with self.db.write_transaction() as conn:
                    absent_res = mark_remote_absent_listings(
                        conn,
                        account_id=adapter.account_id,
                        live_remote_pids=remote_pids,
                        recent_sold_pids=recent_sold_pids,
                        now_iso=kst_now().isoformat(timespec="seconds"),
                    )
                    remote_absent_count += int(absent_res.get("archived_count") or 0)
            if progress_callback is not None:
                progress_callback(
                    adapter_index,
                    len(adapters),
                    f"{adapter.account_id} · {len(products):,}건",
                )

        result: dict[str, Any] = {
            "total": matched_count,
            "matched_count": matched_count,
            "visible_count": visible_count,
            "hidden_count": hidden_count,
            "scanned_visible_count": scanned_visible_count,
            "scanned_hidden_count": scanned_hidden_count,
            "remote_absent_count": remote_absent_count,
            "unregistered_count": unregistered_count,
            "auto_linked_count": auto_linked_count,
            "unconfirmed_count": unconfirmed_count,
            "sold_detected_count": sold_detected_count,
            "scanned_pages": scanned_pages,
            "scanned_rows": scanned_rows,
            "synced_sku_ids": sorted(synced_sku_ids),
        }
        with self.db.write_transaction() as conn:
            cleanup_cursor = conn.execute(
                """
                UPDATE channel_listings
                SET listing_status = 'DELISTED', updated_at = ?
                WHERE LOWER(channel_code) = 'bunjang'
                  AND listing_status = 'DRAFT'
                  AND COALESCE(remote_listing_id, '') = ''
                  AND EXISTS (
                      SELECT 1 FROM skus
                      WHERE skus.sku_id = channel_listings.sku_id
                        AND skus.state IN ('SOLD', 'LIQUIDATED')
                  );
                """,
                (kst_now().isoformat(timespec="seconds"),),
            )
            result["sold_draft_cleanup_count"] = max(0, int(cleanup_cursor.rowcount or 0))
            from nnos.ledger.bunjang_head import deduplicate_bunjang_listings
            from nnos.ledger.sku_head import reconcile_sku_state_invariants

            now_sync_iso = kst_now().isoformat(timespec="seconds")
            bj_dedup = deduplicate_bunjang_listings(conn, now_iso=now_sync_iso)
            sku_heal = reconcile_sku_state_invariants(conn, now_iso=now_sync_iso)
            result["bunjang_dedup_removed"] = int(bj_dedup.get("removed_rows", 0))
            result["sku_state_healed"] = int(sku_heal.get("total_healed", 0))
        if failures:
            result["failed_count"] = len(failures)
            result["failed"] = failures
        if matched_count and not failures:
            self._mark_bunjang_session_verified()
        return result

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
            raw_sold_at = str(order.get("sold_at") or "").strip()
            raw_sale_date = str(order.get("sale_date") or "").strip()[:10]
            if len(raw_sold_at) >= 10 and raw_sold_at[4:5] == "-" and raw_sold_at[7:8] == "-":
                sold_at = raw_sold_at
            elif len(raw_sale_date) == 10 and raw_sale_date[4:5] == "-":
                sold_at = f"{raw_sale_date}T12:00:00+09:00"
            else:
                sold_at = kst_now().isoformat(timespec="seconds")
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
                        except Exception as exc:
                            logger.debug(
                                "Ignored %s in import_bunjang_sold_orders: %s",
                                type(exc).__name__, exc,
                            )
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

            # Historical / post-reset sold order not in OS inventory -> store ONLY in
            # historical_sale_records (never create photo-less unregistered ghost SKUs).
            try:
                title_brand, title_size = self._parse_title_brand_and_size(title)
                inferred = infer_sku_metadata(
                    title=title,
                    current_brand=title_brand,
                    current_size=title_size,
                    price_krw=price_krw,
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
                ext_order_id = str(order.get("order_id") or "").strip() or f"pid-{pid}"
                sold_month = (
                    int(sold_at[5:7])
                    if len(sold_at) >= 7 and sold_at[5:7].isdigit()
                    else 1
                )
                record_id = f"bj-hist-{pid}-{ext_order_id}"[:64]
                now_iso = kst_now().isoformat(timespec="seconds")
                with self.db.write_transaction() as conn:
                    dup = conn.execute(
                        "SELECT 1 FROM historical_sale_records "
                        "WHERE UPPER(channel_code) = 'BUNJANG' "
                        "  AND (remote_listing_id = ? OR external_order_id = ?) LIMIT 1;",
                        (pid, ext_order_id),
                    ).fetchone()
                    if dup is not None:
                        skipped_already_sold += 1
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO historical_sale_records (
                            record_id, external_order_id, remote_listing_id,
                            channel_code, raw_title, brand, category, size,
                            market_tier, garment_season, sold_price_krw,
                            sold_at, sold_month, source, imported_at
                        ) VALUES (?, ?, ?, 'BUNJANG', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'BUNJANG_SYNC', ?);
                        """,
                        (
                            record_id,
                            ext_order_id,
                            pid,
                            title,
                            str(inferred.brand or ""),
                            str(inferred.category or ""),
                            str(inferred.size or ""),
                            inferred_tier,
                            inferred_season,
                            price_krw,
                            sold_at,
                            sold_month,
                            now_iso,
                        ),
                    )
                imported_new += 1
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
