from __future__ import annotations

import io
import zipfile
from datetime import timedelta
from pathlib import Path

from PIL import Image

from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode, MediaRole, ShotType, SkuState
from nnos.gpu.shot_and_rag import EmbeddingRepository, encode_f16_vector
from nnos.ledger import LedgerDatabase, SkuRepository
from nnos.lifecycle import StorageLifecycleManager


class FakeEmbedder:
    @property
    def model_id(self) -> str:
        return "test-embedder"

    def embed_image(self, image_path: str | Path) -> bytes:
        assert Path(image_path).is_file()
        return encode_f16_vector((1.0, 0.0, 0.0, 0.0))


def _jpeg(path: Path, color: tuple[int, int, int]) -> None:
    Image.new("RGB", (420, 300), color).save(path, format="JPEG")


def _terminal_sku(
    repo: SkuRepository,
    *,
    sku_code: str,
    state: SkuState,
    terminal_at: str,
) -> str:
    sku = repo.create_sku(
        sku_code=sku_code,
        content_uid=f"uid-{sku_code}",
        state=state,
        final_sold_price=18_000 if state == SkuState.SOLD else None,
        sold_channel=ChannelCode.BAND if state == SkuState.SOLD else None,
    )
    updated = repo.update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        **({"sold_at": terminal_at} if state == SkuState.SOLD else {"liquidated_at": terminal_at}),
    )
    assert updated.state == state
    return sku.sku_id


def test_archive_only_after_30_days_and_retain_rag_embedding_and_thumbnail(
    tmp_path: Path,
) -> None:
    hot = tmp_path / "hot"
    archive_root = tmp_path / "cold"
    hot.mkdir()
    now = kst_now()
    with LedgerDatabase(tmp_path / "archive.sqlite3") as db:
        skus = SkuRepository(db)
        embeddings = EmbeddingRepository(db)
        target_ids: dict[str, str] = {}
        terminal_specs = (
            ("NN-ARCHIVE-29D", SkuState.SOLD, now - timedelta(days=29)),
            ("NN-ARCHIVE-30D-SOLD", SkuState.SOLD, now - timedelta(days=30)),
            ("NN-ARCHIVE-30D-LIQ", SkuState.LIQUIDATED, now - timedelta(days=30)),
        )
        source_paths: dict[str, Path] = {}
        for sku_code, state, ended_at in terminal_specs:
            sku_id = _terminal_sku(
                skus,
                sku_code=sku_code,
                state=state,
                terminal_at=ended_at.isoformat(timespec="milliseconds"),
            )
            photo_path = hot / f"{sku_code}.jpg"
            _jpeg(photo_path, (80, 120, 170))
            skus.add_media(
                sku_id=sku_id,
                original_path=str(photo_path),
                original_sha256="a" * 64,
                shot_type=ShotType.FRONT,
                media_role=MediaRole.ORIGINAL,
                is_primary=True,
            )
            source_paths[sku_code] = photo_path
            target_ids[sku_code] = sku_id

        report = StorageLifecycleManager(
            db,
            archive_root,
            embedding_repository=embeddings,
            embedder=FakeEmbedder(),
        ).archive_terminal_skus(now_kst=now)

        assert report.archived_count == 2
        assert set(report.archived_sku_ids) == {
            target_ids["NN-ARCHIVE-30D-SOLD"],
            target_ids["NN-ARCHIVE-30D-LIQ"],
        }
        media_29d = skus.list_media(target_ids["NN-ARCHIVE-29D"])[0]
        assert media_29d.storage_tier.value == "HOT_SSD"
        assert source_paths["NN-ARCHIVE-29D"].is_file()

        sold_id = target_ids["NN-ARCHIVE-30D-SOLD"]
        liquidated_id = target_ids["NN-ARCHIVE-30D-LIQ"]
        for sku_id in (sold_id, liquidated_id):
            media = skus.list_media(sku_id)[0]
            assert media.storage_tier.value == "COLD_ARCHIVED"
            assert media.archive_pack_path is not None
            # Legacy hot-media locations are not a managed deletion root. Archive
            # may read them, but must never unlink outside the vault/studio roots.
            assert source_paths[skus.get_sku(sku_id).sku_code].is_file()  # type: ignore[union-attr]
            with zipfile.ZipFile(media.archive_pack_path) as zipped:
                assert zipped.testzip() is None
                assert len(zipped.namelist()) == 1

        stored = embeddings.get_embedding(sold_id)
        assert stored is not None
        assert stored.front_embedding_f16 == encode_f16_vector((1.0, 0.0, 0.0, 0.0))
        assert stored.micro_thumb_webp is not None
        with Image.open(io.BytesIO(stored.micro_thumb_webp)) as thumb:
            assert thumb.format == "WEBP"
            assert thumb.size == (256, 256)

        matches = embeddings.search_similar_sold(
            encode_f16_vector((1.0, 0.0, 0.0, 0.0)),
            min_similarity=0.99,
        )
        assert [match.sku_id for match in matches] == [sold_id]
        assert matches[0].final_sold_price_krw == 18_000

        with db.read_connection() as conn:
            archived_events = conn.execute(
                "SELECT COUNT(*) AS n FROM sku_events WHERE event_type = 'MEDIA_ARCHIVED';"
            ).fetchone()
        assert archived_events is not None
        assert int(archived_events["n"]) == 2
