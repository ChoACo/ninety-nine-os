"""PR-149 tests: first-visit push onboarding popup and OS notification options."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_first_visit_push_onboarding_popup_and_os_notification_options() -> None:
    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text(encoding="utf-8")
    assert "nnos_push_prompt_choice_" in pwa_js
    assert "async function maybeShowPushOnboardingPopup()" in pwa_js
    assert 'onboard.id = "nnosPushOnboardModal"' in pwa_js
    assert 'id="pushOnboardAllowBtn"' in pwa_js
    assert 'id="pushOnboardDenyBtn"' in pwa_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert "silent: false," in sw_js
    assert "requireInteraction: true," in sw_js
    assert 'actions: [{ action: "open", title: "바로 확인" }]' in sw_js
