"""Unit tests for PR-2.2: float16 embeddings, Visual RAG retrieval, and Tier-A worker."""

from __future__ import annotations

import math
import struct
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from nnos.domain.enums import ChannelCode, GenderTarget, ShotType, SkuState
from nnos.gpu import (
    CpuFallbackBackend,
    EmbeddingRepository,
    GpuModelHandle,
    GPUTier,
    LabelOcrReading,
    LocalGPUWorker,
    PaddleLabelOcrEngine,
    SiglipShotAndRagEngine,
    TransformersSiglipBackend,
    VisionEmbedderBackend,
    VisualRAGMatch,
    VRAMOrchestrator,
    cosine_similarity,
    decode_f16_vector,
    encode_f16_vector,
    l2_normalize,
)
from nnos.ledger import LedgerDatabase, SkuRepository


class FakeVisionBackend:
    """Deterministic ``VisionEmbedderBackend`` that never touches torch/transformers."""

    def __init__(
        self,
        shots: Mapping[str, tuple[ShotType, float]],
        embeddings: Mapping[str, Sequence[float]],
    ) -> None:
        self._shots = dict(shots)
        self._embeddings = dict(embeddings)
        self.loaded = False
        self.load_count = 0
        self.unload_count = 0

    @property
    def model_id(self) -> str:
        return "fake_siglip_so400m"

    def load(self) -> None:
        self.loaded = True
        self.load_count += 1

    def unload(self) -> None:
        self.loaded = False
        self.unload_count += 1

    def classify_shot(self, image_path: str | Path) -> tuple[ShotType, float]:
        return self._shots[Path(image_path).name]

    def embed_image(self, image_path: str | Path) -> Sequence[float]:
        return self._embeddings[Path(image_path).name]


class _StrictProcessorMock:
    """Mirror the Transformers text type check and record multimodal inputs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        *,
        images: object,
        text: object = None,
        padding: str | None = None,
        truncation: bool | None = None,
        return_tensors: str,
    ) -> dict[str, object]:
        if text is not None and not isinstance(text, (str, list)):
            raise ValueError("`text` must be a string or list of strings.")
        if isinstance(text, list) and any(not isinstance(item, str) for item in text):
            raise ValueError("`text` must be a string or list of strings.")
        if not isinstance(images, list) or any(
            not isinstance(image, Image.Image) for image in images
        ):
            raise ValueError("`images` must be a list of PIL images.")
        self.calls.append(
            {
                "images": images,
                "text": text,
                "padding": padding,
                "truncation": truncation,
                "return_tensors": return_tensors,
            }
        )
        return {"pixel_values": _MockInputTensor()}


class _MockInputTensor:
    def to(self, _device: str) -> _MockInputTensor:
        return self


class _MockScalar:
    def __init__(self, value: float) -> None:
        self._value = value

    def item(self) -> float:
        return self._value


class _MockLogits:
    def softmax(self, *, dim: int) -> _MockLogits:
        assert dim == 1
        return self

    def flatten(self) -> _MockLogits:
        return self

    def argmax(self) -> _MockScalar:
        return _MockScalar(0)

    def __getitem__(self, _index: int) -> _MockScalar:
        return _MockScalar(0.91)


class _MockFeatures:
    def detach(self) -> _MockFeatures:
        return self

    def cpu(self) -> _MockFeatures:
        return self

    def flatten(self) -> _MockFeatures:
        return self

    def tolist(self) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]


class _MockVisionOutput:
    pooler_output = _MockFeatures()


class _MockSiglipModel:
    def __call__(self, **_inputs: object) -> object:
        return type("MockOutputs", (), {"logits_per_image": _MockLogits()})()

    def get_image_features(self, **_inputs: object) -> _MockVisionOutput:
        return _MockVisionOutput()


class _MockTorch:
    @staticmethod
    def no_grad() -> Any:
        return nullcontext()


def test_transformers_siglip_backend_passes_list_text_and_list_images(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    processor = _StrictProcessorMock()
    backend = TransformersSiglipBackend()
    backend._processor = processor
    backend._model = _MockSiglipModel()
    backend._torch = _MockTorch()
    backend._device = "cpu"
    image = Image.new("RGB", (32, 32), color=(128, 64, 32))
    monkeypatch.setattr(backend, "_open_image", lambda _path: image)

    shot_type, confidence = backend.classify_shot(tmp_path / "dummy.png")
    embedding = backend.embed_image(tmp_path / "dummy.png")

    assert shot_type == ShotType.FRONT
    assert confidence == pytest.approx(0.91)
    assert embedding == (0.1, 0.2, 0.3, 0.4)
    classification_call, embedding_call = processor.calls
    labels = classification_call["text"]
    assert isinstance(labels, list)
    assert all(isinstance(label, str) for label in labels)
    assert classification_call["padding"] == "max_length"
    assert classification_call["truncation"] is True
    assert isinstance(classification_call["images"], list)
    assert len(classification_call["images"]) == 1
    assert isinstance(embedding_call["images"], list)
    assert embedding_call["text"] is None


class FakeLabelOcrBackend:
    """Deterministic ``LabelOcrBackend`` replacement for PaddleOCR."""

    def __init__(self, readings: Mapping[str, LabelOcrReading]) -> None:
        self._readings = dict(readings)
        self.loaded = False
        self.load_count = 0
        self.unload_count = 0

    def load(self) -> None:
        self.loaded = True
        self.load_count += 1

    def unload(self) -> None:
        self.loaded = False
        self.unload_count += 1

    def recognize(self, image_path: str | Path) -> LabelOcrReading:
        return self._readings[Path(image_path).name]


def _create_sku(
    repo: SkuRepository,
    *,
    sku_code: str,
    content_uid: str,
    state: SkuState,
    brand: str = "BARBOUR",
    category: str = "자켓",
    size: str = "L",
    final_sold_price: int | None = None,
    base_list_price_krw: int = 0,
) -> str:
    sold_channel = ChannelCode.BAND if state == SkuState.SOLD else None
    sku = repo.create_sku(
        sku_code=sku_code,
        content_uid=content_uid,
        state=state,
        brand=brand,
        category=category,
        size=size,
        gender_target=GenderTarget.MEN,
        final_sold_price=final_sold_price,
        base_list_price_krw=base_list_price_krw,
        sold_channel=sold_channel,
    )
    return sku.sku_id


def test_float16_serialization_precision_and_2304_byte_siglp_layout() -> None:
    vector = [0.1, -0.25, 1.0 / 3.0, 1.5]
    blob = encode_f16_vector(vector)

    assert decode_f16_vector(blob) == struct.unpack("<4e", blob)
    decoded = decode_f16_vector(blob)
    assert decoded[0] == pytest.approx(0.1, abs=6e-5)
    assert decoded[0] == pytest.approx(float(struct.unpack("<e", struct.pack("<e", 0.1))[0]))
    assert len(blob) == len(vector) * 2

    dim_1152 = [math.sin(index / 17.0) for index in range(1_152)]
    siglip_blob = encode_f16_vector(dim_1152)
    assert len(siglip_blob) == 1_152 * 2 == 2_304
    assert len(decode_f16_vector(siglip_blob)) == 1_152

    assert decode_f16_vector(b"") == ()
    with pytest.raises(ValueError):
        decode_f16_vector(b"\x00")
    with pytest.raises(ValueError):
        encode_f16_vector([])
    with pytest.raises(ValueError):
        encode_f16_vector([math.inf])
    with pytest.raises(ValueError):
        encode_f16_vector([1e39])


def test_l2_normalization_and_pure_python_cosine_similarity() -> None:
    normalized = l2_normalize([3.0, 4.0])
    assert math.hypot(*normalized) == pytest.approx(1.0)
    assert normalized == pytest.approx((0.6, 0.8))
    assert l2_normalize([0.0, 0.0]) == (0.0, 0.0)

    assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    with pytest.raises(ValueError):
        cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0])
    with pytest.raises(ValueError):
        cosine_similarity([], [])


def test_sold_join_returns_final_sold_price_and_topk_order(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "visual_rag.sqlite3") as db:
        sku_repo = SkuRepository(db)
        embedding_repo = EmbeddingRepository(db)

        sold_exact = _create_sku(
            sku_repo,
            sku_code="NN-VRAG-001",
            content_uid="uid_vrag_001",
            state=SkuState.SOLD,
            brand="BARBOUR",
            category="자켓",
            size="L",
            final_sold_price=185_000,
            base_list_price_krw=320_000,
        )
        sold_second = _create_sku(
            sku_repo,
            sku_code="NN-VRAG-002",
            content_uid="uid_vrag_002",
            state=SkuState.SOLD,
            brand="MONCLER",
            category="패딩/다운",
            size="M",
            final_sold_price=410_000,
            base_list_price_krw=690_000,
        )
        active_duplicate = _create_sku(
            sku_repo,
            sku_code="NN-VRAG-003",
            content_uid="uid_vrag_003",
            state=SkuState.LISTED,
            brand="BARBOUR",
            category="자켓",
            size="L",
        )
        liquidated_duplicate = _create_sku(
            sku_repo,
            sku_code="NN-VRAG-004",
            content_uid="uid_vrag_004",
            state=SkuState.LIQUIDATED,
            brand="BARBOUR",
            category="자켓",
            size="L",
        )

        query = l2_normalize([1.0, 0.0, 0.0, 0.0])
        exact = encode_f16_vector(query)
        second = encode_f16_vector(l2_normalize([0.8, 0.6, 0.0, 0.0]))
        tag_blob = encode_f16_vector(l2_normalize([0.0, 1.0, 0.0, 0.0]))
        thumb = b"RIFF\x00\x00WEBP-micro-thumb"

        embedding_repo.save_embedding(
            sold_exact,
            model_id="siglip_so400m",
            front_embedding_f16=exact,
            tag_embedding_f16=tag_blob,
            micro_thumb_webp=thumb,
            vector_dim=4,
        )
        embedding_repo.save_embedding(
            sold_second,
            model_id="siglip_so400m",
            front_embedding_f16=second,
            vector_dim=4,
        )
        embedding_repo.save_embedding(
            active_duplicate,
            model_id="siglip_so400m",
            front_embedding_f16=exact,
            vector_dim=4,
        )
        embedding_repo.save_embedding(
            liquidated_duplicate,
            model_id="siglip_so400m",
            front_embedding_f16=exact,
            vector_dim=4,
        )

        stored = embedding_repo.get_embedding(sold_exact)
        assert stored is not None
        assert stored.vector_dim == 4
        assert stored.front_embedding_f16 == exact
        assert stored.tag_embedding_f16 == tag_blob
        assert stored.micro_thumb_webp == thumb

        matches = embedding_repo.search_similar_sold(
            exact,
            top_k=3,
            min_similarity=0.80,
        )
        assert [match.sku_id for match in matches] == [sold_exact, sold_second]
        assert matches[0].similarity == 1.0
        assert matches[0].final_sold_price_krw == 185_000
        assert matches[0].final_sold_price == 185_000
        assert matches[0].base_list_price_krw == 320_000
        assert matches[0].sold_channel == ChannelCode.BAND
        assert matches[1].similarity >= 0.79
        assert matches[1].similarity < 0.90
        assert matches[1].final_sold_price_krw == 410_000

        # Active + liquidated inventory never participate in sold-price RAG.
        assert active_duplicate not in {match.sku_id for match in matches}
        assert liquidated_duplicate not in {match.sku_id for match in matches}

        assert [match.sku_id for match in embedding_repo.search_similar_sold(exact, top_k=1)] == [
            sold_exact
        ]
        assert embedding_repo.search_similar_sold(exact, top_k=0) == []
        assert embedding_repo.search_similar_sold(
            encode_f16_vector([0.0, 0.0, 1.0, 0.0]),
            top_k=3,
            min_similarity=0.80,
        ) == []

        updated_front = encode_f16_vector(l2_normalize([0.0, 1.0, 0.0, 0.0]))
        updated = embedding_repo.upsert_embedding(
            sold_exact,
            model_id="siglip_so400m_v2",
            front_embedding_f16=updated_front,
            micro_thumb_webp=b"RIFF-updated",
            vector_dim=4,
        )
        assert updated.front_embedding_f16 == updated_front
        assert updated.model_id == "siglip_so400m_v2"
        assert updated.created_at == stored.created_at
        assert embedding_repo.delete_embedding(sold_exact) is True
        assert embedding_repo.get_embedding(sold_exact) is None
        assert embedding_repo.delete_embedding(sold_exact) is False


def test_siglip_engine_handle_and_visual_rag_search(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "engine.sqlite3") as db:
        sku_repo = SkuRepository(db)
        embedding_repo = EmbeddingRepository(db)
        sold_sku = _create_sku(
            sku_repo,
            sku_code="NN-ENG-001",
            content_uid="uid_eng_001",
            state=SkuState.SOLD,
            final_sold_price=99_000,
        )
        front = l2_normalize([1.0, 0.0, 0.0, 0.0])
        embedding_repo.save_embedding(
            sold_sku,
            model_id="siglip_so400m",
            front_embedding_f16=encode_f16_vector(front),
            vector_dim=4,
        )

        backend = FakeVisionBackend(
            shots={"front.jpg": (ShotType.FRONT, 0.97)},
            embeddings={"front.jpg": [1.0, 0.0, 0.0, 0.0]},
        )
        engine = SiglipShotAndRagEngine(
            backend,
            embedding_repository=embedding_repo,
            model_id="siglip_so400m",
            estimated_vram_mb=1_500,
            embedding_dim=4,
        )

        assert isinstance(engine, GpuModelHandle)
        assert isinstance(backend, VisionEmbedderBackend)
        assert engine.tier == GPUTier.TIER_A_PERCEPTION
        assert engine.estimated_vram_mb == 1_500
        assert engine.model_id == "siglip_so400m"
        assert engine.has_visual_rag is True

        shot_type, confidence = engine.classify_shot(tmp_path / "front.jpg")
        assert shot_type == ShotType.FRONT
        assert confidence == pytest.approx(0.97)
        assert backend.load_count == 1

        embedding = engine.embed_image(tmp_path / "front.jpg")
        assert len(embedding) == 8
        decoded = decode_f16_vector(embedding)
        assert math.hypot(*decoded) == pytest.approx(1.0)

        matches = engine.search_visual_rag(embedding, top_k=1)
        assert len(matches) == 1
        assert matches[0].sku_id == sold_sku
        assert matches[0].similarity == 1.0
        assert matches[0].final_sold_price_krw == 99_000

        engine.unload()
        assert backend.unload_count == 1
        assert engine.is_loaded is False


def test_local_gpu_worker_perceive_product_single_tier_a_pipeline(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "worker.sqlite3") as db:
        sku_repo = SkuRepository(db)
        embedding_repo = EmbeddingRepository(db)
        sold_sku = _create_sku(
            sku_repo,
            sku_code="NN-WRK-001",
            content_uid="uid_wrk_001",
            state=SkuState.SOLD,
            brand="BARBOUR",
            category="자켓",
            size="L",
            final_sold_price=175_000,
        )
        front_vector = l2_normalize([1.0, 0.0, 0.0, 0.0])
        embedding_repo.save_embedding(
            sold_sku,
            model_id="siglip_so400m",
            front_embedding_f16=encode_f16_vector(front_vector),
            vector_dim=4,
        )

        backend = FakeVisionBackend(
            shots={
                "front.jpg": (ShotType.FRONT, 0.98),
                "tag.jpg": (ShotType.TAG, 0.94),
                "care.jpg": (ShotType.CARE_LABEL, 0.91),
            },
            embeddings={"front.jpg": [1.0, 0.0, 0.0, 0.0]},
        )
        engine = SiglipShotAndRagEngine(
            backend,
            embedding_repository=embedding_repo,
            embedding_dim=4,
        )
        ocr_backend = FakeLabelOcrBackend(
            {
                "tag.jpg": LabelOcrReading(
                    texts=("BRAND: BARBOUR", "SIZE: L"),
                    confidence=0.93,
                ),
                "care.jpg": LabelOcrReading(
                    texts=("MOHAIR KNIT", "MADE IN ENGLAND"),
                    confidence=0.88,
                ),
            }
        )
        ocr_engine = PaddleLabelOcrEngine(ocr_backend)
        orchestrator = VRAMOrchestrator(backend=CpuFallbackBackend())

        with LocalGPUWorker(
            orchestrator,
            idle_poll_interval_sec=None,
            perception_engine=engine,
            label_ocr_engine=ocr_engine,
        ) as worker:
            results = worker.perceive_product(
                [
                    tmp_path / "front.jpg",
                    tmp_path / "tag.jpg",
                    tmp_path / "care.jpg",
                ],
                top_k=3,
                min_similarity=0.80,
            )

            assert len(results) == 3
            front, tag, care = results
            assert front.shot_type == ShotType.FRONT
            assert front.embedding_model_id == "siglip_so400m"
            assert front.embedding_f16 is not None
            assert len(front.embedding_f16) == 8
            assert len(front.visual_rag_matches) == 1
            assert front.visual_rag_matches[0].final_sold_price_krw == 175_000
            assert front.detected_brand_hint == "BARBOUR"
            assert front.detected_size_hint == "L"
            assert front.detected_category_hint == "니트/스웨터"
            assert front.can_skip_paid_ai_for_band is True

            assert tag.shot_type == ShotType.TAG
            assert "BARBOUR" in tag.ocr_text
            assert tag.ocr_confidence == pytest.approx(0.93)
            assert tag.visual_rag_matches == ()

            assert care.shot_type == ShotType.CARE_LABEL
            assert "MOHAIR KNIT" in care.ocr_text
            assert care.label_facts is not None
            assert care.label_facts.can_skip_paid_ai_for_band is True

            assert worker.current_tier == GPUTier.TIER_A_PERCEPTION
            assert engine.is_loaded is True
            assert ocr_engine.is_loaded is True
            assert set(worker.vram_snapshot_mb().to_dict()) == {
                "allocated_mb",
                "reserved_mb",
                "free_mb",
                "total_mb",
            }

        assert engine.is_loaded is False
        assert ocr_engine.is_loaded is False


def test_visual_rag_match_validation() -> None:
    match = VisualRAGMatch(sku_id="sku_1", similarity=0.93, final_sold_price_krw=10_000)
    assert match.final_sold_price == 10_000
    with pytest.raises(ValueError):
        VisualRAGMatch(sku_id="", similarity=0.9)
    with pytest.raises(ValueError):
        VisualRAGMatch(sku_id="sku_1", similarity=1.5)
    with pytest.raises(ValueError):
        VisualRAGMatch(sku_id="sku_1", similarity=0.9, final_sold_price_krw=-1)
