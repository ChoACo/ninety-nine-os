/**
 * PR-155 / PR-156: APK-Only Stealth Access Gate & Seamless LAN/Cloud Origin Switcher
 */

const LAN_HOST = "192.168.219.105";
const LAN_ORIGIN = "http://192.168.219.105:8799";
const CLOUD_HOST = "os.ninety-nine-vintage.store";
const CLOUD_ORIGIN = "https://os.ninety-nine-vintage.store";
const HANDOFF_PARAM = "nnos_handoff=";

function encodeBase64Url(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function decodeBase64Url(b64) {
  const norm = b64.replace(/-/g, "+").replace(/_/g, "/");
  const pad = norm.length % 4 ? "=".repeat(4 - (norm.length % 4)) : "";
  const bin = atob(norm + pad);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder().decode(bytes);
}

export function restoreOriginHandoff() {
  try {
    const hash = String(window.location.hash || "");
    const idx = hash.indexOf(HANDOFF_PARAM);
    if (idx < 0) return false;
    const rawPart = hash.slice(idx + HANDOFF_PARAM.length).split("&")[0];
    if (!rawPart) return false;
    const data = JSON.parse(decodeBase64Url(rawPart));
    if (data && typeof data === "object") {
      if (data.t) {
        localStorage.setItem("nnos_token_admin", String(data.t));
        localStorage.setItem("nnos_token_pickup", String(data.t));
        localStorage.setItem("nnos_mobile_api_token", String(data.t));
      }
      if (data.s) {
        localStorage.setItem("nnos_handoff_store", String(data.s));
      }
      if (data.tab) {
        localStorage.setItem("nnos_handoff_tab", String(data.tab));
      }
    }
    const cleanUrl = window.location.pathname + window.location.search;
    window.history.replaceState(null, "", cleanUrl);
    return true;
  } catch {
    return false;
  }
}

export function buildOriginHandoffUrl(targetOrigin) {
  const origin = String(targetOrigin || "").replace(/\/+$/, "");
  let token = "";
  let store = "";
  let tab = "";
  try {
    token = (
      localStorage.getItem("nnos_token_admin") ||
      localStorage.getItem("nnos_token_pickup") ||
      localStorage.getItem("nnos_mobile_api_token") ||
      ""
    ).trim();
    store = localStorage.getItem("nnos_handoff_store") || "";
    tab = localStorage.getItem("nnos_handoff_tab") || "";
  } catch {
    // Ignore storage errors.
  }
  const base = `${origin}${window.location.pathname}${window.location.search}`;
  if (!token && !store && !tab) return base;
  try {
    const payload = encodeBase64Url(JSON.stringify({ t: token, s: store, tab }));
    return `${base}#${HANDOFF_PARAM}${payload}`;
  } catch {
    return base;
  }
}

export function maybeSwitchToCloudFromLan() {
  if (window.location.hostname !== LAN_HOST) return false;
  try {
    const lastHop = Number(sessionStorage.getItem("nnos_cloud_hop_ts") || 0);
    if (Date.now() - lastHop < 15000) return false;
    sessionStorage.setItem("nnos_cloud_hop_ts", String(Date.now()));
  } catch {
    // Ignore sessionStorage errors.
  }
  window.location.replace(buildOriginHandoffUrl(CLOUD_ORIGIN));
  return true;
}

restoreOriginHandoff();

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
  restoreOriginHandoff();
  const isApk = isNativeAndroidApk();
  if (isApk) {
    applyApkQrOnlyLoginUi();
  }
  const host = String(window.location.hostname || "").toLowerCase();
  const isLanOrigin = host === LAN_HOST;
  const isCloudOrigin = host === CLOUD_HOST;

  if (isCloudOrigin && window.location.search.includes("auto_qr=1")) {
    return true;
  }
  if (isCloudOrigin && document.referrer && document.referrer.startsWith(LAN_ORIGIN)) {
    try {
      sessionStorage.setItem("nnos_lan_skip_until", String(Date.now() + 30000));
    } catch {
      // Ignore sessionStorage errors.
    }
  }

  try {
    const controller = new AbortController();
    const timer = isLanOrigin ? setTimeout(() => controller.abort(), 1800) : null;
    const res = await fetch("/api/client/access-check", {
      cache: "no-store",
      signal: controller.signal,
    });
    if (timer) clearTimeout(timer);
    if (res.ok) {
      const data = await res.json();
      if (data.web_allowed || isApk) {
        if (isCloudOrigin && data.prefer_lan && data.lan_origin) {
          let skipUntil = 0;
          try {
            skipUntil = Number(sessionStorage.getItem("nnos_lan_skip_until") || 0);
          } catch {
            skipUntil = 0;
          }
          if (Date.now() >= skipUntil) {
            window.location.replace(buildOriginHandoffUrl(data.lan_origin));
            return false;
          }
        }
        return true;
      }
      renderStealthNotFound();
      return false;
    }
  } catch {
    if (isLanOrigin && maybeSwitchToCloudFromLan()) {
      return false;
    }
    if (isApk) return true;
    // Fail closed with stealth 404 outside APK.
  }
  if (isApk) return true;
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
