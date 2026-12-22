"""Tests verifying ingest.py persists sourcing_cost_krw and estimated_weight_kg to SQLite."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from nnos.ledger.connection import LedgerDatabase
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


def _make_settings(tmp_path: Path) -> ServerSettings:
    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    for d in (nn_dir, dm_dir):
        db_file = d / "ledger" / "nnos.sqlite3"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        LedgerDatabase(db_file).migrate()
    return ServerSettings(
        host="127.0.0.1",
        port=8799,
        env="test",
        auth_token="phase1-admin-secret",
        attach_daemon=False,
        dry_run=False,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="Ninety-Nine Vintage",
                data_dir=nn_dir,
            ),
            "damine": StoreConfig(
                store_id="damine",
                display_name="Damine",
                data_dir=dm_dir,
            ),
        },
    )


def test_ingest_sku_persists_explicit_and_weight_estimated_sourcing_cost(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    headers = {"Authorization": "Bearer phase1-admin-secret"}
    with TestClient(app) as client:
        r1 = client.post(
            "/api/v3/ingest/sku",
            headers=headers,
            json={
                "store_id": "ninety_nine",
                "sku_code": "COST-EXP-001",
                "title": "폴로 옥스포드 셔츠",
                "brand": "Polo Ralph Lauren",
                "price_krw": 29000,
                "sourcing_cost_krw": 4200,
                "estimated_weight_kg": 0.4,
            },
        )
        assert r1.status_code == 200

        r2 = client.post(
            "/api/v3/ingest/sku",
            headers=headers,
            json={
                "store_id": "ninety_nine",
                "sku_code": "COST-WT-002",
                "title": "칼하트 워크자켓",
                "brand": "Carhartt",
                "price_krw": 69000,
                "estimated_weight_kg": 1.0,
            },
        )
        assert r2.status_code == 200

    db_path = settings.stores["ninety_nine"].db_path
    with sqlite3.connect(db_path) as conn:
        row1 = conn.execute(
            "SELECT sourcing_cost_krw, attributes_json FROM skus WHERE sku_code = ?;",
            ("COST-EXP-001",),
        ).fetchone()
        row2 = conn.execute(
            "SELECT sourcing_cost_krw, attributes_json FROM skus WHERE sku_code = ?;",
            ("COST-WT-002",),
        ).fetchone()

    assert row1 is not None and row1[0] == 4200
    assert json.loads(row1[1])["estimated_weight_kg"] == 0.4
    assert row2 is not None and row2[0] == 5500
    assert json.loads(row2[1])["estimated_weight_kg"] == 1.0
