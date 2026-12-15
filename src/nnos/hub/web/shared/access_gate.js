/**
 * PR-155 / PR-156: APK-Only Stealth Access Gate & QR-Only App Login UI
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
      renderStealthNotFound();
      return false;
    }
  } catch {
    // Fail closed with stealth 404 outside APK.
  }
  renderStealthNotFound();
  return false;
}

function renderStealthNotFound() {
  document.title = "404 Not Found";
  document.querySelectorAll('link[rel*="icon"]').forEach((el) => el.remove());
  document.body.style.cssText =
    "margin:0;padding:16px;background:#ffffff;color:#000000;font-family:Times New Roman,serif;";
  document.body.innerHTML =
    '<center><h1 style="margin:12px 0;font-size:32px;font-weight:700;">404 Not Found</h1></center><hr style="border:0;border-top:1px solid #808080;"><center style="font-size:14px;">nginx</center>';
}
