"""Idempotent garment intake orchestration (local-first, budget governed)."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from nnos.channels.band.planner import next_band_schedule
from nnos.config.paths import StorageConfig
from nnos.domain.catalog_copy import (
    build_bunjang_hashtags,
    format_ninety_nine_description,
    protect_vintage_price,
)
from nnos.domain.categories import (
    BUNJANG_LEAVES_BY_ID,
    is_size_exempt_category,
    resolve_category_id,
)
from nnos.domain.entities import PRIORITY_PUBLISH
from nnos.domain.enums import (
    BudgetBucket,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobType,
    ShotType,
    SkuState,
)
from nnos.domain.media_order import (
    effective_media,
    shot_type_priority,
    sort_media_standard,
    standard_media_sort_orders,
)
from nnos.domain.normalization import (
    canonical_brand,
    normalize_product_title,
    normalize_size,
    preserve_printed_size,
    remove_title_color_words,
)
from nnos.domain.uid import compute_item_uid
from nnos.gpu._studio_types import StudioAssetBundle, StudioPipelineSpec
from nnos.gpu.shot_and_rag import EmbeddingRepository
from nnos.gpu.vram_orchestrator import GpuError
from nnos.gpu.worker import LocalPerceptionResult
from nnos.intelligence.openrouter_client import (
    INTAKE_CATALOG_PROMPT,
    ImagePayload,
    OpenRouterClient,
)
from nnos.intelligence.pricing_engine_v2 import resolve_rarity_class
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.media.working_master import ingest_paths_to_vault_parallel

logger = logging.getLogger(__name__)


def _catalog_title(
    ai_data: Mapping[str, Any], *, brand: str, category: str, size: str, color: str
) -> tuple[str, str]:
    candidate = str(ai_data.get("seo_title") or ai_data.get("title") or "").strip()
    candidate = re.sub(r"^\s*\[[^\]]*\]\s*", "", candidate)
    brand_parts = [part.strip() for part in brand.split("/") if part.strip()]
    for brand_part in brand_parts:
        candidate = re.sub(re.escape(brand_part), "", candidate, flags=re.IGNORECASE).strip()
    display_brand = brand_parts[0] if brand_parts else ""
    if display_brand and display_brand.casefold() not in {"노브랜드", "nobrand", "unbranded"}:
        candidate = re.sub(r"(?i)\b(?:노브랜드|nobrand|unbranded)\b", "", candidate).strip()
        candidate = re.sub(r"\s+", " ", candidate).strip()
    combined = " ".join(part for part in (display_brand, candidate) if part).strip()
    if category and category.casefold() not in combined.casefold():
        combined = " ".join(part for part in (combined, category) if part)
    if not combined:
        combined = "중고 의류"
    size_prefix = (
        f"[{size}] "
        if size
        and size.casefold() not in {"free", "확인 필요", "미확인", "기타"}
        and not is_size_exempt_category(category)
        else ""
    )
    title = normalize_product_title(
        remove_title_color_words((size_prefix + combined)[:80].strip(), brand),
        max_length=40,
    )
    return title, title


class IntakeGPUWorker(Protocol):
    """GPU operations needed by the intake application service."""

    def perceive_product(
        self,
        image_paths: Sequence[str | Path],
        *,
        top_k: int = 3,
        min_similarity: float = 0.80,
        timeout_sec: float | None = None,
    ) -> tuple[LocalPerceptionResult, ...]: ...

    def render_studio_assets(
        self,
        sku_id: str,
        front_back_paths: Sequence[str | Path] | str | Path,
        spec: StudioPipelineSpec,
        *,
        timeout_sec: float | None = None,
    ) -> StudioAssetBundle: ...


@dataclass(frozen=True, slots=True)
class IntakeOptions:
    """Runtime tuning for the local perception stage."""

    perception_top_k: int = 3
    min_visual_similarity: float = 0.80
    sku_code_prefix: str = "NN"

    def __post_init__(self) -> None:
        if self.perception_top_k < 0:
            raise ValueError("perception_top_k must be >= 0")
        if not -1.0 <= self.min_visual_similarity <= 1.0:
            raise ValueError("min_visual_similarity must be within [-1.0, 1.0]")
        if not self.sku_code_prefix.strip():
            raise ValueError("sku_code_prefix must not be empty")


@dataclass(frozen=True, slots=True)
class IntakeResult:
    """Observable outcome of an intake batch."""

    created_sku_ids: tuple[str, ...] = ()
    skipped_duplicate_uids: tuple[str, ...] = ()
    errors: tuple[tuple[str, str], ...] = ()
    paid_ai_calls: int = 0
    local_perception_count: int = 0
    listing_ids: tuple[str, ...] = ()
    outbox_job_ids: tuple[str, ...] = ()

    @property
    def duplicate_count(self) -> int:
        return len(self.skipped_duplicate_uids)


def _make_micro_thumbnail(path: Path) -> bytes:
    with Image.open(path) as opened:
        image = opened.convert("RGB")
        image.thumbnail((256, 256), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (256, 256), (255, 255, 255))
        canvas.paste(image, ((256 - image.width) // 2, (256 - image.height) // 2))
        output = io.BytesIO()
        canvas.save(output, format="WEBP", quality=82, method=4)
    return output.getvalue()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _gender_target(value: object, fallback: GenderTarget) -> GenderTarget:
    try:
        return GenderTarget(str(value))
    except ValueError:
        return fallback


def _nonempty(value: object, fallback: str) -> str:
    rendered = str(value or "").strip()
    return rendered or fallback


class IntakePipeline:
    """Create SKU records and channel publish jobs using a strict cost cascade."""

    def __init__(
        self,
        db: LedgerDatabase,
        storage: StorageConfig,
        gpu_worker: IntakeGPUWorker,
        openrouter_client: OpenRouterClient | None,
        *,
        embedding_repository: EmbeddingRepository | None = None,
        sku_repository: SkuRepository | None = None,
        listing_repository: ListingRepository | None = None,
        outbox_repository: OutboxRepository | None = None,
        unit_of_work: LedgerUnitOfWork | None = None,
        options: IntakeOptions | None = None,
    ) -> None:
        self._db = db
        self._storage = storage
        self._gpu = gpu_worker
        self._openrouter = openrouter_client
        self._embeddings = embedding_repository or EmbeddingRepository(db)
        self._skus = sku_repository or SkuRepository(db)
        self._listings = listing_repository or ListingRepository(db)
        self._outbox = outbox_repository or OutboxRepository(db)
        self._uow = unit_of_work or LedgerUnitOfWork(db)
        self._options = options or IntakeOptions()

    def ingest_garment_groups(
        self,
        photo_groups: list[list[Path]],
        *,
        sourcing_cost_krw: int = 0,
        target_channels: tuple[ChannelCode, ...] = (
            ChannelCode.BUNJANG,
            ChannelCode.FRUITS,
            ChannelCode.BAND,
        ),
        enable_studio: bool = True,
        enable_vton: bool = False,
    ) -> IntakeResult:
        """Ingest one or more products with UID idempotency and local-first AI."""
        if (
            isinstance(sourcing_cost_krw, bool)
            or not isinstance(sourcing_cost_krw, int)
            or sourcing_cost_krw < 0
        ):
            raise ValueError("sourcing_cost_krw must be a non-negative integer KRW")
        if not target_channels:
            raise ValueError("target_channels must contain at least one channel")
        if len(set(target_channels)) != len(target_channels):
            raise ValueError("target_channels must not contain duplicates")

        created: list[str] = []
        duplicates: list[str] = []
        errors: list[tuple[str, str]] = []
        listings: list[str] = []
        outbox_jobs: list[str] = []
        paid_calls = 0
        perception_count = 0
        for group in photo_groups:
            try:
                uid = compute_item_uid(group)
                if self._skus.content_uid_exists(uid):
                    duplicates.append(uid)
                    continue
                result = self._ingest_one(
                    group,
                    content_uid=uid,
                    sourcing_cost_krw=sourcing_cost_krw,
                    target_channels=target_channels,
                    enable_studio=enable_studio,
                    enable_vton=enable_vton,
                )
                if result is None:
                    duplicates.append(uid)
                    continue
                sku_id, listing_ids, job_ids, was_paid, perception_total = result
                created.append(sku_id)
                listings.extend(listing_ids)
                outbox_jobs.extend(job_ids)
                paid_calls += int(was_paid)
                perception_count += perception_total
            except Exception as exc:
                group_label = str(group[0]) if group else "<empty photo group>"
                errors.append((group_label, f"{type(exc).__name__}: {exc}"))

        return IntakeResult(
            created_sku_ids=tuple(created),
            skipped_duplicate_uids=tuple(duplicates),
            errors=tuple(errors),
            paid_ai_calls=paid_calls,
            local_perception_count=perception_count,
            listing_ids=tuple(listings),
            outbox_job_ids=tuple(outbox_jobs),
        )

    def _ingest_one(
        self,
        photos: list[Path],
        *,
        content_uid: str,
        sourcing_cost_krw: int,
        target_channels: tuple[ChannelCode, ...],
        enable_studio: bool,
        enable_vton: bool,
    ) -> tuple[str, tuple[str, ...], tuple[str, ...], bool, int] | None:
        if not photos:
            raise ValueError("사진 묶음은 한 장 이상의 사진이 필요합니다.")
        if any(not photo.is_file() for photo in photos):
            missing = next(photo for photo in photos if not photo.is_file())
            raise FileNotFoundError(f"사진 파일을 찾을 수 없습니다: {missing}")

        sku_code = f"{self._options.sku_code_prefix}-{content_uid.upper()}"
        try:
            sku = self._uow.register_sku(
                sku_code=sku_code,
                content_uid=content_uid,
                sourcing_cost_krw=sourcing_cost_krw,
            )
        except sqlite3.IntegrityError:
            # A concurrent intake may win the UNIQUE(content_uid) insert after our preflight.
            if self._skus.content_uid_exists(content_uid):
                return None
            raise

        product_dir = self._storage.hot_media_root / sku_code
        product_dir.mkdir(parents=True, exist_ok=True)
        vault_paths = ingest_paths_to_vault_parallel(
            photos, self._storage.media_vault_dir
        )
        stored_paths: list[Path] = []
        media_ids: list[str] = []
        for index, source in enumerate(photos):
            destination = vault_paths[source]
            stored_paths.append(destination)
            media = self._skus.add_media(
                sku_id=sku.sku_id,
                original_path=str(destination),
                original_sha256=_sha256_file(destination),
                shot_type=ShotType.ETC,
                media_role=MediaRole.ORIGINAL,
                sort_order=index,
                is_primary=index == 0,
            )
            media_ids.append(media.media_id)

        self._uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="SKU_PHOTOGRAPHED",
            actor="intake_pipeline",
            payload={"photo_count": len(stored_paths), "content_uid": content_uid},
        )

        try:
            perception = self._gpu.perceive_product(
                stored_paths,
                top_k=self._options.perception_top_k,
                min_similarity=self._options.min_visual_similarity,
            )
        except GpuError as exc:
            logger.warning(
                "Local GPU perception unavailable for SKU %s; falling back to "
                "OpenRouter INTAKE analysis: %s",
                sku.sku_id,
                exc,
            )
            perception = ()
        if perception and len(perception) != len(stored_paths):
            raise RuntimeError(
                f"GPU perception returned {len(perception)} results for "
                f"{len(stored_paths)} photos"
            )
        result_by_path = {str(Path(item.image_path)): item for item in perception}
        if perception:
            primary_media_id = next(
                (
                    media_id
                    for path, media_id in zip(stored_paths, media_ids, strict=True)
                    if (result := result_by_path.get(str(path))) is not None
                    and result.shot_type == ShotType.FRONT
                ),
                media_ids[0],
            )
            for index, path in enumerate(stored_paths):
                result = result_by_path.get(str(path))
                if result is None:
                    raise RuntimeError(f"GPU perception omitted input image: {path}")
                self._skus.update_media(
                    media_ids[index],
                    shot_type=result.shot_type,
                    local_ocr_text=result.ocr_text,
                    rotation_degrees=result.rotation_degrees,
                    phash_hex=result.phash_hex,
                    is_primary=media_ids[index] == primary_media_id,
                )
            ordered_originals = sort_media_standard(
                [
                    item
                    for item in self._skus.list_media(sku.sku_id)
                    if item.media_role == MediaRole.ORIGINAL
                ]
            )
            for sort_order, item in enumerate(ordered_originals):
                self._skus.update_media(item.media_id, sort_order=sort_order)

        front_result = (
            next(
                (item for item in perception if item.shot_type == ShotType.FRONT),
                perception[0],
            )
            if perception
            else None
        )
        front_path = (
            Path(front_result.image_path) if front_result is not None else stored_paths[0]
        )
        if front_result is not None:
            if (
                front_result.embedding_f16 is None
                or front_result.embedding_model_id is None
            ):
                raise RuntimeError(
                    "GPU perception did not produce the required front embedding."
                )
            self._embeddings.save_embedding(
                sku.sku_id,
                model_id=front_result.embedding_model_id,
                front_embedding_f16=front_result.embedding_f16,
                micro_thumb_webp=_make_micro_thumbnail(front_path),
            )

        if enable_studio and perception:
            front_and_back: list[Path] = []
            for shot in (ShotType.FRONT, ShotType.BACK):
                match = next((item for item in perception if item.shot_type == shot), None)
                if match is not None:
                    candidate = Path(match.image_path)
                    if candidate not in front_and_back:
                        front_and_back.append(candidate)
            if not front_and_back:
                front_and_back.append(front_path)
            studio_dir = product_dir / "studio"
            studio_dir.mkdir(parents=True, exist_ok=True)
            bundle = self._gpu.render_studio_assets(
                sku.sku_id,
                front_and_back,
                StudioPipelineSpec(
                    output_dir=studio_dir,
                    enable_virtual_tryon=enable_vton,
                ),
            )
            known_media_digests = {
                item.original_sha256
                for item in self._skus.list_media(sku.sku_id)
                if item.media_role == MediaRole.STUDIO_SHADOW
            }
            for index, rendered in enumerate(bundle.studio_results):
                media_digest = rendered.output_sha256 or _sha256_file(
                    rendered.output_image_path
                )
                if media_digest in known_media_digests:
                    continue
                known_media_digests.add(media_digest)
                shot_type = (
                    ShotType.BACK
                    if index < len(front_and_back)
                    and Path(front_and_back[index]) != front_path
                    else ShotType.FRONT
                )
                self._skus.add_media(
                    sku_id=sku.sku_id,
                    original_path=str(rendered.output_image_path),
                    original_sha256=media_digest,
                    shot_type=shot_type,
                    media_role=rendered.media_role,
                    sort_order=shot_type_priority(shot_type),
                    is_primary=(
                        rendered.media_role == MediaRole.STUDIO_SHADOW
                        and shot_type == ShotType.FRONT
                    ),
                )
            vton = bundle.vton_result
            if vton is not None:
                vton_digest = vton.output_sha256 or _sha256_file(vton.output_image_path)
                self._skus.add_media(
                    sku_id=sku.sku_id,
                    original_path=str(vton.output_image_path),
                    original_sha256=vton_digest,
                    shot_type=ShotType.FRONT,
                    media_role=MediaRole.STUDIO_VTON,
                    sort_order=len(stored_paths) + len(bundle.studio_results),
                )
            media_after_studio = self._skus.list_media(sku.sku_id)
            order_by_id = standard_media_sort_orders(media_after_studio)
            for item in media_after_studio:
                order = order_by_id.get(item.media_id)
                if order is not None and item.sort_order != order:
                    self._skus.update_media(item.media_id, sort_order=order)
            visible_after_studio = sort_media_standard(
                effective_media(self._skus.list_media(sku.sku_id))
            )
            primary_id = next(
                (
                    item.media_id
                    for item in visible_after_studio
                    if item.media_role != MediaRole.STUDIO_VTON
                ),
                None,
            )
            for item in self._skus.list_media(sku.sku_id):
                should_be_primary = item.media_id == primary_id
                if item.is_primary != should_be_primary:
                    self._skus.update_media(
                        item.media_id, is_primary=should_be_primary
                    )

        local_facts = front_result.label_facts if front_result is not None else None
        band_only = target_channels == (ChannelCode.BAND,)
        skip_paid = (
            front_result is not None
            and band_only
            and front_result.can_skip_paid_ai_for_band
            and local_facts is not None
            and local_facts.can_skip_paid_ai_for_band
        )
        paid_call = False
        ai_data: Mapping[str, Any] = {}
        if not skip_paid:
            if self._openrouter is None:
                raise RuntimeError(
                    "Paid product analysis is required but OpenRouterClient is absent."
                )
            payloads = []
            for path in stored_paths:
                local = result_by_path.get(str(path))
                payloads.append(
                    ImagePayload.from_file(
                        path,
                        shot_type=local.shot_type.value if local is not None else None,
                    )
                )
            facts = (
                {
                    "brand": front_result.detected_brand_hint,
                    "size": front_result.detected_size_hint,
                    "category": front_result.detected_category_hint,
                    "material": front_result.detected_material_hint,
                    "ocr": [item.ocr_text for item in perception if item.ocr_text],
                    "visual_rag_sold_comparables": [
                        {
                            "brand": match.brand,
                            "category": match.category,
                            "size": match.size,
                            "sold_price_krw": match.final_sold_price_krw,
                            "similarity": match.similarity,
                        }
                        for match in front_result.visual_rag_matches
                    ],
                }
                if front_result is not None
                else {"local_perception": "unavailable"}
            )
            response = self._openrouter.call_role(
                "writing",
                INTAKE_CATALOG_PROMPT
                + "\n로컬 OCR/Visual RAG 근거도 참고해 스키마의 모든 필드를 작성하세요.\n"
                + json.dumps(facts, ensure_ascii=False, sort_keys=True),
                bucket=BudgetBucket.INTAKE,
                images=payloads,
                max_tokens=1_200,
                sku_id=sku.sku_id,
                extra_cache_context={"content_uid": content_uid},
            )
            ai_data = dict(response.data)
            # Escalate only unresolved brand identity to the shell's stronger
            # anchor role (Gemini 2.5 Flash); the normal path stays lite.
            if not str(ai_data.get("brand") or "").strip() and payloads:
                anchor = self._openrouter.call_role(
                    "anchor",
                    "목택의 로고/브랜드 표기를 케어택의 제조사·판매원 표기보다 우선해 식별하세요. "
                    "목택의 작은 사이즈 보조 탭까지 확인하고 모르는 값은 빈 문자열로 두세요. "
                    "브랜드, 사이즈, 세부 한국어 카테고리, 성별, 소재, 상태, 색상을 반환하세요.\n"
                    + json.dumps(facts, ensure_ascii=False, sort_keys=True),
                    bucket=BudgetBucket.INTAKE,
                    images=payloads,
                    max_tokens=700,
                    sku_id=sku.sku_id,
                    extra_cache_context={
                        "content_uid": content_uid,
                        "identity_escalation": True,
                    },
                )
                for field in (
                    "brand",
                    "size",
                    "category",
                    "gender_target",
                    "material",
                    "condition",
                    "condition_notes",
                    "color",
                ):
                    if str(anchor.data.get(field) or "").strip():
                        ai_data[field] = anchor.data[field]
            paid_call = True

        fallback_brand = front_result.detected_brand_hint if front_result else ""
        fallback_category = _nonempty(
            front_result.detected_category_hint if front_result else "", "기타"
        )
        fallback_size = _nonempty(
            front_result.detected_size_hint if front_result else "",
            "Free" if is_size_exempt_category(fallback_category) else "확인 필요",
        )
        brand = canonical_brand(_nonempty(ai_data.get("brand"), fallback_brand))
        category = _nonempty(ai_data.get("category"), fallback_category)
        size = (
            preserve_printed_size(ai_data.get("size"), ai_data.get("size_source"))
            if paid_call
            else normalize_size(
                _nonempty(ai_data.get("size"), fallback_size),
                evidence=[item.ocr_text for item in perception if item.ocr_text],
                category=category,
            )
        )
        gender = _gender_target(
            ai_data.get("gender_target"),
            local_facts.gender_target if local_facts is not None else GenderTarget.MEN,
        )
        color = _nonempty(ai_data.get("color"), "")
        title, seo_title = _catalog_title(
            ai_data, brand=brand, category=category, size=size, color=color
        )
        condition = _nonempty(ai_data.get("condition"), "사용감 적음")
        condition_notes = _nonempty(ai_data.get("condition_notes"), "사진 기준 상태 확인")
        material = _nonempty(ai_data.get("material"), "")
        # Writing-role vision has no physical ruler; ignore any AI measurements.
        measurements: dict[str, Any] = {}
        vintage_tier = _nonempty(ai_data.get("vintage_tier"), "standard")
        vintage_signals = ai_data.get("vintage_signals", [])
        if not isinstance(vintage_signals, Sequence) or isinstance(vintage_signals, str):
            vintage_signals = []
        rarity_class = resolve_rarity_class(
            brand=brand,
            rarity_class=ai_data.get("rarity_class", "STANDARD"),
            vintage_signals=vintage_signals,
        )
        features_value = ai_data.get("features")
        features = features_value if isinstance(features_value, list) else []
        hashtags = build_bunjang_hashtags(
            brand=brand,
            category=category,
            title=title,
            material=material,
            features=features,
            gender_target=gender,
            hashtags=ai_data.get("hashtags", ()),
        )
        description = format_ninety_nine_description(
            brand=brand,
            size=size,
            condition=condition,
            material=material,
            measurements=measurements,
            check=condition_notes,
            item_comment=ai_data.get("item_comment", ""),
            styling_comment=ai_data.get("styling", ""),
            vintage_tier=vintage_tier,
            vintage_signals=vintage_signals,
        )
        raw_price = ai_data.get("ai_suggested_price")
        recommended_price = (
            int(raw_price)
            if isinstance(raw_price, int) and not isinstance(raw_price, bool) and raw_price >= 0
            else None
        )
        unprotected_price = (
            recommended_price if recommended_price is not None else sourcing_cost_krw
        )
        if rarity_class == "CHEAP_NOBRAND":
            price = max(3_000, unprotected_price)
        elif rarity_class == "MANIAC_VINTAGE" or str(
            ai_data.get("market_tier") or ""
        ).upper() == "HIGH_END":
            price = protect_vintage_price(unprotected_price, vintage_tier)
        else:
            minimum = (
                15_000
                if str(ai_data.get("market_tier") or "").upper()
                in {"MAINSTREAM", "HIGH_END"}
                else 10_000
            )
            price = max(minimum, unprotected_price)
        updated = self._skus.get_sku(sku.sku_id)
        if updated is None:
            raise RuntimeError(f"Created SKU disappeared: {sku.sku_id}")
        self._skus.update_sku(
            sku.sku_id,
            expected_lock_version=updated.lock_version,
            title=title,
            seo_title=seo_title,
            brand=brand,
            size=size,
            category=category,
            gender_target=gender,
            color=color,
            material=material,
            condition_grade=condition,
            condition_notes=condition_notes,
            description=description,
            measurements=(
                measurements
            ),
            attributes={
                "local_visual_rag_match_count": (
                    len(front_result.visual_rag_matches) if front_result else 0
                ),
                "intake_ai_skipped": skip_paid,
                "vintage_tier": vintage_tier,
                "vintage_signals": list(vintage_signals),
                "rarity_class": rarity_class,
                "hashtags": hashtags,
                "measurements_source": None,
                "ai_suggested_price_krw": recommended_price if paid_call else None,
                "bunjang_category_id": resolve_category_id(category, gender),
                "bunjang_category_path": (
                    BUNJANG_LEAVES_BY_ID[
                        resolve_category_id(category, gender)
                    ].path
                    if resolve_category_id(category, gender) in BUNJANG_LEAVES_BY_ID
                    else ""
                ),
            },
            base_list_price_krw=price,
            band_list_price_krw=price,
        )
        self._uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="SKU_ANALYZED",
            actor="intake_pipeline",
            payload={
                "paid_ai_skipped": skip_paid,
                "bucket": BudgetBucket.INTAKE.value if paid_call else None,
                "base_list_price_krw": price,
            },
        )

        listing_ids: list[str] = []
        job_ids: list[str] = []
        sku_payload: dict[str, Any] = {
            "sku_id": sku.sku_id,
            "sku_code": sku_code,
            "title": title,
            "description": description,
            "brand": brand,
            "size": size,
            "category": category,
            "price_krw": price,
            "media_paths": [
                item.original_path
                for item in effective_media(
                    [
                        media
                        for media in self._skus.list_media(sku.sku_id)
                        if media.media_role != MediaRole.STUDIO_VTON
                    ]
                )
            ],
        }
        for channel in target_channels:
            channel_payload = {
                **sku_payload,
                "extra_payload": {"dry_run": False},
            }
            if channel == ChannelCode.BAND:
                channel_payload["scheduled_for_kst"] = next_band_schedule()
            listing = self._listings.create_listing(
                sku_id=sku.sku_id,
                channel_code=channel,
                listed_price_krw=price,
                listing_status=ListingStatus.DRAFT,
                channel_payload=channel_payload,
            )
            listing_ids.append(listing.listing_id)
            job, _created = self._outbox.enqueue(
                idempotency_key=f"publish:{sku.sku_id}:{channel.value}:default",
                job_type=OutboxJobType.PUBLISH,
                sku_id=sku.sku_id,
                channel_code=channel,
                priority=PRIORITY_PUBLISH,
                account_id="default",
                listing_id=listing.listing_id,
                payload=channel_payload,
            )
            job_ids.append(job.job_id)

        return (
            sku.sku_id,
            tuple(listing_ids),
            tuple(job_ids),
            paid_call,
            len(perception),
        )


__all__ = ["IntakeGPUWorker", "IntakeOptions", "IntakePipeline", "IntakeResult"]
