"""End-to-end tests: Main PC Thin Client -> FastAPI v3 Server."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from nnos.v3_client.api_client import ServerApiClient
from nnos.v3_client.config import ClientSettings
from nnos.v3_client.gpu_worker import AnalyzedGarmentOutput, push_analyzed_garment
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig

_SKU_SCHEMA = """
CREATE TABLE skus (
    sku_id TEXT PRIMARY KEY,
    sku_code TEXT NOT NULL UNIQUE,
    content_uid TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'SOURCED',
    lock_version INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT 'Free',
    category TEXT NOT NULL DEFAULT '기타',
    gender_target TEXT NOT NULL DEFAULT 'MEN',
    description TEXT NOT NULL DEFAULT '',
    base_list_price_krw INTEGER NOT NULL DEFAULT 0,
    band_list_price_krw INTEGER NOT NULL DEFAULT 0,
    final_sold_price INTEGER,
    sold_channel TEXT,
    sourced_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def test_main_pc_one_way_upload_and_readback(tmp_path: Path) -> None:
    for folder in ("data", "data_damine"):
        db_file = tmp_path / folder / "ledger" / "nnos.sqlite3"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_file)) as conn:
            conn.executescript(_SKU_SCHEMA)
            conn.commit()

    server_settings = ServerSettings(
        env="test",
        dry_run=False,
        auth_token="lan-token-123",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )
    app = create_app(server_settings)

    sample_photo = tmp_path / "studio_cutout_01.jpg"
    sample_photo.write_bytes(b"fake-jpeg-bytes-for-hash")

    with TestClient(app) as tc:
        c_settings = ClientSettings(
            server_url="http://testserver",
            admin_token="lan-token-123",
        )
        with ServerApiClient(c_settings, transport=tc._transport) as api:
            res = push_analyzed_garment(
                api,
                AnalyzedGarmentOutput(
                    store_id="ninety_nine",
                    sku_code="GPU-2026-001",
                    title="버버리 트렌치코트 100",
                    brand="BURBERRY",
                    size_label="100",
                    price_krw=189000,
                    photo_paths=[sample_photo],
                ),
            )
            assert res["ok"] is True
            assert res["action"] == "created"

            skus = api.list_skus("ninety_nine", q="버버리")
            assert skus["total"] == 1
            assert skus["items"][0]["sku_code"] == "GPU-2026-001"