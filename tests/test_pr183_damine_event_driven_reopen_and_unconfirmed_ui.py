"""PR-183: Event-driven Damine reopen (22:00 fallback), targeted push, and Pickup unconfirmed UI."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from nnos.domain.damine_lockout import (
    BAND_PERMISSION_ALL_MEMBERS,
    BAND_PERMISSION_LEADERS,
    DAMINE_BAND_COMMENT_CLOSE_KEY,
    DAMINE_BAND_COMMENT_OPEN_KEY,
    damine_band_comment_plan,
)
from nnos.domain.entities import KST
from nnos.hub.event_bus import HubEvent
from nnos.hub.web_push import HubWebPushManager, map_hub_event_to_push


def test_damine_lockout_removes_2130_and_uses_2200_emergency_fallback():
    today = "2026-12-16"
    # At 21:30 when close is done and open is not done yet -> NO automatic 21:30 reopen!
    plan_2130 = damine_band_comment_plan(
        datetime(2026, 12, 16, 21, 30, 0, tzinfo=KST),
        {DAMINE_BAND_COMMENT_CLOSE_KEY: today},
    )
    assert plan_2130 is None

    # At 21:58 -> pre-arm 22:00 emergency reopen
    plan_2158 = damine_band_comment_plan(
        datetime(2026, 12, 16, 21, 58, 0, tzinfo=KST),
        {DAMINE_BAND_COMMENT_CLOSE_KEY: today},
    )
    assert plan_2158 is not None
    assert plan_2158[0] == DAMINE_BAND_COMMENT_OPEN_KEY
    assert plan_2158[1] == BAND_PERMISSION_ALL_MEMBERS
    assert plan_2158[2] == datetime(2026, 12, 16, 22, 0, 0, tzinfo=KST)

    # At 22:00 -> immediate emergency reopen
    plan_2200 = damine_band_comment_plan(
        datetime(2026, 12, 16, 22, 0, 5, tzinfo=KST),
        {DAMINE_BAND_COMMENT_CLOSE_KEY: today},
    )
    assert plan_2200 == (DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS, None)

    # At 20:58 -> 21:00 close still pre-arms normally
    plan_2058 = damine_band_comment_plan(
        datetime(2026, 12, 16, 20, 58, 0, tzinfo=KST),
        {},
    )
    assert plan_2058 == (
        DAMINE_BAND_COMMENT_CLOSE_KEY,
        BAND_PERMISSION_LEADERS,
        datetime(2026, 12, 16, 21, 0, 0, tzinfo=KST),
    )


def test_unconfirmed_winner_push_delivers_only_to_admin_and_damine_tokens(tmp_path):
    evt = HubEvent(
        event_id=1,
        event_type="damine_unconfirmed_winner_alert",
        store_id="damine",
        payload={"pending_count": 2, "total_unconfirmed_count": 2},
        created_at="2026-12-16T21:15:00+09:00",
    )
    spec = map_hub_event_to_push(evt)
    assert spec is not None
    assert spec["store_id"] == "damine"
    assert spec["category"] == "damine_unconfirmed_winner"
    assert spec["url"] == "/pickup#unconfirmed"

    mgr = HubWebPushManager(state_path=tmp_path / "push.json")
    admin_sub = {"role": "admin", "store_scope": "all", "allowed_stores": [], "token_id": "adm"}
    damine_sub = {
        "role": "pickup",
        "store_scope": "single",
        "allowed_stores": ["damine"],
        "token_id": "dm",
    }
    nn_sub = {
        "role": "pickup",
        "store_scope": "single",
        "allowed_stores": ["ninety_nine"],
        "token_id": "nn",
    }
    assert mgr.should_deliver(admin_sub, spec) is True
    assert mgr.should_deliver(damine_sub, spec) is True
    assert mgr.should_deliver(nn_sub, spec) is False


def test_pickup_ui_and_api_wire_zero_dom_and_unconfirmed_popup():
    api_src = Path("src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    app_js = Path("src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")
    view_js = Path("src/nnos/hub/web/shared/unconfirmed_winner_view.js").read_text(encoding="utf-8")

    assert "principal.can_access_consolidated" in api_src
    assert "unconfirmedWinnerPopup" in app_js
    assert "나중에 보기" in app_js
    assert "확인하기 →" in app_js
    assert "removeUnconfirmedSessionDom" in app_js
    assert "지금 댓글 오픈" in view_js
    assert "/api/stores/damine/band/permission" in view_js
