from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urljoin

from .proshop_common import (
    ALL_HIDDEN_STATUS_LABEL,
    BUNJANG_MANAGE_URL,
    BUNJANG_ORDERING_API_ORIGIN,
    BUNJANG_ORDERING_API_PATH,
    BUNJANG_ORDERING_API_SORT,
    BUNJANG_ORDERING_AUTH_HEADER,
    BUNJANG_ORDERING_SOLD_STATUSES,
    BUNJANG_ORDERING_URL,
    HIDDEN_STATUS_OPTIONS_SELECTOR,
    KST,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    MAX_MANAGE_PAGES,
    PROSHOP_ALL_DATE_RANGE_SELECTOR,
    PROSHOP_PRODUCTS_API_PATH,
    PROSHOP_TITLE_SEARCH_INPUT_SELECTOR,
    SOLD_STATUS_LABEL,
    Any,
    ChannelListing,
    ListingStatus,
    Mapping,
    ProshopCommonMixin,
    Sequence,
    SoldSignal,
    datetime,
    logger,
    normalize_exact_match_title,
    parse_qs,
    re,
    time,
    timedelta,
    urlsplit,
)


class ProshopSyncMixin(ProshopCommonMixin):
    @staticmethod
    def _trim_bunjang_description(value: str) -> str:
        boundary = re.search(
            r"(?im)^\s*(?:배송비|내 상품 관리|이 상품과 비슷해요)", value
        )
        if boundary is not None:
            value = value[: boundary.start()]
        return value.strip()

    @classmethod
    def _extract_bunjang_dom_description(cls, page: Any) -> str:
        result = page.evaluate(
            """() => {
              const visible = (el) => !!(
                el.offsetWidth || el.offsetHeight || el.getClientRects().length
              );
              const nodes = [...document.querySelectorAll(
                '[class*="description" i], [id*="description" i], ' +
                '[class*="desc" i], [id*="desc" i], ' +
                '[data-testid*="description" i], [aria-label*="상품 설명"], ' +
                '[aria-label*="상품정보"]'
              )].filter(visible);
              const text = (el) => (el.innerText || el.textContent || '').trim();
              const candidates = nodes.map((el) => text(el)).filter(
                (s) => s.length >= 5 && s.length <= 12000
              );
              const description = candidates.sort((a, b) => b.length - a.length)[0] || '';
              return {
                description,
                bodyText: description ? '' : (document.body.innerText || '')
              };
            }"""
        )
        description = str(result.get("description") or "").strip()
        if description:
            return cls._trim_bunjang_description(description)

        body_text = str(result.get("bodyText") or "")
        start = re.search(r"수량\s*\r?\n\s*1개", body_text)
        if start is None:
            return ""
        text = body_text[start.end() :]
        boundary = re.search(
            r"(?im)^\s*(?:배송비|내 상품 관리|이 상품과 비슷해요)", text
        )
        if boundary is not None:
            text = text[: boundary.start()]
        lines = [line.strip() for line in text.splitlines()]
        return cls._trim_bunjang_description("\n".join(line for line in lines if line))

    @staticmethod
    def _extract_bunjang_dom_images(
        page: Any, pid: str
    ) -> tuple[tuple[str, ...], ...]:
        raw_urls = page.evaluate(
            """() => [...document.images].flatMap((img) => {
              const values = [img.currentSrc, img.src, img.getAttribute('data-src'),
                img.getAttribute('data-original')];
              const srcset = img.getAttribute('srcset') || img.getAttribute('data-srcset') || '';
              for (const entry of srcset.split(',')) {
                const candidate = entry.trim().split(/\\s+/)[0];
                if (candidate) values.push(candidate);
              }
              const rect = img.getBoundingClientRect();
              if (rect.width < 50 || rect.height < 50) return [];
              return values.filter(Boolean);
            })"""
        )
        pattern = re.compile(
            rf"^https://media\.bunjang\.co\.kr/product/{re.escape(pid)}_"
            r"(\d+)_(\d+)(?:_w(\d+))?\.jpg(?:\?.*)?$"
        )
        grouped: dict[int, list[tuple[int | None, str]]] = {}
        seen: set[str] = set()
        for raw_url in raw_urls or ():
            url = urljoin(str(getattr(page, "url", "")), str(raw_url).strip())
            match = pattern.match(url)
            if match is None or url in seen:
                continue
            seen.add(url)
            image_index = int(match.group(1))
            width = int(match.group(3)) if match.group(3) else None
            grouped.setdefault(image_index, []).append((width, url))

        selected: list[tuple[str, ...]] = []
        for image_index in sorted(grouped):
            variants = sorted(
                grouped[image_index],
                key=lambda item: (item[0] is None, item[0] or 0),
                reverse=True,
            )
            selected.append(tuple(url for _width, url in variants))
        return tuple(selected)

    @staticmethod
    def _scroll_bunjang_detail_for_images(page: Any) -> None:
        page.evaluate(
            """async () => {
              const step = Math.max(350, Math.floor(window.innerHeight * 0.75));
              for (let y = 0; y < document.body.scrollHeight; y += step) {
                window.scrollTo(0, y);
                await new Promise((resolve) => setTimeout(resolve, 180));
              }
              window.scrollTo(0, 0);
            }"""
        )
        page.wait_for_timeout(350)

    @staticmethod
    def _capture_proshop_products_response(
        response: Any, records: dict[str, dict[str, Any]]
    ) -> None:
        if (
            str(getattr(getattr(response, "request", None), "method", "")).upper()
            != "GET"
            or urlsplit(str(getattr(response, "url", ""))).path
            != PROSHOP_PRODUCTS_API_PATH
        ):
            return
        try:
            payload = response.json()
        except Exception:
            return
        rows = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list):
            return
        for item in rows:
            if not isinstance(item, Mapping) or item.get("pid") is None:
                continue
            records[str(item["pid"])] = dict(item)

    def sync_proshop_listings(self) -> dict[str, Any]:
        """Read all live rows and metrics from Proshop's current list once."""
        with self.transport.acquire_session("bunjang_sync_proshop_listings"):
            self.transport.ensure_single_tab()
            page = self._acquire_role_page("sync", BUNJANG_ORDERING_URL)
            page.goto(BUNJANG_MANAGE_URL)
            self._wait_for_hidden_status_filter(page)
            date_range_all = page.locator(PROSHOP_ALL_DATE_RANGE_SELECTOR)
            if date_range_all.count() != 1:
                raise RuntimeError("프로상점 조회기간 전체 옵션을 확인하지 못했습니다.")
            date_range_all.click()
            title = page.locator(PROSHOP_TITLE_SEARCH_INPUT_SELECTOR)
            if title.count() != 1:
                raise RuntimeError("프로상점 상품명 검색 입력칸을 찾지 못했습니다.")
            title.fill("")
            api_records: dict[str, dict[str, Any]] = {}

            def api_listener(response: Any) -> None:
                self._capture_proshop_products_response(response, api_records)

            listener_attached = callable(getattr(page, "on", None))
            if listener_attached:
                page.on("response", api_listener)
            try:
                if not self._select_manage_hidden_filter(page, ALL_HIDDEN_STATUS_LABEL):
                    return {"listings": [], "scanned_pages": 0, "scanned_rows": 0}
                selected_all = page.locator(HIDDEN_STATUS_OPTIONS_SELECTOR).filter(
                    has=page.get_by_text(ALL_HIDDEN_STATUS_LABEL, exact=True)
                )
                if (
                    selected_all.count() != 1
                    or selected_all.get_attribute("data-selected") != "true"
                ):
                    raise RuntimeError(
                        "실시간 동기화 전에 숨김상태: 전체 선택을 확인하지 못했습니다."
                    )
                columns = self._manage_columns(page)
                products: list[dict[str, Any]] = []
                seen_pids: set[str] = set()
                previous_signature: tuple[str, ...] | None = None
                scanned_pages = 0
                scanned_rows = 0
                for page_number in range(MAX_MANAGE_PAGES):
                    scanned_pages += 1
                    counter = self._manage_page_counter(page)
                    if counter is None:
                        raise RuntimeError("실시간 번개 목록의 페이지 범위를 읽지 못했습니다.")
                    self._wait_for_manage_page_rows(page, counter)
                    rows = page.locator(MANAGE_ROWS_SELECTOR)
                    page_signature: list[str] = []
                    for index in range(rows.count()):
                        row = rows.nth(index)
                        snapshot = self._read_proshop_listing_row(
                            row,
                            columns,
                            api_records.get(self._manage_row_id(row, columns)),
                        )
                        pid = str(snapshot["remote_listing_id"])
                        if not pid:
                            continue
                        page_signature.append(pid)
                        scanned_rows += 1
                        if pid not in seen_pids:
                            products.append(snapshot)
                            seen_pids.add(pid)
                    total, _start, end, counter_text = counter
                    signature = tuple(page_signature)
                    if end >= total:
                        break
                    if not signature or signature == previous_signature:
                        raise RuntimeError("실시간 번개 목록 페이지가 반복되었습니다.")
                    previous_signature = signature
                    self._advance_manage_page(page, counter_text)
                    if page_number == MAX_MANAGE_PAGES - 1:
                        raise RuntimeError(
                            "실시간 번개 목록 스캔이 페이지 안전 한도에 도달했습니다."
                        )
                return {
                    "listings": products,
                    "scanned_pages": scanned_pages,
                    "scanned_rows": scanned_rows,
                }
            finally:
                if listener_attached and callable(
                    getattr(page, "remove_listener", None)
                ):
                    page.remove_listener("response", api_listener)

    @staticmethod
    def _selected_state(locator: Any) -> bool | None:
        for attribute in ("data-selected", "aria-selected", "aria-pressed"):
            value = locator.get_attribute(attribute)
            if value is not None:
                return value.casefold() == "true"
        checked = getattr(locator, "is_checked", None)
        if callable(checked):
            try:
                return bool(checked())
            except Exception:
                pass
        return None

    @classmethod
    def _select_recent_sold_filters(cls, page: Any, *, days: int) -> None:
        date_button = page.get_by_role("button", name=f"{days}일", exact=True)
        if date_button.count() != 1:
            raise RuntimeError(f"프로상점 조회기간 {days}일 버튼을 정확히 하나 찾지 못했습니다.")
        if cls._selected_state(date_button) is not True:
            date_button.click()
        if cls._selected_state(date_button) is False:
            raise RuntimeError(f"프로상점 조회기간 {days}일 선택을 확인하지 못했습니다.")

        status_trigger = page.get_by_role("button", name="판매상태", exact=False)
        if status_trigger.count() != 1:
            raise RuntimeError("프로상점 판매상태 필터를 정확히 하나 찾지 못했습니다.")
        status_trigger.click()

        sold_option = page.get_by_role(
            "option", name=SOLD_STATUS_LABEL, exact=True
        )
        if sold_option.count() != 1:
            sold_option = page.get_by_role(
                "checkbox", name=SOLD_STATUS_LABEL, exact=True
            )
        if sold_option.count() != 1:
            raise RuntimeError("프로상점 판매상태 판매완료 옵션을 찾지 못했습니다.")

        # If the filter is a multi-select, remove the common live statuses so
        # the result is specifically sold rows, not a union with active stock.
        for label in ("판매중", "예약중"):
            other = page.get_by_role("option", name=label, exact=True)
            if other.count() == 1 and cls._selected_state(other) is True:
                other.click()
        if cls._selected_state(sold_option) is not True:
            sold_option.click()
        if cls._selected_state(sold_option) is False:
            raise RuntimeError("프로상점 판매상태 판매완료 선택을 확인하지 못했습니다.")

        all_hidden = page.locator(HIDDEN_STATUS_OPTIONS_SELECTOR).filter(
            has=page.get_by_text(ALL_HIDDEN_STATUS_LABEL, exact=True)
        )
        if all_hidden.count() != 1:
            raise RuntimeError("프로상점 숨김상태 전체 옵션을 찾지 못했습니다.")
        if all_hidden.get_attribute("data-selected") != "true":
            all_hidden.click()
        if all_hidden.get_attribute("data-selected") != "true":
            raise RuntimeError("프로상점 숨김상태 전체 선택을 확인하지 못했습니다.")

    def fetch_recent_sold_pids(self, *, days: int = 7) -> set[str]:
        """Read exact PIDs in the Proshop sold-status date window."""
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError("days는 1 이상의 정수여야 합니다.")
        with self.transport.acquire_session("bunjang_fetch_recent_sold_pids"):
            self.transport.ensure_single_tab()
            page = self._acquire_role_page("sync", BUNJANG_ORDERING_URL)
            page.goto(BUNJANG_MANAGE_URL)
            self._wait_for_hidden_status_filter(page)
            self._select_recent_sold_filters(page, days=days)

            search_button = page.get_by_role("button", name="검색하기", exact=True)
            if search_button.count() != 1:
                raise RuntimeError("최근 판매완료 조회의 검색하기 버튼을 찾지 못했습니다.")
            before_counter = self._manage_page_counter(page)
            before_first_pid = self._manage_first_pid(page)
            search_button.click()
            if not self._wait_for_manage_filter_results(
                page,
                ALL_HIDDEN_STATUS_LABEL,
                before_counter=before_counter,
                before_first_pid=before_first_pid,
            ):
                return set()

            pids: set[str] = set()
            previous_signature: tuple[str, ...] | None = None
            for page_number in range(MAX_MANAGE_PAGES):
                if page.locator(MANAGE_TABLE_SELECTOR).count() == 0:
                    if self._is_empty_manage_result(str(page.locator("body").inner_text())):
                        return pids
                    raise RuntimeError("최근 판매완료 상품 테이블을 확인하지 못했습니다.")
                counter = self._manage_page_counter(page)
                if counter is None:
                    raise RuntimeError("최근 판매완료 목록의 페이지 범위를 읽지 못했습니다.")
                self._wait_for_manage_page_rows(page, counter)
                columns = self._manage_columns(page)
                rows = page.locator(MANAGE_ROWS_SELECTOR)
                signature: list[str] = []
                for index in range(rows.count()):
                    row = rows.nth(index)
                    snapshot = self._read_proshop_listing_row(row, columns)
                    pid = str(snapshot.get("remote_listing_id") or "").strip()
                    if pid:
                        signature.append(pid)
                        pids.add(pid)
                total, _start, end, counter_text = counter
                if end >= total:
                    return pids
                current_signature = tuple(signature)
                if not current_signature or current_signature == previous_signature:
                    raise RuntimeError("최근 판매완료 목록 페이지가 반복되었습니다.")
                previous_signature = current_signature
                self._advance_manage_page(page, counter_text)
                if page_number == MAX_MANAGE_PAGES - 1:
                    raise RuntimeError("최근 판매완료 PID 스캔이 페이지 안전 한도에 도달했습니다.")
            return pids

    def sync_sold(self, active_listings: Sequence[ChannelListing] = ()) -> tuple[SoldSignal, ...]:
        """Detect recent sales from the authenticated Proshop ordering API."""
        self._last_sync_sold_stats = {"scanned_pages": 0, "scanned_rows": 0}
        targets = [
            listing
            for listing in active_listings
            if listing.channel_code == self.channel_code
            and listing.account_id == self.account_id
            and listing.listing_status in {ListingStatus.ACTIVE, ListingStatus.DELISTED}
        ]
        if not targets:
            return ()

        with self.transport.acquire_session("bunjang_sync_sold"):
            self.transport.ensure_single_tab()
            page = self._acquire_role_page("sync", BUNJANG_ORDERING_URL)
            response_box: list[Any] = []

            def capture_orders_response(response: Any) -> None:
                parsed = urlsplit(str(getattr(response, "url", "")))
                request = getattr(response, "request", None)
                if (
                    parsed.hostname == urlsplit(BUNJANG_ORDERING_API_ORIGIN).hostname
                    and parsed.path == BUNJANG_ORDERING_API_PATH
                    and request is not None
                    and str(getattr(request, "method", "GET")).upper() == "GET"
                    and bool(getattr(response, "ok", False))
                ):
                    response_box.append(response)

            listener_attached = callable(getattr(page, "on", None))
            if listener_attached:
                page.on("response", capture_orders_response)
            try:
                page_url = urlsplit(str(getattr(page, "url", "")))
                ordering_url = urlsplit(BUNJANG_ORDERING_URL)
                if page_url.hostname != ordering_url.hostname or page_url.path.rstrip(
                    "/"
                ) != ordering_url.path.rstrip("/"):
                    page.goto(BUNJANG_ORDERING_URL)
                else:
                    reload_page = getattr(page, "reload", None)
                    if callable(reload_page):
                        reload_page(wait_until="domcontentloaded", timeout=30_000)

                deadline = time.monotonic() + 20.0
                while not response_box and time.monotonic() < deadline:
                    page.wait_for_timeout(100)
                if not response_box:
                    raise TimeoutError(
                        "주문 관리 화면의 실제 판매주문 API 응답을 확인하지 못했습니다."
                    )
                first_response = response_box[0]
                try:
                    first_payload = first_response.json()
                except Exception as exc:
                    raise RuntimeError("주문 관리 API JSON을 읽지 못했습니다.") from exc
                if not isinstance(first_payload, Mapping):
                    raise RuntimeError("주문 관리 API 응답 구조가 올바르지 않습니다.")
                first_rows = first_payload.get("data")
                if not isinstance(first_rows, list):
                    raise RuntimeError("주문 관리 API의 data 목록을 확인하지 못했습니다.")
                if not first_rows:
                    return ()

                request = first_response.request
                all_headers = getattr(request, "all_headers", None)
                request_headers = (
                    all_headers() if callable(all_headers) else getattr(request, "headers", {})
                )
                token = (
                    request_headers.get(BUNJANG_ORDERING_AUTH_HEADER)
                    if isinstance(request_headers, Mapping)
                    else None
                )
                if not isinstance(token, str) or not token:
                    raise RuntimeError("실제 주문 관리 요청의 인증 헤더를 확인하지 못했습니다.")
                query = parse_qs(urlsplit(str(first_response.url)).query)
                sort_value = query.get("sort", [BUNJANG_ORDERING_API_SORT])[0]
                if sort_value != BUNJANG_ORDERING_API_SORT:
                    raise RuntimeError("실제 주문 관리 API 정렬 계약이 예상한 최신순과 다릅니다.")

                fetched = page.evaluate(
                    """async ({origin, path, sort, token, first}) => {
                      const all = [];
                      const totalPages = Number(first.totalPages || 0);
                      if (totalPages > 100) throw new Error('주문 API 페이지 안전 한도 초과');
                      for (let page = 1; page < totalPages; page += 1) {
                        const url = new URL(path, origin);
                        url.searchParams.set('page', String(page));
                        url.searchParams.set('sort', sort);
                        const controller = new AbortController();
                        const timer = window.setTimeout(() => controller.abort(), 15000);
                        const response = await fetch(url.href, {
                          method: 'GET', credentials: 'include',
                          headers: {'x-bun-auth-token': token, 'accept': 'application/json'},
                          signal: controller.signal
                        });
                        window.clearTimeout(timer);
                        if (!response.ok) throw new Error(`주문 API HTTP ${response.status}`);
                        const payload = await response.json();
                        if (!payload || !Array.isArray(payload.data)) {
                          throw new Error('주문 API 페이지 data 구조 오류');
                        }
                        all.push(...payload.data);
                      }
                      return {orders: all, pages: Math.max(totalPages, 1)};
                    }""",
                    {
                        "origin": BUNJANG_ORDERING_API_ORIGIN,
                        "path": BUNJANG_ORDERING_API_PATH,
                        "sort": sort_value,
                        "token": token,
                        "first": {"totalPages": first_payload.get("totalPages", 1)},
                    },
                )
                if not isinstance(fetched, Mapping) or not isinstance(fetched.get("orders"), list):
                    raise RuntimeError("주문 관리 페이지 조회 결과 형식이 올바르지 않습니다.")
                orders = [*first_rows, *fetched["orders"]]
                self._last_sync_sold_stats = {
                    "scanned_pages": int(fetched.get("pages", 0)),
                    "scanned_rows": len(orders),
                }
                if not orders:
                    return ()

                by_remote_id: dict[str, list[ChannelListing]] = {}
                by_title_price: dict[tuple[str, int], list[ChannelListing]] = {}
                for listing in targets:
                    if listing.remote_listing_id:
                        by_remote_id.setdefault(listing.remote_listing_id, []).append(listing)
                    title = normalize_exact_match_title(
                        listing.channel_payload.get("bunjang_remote_title")
                        or listing.channel_payload.get("title")
                    )
                    if not title:
                        continue
                    prices = {
                        listing.listed_price_krw,
                        listing.channel_payload.get("bunjang_remote_price_krw"),
                    }
                    for price in prices:
                        if isinstance(price, int) and not isinstance(price, bool) and price > 0:
                            by_title_price.setdefault((title, price), []).append(listing)

                cutoff = (datetime.now(KST).date() - timedelta(days=7)).isoformat()
                accepted_statuses = {
                    re.sub(r"\s+", "", status) for status in BUNJANG_ORDERING_SOLD_STATUSES
                }
                signals: list[SoldSignal] = []
                seen_orders: set[tuple[str, str]] = set()
                for order_record in orders:
                    if not isinstance(order_record, Mapping):
                        continue
                    order = order_record.get("order")
                    order = order if isinstance(order, Mapping) else {}
                    payment = order_record.get("payment")
                    payment = payment if isinstance(payment, Mapping) else {}
                    paid_at = payment.get("setlDoneDateTime")
                    order_date = order.get("orderDoneDateTime")
                    sale_date = self._proshop_date(paid_at) or self._proshop_date(order_date)
                    if sale_date is None or sale_date < cutoff:
                        continue
                    product = order_record.get("product")
                    product = product if isinstance(product, Mapping) else {}
                    raw_items = order_record.get("items")
                    items = raw_items if isinstance(raw_items, list) and raw_items else [{}]
                    for raw_item in items:
                        item = raw_item if isinstance(raw_item, Mapping) else {}
                        status = str(
                            item.get("orderStatusLabel") or order.get("orderStatusLabel") or ""
                        ).strip()
                        if re.sub(r"\s+", "", status) not in accepted_statuses:
                            continue
                        remote_value = item.get("pid") or product.get("id")
                        if remote_value is None:
                            continue
                        remote_id = str(remote_value).strip()
                        if not remote_id:
                            continue
                        title = str(item.get("name") or product.get("name") or "").strip()
                        price_value = item.get("price")
                        if not isinstance(price_value, int) or isinstance(price_value, bool):
                            price_value = product.get("price")
                        if (
                            not isinstance(price_value, int)
                            or isinstance(price_value, bool)
                            or price_value <= 0
                        ):
                            continue

                        candidates = by_remote_id.get(remote_id, [])
                        matched = candidates[0] if len(candidates) == 1 else None
                        if matched is None and title:
                            fallback = [
                                listing
                                for listing in by_title_price.get(
                                    (normalize_exact_match_title(title), price_value), []
                                )
                                if not listing.remote_listing_id
                                or listing.remote_listing_id == remote_id
                            ]
                            if len(fallback) == 1:
                                matched = fallback[0]
                        if matched is None:
                            continue
                        order_id = str(order.get("id") or "")
                        signal_key = (order_id, remote_id)
                        if signal_key in seen_orders:
                            continue
                        seen_orders.add(signal_key)
                        signals.append(
                            SoldSignal(
                                channel_code=self.channel_code,
                                account_id=self.account_id,
                                remote_listing_id=remote_id,
                                final_sold_price_krw=price_value,
                                sku_id=matched.sku_id,
                                remote_url=matched.remote_url
                                or f"https://m.bunjang.co.kr/products/{remote_id}",
                                price_source="ORDER_API_ITEM_PRICE",
                                raw_metadata={
                                    "order_id": order_id,
                                    "title": title,
                                    "status": status,
                                    "price_krw": price_value,
                                    "paid_at": paid_at,
                                    "order_date": order_date,
                                    "product_id": remote_id,
                                },
                            )
                        )
                return tuple(signals)
            finally:
                if listener_attached and callable(getattr(page, "remove_listener", None)):
                    page.remove_listener("response", capture_orders_response)


    def fetch_sold_orders(
        self,
        *,
        days: int = 90,
        max_pages: int = 100,
    ) -> tuple[dict[str, Any], ...]:
        """Fetch all sold Bunjang orders within ``days`` from the Proshop ordering API.

        Unlike ``sync_sold()``, this returns every sold order regardless of whether its PID
        is already present in ``channel_listings``, enabling full post-reset sold-order
        import into the OS ledger.
        """
        window_days = max(1, int(days))
        page_cap = max(1, min(100, int(max_pages)))
        self._last_sync_sold_stats = {"scanned_pages": 0, "scanned_rows": 0}
        with self.transport.acquire_session("bunjang_fetch_sold_orders"):
            self.transport.ensure_single_tab()
            page = self._acquire_role_page("sync", BUNJANG_ORDERING_URL)
            response_box: list[Any] = []

            def capture_orders_response(response: Any) -> None:
                parsed = urlsplit(str(getattr(response, "url", "")))
                request = getattr(response, "request", None)
                if (
                    parsed.hostname == urlsplit(BUNJANG_ORDERING_API_ORIGIN).hostname
                    and parsed.path == BUNJANG_ORDERING_API_PATH
                    and request is not None
                    and str(getattr(request, "method", "GET")).upper() == "GET"
                    and bool(getattr(response, "ok", False))
                ):
                    response_box.append(response)

            listener_attached = callable(getattr(page, "on", None))
            if listener_attached:
                page.on("response", capture_orders_response)
            try:
                page_url = urlsplit(str(getattr(page, "url", "")))
                ordering_url = urlsplit(BUNJANG_ORDERING_URL)
                if page_url.hostname != ordering_url.hostname or page_url.path.rstrip(
                    "/"
                ) != ordering_url.path.rstrip("/"):
                    page.goto(BUNJANG_ORDERING_URL)
                else:
                    reload_page = getattr(page, "reload", None)
                    if callable(reload_page):
                        reload_page(wait_until="domcontentloaded", timeout=30_000)

                deadline = time.monotonic() + 20.0
                while not response_box and time.monotonic() < deadline:
                    page.wait_for_timeout(100)
                if not response_box:
                    raise TimeoutError(
                        "주문 관리 화면의 실제 판매주문 API 응답을 확인하지 못했습니다."
                    )
                first_response = response_box[0]
                first_payload = first_response.json()
                if not isinstance(first_payload, Mapping):
                    raise RuntimeError("주문 관리 API 응답 구조가 올바르지 않습니다.")
                first_rows = first_payload.get("data")
                if not isinstance(first_rows, list) or not first_rows:
                    return ()

                request = first_response.request
                all_headers = getattr(request, "all_headers", None)
                request_headers = (
                    all_headers() if callable(all_headers) else getattr(request, "headers", {})
                )
                token = (
                    request_headers.get(BUNJANG_ORDERING_AUTH_HEADER)
                    if isinstance(request_headers, Mapping)
                    else None
                )
                if not isinstance(token, str) or not token:
                    raise RuntimeError("실제 주문 관리 요청의 인증 헤더를 확인하지 못했습니다.")
                query = parse_qs(urlsplit(str(first_response.url)).query)
                sort_value = query.get("sort", [BUNJANG_ORDERING_API_SORT])[0]
                total_pages = min(int(first_payload.get("totalPages", 1) or 1), page_cap)

                fetched = page.evaluate(
                    """async ({origin, path, sort, token, totalPages}) => {
                      const all = [];
                      for (let page = 1; page < totalPages; page += 1) {
                        const url = new URL(path, origin);
                        url.searchParams.set('page', String(page));
                        url.searchParams.set('sort', sort);
                        const controller = new AbortController();
                        const timer = window.setTimeout(() => controller.abort(), 15000);
                        const response = await fetch(url.href, {
                          method: 'GET', credentials: 'include',
                          headers: {'x-bun-auth-token': token, 'accept': 'application/json'},
                          signal: controller.signal
                        });
                        window.clearTimeout(timer);
                        if (!response.ok) throw new Error(`주문 API HTTP ${response.status}`);
                        const payload = await response.json();
                        if (!payload || !Array.isArray(payload.data)) {
                          throw new Error('주문 API 페이지 data 구조 오류');
                        }
                        all.push(...payload.data);
                      }
                      return {orders: all, pages: Math.max(totalPages, 1)};
                    }""",
                    {
                        "origin": BUNJANG_ORDERING_API_ORIGIN,
                        "path": BUNJANG_ORDERING_API_PATH,
                        "sort": sort_value,
                        "token": token,
                        "totalPages": total_pages,
                    },
                )
                extra_orders = (
                    fetched.get("orders", [])
                    if isinstance(fetched, Mapping) and isinstance(fetched.get("orders"), list)
                    else []
                )
                orders = [*first_rows, *extra_orders]
                self._last_sync_sold_stats = {
                    "scanned_pages": int(
                        fetched.get("pages", total_pages)
                        if isinstance(fetched, Mapping)
                        else total_pages
                    ),
                    "scanned_rows": len(orders),
                }

                cutoff = (datetime.now(KST).date() - timedelta(days=window_days)).isoformat()
                accepted_statuses = {
                    re.sub(r"\s+", "", status) for status in BUNJANG_ORDERING_SOLD_STATUSES
                }
                results: list[dict[str, Any]] = []
                seen_keys: set[tuple[str, str]] = set()
                for order_record in orders:
                    if not isinstance(order_record, Mapping):
                        continue
                    order = order_record.get("order")
                    order = order if isinstance(order, Mapping) else {}
                    payment = order_record.get("payment")
                    payment = payment if isinstance(payment, Mapping) else {}
                    paid_at = payment.get("setlDoneDateTime")
                    order_date = order.get("orderDoneDateTime")
                    sale_date = self._proshop_date(paid_at) or self._proshop_date(order_date)
                    if sale_date is None or sale_date < cutoff:
                        continue
                    product = order_record.get("product")
                    product = product if isinstance(product, Mapping) else {}
                    raw_items = order_record.get("items")
                    items = raw_items if isinstance(raw_items, list) and raw_items else [{}]
                    for raw_item in items:
                        item = raw_item if isinstance(raw_item, Mapping) else {}
                        status = str(
                            item.get("orderStatusLabel") or order.get("orderStatusLabel") or ""
                        ).strip()
                        if re.sub(r"\s+", "", status) not in accepted_statuses:
                            continue
                        remote_value = item.get("pid") or product.get("id")
                        if remote_value is None:
                            continue
                        remote_id = str(remote_value).strip()
                        if not remote_id:
                            continue
                        title = str(item.get("name") or product.get("name") or "").strip()
                        price_value = item.get("price")
                        if not isinstance(price_value, int) or isinstance(price_value, bool):
                            price_value = product.get("price")
                        if (
                            not isinstance(price_value, int)
                            or isinstance(price_value, bool)
                            or price_value <= 0
                        ):
                            continue
                        order_id = str(order.get("id") or "")
                        dedup_key = (order_id, remote_id)
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)
                        image_url = str(
                            item.get("imageUrl")
                            or product.get("imageUrl")
                            or product.get("productImage")
                            or ""
                        ).strip()
                        results.append(
                            {
                                "order_id": order_id,
                                "remote_listing_id": remote_id,
                                "remote_url": f"https://m.bunjang.co.kr/products/{remote_id}",
                                "title": title or f"번개 판매상품 {remote_id}",
                                "price_krw": price_value,
                                "status": status,
                                "sold_at": str(
                                paid_at or order_date or f"{sale_date}T00:00:00+09:00"
                            ),
                                "sale_date": sale_date,
                                "image_url": image_url,
                            }
                        )
                return tuple(results)
            finally:
                if listener_attached and callable(getattr(page, "remove_listener", None)):
                    page.remove_listener("response", capture_orders_response)

    @staticmethod
    def _parse_bunjang_detail_payload(
        pid: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Normalize Bunjang PMS v3 or legacy detail_info JSON into one detail dict."""
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
        product: Mapping[str, Any] = {}
        if isinstance(data, Mapping):
            if isinstance(data.get("product"), Mapping):
                product = data["product"]
            elif isinstance(data.get("item_info"), Mapping):
                product = data["item_info"]
            else:
                product = data

        description = str(
            product.get("description")
            or product.get("description_for_detail")
            or ""
        ).strip()
        title = str(product.get("name") or product.get("title") or "").strip()
        raw_price = product.get("price")
        price_krw: int | None = None
        if isinstance(raw_price, int) and not isinstance(raw_price, bool):
            price_krw = raw_price
        elif isinstance(raw_price, str) and raw_price.strip().isdigit():
            price_krw = int(raw_price.strip())

        category_id = ""
        raw_category = product.get("category")
        if isinstance(raw_category, Mapping) and raw_category.get("id"):
            category_id = str(raw_category["id"]).strip()
        elif product.get("category_id"):
            category_id = str(product["category_id"]).strip()

        brand_name = ""
        raw_brand = product.get("brand")
        if isinstance(raw_brand, Mapping) and raw_brand.get("name"):
            brand_name = str(raw_brand["name"]).strip()
        elif isinstance(raw_brand, str):
            brand_name = raw_brand.strip()

        raw_keywords = product.get("keywords") or product.get("tags") or ()
        keywords: list[str] = []
        if isinstance(raw_keywords, (list, tuple)):
            keywords = [str(item).strip() for item in raw_keywords if str(item).strip()]

        image_urls: list[str] = []
        explicit_urls = product.get("imageUrls") or product.get("images")
        if isinstance(explicit_urls, (list, tuple)) and explicit_urls:
            for item in explicit_urls:
                url = str(item.get("url") if isinstance(item, Mapping) else item).strip()
                if url.startswith("http"):
                    image_urls.append(url.replace("{res}", "856"))
        else:
            template_url = str(
                product.get("imageUrl") or product.get("product_image") or ""
            ).strip()
            raw_count = product.get("imageCount") or product.get("image_cnt") or 1
            try:
                image_count = max(1, min(12, int(raw_count)))
            except (TypeError, ValueError):
                image_count = 1
            if template_url.startswith("http"):
                resolved_template = template_url.replace("{res}", "856")
                if "{cnt}" in resolved_template:
                    for idx in range(1, image_count + 1):
                        image_urls.append(resolved_template.replace("{cnt}", str(idx)))
                else:
                    image_urls.append(resolved_template)

        expected_image_count = 0
        raw_count_top = product.get("imageCount") or product.get("image_cnt")
        try:
            if raw_count_top is not None:
                expected_image_count = max(0, min(12, int(raw_count_top)))
        except (TypeError, ValueError):
            expected_image_count = 0

        return {
            "pid": pid,
            "title": title,
            "price_krw": price_krw,
            "description": description,
            "category_id": category_id,
            "brand_name": brand_name,
            "keywords": tuple(keywords),
            "image_urls": tuple(dict.fromkeys(image_urls)),
            "image_count": max(expected_image_count, len(image_urls)),
        }

    def fetch_proshop_product_details(
        self,
        pids: Sequence[str],
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch full descriptions and image URLs for Bunjang PIDs via the live browser."""
        clean_pids = tuple(dict.fromkeys(str(p).strip() for p in pids if str(p).strip().isdigit()))
        if not clean_pids:
            return {}

        details: dict[str, dict[str, Any]] = {}
        with self.transport.acquire_session("bunjang_fetch_details"):
            self.transport.ensure_single_tab()
            page = self._acquire_role_page("sync", BUNJANG_ORDERING_URL)
            page.goto(BUNJANG_MANAGE_URL, wait_until="domcontentloaded")
            total = len(clean_pids)
            for idx, pid in enumerate(clean_pids, start=1):
                if progress_callback is not None:
                    progress_callback(
                        idx, total, f"번장 상세 정보 수집 중 ({idx}/{total}) · PID {pid}"
                    )
                raw = page.evaluate(
                    """async (pid) => {
                        const urls = [
                            `https://api.bunjang.co.kr/api/pms/v3/products-detail/${pid}?viewerUid=-1`,
                            `https://api.bunjang.co.kr/api/1/product/${pid}/detail_info.json?version=5`,
                        ];
                        for (const url of urls) {
                            try {
                                const res = await fetch(url, { credentials: "include" });
                                if (res.ok) {
                                    return await res.json();
                                }
                            } catch (_err) {}
                        }
                        return null;
                    }""",
                    pid,
                )
                if isinstance(raw, Mapping):
                    detail = self._parse_bunjang_detail_payload(pid, raw)
                else:
                    detail = {
                        "pid": pid,
                        "title": "",
                        "price_krw": None,
                        "description": "",
                        "category_id": "",
                        "brand_name": "",
                        "keywords": (),
                        "image_urls": (),
                    }
                detail["image_url_candidates"] = tuple(
                    (url,) for url in detail["image_urls"]
                )
                expected_img_cnt = int(detail.get("image_count") or 0)
                needs_dom_fallback = (
                    not detail["image_urls"]
                    or not detail["description"]
                    or (expected_img_cnt > 1 and len(detail["image_urls"]) < expected_img_cnt)
                )
                if needs_dom_fallback:
                    detail_url = f"https://m.bunjang.co.kr/products/{pid}"
                    try:
                        page.goto(
                            detail_url,
                            wait_until="domcontentloaded",
                            timeout=45_000,
                        )
                        page.wait_for_timeout(700)
                        self._scroll_bunjang_detail_for_images(page)
                        dom_image_candidates = self._extract_bunjang_dom_images(page, pid)
                        dom_description = self._extract_bunjang_dom_description(page)
                        if dom_image_candidates:
                            # The rendered detail page is authoritative for the complete
                            # image set and retains fallback renditions per image.
                            detail["image_url_candidates"] = dom_image_candidates
                            detail["image_urls"] = tuple(
                                candidates[0] for candidates in dom_image_candidates
                            )
                        if not detail["description"] and dom_description:
                            detail["description"] = dom_description
                    except Exception as exc:
                        logger.warning(
                            "Bunjang DOM detail fallback failed for %s: %s", pid, exc
                        )
                    page.wait_for_timeout(600)
                else:
                    page.wait_for_timeout(100)
                details[pid] = detail
        return details
