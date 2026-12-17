"""Verification suite for v3 ledger API, live ingest UPSERT, backup+FK check, and ops."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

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


def _make_live_settings(tmp_path: Path) -> ServerSettings:
    for folder in ("data", "data_damine"):
        db_file = tmp_path / folder / "ledger" / "nnos.sqlite3"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_file)) as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(_SKU_SCHEMA)
            conn.commit()
    return ServerSettings(
        env="test",
        dry_run=False,
        host="127.0.0.1",
        port=8800,
        auth_token="v3-live-tok",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )


def test_live_ingest_upsert_and_ledger_read(tmp_path: Path) -> None:
    app = create_app(_make_live_settings(tmp_path))
    headers = {"Authorization": "Bearer v3-live-tok"}
    with TestClient(app) as client:
        r1 = client.post(
            "/api/v3/ingest/sku",
            json={
                "store_id": "ninety_nine",
                "sku_code": "NN-V3-001",
                "title": "폴로 랄프로렌 옥스포드 셔츠 L",
                "brand": "POLO RALPH LAUREN",
                "size_label": "L",
                "price_krw": 45000,
            },
            headers=headers,
        )
        assert r1.status_code == 200
        assert r1.json()["action"] == "created"

        r2 = client.post(
            "/api/v3/ingest/sku",
            json={
                "store_id": "ninety_nine",
                "sku_code": "NN-V3-001",
                "title": "폴로 랄프로렌 옥스포드 셔츠 L (수정)",
                "brand": "POLO RALPH LAUREN",
                "size_label": "L",
                "price_krw": 42000,
            },
            headers=headers,
        )
        assert r2.status_code == 200
        assert r2.json()["action"] == "updated"

        listing = client.get("/api/v3/stores/ninety_nine/skus?q=폴로", headers=headers).json()
        assert listing["total"] == 1
        assert listing["items"][0]["base_list_price_krw"] == 42000

        detail = client.get("/api/v3/stores/ninety_nine/skus/NN-V3-001", headers=headers).json()
        assert detail["sku"]["lock_version"] == 2


def test_backup_verification_and_ops(tmp_path: Path) -> None:
    app = create_app(_make_live_settings(tmp_path))
    headers = {"Authorization": "Bearer v3-live-tok"}
    with TestClient(app) as client:
        b_res = client.post("/api/v3/ops/backup/damine", headers=headers)
        assert b_res.status_code == 200
        body = b_res.json()
        assert body["ok"] is True
        assert body["integrity_ok"] is True
        assert body["foreign_key_violations"] == 0
        assert Path(body["backup_path"]).is_file()

        lock_res = client.get("/api/v3/ops/damine/lockout")
        assert lock_res.status_code == 200
        assert lock_res.json()["leader_account_only"] == "default"

        compat = client.get("/api/stores", headers=headers)
        assert compat.status_code == 200
        assert len(compat.json()["stores"]) == 2
