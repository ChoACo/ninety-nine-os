from __future__ import annotations

from pathlib import Path

from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.vision_cache_repo import VisionCacheRepository


def test_vision_cache_key_uses_model_image_sequence_and_locked_values(
    tmp_path: Path,
) -> None:
    make_key = VisionCacheRepository.make_cache_key
    images = ("a" * 64, "b" * 64)
    baseline = make_key("model-a", images, {"brand": "DAKS"})

    assert baseline == make_key("model-a", images, {"brand": "DAKS"})
    assert baseline != make_key("model-b", images, {"brand": "DAKS"})
    assert baseline != make_key("model-a", tuple(reversed(images)), {"brand": "DAKS"})
    assert baseline != make_key("model-a", images, {"brand": "HAZZYS"})


def test_vision_analysis_cache_round_trips_payload(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "vision-cache.sqlite3")
    try:
        repo = VisionCacheRepository(db)
        key = repo.make_cache_key("writing-model", ("a" * 64,), ())
        payload = {"brand": "DAKS", "gender_target": "KIDS"}

        assert repo.get_analysis(key) is None
        repo.save_analysis(
            cache_key=key,
            model_name="writing-model",
            image_sha256_sequence=("a" * 64,),
            locked_fields=(),
            payload=payload,
        )

        assert repo.get_analysis(key) == payload
    finally:
        db.close()


def test_user_brand_correction_learns_original_brand_alias(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "brand-alias.sqlite3")
    try:
        repo = VisionCacheRepository(db)
        repo.learn_brand_alias("DAKS", "닥스 / DAKS")

        assert repo.match_learned_brand("DAKS") == "닥스 / DAKS"
        assert repo.match_learned_brand("택 OCR: DAKS 로고") == "닥스 / DAKS"
    finally:
        db.close()
