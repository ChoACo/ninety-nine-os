"""PR-154 tests: future-proof Capacitor Android plugins, permissions, and native channel."""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pr154_futureproof_android_packages_permissions_and_native_channel() -> None:
    pkg = json.loads((REPO_ROOT / "mobile/android-app/package.json").read_text("utf-8"))
    deps = pkg["dependencies"]
    for req in [
        "@capacitor/android",
        "@capacitor/app",
        "@capacitor/clipboard",
        "@capacitor/haptics",
        "@capacitor/network",
        "@capacitor/push-notifications",
        "@capacitor/share",
        "@capacitor/splash-screen",
        "@capacitor/status-bar",
    ]:
        assert req in deps

    pam = (REPO_ROOT / "mobile/android-app/scripts/patch-android-manifest.mjs").read_text("utf-8")
    for perm in [
        "android.permission.POST_NOTIFICATIONS",
        "android.permission.CAMERA",
        "android.permission.VIBRATE",
        "android.permission.WAKE_LOCK",
        "android.permission.ACCESS_NETWORK_STATE",
        "android.permission.RECEIVE_BOOT_COMPLETED",
        "android.permission.READ_MEDIA_IMAGES",
        "NotificationManager.IMPORTANCE_HIGH",
        "ANDROID_VERSION_CODE",
    ]:
        assert perm in pam

    wf = (REPO_ROOT / ".github/workflows/build-android-apk.yml").read_text("utf-8")
    assert "ANDROID_VERSION_CODE" in wf
    assert "github.run_number" in wf

    pwa_js = (REPO_ROOT / "src/nnos/hub/web/shared/pwa.js").read_text("utf-8")
    assert 'addListener?.("backButton"' in pwa_js
