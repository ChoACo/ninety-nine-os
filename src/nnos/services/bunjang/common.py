from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import re
from difflib import SequenceMatcher

from .. import (
    DEFAULT_MIN_MARKDOWN_PRICE_KRW,
    Any,
    BunjangAdapter,
    Callable,
    ChannelCode,
    ChannelListing,
    ListingRepository,
    ListingStatus,
    Mapping,
    Path,
    RuntimeServiceMixin,
    Sequence,
    Sku,
    SkuRepository,
    SkuState,
    datetime,
    logger,
    normalize_exact_match_title,
    normalize_product_title,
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



class BunjangCommonMixin(RuntimeServiceMixin):
    def _mark_bunjang_session_verified(self) -> None:
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker("bunjang", "default")
            except Exception as exc:
                logger.debug(
                    "Ignored %s in _mark_bunjang_session_verified: %s",
                    type(exc).__name__, exc,
                )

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
            BunjangCommonMixin._similar_title_matches(
                remaining_skus, remaining_products
            )
        )
        matched_sku_ids_sim = {sku.sku_id for sku, _ in matches}
        matched_remote_ids_sim = {
            str(product.get("remote_listing_id") or "") for _, product in matches
        }
        still_skus = [s for s in remaining_skus if s.sku_id not in matched_sku_ids_sim]
        still_products = [
            p
            for p in remaining_products
            if str(p.get("remote_listing_id") or "") not in matched_remote_ids_sim
        ]
        if still_skus and still_products:
            matches.extend(
                BunjangCommonMixin._similar_title_matches(
                    still_skus, still_products, require_same_price=False
                )
            )
        return matches

    @staticmethod
    def _similar_title_matches(
        local_skus: Sequence[Sku],
        remote_products: Sequence[Mapping[str, Any]],
        *,
        require_same_price: bool = True,
    ) -> list[tuple[Sku, Mapping[str, Any]]]:
        """Match only mutually-unique best similarity candidates."""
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
                    or (require_same_price and sku.base_list_price_krw != remote_price)
                ):
                    continue
                remote_id = str(product.get("remote_listing_id") or "")
                ratio, jaccard, containment, shared = _title_similarity_metrics(
                    local_title,
                    _normalize_similarity_title(
                        str(product.get("bunjang_remote_title") or "")
                    ),
                )
                if require_same_price:
                    passed = (
                        ratio >= 0.72
                        or jaccard >= 0.50
                        or (shared >= 2 and containment >= 0.75)
                    )
                else:
                    passed = (
                        ratio >= 0.85
                        or jaccard >= 0.65
                        or (shared >= 2 and containment >= 0.85)
                    )
                if not passed:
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
        now = kst_now().isoformat(timespec="seconds")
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
            existing = [
                listing
                for listing in listings.list_for_sku(sku.sku_id)
                if listing.channel_code == ChannelCode.BUNJANG
                and listing.account_id == account_id
                and (
                    not str(listing.remote_listing_id or "").strip()
                    or listing.listing_status == ListingStatus.DRAFT
                )
            ]
            has_draft_listing = any(
                listing.listing_status == ListingStatus.DRAFT for listing in existing
            )
            if (
                current_sku is None
                or current_sku.state
                not in {
                    SkuState.SOURCED,
                    SkuState.PHOTOGRAPHED,
                    SkuState.ANALYZED,
                    SkuState.LISTED,
                    SkuState.ROTATING,
                }
                or (
                    not matches_remote_pid
                    if allow_existing_pid_match
                    else (
                        bool(str(current_sku.attributes.get("bunjang_pid") or "").strip())
                        and not has_draft_listing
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
            if current_state == SkuState.SOURCED:
                self.unit_of_work.transition_sku_state(
                    current_sku.sku_id,
                    SkuState.PHOTOGRAPHED,
                    event_type="BUNJANG_AUTO_PID_MATCH_PHOTOGRAPHED",
                    actor="bunjang_live_sync",
                    payload={"remote_listing_id": remote_id},
                )
                current_state = SkuState.PHOTOGRAPHED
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
            except Exception as exc:
                logger.debug("Ignored %s in _download_bunjang_image: %s", type(exc).__name__, exc)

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
