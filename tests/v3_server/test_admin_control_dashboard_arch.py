"""Architecture & SSOT regression tests for Admin Control Dashboard."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mission_control_repo import MissionControlReadRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig


def test_mission_control_repo_has_zero_services_imports() -> None:
    repo_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "nnos"
        / "ledger"
        / "mission_control_repo.py"
    )
    tree = ast.parse(repo_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("nnos.services"), (
                f"Layer DAG violation: {node.module}"
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("nnos.services"), (
                    f"Layer DAG violation: {alias.name}"
                )


def test_mission_control_includes_unlinked_band_sold_without_double_count(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "ninety_nine"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    sku_repo = SkuRepository(db)
    band_repo = BandLedgerRepository(db)
    now = kst_now()

    sku_repo.create_sku(
        sku_id="sku-sold-1",
        sku_code="NN-1",
        content_uid="cu-sold-1",
        title="폴로 니트",
        category="니트",
        gender_target=GenderTarget.UNISEX,
        size="L",
        state=SkuState.SOLD,
        base_list_price_krw=30_000,
        final_sold_price=30_000,
        sold_channel=ChannelCode.BAND,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, listing_status,
                remote_listing_id, listed_price_krw, updated_at
            ) VALUES (?, ?, 'band', 'default', 'SOLD_HERE', ?, ?, ?)
            """,
            (
                "lst-band-1",
                "sku-sold-1",
                "72376285_1001",
                30_000,
                now.isoformat(),
            ),
        )
    # Linked band post -> must NOT be double counted
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_1001",
                post_uid="1001",
                post_url="https://band.us/band/72376285/post/1001",
                band_id="72376285",
                account_id="default",
                title="폴로 니트",
                category="니트",
                list_price_krw=30_000,
                sold_price_krw=30_000,
                post_status="SOLD",
                posted_at=now.isoformat(),
            ),
            # Standalone unlinked band post -> MUST be included
            BandLedgerPost(
                band_pid="72376285_1002",
                post_uid="1002",
                post_url="https://band.us/band/72376285/post/1002",
                band_id="72376285",
                account_id="default",
                title="빈티지 셔츠",
                category="셔츠",
                list_price_krw=12_000,
                sold_price_krw=12_000,
                post_status="SOLD",
                posted_at=now.isoformat(),
            ),
        ]
    )

    data = MissionControlReadRepository(db).read_ledger_data(now)
    assert data.inventory.revenue_krw == 42_000
    assert data.inventory.cost_krw > 0
    assert data.inventory.net_margin_krw == data.inventory.revenue_krw - data.inventory.cost_krw


def test_clockwork_pause_hard_invalidates_mission_control_cache(tmp_path: Path) -> None:
    store_dir = tmp_path / "ninety_nine"
    db = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": SimpleNamespace(db=db)})
    daemon._engines["ninety_nine"]._startup_grace_sec = 0
    settings = ServerSettings(
        env="production",
        auth_token="adm-secret-token",
        state_dir=tmp_path / "logs",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="99",
                data_dir=store_dir,
            )
        },
    )
    app = create_app(settings)
    get_hub_cache().invalidate("", hard=True)

    with TestClient(app) as client:
        app.state.daemon = daemon
        if getattr(app.state, "daemon_bridge", None) is not None:
            app.state.daemon_bridge._daemon = daemon
        headers = {"Authorization": "Bearer adm-secret-token"}
        r1 = client.get("/api/stores/ninety_nine/mission-control", headers=headers)
        assert r1.status_code == 200
        assert r1.json()["clockwork"]["telemetry"].get("paused", False) is False

        rp = client.post("/api/stores/ninety_nine/clockwork/pause", headers=headers)
        assert rp.status_code == 200
        assert rp.json()["paused"] is True

        r2 = client.get("/api/stores/ninety_nine/mission-control", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["clockwork"]["telemetry"]["state"] == "PAUSED"


def test_shared_api_sse_event_types_have_no_duplicates() -> None:
    api_js = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "nnos"
        / "hub"
        / "web"
        / "shared"
        / "api.js"
    ).read_text(encoding="utf-8")
    m = re.search(r"const eventTypes\s*=\s*Array\.from\(\s*new Set\(\[(.*?)\]\)", api_js, re.S)
    assert m is not None
    items = re.findall(r'"([^"]+)"', m.group(1))
    assert len(items) == len(set(items))
    for required in (
        "live_ops_refreshed",
        "clockwork_state_changed",
        "damine_tie_break_applied",
        "damine_comment_permission",
    ):
        assert required in items
