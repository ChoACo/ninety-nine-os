"""Direct Bunjang Proshop live registration queue sync and SKU ledger recovery."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.bunjang.common import kst_now


def sync_bunjang_registration_queue_impl(
    service: Any,
    *,
    lookback_days: int = 2,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Sync directly from Bunjang Proshop live queue rows and promote published SKUs."""
    from nnos.channels.bunjang.exporter import sanitize_bunjang_title
    from nnos.channels.bunjang.selectors import (
        BULK_UPLOAD_QUEUE_URL,
        BUNJANG_MANAGE_URL,
        BUNJANG_ROLE_URLS,
    )

    def _title_keys(raw_title: str) -> tuple[str, ...]:
        keys: list[str] = []
        for candidate in (raw_title or "", sanitize_bunjang_title(raw_title or "")):
            norm = " ".join(candidate.split()).casefold()
            if norm and norm not in keys:
                keys.append(norm)
            compact = "".join(norm.split())
            if compact and compact not in keys:
                keys.append(compact)
        return tuple(keys)

    def _promote_state_to_listed(sku_id: str, current_state: SkuState, remote_id: str) -> None:
        chain: dict[SkuState, tuple[tuple[SkuState, str], ...]] = {
            SkuState.SOURCED: (
                (SkuState.PHOTOGRAPHED, "SKU_PHOTOGRAPHED"),
                (SkuState.ANALYZED, "SKU_ANALYZED"),
                (SkuState.LISTED, "SKU_LISTED"),
            ),
            SkuState.PHOTOGRAPHED: (
                (SkuState.ANALYZED, "SKU_ANALYZED"),
                (SkuState.LISTED, "SKU_LISTED"),
            ),
            SkuState.ANALYZED: ((SkuState.LISTED, "SKU_LISTED"),),
        }
        for target_state, event_type in chain.get(current_state, ()):
            service.unit_of_work.transition_sku_state(
                sku_id,
                target_state,
                event_type=event_type,
                actor="bunjang_queue_sync",
                payload={"remote_listing_id": remote_id},
            )

    repository = SkuRepository(service.db)
    listings = ListingRepository(service.db)
    queued_skus: list[Sku] = []
    unlisted_draft_skus: list[Sku] = []
    for state in SkuState:
        if state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            continue
        for sku in repository.list_by_state(state):
            q_status = str(sku.attributes.get("bunjang_queue_status") or "").upper()
            if q_status == "QUEUED":
                queued_skus.append(sku)
            elif state in {SkuState.SOURCED, SkuState.PHOTOGRAPHED, SkuState.ANALYZED}:
                has_active_bj = any(
                    item.channel_code == ChannelCode.BUNJANG
                    and item.listing_status == ListingStatus.ACTIVE
                    for item in listings.list_for_sku(sku.sku_id)
                )
                if not has_active_bj:
                    unlisted_draft_skus.append(sku)

    adapters = [
        adapter
        for adapter in service.channel_registry.list_by_channel(ChannelCode.BUNJANG)
        if isinstance(adapter, BunjangAdapter)
    ]
    if not adapters:
        raise RuntimeError("번개장터 어댑터가 연결되지 않았습니다.")
    adapter = adapters[0]
    transport = adapter.transport
    transport.register_role_tabs(BUNJANG_ROLE_URLS)

    total_steps = max(1, len(queued_skus) + len(unlisted_draft_skus) + 1)
    if progress_callback is not None:
        progress_callback(0, total_steps, "번장 실제 등록 대기 목록 조회 중…")

    promoted_ids: list[str] = []
    still_queued_ids: list[str] = []
    adopted_ids: list[str] = []
    live_queue_rows: list[dict[str, Any]] = []

    with transport.acquire_session("bunjang_queue_sync"):
        bulk_page = adapter._acquire_role_page(
            "bulk", BULK_UPLOAD_QUEUE_URL, navigate=True
        )
        queue_snapshot = adapter.read_registration_queue_snapshot(bulk_page)
        body_folded = str(queue_snapshot.get("body_folded") or "")
        body_compact = "".join(body_folded.split())
        raw_live_rows = queue_snapshot.get("rows")
        structured_rows: list[dict[str, str]] = (
            [dict(r) for r in raw_live_rows if isinstance(r, Mapping)]
            if isinstance(raw_live_rows, list)
            else []
        )

        now_iso = kst_now().isoformat()
        matched_sku_ids: set[str] = set()

        if structured_rows:
            # Primary path: Bunjang Proshop live queue rows are the source of truth.
            sku_by_key: dict[str, Sku] = {}
            for sku in (*queued_skus, *unlisted_draft_skus):
                for key in _title_keys(sku.title):
                    sku_by_key.setdefault(key, sku)

            queued_id_set = {sku.sku_id for sku in queued_skus}
            for row in structured_rows:
                row_title = str(row.get("title") or "").strip()
                sched_date = str(row.get("scheduled_date") or "").strip()
                category = str(row.get("category") or "").strip()
                details = str(row.get("details") or "").strip()

                matched_sku: Sku | None = None
                for key in _title_keys(row_title):
                    candidate = sku_by_key.get(key)
                    if candidate is not None and candidate.sku_id not in matched_sku_ids:
                        matched_sku = candidate
                        break

                if matched_sku is not None:
                    matched_sku_ids.add(matched_sku.sku_id)
                    if matched_sku.sku_id not in queued_id_set:
                        with service.db.write_transaction():
                            current = repository.get_sku(matched_sku.sku_id)
                            if current is not None:
                                attrs = dict(current.attributes)
                                attrs["bunjang_queue_status"] = "QUEUED"
                                attrs["bunjang_queued_at"] = str(
                                    attrs.get("bunjang_queued_at") or sched_date or now_iso
                                )
                                repository.update_sku(
                                    current.sku_id,
                                    expected_lock_version=current.lock_version,
                                    attributes=attrs,
                                )
                        adopted_ids.append(matched_sku.sku_id)
                    still_queued_ids.append(matched_sku.sku_id)
                    live_queue_rows.append(
                        {
                            "sku_id": matched_sku.sku_id,
                            "sku_code": matched_sku.sku_code,
                            "title": row_title or matched_sku.title,
                            "brand": matched_sku.brand or category or "-",
                            "category": category,
                            "price_krw": matched_sku.base_list_price_krw,
                            "scheduled_date": sched_date
                            or str(matched_sku.attributes.get("bunjang_queued_at") or "-")[:10],
                            "details": details,
                            "match_status": "LINKED",
                        }
                    )
                else:
                    live_queue_rows.append(
                        {
                            "sku_id": None,
                            "sku_code": "미연동",
                            "title": row_title,
                            "brand": category or "-",
                            "category": category,
                            "price_krw": None,
                            "scheduled_date": sched_date or "-",
                            "details": details,
                            "match_status": "UNMATCHED",
                        }
                    )

            missing_from_queue = [
                sku for sku in queued_skus if sku.sku_id not in matched_sku_ids
            ]
            remaining_unlisted = [
                sku for sku in unlisted_draft_skus if sku.sku_id not in matched_sku_ids
            ]
        else:
            # Fallback path when snapshot provides body_folded without structured rows.
            def _in_body(sku_title: str) -> bool:
                for key in _title_keys(sku_title):
                    if key in body_folded or key in body_compact:
                        return True
                return False

            missing_from_queue = []
            for sku in queued_skus:
                if _in_body(sku.title):
                    still_queued_ids.append(sku.sku_id)
                    matched_sku_ids.add(sku.sku_id)
                    live_queue_rows.append(
                        {
                            "sku_id": sku.sku_id,
                            "sku_code": sku.sku_code,
                            "title": sku.title or sku.sku_code,
                            "brand": sku.brand or "-",
                            "category": "",
                            "price_krw": sku.base_list_price_krw,
                            "scheduled_date": str(
                                sku.attributes.get("bunjang_queued_at") or "-"
                            )[:19].replace("T", " "),
                            "details": "",
                            "match_status": "LINKED",
                        }
                    )
                else:
                    missing_from_queue.append(sku)

            remaining_unlisted = []
            for sku in unlisted_draft_skus:
                if body_folded and _in_body(sku.title):
                    with service.db.write_transaction():
                        current = repository.get_sku(sku.sku_id)
                        if current is not None:
                            attrs = dict(current.attributes)
                            attrs["bunjang_queue_status"] = "QUEUED"
                            attrs["bunjang_queued_at"] = str(
                                attrs.get("bunjang_queued_at") or now_iso
                            )
                            repository.update_sku(
                                current.sku_id,
                                expected_lock_version=current.lock_version,
                                attributes=attrs,
                            )
                    still_queued_ids.append(sku.sku_id)
                    adopted_ids.append(sku.sku_id)
                    matched_sku_ids.add(sku.sku_id)
                    live_queue_rows.append(
                        {
                            "sku_id": sku.sku_id,
                            "sku_code": sku.sku_code,
                            "title": sku.title or sku.sku_code,
                            "brand": sku.brand or "-",
                            "category": "",
                            "price_krw": sku.base_list_price_krw,
                            "scheduled_date": now_iso[:19].replace("T", " "),
                            "details": "",
                            "match_status": "LINKED",
                        }
                    )
                else:
                    remaining_unlisted.append(sku)

        check_recent_candidates = list(missing_from_queue)
        if remaining_unlisted:
            check_recent_candidates.extend(remaining_unlisted)

        if check_recent_candidates:
            if progress_callback is not None:
                progress_callback(
                    1,
                    total_steps,
                    f"즉시 등록분 최근 {lookback_days}일 상품관리 대조 중…",
                )
            manage_page = adapter._acquire_role_page(
                "manage", BUNJANG_MANAGE_URL, navigate=True
            )
            recent_rows = (
                adapter._managed_product_rows(
                    manage_page,
                    wait_for_rows=False,
                    max_rows=max(20, len(check_recent_candidates) * 2),
                    lookback_days=lookback_days,
                )
                or []
            )
            by_title_price: dict[tuple[str, int], str] = {}
            by_title: dict[str, str] = {}
            for remote_id, title, price in recent_rows:
                for norm in _title_keys(title):
                    by_title_price.setdefault((norm, price), remote_id)
                    by_title.setdefault(norm, remote_id)

            missing_set = {sku.sku_id for sku in missing_from_queue}
            for idx, sku in enumerate(check_recent_candidates, start=1):
                remote_id = None
                for norm in _title_keys(sku.title):
                    remote_id = by_title_price.get(
                        (norm, sku.base_list_price_krw)
                    ) or by_title.get(norm)
                    if remote_id:
                        break
                if not remote_id:
                    if sku.sku_id in missing_set:
                        still_queued_ids.append(sku.sku_id)
                    continue
                existing_owner = listings.find_by_remote_listing(
                    channel_code=ChannelCode.BUNJANG,
                    account_id="default",
                    remote_listing_id=remote_id,
                )
                if existing_owner is not None and existing_owner.sku_id != sku.sku_id:
                    continue
                with service.db.write_transaction():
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
                        else:
                            listings.create_listing(
                                sku_id=current.sku_id,
                                channel_code=ChannelCode.BUNJANG,
                                account_id="default",
                                listing_status=ListingStatus.ACTIVE,
                                listed_price_krw=current.base_list_price_krw,
                                remote_listing_id=remote_id,
                                remote_url=f"https://m.bunjang.co.kr/products/{remote_id}",
                            )
                        _promote_state_to_listed(current.sku_id, current.state, remote_id)
                promoted_ids.append(sku.sku_id)
                if progress_callback is not None:
                    progress_callback(
                        min(idx + 1, total_steps),
                        total_steps,
                        f"노출 확인 완료 · {sku.title[:22]}",
                    )

    if progress_callback is not None:
        progress_callback(
            total_steps,
            total_steps,
            "번장 실제 대기열 동기화 완료",
        )
    return {
        "checked_count": len(queued_skus) + len(adopted_ids),
        "adopted_count": len(adopted_ids),
        "promoted_count": len(promoted_ids),
        "still_queued_count": len(still_queued_ids),
        "live_queue_count": len(live_queue_rows),
        "unmatched_live_count": sum(
            1 for row in live_queue_rows if row.get("match_status") != "LINKED"
        ),
        "adopted_sku_ids": adopted_ids,
        "promoted_sku_ids": promoted_ids,
        "still_queued_sku_ids": still_queued_ids,
        "live_queue_rows": live_queue_rows,
        "queue_snapshot": {
            k: v for k, v in queue_snapshot.items() if k not in {"body_folded", "rows"}
        },
    }

