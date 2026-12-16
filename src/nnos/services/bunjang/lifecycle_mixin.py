from __future__ import annotations

import logging

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import re

from .. import (
    DEFAULT_MARKDOWN_RULES,
    KST,
    Any,
    BandRotationRepository,
    BunjangAdapter,
    Callable,
    ChannelCode,
    ListingRepository,
    ListingStatus,
    Mapping,
    MutationOutcome,
    Path,
    RuntimeServiceMixin,
    Sequence,
    Sku,
    SkuRepository,
    SkuState,
    date,
    datetime,
    json,
    replace,
    resolve_category_id,
    season_status_for_month,
)
from .common import kst_now

logger = logging.getLogger(__name__)


class BunjangLifecycleMixin(RuntimeServiceMixin):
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
                    except Exception as exc:
                        logger.debug(
                            "Ignored %s in commit_deleted_page: %s",
                            type(exc).__name__, exc,
                        )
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
                    except Exception as exc:
                        logger.debug(
                            "Ignored %s in commit_hidden_page: %s",
                            type(exc).__name__, exc,
                        )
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
        except Exception as exc:
            logger.debug(
                "Ignored %s in list_band_sold_bunjang_cleanup_targets: %s",
                type(exc).__name__, exc,
            )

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
        except Exception as exc:
            logger.debug(
                "Ignored %s in list_band_sold_bunjang_cleanup_targets: %s",
                type(exc).__name__, exc,
            )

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
