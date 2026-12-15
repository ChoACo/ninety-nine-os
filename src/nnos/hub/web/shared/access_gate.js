/**
 * PR-155: APK-Only Access Gate (with Main/Server PC IP Allowlist) & QR-Only App Login UI
 */

export function isNativeAndroidApk() {
  return Boolean(window.Capacitor?.isNativePlatform && window.Capacitor.isNativePlatform());
}

export function applyApkQrOnlyLoginUi() {
  if (!isNativeAndroidApk()) return;
  const authForm = document.getElementById("authForm");
  if (!authForm) return;
  const input = authForm.querySelector("#authTokenInput");
  if (input) {
    input.required = false;
    input.style.display = "none";
  }
  const submitBtn = authForm.querySelector('button[type="submit"]');
  if (submitBtn) {
    submitBtn.style.display = "none";
  }
  const pickupLink = authForm.querySelector('a[href="/pickup"]');
  if (pickupLink) {
    pickupLink.style.display = "none";
  }
  const msg = authForm.querySelector("#authMsg");
  if (msg) {
    msg.textContent = "관리자 PC 화면의 토큰 QR코드를 스캔하면 자동 로그인됩니다.";
  }
  const scanBtn = authForm.querySelector("#authScanQrBtn");
  if (scanBtn) {
    scanBtn.className = "btn btn-primary";
    scanBtn.style.width = "100%";
    scanBtn.style.padding = "13px 16px";
    scanBtn.style.fontSize = "15px";
    scanBtn.textContent = "📷 QR코드 스캔하여 로그인";
  }
}

export async function enforceApkOrAllowedIpGate() {
  if (isNativeAndroidApk()) {
    applyApkQrOnlyLoginUi();
    return true;
  }
  try {
    const res = await fetch("/api/client/access-check", { cache: "no-store" });
    if (res.ok) {
      const data = await res.json();
      if (data.web_allowed) {
        return true;
      }
      renderBlockedScreen(data.client_ip || "", data.apk_download_url || "/download/99-os.apk");
      return false;
    }
  } catch {
    // If check fails transiently, fail closed for safety outside APK.
  }
  renderBlockedScreen("", "/download/99-os.apk");
  return false;
}

function renderBlockedScreen(clientIp, apkUrl) {
  document.body.innerHTML = `
    <div style="min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:24px;background:#111318;color:#f4f6fa;font-family:system-ui,-apple-system,sans-serif;text-align:center;">
      <div style="max-width:360px;width:100%;background:#1a1e26;border:1px solid #2b3240;border-radius:18px;padding:28px 22px;display:flex;flex-direction:column;gap:14px;box-shadow:0 18px 40px rgba(0,0,0,0.45);">
        <div style="font-size:38px;line-height:1;">🔒</div>
        <strong style="font-size:18px;line-height:1.35;">99 OS 전용 앱에서만 접속 가능합니다</strong>
        <div style="font-size:13px;color:#9aa4b2;line-height:1.55;">
          허용된 매장 PC 외 외부 웹 브라우저에서는 접근이 차단되어 있습니다.<br/>
          아래 버튼으로 99 OS 안드로이드 앱을 설치한 뒤 앱에서 QR코드로 로그인하세요.
        </div>
        <a href="${apkUrl}" download="99-os.apk" style="display:block;padding:13px 16px;border-radius:12px;background:#10b981;color:#fff;font-weight:800;font-size:15px;text-decoration:none;">
          ⬇ 99 OS 안드로이드 앱(.apk) 다운로드
        </a>
        ${clientIp ? `<div style="font-size:11px;color:#6b7280;font-family:monospace;">접속 IP: ${clientIp}</div>` : ""}
      </div>
    </div>
  `;
}
