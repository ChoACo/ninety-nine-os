"""Official Bunjang 35-column workbook generation and immutable upload staging."""

from __future__ import annotations

import os
import re
import shutil
import sys
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from copy import copy
from dataclasses import replace
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.categories import (
    BUNJANG_LEAVES_BY_ID,
    is_size_exempt_category,
    resolve_category_id,
    template_size_options,
)
from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import GenderTarget, MediaRole, ShotType
from nnos.domain.media_order import (
    SHOT_TYPE_PRIORITY,
    effective_media,
    studio_shadow_original_map,
)
from nnos.domain.normalization import (
    fold_latin_diacritics,
    normalize_product_title,
    normalize_size,
)

OFFICIAL_COLUMN_COUNT = 35
HEADER_ROW_COUNT = 5
DATA_START_ROW = 6
IMAGE_LIMIT_PER_PRODUCT = 12
IMAGE_MAX_BYTES = 10 * 1024 * 1024
OFFICIAL_COLUMNS: dict[str, int] = {
    "title": 1,
    "category_id": 2,
    "top_size": 4,
    "bottom_size": 5,
    "condition": 23,
    "description": 24,
    "price": 25,
    "shipping_type": 26,
    "shipping_fee": 27,
    "direct_trade": 30,
    "tags": 33,
    "images": 34,
    "quantity": 35,
}
CONDITION_CODES = {
    "새상품": 1,
    "사용감 없음": 2,
    "사용감 적음": 3,
    "사용감 많음": 4,
    "거의 새것": 2,
    "중고": 3,
}
_ILLEGAL_EXCEL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SHARED_STRINGS_REL_TYPE = f"{_OFFICE_REL_NS}/sharedStrings"
_SHARED_STRINGS_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
)


class UploadBundle:
    """Self-contained staged workbook and image files for one batch."""

    def __init__(
        self,
        *,
        batch_id: str,
        root: Path,
        excel_path: Path,
        image_paths: list[Path],
        skus: list[Sku],
        image_paths_by_sku: Mapping[str, Sequence[Path]] | None = None,
    ) -> None:
        self.batch_id = batch_id
        self.root = root
        self.excel_path = excel_path
        self.image_paths = image_paths
        self.skus = skus
        self.image_paths_by_sku = {
            sku_id: list(paths)
            for sku_id, paths in (image_paths_by_sku or {}).items()
        }


def default_template_path() -> Path:
    """Resolve the bundled official workbook in source and frozen deployments."""
    frozen_root = getattr(sys, "_MEIPASS", None)
    root = Path(frozen_root) if frozen_root else Path(__file__).resolve().parents[4]
    return root / "assets" / "catalogs" / "bunjang_template.xlsx"


_BUNJANG_MIDDLE_DOT_RE = re.compile(r"[·ㆍ•∙・‧∙⋅]+")
_BUNJANG_DISALLOWED_TITLE_CHARS_RE = re.compile(
    r"[^0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ\s\[\]\(\)\-_\.,\+/&!%']+"
)


def sanitize_bunjang_title(value: object, *, max_length: int = 40) -> str:
    """Replace Bunjang-disallowed Unicode punctuation (e.g. '·' in 'M·U') cleanly."""
    text = _ILLEGAL_EXCEL_CHARS_RE.sub("", str(value or ""))
    text = _BUNJANG_MIDDLE_DOT_RE.sub(" ", text)
    text = _BUNJANG_DISALLOWED_TITLE_CHARS_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length].strip()


def _safe_text(value: object, *, max_length: int | None = None) -> str:
    text = _ILLEGAL_EXCEL_CHARS_RE.sub("", str(value or "")).strip()
    dangerous = text.startswith(("=", "+", "-", "@"))
    if max_length is not None:
        text = text[: max(0, max_length - int(dangerous))]
    return f"'{text}" if dangerous else text


def _gender(value: object) -> GenderTarget:
    if isinstance(value, GenderTarget):
        return value
    try:
        return GenderTarget(str(value))
    except ValueError:
        return GenderTarget.MEN


def _media_order(
    media: Sequence[SkuMedia], explicit_paths: Sequence[str | Path] = ()
) -> list[tuple[Path, ShotType]]:
    all_media = list(media)
    visible = effective_media(all_media, preserve_order=bool(explicit_paths))
    if not explicit_paths:
        return [
            (Path(item.studio_path or item.original_path), item.shot_type)
            for item in visible
        ]

    replacements = studio_shadow_original_map(all_media)
    visible_ids = {item.media_id for item in visible}
    hidden_shadow_paths = {
        Path(item.studio_path or item.original_path).resolve(strict=False)
        for item in all_media
        if item.media_role == MediaRole.STUDIO_SHADOW
        and item.media_id not in visible_ids
    }
    ordered_paths: list[tuple[Path, ShotType]] = []
    selected_ids: set[str] = set()
    for requested_path in explicit_paths:
        requested = Path(requested_path).resolve(strict=False)
        match = next(
            (
                item
                for item in visible
                if requested
                in {
                    Path(item.original_path).resolve(strict=False),
                    Path(item.studio_path or item.original_path).resolve(strict=False),
                }
                or (
                    item.media_id in replacements
                    and requested
                    == Path(replacements[item.media_id].original_path).resolve(
                        strict=False
                    )
                )
            ),
            None,
        )
        if match is not None:
            if match.media_id not in selected_ids:
                ordered_paths.append(
                    (
                        Path(match.studio_path or match.original_path).resolve(
                            strict=False
                        ),
                        match.shot_type,
                    )
                )
                selected_ids.add(match.media_id)
            continue
        if requested not in hidden_shadow_paths:
            ordered_paths.append((requested, ShotType.UNKNOWN))
    return ordered_paths


def _format_sizes(
    sku: Sku, category_id: int, size_options: dict[int, tuple[set[int], set[str]]]
) -> dict[int, str | None]:
    result: dict[int, str | None] = {column: None for column in range(4, 9)}
    raw = normalize_size(sku.size, evidence=sku.attributes.values(), category=sku.category)
    exempt = is_size_exempt_category(sku.category, category_id=category_id)
    unknown = bool(re.search(r"확인\s*(?:바람|필요|요망)|미확인|미상|^기타$", raw, re.I))
    if unknown and not exempt:
        raw = "기타"
    tokens = [token for token in re.split(r"[/()\s]+", raw) if token]
    for column, (category_ids, allowed) in size_options.items():
        if category_id in category_ids:
            result[column] = next((token for token in tokens if token in allowed), "기타")
    return result


def _tags(value: object) -> str:
    if isinstance(value, str):
        values = re.split(r"[,\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        values = [str(item) for item in value]
    else:
        values = []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        tag = re.sub(r"[^0-9A-Za-z가-힣]", "", item.strip().lstrip("#"))[:9]
        if tag and tag.casefold() not in seen:
            result.append(f"#{tag}")
            seen.add(tag.casefold())
        if len(result) >= 5:
            break
    return " ".join(result)


def _official_row(
    sku: Sku,
    media: Sequence[SkuMedia],
    *,
    price_krw: int,
    title_override: str | None,
    body_override: str | None,
    size_options: dict[int, tuple[set[int], set[str]]],
    explicit_paths: Sequence[str | Path] = (),
) -> dict[int, object]:
    category_id = resolve_category_id(sku.category, sku.gender_target)
    leaf = BUNJANG_LEAVES_BY_ID.get(category_id)
    if leaf is None:
        raise ValueError(f"카테고리 ID가 공식 리프가 아닙니다: {category_id}")
    clothing_category = "의류" in leaf.top_name or (
        "아동" in leaf.top_name and "유아" in leaf.top_name
    )
    size_exempt = not clothing_category or is_size_exempt_category(
        sku.category, category_id=category_id
    )
    sizes = _format_sizes(sku, category_id, size_options)
    description = fold_latin_diacritics(
        body_override if body_override is not None else sku.description
    )
    actual_size = normalize_size(sku.size, evidence=sku.attributes.values(), category=sku.category)
    unknown_size = bool(
        re.search(r"확인\s*(?:바람|필요|요망)|미확인|미상|^기타$", actual_size, re.I)
    )
    if size_exempt:
        description = re.sub(
            r"(?im)^\s*(?:사이즈|표기\s*사이즈)\s*[:：].*(?:\n|$)",
            "",
            description,
        )
        if unknown_size:
            description = re.sub(
                r"확인\s*(?:바람|필요|요망)|미확인|미상",
                "",
                description,
                flags=re.I,
            ).strip()
    if (
        not size_exempt
        and actual_size
        and actual_size.casefold() != "free"
        and actual_size not in description
    ):
        label = "사이즈" if actual_size == "기타" else "표기 사이즈"
        description = f"{label}: {actual_size}\n{description}"
    title = sanitize_bunjang_title(
        fold_latin_diacritics(
            normalize_product_title(
                title_override if title_override is not None else sku.title,
                max_length=40,
            )
        ),
        max_length=40,
    )
    if not clothing_category:
        title = re.sub(r"^\[\s*(?:기타|Free|FREE)\s*\]\s*", "", title, flags=re.I)
    elif unknown_size:
        title = re.sub(
            r"^\[\s*(?:확인\s*(?:바람|필요|요망)|미확인|미상)\s*\]",
            "[기타]",
            title,
            flags=re.I,
        )
    feature_values = sku.attributes.get("features", ())
    hashtag_values = sku.attributes.get("hashtags", ())
    features = (
        fold_latin_diacritics(feature_values)
        if isinstance(feature_values, str)
        else tuple(
            fold_latin_diacritics(str(feature)) for feature in feature_values or ()
        )
    )
    hashtags = (
        fold_latin_diacritics(hashtag_values)
        if isinstance(hashtag_values, str)
        else tuple(fold_latin_diacritics(str(tag)) for tag in hashtag_values or ())
    )
    generated_tags = [
        fold_latin_diacritics(tag)
        for tag in build_bunjang_hashtags(
            brand=fold_latin_diacritics(sku.brand),
            category=sku.category,
            title=title,
            material=fold_latin_diacritics(sku.material),
            features=features,
            gender_target=sku.gender_target,
            hashtags=hashtags,
        )
    ]
    filenames = [path.name for path, _ in _media_order(media, explicit_paths)]
    condition = sku.condition_grade.strip()
    if condition == "확인 필요" or condition not in CONDITION_CODES:
        raise ValueError("상품 상태를 확인한 뒤 상태 항목을 선택해 주세요.")
    if not sku.category.strip() or sku.category.strip().casefold() in {
        "기타",
        "미분류",
        "unknown",
    }:
        raise ValueError("번개장터 세부 카테고리를 확인해 주세요.")
    if len(title.strip()) < 2:
        raise ValueError("번개장터 상품명은 2자 이상이어야 합니다.")
    if isinstance(price_krw, bool) or not isinstance(price_krw, int) or price_krw < 500:
        raise ValueError("번개장터 등록 가격은 500원 이상의 정수여야 합니다.")
    if not 10 <= len(str(description).strip()) <= 2_500:
        raise ValueError("번개장터 상품 설명은 10~2,500자여야 합니다.")
    return {
        1: _safe_text(title, max_length=40),
        2: category_id,
        **sizes,
        23: CONDITION_CODES.get(condition, 3),
        24: _safe_text(description or "상품 상태는 사진을 확인해 주세요.", max_length=2_000),
        25: max(0, int(price_krw)),
        26: "별도",
        27: 3_500,
        30: "불가능",
        33: _tags(generated_tags),
        34: _safe_text(",".join(dict.fromkeys(filenames))),
        35: 1,
    }


def _copy_row_style(sheet: object, source_row: int, target_row: int) -> None:
    for column in range(1, OFFICIAL_COLUMN_COUNT + 1):
        source = sheet.cell(source_row, column)  # type: ignore[attr-defined]
        target = sheet.cell(target_row, column)  # type: ignore[attr-defined]
        if source.has_style:
            target._style = copy(source._style)
        target.number_format = source.number_format
        target.alignment = copy(source.alignment)
        target.protection = copy(source.protection)


def _shared_text(node: ET.Element) -> str:
    return "".join(child.text or "" for child in node.iter(f"{{{_SPREADSHEET_NS}}}t"))


def _normalize_data_strings_as_shared_strings(path: Path) -> None:
    """Convert data-row inline strings into OOXML shared strings for Bunjang's importer."""
    ET.register_namespace("", _SPREADSHEET_NS)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.shared.tmp")
    try:
        with zipfile.ZipFile(path) as source:
            names = set(source.namelist())
            shared_name = "xl/sharedStrings.xml"
            shared_root = (
                ET.fromstring(source.read(shared_name))
                if shared_name in names
                else ET.Element(f"{{{_SPREADSHEET_NS}}}sst")
            )
            entries = list(shared_root.findall(f"{{{_SPREADSHEET_NS}}}si"))
            indexes = {_shared_text(item): index for index, item in enumerate(entries)}
            replacements: dict[str, bytes] = {}
            converted = references = 0
            sheets = [
                name
                for name in names
                if name.startswith("xl/worksheets/") and name.endswith(".xml")
            ]
            for name in sheets:
                root = ET.fromstring(source.read(name))
                changed = False
                for cell in root.iter(f"{{{_SPREADSHEET_NS}}}c"):
                    if cell.get("t") != "inlineStr":
                        continue
                    match = re.search(r"(\d+)$", cell.get("r", ""))
                    if not match or int(match.group(1)) < DATA_START_ROW:
                        continue
                    inline = cell.find(f"{{{_SPREADSHEET_NS}}}is")
                    if inline is None:
                        continue
                    text = _shared_text(inline)
                    index = indexes.get(text)
                    if index is None:
                        index = len(entries)
                        item = ET.Element(f"{{{_SPREADSHEET_NS}}}si")
                        text_node = ET.SubElement(item, f"{{{_SPREADSHEET_NS}}}t")
                        if text != text.strip():
                            text_node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                        text_node.text = text
                        entries.append(item)
                        indexes[text] = index
                    cell.remove(inline)
                    cell.set("t", "s")
                    ET.SubElement(cell, f"{{{_SPREADSHEET_NS}}}v").text = str(index)
                    converted += 1
                    changed = True
                references += sum(
                    cell.get("t") == "s" for cell in root.iter(f"{{{_SPREADSHEET_NS}}}c")
                )
                if changed:
                    replacements[name] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            if not converted:
                raise RuntimeError("공유 문자열로 변환할 상품 데이터가 없습니다.")
            for child in list(shared_root):
                shared_root.remove(child)
            shared_root.extend(entries)
            shared_root.set("count", str(references))
            shared_root.set("uniqueCount", str(len(entries)))
            replacements[shared_name] = ET.tostring(
                shared_root, encoding="utf-8", xml_declaration=True
            )

            content_name = "[Content_Types].xml"
            content = ET.fromstring(source.read(content_name))
            if not any(
                item.get("PartName") == "/xl/sharedStrings.xml"
                for item in content.findall(f"{{{_CONTENT_TYPES_NS}}}Override")
            ):
                ET.SubElement(
                    content,
                    f"{{{_CONTENT_TYPES_NS}}}Override",
                    {
                        "PartName": "/xl/sharedStrings.xml",
                        "ContentType": _SHARED_STRINGS_CONTENT_TYPE,
                    },
                )
            ET.register_namespace("", _CONTENT_TYPES_NS)
            replacements[content_name] = ET.tostring(
                content, encoding="utf-8", xml_declaration=True
            )

            rels_name = "xl/_rels/workbook.xml.rels"
            rels = ET.fromstring(source.read(rels_name))
            relationships = rels.findall(f"{{{_PACKAGE_REL_NS}}}Relationship")
            if not any(item.get("Type") == _SHARED_STRINGS_REL_TYPE for item in relationships):
                used = {item.get("Id", "") for item in relationships}
                suffix = 1
                while f"rId{suffix}" in used:
                    suffix += 1
                ET.SubElement(
                    rels,
                    f"{{{_PACKAGE_REL_NS}}}Relationship",
                    {
                        "Id": f"rId{suffix}",
                        "Type": _SHARED_STRINGS_REL_TYPE,
                        "Target": "sharedStrings.xml",
                    },
                )
            ET.register_namespace("", _PACKAGE_REL_NS)
            replacements[rels_name] = ET.tostring(rels, encoding="utf-8", xml_declaration=True)

            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as target:
                for info in source.infolist():
                    target.writestr(
                        info, replacements.get(info.filename, source.read(info.filename))
                    )
                if shared_name not in names:
                    target.writestr(shared_name, replacements[shared_name])
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def export_bunjang_excel(
    skus: Iterable[Sku],
    output_path: str | Path,
    *,
    media_by_sku: Mapping[str, Sequence[SkuMedia]] | None = None,
    media_paths_by_sku: Mapping[str, Sequence[str | Path]] | None = None,
    prices_by_sku: Mapping[str, int] | None = None,
    titles_by_sku: Mapping[str, str] | None = None,
    bodies_by_sku: Mapping[str, str] | None = None,
    template_path: str | Path | None = None,
) -> Path:
    """Write official A:AI rows at row 6+, preserving the template's first five rows."""
    try:
        from openpyxl import load_workbook  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("엑셀 내보내기에는 openpyxl 패키지가 필요합니다.") from exc
    selected = list(skus)
    if not selected:
        raise ValueError("엑셀로 내보낼 상품이 없습니다.")
    destination = Path(output_path).expanduser().resolve()
    if destination.suffix.casefold() != ".xlsx":
        destination = destination.with_suffix(".xlsx")
    destination.parent.mkdir(parents=True, exist_ok=True)
    template = Path(template_path).resolve() if template_path else default_template_path()
    if not template.is_file():
        raise FileNotFoundError(f"번개장터 공식 엑셀 템플릿을 찾을 수 없습니다: {template}")
    workbook = load_workbook(template)
    temporary = destination.with_name(f".{destination.stem}.{uuid4().hex}.tmp.xlsx")
    try:
        sheet = workbook.active
        options = template_size_options(sheet)
        for row in sheet.iter_rows(min_row=DATA_START_ROW, max_row=sheet.max_row):
            for cell in row:
                cell.value = None
        for index, sku in enumerate(selected):
            row_num = DATA_START_ROW + index
            if index:
                _copy_row_style(sheet, DATA_START_ROW, row_num)
            row = _official_row(
                sku,
                (media_by_sku or {}).get(sku.sku_id, ()),
                price_krw=(prices_by_sku or {}).get(sku.sku_id, sku.base_list_price_krw),
                title_override=(titles_by_sku or {}).get(sku.sku_id),
                body_override=(bodies_by_sku or {}).get(sku.sku_id),
                size_options=options,
                explicit_paths=(media_paths_by_sku or {}).get(sku.sku_id, ()),
            )
            for column in range(1, OFFICIAL_COLUMN_COUNT + 1):
                value = row.get(column)
                sheet.cell(row_num, column).value = None if value == "" else value
            sheet.cell(row_num, 25).number_format = "#,##0"
            sheet.cell(row_num, 27).number_format = "#,##0"
            sheet.cell(row_num, 35).number_format = "0"
        last_row = DATA_START_ROW + len(selected) - 1
        if sheet.max_row > last_row:
            sheet.delete_rows(last_row + 1, sheet.max_row - last_row)
        workbook.save(temporary)
        _normalize_data_strings_as_shared_strings(temporary)
        os.replace(temporary, destination)
    finally:
        workbook.close()
        temporary.unlink(missing_ok=True)
    return destination


def _convert_to_jpeg(source: Path, destination: Path) -> Path:
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("이미지 변환에는 Pillow 패키지가 필요합니다.") from exc
    destination = destination.with_suffix(".jpg")
    with Image.open(source) as opened:
        image = opened.convert("RGB")
        quality = 92
        while True:
            image.save(destination, format="JPEG", quality=quality, optimize=True)
            if destination.stat().st_size <= IMAGE_MAX_BYTES:
                return destination
            if quality > 42:
                quality -= 10
            else:
                width, height = image.size
                if max(width, height) <= 32:
                    raise ValueError(f"10MB 이하 JPEG로 변환할 수 없습니다: {source.name}")
                image = image.resize((max(1, int(width * 0.8)), max(1, int(height * 0.8))))
                quality = 82


def stage_upload_bundle(
    requests: Sequence[object],
    *,
    output_root: str | Path,
    media_by_sku: Mapping[str, Sequence[SkuMedia]] | None = None,
    template_path: str | Path | None = None,
) -> UploadBundle:
    """Copy (never modify) request media into a private directory and verify AH filenames."""
    from nnos.channels.base import PublishRequest

    if not requests or any(not isinstance(item, PublishRequest) for item in requests):
        raise ValueError("스테이징할 번개장터 PublishRequest가 필요합니다.")
    batch_id = uuid4().hex
    root = Path(output_root).expanduser().resolve() / f"batch-{batch_id}"
    images_root = root / "images"
    images_root.mkdir(parents=True, exist_ok=False)
    staged: list[Path] = []
    skus: list[Sku] = []
    paths_by_sku: dict[str, list[Path]] = {}
    prices: dict[str, int] = {}
    titles: dict[str, str] = {}
    bodies: dict[str, str] = {}
    for product_index, request in enumerate(requests, 1):
        assert isinstance(request, PublishRequest)
        if len(request.media_paths) == 0 or len(request.media_paths) > IMAGE_LIMIT_PER_PRODUCT:
            raise ValueError(
                f"상품 사진은 1~{IMAGE_LIMIT_PER_PRODUCT}장이어야 합니다: {request.sku.sku_code}"
            )
        records = (media_by_sku or {}).get(request.sku.sku_id, ())
        ordered = (
            _media_order(records, request.media_paths)
            if records
            else [(Path(path), ShotType.UNKNOWN) for path in request.media_paths]
        )
        product_paths: list[Path] = []
        for image_index, (source, _shot) in enumerate(ordered, 1):
            source = source.expanduser().resolve()
            if not source.is_file():
                raise FileNotFoundError(f"업로드 사진을 찾을 수 없습니다: {source}")
            suffix = source.suffix.casefold()
            copy_as_is = suffix in {".jpg", ".jpeg", ".png"} and (
                source.stat().st_size <= IMAGE_MAX_BYTES
            )
            sku_short = re.sub(r"[^A-Za-z0-9]", "", request.sku.sku_id)[-8:].lower()
            extension = suffix if copy_as_is else ".jpg"
            staged_name = (
                f"{product_index:03d}_{sku_short or 'sku'}_{image_index:02d}{extension}"
            )
            candidate = images_root / staged_name
            if candidate.exists():
                raise ValueError(f"배치 내 이미지 파일명이 중복됩니다: {candidate.name}")
            if copy_as_is:
                shutil.copy2(source, candidate)
            else:
                candidate = _convert_to_jpeg(source, candidate)
            if candidate.stat().st_size > IMAGE_MAX_BYTES:
                raise ValueError(f"사진은 10MB 이하여야 합니다: {candidate.name}")
            staged.append(candidate)
            product_paths.append(candidate)
        feature_values = request.sku.attributes.get("features", ())
        hashtag_values = request.sku.attributes.get("hashtags", ())
        features = (
            fold_latin_diacritics(feature_values)
            if isinstance(feature_values, str)
            else tuple(
                fold_latin_diacritics(str(feature))
                for feature in feature_values or ()
            )
        )
        hashtags = (
            fold_latin_diacritics(hashtag_values)
            if isinstance(hashtag_values, str)
            else tuple(
                fold_latin_diacritics(str(tag)) for tag in hashtag_values or ()
            )
        )
        generated_tags = [
            fold_latin_diacritics(tag)
            for tag in build_bunjang_hashtags(
                brand=fold_latin_diacritics(request.sku.brand),
                category=request.sku.category,
                title=request.title_override or request.sku.title,
                material=fold_latin_diacritics(request.sku.material),
                features=features,
                gender_target=request.sku.gender_target,
                hashtags=hashtags,
            )
        ]
        skus.append(
            replace(
                request.sku,
                attributes={**request.sku.attributes, "hashtags": generated_tags},
            )
        )
        paths_by_sku[request.sku.sku_id] = product_paths
        prices[request.sku.sku_id] = request.price_krw
        titles[request.sku.sku_id] = request.title_override or request.sku.title
        bodies[request.sku.sku_id] = request.body_override or request.sku.description
    excel = export_bunjang_excel(
        skus,
        root / "bunjang-upload.xlsx",
        media_by_sku=media_by_sku,
        media_paths_by_sku=paths_by_sku,
        prices_by_sku=prices,
        titles_by_sku=titles,
        bodies_by_sku=bodies,
        template_path=template_path,
    )
    from openpyxl import load_workbook

    workbook = load_workbook(excel, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        workbook_names: set[str] = set()
        if sheet.max_row - HEADER_ROW_COUNT != len(skus):
            raise RuntimeError("번개장터 엑셀 행 수와 요청 상품 수가 다릅니다.")
        for row_num, sku in enumerate(skus, DATA_START_ROW):
            actual = [
                name.strip()
                for name in str(sheet.cell(row_num, 34).value or "").split(",")
                if name.strip()
            ]
            expected = [path.name for path in paths_by_sku[sku.sku_id]]
            if actual != expected:
                raise RuntimeError(f"AH{row_num} 파일명이 스테이징 이미지와 일치하지 않습니다.")
            workbook_names.update(actual)
        if workbook_names != {path.name for path in staged}:
            raise RuntimeError("AH열 파일명과 스테이징 폴더의 파일명이 100% 일치하지 않습니다.")
    finally:
        workbook.close()
    return UploadBundle(
        batch_id=batch_id,
        root=root,
        excel_path=excel,
        image_paths=staged,
        skus=skus,
        image_paths_by_sku=paths_by_sku,
    )


__all__ = [
    "DATA_START_ROW",
    "HEADER_ROW_COUNT",
    "IMAGE_LIMIT_PER_PRODUCT",
    "IMAGE_MAX_BYTES",
    "OFFICIAL_COLUMN_COUNT",
    "OFFICIAL_COLUMNS",
    "SHOT_TYPE_PRIORITY",
    "UploadBundle",
    "default_template_path",
    "export_bunjang_excel",
    "stage_upload_bundle",
]
