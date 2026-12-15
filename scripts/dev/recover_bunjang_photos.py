#!/usr/bin/env python3
"""번개장터 내 상품의 사진과 설명을 기존 전용 Chrome 세션으로 복구합니다.

상품 목록은 판매자 페이지의 실제 DOM에서 읽고, 각 모바일 상세 페이지에서
렌더링된 상품 이미지 CDN URL과 설명을 추출합니다. 별도의 로그인 정보나 API는
사용하지 않습니다.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

MANAGE_URL = "https://seller.bunjang.co.kr/proshop/feature/products"
PRODUCT_URL = "https://m.bunjang.co.kr/products/{pid}"
ROWS_SELECTOR = 'table tbody tr[role="row"]'
CELLS_SELECTOR = 'td[role="cell"]'
HEADERS_SELECTOR = 'table thead th[role="columnheader"]'
ID_BUTTON_SELECTOR = 'td[role="cell"]:nth-child(2) button'
NAME_INPUT_SELECTOR = 'input[name="name"]'
PRICE_INPUT_SELECTOR = 'input[name="price"]'
RESIZE_QUERY_KEYS = {
    "auto",
    "dpr",
    "fit",
    "fm",
    "format",
    "h",
    "height",
    "q",
    "quality",
    "resize",
    "thumb",
    "thumbnail",
    "w",
    "width",
}


def _arguments() -> argparse.Namespace:
    default_output = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / (
        "bunjang_photo_recovery"
    )
    parser = argparse.ArgumentParser(
        description="기존 번개장터 로그인 세션에서 내 상품 사진과 메타데이터를 복구합니다."
    )
    parser.add_argument(
        "--status",
        choices=("selling", "all"),
        default="selling",
        help="복구할 상품 상태 (기본: selling = 판매중/예약중, all = 전체)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=default_output,
        help=f"저장 폴더 (기본: {default_output})",
    )
    parser.add_argument(
        "--limit", type=int, help="처리할 상품 수 제한 (예: --limit 3)"
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="기존 복구 결과의 JPG/메타데이터를 지우고 다시 다운로드",
    )
    parser.add_argument(
        "--account",
        choices=("default", "slot2"),
        default="default",
        help="재사용할 번개장터 전용 Chrome 계정 프로필 (기본: default)",
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit은 1 이상의 정수여야 합니다.")
    return args


def _runtime(account: str) -> tuple[Any, Any]:
    """Load the repository's path config and dedicated Bunjang CDP transport."""
    source_root = Path(__file__).resolve().parents[1] / "src"
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))
    try:
        from nnos.config.paths import StorageConfig
        from nnos.transports.web_cdp import WebCDPTransport
    except ImportError as exc:
        raise RuntimeError(
            "프로젝트 의존성을 불러오지 못했습니다. 저장소 루트에서 실행하고 "
            "Playwright가 설치되어 있는지 확인하세요."
        ) from exc

    storage = StorageConfig.load()
    transport = WebCDPTransport(
        channel_name="bunjang",
        account_id=account,
        target_url=MANAGE_URL,
        profile_root=storage.app_root / "profiles" / "bunjang" / account,
        forensics_root=storage.forensics_root,
    )
    return storage, transport


def _cell_value(cell: Any) -> str:
    for selector in ("input", "textarea", "select"):
        controls = cell.locator(selector)
        if controls.count() == 1:
            try:
                return str(controls.input_value()).strip()
            except Exception:
                pass
    return str(cell.inner_text()).strip()


def _manage_columns(page: Any) -> dict[str, int]:
    headers = page.locator(HEADERS_SELECTOR)
    labels = [headers.nth(i).inner_text().strip() for i in range(headers.count())]
    required = ("상품번호", "상품명", "가격", "판매상태")
    if any(labels.count(label) != 1 for label in required):
        raise RuntimeError(
            "관리 페이지의 상품번호/상품명/가격/판매상태 열을 확인하지 못했습니다. "
            f"현재 열: {labels!r}"
        )
    return {label: labels.index(label) for label in required}


def _read_products(page: Any, columns: dict[str, int], status_filter: str) -> list[dict[str, Any]]:
    products: list[dict[str, Any]] = []
    rows = page.locator(ROWS_SELECTOR)
    for index in range(rows.count()):
        row = rows.nth(index)
        cells = row.locator(CELLS_SELECTOR)
        id_button = row.locator(ID_BUTTON_SELECTOR)
        pid_text = (
            id_button.inner_text().strip()
            if id_button.count() == 1
            else _cell_value(cells.nth(columns["상품번호"]))
        )
        pid_match = re.search(r"\d+", pid_text)
        title = _cell_value(cells.nth(columns["상품명"]))
        price_text = _cell_value(cells.nth(columns["가격"]))
        product_status = _cell_value(cells.nth(columns["판매상태"]))
        if not pid_match or not title:
            continue
        if status_filter == "selling" and not any(
            label in product_status for label in ("판매중", "예약중")
        ):
            continue
        price_digits = re.sub(r"\D", "", price_text)
        products.append(
            {
                "pid": pid_match.group(0),
                "title": title,
                "price": int(price_digits) if price_digits else price_text,
                "status": product_status,
            }
        )
    return products


_FOOTER_DOM_HELPERS = r"""
const visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
const counterPattern = /총\s*(\d+)\s*개\s*중\s*(\d+)\s*[-–]\s*(\d+)/;
const nodeText = (el) => (el?.innerText || el?.textContent || '').replace(/\s+/g, ' ').trim();
function findCounterElement() {
  const matching = [...document.querySelectorAll('body *')]
    .filter((el) => visible(el) && counterPattern.test(nodeText(el)));
  matching.sort((left, right) => nodeText(left).length - nodeText(right).length);
  return matching[0] || null;
}
function counterSnapshot() {
  const element = findCounterElement();
  if (!element) return null;
  const text = nodeText(element);
  const match = text.match(counterPattern);
  if (!match) return null;
  return {text: match[0], total: Number(match[1]), start: Number(match[2]), end: Number(match[3])};
}
function firstProductPid() {
  const row = document.querySelector('table tbody tr[role="row"]');
  if (!row) return '';
  const cell = row.querySelector('td[role="cell"]:nth-child(2)');
  const text = cell?.querySelector('button')?.innerText || cell?.innerText || '';
  return text.match(/\d+/)?.[0] || '';
}
function clickableTargets(root) {
  const targets = [];
  for (const element of root.querySelectorAll('button, [role="button"], svg')) {
    let target = element;
    if (element.tagName.toLowerCase() === 'svg') {
      target = element.closest('button, [role="button"]') || element.parentElement;
    }
    if (target && visible(target) && !targets.includes(target)) targets.push(target);
  }
  return targets;
}
function counterAreaHtml(counter) {
  let area = counter?.parentElement || counter;
  for (let depth = 0; area && depth < 8; depth++, area = area.parentElement) {
    if (clickableTargets(area).length >= 2) return area.outerHTML.slice(0, 500);
  }
  return (area || counter || document.body).outerHTML.slice(0, 500);
}
"""


def _footer_evaluate(page: Any, body: str, argument: Any = None) -> Any:
    expression = "arg => {\n" + _FOOTER_DOM_HELPERS + body + "\n}"
    return page.evaluate(expression, argument)


_FIRST_PID_EXPRESSION = """() => {
  const row = document.querySelector('table tbody tr[role="row"]');
  if (!row) return '';
  const idCell = row.querySelector('td[role="cell"]:nth-child(2)');
  const idText = idCell?.querySelector('button')?.innerText || idCell?.innerText || '';
  return idText.match(/\\d+/)?.[0] || '';
}"""


def _first_product_pid(page: Any) -> str:
    return str(page.evaluate(_FIRST_PID_EXPRESSION) or "").strip()


def _page_counter(page: Any) -> tuple[int, int, int, str] | None:
    snapshot = _footer_evaluate(
        page,
        "return counterSnapshot();",
    )
    if not snapshot:
        return None
    return (
        int(snapshot["total"]),
        int(snapshot["start"]),
        int(snapshot["end"]),
        str(snapshot["text"]),
    )


def _click_rightmost_footer_arrow(page: Any) -> dict[str, Any]:
    result = _footer_evaluate(
        page,
        """
const counter = findCounterElement();
if (!counter) return {clicked: false, html: document.body.outerHTML.slice(0, 500)};
let area = counter.parentElement;
let targets = [];
for (let depth = 0; area && depth < 8; depth++, area = area.parentElement) {
  targets = clickableTargets(area);
  if (targets.length >= 2) break;
}
if (!area || targets.length < 2) {
  return {clicked: false, html: counterAreaHtml(counter), reason: '화살표 버튼 2개를 찾지 못함'};
}
const rightmost = targets[targets.length - 1];
const disabled = !!rightmost.disabled || rightmost.getAttribute('aria-disabled') === 'true';
const html = area.outerHTML.slice(0, 500);
if (disabled) return {clicked: false, html, reason: '가장 오른쪽 버튼이 비활성화됨'};
rightmost.click();
return {clicked: true, html};
""",
    )
    return dict(result or {})


def _footer_debug_html(page: Any) -> str:
    value = _footer_evaluate(
        page,
        """
const counter = findCounterElement();
return counterAreaHtml(counter);
""",
    )
    return str(value or "")[:500]


def _wait_for_page_change(page: Any, previous_text: str, previous_pid: str) -> bool:
    try:
        page.wait_for_function(
            """previous => {
              const visible = (el) => !!(
                el.offsetWidth || el.offsetHeight || el.getClientRects().length
              );
              const pattern = /총\\s*(\\d+)\\s*개\\s*중\\s*(\\d+)\\s*[-–]\\s*(\\d+)/;
              const textOf = (el) => (el?.innerText || el?.textContent || '')
                .replace(/\\s+/g, ' ').trim();
              const counter = [...document.querySelectorAll('body *')]
                .filter((el) => visible(el) && pattern.test(textOf(el)))
                .sort((a, b) => textOf(a).length - textOf(b).length)[0];
              const counterText = counter ? textOf(counter).match(pattern)?.[0] || '' : '';
              const row = document.querySelector('table tbody tr[role="row"]');
              const cell = row?.querySelector('td[role="cell"]:nth-child(2)');
              const idText = cell?.querySelector('button')?.innerText || cell?.innerText || '';
              const pid = idText.match(/\\d+/)?.[0] || '';
              return (!!counterText && counterText !== previous.text) ||
                (!!pid && pid !== previous.pid);
            }""",
            arg={"text": previous_text, "pid": previous_pid},
            timeout=8_000,
        )
    except Exception:
        return False
    return bool(_page_counter(page) or _first_product_pid(page))


def _collect_products(page: Any, status_filter: str, limit: int | None) -> list[dict[str, Any]]:
    page.goto(MANAGE_URL, wait_until="domcontentloaded", timeout=45_000)
    try:
        page.locator(HEADERS_SELECTOR).first.wait_for(state="attached", timeout=8_000)
    except Exception:
        print("브라우저에서 번개장터 판매자 계정에 로그인한 뒤 Enter를 누르세요.")
        input()
        page.goto(MANAGE_URL, wait_until="domcontentloaded", timeout=45_000)
        page.locator(HEADERS_SELECTOR).first.wait_for(state="attached", timeout=60_000)
    columns = _manage_columns(page)
    collected: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    seen_pages: set[tuple[str, ...]] = set()
    current_page = 1
    while True:
        counter = _page_counter(page)
        if counter is None:
            print(
                "[페이지네이션 디버그] '총 N개 중 X - Y' 카운터를 찾지 못했습니다. "
                f"outerHTML(최대 500자): {_footer_debug_html(page)}",
                file=sys.stderr,
            )
            break
        total, start, end, counter_text = counter
        rows = page.locator(ROWS_SELECTOR)
        signature = tuple(rows.nth(i).inner_text().strip() for i in range(rows.count()))
        if signature in seen_pages:
            break
        seen_pages.add(signature)
        previous_pid = _first_product_pid(page)
        added = 0
        reached_limit = False
        for item in _read_products(page, columns, status_filter):
            if item["pid"] not in seen_pids:
                seen_pids.add(item["pid"])
                collected.append(item)
                added += 1
                if limit is not None and len(collected) >= limit:
                    reached_limit = True
                    break
        print(
            f"[목록 수집] 페이지 {current_page} ({start}-{end} / 총 {total}개): "
            f"신규 {added}개 "
            f"(누적 {len(collected)}개)"
        )
        if reached_limit or not signature or not previous_pid or end >= total:
            break

        click_result = _click_rightmost_footer_arrow(page)
        if not click_result.get("clicked"):
            reason = click_result.get("reason", "오른쪽 화살표 클릭 대상을 찾지 못함")
            html = str(click_result.get("html") or _footer_debug_html(page))[:500]
            print(
                f"[페이지네이션 디버그] 다음 페이지 클릭 실패 ({reason}). "
                f"outerHTML(최대 500자): {html}",
                file=sys.stderr,
            )
            break
        if not _wait_for_page_change(page, counter_text, previous_pid):
            print(
                "[페이지네이션 디버그] 화살표 클릭 후 8초 동안 카운터/PID가 바뀌지 않았습니다. "
                f"outerHTML(최대 500자): "
                f"{str(click_result.get('html') or _footer_debug_html(page))[:500]}",
                file=sys.stderr,
            )
            break
        if not _first_product_pid(page):
            print(
                "[페이지네이션 디버그] 다음 페이지에서 첫 상품 PID를 찾지 못했습니다. "
                f"outerHTML(최대 500자): {_footer_debug_html(page)}",
                file=sys.stderr,
            )
            break
        current_page += 1
    return collected


def _scroll_for_lazy_images(page: Any) -> None:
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


def _product_image_match(raw_url: str, pid: str) -> re.Match[str] | None:
    if "{cnt}" in raw_url.casefold() or "%7bcnt%7d" in raw_url.casefold():
        return None
    pattern = re.compile(
        rf"^https://media\.bunjang\.co\.kr/product/{re.escape(pid)}_"
        r"(\d+)_(\d+)(?:_w(\d+))?\.jpg(?:\?.*)?$"
    )
    return pattern.match(raw_url)


def _original_candidate(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.casefold() not in RESIZE_QUERY_KEYS
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(kept), parsed.fragment))


def _extract_images(page: Any, pid: str) -> list[list[str]]:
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
    grouped: dict[int, list[tuple[int | None, str]]] = {}
    seen: set[str] = set()
    for raw in raw_urls:
        url = urljoin(page.url, str(raw).strip())
        match = _product_image_match(url, pid)
        if match is None:
            continue
        if url in seen:
            continue
        seen.add(url)
        image_index = int(match.group(1))
        width = int(match.group(3)) if match.group(3) else None
        grouped.setdefault(image_index, []).append((width, url))

    # A bare URL represents the original. If unavailable, try the largest _wN
    # rendition before smaller fallbacks for the same image index.
    return [
        [
            url
            for _, url in sorted(
                grouped[image_index],
                key=lambda item: (item[0] is None, item[0] or 0),
                reverse=True,
            )
        ]
        for image_index in sorted(grouped)
    ]


def _extract_description(page: Any) -> str:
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
        return _trim_description(description)

    body_text = str(result.get("bodyText") or "")
    start = re.search(r"수량\s*\r?\n\s*1개", body_text)
    if start is None:
        return ""
    text = body_text[start.end() :]
    end = re.search(r"(?im)^\s*(?:배송비|내 상품 관리|이 상품과 비슷해요)", text)
    if end is not None:
        text = text[: end.start()]
    lines = [line.strip() for line in text.splitlines()]
    return _trim_description("\n".join(line for line in lines if line))


def _trim_description(value: str) -> str:
    boundary = re.search(r"(?im)^\s*(?:배송비|내 상품 관리|이 상품과 비슷해요)", value)
    if boundary is not None:
        value = value[: boundary.start()]
    return value.strip()


def _safe_folder_name(pid: str, title: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)[:90].strip(" ._") or "상품"
    reserved_names = {"CON", "PRN", "AUX", "NUL"}
    reserved_names.update(f"COM{i}" for i in range(1, 10))
    reserved_names.update(f"LPT{i}" for i in range(1, 10))
    if cleaned.upper() in reserved_names:
        cleaned = f"_{cleaned}"
    return f"{pid}_{cleaned}"


def _download_jpeg(url: str, target: Path, referer: str) -> None:
    request = Request(
        url,
        headers={
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": referer,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/131 Safari/537.36"
            ),
        },
    )
    with urlopen(request, timeout=45) as response:
        payload = response.read(60 * 1024 * 1024 + 1)
    if len(payload) > 60 * 1024 * 1024:
        raise ValueError("이미지 응답이 60MiB 제한을 초과했습니다.")

    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(payload)) as opened:
            image = ImageOps.exif_transpose(opened)
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
            temp_path = target.with_suffix(".jpg.part")
            image.save(temp_path, format="JPEG", quality=95, optimize=True)
            temp_path.replace(target)
    except ImportError as exc:
        raise RuntimeError("이미지를 .jpg로 저장하려면 Pillow가 필요합니다.") from exc


def _download_image(variants: list[str], target: Path, referer: str) -> str:
    errors: list[str] = []
    for variant in variants:
        preferred = _original_candidate(variant)
        candidates = [preferred]
        if variant != preferred:
            candidates.append(variant)
        for candidate in candidates:
            try:
                _download_jpeg(candidate, target, referer)
                return candidate
            except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                errors.append(f"{candidate}: {exc}")
    if not errors:
        raise RuntimeError("다운로드할 이미지 URL이 없습니다.")
    raise RuntimeError("이미지 URL 다운로드 실패: " + " | ".join(errors))


def _clear_recovery_files(folder: Path) -> None:
    """Remove only this product's old image/metadata output before overwrite."""
    for pattern in ("*.jpg", "*.jpg.part"):
        for old_file in folder.glob(pattern):
            old_file.unlink()
    for name in ("metadata.json", "metadata.json.part"):
        (folder / name).unlink(missing_ok=True)


def _folder_for(output: Path, product: dict[str, Any]) -> Path:
    return output / _safe_folder_name(product["pid"], product["title"])


def _is_complete(folder: Path) -> bool:
    return (folder / "metadata.json").is_file() and any(folder.glob("[0-9][0-9]*.jpg"))


def _existing_product_folder(
    output: Path, product: dict[str, Any], *, complete_only: bool
) -> Path | None:
    expected = _folder_for(output, product)
    candidates = [expected, *sorted(output.glob(f"{product['pid']}_*"))]
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen or not candidate.is_dir():
            continue
        seen.add(candidate)
        if not complete_only or _is_complete(candidate):
            return candidate
    return None


def _recover_product(
    page: Any, product: dict[str, Any], output: Path, folder: Path | None = None
) -> int:
    folder = folder or _folder_for(output, product)
    folder.mkdir(parents=True, exist_ok=True)
    detail_url = PRODUCT_URL.format(pid=product["pid"])
    page.goto(detail_url, wait_until="domcontentloaded", timeout=45_000)
    page.wait_for_timeout(700)
    _scroll_for_lazy_images(page)
    image_variants = _extract_images(page, product["pid"])
    if not image_variants:
        raise RuntimeError(
            "상세 페이지에서 상품 CDN 이미지 URL을 찾지 못했습니다. "
            "사이트의 DOM 구조가 달라졌을 수 있습니다."
        )
    description = _extract_description(page)
    saved_urls: list[str] = []
    for index, variants in enumerate(image_variants, start=1):
        target = folder / f"{index:02d}.jpg"
        saved_urls.append(_download_image(variants, target, detail_url))

    metadata = {
        "pid": product["pid"],
        "title": product["title"],
        "price": product["price"],
        "status": product["status"],
        "description": description,
        "image_urls": saved_urls,
        "downloaded_at": datetime.now(UTC).isoformat(),
    }
    metadata_path = folder / "metadata.json"
    temp_metadata = folder / "metadata.json.part"
    temp_metadata.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_metadata.replace(metadata_path)
    return len(saved_urls)


def _run(args: argparse.Namespace) -> int:
    _, transport = _runtime(args.account)
    args.output = args.output.expanduser()
    args.output.expanduser().mkdir(parents=True, exist_ok=True)
    try:
        transport.open(background=False)
        with transport.acquire_session("bunjang_photo_recovery"):
            transport.ensure_single_tab()
            handle = transport.acquire_primary_page()
            page = getattr(handle, "raw_page", handle)
            page.set_default_timeout(20_000)
            products = _collect_products(page, args.status, args.limit)
            if not products:
                print("복구할 상품을 찾지 못했습니다. 판매자 로그인과 목록 상태를 확인하세요.")
                return 0
            print(f"대상 상품 {len(products)}개를 찾았습니다. 저장 위치: {args.output.resolve()}")
            for index, product in enumerate(products, start=1):
                completed_folder = _existing_product_folder(
                    args.output, product, complete_only=True
                )
                if completed_folder is not None and not args.overwrite:
                    photos = len(list(completed_folder.glob("[0-9][0-9]*.jpg")))
                    print(f"[{index}/{len(products)}] 건너뜀 (사진 {photos}장): {product['title']}")
                else:
                    try:
                        folder = (
                            _existing_product_folder(
                                args.output, product, complete_only=False
                            )
                            if args.overwrite
                            else None
                        )
                        folder = folder or _folder_for(args.output, product)
                        if args.overwrite and folder.exists():
                            _clear_recovery_files(folder)
                        photos = _recover_product(page, product, args.output, folder)
                        print(
                            f"[{index}/{len(products)}] 저장 완료 "
                            f"(사진 {photos}장): {product['title']}"
                        )
                    except Exception as exc:
                        print(
                            f"[{index}/{len(products)}] 실패: "
                            f"{product['title']} — {exc}",
                            file=sys.stderr,
                        )
                if index < len(products):
                    time.sleep(random.uniform(0.8, 1.5))
        return 0
    finally:
        # Disconnect Playwright from CDP without closing the dedicated Chrome window.
        active_handle = getattr(transport, "active_handle", None)
        if active_handle is not None:
            try:
                active_handle.disconnect()
            except Exception:
                pass


def main() -> int:
    args = _arguments()
    try:
        return _run(args)
    except (RuntimeError, OSError, URLError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
