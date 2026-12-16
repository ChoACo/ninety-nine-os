"""Offline settlement parsing and optional public Bunjang history enrichment."""

from __future__ import annotations

import hashlib
import html
import posixpath
import re
import zipfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode
from xml.etree import ElementTree

from openpyxl.utils.datetime import (  # type: ignore[import-untyped]
    MAC_EPOCH,
    WINDOWS_EPOCH,
    from_excel,
)

from nnos.domain.entities import KST, kst_now_iso
from nnos.intelligence.bunjang_market_pricing import (
    CORE_CATEGORY_RULES,
    UrllibHttpTransport,
)
from nnos.intelligence.pricing_engine_v2 import resolve_market_tier
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository

SHOP_SPEC_URL = "https://api.bunjang.co.kr/api/search/v8/pw/product/specs/shop"
SHOP_SEARCH_URL = "https://api.bunjang.co.kr/api/search/v8/web/search"
PRODUCT_DETAIL_URL = "https://api.bunjang.co.kr/api/pms/v1/products/{pid}/detail/web"
SHOP_PAGE_URL = "https://m.bunjang.co.kr/shops/{shop_id}/products"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 8.0
MAX_SHOP_SEARCH_PAGES = 100
MAX_SHOP_PRODUCTS = 5_000

_SENSITIVE_HEADERS = frozenset(
    {
        "입금정보",
        "구매상점명",
        "사업자번호",
        "현금영수증발행일",
        "현금영수증승인번호",
    }
)
_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "status": ("거래상태", "판매상태", "정산상태"),
    "title": ("상품명", "상품제목", "판매상품명"),
    "price": ("상품금액", "판매금액", "정산대상금액"),
    "sold_at": ("주문일", "거래일", "결제일", "판매일", "구매확정일"),
    "order_id": ("주문번호", "거래번호", "상품주문번호", "판매번호", "주문id"),
}
_BRAND_NAMES = (
    "POLO RALPH LAUREN",
    "RALPH LAUREN",
    "THE NORTH FACE",
    "TOMMY HILFIGER",
    "MAISON MARGIELA",
    "COMME DES GARCONS",
    "ACNE STUDIOS",
    "STONE ISLAND",
    "ARC'TERYX",
    "ABERCROMBIE & FITCH",
    "LUCKY CHOUETTE",
    "PATAGONIA",
    "CARHARTT",
    "BURBERRY",
    "MONCLER",
    "STUSSY",
    "ADIDAS",
    "NIKE",
    "UNIQLO",
    "ZARA",
    "LEVI'S",
    "GUCCI",
    "PRADA",
    "HERMES",
    "CHANEL",
    "나이키",
    "아디다스",
    "유니클로",
    "자라",
    "리바이스",
    "버버리",
    "폴로",
    "랄프로렌",
    "노스페이스",
    "파타고니아",
    "칼하트",
    "타미힐피거",
    "스투시",
    "구찌",
    "프라다",
    "샤넬",
)
_WINTER_TERMS = ("패딩", "다운", "코트", "울", "캐시미어", "플리스", "목도리")
_SUMMER_TERMS = ("반팔", "민소매", "린넨", "수영복", "비치", "반바지", "쇼츠")


class JsonTransport(Protocol):
    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        ...


@dataclass(frozen=True, slots=True)
class SettlementSale:
    external_order_id: str
    raw_title: str
    sold_price_krw: int
    sold_at: str
    sold_month: int
    remote_listing_id: str = ""
    category: str = ""
    days_to_sell: int | None = None
    views_at_sale: int | None = None
    likes_at_sale: int | None = None
    source: str = "BUNJANG_HISTORY_SEED"


@dataclass(frozen=True, slots=True)
class ShopSale:
    pid: str
    raw_title: str
    sold_price_krw: int
    sold_at: str
    sold_month: int
    likes_at_sale: int | None = None
    category: str = ""
    views_at_sale: int | None = None
    listed_at: str | None = None
    days_to_sell: int | None = None


@dataclass(frozen=True, slots=True)
class SeedSummary:
    settlement_rows: int
    shop_sales_found: int
    matched_rows: int
    inserted_rows: int
    duplicate_rows: int
    shop_fetch_error: str = ""


def _header_key(value: object) -> str:
    return re.sub(r"[\s_\-]", "", str(value or "")).casefold()


def _parse_price(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        amount = int(value)
        return amount if amount > 0 else None
    match = re.search(r"\d[\d,]*", str(value))
    if not match:
        return None
    try:
        amount = int(match.group(0).replace(",", ""))
    except ValueError:
        return None
    return amount if amount > 0 else None


def _parse_sold_at(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            match = re.fullmatch(
                r"(\d{4})[./-]\s*(\d{1,2})[./-]\s*(\d{1,2})(?:\s+.*)?", text
            )
            if not match:
                return None
            try:
                parsed = datetime(
                    int(match.group(1)), int(match.group(2)), int(match.group(3))
                )
            except ValueError:
                return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    else:
        parsed = parsed.astimezone(KST)
    return parsed


_CELL_RE = re.compile(rb"<c\b([^>]*)>(.*?)</c\s*>|<c\b([^>]*)/\s*>", re.DOTALL)
_ROW_RE = re.compile(rb"<row\b([^>]*)>(.*?)</row\s*>", re.DOTALL)
_SHARED_STRING_RE = re.compile(rb"<si\b[^>]*>(.*?)</si\s*>", re.DOTALL)
_VALUE_RE = re.compile(rb"<v\b[^>]*>(.*?)</v\s*>", re.DOTALL)
_TEXT_RE = re.compile(rb"<t\b[^>]*>(.*?)</t\s*>", re.DOTALL)
_CELL_REFERENCE_RE = re.compile(rb'\br="([A-Z]+)(\d+)"')
_CELL_TYPE_RE = re.compile(rb'\bt="([^"]+)"')
_CELL_STYLE_RE = re.compile(rb'\bs="(\d+)"')
_NUMFMT_RE = re.compile(rb'\bnumFmtId="(\d+)"')
_DATE_BUILTIN_FORMAT_IDS = frozenset(
    {
        14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 28, 29, 30, 31, 32, 33,
        34, 35, 36, 45, 46, 47, 50, 51, 52, 53, 54, 55, 56, 57, 58,
    }
)


def _column_number(letters: bytes) -> int:
    value = 0
    for letter in letters:
        value = value * 26 + letter - ord("A") + 1
    return value


def _cell_parts(cell_match: re.Match[bytes]) -> tuple[bytes, bytes]:
    attributes = cell_match.group(1) or cell_match.group(3) or b""
    body = cell_match.group(2) or b""
    return attributes, body


def _worksheet_xml_paths(archive: zipfile.ZipFile) -> list[str]:
    workbook_xml = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    relationships_xml = ElementTree.fromstring(
        archive.read("xl/_rels/workbook.xml.rels")
    )
    relationships = {
        relation.attrib["Id"]: relation.attrib["Target"]
        for relation in relationships_xml
        if "Id" in relation.attrib and "Target" in relation.attrib
    }
    paths: list[str] = []
    for sheet in workbook_xml.iter():
        if sheet.tag.rsplit("}", 1)[-1] != "sheet":
            continue
        relation_id = next(
            (value for key, value in sheet.attrib.items() if key.endswith("}id")),
            None,
        )
        if relation_id is None or relation_id not in relationships:
            continue
        target = relationships[relation_id].lstrip("/")
        path = target if target.startswith("xl/") else posixpath.normpath(
            posixpath.join("xl", target)
        )
        if path in archive.namelist():
            paths.append(path)
    return paths


def _shared_strings(
    archive: zipfile.ZipFile, required_indices: set[int]
) -> dict[int, str]:
    if not required_indices or "xl/sharedStrings.xml" not in archive.namelist():
        return {}
    raw_xml = archive.read("xl/sharedStrings.xml")
    results: dict[int, str] = {}
    for index, match in enumerate(_SHARED_STRING_RE.finditer(raw_xml)):
        if index not in required_indices:
            continue
        fragments = [
            html.unescape(fragment.decode("utf-8", errors="replace"))
            for fragment in _TEXT_RE.findall(match.group(1))
        ]
        results[index] = "".join(fragments)
        if len(results) == len(required_indices):
            break
    return results


def _raw_cell_text(body: bytes) -> str:
    values = _VALUE_RE.findall(body)
    if values:
        return str(html.unescape(values[0].decode("utf-8", errors="replace")))
    return "".join(
        html.unescape(fragment.decode("utf-8", errors="replace"))
        for fragment in _TEXT_RE.findall(body)
    )


def _date_style_ids(archive: zipfile.ZipFile) -> set[int]:
    if "xl/styles.xml" not in archive.namelist():
        return set()
    styles = ElementTree.fromstring(archive.read("xl/styles.xml"))
    formats: dict[int, str] = {}
    for element in styles.iter():
        if element.tag.rsplit("}", 1)[-1] == "numFmt":
            try:
                formats[int(element.attrib["numFmtId"])] = str(
                    element.attrib["formatCode"]
                )
            except (KeyError, ValueError):
                continue
    xfs = next(
        (element for element in styles.iter() if element.tag.rsplit("}", 1)[-1] == "cellXfs"),
        None,
    )
    if xfs is None:
        return set()
    date_styles: set[int] = set()
    for style_index, xf in enumerate(xfs):
        match = _NUMFMT_RE.search(ElementTree.tostring(xf))
        if match is None:
            continue
        number_format = int(match.group(1))
        if number_format in _DATE_BUILTIN_FORMAT_IDS:
            date_styles.add(style_index)
        elif number_format in formats and re.search(
            r"[ymdhis]", formats[number_format], flags=re.IGNORECASE
        ):
            date_styles.add(style_index)
    return date_styles


def _parse_sheet_cell(
    attributes: bytes,
    body: bytes,
    shared_strings: Mapping[int, str],
    date_styles: set[int],
    epoch: datetime,
) -> tuple[int, object] | None:
    reference = _CELL_REFERENCE_RE.search(attributes)
    if reference is None:
        return None
    column = _column_number(reference.group(1))
    cell_type = _CELL_TYPE_RE.search(attributes)
    if cell_type is not None and cell_type.group(1) == b"s":
        value_match = _VALUE_RE.search(body)
        if value_match is None:
            return column, ""
        try:
            string_index = int(value_match.group(1))
        except ValueError:
            return column, ""
        return column, shared_strings.get(string_index, "")
    raw_value = _raw_cell_text(body)
    if cell_type is not None and cell_type.group(1) in {b"inlineStr", b"str"}:
        return column, raw_value
    if cell_type is not None and cell_type.group(1) == b"b":
        return column, raw_value == "1"
    if raw_value:
        style_match = _CELL_STYLE_RE.search(attributes)
        if style_match is not None and int(style_match.group(1)) in date_styles:
            try:
                return column, from_excel(float(raw_value), epoch=epoch)
            except (TypeError, ValueError, OverflowError):
                pass
    return column, raw_value


def _row_cells(row_match: re.Match[bytes]) -> list[tuple[bytes, bytes]]:
    return [_cell_parts(cell_match) for cell_match in _CELL_RE.finditer(row_match.group(2))]


def parse_settlement_workbook(path: str | Path) -> list[SettlementSale]:
    """Decode only whitelisted worksheet cells; sensitive cell values are ignored."""
    sales: list[SettlementSale] = []
    with zipfile.ZipFile(Path(path)) as archive:
        epoch = MAC_EPOCH
        workbook_xml = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        workbook_properties = next(
            (
                element
                for element in workbook_xml.iter()
                if element.tag.rsplit("}", 1)[-1] == "workbookPr"
            ),
            None,
        )
        if workbook_properties is None or workbook_properties.attrib.get("date1904") not in {
            "1",
            "true",
            "True",
        }:
            epoch = WINDOWS_EPOCH
        date_styles = _date_style_ids(archive)

        for sheet_path in _worksheet_xml_paths(archive):
            sheet_xml = archive.read(sheet_path)
            row_matches = list(_ROW_RE.finditer(sheet_xml))
            if not row_matches:
                continue
            header_raw_cells = _row_cells(row_matches[0])
            header_shared_indices: set[int] = set()
            for attributes, body in header_raw_cells:
                type_match = _CELL_TYPE_RE.search(attributes)
                value_match = _VALUE_RE.search(body)
                if (
                    type_match is not None
                    and type_match.group(1) == b"s"
                    and value_match is not None
                    and value_match.group(1).isdigit()
                ):
                    header_shared_indices.add(int(value_match.group(1)))
            shared_strings = _shared_strings(archive, header_shared_indices)
            headers: dict[str, int] = {}
            for attributes, body in header_raw_cells:
                parsed_cell = _parse_sheet_cell(
                    attributes, body, shared_strings, date_styles, epoch
                )
                if parsed_cell is None:
                    continue
                column_index, header_value = parsed_cell
                key = _header_key(header_value)
                if key and key not in _SENSITIVE_HEADERS:
                    headers[key] = column_index
            columns: dict[str, int] = {}
            for field, aliases in _HEADER_ALIASES.items():
                for alias in aliases:
                    column = headers.get(_header_key(alias))
                    if column is not None:
                        columns[field] = column
                        break
            if not {"status", "title", "price", "sold_at"}.issubset(columns):
                continue

            safe_columns = set(columns.values())
            data_raw_rows: list[tuple[int, list[tuple[bytes, bytes]]]] = []
            required_shared_indices: set[int] = set()
            for fallback_row_number, row_match in enumerate(row_matches[1:], start=2):
                row_number_match = re.search(rb'\br="(\d+)"', row_match.group(1))
                row_number = (
                    int(row_number_match.group(1))
                    if row_number_match is not None
                    else fallback_row_number
                )
                safe_raw_cells: list[tuple[bytes, bytes]] = []
                for attributes, body in _row_cells(row_match):
                    reference = _CELL_REFERENCE_RE.search(attributes)
                    if reference is None or _column_number(reference.group(1)) not in safe_columns:
                        continue
                    safe_raw_cells.append((attributes, body))
                    type_match = _CELL_TYPE_RE.search(attributes)
                    value_match = _VALUE_RE.search(body)
                    if (
                        type_match is not None
                        and type_match.group(1) == b"s"
                        and value_match is not None
                        and value_match.group(1).isdigit()
                    ):
                        required_shared_indices.add(int(value_match.group(1)))
                data_raw_rows.append((row_number, safe_raw_cells))

            shared_strings.update(_shared_strings(archive, required_shared_indices))
            for row_number, safe_raw_cells in data_raw_rows:
                row_values: dict[int, object] = {}
                for attributes, body in safe_raw_cells:
                    parsed_cell = _parse_sheet_cell(
                        attributes, body, shared_strings, date_styles, epoch
                    )
                    if parsed_cell is not None:
                        row_values[parsed_cell[0]] = parsed_cell[1]
                status = str(row_values.get(columns["status"]) or "").strip()
                title = str(row_values.get(columns["title"]) or "").strip()
                price = _parse_price(row_values.get(columns["price"]))
                sold_datetime = _parse_sold_at(row_values.get(columns["sold_at"]))
                if (
                    status != "입금완료"
                    or not title
                    or title == "배송비"
                    or price is None
                    or sold_datetime is None
                ):
                    continue
                raw_order_id = (
                    row_values.get(columns["order_id"])
                    if "order_id" in columns
                    else None
                )
                order_id = str(raw_order_id or "").strip()
                if not order_id:
                    identity = (
                        f"{Path(path).name}|{sheet_path}|{row_number}|"
                        f"{sold_datetime.isoformat()}|{price}|{title}"
                    )
                    order_id = "seed:" + hashlib.sha256(identity.encode()).hexdigest()[:24]
                sales.append(
                    SettlementSale(
                        external_order_id=order_id,
                        raw_title=title,
                        sold_price_krw=price,
                        sold_at=sold_datetime.isoformat(),
                        sold_month=sold_datetime.month,
                    )
                )
    return sales


def infer_title_attributes(title: str) -> dict[str, str]:
    """Infer apparel attributes locally without calling a model or paid service."""
    normalized = re.sub(r"\s+", " ", title).strip()
    upper = normalized.upper()
    brand = next(
        (name for name in _BRAND_NAMES if name.upper() in upper),
        "",
    )
    if brand:
        title_index = upper.find(brand.upper())
        original_brand = normalized[title_index : title_index + len(brand)]
        brand = original_brand.strip()

    category = ""
    lower_title = normalized.casefold()
    for keywords, canonical in CORE_CATEGORY_RULES:
        if any(keyword.casefold() in lower_title for keyword in keywords):
            category = canonical
            break
    if not category:
        category = "기타"

    size_match = re.search(
        r"[\[(]\s*(XXS|XXL|XXXL|XS|S|M|L|XL|FREE|\d{2,3}|W\d{2}(?:\s*L\d{2})?)\s*[\])]",
        normalized,
        flags=re.IGNORECASE,
    )
    if size_match:
        size = re.sub(r"\s+", "", size_match.group(1)).upper()
    else:
        size_match = re.search(
            r"(?<![A-Z0-9])(XXS|XXL|XXXL|XS|S|M|L|XL|FREE)(?![A-Z0-9])",
            upper,
        )
        size = size_match.group(1) if size_match else ""

    if any(term in normalized for term in _WINTER_TERMS):
        garment_season = "WINTER"
    elif any(term in normalized for term in _SUMMER_TERMS):
        garment_season = "SUMMER"
    elif any(term in normalized for term in ("자켓", "재킷", "가디건", "맨투맨")):
        garment_season = "SPRING_FALL"
    else:
        garment_season = "ALL_SEASON"
    return {
        "brand": brand,
        "category": category,
        "size": size,
        "garment_season": garment_season,
        "market_tier": resolve_market_tier(brand=brand),
    }


class BunjangShopHistoryClient:
    """Read public completed listings using the URLs verified from the live app."""

    def __init__(
        self,
        *,
        transport: JsonTransport | None = None,
        timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        detail_workers: int = 3,
    ) -> None:
        self._transport = transport or UrllibHttpTransport(
            timeout_seconds=timeout_seconds
        )
        self._timeout_seconds = timeout_seconds
        self._detail_workers = max(1, min(4, detail_workers))
        self._headers = {
            "User-Agent": "Mozilla/5.0 (compatible; NinetyNineOS historical seed)",
            "Accept": "application/json",
            "Origin": "https://m.bunjang.co.kr",
            "Referer": "https://m.bunjang.co.kr/",
        }

    def _get_json(self, url: str) -> Mapping[str, Any]:
        return self._transport.get_json(
            url,
            headers=self._headers,
            timeout_sec=self._timeout_seconds,
        )

    def list_completed_sales(self, shop_id: str) -> list[ShopSale]:
        spec_url = f"{SHOP_SPEC_URL}?{urlencode({'uid': shop_id})}"
        spec_response = self._get_json(spec_url)
        spec = _nested_mapping(spec_response, "data", "searchSpec")
        policy_key = str(spec.get("policyKey") or "")
        if not policy_key:
            raise ValueError("공개 상점 검색 응답에 policyKey가 없습니다.")

        products_by_pid: dict[str, Mapping[str, Any]] = {}
        cursor = ""
        for _ in range(MAX_SHOP_SEARCH_PAGES):
            params: dict[str, object] = {
                "uid": shop_id,
                "policyKey": policy_key,
                "size": 60,
            }
            if cursor:
                params["cursor"] = cursor
            response = self._get_json(f"{SHOP_SEARCH_URL}?{urlencode(params)}")
            search_response = _nested_mapping(
                response, "data", "responses", "mainGrid", "searchResponse"
            )
            raw_products = search_response.get("data", [])
            if not isinstance(raw_products, list):
                raise ValueError("상점 판매 목록 응답 형식이 예상과 다릅니다.")
            for raw_product in raw_products:
                if not isinstance(raw_product, Mapping):
                    continue
                pid = str(raw_product.get("pid") or "").strip()
                status = str(raw_product.get("status") or "").upper()
                if pid and status in {"SOLD_OUT", "SOLD"}:
                    products_by_pid.setdefault(pid, raw_product)
            next_cursor = str(search_response.get("cursor") or "")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
            if len(products_by_pid) >= MAX_SHOP_PRODUCTS:
                break
        else:
            raise ValueError("상점 판매 목록 페이지 수 제한에 도달했습니다.")

        products = list(products_by_pid.values())[:MAX_SHOP_PRODUCTS]
        with ThreadPoolExecutor(max_workers=self._detail_workers) as executor:
            details = list(executor.map(self._fetch_product_detail, products))
        sales: list[ShopSale] = []
        for raw_product, detail in zip(products, details, strict=True):
            pid = str(raw_product.get("pid") or "")
            title = str(raw_product.get("name") or "").strip()
            price = _parse_price(raw_product.get("price"))
            product = _nested_mapping(detail, "product")
            sold_datetime = _parse_sold_at(
                _first(product, "soldAt", "saleCompletedAt", "updatedAt")
                or raw_product.get("updatedAt")
            )
            if not pid or not title or price is None or sold_datetime is None:
                continue
            metrics = _nested_mapping(product, "metrics")
            category = _nested_mapping(product, "category")
            listed_at = _first(product, "registeredAt", "createdAt", "listedAt")
            listed_datetime = _parse_sold_at(listed_at)
            days_to_sell = (
                max(0, (sold_datetime.date() - listed_datetime.date()).days)
                if listed_datetime is not None
                else None
            )
            sales.append(
                ShopSale(
                    pid=pid,
                    raw_title=title,
                    sold_price_krw=price,
                    sold_at=sold_datetime.isoformat(),
                    sold_month=sold_datetime.month,
                    likes_at_sale=_parse_nonnegative_int(
                        metrics.get("favoriteCount")
                        if metrics.get("favoriteCount") is not None
                        else raw_product.get("favoriteCount")
                    ),
                    category=str(category.get("name") or "").strip(),
                    views_at_sale=_parse_nonnegative_int(metrics.get("viewCount")),
                    listed_at=(
                        listed_datetime.isoformat() if listed_datetime is not None else None
                    ),
                    days_to_sell=days_to_sell,
                )
            )
        return sales

    def _fetch_product_detail(self, listing: Mapping[str, Any]) -> Mapping[str, Any]:
        pid = str(listing.get("pid") or "").strip()
        try:
            response = self._get_json(PRODUCT_DETAIL_URL.format(pid=pid))
        except Exception:
            return {}
        product = _nested_mapping(response, "data", "product")
        return {"product": product} if product else {}


def _nested_mapping(root: Mapping[str, Any], *keys: str) -> Mapping[str, Any]:
    value: object = root
    for key in keys:
        if not isinstance(value, Mapping):
            return {}
        value = value.get(key)
    return value if isinstance(value, Mapping) else {}


def _first(root: Mapping[str, Any], *keys: str) -> object:
    return next((root[key] for key in keys if root.get(key) is not None), None)


def _parse_nonnegative_int(value: object) -> int | None:
    parsed = _parse_price(value)
    if parsed is not None:
        return parsed
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _normalized_match_key(title: str, price: int) -> tuple[str, int]:
    normalized = re.sub(r"[^0-9a-z가-힣]", "", title.casefold())
    return normalized, price


def seed_historical_sales(
    *,
    db: LedgerDatabase,
    xlsx_paths: Sequence[str | Path],
    shop_id: str | None = None,
    shop_client: BunjangShopHistoryClient | None = None,
) -> SeedSummary:
    """Import settlement rows and optionally enrich/add public shop sales."""
    settlement_rows: list[SettlementSale] = []
    for path in xlsx_paths:
        settlement_rows.extend(parse_settlement_workbook(path))

    shop_sales: list[ShopSale] = []
    shop_fetch_error = ""
    if shop_id:
        try:
            shop_sales = (shop_client or BunjangShopHistoryClient()).list_completed_sales(
                shop_id
            )
        except Exception as exc:
            # Network/API changes must never prevent safe settlement-only seeding.
            shop_fetch_error = str(exc)

    by_match: dict[tuple[str, int], list[ShopSale]] = {}
    for shop_sale in shop_sales:
        by_match.setdefault(
            _normalized_match_key(shop_sale.raw_title, shop_sale.sold_price_krw), []
        ).append(shop_sale)
    matched_pids: set[str] = set()
    records: list[SettlementSale] = []
    matched_rows = 0
    for sale in settlement_rows:
        match_key = _normalized_match_key(sale.raw_title, sale.sold_price_krw)
        options = by_match.get(match_key, [])
        match = next((item for item in options if item.pid not in matched_pids), None)
        if match is not None:
            matched_pids.add(match.pid)
            matched_rows += 1
            sale = replace(
                sale,
                remote_listing_id=match.pid,
                category=match.category,
                days_to_sell=match.days_to_sell,
                views_at_sale=match.views_at_sale,
                likes_at_sale=match.likes_at_sale,
                source="BUNJANG_SETTLEMENT_AND_SHOP_HISTORY_SEED",
            )
        records.append(sale)

    for shop_sale in shop_sales:
        if shop_sale.pid in matched_pids:
            continue
        records.append(
            SettlementSale(
                external_order_id=f"shop:{shop_sale.pid}",
                raw_title=shop_sale.raw_title,
                sold_price_krw=shop_sale.sold_price_krw,
                sold_at=shop_sale.sold_at,
                sold_month=shop_sale.sold_month,
                remote_listing_id=shop_sale.pid,
                category=shop_sale.category,
                days_to_sell=shop_sale.days_to_sell,
                views_at_sale=shop_sale.views_at_sale,
                likes_at_sale=shop_sale.likes_at_sale,
                source="BUNJANG_SHOP_HISTORY_SEED",
            )
        )

    repository = HistoricalSaleRepository(db)
    inserted = 0
    duplicates = 0
    imported_at = kst_now_iso()
    for sale in records:
        attrs = infer_title_attributes(sale.raw_title)
        attributes = dict(attrs)
        if sale.category:
            attributes["category"] = sale.category
        created = repository.insert_if_absent(
            external_order_id=sale.external_order_id,
            remote_listing_id=sale.remote_listing_id,
            channel_code="BUNJANG",
            raw_title=sale.raw_title,
            brand=attributes["brand"],
            category=attributes["category"],
            size=attributes["size"],
            market_tier=attributes["market_tier"],
            garment_season=attributes["garment_season"],
            sold_price_krw=sale.sold_price_krw,
            sold_at=sale.sold_at,
            sold_month=sale.sold_month,
            days_to_sell=sale.days_to_sell,
            views_at_sale=sale.views_at_sale,
            likes_at_sale=sale.likes_at_sale,
            source=sale.source,
            imported_at=imported_at,
        )
        if created:
            inserted += 1
        else:
            duplicates += 1
    return SeedSummary(
        settlement_rows=len(settlement_rows),
        shop_sales_found=len(shop_sales),
        matched_rows=matched_rows,
        inserted_rows=inserted,
        duplicate_rows=duplicates,
        shop_fetch_error=shop_fetch_error,
    )


__all__ = [
    "BunjangShopHistoryClient",
    "SeedSummary",
    "SettlementSale",
    "ShopSale",
    "infer_title_attributes",
    "parse_settlement_workbook",
    "seed_historical_sales",
]
