"""Self-contained, bounded-size working masters and guarded media cleanup."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageOps

if TYPE_CHECKING:
    from nnos.config.paths import StorageConfig
    from nnos.ledger.connection import LedgerDatabase

logger = logging.getLogger(__name__)


def _content_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return False
    return True


def ingest_to_media_vault(
    source_path: Path,
    vault_dir: Path,
    *,
    max_edge: int = 1200,
    quality: int = 88,
) -> Path:
    """Copy or normalize one image into a deterministic, OS-owned vault file."""
    source = Path(source_path).expanduser()
    vault = Path(vault_dir).expanduser().resolve(strict=False)
    if max_edge < 1:
        raise ValueError("max_edge must be >= 1")
    if not 1 <= quality <= 95:
        raise ValueError("quality must be between 1 and 95")
    if _is_within(source, vault):
        return source.resolve(strict=False)
    if not source.is_file():
        raise FileNotFoundError(source)

    digest = _content_sha256(source)
    destination = vault / f"{digest[:16]}_{max_edge}.jpg"
    if destination.is_file():
        return destination

    vault.mkdir(parents=True, exist_ok=True)
    # A unique temporary file avoids partially-written outputs and races when
    # several identical photos are ingested concurrently.
    fd, temp_name = tempfile.mkstemp(prefix=f".{digest[:16]}_", suffix=".tmp", dir=vault)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with Image.open(source) as opened:
            orientation = opened.getexif().get(274)
            needs_transform = orientation not in (None, 1)
            is_small_jpeg = (
                opened.format == "JPEG"
                and max(opened.size) <= max_edge
                and not needs_transform
            )
            if is_small_jpeg:
                shutil.copy2(source, temp_path)
            else:
                oriented = ImageOps.exif_transpose(opened)
                normalized = oriented.convert("RGB")
                normalized.thumbnail(
                    (max_edge, max_edge), Image.Resampling.LANCZOS
                )
                normalized.save(
                    temp_path,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                )

        try:
            # Another worker may have completed the same content while we were
            # decoding it. Reuse the first durable result in that case.
            if destination.exists():
                return destination
            os.replace(temp_path, destination)
        except FileExistsError:
            return destination
        return destination
    finally:
        temp_path.unlink(missing_ok=True)


def ingest_paths_to_vault_parallel(
    paths: Sequence[Path], vault_dir: Path
) -> dict[Path, Path]:
    """Ingest a batch using at most eight image workers."""
    unique_paths = tuple(dict.fromkeys(Path(path) for path in paths))
    if not unique_paths:
        return {}
    max_workers = min(8, os.cpu_count() or 4)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        results = executor.map(
            lambda path: ingest_to_media_vault(path, vault_dir), unique_paths
        )
        return dict(zip(unique_paths, results, strict=True))


def managed_media_roots(storage: StorageConfig) -> tuple[Path, ...]:
    """Return only the vault and known studio-render output directories."""
    roots: list[Path] = [(storage.app_root / "media_vault").resolve(strict=False)]
    hot_root = storage.hot_media_root
    if hot_root.is_dir():
        roots.extend(
            child.resolve(strict=False)
            for child in hot_root.glob("*/studio")
            if child.is_dir()
        )
    return tuple(dict.fromkeys(roots))


def managed_roots_for_db(db: LedgerDatabase) -> tuple[Path, ...]:
    """Resolve configured managed roots, with a conventional DB-layout fallback."""
    configured = getattr(db, "managed_media_roots", None)
    if configured:
        roots = [Path(root) for root in configured]
        hot_root = getattr(db, "managed_hot_media_root", None)
        if hot_root is not None and Path(hot_root).is_dir():
            roots.extend(
                path for path in Path(hot_root).glob("*/studio") if path.is_dir()
            )
        return tuple(dict.fromkeys(roots))
    db_parent = Path(db.db_path).parent
    app_root = db_parent.parent if db_parent.name.casefold() == "ledger" else db_parent
    vault = app_root / "media_vault"
    hot_root = app_root / "hot_media"
    studio_roots = tuple(hot_root.glob("*/studio")) if hot_root.is_dir() else ()
    return (vault, *studio_roots)


def _database_media_references(db: LedgerDatabase) -> dict[str, set[str]]:
    references: dict[str, set[str]] = {}
    with db.read_connection() as conn:
        rows = conn.execute(
            "SELECT sku_id, original_path, studio_path FROM sku_media;"
        ).fetchall()
    for row in rows:
        sku_id = str(row["sku_id"])
        for field in ("original_path", "studio_path"):
            raw = row[field]
            if raw:
                canonical = str(Path(str(raw)).expanduser().resolve(strict=False))
                references.setdefault(canonical, set()).add(sku_id)
    return references


def safe_delete_managed_files(
    paths: Iterable[Path],
    managed_roots: Sequence[Path],
    *,
    db: LedgerDatabase,
    allow_referenced_by_skus: Iterable[str] = (),
) -> int:
    """Unlink only resolved managed-root descendants not referenced by another SKU."""
    roots = tuple(Path(root).expanduser().resolve(strict=False) for root in managed_roots)
    references = _database_media_references(db)
    allowed_skus = set(allow_referenced_by_skus)
    removed = 0
    seen: set[Path] = set()
    for raw_path in paths:
        try:
            path = Path(raw_path).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if path in seen:
            continue
        seen.add(path)
        if not any(_is_within(path, root) and path != root for root in roots):
            continue
        if references.get(str(path), set()) - allowed_skus:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Managed media cleanup failed for %s", path, exc_info=True)
        else:
            removed += 1
    return removed


class MediaVaultMaintenance:
    """DB-aware SOLD retention and orphan cleanup for OS-managed media."""

    def __init__(self, db: LedgerDatabase, storage: StorageConfig) -> None:
        self.db = db
        self.storage = storage

    @property
    def roots(self) -> tuple[Path, ...]:
        return managed_media_roots(self.storage)

    def cleanup_sold_media_vault(
        self,
        retention_days: int = 7,
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Remove managed photos for SOLD SKUs older than the retention window."""
        if retention_days < 0:
            raise ValueError("retention_days must be >= 0")
        reference_time = now or datetime.now(UTC)
        if reference_time.tzinfo is None:
            reference_time = reference_time.replace(tzinfo=UTC)
        cutoff = reference_time - timedelta(days=retention_days)
        roots = self.roots
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT s.sku_id, COALESCE(s.sold_at, s.updated_at) AS sold_anchor,
                       m.media_id, m.original_path, m.studio_path
                FROM skus AS s
                JOIN sku_media AS m ON m.sku_id = s.sku_id
                WHERE s.state = 'SOLD'
                ORDER BY s.sku_id, m.media_id;
                """
            ).fetchall()

        by_sku: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            by_sku.setdefault(str(row["sku_id"]), []).append(row)
        eligible: dict[str, list[sqlite3.Row]] = {}
        for sku_id, sku_rows in by_sku.items():
            anchor = str(sku_rows[0]["sold_anchor"] or "")
            try:
                sold_at = datetime.fromisoformat(anchor)
            except ValueError:
                continue
            if sold_at.tzinfo is None:
                sold_at = sold_at.replace(tzinfo=UTC)
            if sold_at.astimezone(UTC) <= cutoff.astimezone(UTC):
                eligible[sku_id] = sku_rows

        paths_to_delete: list[Path] = []
        rows_to_delete: list[str] = []
        studio_paths_to_clear: list[str] = []
        for sku_rows in eligible.values():
            for row in sku_rows:
                original = Path(str(row["original_path"])) if row["original_path"] else None
                studio = Path(str(row["studio_path"])) if row["studio_path"] else None
                original_managed = original is not None and any(
                    _is_within(original, root) and original.resolve(strict=False) != root
                    for root in roots
                )
                studio_managed = studio is not None and any(
                    _is_within(studio, root) and studio.resolve(strict=False) != root
                    for root in roots
                )
                if original_managed:
                    rows_to_delete.append(str(row["media_id"]))
                    paths_to_delete.append(original)  # type: ignore[arg-type]
                    if studio_managed and studio is not None:
                        paths_to_delete.append(studio)
                elif studio_managed and studio is not None:
                    studio_paths_to_clear.append(str(row["media_id"]))
                    paths_to_delete.append(studio)

        with self.db.write_transaction() as conn:
            conn.executemany(
                "DELETE FROM sku_media WHERE media_id = ?;",
                ((media_id,) for media_id in rows_to_delete),
            )
            conn.executemany(
                "UPDATE sku_media SET studio_path = NULL, studio_sha256 = NULL "
                "WHERE media_id = ?;",
                ((media_id,) for media_id in studio_paths_to_clear),
            )
            removed_files = [0]
            self.db.after_commit(
                lambda: removed_files.__setitem__(
                    0,
                    safe_delete_managed_files(paths_to_delete, roots, db=self.db),
                )
            )
        return {
            "skus": len(eligible),
            "media_rows": len(rows_to_delete),
            "files": removed_files[0],
        }

    def cleanup_orphan_vault_files(self) -> int:
        """Remove vault files that no sku_media row references."""
        vault = (self.storage.app_root / "media_vault").resolve(strict=False)
        if not vault.is_dir():
            return 0
        files = tuple(path for path in vault.rglob("*") if path.is_file())
        return safe_delete_managed_files(files, (vault,), db=self.db)


__all__ = [
    "MediaVaultMaintenance",
    "ingest_paths_to_vault_parallel",
    "ingest_to_media_vault",
    "managed_media_roots",
    "managed_roots_for_db",
    "safe_delete_managed_files",
]
