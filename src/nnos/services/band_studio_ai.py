"""Independent ultra-lightweight AI analysis pipeline dedicated to Naver Band Studio.

This module is strictly isolated from Bunjang market search, pricing engines,
and long-form description generators.  It keeps high-resolution local tag OCR
and focuses a single fast vision call on:
  - size, brand, category, gender_target, visual features, and Band title
  - stripping '노브랜드' from the Band title whenever brand is unbranded
  - replacing market-price lookup with Band's fixed pricing (padding/coat
    10,000 KRW, all other apparel 5,000 KRW)
  - skipping long-form descriptions entirely.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from nnos.budget.pricing_table import NORMAL_ROLE_MODELS
from nnos.channels.band.post_content import (
    is_no_brand,
    strip_no_brand_from_band_title,
)
from nnos.domain.enums import BudgetBucket, GenderTarget, MediaRole, ShotType, SkuState
from nnos.domain.gender_taxonomy import (
    classify_brand_gender,
    heal_corrupted_category,
    is_kids_only_garment,
    is_unambiguous_kids_size,
)
from nnos.domain.media_order import sort_media_standard
from nnos.domain.normalization import (
    enforce_size_measurement_evidence,
    normalize_gbt_adult_size,
    normalize_size,
)
from nnos.gpu.tag_ocr import parse_tag_ocr
from nnos.intelligence.openrouter_client import (
    KOREAN_COPY_REQUIREMENT,
    ImagePayload,
    ensure_korean_catalog_copy,
    select_vision_image_indices,
)
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.vision_cache_repo import VisionCacheRepository
from nnos.services.cashflow_models import _is_band_padding_or_coat

logger = logging.getLogger(__name__)

BAND_STUDIO_VISION_MAX_IMAGES = 6
CLEAN_REANALYZE_VISION_MODEL = "google/gemini-2.5-flash"
BAND_FIXED_PADDING_COAT_KRW = 10_000
BAND_FIXED_GENERAL_KRW = 5_000

_BAND_LITE_PROMPT = (
    "네이버밴드 전용 초경량 상품 분석입니다. "
    "시세 검색, 가격 추정, 긴 상세설명, 모델명/품번 추론은 모두 생략하고 "
    "오직 사진과 택 OCR 근거만으로 아래 핵심 항목만 간결하게 JSON으로 반환하세요.\n"
    "필수 집중 항목: brand(브랜드), category(카테고리), gender_target(MEN/WOMEN/KIDS/UNISEX), "
    "size(목택·케어택에 실제 인쇄된 원문 사이즈), "
    "size_source('neck_tag'|'care_tag'|'garment_print'|'none'), "
    "features(핵심 디자인·소재·핏 특징 1~3어절), title(밴드용 간결 제목).\n"
    "규칙:\n"
    "1. 목택·케어택·보조 사이즈택에 실제 인쇄된 영문/한글 브랜드와 사이즈를 최우선으로 읽으세요.\n"
    "2. 사이즈는 절대 옷 외관이나 핏으로 추정하지 마세요! "
    "목택/케어택/인쇄에서 실제 사이즈 표기를 읽은 경우에만 size와 "
    "size_source('neck_tag'/'care_tag'/'garment_print')를 적고, "
    "사진에서 사이즈 표기가 보이지 않으면 반드시 "
    "size='확인 필요', size_source='none'으로 반환하세요.\n"
    "3. 혼용률(면 100%), 세탁온도(30℃), 제조연도(2023), 품번 숫자를 사이즈로 착각하지 마세요.\n"
    "4. 브랜드가 없거나 판독 불가한 경우 brand는 빈 문자열(\"\")로 두고, "
    "title에는 '노브랜드', 'NO BRAND', '무브랜드' 같은 문구를 절대 넣지 마세요.\n"
    "5. 유아·아동 전문 브랜드(베베드피노·블루독·밍크뮤 등)나 바디수트·우주복·롬퍼, "
    "또는 아동 연령/신장 표기가 확인되면 반드시 gender_target을 KIDS로 판정하세요.\n"
    "6. title은 '[사이즈] 브랜드 특징 품목' 순서로 간결하게 작성하되 "
    "(브랜드가 없으면 '[사이즈] 성별/특징 품목'), 색상은 꼭 필요할 때만 넣고 과장하지 마세요.\n"
    "7. description은 빈 문자열(\"\")로 반환하세요.\n"
)


def compute_band_fixed_price_krw(sku_like: Any) -> tuple[int, str]:
    """Return ``(price_krw, rationale)`` using the canonical Band fixed-price rule."""
    if _is_band_padding_or_coat(sku_like):
        return BAND_FIXED_PADDING_COAT_KRW, "패딩·코트 고정가 · 10,000원"
    return BAND_FIXED_GENERAL_KRW, "일반 의류 고정가 · 5,000원"


def resolve_band_gender(
    raw_gender: object,
    *,
    brand: str,
    category: str,
    title: str,
    size: str,
    ocr_summary: str,
) -> GenderTarget:
    """Apply deterministic gender guardrails on top of the vision classification."""
    evidence = f"{title} {category} {ocr_summary}".strip()
    if is_kids_only_garment(evidence) or is_unambiguous_kids_size(size, evidence):
        return GenderTarget.KIDS
    brand_override = classify_brand_gender(brand, evidence)
    if brand_override:
        try:
            return GenderTarget(brand_override)
        except ValueError as exc:
            logger.debug("Ignored %s in resolve_band_gender: %s", type(exc).__name__, exc)
    key = str(raw_gender or "").strip().upper()
    mapping = {
        "MEN": GenderTarget.MEN,
        "MALE": GenderTarget.MEN,
        "남성": GenderTarget.MEN,
        "남자": GenderTarget.MEN,
        "WOMEN": GenderTarget.WOMEN,
        "FEMALE": GenderTarget.WOMEN,
        "여성": GenderTarget.WOMEN,
        "여자": GenderTarget.WOMEN,
        "KIDS": GenderTarget.KIDS,
        "CHILD": GenderTarget.KIDS,
        "아동": GenderTarget.KIDS,
        "키즈": GenderTarget.KIDS,
        "UNISEX": GenderTarget.UNISEX,
        "공용": GenderTarget.UNISEX,
    }
    return mapping.get(key, GenderTarget.UNISEX)


def build_band_studio_title(
    *,
    raw_title: str,
    size: str,
    brand: str,
    category: str,
    features: str,
    gender_target: GenderTarget,
) -> str:
    """Build a clean Band title with '노브랜드' strictly stripped."""
    cleaned = strip_no_brand_from_band_title(raw_title)
    clean_size = str(size or "").strip()
    clean_brand = "" if is_no_brand(brand) else str(brand or "").strip()
    if cleaned:
        if clean_size and not cleaned.startswith("["):
            cleaned = f"[{clean_size}] {cleaned}"
        return strip_no_brand_from_band_title(cleaned)

    parts: list[str] = []
    if clean_size:
        parts.append(f"[{clean_size}]")
    if clean_brand:
        parts.append(clean_brand)
    else:
        gender_prefix = {
            GenderTarget.MEN: "남성",
            GenderTarget.WOMEN: "여성",
            GenderTarget.KIDS: "아동",
            GenderTarget.UNISEX: "",
        }.get(gender_target, "")
        if gender_prefix:
            parts.append(gender_prefix)
    if features.strip():
        parts.append(features.strip())
    if category.strip():
        parts.append(category.strip().split(">")[-1].strip())
    return strip_no_brand_from_band_title(" ".join(parts)) or "의류"


def analyze_band_studio_skus(
    runtime: Any,
    sku_ids: tuple[str, ...],
    *,
    force_refresh: bool = False,
) -> tuple[str, ...]:
    """Run ultra-lightweight OCR + vision metadata analysis + fixed Band pricing."""
    client = getattr(runtime, "openrouter_client", None)
    if client is None:
        raise RuntimeError("OpenRouter API 키를 설정한 뒤 분석을 실행하세요.")

    repository = SkuRepository(runtime.db)
    vision_cache = VisionCacheRepository(runtime.db)
    updated_ids: list[str] = []

    for sku_id in sku_ids:
        sku = repository.get_sku(sku_id)
        if sku is None:
            continue
        if force_refresh:
            vision_cache.invalidate_for_sku(sku_id)

        media = repository.list_media(sku_id)
        originals = [item for item in media if item.media_role == MediaRole.ORIGINAL]
        if not originals:
            raise ValueError(f"{sku.sku_code}: 분석할 원본 사진이 없습니다.")

        # 1. Classify missing shots FIRST so tag OCR and vision both target TAG/CARE_LABEL
        unclassified = [item for item in originals if item.shot_type == ShotType.UNKNOWN]
        classify_fn = getattr(runtime, "_classify_studio_shots", None)
        if unclassified and callable(classify_fn):
            try:
                classified = classify_fn([Path(item.original_path) for item in unclassified])
            except Exception:
                classified = {}
            if classified:
                remote_by_path = {
                    str(Path(path)): str(value) for path, value in classified.items()
                }
                refreshed = []
                for item in originals:
                    val = remote_by_path.get(str(Path(item.original_path)))
                    if val is None:
                        val = remote_by_path.get(str(Path(item.original_path).resolve()))
                    if val is not None:
                        try:
                            item = repository.update_media(item.media_id, shot_type=ShotType(val))
                        except ValueError as exc:
                            logger.debug(
                                "Ignored %s in analyze_band_studio_skus: %s",
                                type(exc).__name__, exc,
                            )
                    refreshed.append(item)
                ordered = sort_media_standard(refreshed)
                front = next((i for i in ordered if i.shot_type == ShotType.FRONT), None)
                primary_id = front.media_id if front is not None else ordered[0].media_id
                for idx, item in enumerate(ordered):
                    repository.update_media(
                        item.media_id, sort_order=idx, is_primary=(item.media_id == primary_id)
                    )
                originals = ordered

        # 2. High-resolution local tag OCR (now targeting classified TAG/CARE_LABEL shots!)
        stored_ocr_chunks = [
            str(item.local_ocr_text or "").strip()
            for item in originals
            if str(item.local_ocr_text or "").strip()
        ]
        if not force_refresh and stored_ocr_chunks:
            tag_facts = parse_tag_ocr("\n".join(stored_ocr_chunks))
        else:
            try:
                tag_ocr = runtime._get_local_tag_ocr_engine()
                tag_facts = tag_ocr.scan(
                    [item.original_path for item in originals],
                    shot_types={
                        item.original_path: item.shot_type.value for item in originals
                    },
                )
            except Exception as exc:
                logger.info("Band Studio tag OCR skipped safely: %s", exc)
                tag_facts = parse_tag_ocr("")
        ocr_summary = tag_facts.summary

        # 3. Select up to 4 most informative photos (FRONT + NECK + CARE + DETAIL)
        shot_types = [item.shot_type.value for item in originals]
        selected_indices = select_vision_image_indices(
            shot_types, limit=BAND_STUDIO_VISION_MAX_IMAGES
        )
        targets = [
            (Path(originals[idx].original_path), originals[idx].shot_type.value)
            for idx in selected_indices
        ]
        if len(targets) >= 2:
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                payloads = list(
                    pool.map(
                        lambda pair: ImagePayload.from_file(pair[0], shot_type=pair[1]),
                        targets,
                    )
                )
        else:
            payloads = [ImagePayload.from_file(p, shot_type=s) for p, s in targets]

        # 4. Ultra-lightweight Band vision call (separate cache namespace: band_lite)
        model_name = (
            CLEAN_REANALYZE_VISION_MODEL if force_refresh else NORMAL_ROLE_MODELS["writing"]
        )
        cache_model_tag = f"band_lite_v2:{model_name}"
        image_hashes = [payload.sha256_hex for payload in payloads]
        cache_key = vision_cache.make_cache_key(cache_model_tag, image_hashes, {})
        cached = None if force_refresh else vision_cache.get_analysis(cache_key)
        if cached is None:
            ocr_block = (
                f"[고해상도 로컬 택 OCR — 판독 근거] {ocr_summary}\n"
                if ocr_summary
                else ""
            )
            response = client.call_role(
                "writing",
                KOREAN_COPY_REQUIREMENT + ocr_block + _BAND_LITE_PROMPT,
                bucket=BudgetBucket.INTAKE,
                images=payloads,
                max_images=BAND_STUDIO_VISION_MAX_IMAGES,
                max_tokens=700 if force_refresh else 500,
                sku_id=sku_id,
                extra_cache_context={"band_studio_lite": True},
                force_refresh=force_refresh,
                model_override=CLEAN_REANALYZE_VISION_MODEL if force_refresh else None,
            )
            response_data = response.data
            vision_cache.save_analysis(
                cache_key=cache_key,
                model_name=cache_model_tag,
                image_sha256_sequence=image_hashes,
                locked_fields={},
                payload=response_data,
                sku_id=sku_id,
            )
        else:
            response_data = cached

        data = enforce_size_measurement_evidence(ensure_korean_catalog_copy(response_data))
        raw_brand = str(data.get("brand") or "").strip()
        brand = "" if is_no_brand(raw_brand) else raw_brand
        raw_category = str(data.get("category") or sku.category or "의류").strip()
        features = str(
            data.get("features") or data.get("design_features") or ""
        ).strip()
        raw_title = str(data.get("title") or "").strip()

        raw_size = str(data.get("size") or "").strip()
        if raw_size in {"", "확인 필요"} and tag_facts.ocr_sizes:
            raw_size = str(tag_facts.ocr_sizes[0]).strip()
        gender_target = resolve_band_gender(
            data.get("gender_target"),
            brand=brand,
            category=raw_category,
            title=raw_title,
            size=raw_size,
            ocr_summary=ocr_summary,
        )
        category = heal_corrupted_category(raw_category, gender_target.value) or raw_category
        gbt_size = normalize_gbt_adult_size(
            raw_size,
            gender_target.value,
            evidence=(ocr_summary, category, raw_title),
        )
        size = normalize_size(
            gbt_size or raw_size,
            evidence=(ocr_summary, raw_title, str(response_data.get("size") or "")),
            current="" if force_refresh else sku.size,
            category=category,
        )
        title = build_band_studio_title(
            raw_title=raw_title,
            size=size,
            brand=brand,
            category=category,
            features=features,
            gender_target=gender_target,
        )

        # 5. Band fixed pricing (NO Bunjang market search / NO description!)
        sku_probe = type(
            "_BandPriceProbe", (), {"category": category, "title": title}
        )()
        band_price, band_rationale = compute_band_fixed_price_krw(sku_probe)

        next_attrs = {
            **sku.attributes,
            "band_only": True,
            "band_lite_analyzed": True,
            "band_fixed_price_krw": band_price,
            "band_price_rationale": band_rationale,
            "band_features": features,
            "ocr_summary": ocr_summary,
        }
        next_state = (
            SkuState.READY
            if sku.state in {SkuState.SOURCED, SkuState.PHOTOGRAPHED}
            else sku.state
        )
        repository.update_sku(
            sku.sku_id,
            expected_lock_version=sku.lock_version,
            title=title,
            brand=brand,
            category=category,
            size=size,
            gender_target=gender_target,
            description="",
            base_list_price_krw=band_price,
            band_list_price_krw=band_price,
            state=next_state,
            attributes=next_attrs,
        )
        updated_ids.append(sku.sku_id)

    return tuple(updated_ids)


__all__ = [
    "BAND_FIXED_GENERAL_KRW",
    "BAND_FIXED_PADDING_COAT_KRW",
    "analyze_band_studio_skus",
    "build_band_studio_title",
    "compute_band_fixed_price_krw",
    "resolve_band_gender",
]
