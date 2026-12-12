"""Deterministic, ledger-backed copy formatting for supported sales channels."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from nnos.channels.band.post_content import band_post_body, clean_band_title
from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode

_CHANNEL_ALIASES = {
    "BUNJANG": "BUNJANG",
    "BAND": "BAND",
    "OWN_STORE": "OWN_STORE",
    "OWN-STORE": "OWN_STORE",
    "FRUITS": "FRUITS",
}
_MEASUREMENT_LABELS = {
    "shoulder": "어깨",
    "chest": "가슴",
    "sleeve": "소매",
    "length": "총장",
    "waist": "허리",
    "hip": "엉덩이",
    "thigh": "허벅지",
    "rise": "밑위",
    "hem": "밑단",
}
_CHANNEL_NAMES = {
    "BUNJANG": "bunjang",
    "BAND": "band",
    "OWN_STORE": "own_store",
    "FRUITS": "fruits",
}


@dataclass(frozen=True, slots=True)
class PlatformCopyBundle:
    """Ready-to-paste listing copy and price for one sales channel."""

    channel: str
    title: str
    body: str
    price_krw: int
    plain_description: bool


def _channel_name(channel: ChannelCode | str) -> str:
    raw = channel.value if isinstance(channel, ChannelCode) else str(channel)
    key = raw.strip().replace(" ", "_").upper()
    try:
        return _CHANNEL_ALIASES[key]
    except KeyError as exc:
        raise ValueError(f"지원하지 않는 문구 채널: {channel}") from exc


def _edited_fields(sku: Sku) -> set[str]:
    raw = sku.attributes.get("user_edited_fields", ())
    if isinstance(raw, Mapping):
        return {str(key).casefold() for key, enabled in raw.items() if enabled}
    if isinstance(raw, str):
        return {raw.casefold()}
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(field).casefold() for field in raw}
    return set()


def _measurement_text(sku: Sku) -> str:
    parts: list[str] = []
    for key, value in sku.measurements.items():
        if value is None or not str(value).strip():
            continue
        label = _MEASUREMENT_LABELS.get(str(key).casefold(), str(key))
        rendered = str(value).strip()
        if isinstance(value, (int, float)):
            rendered = f"{rendered}cm"
        parts.append(f"{label} {rendered}")
    return " · ".join(parts)


def _base_title(sku: Sku) -> str:
    return " ".join((sku.title or sku.seo_title or "상품").split())


def _bunjang_title(sku: Sku) -> str:
    parts = [sku.brand.strip(), _base_title(sku), sku.size.strip()]
    title = " ".join(dict.fromkeys(part for part in parts if part))
    return title[:40].rstrip()


def _bunjang_body(sku: Sku, plain_description: bool) -> str:
    details: list[str] = []
    if sku.material.strip():
        details.append(f"소재: {sku.material.strip()}")
    details.append(f"사이즈: {sku.size.strip() or '미기재'}")
    measurements = _measurement_text(sku)
    if measurements:
        details.append(f"실측: {measurements}")
    details.append(f"상태: {sku.condition_grade.strip() or '미기재'}")
    if sku.condition_notes.strip():
        details.append(f"상태 상세: {sku.condition_notes.strip()}")
    description = sku.description.strip()
    if description:
        details.append(description)
    # Deliberately no store branding or canned notices in either mode; this
    # guarantees complete brand isolation for the plain Damine profile.
    del plain_description
    return "\n".join(details)


def _formatted_copy(sku: Sku, channel: str, plain_description: bool) -> tuple[str, str]:
    if channel == "BUNJANG":
        return _bunjang_title(sku), _bunjang_body(sku, plain_description)
    if channel == "BAND":
        title = clean_band_title(sku.title or sku.seo_title, sku.attributes)
        return title, band_post_body(sku, sku.band_list_price_krw or sku.base_list_price_krw)
    if channel == "OWN_STORE":
        title = _base_title(sku)
        lines = [f"브랜드: {sku.brand}" if sku.brand.strip() else ""]
        lines.extend((f"카테고리: {sku.category}", f"사이즈: {sku.size}"))
        if sku.color.strip():
            lines.append(f"색상: {sku.color.strip()}")
        if sku.material.strip():
            lines.append(f"소재: {sku.material.strip()}")
        measurements = _measurement_text(sku)
        if measurements:
            lines.append(f"실측: {measurements}")
        lines.append(f"상태: {sku.condition_grade}")
        if sku.condition_notes.strip():
            lines.append(sku.condition_notes.strip())
        if sku.description.strip():
            lines.append(sku.description.strip())
        return title, "\n".join(line for line in lines if line)
    title = " · ".join(part for part in (sku.brand.strip(), _base_title(sku)) if part)
    details = ["빈티지 큐레이션", sku.category.strip(), f"사이즈 {sku.size}".strip()]
    if sku.color.strip():
        details.append(f"컬러 {sku.color.strip()}")
    if sku.material.strip():
        details.append(f"소재 {sku.material.strip()}")
    measurements = _measurement_text(sku)
    if measurements:
        details.append(f"실측 {measurements}")
    details.append(f"컨디션 {sku.condition_grade.strip()}")
    if sku.condition_notes.strip():
        details.append(sku.condition_notes.strip())
    if sku.description.strip():
        details.append(sku.description.strip())
    return title, "\n".join(part for part in details if part)


def build_platform_copy(
    sku: Sku,
    *,
    channel: ChannelCode | str,
    plain_description: bool = False,
    price_override_krw: int | None = None,
) -> PlatformCopyBundle:
    """Build local-only copy without calling an external language model."""
    name = _channel_name(channel)
    title, body = _formatted_copy(sku, name, plain_description)
    edited = _edited_fields(sku)
    channel_key = _CHANNEL_NAMES[name]
    channel_copies = sku.attributes.get("platform_copies")
    saved = channel_copies.get(channel_key) if isinstance(channel_copies, Mapping) else None
    saved = saved if isinstance(saved, Mapping) else {}

    edited_title = any(
        field in edited
        for field in (
            "title",
            "sku.title",
            f"{channel_key}_title",
            f"{channel_key}.title",
        )
    )
    edited_body = any(
        field in edited
        for field in (
            "description",
            "body",
            "sku.description",
            f"{channel_key}_body",
            f"{channel_key}.body",
            f"{channel_key}_description",
        )
    )
    if edited_title:
        title = str(saved.get("title") or sku.title or title)
    if edited_body:
        body = str(saved.get("body") or saved.get("description") or sku.description or body)
    price = price_override_krw
    if price is None:
        price = (
            sku.band_list_price_krw
            if name == "BAND" and sku.band_list_price_krw
            else sku.base_list_price_krw
        )
    return PlatformCopyBundle(
        channel=name,
        title=title,
        body=body,
        price_krw=max(0, int(price)),
        plain_description=plain_description,
    )


def build_all_platform_copies(
    sku: Sku, *, plain_description: bool = False
) -> dict[str, PlatformCopyBundle]:
    """Build copy bundles for all supported channels in stable display order."""
    return {
        channel: build_platform_copy(
            sku, channel=channel, plain_description=plain_description
        )
        for channel in ("BUNJANG", "BAND", "OWN_STORE", "FRUITS")
    }


__all__ = ["PlatformCopyBundle", "build_all_platform_copies", "build_platform_copy"]
