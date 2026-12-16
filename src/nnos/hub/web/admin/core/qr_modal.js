/**
 * Admin Command Center v3 — Pairing & APK QR modal controller.
 */
import { popOverlay, pushOverlay } from "/shared/backnav.js";
import { showToast } from "/shared/hud.js";
import { client, state, toastHost } from "./context.js?v=304";

const qrModal = document.getElementById("qrModal");
const qrModalTitle = document.getElementById("qrModalTitle");
const qrModalSub = document.getElementById("qrModalSub");
const qrModalImg = document.getElementById("qrModalImg");
const qrModalUrl = document.getElementById("qrModalUrl");
const qrShareBtn = document.getElementById("qrShareBtn");

export function openQrModal({ tokenId, title, subtitle, rawToken = "", qrUrlOverride = "", displayValue = "", isApk = false }) {
  const origin = window.location.origin;
  const copyVal = isApk ? displayValue || `${origin}/download/99-os.apk` : rawToken || displayValue;
  state.qrUrl = copyVal;
  qrModalTitle.textContent = title;
  qrModalSub.textContent = subtitle;
  qrModalUrl.textContent = isApk ? copyVal : "앱 로그인 화면 → [📷 QR코드 스캔하기]로 스캔하세요";
  const qrEndpoint =
    qrUrlOverride || `/api/hub/tokens/${encodeURIComponent(tokenId)}/qr?origin=${encodeURIComponent(origin)}`;
  qrModalImg.src = client.withTokenUrl(qrEndpoint);
  const copyBtn = document.getElementById("qrCopyBtn");
  if (copyBtn) copyBtn.textContent = isApk ? "다운로드 링크 복사" : "토큰 복사";
  if (qrShareBtn) {
    qrShareBtn.style.display = isApk && typeof navigator.share === "function" ? "" : "none";
  }
  qrModal.classList.add("open");
  pushOverlay("qr-modal", () => qrModal.classList.remove("open"));
}

document.getElementById("qrCloseBtn")?.addEventListener("click", () => { qrModal.classList.remove("open"); popOverlay("qr-modal"); });
document.getElementById("qrCopyBtn")?.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(state.qrUrl);
    showToast(toastHost, "페어링 링크를 복사했습니다.");
  } catch {
    showToast(toastHost, state.qrUrl);
  }
});
qrShareBtn?.addEventListener("click", async () => {
  try {
    await navigator.share({ title: qrModalTitle.textContent, url: state.qrUrl });
  } catch {
    // Ignore share cancel.
  }
});
