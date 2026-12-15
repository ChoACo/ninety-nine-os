"""PR-157: Prevent legacy Web Push subscriptions from conflicting with native APK push state."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PWA_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "pwa.js"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


def test_pr157_native_apk_skips_and_unregisters_service_worker() -> None:
    text = PWA_JS.read_text(encoding="utf-8")
    assert "if (isCapacitorNative())" in text
    assert "navigator.serviceWorker\n        .getRegistrations()" in text
    assert "r.unregister()" in text


def test_pr157_native_fcm_token_deferred_until_authenticated_and_server_confirmed() -> None:
    text = PWA_JS.read_text(encoding="utf-8")
    assert 'let pendingNativeFcmToken = "";' in text
    assert "async function registerNativeFcmTokenWithServer(fcmToken)" in text
    assert "if (!client.getToken || !client.getToken())" in text
    # localEndpoint must only be set AFTER /api/push/subscribe-native succeeds
    fn_start = text.index("async function registerNativeFcmTokenWithServer(fcmToken)")
    fn_body = text[fn_start : fn_start + 750]
    assert fn_body.index("/api/push/subscribe-native") < fn_body.index(
        "localEndpoint = `fcm://${clean}`"
    )


def test_pr157_refresh_verifies_server_registration_and_real_android_permission() -> None:
    text = PWA_JS.read_text(encoding="utf-8")
    assert "const isRegisteredOnServer = Boolean(" in text
    expected_active = (
        'const thisDeviceActive = Boolean(localSub && perm === "granted" && isRegisteredOnServer);'
    )
    assert expected_active in text
    assert "getNativePushPlugin()?.checkPermissions?.()" in text
    assert "기존 웹 브라우저 등 다른 기기만 등록되어 있습니다." in text


def test_pr157_native_disable_unsubscribes_fcm_endpoint_without_push_manager() -> None:
    text = PWA_JS.read_text(encoding="utf-8")
    disable_start = text.index('pushDisableBtn?.addEventListener("click"')
    disable_body = text[disable_start : disable_start + 800]
    assert "if (isCapacitorNative())" in disable_body
    assert 'client.apiFetch("/api/push/unsubscribe"' in disable_body
    assert "endpoint: localEndpoint" in disable_body
    assert "nativeDisabledByUser = true;" in disable_body


def test_pr157_sw_cache_bumped_to_v4_x() -> None:
    text = SW_JS.read_text(encoding="utf-8")
    assert 'SHELL_CACHE = "nnos-shell-v4-x"' in text
    assert 'MEDIA_CACHE = "nnos-media-v4-x"' in text
