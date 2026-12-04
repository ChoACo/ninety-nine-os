"""PR-5.1 regression tests: lightweight Flash-Lite shot classification."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path

from PIL import Image

from nnos.budget import BudgetGovernor
from nnos.intelligence import HttpTransport, OpenRouterClient
from nnos.ledger.connection import LedgerDatabase


def _photo(path: Path, size: tuple[int, int] = (1_200, 1_600)) -> Path:
    image = Image.new("RGB", size, "#778899")
    image.save(path, format="JPEG", quality=90)
    return path


def _decoded_size(data_url: str) -> tuple[int, int]:
    _header, encoded = data_url.split(",", 1)
    with Image.open(BytesIO(base64.b64decode(encoded))) as image:
        return image.size


class _GroupingTransport(HttpTransport):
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
        messages = payload["messages"]
        assert isinstance(messages, list)
        content = messages[-1]["content"]
        assert isinstance(content, list)
        image_count = sum(
            1
            for part in content
            if isinstance(part, Mapping) and part.get("type") == "image_url"
        )
        results = [
            {
                "index": index,
                "shot_type": "FRONT" if index == 0 else "BACK",
                "confidence": 0.9,
                "defect_kind": "NONE",
                "defect_evidence": "",
                "rotation_degrees": 0,
                "rotation_confidence": 0.0,
            }
            for index in range(image_count)
        ]
        return {
            "model": "google/gemini-2.5-flash-lite",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({"results": results}, ensure_ascii=False)
                    },
                }
            ],
            "usage": {"prompt_tokens": 80, "completion_tokens": 40, "cost": "0.000012"},
        }


def test_classify_shots_uses_grouping_thumbnails_in_batches_of_six(
    tmp_path: Path,
) -> None:
    photos = [_photo(tmp_path / f"shot-{index}.jpg") for index in range(7)]
    transport = _GroupingTransport()
    with LedgerDatabase(tmp_path / "shot-classification.sqlite3") as db:
        client = OpenRouterClient(
            api_key="sk-or-v1-test-key",
            governor=BudgetGovernor(db),
            transport=transport,
            max_attempts=1,
        )

        classified = client.classify_shots(photos)

    assert transport.calls
    assert len(transport.calls) == 2
    assert classified == {
        str(path): ("FRONT" if index in {0, 6} else "BACK")
        for index, path in enumerate(photos)
    }

    for call in transport.calls:
        payload = call["payload"]
        assert isinstance(payload, Mapping)
        response_format = payload["response_format"]
        assert isinstance(response_format, Mapping)
        json_schema = response_format["json_schema"]
        assert isinstance(json_schema, Mapping)
        assert json_schema["name"] == "catalog_grouping"

        messages = payload["messages"]
        content = messages[-1]["content"]
        image_urls = [
            part["image_url"]["url"]
            for part in content
            if isinstance(part, Mapping) and part.get("type") == "image_url"
        ]
        assert image_urls
        # Folder imports send cheap, padded 512 px thumbnails instead of the
        # multi-megabyte originals or the larger catalog-analysis profile.
        assert {_decoded_size(url) for url in image_urls} == {(512, 512)}
