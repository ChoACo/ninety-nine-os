"""BAND sale reconciliation and cross-channel visibility guards.

This module owns the read-only BAND sold-signal normalization, SKU matching,
OS sale marking, and the Bunjang hide-only cross-check.  Remote Bunjang
listings are never deleted here; the deprecated delete-named entry point stays
as a hide-only compatibility alias.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from re import IGNORECASE, compile
from typing import Any

from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.domain.normalization import normalize_exact_match_title
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE, normalize_brand_key
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

from .cashflow_models import emit_progress

_SIZE_TOKEN_RE = compile(
    r"(?<![A-Za-z0-9])(?:4XL|3XL|2XL|XXXXL|XXXL|XXL|XXS|XL|XS|S|M|L|"
    r"FREE|ONE\s*SIZE|프리(?:사이즈)?|\d{2,3})(?![A-Za-z0-9])",
    IGNORECASE,
)
_BRAND_ALIASES = sorted(
    (
        (normalize_brand_key(alias), canonical)
        for canonical, aliases in BRAND_ALIAS_TABLE.items()
        for alias in (canonical, *aliases)
        if normalize_brand_key(alias)
    ),
    key=lambda item: (-len(item[0]), item[0]),
)


def normalized_brand_evidence(brand: object, title: object) -> set[str]:
    raw_brand = normalize_brand_key(brand)
    raw_title = normalize_brand_key(title)
    found = {
        canonical
        for alias, canonical in _BRAND_ALIASES
        if alias and (alias in raw_brand or alias in raw_title)
    }
    if not found and raw_brand:
        found.add(f"RAW:{raw_brand}")
    return found


_SIZE_EQUIVALENCE: dict[str, str] = {
    "XXXXL": "4XL",
    "XXXL": "3XL",
    "XXL": "2XL",
    "ONESIZE": "FREE",
    "프리": "FREE",
    "프리사이즈": "FREE",
}


def canonical_size_token(token: str) -> str:
    compact = "".join(str(token or "").upper().split())
    return _SIZE_EQUIVALENCE.get(compact, compact)


def _size_evidence(size: object, title: object) -> set[str]:
    values = f"{size or ''} {title or ''}"
    return {
        canonical_size_token(match.group(0))
        for match in _SIZE_TOKEN_RE.finditer(values)
    }


def _title_without_size(title: object) -> str:
    text = str(title or "")
    text = _SIZE_TOKEN_RE.sub(" ", text)
    return normalize_exact_match_title(text).strip(" [](){}-_/|·")


def strict_brand_and_size_compatible(
    post_brand: object,
    post_title: object,
    post_size: object,
    sku_brand: object,
    sku_title: object,
    sku_size: object,
) -> bool:
    """Fail closed on conflicting brands/sizes and reject size-only evidence."""
    post_brands = normalized_brand_evidence(post_brand, post_title)
    sku_brands = normalized_brand_evidence(sku_brand, sku_title)
    if post_brands and sku_brands and not post_brands.intersection(sku_brands):
        return False

    post_sizes = _size_evidence(post_size, post_title)
    sku_sizes = _size_evidence(sku_size, sku_title)
    if post_sizes and sku_sizes and post_sizes != sku_sizes:
        return False

    if not post_brands and not sku_brands:
        # If brand evidence is absent, require meaningful title evidence beyond
        # a coincidentally shared size token.
        post_title_key = _title_without_size(post_title)
        sku_title_key = _title_without_size(sku_title)
        if not post_title_key or not sku_title_key:
            return False
        if not (
            post_title_key == sku_title_key
            or post_title_key in sku_title_key
            or sku_title_key in post_title_key
        ):
            return False
    return True


def signal_identity(signal: Any) -> tuple[str, str, str]:
    metadata = getattr(signal, "raw_metadata", {})
    if not isinstance(metadata, Mapping):
        metadata = {}
    return (
        normalize_exact_match_title(metadata.get("title") or ""),
        normalize_exact_match_title(metadata.get("brand") or ""),
        normalize_exact_match_title(metadata.get("size") or ""),
    )


def match_band_sold_signal(
    signal: Any,
    *,
    listings: ListingRepository,
    skus: SkuRepository,
    sku_title_index: dict[str, list[Sku]],
) -> tuple[Sku, Any] | None:
    listing = listings.find_by_remote_listing(
        channel_code=ChannelCode.BAND,
        account_id=str(getattr(signal, "account_id", "") or ""),
        remote_listing_id=str(getattr(signal, "remote_listing_id", "") or ""),
    )
    sku: Sku | None = None
    direct_link = listing is not None
    signal_sku_id = str(getattr(signal, "sku_id", "") or "").strip()
    if signal_sku_id:
        sku = skus.get_sku(signal_sku_id)
        if sku is None or (listing is not None and listing.sku_id != sku.sku_id):
            return None
        direct_link = True
    if sku is None:
        signal_sku_code = str(getattr(signal, "sku_code", "") or "").strip()
        if signal_sku_code:
            sku = skus.get_by_sku_code(signal_sku_code)
    if sku is None and listing is not None:
        sku = skus.get_sku(listing.sku_id)
    if sku is None:
        title, brand, size = signal_identity(signal)
        if title:
            candidates = sku_title_index.get(title, [])
            candidates = [
                item
                for item in candidates
                if strict_brand_and_size_compatible(
                    brand,
                    getattr(signal, "raw_metadata", {}).get("title", title)
                    if isinstance(getattr(signal, "raw_metadata", {}), Mapping)
                    else title,
                    size,
                    item.brand,
                    item.title,
                    item.size,
                )
            ]
            if len(candidates) == 1:
                sku = candidates[0]
    if sku is None:
        return None

    if not direct_link:
        metadata = getattr(signal, "raw_metadata", {})
        metadata = metadata if isinstance(metadata, Mapping) else {}
        title, brand, size = signal_identity(signal)
        raw_title = str(metadata.get("title") or title)
        if not strict_brand_and_size_compatible(
            brand, raw_title, size, sku.brand, sku.title, sku.size
        ):
            return None

    band_listing = listing
    if band_listing is None:
        rows = [
            item
            for item in listings.list_for_sku(sku.sku_id)
            if item.channel_code == ChannelCode.BAND
        ]
        band_listing = next(
            (
                item
                for item in rows
                if item.account_id == str(getattr(signal, "account_id", ""))
            ),
            rows[0] if rows else None,
        )
    return sku, band_listing


def reconcile_band_sales_and_hide_bunjang(
    service: Any,
    *,
    band_adapters: Sequence[Any] | None = None,
    hide_callback: Callable[..., dict[str, Any]] | None = None,
    auto_mode: bool = False,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Read only the two owned BAND feeds, mark OS sales, and hide linked Bunjang stock."""
    registry = getattr(service, "channel_registry", None)
    discovered_band_adapters = (
        list(band_adapters)
        if band_adapters is not None
        else (
            list(registry.list_by_channel(ChannelCode.BAND))
            if registry is not None
            else []
        )
    )
    account_adapters: dict[str, Any] = {}
    for adapter in discovered_band_adapters:
        account_id = str(getattr(adapter, "account_id", "") or "")
        if account_id in {"default", "slot2"}:
            account_adapters.setdefault(account_id, adapter)
    resolved_band_adapters = [
        account_adapters[account_id]
        for account_id in ("default", "slot2")
        if account_id in account_adapters
    ]

    listings = ListingRepository(service.db)
    skus = SkuRepository(service.db)
    signals: list[Any] = []
    sync_failures: list[dict[str, str]] = [
        {"account_id": account_id, "error": "밴드 계정 어댑터를 찾을 수 없습니다."}
        for account_id in ("default", "slot2")
        if account_id not in account_adapters
    ]
    for index, adapter in enumerate(resolved_band_adapters, start=1):
        account_id = str(getattr(adapter, "account_id", "") or "")
        targets = listings.list_sync_targets(
            channel_code=ChannelCode.BAND,
            account_id=account_id,
            statuses=frozenset(
                {ListingStatus.ACTIVE, ListingStatus.RESERVED}
            ),
        )
        try:
            account_signals = adapter.sync_sold(targets)
        except Exception as exc:
            sync_failures.append(
                {
                    "account_id": account_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        else:
            signals.extend(
                signal
                for signal in account_signals or ()
                if str(getattr(signal, "account_id", "") or "") == account_id
            )
        emit_progress(
            progress_callback,
            index,
            len(resolved_band_adapters),
            f"{account_id} 밴드 판매완료 스캔",
        )

    sku_title_index: dict[str, list[Sku]] = {}
    for sku in service._load_skus():
        title = normalize_exact_match_title(sku.title)
        if title:
            sku_title_index.setdefault(title, []).append(sku)

    now_iso = service._now().isoformat(timespec="seconds")
    os_marked_sold: list[str] = []
    matched_sku_ids: list[str] = []
    unmatched: list[dict[str, Any]] = []
    pending_review: list[dict[str, Any]] = []
    for signal in signals:
        match = match_band_sold_signal(
            signal,
            listings=listings,
            skus=skus,
            sku_title_index=sku_title_index,
        )
        if match is None:
            unmatched.append(
                {
                    "account_id": str(getattr(signal, "account_id", "") or ""),
                    "remote_listing_id": str(
                        getattr(signal, "remote_listing_id", "") or ""
                    ),
                    "reason": "OS 재고 매칭 실패",
                }
            )
            continue
        sku, band_listing = match
        confidence = str(getattr(signal, "confidence", "") or "").upper()
        post_key = str(getattr(signal, "post_key", "") or "").strip()
        exact_post_match = bool(
            band_listing is not None
            and str(getattr(band_listing, "remote_listing_id", "") or "")
            == str(getattr(signal, "remote_listing_id", "") or "")
        ) or bool(
            post_key
            and post_key == str(getattr(signal, "remote_listing_id", "") or "")
        )
        if auto_mode and confidence != "HIGH" and not exact_post_match:
            pending_review.append({
                "sku_id": sku.sku_id,
                "account_id": str(getattr(signal, "account_id", "") or ""),
                "remote_listing_id": str(getattr(signal, "remote_listing_id", "") or ""),
                "reason": "자동 처리 신뢰도 부족 · 수동 확인 필요",
            })
            continue
        matched_sku_ids.append(sku.sku_id)
        final_price = int(
            getattr(signal, "final_sold_price_krw", 0)
            or sku.band_list_price_krw
            or 0
        )
        if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}:
            skus.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                state=SkuState.SOLD,
                sold_channel=ChannelCode.BAND,
                sold_account_id=str(
                    getattr(signal, "account_id", "") or "default"
                ),
                sold_reference_url=getattr(signal, "remote_url", None),
                final_sold_price=final_price,
                sold_at=now_iso,
            )
            os_marked_sold.append(sku.sku_id)
        if band_listing is not None and (
            band_listing.listing_status != ListingStatus.SOLD_HERE
        ):
            try:
                listings.transition_listing(
                    band_listing.listing_id,
                    ListingStatus.SOLD_HERE,
                    expected_from=band_listing.listing_status,
                    now=now_iso,
                )
            except Exception:
                try:
                    listings.update_listing(
                        band_listing.listing_id,
                        error_detail="밴드 판매완료 반영 확인 필요",
                        now=now_iso,
                    )
                except Exception:
                    pass

    matched_sku_ids = list(dict.fromkeys(matched_sku_ids))
    hide = hide_callback or getattr(service, "set_bunjang_hidden_batch", None)
    if matched_sku_ids and callable(hide):
        hide_result = hide(matched_sku_ids, hidden=True)
        bunjang_hidden = list(hide_result.get("changed_sku_ids", ()))
        bunjang_hide_failed = list(hide_result.get("failed", ()))
    else:
        bunjang_hidden = []
        bunjang_hide_failed = (
            [{"sku_id": sku_id, "error": "번개장터 숨김 서비스가 연결되지 않았습니다."}
             for sku_id in matched_sku_ids]
            if matched_sku_ids else []
        )
    emit_progress(
        progress_callback,
        len(os_marked_sold),
        len(matched_sku_ids),
        "밴드 판매완료 반영 · 번개 숨김",
    )
    result: dict[str, Any] = {
        "band_sold_detected": len(signals),
        "os_marked_sold": list(dict.fromkeys(os_marked_sold)),
        "bunjang_hidden": bunjang_hidden,
        "bunjang_hide_failed": bunjang_hide_failed,
        "unmatched_signals": unmatched,
        "pending_review": pending_review,
    }
    if sync_failures:
        result["band_sync_failed"] = sync_failures
    return result


def reconcile_band_sales_and_delete_bunjang(
    service: Any,
    *,
    band_adapters: Sequence[Any] | None = None,
    bunjang_adapters: Sequence[Any] | None = None,
    hide_callback: Callable[..., dict[str, Any]] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Deprecated compatibility alias; this path only hides, never deletes."""
    del bunjang_adapters
    return reconcile_band_sales_and_hide_bunjang(
        service,
        band_adapters=band_adapters,
        hide_callback=hide_callback,
        progress_callback=progress_callback,
    )


__all__ = [
    "match_band_sold_signal",
    "reconcile_band_sales_and_delete_bunjang",
    "reconcile_band_sales_and_hide_bunjang",
    "normalized_brand_evidence",
    "signal_identity",
    "strict_brand_and_size_compatible",
]
