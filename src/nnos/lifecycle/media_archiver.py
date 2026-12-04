"""30-day cold archival for terminal SKU media."""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from PIL import Image

from nnos.domain.entities import KST, generate_id, kst_now
from nnos.domain.enums import MediaRole, SkuState
from nnos.gpu.shot_and_rag import EmbeddingRepository, encode_f16_vector
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.media.working_master import managed_roots_for_db, safe_delete_managed_files

logger = logging.getLogger(__name__)


class EmbeddingGenerator(Protocol):
    """Small injectable contract used to backfill missing visual embeddings."""

    @property
    def model_id(self) -> str: ...

    def embed_image(self, image_path: str | Path) -> bytes | Sequence[float]: ...


@dataclass(frozen=True, slots=True)
class ArchiveReport:
    """Summary of a single cold-archive pass."""

    examined: int = 0
    archived_sku_ids: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    errors: tuple[tuple[str, str], ...] = ()

    @property
    def archived_count(self) -> int:
        return len(self.archived_sku_ids)


def _normalize_kst(value: datetime) -> datetime:
    return value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return _normalize_kst(parsed)


def _thumbnail_webp(path: Path) -> bytes:
    with Image.open(path) as opened:
        image = opened.convert("RGB")
        image.thumbnail((256, 256), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (256, 256), (255, 255, 255))
        canvas.paste(image, ((256 - image.width) // 2, (256 - image.height) // 2))
        buffer = io.BytesIO()
        canvas.save(buffer, format="WEBP", quality=82, method=4)
    return buffer.getvalue()


def _valid_micro_thumbnail(blob: bytes | None) -> bool:
    if not blob:
        return False
    try:
        with Image.open(io.BytesIO(blob)) as image:
            return image.format == "WEBP" and image.size == (256, 256)
    except (OSError, ValueError):
        return False


class StorageLifecycleManager:
    """Safely archive terminal SKU photos while preserving Visual RAG assets."""

    def __init__(
        self,
        db: LedgerDatabase,
        cold_archive_root: str | Path,
        *,
        embedding_repository: EmbeddingRepository | None = None,
        embedder: EmbeddingGenerator | None = None,
        sku_repository: SkuRepository | None = None,
    ) -> None:
        self._db = db
        self._archive_root = Path(cold_archive_root)
        self._embeddings = embedding_repository or EmbeddingRepository(db)
        self._skus = sku_repository or SkuRepository(db)
        self._embedder = embedder

    def archive_terminal_skus(
        self,
        *,
        now_kst: datetime | None = None,
        archive_after_days: int = 30,
        batch_limit: int = 50,
    ) -> ArchiveReport:
        """Archive eligible SOLD/LIQUIDATED media after durable RAG assets exist."""
        if archive_after_days < 0:
            raise ValueError("archive_after_days must be >= 0")
        if batch_limit <= 0:
            raise ValueError("batch_limit must be > 0")

        now = _normalize_kst(now_kst or kst_now())
        cutoff = now - timedelta(days=archive_after_days)
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT s.sku_id, s.sku_code, s.state, s.sold_at, s.liquidated_at
                FROM skus AS s
                JOIN sku_media AS m ON m.sku_id = s.sku_id
                WHERE s.state IN ('SOLD', 'LIQUIDATED')
                  AND m.storage_tier = 'HOT_SSD'
                ORDER BY s.sku_id ASC;
                """
            ).fetchall()

        eligible: list[tuple[str, str, SkuState]] = []
        skipped: list[tuple[str, str]] = []
        for row in rows:
            sku_id = str(row["sku_id"])
            sku_code = str(row["sku_code"])
            state = SkuState(str(row["state"]))
            terminal_at = row["sold_at"] if state == SkuState.SOLD else row["liquidated_at"]
            if terminal_at is None:
                skipped.append((sku_code, "종단 시각이 없습니다."))
                continue
            try:
                if _parse_datetime(str(terminal_at)) > cutoff:
                    continue
            except ValueError as exc:
                skipped.append((sku_code, f"종단 시각 파싱 실패: {exc}"))
                continue
            eligible.append((sku_id, sku_code, state))

        selected = eligible[:batch_limit]
        archived: list[str] = []
        errors: list[tuple[str, str]] = []
        for sku_id, sku_code, state in selected:
            try:
                media = self._skus.list_media(sku_id)
                originals = [
                    item
                    for item in media
                    if item.storage_tier.value == "HOT_SSD"
                    and item.media_role == MediaRole.ORIGINAL
                ]
                if not originals:
                    skipped.append((sku_code, "압축할 핫 원본 사진이 없습니다."))
                    continue

                front_media = next(
                    (item for item in originals if item.shot_type.value == "FRONT"),
                    next((item for item in originals if item.is_primary), originals[0]),
                )
                front_path = Path(front_media.original_path)
                embedding = self._embeddings.get_embedding(sku_id)
                front_blob = (
                    embedding.front_embedding_f16 if embedding is not None else None
                )
                thumb_blob = (
                    embedding.micro_thumb_webp if embedding is not None else None
                )
                if not front_blob:
                    if self._embedder is None:
                        skipped.append(
                            (sku_code, "임베더가 없어 Visual RAG 임베딩을 생성할 수 없습니다.")
                        )
                        continue
                    if not front_path.is_file():
                        skipped.append((sku_code, "임베딩 생성에 필요한 정면 원본이 없습니다."))
                        continue
                    generated = self._embedder.embed_image(front_path)
                    front_blob = (
                        bytes(generated)
                        if isinstance(generated, bytes)
                        else encode_f16_vector(generated)
                    )
                if not _valid_micro_thumbnail(thumb_blob):
                    if not front_path.is_file():
                        skipped.append((sku_code, "썸네일 생성에 필요한 정면 원본이 없습니다."))
                        continue
                    thumb_blob = _thumbnail_webp(front_path)

                model_id = (
                    embedding.model_id
                    if embedding is not None and embedding.model_id
                    else self._embedder.model_id
                    if self._embedder is not None
                    else "siglip_so400m"
                )
                self._embeddings.save_embedding(
                    sku_id,
                    model_id=model_id,
                    front_embedding_f16=front_blob,
                    tag_embedding_f16=(
                        embedding.tag_embedding_f16 if embedding is not None else None
                    ),
                    micro_thumb_webp=thumb_blob,
                )
                # Re-read to fail closed if storage rejected or failed to persist either asset.
                durable = self._embeddings.get_embedding(sku_id)
                if (
                    durable is None
                    or not durable.front_embedding_f16
                    or not _valid_micro_thumbnail(durable.micro_thumb_webp)
                ):
                    skipped.append(
                        (sku_code, "임베딩 또는 WebP 썸네일 영구 저장을 확인하지 못했습니다.")
                    )
                    continue

                month_dir = self._archive_root / now.strftime("%Y-%m")
                month_dir.mkdir(parents=True, exist_ok=True)
                safe_code = re.sub(r"[^A-Za-z0-9._-]", "_", sku_code)
                archive_path = month_dir / f"{safe_code}.zip"
                temp_path = archive_path.with_suffix(".zip.tmp")
                names: set[str] = set()
                with zipfile.ZipFile(
                    temp_path, mode="w", compression=zipfile.ZIP_DEFLATED
                ) as archive:
                    for item in originals:
                        source = Path(item.original_path)
                        if not source.is_file():
                            raise FileNotFoundError(f"원본 파일이 없습니다: {source}")
                        basename = re.sub(r"[^A-Za-z0-9._-]", "_", source.name)
                        member = f"{item.media_id}_{basename}"
                        if member in names:
                            raise ValueError(f"ZIP 내 파일명이 중복됩니다: {member}")
                        names.add(member)
                        archive.write(source, arcname=member)
                with zipfile.ZipFile(temp_path, mode="r") as archive:
                    corrupt_member = archive.testzip()
                    if corrupt_member is not None:
                        raise zipfile.BadZipFile(f"ZIP 무결성 검사 실패: {corrupt_member}")
                temp_path.replace(archive_path)

                archived_at = now.isoformat(timespec="milliseconds")
                correlation_id = generate_id("archive")
                with self._db.write_transaction() as conn:
                    cursor = conn.execute(
                        """
                        UPDATE sku_media
                        SET storage_tier = 'COLD_ARCHIVED',
                            archive_pack_path = ?,
                            archived_at = ?,
                            studio_path = NULL,
                            studio_sha256 = NULL
                        WHERE sku_id = ? AND storage_tier = 'HOT_SSD';
                        """,
                        (str(archive_path), archived_at, sku_id),
                    )
                    if cursor.rowcount == 0:
                        raise RuntimeError("아카이브 대상 sku_media가 변경되었습니다.")
                    conn.execute(
                        """
                        INSERT INTO sku_events (
                            event_id, sku_id, from_state, to_state, event_type,
                            actor, correlation_id, payload_json, created_at
                        ) VALUES (?, ?, ?, ?, 'MEDIA_ARCHIVED',
                                  'storage_lifecycle_manager', ?, ?, ?);
                        """,
                        (
                            generate_id("evt"),
                            sku_id,
                            state.value,
                            state.value,
                            correlation_id,
                            json.dumps(
                                {
                                    "archive_pack_path": str(archive_path),
                                    "archived_at": archived_at,
                                    "archive_after_days": archive_after_days,
                                    "embedding_model_id": durable.model_id,
                                    "thumbnail_format": "WEBP",
                                    "thumbnail_max_edge_px": 256,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            archived_at,
                        ),
                    )

                # The verified ZIP and ledger event are durable before hot-file cleanup.
                archived.append(sku_id)
                derived_paths = {
                    Path(item.studio_path)
                    for item in media
                    if item.studio_path is not None
                }
                derived_paths.update(
                    Path(item.original_path)
                    for item in media
                    if item.media_role != MediaRole.ORIGINAL
                )
                cleanup_paths = {
                    *(Path(item.original_path) for item in originals),
                    *derived_paths,
                }
                # Never unlink a legacy/external source path. The same guarded
                # roots used by explicit inventory deletion apply to archiving.
                remaining = safe_delete_managed_files(
                    cleanup_paths,
                    managed_roots_for_db(self._db),
                    db=self._db,
                    allow_referenced_by_skus=(sku_id,),
                )
                if remaining < len(cleanup_paths):
                    logger.warning(
                        "Some media for %s was retained because it is outside managed roots "
                        "or remains referenced by another SKU",
                        sku_code,
                    )
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
                errors.append((sku_code, f"{type(exc).__name__}: {exc}"))

        return ArchiveReport(
            examined=len(selected),
            archived_sku_ids=tuple(archived),
            skipped=tuple(skipped),
            errors=tuple(errors),
        )


__all__ = ["ArchiveReport", "EmbeddingGenerator", "StorageLifecycleManager"]
