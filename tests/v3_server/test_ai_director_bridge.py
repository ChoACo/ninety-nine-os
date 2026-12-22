"""Tests for lightweight AI Director bridge endpoints & lossless ingest metadata."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig

_MIGRATION_001 = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "nnos"
    / "ledger"
    / "migrations"
    / "001_initial_ssot.sql"
)


def _init_store_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_MIGRATION_001.read_text(encoding="utf-8"))
    conn.execute(
        """
        INSERT INTO skus (
            sku_id, sku_code, content_uid, state, lock_version,
            title, brand, size, category, gender_target,
            description, base_list_price_krw, band_list_price_krw,
            final_sold_price, sold_channel,
            sourced_at, updated_at
        ) VALUES
        ('sku_bad_1', 'NN-BAD-001', 'uid_bad_1', 'LISTED', 1,
         '상의', '', '확인 필요', '남성의류 > 상의', 'MEN',
         '상의', 8000, 8000, NULL, NULL,
         '2026-12-01T10:00:00+09:00', '2026-12-01T10:00:00+09:00'),
        ('sku_sold_1', 'NN-SOLD-001', 'uid_sold_1', 'SOLD', 1,
         '폴로 니트 L', 'Polo Ralph Lauren', 'L', '남성의류 > 니트', 'MEN',
         '판매 완료 상품', 35000, 15000, 35000, 'bunjang',
         '2026-12-01T10:00:00+09:00', '2026-12-02T10:00:00+09:00');
        """
    )
    conn.commit()
    conn.close()


def _make_client(tmp_path: Path) -> tuple[TestClient, dict[str, str], Path]:
    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    _init_store_db(nn_dir / "ledger" / "nnos.sqlite3")
    _init_store_db(dm_dir / "ledger" / "nnos.sqlite3")
    settings = ServerSettings(
        env="test",
        dry_run=False,
        attach_daemon=False,
        auth_token="test-director-token",
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", nn_dir, False),
            "damine": StoreConfig("damine", "다미네옷가게", dm_dir, True),
        },
    )
    app = create_app(settings=settings)
    headers = {"Authorization": "Bearer test-director-token"}
    return TestClient(app), headers, nn_dir / "ledger" / "nnos.sqlite3"


def test_audit_feed_and_batch_repair_with_terminal_guard(tmp_path: Path) -> None:
    client, headers, db_path = _make_client(tmp_path)
    with client:
        feed = client.get(
            "/api/v3/ai-director/stores/ninety_nine/audit-feed",
            headers=headers,
        )
        assert feed.status_code == 200
        data = feed.json()
        assert data["total"] == 1
        assert data["items"][0]["sku_id"] == "sku_bad_1"
        assert data["items"][0]["title"] == "상의"

        repair = client.post(
            "/api/v3/ai-director/stores/ninety_nine/batch-repair",
            headers=headers,
            json={
                "items": [
                    {
                        "sku_id": "sku_bad_1",
                        "title": "[L] 폴로 랄프로렌 케이블 니트 스웨터",
                        "brand": "Polo Ralph Lauren",
                        "size": "L",
                        "category": "남성의류 > 니트/스웨터",
                        "description": "선별 빈티지 폴로 케이블 니트입니다. 실측 가슴 56 총장 67.",
                        "base_list_price_krw": 39000,
                        "band_list_price_krw": 15000,
                        "material": "면 100%",
                        "condition_grade": "사용감 적음",
                        "hashtags": ["폴로", "랄프로렌", "케이블니트", "빈티지니트", "남자니트"],
                        "platform_copies": {
                            "bunjang": {"title": "[L] 폴로 랄프로렌 케이블 니트 스웨터"},
                            "naver_band": {"title": "L 폴로 케이블니트"},
                            "karrot": {"title": "폴로 랄프로렌 케이블 니트 L 상태좋음"},
                            "fruits_family": {"title": "Polo Ralph Lauren · Cable Knit · L"},
                        },
                        "audit_health_score": 94,
                    },
                    {
                        "sku_id": "sku_sold_1",
                        "title": "판매완료 변경 시도",
                    },
                ],
                "mark_bunjang_dirty": True,
            },
        )
        assert repair.status_code == 200
        res = repair.json()
        assert res["updated_count"] == 1
        assert res["updated_sku_ids"] == ["sku_bad_1"]
        assert any(s["sku_id"] == "sku_sold_1" for s in res["skipped"])

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM skus WHERE sku_id = 'sku_bad_1';").fetchone()
    assert row is not None
    assert row["title"] == "[L] 폴로 랄프로렌 케이블 니트 스웨터"
    assert row["base_list_price_krw"] == 39000
    assert row["material"] == "면 100%"
    attrs = json.loads(row["attributes_json"])
    assert attrs["bunjang_sync_dirty"] is True
    assert "hashtags" in attrs and len(attrs["hashtags"]) == 5
    assert set(attrs["platform_copies"].keys()) == {
        "bunjang",
        "naver_band",
        "karrot",
        "fruits_family",
    }
    evt = conn.execute(
        "SELECT event_type FROM sku_events WHERE sku_id = 'sku_bad_1';"
    ).fetchone()
    assert evt is not None and evt["event_type"] == "AI_DIRECTOR_REPAIRED"
    conn.close()


def test_sync_report_and_extended_ingest_metadata(tmp_path: Path) -> None:
    client, headers, db_path = _make_client(tmp_path)
    with client:
        r0 = client.get("/api/v3/ai-director/stores/ninety_nine/latest-report", headers=headers)
        assert r0.status_code == 200
        assert r0.json()["has_report"] is False

        r1 = client.post(
            "/api/v3/ai-director/stores/ninety_nine/sync-report",
            headers=headers,
            json={
                "health_summary": {"critical_count": 3, "avg_score": 68.5},
                "band_diagnosis": {"top_issues": ["0댓글 비율 62%"]},
            },
        )
        assert r1.status_code == 200

        r2 = client.get("/api/v3/ai-director/stores/ninety_nine/latest-report", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["has_report"] is True
        assert r2.json()["health_summary"]["critical_count"] == 3

        ing = client.post(
            "/api/v3/ingest/sku",
            headers=headers,
            json={
                "store_id": "ninety_nine",
                "sku_code": "NN-EXT-001",
                "title": "[XL] 나이키 스우시 하프집업 아노락",
                "brand": "Nike",
                "category": "남성의류 > 아우터",
                "size_label": "XL",
                "gender_target": "MEN",
                "price_krw": 42000,
                "band_price_krw": 18000,
                "description": "나이키 아노락 윈드브레이커 XL",
                "hashtags": ["나이키", "아노락", "하프집업", "바람막이", "빈티지"],
                "material": "나일론 100%",
                "condition_grade": "사용감 적음",
                "platform_copies": {"karrot": {"title": "나이키 아노락 XL"}},
            },
        )
        assert ing.status_code == 200

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM skus WHERE sku_code = 'NN-EXT-001';").fetchone()
    assert row is not None
    assert row["material"] == "나일론 100%"
    attrs = json.loads(row["attributes_json"])
    assert attrs["hashtags"] == ["나이키", "아노락", "하프집업", "바람막이", "빈티지"]
    assert attrs["platform_copies"]["karrot"]["title"] == "나이키 아노락 XL"
    conn.close()
