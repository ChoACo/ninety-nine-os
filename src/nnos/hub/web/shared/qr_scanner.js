/**
 * Zero-dependency Mobile Camera QR Scanner (PR-153)
 * - Uses rear camera (getUserMedia) + native BarcodeDetector("qr_code")
 * - Includes native camera photo capture fallback (<input type="file" capture="environment">)
 * - Accepts both raw tokens and legacy ?token= URLs
 */

import { showToast } from "/shared/hud.js";

function extractScannedToken(rawValue) {
  const txt = String(rawValue || "").trim();
  if (!txt) return "";
  try {
    if (txt.startsWith("http://") || txt.startsWith("https://")) {
      const u = new URL(txt);
      const qTok = u.searchParams.get("token");
      if (qTok) return qTok.trim();
    }
  } catch {
    // Not a URL; treat as raw token.
  }
  return txt;
}

export function openQrScanner({ onDetected, toastHost } = {}) {
  document.getElementById("nnosQrScannerModal")?.remove();

  const overlay = document.createElement("div");
  overlay.id = "nnosQrScannerModal";
  overlay.className = "auth-overlay open";
  overlay.style.zIndex = "9999";
  overlay.innerHTML = `
    <div class="auth-card" style="max-width:400px;gap:12px;text-align:center;">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong style="font-size:15px;">📷 토큰 QR코드 스캔</strong>
        <button type="button" id="qrScanCloseBtn" class="btn">닫기</button>
      </div>
      <div style="position:relative;width:100%;aspect-ratio:1/1;border-radius:14px;overflow:hidden;background:#0b0e14;display:flex;align-items:center;justify-content:center;">
        <video id="qrScanVideo" playsinline autoplay muted style="width:100%;height:100%;object-fit:cover;display:none;"></video>
        <div id="qrScanFrame" style="position:absolute;inset:16%;border:2px solid #10b981;border-radius:14px;pointer-events:none;box-shadow:0 0 0 999px rgba(0,0,0,0.38);"></div>
        <div id="qrScanPlaceholder" style="font-size:12px;color:#9aa4b2;padding:16px;z-index:2;">카메라를 여는 중...</div>
      </div>
      <div id="qrScanStatus" style="font-size:12px;color:rgb(var(--theme-muted));line-height:1.45;">
        관리자 화면의 토큰 QR코드를 네모 안에 비춰주세요.
      </div>
      <label class="btn" style="display:block;cursor:pointer;">
        📸 카메라 촬영 / 갤러리에서 QR 인식
        <input id="qrScanFileInput" type="file" accept="image/*" capture="environment" style="display:none;" />
      </label>
    </div>
  `;
  document.body.appendChild(overlay);

  const videoEl = overlay.querySelector("#qrScanVideo");
  const placeholderEl = overlay.querySelector("#qrScanPlaceholder");
  const statusEl = overlay.querySelector("#qrScanStatus");
  const fileInput = overlay.querySelector("#qrScanFileInput");
  const closeBtn = overlay.querySelector("#qrScanCloseBtn");

  let stream = null;
  let scanTimer = null;
  let closed = false;

  function cleanup() {
    closed = true;
    if (scanTimer) {
      window.clearInterval(scanTimer);
      scanTimer = null;
    }
    if (stream) {
      try {
        stream.getTracks().forEach((t) => t.stop());
      } catch {
        // Ignore stop errors.
      }
      stream = null;
    }
    overlay.remove();
  }

  function finishWithValue(rawValue) {
    const token = extractScannedToken(rawValue);
    if (!token) return;
    cleanup();
    if (toastHost) {
      showToast(toastHost, "QR 토큰을 인식했습니다. 로그인 중...");
    }
    onDetected?.(token);
  }

  closeBtn?.addEventListener("click", cleanup);

  const hasDetector = typeof window.BarcodeDetector === "function";
  const detector = hasDetector ? new window.BarcodeDetector({ formats: ["qr_code"] }) : null;

  fileInput?.addEventListener("change", async () => {
    const file = fileInput.files?.[0];
    if (!file) return;
    if (!detector) {
      if (statusEl) {
        statusEl.textContent = "이 브라우저는 자동 QR 인식을 지원하지 않습니다. 토큰을 복사해 붙여넣어 주세요.";
      }
      return;
    }
    try {
      if (statusEl) statusEl.textContent = "사진에서 QR코드를 읽는 중...";
      const bitmap = await createImageBitmap(file);
      const codes = await detector.detect(bitmap);
      bitmap.close?.();
      if (codes && codes.length > 0 && codes[0].rawValue) {
        finishWithValue(codes[0].rawValue);
      } else if (statusEl) {
        statusEl.textContent = "사진에서 QR코드를 찾지 못했습니다. 가까이에서 선명하게 다시 찍어주세요.";
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = `QR 인식 실패: ${err?.message || err}`;
    }
  });

  async function startLiveCamera() {
    if (!navigator.mediaDevices?.getUserMedia) {
      if (!window.isSecureContext && window.location.hostname === "192.168.219.105") {
        if (placeholderEl) placeholderEl.textContent = "보안 카메라 환경(HTTPS)으로 전환 중...";
        const target = new URL(`https://os.ninety-nine-vintage.store${window.location.pathname}${window.location.search}`);
        target.searchParams.set("auto_qr", "1");
        window.location.replace(target.toString());
        return;
      }
      if (placeholderEl) placeholderEl.textContent = "실시간 카메라 미지원 환경입니다.";
      if (statusEl) statusEl.textContent = "아래 [📸 카메라 촬영 / 갤러리에서 QR 인식] 버튼을 눌러주세요.";
      return;
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: { ideal: "environment" },
          width: { ideal: 1280 },
          height: { ideal: 1280 },
        },
        audio: false,
      });
      if (closed) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      videoEl.srcObject = stream;
      videoEl.style.display = "block";
      if (placeholderEl) placeholderEl.style.display = "none";
      await videoEl.play().catch(() => {});

      if (!detector) {
        if (statusEl) {
          statusEl.textContent = "자동 스캔 미지원 브라우저입니다. 아래 사진 촬영 버튼을 이용하거나 토큰을 붙여넣어 주세요.";
        }
        return;
      }

      if (statusEl) statusEl.textContent = "카메라 초점을 맞추는 중입니다...";
      await new Promise((r) => setTimeout(r, 500));
      if (closed) return;
      if (statusEl) statusEl.textContent = "관리자 화면의 토큰 QR코드를 네모 안에 비춰주세요.";

      let busy = false;
      let lastCandidate = "";
      let stableCount = 0;
      const frameEl = overlay.querySelector("#qrScanFrame");
      scanTimer = window.setInterval(async () => {
        if (closed || busy || videoEl.readyState < 2) return;
        busy = true;
        try {
          const codes = await detector.detect(videoEl);
          const raw = codes && codes.length > 0 ? String(codes[0].rawValue || "").trim() : "";
          const tok = extractScannedToken(raw);
          if (tok && tok.length >= 8) {
            if (tok === lastCandidate) {
              stableCount += 1;
            } else {
              lastCandidate = tok;
              stableCount = 1;
              if (statusEl) statusEl.textContent = "QR 감지됨 — 초점 확인 중...";
              if (frameEl) frameEl.style.borderColor = "#fbbf24";
            }
            if (stableCount >= 2) {
              if (frameEl) frameEl.style.borderColor = "#34d399";
              if (statusEl) statusEl.textContent = "QR 인식 완료! 로그인 중...";
              finishWithValue(raw);
            }
          } else {
            lastCandidate = "";
            stableCount = 0;
            if (frameEl) frameEl.style.borderColor = "#10b981";
          }
        } catch {
          // Ignore single-frame detection errors.
        } finally {
          busy = false;
        }
      }, 280);
    } catch {
      if (placeholderEl) placeholderEl.textContent = "카메라 권한이 없거나 열 수 없습니다.";
      if (statusEl) {
        statusEl.textContent = "아래 [📸 카메라 촬영 / 갤러리에서 QR 인식] 버튼을 눌러 토큰 QR을 찍어주세요.";
      }
    }
  }

  void startLiveCamera();
}
