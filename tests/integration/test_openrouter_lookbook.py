from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from nnos.config.paths import StorageConfig
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, MediaRole, ShotType
from nnos.intelligence.openrouter_lookbook import (
    OpenRouterLookbookClient,
    editorial_prompt,
    normalize_lookbook_jpeg,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.analysis_service import AnalysisServiceMixin


def test_openrouter_image_response_is_extracted_and_normalized(tmp_path: Path) -> None:
    source = tmp_path / "front.jpg"
    Image.new("RGB", (120, 160), "navy").save(source)
    encoded = tmp_path / "provider.png"
    Image.new("RGB", (80, 100), "#96785a").save(encoded)
    image_url = "data:image/png;base64," + base64.b64encode(encoded.read_bytes()).decode()
    calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def mock_request(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((url, headers, payload))
        return {"choices": [{"message": {"images": [{"image_url": {"url": image_url}}]}}]}

    client = OpenRouterLookbookClient("sk-or-test", request_json=mock_request)
    image_bytes = client.generate(
        reference_paths=(source,), model="google/gemini-3.1-flash-image", gender_target="WOMEN"
    )
    assert image_bytes.startswith(b"\x89PNG")
    assert calls[0][1]["Authorization"] == "Bearer sk-or-test"
    request_text = str(calls[0][2])
    assert "Strictly NO text" in request_text
    assert "female adult model" in request_text
    destination = normalize_lookbook_jpeg(image_bytes, tmp_path / "clean.jpg")
    with Image.open(destination) as image:
        assert image.size == (1_200, 1_200)
        assert image.format == "JPEG"
        assert not image.getexif()


def test_editorial_prompt_selects_garment_concepts_and_preserves_constraints() -> None:
    examples = (
        ("다운 패딩", "WINTER_URBAN_EDITORIAL", "modern concrete architecture"),
        ("코트", "GALLERY_ARCHITECTURAL", "minimal gallery lobby"),
        ("후드티", "CAFE_STREET_CANDID", "Golden-hour natural light"),
        ("골프 바람막이", "MODERN_LIFESTYLE_OUTDOOR", "modern resort terrace"),
    )
    for category, concept, location in examples:
        prompt = editorial_prompt(
            gender_target="MEN",
            brand="Test brand",
            category=category,
            garment_season="ALL_SEASON",
        )
        assert concept in prompt
        assert location in prompt
        assert "NEVER flat plain white wall" in prompt
        assert "NEVER stiff front-facing catalog pose" in prompt
        assert "100% fidelity" in prompt
        assert "fabric and texture" in prompt
        assert "embroidered patch" in prompt
        assert "Strictly NO text" in prompt
        assert "NO AI watermark" in prompt


def test_lookbook_promotes_new_studio_vton_without_changing_original(
    ledger_db: object, tmp_path: Path
) -> None:
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="NN-LOOKBOOK-TEST",
        content_uid="lookbook-test-content",
        title="테스트 의류",
        brand="Editorial brand",
        category="코트",
        base_list_price_krw=150_000,
        gender_target=GenderTarget.MEN,
    )
    sku = repository.update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        attributes={"garment_season": "WINTER"},
    )
    ListingRepository(ledger_db).create_listing(  # type: ignore[arg-type]
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="lookbook-test-pid",
        listed_price_krw=150_000,
        listing_status=ListingStatus.ACTIVE,
    )
    front_path = tmp_path / "front.jpg"
    Image.new("RGB", (120, 160), "#303840").save(front_path)
    front_digest = hashlib.sha256(front_path.read_bytes()).hexdigest()
    front = repository.add_media(
        sku_id=sku.sku_id,
        original_path=str(front_path),
        original_sha256=front_digest,
        shot_type=ShotType.FRONT,
        is_primary=True,
    )

    class FakeLookbookClient:
        references: tuple[Path, ...] = ()
        generate_arguments: dict[str, object] = {}

        def generate(self, **kwargs: object) -> bytes:
            self.references = tuple(Path(item) for item in kwargs["reference_paths"])  # type: ignore[arg-type]
            self.generate_arguments = {
                key: kwargs[key] for key in ("brand", "category", "garment_season")
            }
            image_path = tmp_path / "generated.png"
            Image.new("RGB", (70, 100), "#8c6a52").save(image_path)
            return image_path.read_bytes()

    client = FakeLookbookClient()
    storage = StorageConfig.load(app_root=tmp_path / "app")
    runtime_like = SimpleNamespace(db=ledger_db, storage=storage, lookbook_client=client)
    generated = AnalysisServiceMixin.render_openrouter_lookbook(
        runtime_like, sku.sku_id, "google/gemini-3.1-flash-image"
    )
    media = repository.list_media(sku.sku_id)
    refreshed_front = next(item for item in media if item.media_id == front.media_id)
    lookbook = [item for item in media if item.media_role == MediaRole.STUDIO_VTON]
    assert len(lookbook) == 1
    assert lookbook[0].original_path == generated[0]
    assert lookbook[0].sort_order == 0
    assert lookbook[0].is_primary is True
    assert refreshed_front.is_primary is False
    assert refreshed_front.sort_order >= 1
    assert Path(generated[0]).parent == storage.media_vault_dir
    assert client.references == (front_path,)
    assert client.generate_arguments == {
        "brand": "Editorial brand",
        "category": "코트",
        "garment_season": "WINTER",
    }
    assert refreshed_front.original_path == str(front_path)
    updated_sku = repository.get_sku(sku.sku_id)
    assert updated_sku is not None
    assert updated_sku.attributes["bunjang_sync_dirty"] is True
    assert "images" in updated_sku.attributes["bunjang_dirty_fields"]
    refreshed_digest = hashlib.sha256(
        Path(refreshed_front.original_path).read_bytes()
    ).hexdigest()
    assert refreshed_digest == front_digest


def test_lookbook_falls_back_to_primary_original_without_front_shot(
    ledger_db: object, tmp_path: Path
) -> None:
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="NN-LOOKBOOK-FALLBACK",
        content_uid="lookbook-fallback-content",
        title="정면 미분류 의류",
        base_list_price_krw=150_000,
        gender_target=GenderTarget.MEN,
    )
    first_path = tmp_path / "back.jpg"
    primary_path = tmp_path / "detail-primary.jpg"
    Image.new("RGB", (120, 160), "#303840").save(first_path)
    Image.new("RGB", (120, 160), "#59636d").save(primary_path)
    for path, shot_type, is_primary in (
        (first_path, ShotType.BACK, False),
        (primary_path, ShotType.DETAIL, True),
    ):
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(path),
            original_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            shot_type=shot_type,
            is_primary=is_primary,
        )

    class FakeLookbookClient:
        references: tuple[Path, ...] = ()

        def generate(self, **kwargs: object) -> bytes:
            self.references = tuple(
                Path(item) for item in kwargs["reference_paths"]  # type: ignore[arg-type]
            )
            output = tmp_path / "generated-fallback.png"
            Image.new("RGB", (70, 100), "#8c6a52").save(output)
            return output.read_bytes()

    client = FakeLookbookClient()
    storage = StorageConfig.load(app_root=tmp_path / "fallback-app")
    runtime_like = SimpleNamespace(db=ledger_db, storage=storage, lookbook_client=client)

    generated = AnalysisServiceMixin.render_openrouter_lookbook(
        runtime_like, sku.sku_id, "google/gemini-3.1-flash-image"
    )

    assert generated
    assert client.references == (primary_path,)


def test_lookbook_falls_back_to_first_original_when_no_primary_or_front(
    ledger_db: object, tmp_path: Path
) -> None:
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="NN-LOOKBOOK-FIRST-FALLBACK",
        content_uid="lookbook-first-fallback-content",
        title="미분류 의류",
        base_list_price_krw=150_000,
        gender_target=GenderTarget.MEN,
    )
    original_path = tmp_path / "unclassified.jpg"
    Image.new("RGB", (120, 160), "#59636d").save(original_path)
    repository.add_media(
        sku_id=sku.sku_id,
        original_path=str(original_path),
        original_sha256=hashlib.sha256(original_path.read_bytes()).hexdigest(),
        shot_type=ShotType.BACK,
        is_primary=False,
    )

    class FakeLookbookClient:
        references: tuple[Path, ...] = ()

        def generate(self, **kwargs: object) -> bytes:
            self.references = tuple(
                Path(item) for item in kwargs["reference_paths"]  # type: ignore[arg-type]
            )
            output = tmp_path / "generated-first-fallback.png"
            Image.new("RGB", (70, 100), "#8c6a52").save(output)
            return output.read_bytes()

    client = FakeLookbookClient()
    runtime_like = SimpleNamespace(
        db=ledger_db,
        storage=StorageConfig.load(app_root=tmp_path / "first-fallback-app"),
        lookbook_client=client,
    )
    generated = AnalysisServiceMixin.render_openrouter_lookbook(
        runtime_like, sku.sku_id, "google/gemini-3.1-flash-image"
    )

    assert generated
    assert client.references == (original_path,)
