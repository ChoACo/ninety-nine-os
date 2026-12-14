"""PR-87: Mobile remote command APIs (clockwork pause/resume, exception triage, lockout guard)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hub import EmbeddedMobileHubBridge
from nnos.hub.daemon import _normalize_activity_items
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


class _PausableFakeEngine:
    def __init__(self) -> None:
        self._paused = False
        self._gears = ()

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def telemetry_status(self) -> dict[str, object]:
        return {
            "state": "PAUSED" if self._paused else "IDLE",
            "paused": self._paused,
            "active_label": "일시정지됨 (원격 제어)" if self._paused else "자율 대기 중",
        }

    def recent_activity(self, *, limit: int = 20) -> list[dict[str, object]]:
        entry = {"gear_id": "g1", "label": "번장 동기화", "status": "OK", "summary": "완료"}
        return [entry][:limit]


def _http_post_json(
    url: str,
    payload: dict[str, object],
    *,
    token: str,
) -> tuple[int, dict[str, object]]:
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_normalize_activity_items_handles_dicts() -> None:
    items = _normalize_activity_items([{"gear_id": "a", "status": "OK"}])
    assert items == [{"gear_id": "a", "status": "OK"}]


def test_clockwork_pause_resume_and_exception_release_via_http(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "pr87.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code="PR87-001",
            content_uid="uid-pr87-001",
            title="[M] Remote Command Test Coat",
            base_list_price_krw=72_000,
            state=SkuState.LISTED,
        )
        listing = listing_repo.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=72_000,
            listing_status=ListingStatus.RECONCILE_REQUIRED,
            remote_listing_id="",
            error_detail="미등록 확인 필요",
        )

    runtime = SimpleNamespace(db=db)
    engine = _PausableFakeEngine()
    token = "pr87-secret"
    bridge = EmbeddedMobileHubBridge(host="127.0.0.1", port=0, api_token=token)
    try:
        addr = bridge.register_store("ninety_nine", runtime, engine=engine)
        assert addr is not None
        base = f"http://{addr[0]}:{addr[1]}"

        # Pause
        status, data = _http_post_json(
            f"{base}/api/stores/ninety_nine/clockwork/pause",
            {},
            token=token,
        )
        assert status == 200
        assert data["paused"] is True
        assert engine.is_paused is True

        # Resume
        status, data = _http_post_json(
            f"{base}/api/stores/ninety_nine/clockwork/resume",
            {},
            token=token,
        )
        assert status == 200
        assert data["paused"] is False
        assert engine.is_paused is False

        # Exception action: release_unlisted
        status, res = _http_post_json(
            f"{base}/api/stores/ninety_nine/exceptions/action",
            {
                "item_id": f"listing:{listing.listing_id}",
                "action": "release_unlisted",
            },
            token=token,
        )
        assert status == 200
        assert res["ok"] is True

        # Invalid action rejected with 400
        status, _ = _http_post_json(
            f"{base}/api/stores/ninety_nine/exceptions/action",
            {"item_id": "listing:missing", "action": "invalid_op"},
            token=token,
        )
        assert status == 400
    finally:
        bridge.stop()
        db.close()
