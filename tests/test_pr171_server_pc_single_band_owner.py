from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nnos.hub.sync_client import RemoteCdpCommandDelegate


class _FakeHubClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def start_band_scan(self, store_id: str, *, mode: str = "incremental", days: int = 3) -> dict:
        self.calls.append(("start_band_scan", (store_id, mode, days)))
        return {"status": "COMPLETED"}

    def get_band_scan_status(self, store_id: str) -> dict:
        self.calls.append(("get_band_scan_status", store_id))
        return {"status": "COMPLETED", "result_summary": "ok"}

    def set_band_comment_permission(self, store_id: str, target_label: str) -> dict:
        self.calls.append(("set_band_comment_permission", (store_id, target_label)))
        return {"ok": True, "changed": True, "permission": target_label}

    def post_band_winner_mentions(self, store_id: str, rows: list[dict]) -> dict:
        self.calls.append(("post_band_winner_mentions", (store_id, len(rows))))
        return {
            "ok": True,
            "results": [
                {
                    "post_url": "https://www.band.us/band/72376285/post/1",
                    "buyer_nickname": "정수철",
                    "winning_price_krw": 8_000,
                    "mention_selected": True,
                    "status": "POSTED",
                    "amount_token": "8",
                    "comment_text": "@정수철 8",
                }
            ],
        }

    def get_band_overview(self, store_id: str, *, limit: int = 1) -> dict:
        self.calls.append(("get_band_overview", (store_id, limit)))
        return {
            "accounts": [
                {"account_id": "default", "status": "로그인됨 (계정 1)"},
            ]
        }


def test_remote_cdp_delegate_blocks_main_pc_band_login_and_delegates_all_ops() -> None:
    local_called: list[str] = []
    runtime = SimpleNamespace(
        import_band_incremental_ledger=lambda **kw: local_called.append("inc"),
        import_band_30d_ledger=lambda **kw: local_called.append("30d"),
        reconcile_band_sales_and_hide_bunjang=lambda **kw: local_called.append("rec"),
        enqueue_band_channeling_reservations=lambda *a, **kw: local_called.append("pub"),
        set_band_comment_permission=lambda *a, **kw: local_called.append("perm"),
        post_band_winner_mentions=lambda *a, **kw: local_called.append("mention"),
        open_channel_login=lambda ch, act="login": (local_called.append(f"{ch}:{act}"), "local")[1],
    )
    client = _FakeHubClient()
    RemoteCdpCommandDelegate.attach(runtime, client, "damine")  # type: ignore[arg-type]

    assert runtime._remote_cdp_delegated is True
    # Band login on Main PC is strictly blocked (Server PC is single owner).
    msg = runtime.open_channel_login("band", "login")
    assert "24시간 서버 PC 전담" in msg
    # Band status queries proxy to Server PC without opening local Chrome.
    st = runtime.open_channel_login("band", "status:default")
    assert "[서버PC]" in st
    # PR-190: Bunjang login is also Server-PC owned (zero local Chrome on Main PC).
    assert "24시간 서버 PC 전담" in runtime.open_channel_login("bunjang", "login")

    # 30d scan, comment permission, and winner mentions all delegate to Server PC.
    res_30d = runtime.import_band_30d_ledger(days=30)
    assert res_30d["delegated"] is True
    res_perm = runtime.set_band_comment_permission("리더와 공동리더")
    assert res_perm["changed"] is True
    res_mentions = runtime.post_band_winner_mentions([{"post_uid": "1"}])
    assert len(res_mentions) == 1
    assert res_mentions[0].status == "POSTED"
    assert res_mentions[0].comment_text == "@정수철 8"

    # Zero local Band methods ever ran on Main PC.
    assert local_called == []


def test_server_pc_owns_2100_scheduler_and_main_pc_skips_local_band() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    daemon_src = (repo_root / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    api_src = (repo_root / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    hud_src = (repo_root / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    cw_src = (repo_root / "src/nnos/orchestrator/clockwork_engine.py").read_text(encoding="utf-8")

    assert "def _maybe_run_damine_comment_permission(" in daemon_src
    assert "def set_damine_band_comment_permission(" in daemon_src
    assert "def post_damine_winner_mentions_batch(" in daemon_src
    assert '"status": "AUTH_REQUIRED"' in daemon_src
    assert '["band", "permission"]' in api_src
    assert '["band", "winner-mention", "batch"]' in api_src
    assert 'getattr(self._runtime, "_remote_cdp_delegated", False)' in hud_src
    assert '"SKIPPED_DELEGATED"' in cw_src
