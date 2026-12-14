"""PR-86: Embedded Main-PC Mobile Web Server & Mission Control / Exceptions / Clockwork API."""

from __future__ import annotations

import ast
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hub import EmbeddedMobileHubBridge, HeadlessHubDaemon, HubApiServer
from nnos.hub.daemon import _serialize_clockwork_result
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class _FakeGear:
    gear_id: str
    label: str
    interval_sec: int = 180
    priority: int = 10
    channel_scope: str = "bunjang"
    uses_band_cdp: bool = False


@dataclass(frozen=True, slots=True)
class _FakeRealResult:
    """Mirrors real ClockworkRunResult (.summary / .mutated) without .detail/.changed_count."""

    gear_id: str
    label: str
    status: str
    summary: str
    mutated: bool = True
    finished_at: str = "2026-12-15T04:45:00+09:00"


class _FakeClockworkEngine:
    def __init__(self) -> None:
        self._gears = (
            _FakeGear(gear_id="bunjang_sold_sync", label="번장 판매완료 증분 동기화"),
            _FakeGear(
                gear_id="band_incremental_scan",
                label="밴드 증분 스캔",
                channel_scope="band",
                uses_band_cdp=True,
            ),
        )
        self._runs: list[_FakeRealResult] = []

    def telemetry_status(self) -> dict[str, object]:
        return {
            "state": "IDLE",
            "active_gear": "",
            "next_gear": "번장 판매완료 증분 동기화",
            "countdown_sec": 45,
        }

    def recent_activity(self, *, limit: int = 20) -> list[_FakeRealResult]:
        return list(self._runs[-limit:])

    def pick_next_due_gear(self) -> _FakeGear:
        return self._gears[0]

    def run_gear(self, gear: _FakeGear) -> _FakeRealResult:
        res = _FakeRealResult(
            gear_id=gear.gear_id,
            label=gear.label,
            status="OK",
            summary=f"{gear.label} 완료",
            mutated=True,
        )
        self._runs.append(res)
        return res


def _make_runtime(tmp_path: Path, name: str) -> SimpleNamespace:
    db = LedgerDatabase(tmp_path / f"{name}.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code=f"{name.upper()}-001",
            content_uid=f"uid-{name}-001",
            title="[L] Mobile API Test Jacket",
            base_list_price_krw=55_000,
            state=SkuState.LISTED,
        )
        listing_repo.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=55_000,
            listing_status=ListingStatus.RECONCILE_REQUIRED,
            remote_listing_id="99887766",
            error_detail="숨김 재확인 필요",
        )
    return SimpleNamespace(db=db, created_at=kst_now_iso())


def _http_get_json(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_serialize_clockwork_result_supports_real_and_mock_shapes() -> None:
    real = _FakeRealResult(
        gear_id="g1",
        label="기어1",
        status="OK",
        summary="2건 동기화",
        mutated=True,
    )
    serialized = _serialize_clockwork_result(real, executed=True)
    assert serialized["executed"] is True
    assert serialized["detail"] == "2건 동기화"
    assert serialized["summary"] == "2건 동기화"
    assert serialized["mutated"] is True
    assert serialized["changed_count"] == 1


def test_mobile_web_endpoints_auth_and_dynamic_store_registration(tmp_path: Path) -> None:
    rt_nn = _make_runtime(tmp_path, "ninety_nine")
    rt_dm = _make_runtime(tmp_path, "damine")
    eng_nn = _FakeClockworkEngine()
    eng_dm = _FakeClockworkEngine()

    bridge = EmbeddedMobileHubBridge(host="127.0.0.1", port=0, api_token="secret-mobile-token")
    try:
        addr = bridge.register_store("ninety_nine", rt_nn, engine=eng_nn)
        assert addr is not None
        assert bridge.daemon is not None
        assert bridge.daemon.is_loop_running is False  # Never duplicates desktop Qt timer
        base = f"http://{addr[0]}:{addr[1]}"

        # Unauthorized without token
        status, _ = _http_get_json(f"{base}/api/stores")
        assert status == 401

        # Authorized via query token (EventSource / mobile web compatibility)
        status, data = _http_get_json(f"{base}/api/stores?token=secret-mobile-token")
        assert status == 200
        assert data["stores"] == ["ninety_nine"]

        # Register second store dynamically while server is live
        bridge.register_store("damine", rt_dm, engine=eng_dm)
        headers = {"Authorization": "Bearer secret-mobile-token"}
        status, data = _http_get_json(f"{base}/api/stores", headers=headers)
        assert status == 200
        assert set(data["stores"]) == {"ninety_nine", "damine"}

        # Mission Control unified snapshot
        status, mc = _http_get_json(
            f"{base}/api/stores/ninety_nine/mission-control",
            headers=headers,
        )
        assert status == 200
        assert mc["store_id"] == "ninety_nine"
        assert mc["exception_count"] >= 1
        assert "bunjang" in mc
        assert "band" in mc
        assert "clockwork" in mc

        # Exceptions list endpoint
        status, exc_data = _http_get_json(
            f"{base}/api/stores/ninety_nine/exceptions",
            headers=headers,
        )
        assert status == 200
        assert exc_data["count"] >= 1
        assert exc_data["items"][0]["reconcile_required"] is True

        # Clockwork telemetry + gears list endpoint
        status, cw = _http_get_json(
            f"{base}/api/stores/damine/clockwork",
            headers=headers,
        )
        assert status == 200
        assert cw["telemetry"]["state"] == "IDLE"
        assert len(cw["gears"]) == 2
    finally:
        bridge.stop()
        rt_nn.db.close()
        rt_dm.db.close()


def test_desktop_app_wires_embedded_mobile_hub_bridge_cleanly() -> None:
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    ast.parse(app_src)
    assert "EmbeddedMobileHubBridge" in app_src
    assert "_register_store_with_mobile_hub" in app_src
    assert "self._mobile_hub_bridge.stop()" in app_src

    # Verify HeadlessHubDaemon & HubApiServer remain re-exported
    assert HeadlessHubDaemon is not None
    assert HubApiServer is not None
