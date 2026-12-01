"""PR-4.16 regression tests: vision downscaling, timeout retry, and PaddleOCR skip."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import logging
from collections.abc import Mapping, Sequence
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from nnos.budget import BudgetGovernor
from nnos.domain.enums import BudgetBucket, SettlementStatus, ShotType
from nnos.gpu import (
    CpuFallbackBackend,
    GPUTier,
    LabelOcrReading,
    LocalGPUWorker,
    PaddleLabelOcrEngine,
    PaddleOcrBackend,
    SiglipShotAndRagEngine,
    VRAMOrchestrator,
)
from nnos.gpu.label_ocr import LabelOcrBackend
from nnos.intelligence import (
    HttpTransport,
    ImagePayload,
    OpenRouterClient,
    UrllibHttpTransport,
    select_vision_images,
)
from nnos.ledger.connection import LedgerDatabase


def _gradient_jpeg(width: int = 3_000, height: int = 4_000) -> bytes:
    image = Image.new("RGB", (width, height))
    pixels = image.load()
    for y in range(0, height, 8):
        for x in range(0, width, 8):
            pixels[x, y] = ((x * 7) % 256, (y * 5) % 256, ((x + y) * 3) % 256)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


@pytest.fixture(scope="module")
def large_jpeg() -> bytes:
    return _gradient_jpeg()


def _decoded_size(data_url: str) -> tuple[int, int]:
    _header, encoded_body = data_url.split(",", 1)
    with Image.open(BytesIO(base64.b64decode(encoded_body))) as transmitted:
        assert transmitted.format == "JPEG"
        return transmitted.size


@pytest.mark.parametrize(
    ("shot_type", "max_edge_px"),
    [
        ("FRONT", 1_024),
        ("BACK", 1_024),
        ("ETC", 1_024),
        ("NECK_TAG", 1_536),
        ("CARE_TAG", 1_536),
        ("DETAIL", 1_536),
        ("DEFECT", 1_536),
    ],
)
def test_vision_images_use_role_specific_resolution(
    large_jpeg: bytes,
    shot_type: str,
    max_edge_px: int,
) -> None:
    payload = ImagePayload.from_bytes(large_jpeg, shot_type=shot_type)

    assert payload.sha256_hex == hashlib.sha256(large_jpeg).hexdigest()
    assert payload.shot_type == shot_type
    header, _encoded_body = payload.data_url.split(",", 1)
    assert header == "data:image/jpeg;base64"
    assert max(_decoded_size(payload.data_url)) <= max_edge_px
    assert max(_decoded_size(payload.data_url)) == max_edge_px


def test_large_front_image_is_downscaled_to_jpeg_within_1024px(large_jpeg: bytes) -> None:
    payload = ImagePayload.from_bytes(large_jpeg, shot_type="FRONT")

    assert payload.sha256_hex == hashlib.sha256(large_jpeg).hexdigest()
    assert payload.shot_type == "FRONT"
    header, encoded_body = payload.data_url.split(",", 1)
    assert header == "data:image/jpeg;base64"

    encoded = base64.b64decode(encoded_body)
    with Image.open(BytesIO(encoded)) as transmitted:
        assert transmitted.format == "JPEG"
        assert max(transmitted.size) <= 1_024
        assert transmitted.size == (768, 1_024)
    assert len(encoded) < len(large_jpeg)


def test_vision_image_selection_prioritizes_front_back_tags_and_care_labels() -> None:
    shot_types = [
        "ETC",
        "DETAIL",
        "NECK_TAG",
        "ETC",
        "CARE_TAG",
        "ETC",
        "DEFECT",
        "FRONT",
        "ETC",
        "BACK",
    ]
    images = [
        ImagePayload(data_url="", sha256_hex=f"{index:064x}", shot_type=shot_type)
        for index, shot_type in enumerate(shot_types)
    ]

    selected = select_vision_images(images)

    assert len(selected) == 5
    assert [image.shot_type for image in selected] == [
        "FRONT",
        "BACK",
        "NECK_TAG",
        "CARE_TAG",
        "DEFECT",
    ]


def test_vision_image_selection_without_shot_metadata_keeps_first_middle_and_last() -> None:
    images = [
        ImagePayload(data_url="", sha256_hex=f"{index:064x}")
        for index in range(10)
    ]

    selected = select_vision_images(images)

    assert len(selected) == 5
    assert selected[0] is images[0]
    assert selected[1] is images[4]
    assert selected[-1] is images[-1]
    assert len({id(image) for image in selected}) == 5


class _RecordingTransport(HttpTransport):
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout_sec: float,
    ) -> Mapping[str, object]:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": payload,
                "timeout_sec": timeout_sec,
            }
        )
        return {
            "model": "google/gemini-2.5-flash-lite",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "brand": "바버 / BARBOUR",
                                "size": "L",
                                "size_evidence": "목택 L",
                                "category": "자켓",
                            },
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": "0.000026"},
        }


def test_call_role_sends_only_five_role_priority_images_with_differentiated_sizes(
    large_jpeg: bytes,
    tmp_path: Path,
) -> None:
    shot_types = [
        "ETC",
        "DETAIL",
        "NECK_TAG",
        "ETC",
        "CARE_TAG",
        "ETC",
        "DEFECT",
        "FRONT",
        "ETC",
        "BACK",
    ]
    small = _gradient_jpeg(300, 400)
    images = [
        ImagePayload.from_bytes(
            large_jpeg
            if shot_type in {"FRONT", "BACK", "NECK_TAG", "CARE_TAG", "DEFECT"}
            else small,
            shot_type=shot_type,
        )
        for shot_type in shot_types
    ]
    with LedgerDatabase(tmp_path / "vision-selection.sqlite3") as db:
        governor = BudgetGovernor(db)
        transport = _RecordingTransport()
        client = OpenRouterClient(
            api_key="sk-or-v1-test-key",
            governor=governor,
            transport=transport,
            max_attempts=1,
        )

        client.call_role(
            "band",
            "핵심 5장 선별 및 역할별 해상도 검증",
            bucket=BudgetBucket.INTAKE,
            images=images,
        )

    sent_payload = transport.calls[0]["payload"]
    assert isinstance(sent_payload, Mapping)
    messages = sent_payload["messages"]
    assert isinstance(messages, list)
    user_content = messages[-1]["content"]
    assert isinstance(user_content, list)
    image_urls = [
        part["image_url"]["url"]
        for part in user_content
        if isinstance(part, Mapping) and part.get("type") == "image_url"
    ]
    assert len(image_urls) == 5

    sizes = [_decoded_size(url) for url in image_urls]
    assert [max(size) for size in sizes] == [1_024, 1_024, 1_536, 1_536, 1_536]
    assert [max(size) for size in sizes[2:]] == [1_536, 1_536, 1_536]


class _TimeoutOnceTransport(HttpTransport):
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout_sec: float,
    ) -> Mapping[str, object]:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": payload,
                "timeout_sec": timeout_sec,
            }
        )
        if len(self.calls) == 1:
            raise TimeoutError("The read operation timed out")
        return {
            "model": "google/gemini-2.5-flash-lite",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "brand": "바버 / BARBOUR",
                                "size": "L",
                                "size_evidence": "목택 L",
                                "category": "자켓",
                            },
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": "0.000026"},
        }


def test_timeout_is_retried_within_one_lease_and_settled_once(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "retry.sqlite3") as db:
        governor = BudgetGovernor(db)
        transport = _TimeoutOnceTransport()
        sleeps: list[float] = []
        client = OpenRouterClient(
            api_key="sk-or-v1-test-key",
            governor=governor,
            transport=transport,
            max_attempts=1,
            rate_limit_backoff_sec=0.0,
            sleep_fn=sleeps.append,
        )

        result = client.call_role("band", "타임아웃 재시도 단일 리스 검증")

        assert len(transport.calls) == 2
        assert sleeps == [1.0]
        assert result.from_cache is False
        assert result.actual_micro_usd == 26

        status = governor.get_bucket_status(BudgetBucket.INTAKE)
        assert status.settled == 26
        assert status.reserved == 0

        with db.read_connection() as conn:
            rows = conn.execute(
                "SELECT settlement_status, actual_micro_usd FROM api_usage_log;"
            ).fetchall()
        assert len(rows) == 1
        assert rows[0]["settlement_status"] == SettlementStatus.SETTLED.value
        assert int(rows[0]["actual_micro_usd"]) == 26


def test_default_urllib_transport_timeout_is_90_seconds() -> None:
    transport = UrllibHttpTransport()

    assert transport.timeout_seconds == 90.0


class _MissingPaddleBackend:
    """Simulates an environment where the optional ``paddleocr`` package is absent."""

    def __init__(self) -> None:
        self.load_count = 0
        self.unload_count = 0

    def is_available(self) -> bool:
        return False

    def load(self) -> None:
        self.load_count += 1
        raise AssertionError("PaddleOCR must not be loaded when unavailable")

    def unload(self) -> None:
        self.unload_count += 1

    def recognize(self, image_path: str | Path) -> LabelOcrReading:
        raise AssertionError(f"OCR must be skipped for {image_path}")


class _FakeVisionBackend:
    def __init__(self) -> None:
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def unload(self) -> None:
        self.loaded = False

    def classify_shot(self, image_path: str | Path) -> tuple[ShotType, float]:
        return {
            "front.jpg": (ShotType.FRONT, 0.98),
            "tag.jpg": (ShotType.TAG, 0.95),
        }[Path(image_path).name]

    def embed_image(self, image_path: str | Path) -> Sequence[float]:
        _ = image_path
        return [1.0, 0.0, 0.0, 0.0]


def test_missing_paddleocr_keeps_siglip_perception_and_skips_ocr_once(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="nnos.gpu.worker")
    missing_paddle = _MissingPaddleBackend()
    ocr_engine = PaddleLabelOcrEngine(missing_paddle)
    perception_engine = SiglipShotAndRagEngine(
        _FakeVisionBackend(),
        embedding_dim=4,
    )
    orchestrator = VRAMOrchestrator(backend=CpuFallbackBackend())

    with LocalGPUWorker(
        orchestrator,
        idle_poll_interval_sec=None,
        perception_engine=perception_engine,
        label_ocr_engine=ocr_engine,
    ) as worker:
        results = worker.perceive_product(
            [tmp_path / "front.jpg", tmp_path / "tag.jpg"],
        )

        assert [result.shot_type for result in results] == [ShotType.FRONT, ShotType.TAG]
        assert results[0].embedding_f16 is not None
        assert results[0].embedding_model_id is not None
        assert results[1].ocr_text == ""
        assert results[1].ocr_confidence == 0.0
        assert ocr_engine.is_loaded is False
        assert missing_paddle.load_count == 0
        assert worker.current_tier == GPUTier.TIER_A_PERCEPTION

    messages = [
        record.getMessage()
        for record in caplog.records
        if "PaddleOCR unavailable" in record.getMessage()
    ]
    assert len(messages) == 1


def test_paddle_backend_reports_missing_optional_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    backend = PaddleOcrBackend()

    assert isinstance(backend, LabelOcrBackend)
    assert backend.is_available() is False
