import { popOverlay, pushOverlay } from "/shared/backnav.js";
/**
 * PWA Install UX, Service Worker Registration & Per-Token Notification Center (PR-125 Step 4)
 * Modeled on ninety-nine-vintage MobilePwaProvider + NotificationExperienceProvider.
 */

import { escapeHtml } from "/shared/api.js?v=331";
import { showToast } from "/shared/hud.js";

function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const raw = window.atob(base64);
  const output = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) {
    output[i] = raw.charCodeAt(i);
  }
  return output;
}

export function initPwaAndNotifications({ client, surface, hudBtn, installBtn = null, toastHost }) {
  let deferredInstallPrompt = null;
  let swReg = null;
  const history = [];
  const isCapacitorNative = () =>
    Boolean(window.Capacitor?.isNativePlatform && window.Capacitor.isNativePlatform());
  const getNativePushPlugin = () => window.Capacitor?.Plugins?.PushNotifications || null;
  const isFcmSupportedApk = async () => {
    try {
      const info = await window.Capacitor?.Plugins?.App?.getInfo?.();
      const pkg = String(info?.id || "");
      return pkg === "store.ninetynine.os" || pkg === "store.ninetynine.pickup";
    } catch {
      return false;
    }
  };

  async function getReadySwRegistration(timeoutMs = 5000) {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) return null;
    try {
      if (!swReg) {
        const existing = await navigator.serviceWorker.getRegistration("/");
        if (existing) swReg = existing;
      }
      if (!swReg) {
        const regPromise = navigator.serviceWorker.register("/sw.js", { scope: "/" });
        const reg = await Promise.race([
          regPromise,
          new Promise((resolve) => setTimeout(() => resolve(null), timeoutMs)),
        ]);
        if (reg) swReg = reg;
      }
      if (!swReg) return null;
      if (swReg.active) return swReg;
      const ready = await Promise.race([
        Promise.resolve(navigator.serviceWorker.ready).catch(() => null),
        new Promise((resolve) => setTimeout(() => resolve(null), timeoutMs)),
      ]);
      return ready || null;
    } catch {
      return null;
    }
  }

  // 1. Service Worker policy: browser = Web Push SW, native APK = unregister SW (FCM only)
  if ("serviceWorker" in navigator) {
    if (isCapacitorNative()) {
      navigator.serviceWorker
        .getRegistrations()
        .then((regs) => Promise.all(regs.map((r) => r.unregister())))
        .catch(() => {});
    } else {
      navigator.serviceWorker
        .register("/sw.js", { scope: "/" })
        .then((reg) => {
          swReg = reg;
        })
        .catch(() => {});
    }
  }
  if ("caches" in window) {
    const cachePrefix = isCapacitorNative() ? "" : "nnos-";
    window.caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => !cachePrefix || k.startsWith(cachePrefix))
            .map((k) => window.caches.delete(k)),
        ),
      )
      .catch(() => {});
  }

  // Bind Android hardware back button once inside Capacitor native APK
  if (isCapacitorNative() && window.Capacitor?.Plugins?.App) {
    window.Capacitor.Plugins.App.addListener?.("backButton", ({ canGoBack }) => {
      const openOverlay = document.querySelector(".auth-overlay.open, #nnosQrScannerModal, #nnosPushOnboardModal");
      if (openOverlay) {
        const closeBtn = openOverlay.querySelector("#notifCloseBtn, #qrCloseBtn, #qrScanCloseBtn, #pushOnboardDenyBtn");
        if (closeBtn) {
          closeBtn.click();
          return;
        }
      }
      if (canGoBack) {
        window.history.back();
      } else {
        window.Capacitor.Plugins.App.minimizeApp?.();
      }
    });
  }

  // 2. PWA web-app install disabled (APK + regular browser only)

  // 3. Build Notification & PWA Modal
  let modal = document.getElementById("nnosNotifModal");
  if (!modal) {
    modal = document.createElement("div");
    modal.id = "nnosNotifModal";
    modal.className = "auth-overlay";
    modal.innerHTML = `
      <div class="auth-card" style="max-width:440px;max-height:86dvh;overflow-y:auto;">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <strong style="font-size:16px;">🔔 알림 · 앱 설치 설정</strong>
          <button type="button" id="notifCloseBtn" class="btn">닫기</button>
        </div>
        <div id="pwaInstallBox" class="kpi-tile" style="display:none;flex-direction:column;gap:8px;"></div>
        <div id="pushControlBox" class="kpi-tile" style="display:flex;flex-direction:column;gap:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <strong style="font-size:13px;">잠금화면 백그라운드 푸시</strong>
            <span id="pushStatusChip" class="chip">확인 중</span>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button type="button" id="pushEnableBtn" class="btn btn-primary">🔔 푸시 켜기</button>
            <button type="button" id="pushDisableBtn" class="btn" style="display:none;">🔕 이 기기 푸시 끄기</button>
            <button type="button" id="pushTestBtn" class="btn">테스트 발송</button>
            <button type="button" id="pushTestDelayBtn" class="btn">⏱ 5초 뒤 백그라운드 테스트</button>
            <button type="button" id="pushClearAllBtn" class="btn" style="display:none;color:#ef4444;border-color:rgba(239,68,68,.35);">🧹 전체 기기 푸시 초기화</button>
          </div>
          <div id="pushInlineHint" style="display:none;font-size:11px;line-height:1.45;padding:6px 8px;border-radius:8px;background:rgb(var(--theme-surface));color:rgb(var(--theme-fg));"></div>
          <div id="pushDevicesList" style="display:flex;flex-direction:column;gap:4px;font-size:11px;"></div>
        </div>
        <div id="notifPrefsBox" class="kpi-tile" style="display:flex;flex-direction:column;gap:8px;"></div>
        <div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <strong style="font-size:12px;">최근 운영 알림 히스토리</strong>
            <button type="button" id="notifMarkAllReadBtn" class="btn" style="padding:3px 8px;font-size:11px;">모두 읽음</button>
          </div>
          <div id="notifHistoryList" style="display:flex;flex-direction:column;gap:6px;font-size:12px;"></div>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
  }

  const installBox = modal.querySelector("#pwaInstallBox");
  const pushStatusChip = modal.querySelector("#pushStatusChip");
  const pushEnableBtn = modal.querySelector("#pushEnableBtn");
  const pushDisableBtn = modal.querySelector("#pushDisableBtn");
  const pushTestBtn = modal.querySelector("#pushTestBtn");
  const pushTestDelayBtn = modal.querySelector("#pushTestDelayBtn");
  const pushClearAllBtn = modal.querySelector("#pushClearAllBtn");
  const pushInlineHint = modal.querySelector("#pushInlineHint");
  const prefsBox = modal.querySelector("#notifPrefsBox");
  let localEndpoint = "";
  let pendingNativeFcmToken = "";
  let nativeDisabledByUser = false;
  let nativeListenersBound = false;

  async function registerNativeFcmTokenWithServer(fcmToken) {
    const clean = String(fcmToken || "").trim();
    if (!clean) return false;
    pendingNativeFcmToken = clean;
    if (!client.getToken || !client.getToken()) {
      return false;
    }
    try {
      await client.apiFetch("/api/push/subscribe-native", {
        method: "POST",
        body: JSON.stringify({
          fcm_token: clean,
          platform: "android",
          device_label: "Android 99 앱",
        }),
      });
      localEndpoint = `fcm://${clean}`;
      nativeDisabledByUser = false;
      setPromptChoice("allowed");
      setPushHint("");
      return true;
    } catch (err) {
      setPushHint(`네이티브 푸시 서버 등록 실패: ${err?.message || err}`, true);
      return false;
    }
  }

  async function ensureNativePushChannelAndListeners() {
    const plugin = getNativePushPlugin();
    if (!plugin || nativeListenersBound) return plugin;
    nativeListenersBound = true;
    try {
      await plugin.createChannel?.({
        id: "nnos_urgent_popup",
        name: "99 OS 실시간 팝업 알림",
        description: "판매완료 · 픽업 대기 · 긴급 운영 알림 (상단 팝업 및 소리)",
        importance: 5,
        visibility: 1,
        sound: "default",
        vibration: true,
        lights: true,
      });
    } catch {
      // Channel creation is Android 8+ only.
    }
    plugin.addListener?.("registration", async (tok) => {
      const fcmToken = String(tok?.value || "").trim();
      if (!fcmToken) return;
      pendingNativeFcmToken = fcmToken;
      if (nativeDisabledByUser) return;
      const ok = await registerNativeFcmTokenWithServer(fcmToken);
      if (ok) {
        await refreshPushAndPrefs();
      }
    });
    plugin.addListener?.("registrationError", (err) => {
      setPushHint(`FCM 등록 오류: ${JSON.stringify(err)}`, true);
    });
    plugin.addListener?.("pushNotificationActionPerformed", (action) => {
      const targetUrl = action?.notification?.data?.url;
      if (targetUrl && new URL(targetUrl, window.location.origin).pathname !== window.location.pathname) {
        window.location.href = targetUrl;
      }
    });
    return plugin;
  }

  function setPushHint(msg, isError = false) {
    if (!pushInlineHint) return;
    if (!msg) {
      pushInlineHint.style.display = "none";
      pushInlineHint.textContent = "";
      return;
    }
    pushInlineHint.style.display = "block";
    pushInlineHint.style.color = isError ? "#ef4444" : "rgb(var(--theme-muted))";
    pushInlineHint.textContent = msg;
  }

  async function getLocalSubscriptionSafe() {
    try {
      const reg = await getReadySwRegistration(4000);
      if (!reg || !reg.pushManager) {
        localEndpoint = "";
        return null;
      }
      swReg = reg;
      const sub = await reg.pushManager.getSubscription();
      localEndpoint = sub?.endpoint || "";
      return sub;
    } catch {
      localEndpoint = "";
      return null;
    }
  }
  const pushDevicesList = modal.querySelector("#pushDevicesList");
  const markAllReadBtn = modal.querySelector("#notifMarkAllReadBtn");
  const historyList = modal.querySelector("#notifHistoryList");
  let serverHistory = [];

  function detectDeviceLabel() {
    const ua = navigator.userAgent || "";
    const os = /Android/i.test(ua)
      ? "Android"
      : /iPhone|iPad|iPod/i.test(ua)
        ? "iOS"
        : /Windows/i.test(ua)
          ? "Windows"
          : /Mac/i.test(ua)
            ? "macOS"
            : "Web";
    const br = /Edg\//i.test(ua)
      ? "Edge"
      : /Chrome/i.test(ua)
        ? "Chrome"
        : /Safari/i.test(ua)
          ? "Safari"
          : "Browser";
    return `${os} ${br}`;
  }

  function updateUnreadBadge(unreadCount) {
    if (!hudBtn) return;
    const count = Math.max(0, Number(unreadCount || 0));
    const existing = hudBtn.querySelector(".notif-unread-badge");
    if (count > 0) {
      if (existing) {
        existing.textContent = count > 99 ? "99+" : String(count);
      } else {
        const badge = document.createElement("span");
        badge.className = "notif-unread-badge chip err";
        badge.style.cssText = "padding:1px 5px;font-size:10px;margin-left:2px;line-height:1.2;";
        badge.textContent = count > 99 ? "99+" : String(count);
        hudBtn.appendChild(badge);
      }
    } else if (existing) {
      existing.remove();
    }
  }

  const closeNotifModal = (fromPop = false) => {
    if (!modal.classList.contains("open")) return;
    modal.classList.remove("open");
    if (!fromPop) popOverlay("notif-modal");
  };
  modal.querySelector("#notifCloseBtn")?.addEventListener("click", () => closeNotifModal(false));

  let apkStatusCache = null;
  async function fetchApkStatusOnce() {
    if (apkStatusCache !== null) return apkStatusCache;
    try {
      const res = await fetch("/download/99-os.apk/status", { cache: "no-store" });
      apkStatusCache = res.ok ? await res.json() : { available: false };
    } catch {
      apkStatusCache = { available: false };
    }
    return apkStatusCache;
  }

  function renderInstallGuidance() {
    const ua = navigator.userAgent || "";
    const isStandalone =
      isCapacitorNative() ||
      window.matchMedia?.("(display-mode: standalone)")?.matches ||
      Boolean(window.navigator.standalone);
    const isInApp = /KAKAOTALK|NAVER|Instagram|FBAN|Line/i.test(ua);
    const isIos = /iPhone|iPad|iPod/i.test(ua);
    const isAndroid = /Android/i.test(ua);

    if (isCapacitorNative()) {
      installBox.style.display = "none";
      return;
    }

    if (isAndroid) {
      void fetchApkStatusOnce().then((st) => {
        if (!st?.available) return;
        const sizeTxt = st.size_mb ? ` (${st.size_mb}MB)` : "";
        const downloadUrl = String(st.download_url || "/download/99-os.apk");
        installBox.style.display = "flex";
        installBox.innerHTML = `
          <strong style="font-size:13px;">📲 Android 전용 앱(.apk) 직접 다운로드</strong>
          <div style="font-size:11px;color:rgb(var(--theme-muted));line-height:1.45;">
            크롬 로고 없이 99 전용 아이콘과 상단 팝업 알림이 바로 작동하는 안드로이드 앱입니다.
          </div>
          <a href="${escapeHtml(downloadUrl)}" download="99-os.apk" class="btn btn-emerald" style="text-align:center;text-decoration:none;">⬇ 99 OS 앱 다운로드${escapeHtml(sizeTxt)}</a>`;
      });
    }

    if (isStandalone) {
      installBox.style.display = "none";
      return;
    }
    installBox.style.display = "flex";
    if (isInApp) {
      const currentHref = String(window.location.href || "");
      const chromeIntentUrl = isAndroid && /^https?:\/\//i.test(currentHref)
        ? `intent://${currentHref.replace(/^https?:\/\//i, "")}#Intent;scheme=${window.location.protocol.replace(":", "")};package=com.android.chrome;end`
        : "";
      installBox.innerHTML = `
        <strong style="font-size:13px;">앱 설치 안내 (인앱 브라우저 감지)</strong>
        <div style="font-size:12px;color:rgb(var(--theme-muted));">
          카카오톡/네이버 인앱 브라우저에서는 백그라운드 푸시와 홈 화면 앱 설치가 제한됩니다. 외부 브라우저(Chrome/Safari)로 열어 설치하세요.
        </div>
        ${
          chromeIntentUrl
            ? `<a href="${chromeIntentUrl}" class="btn btn-emerald" style="text-decoration:none;justify-content:center;">🌐 Chrome으로 바로 열기</a>`
            : ""
        }`;
    } else if (deferredInstallPrompt) {
      installBox.innerHTML = `
        <strong style="font-size:13px;">홈 화면 앱으로 설치 (${surface === "pickup" ? "99 픽업" : "99 관제"})</strong>
        <button type="button" id="pwaInstallNowBtn" class="btn btn-emerald">📲 지금 앱 설치</button>`;
      installBox.querySelector("#pwaInstallNowBtn")?.addEventListener("click", async () => {
        deferredInstallPrompt.prompt();
        await deferredInstallPrompt.userChoice;
        deferredInstallPrompt = null;
        renderInstallGuidance();
      });
    } else if (isIos) {
      installBox.innerHTML = `
        <strong style="font-size:13px;">iPhone / iPad 홈 화면 설치 안내</strong>
        <div style="font-size:12px;color:rgb(var(--theme-muted));">
          Safari 하단 <b>공유(□↑) → 홈 화면에 추가</b> 후 실행하면 잠금화면 푸시 알림을 받을 수 있습니다.
        </div>`;
    } else {
      installBox.innerHTML = `
        <strong style="font-size:13px;">홈 화면 앱 설치</strong>
        <div style="font-size:12px;color:rgb(var(--theme-muted));">
          브라우저 메뉴(⋮)에서 <b>앱 설치 / 홈 화면에 추가</b>를 선택하면 전용 아이콘으로 바로 실행됩니다.
        </div>`;
    }
  }

  function renderHistory() {
    const merged = serverHistory.length
      ? serverHistory
      : history.map((h) => ({ title: h.text, body: "", created_at: h.time, read: true, urgent: false }));
    if (!merged.length) {
      historyList.innerHTML = `<span style="color:rgb(var(--theme-muted));">아직 수신된 알림이 없습니다.</span>`;
      return;
    }
    historyList.innerHTML = merged
      .slice(0, 30)
      .map((h) => {
        const ts = String(h.created_at || "").replace("T", " ").slice(5, 16);
        const dot = h.read ? "" : `<span style="display:inline-block;width:6px;height:6px;border-radius:99px;background:rgb(var(--theme-accent));margin-right:5px;"></span>`;
        const borderStyle = h.urgent ? "border-left:3px solid #ef4444;padding-left:6px;" : "";
        return `<div style="display:flex;flex-direction:column;gap:2px;border-bottom:1px solid rgb(var(--theme-line));padding-bottom:6px;${borderStyle}">
          <div style="display:flex;justify-content:space-between;gap:8px;align-items:center;">
            <span style="font-weight:${h.read ? "500" : "700"};">${dot}${escapeHtml(h.title || "")}</span>
            <span style="font-family:var(--font-mono);font-size:10px;color:rgb(var(--theme-muted));flex-shrink:0;">${escapeHtml(ts)}</span>
          </div>
          ${h.body ? `<div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(h.body)}</div>` : ""}
        </div>`;
      })
      .join("");
  }

  async function refreshHistoryAndDevices() {
    try {
      const [histRes, subRes] = await Promise.all([
        client.apiFetch("/api/push/history?limit=30"),
        client.apiFetch(`/api/push/subscriptions${surface === "admin" ? "?include_all=true" : ""}`),
      ]);
      serverHistory = Array.isArray(histRes.items) ? histRes.items : [];
      updateUnreadBadge(histRes.unread_count || 0);
      renderHistory();
      const subs = Array.isArray(subRes.items) ? subRes.items : [];
      if (pushDevicesList) {
        if (!subs.length) {
          pushDevicesList.innerHTML = `<span style="color:rgb(var(--theme-muted));">등록된 푸시 기기가 없습니다.</span>`;
        } else {
          pushDevicesList.innerHTML = subs
            .map(
              (s) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 0;border-top:1px solid rgb(var(--theme-line));">
                <div style="min-width:0;">
                  <div style="font-weight:700;">${escapeHtml(s.device_label || s.role)}${localEndpoint && s.endpoint_suffix && localEndpoint.endsWith(s.endpoint_suffix) ? ' <span class="chip ok" style="font-size:9px;padding:1px 5px;">현재 기기</span>' : ""}</div>
                  <div style="color:rgb(var(--theme-muted));font-family:var(--font-mono);font-size:10px;">${escapeHtml(s.host || "")} · ${escapeHtml(String(s.updated_at || "").slice(5, 16).replace("T", " "))}</div>
                </div>
                <button type="button" class="btn remove-sub-btn" data-id="${escapeHtml(s.endpoint_id)}" data-suffix="${escapeHtml(s.endpoint_suffix || "")}" style="padding:3px 8px;font-size:11px;">해제</button>
              </div>`,
            )
            .join("");
          pushDevicesList.querySelectorAll(".remove-sub-btn").forEach((btn) => {
            btn.addEventListener("click", async () => {
              const suf = btn.dataset.suffix || "";
              btn.disabled = true;
              try {
                await client.apiFetch("/api/push/subscriptions/remove", {
                  method: "POST",
                  body: JSON.stringify({ endpoint_id: btn.dataset.id }),
                });
                if (localEndpoint && suf && localEndpoint.endsWith(suf)) {
                  localEndpoint = "";
                  if (isCapacitorNative()) nativeDisabledByUser = true;
                }
                showToast(toastHost, "선택한 기기의 푸시 구독을 해제했습니다.");
                await refreshPushAndPrefs();
              } catch (err) {
                showToast(toastHost, `구독 해제 실패: ${err?.message || err}`, "error");
              } finally {
                btn.disabled = false;
              }
            });
          });
        }
      }
      return subs;
    } catch {
      renderHistory();
      return [];
    }
  }

  markAllReadBtn?.addEventListener("click", async () => {
    try {
      await client.apiFetch("/api/push/history/read", {
        method: "POST",
        body: JSON.stringify({}),
      });
      serverHistory = serverHistory.map((h) => ({ ...h, read: true }));
      updateUnreadBadge(0);
      renderHistory();
      showToast(toastHost, "모든 알림을 읽음 처리했습니다.");
    } catch (err) {
      showToast(toastHost, `읽음 처리 실패: ${err.message}`);
    }
  });

  async function refreshPushAndPrefs() {
    renderInstallGuidance();
    try {
      const nativeMode = isCapacitorNative() && Boolean(getNativePushPlugin());
      const browserPushSupported = Boolean(
        window.isSecureContext &&
          typeof Notification !== "undefined" &&
          "serviceWorker" in navigator &&
          "PushManager" in window,
      );
      const hasPush = nativeMode || browserPushSupported;
      let perm = "unsupported";
      if (nativeMode) {
        const st = await getNativePushPlugin()?.checkPermissions?.().catch(() => null);
        perm = st?.receive === "granted" ? "granted" : st?.receive === "denied" ? "denied" : "prompt";
        if (perm === "granted" && !localEndpoint && pendingNativeFcmToken && !nativeDisabledByUser) {
          await registerNativeFcmTokenWithServer(pendingNativeFcmToken);
        }
      } else if (hasPush && typeof Notification !== "undefined") {
        perm = Notification.permission;
      }

      // Resolve local subscription BEFORE rendering the device list so "현재 기기" is accurate.
      const localSub = nativeMode
        ? localEndpoint
          ? { endpoint: localEndpoint }
          : null
        : hasPush
          ? await getLocalSubscriptionSafe()
          : null;

      const [data, subs] = await Promise.all([
        client.apiFetch("/api/push/preferences"),
        refreshHistoryAndDevices(),
      ]);
      const prefs = data.preferences || {};
      const metas = data.categories_meta || [];
      const subCount = Number(data.subscription_count || subs.length || 0);
      const isRegisteredOnServer = Boolean(
        localEndpoint &&
          Array.isArray(subs) &&
          subs.some((s) => s.endpoint_suffix && localEndpoint.endsWith(s.endpoint_suffix)),
      );
      const thisDeviceActive = Boolean(localSub && perm === "granted" && isRegisteredOnServer);

      if (!hasPush) {
        pushStatusChip.textContent = isCapacitorNative() ? "APK 업데이트 필요" : "Chrome/APK에서 설정";
        pushStatusChip.className = "chip warn";
        pushEnableBtn.style.display = "none";
        pushDisableBtn.style.display = "none";
        setPushHint(
          window.isSecureContext
            ? "이 브라우저에서는 백그라운드 푸시를 직접 켤 수 없습니다. Chrome/Safari 또는 99 OS APK에서 알림을 켜주세요."
            : "HTTPS 보안 연결 또는 99 OS APK에서 알림을 켤 수 있습니다.",
          true,
        );
      } else if (perm === "denied") {
        pushStatusChip.textContent = "알림 차단됨";
        pushStatusChip.className = "chip err";
        pushEnableBtn.style.display = "";
        pushDisableBtn.style.display = "none";
        setPushHint(
          nativeMode
            ? "안드로이드 알림 권한이 차단되어 있습니다. 폰 설정 → 애플리케이션 → 99 OS → 알림 허용 후 다시 누르세요."
            : "이 폰의 알림 권한이 차단되어 있습니다. 크롬 주소창 왼쪽 자물쇠/설정 → 권한 → 알림 허용 후 다시 누르세요.",
          true,
        );
      } else if (thisDeviceActive && subCount > 0) {
        pushStatusChip.textContent = `이 기기 활성 (총 ${subCount}대)`;
        pushStatusChip.className = "chip ok";
        pushEnableBtn.style.display = "none";
        pushDisableBtn.style.display = "";
        setPushHint("");
      } else if (subCount > 0) {
        pushStatusChip.textContent = `이 기기 꺼짐 (다른 기기 ${subCount}대)`;
        pushStatusChip.className = "chip warn";
        pushEnableBtn.style.display = "";
        pushDisableBtn.style.display = "none";
        setPushHint(
          nativeMode
            ? "기존 웹 브라우저 등 다른 기기만 등록되어 있습니다. [🔔 푸시 켜기]를 눌러 이 안드로이드 앱을 등록하세요."
            : "같은 토큰의 다른 폰만 등록되어 있습니다. 이 폰에서도 [🔔 푸시 켜기]를 눌러 추가 등록하세요.",
        );
      } else {
        pushStatusChip.textContent = "꺼짐";
        pushStatusChip.className = "chip";
        pushEnableBtn.style.display = "";
        pushDisableBtn.style.display = "none";
        setPushHint("");
      }

      prefsBox.innerHTML = `
        <strong style="font-size:13px;">토큰별 알림 항목 설정 (${data.role === "pickup" ? "픽업 전용" : "관리자"})</strong>
        ${metas
          .map(
            (m) => `<label style="display:flex;align-items:flex-start;gap:8px;font-size:12px;cursor:pointer;">
              <input type="checkbox" class="pref-cat-chk" data-key="${escapeHtml(m.key)}" ${prefs.categories?.[m.key] ? "checked" : ""} />
              <span><b>${escapeHtml(m.label)}</b><br/><span style="color:rgb(var(--theme-muted));font-size:11px;">${escapeHtml(m.description)}</span></span>
            </label>`,
          )
          .join("")}
        <div style="border-top:1px solid rgb(var(--theme-line));padding-top:8px;display:flex;flex-direction:column;gap:6px;">
          <label style="display:flex;align-items:center;gap:6px;font-size:12px;font-weight:700;cursor:pointer;">
            <input type="checkbox" id="prefQuietEnabled" ${prefs.quiet_hours_enabled ? "checked" : ""} /> 야간 방해금지 (KST)
          </label>
          <div style="display:flex;align-items:center;gap:6px;">
            <input type="time" id="prefQuietStart" class="input" style="width:auto;" value="${escapeHtml(prefs.quiet_start || "23:00")}" />
            <span>~</span>
            <input type="time" id="prefQuietEnd" class="input" style="width:auto;" value="${escapeHtml(prefs.quiet_end || "08:00")}" />
          </div>
          <label style="display:flex;align-items:center;gap:6px;font-size:11px;color:rgb(var(--theme-muted));cursor:pointer;">
            <input type="checkbox" id="prefQuietUrgent" ${prefs.quiet_allow_urgent !== false ? "checked" : ""} /> 긴급 경고(세션 만료·이중판매)는 방해금지 중에도 수신
          </label>
          <button type="button" id="savePrefsBtn" class="btn btn-primary">알림 설정 저장</button>
        </div>
      `;

      prefsBox.querySelector("#savePrefsBtn")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          const categories = {};
          prefsBox.querySelectorAll(".pref-cat-chk").forEach((el) => {
            categories[el.dataset.key] = Boolean(el.checked);
          });
          await client.apiFetch("/api/push/preferences", {
            method: "POST",
            body: JSON.stringify({
              enabled: true,
              categories,
              quiet_hours_enabled: Boolean(prefsBox.querySelector("#prefQuietEnabled")?.checked),
              quiet_start: prefsBox.querySelector("#prefQuietStart")?.value || "23:00",
              quiet_end: prefsBox.querySelector("#prefQuietEnd")?.value || "08:00",
              quiet_allow_urgent: Boolean(prefsBox.querySelector("#prefQuietUrgent")?.checked),
            }),
          });
          showToast(toastHost, "알림 설정을 저장했습니다.");
        } catch (err) {
          showToast(toastHost, `알림 설정 저장 실패: ${err?.message || err}`, "error");
        } finally {
          btn.disabled = false;
        }
      });
    } catch (err) {
      prefsBox.innerHTML = `<div style="font-size:12px;color:rgb(var(--theme-muted));">알림 설정을 불러오지 못했습니다 (${escapeHtml(err.message)}).</div>`;
    }
  }

  const promptChoiceKey = `nnos_push_prompt_choice_${surface}`;
  const getPromptChoice = () => {
    try {
      return localStorage.getItem(promptChoiceKey) || "";
    } catch {
      return "";
    }
  };
  const setPromptChoice = (val) => {
    try {
      localStorage.setItem(promptChoiceKey, val);
    } catch {
      // Ignore storage errors.
    }
  };

  async function enablePushOnThisDevice() {
    if (pushEnableBtn) pushEnableBtn.disabled = true;
    setPushHint("이 기기의 푸시 알림을 등록하는 중...");
    try {
      if (isCapacitorNative() && getNativePushPlugin()) {
        nativeDisabledByUser = false;
        const plugin = await ensureNativePushChannelAndListeners();
        const permRes = await plugin.requestPermissions();
        if (permRes?.receive !== "granted") {
          const msg = "안드로이드 알림 권한이 허용되지 않았습니다. 폰 설정에서 99 OS 앱 알림을 켜주세요.";
          setPushHint(msg, true);
          showToast(toastHost, msg, { durationMs: 5500 });
          await refreshPushAndPrefs();
          return false;
        }
        if (pendingNativeFcmToken) {
          await registerNativeFcmTokenWithServer(pendingNativeFcmToken);
        }
        if (await isFcmSupportedApk()) {
          await plugin.register();
          const waitUntil = Date.now() + 2500;
          while (!localEndpoint && Date.now() < waitUntil) {
            await new Promise((r) => setTimeout(r, 200));
          }
        }
        setPromptChoice("allowed");
        showToast(toastHost, "안드로이드 네이티브 팝업 알림을 등록했습니다.");
        await refreshPushAndPrefs();
        return true;
      }
      if (
        !window.isSecureContext ||
        !("Notification" in window) ||
        !("serviceWorker" in navigator) ||
        !("PushManager" in window)
      ) {
        const msg = "이 환경에서는 백그라운드 푸시를 사용할 수 없습니다. HTTPS Chrome/Safari 또는 99 OS APK에서 설정해주세요.";
        setPushHint(msg, true);
        showToast(toastHost, msg);
        return false;
      }
      if (Notification.permission === "denied") {
        const msg = "이 폰의 알림 권한이 차단되어 있습니다. 폰 설정 → 앱 → Chrome 알림 허용 및 사이트 알림 허용 후 다시 누르세요.";
        setPushHint(msg, true);
        showToast(toastHost, msg, { durationMs: 5500 });
        await refreshPushAndPrefs();
        return false;
      }
      const perm = await Notification.requestPermission();
      if (perm !== "granted") {
        const msg = "알림 권한이 허용되지 않았습니다. 팝업에서 '허용'을 눌러주세요.";
        setPushHint(msg, true);
        showToast(toastHost, msg);
        await refreshPushAndPrefs();
        return false;
      }
      const reg = await getReadySwRegistration(6000);
      if (!reg) {
        const msg = "Service Worker 준비에 실패했습니다. 페이지를 새로고침 후 다시 시도해주세요.";
        setPushHint(msg, true);
        showToast(toastHost, msg, { durationMs: 5500 });
        return false;
      }
      swReg = reg;
      const { public_key: publicKey } = await client.apiFetch("/api/push/vapid-public-key");
      if (!publicKey) {
        const msg = "서버에 VAPID 키가 준비되지 않았습니다.";
        setPushHint(msg, true);
        showToast(toastHost, msg);
        return false;
      }
      const appKey = urlBase64ToUint8Array(publicKey);
      let sub = await reg.pushManager.getSubscription();
      if (!sub) {
        try {
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: appKey,
          });
        } catch {
          const stale = await reg.pushManager.getSubscription().catch(() => null);
          if (stale) await stale.unsubscribe().catch(() => {});
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: appKey,
          });
        }
      }
      localEndpoint = sub.endpoint || "";
      await client.apiFetch("/api/push/subscribe", {
        method: "POST",
        body: JSON.stringify({
          subscription: sub.toJSON(),
          device_label: detectDeviceLabel(),
        }),
      });
      setPromptChoice("allowed");
      setPushHint("");
      showToast(toastHost, "이 기기의 팝업 푸시 알림을 활성화했습니다.");
      await refreshPushAndPrefs();
      return true;
    } catch (err) {
      const msg = `푸시 등록 실패: ${err?.message || err}`;
      setPushHint(msg, true);
      showToast(toastHost, msg, { durationMs: 5500 });
      return false;
    } finally {
      if (pushEnableBtn) pushEnableBtn.disabled = false;
    }
  }

  pushEnableBtn?.addEventListener("click", () => {
    void enablePushOnThisDevice();
  });

  // Sync notification history silently when SW delivers a real OS notification
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.addEventListener("message", (event) => {
      const msg = event.data;
      if (msg && msg.type === "nnos_push_history_sync") {
        void refreshHistoryAndDevices();
      }
    });
  }

  // First-visit onboarding popup when user has never chosen Allow / Deny on this device
  async function maybeShowPushOnboardingPopup() {
    if (getPromptChoice()) return;
    if (!client.getToken || !client.getToken()) return;
    const nativeMode = isCapacitorNative() && Boolean(getNativePushPlugin());
    if (nativeMode) {
      const st = await getNativePushPlugin()?.checkPermissions?.().catch(() => null);
      if (st?.receive === "denied") return;
      if (st?.receive === "granted" && localEndpoint) {
        setPromptChoice("allowed");
        return;
      }
    } else {
      if (
        !window.isSecureContext ||
        !("Notification" in window) ||
        !("serviceWorker" in navigator) ||
        !("PushManager" in window)
      ) {
        return;
      }
      if (Notification.permission === "denied") return;
      const localSub = await getLocalSubscriptionSafe();
      if (localSub && Notification.permission === "granted") {
        setPromptChoice("allowed");
        return;
      }
    }
    if (document.getElementById("nnosPushOnboardModal")) return;
    const onboard = document.createElement("div");
    onboard.id = "nnosPushOnboardModal";
    onboard.className = "auth-overlay open";
    const desc =
      surface === "pickup"
        ? "새 판매완료 · 매장 픽업 대기 상품과 긴급 안내를 상단 팝업 알림으로 바로 받아보실 수 있어요."
        : "판매완료 · 세션 경고 · 운영 알림을 잠금화면과 상단 팝업 알림으로 바로 받아보실 수 있어요.";
    onboard.innerHTML = `
      <div class="auth-card" style="max-width:360px;text-align:center;gap:12px;">
        <div style="font-size:34px;line-height:1;">🔔</div>
        <strong style="font-size:17px;">실시간 팝업 알림을 켜시겠어요?</strong>
        <div style="font-size:13px;color:rgb(var(--theme-muted));line-height:1.5;">${desc}</div>
        <div style="display:flex;gap:8px;margin-top:4px;">
          <button type="button" id="pushOnboardDenyBtn" class="btn" style="flex:1;">허용 안 함</button>
          <button type="button" id="pushOnboardAllowBtn" class="btn btn-primary" style="flex:1.3;">🔔 알림 허용</button>
        </div>
      </div>
    `;
    const closeOnboard = () => onboard.remove();
    onboard.querySelector("#pushOnboardDenyBtn")?.addEventListener("click", () => {
      setPromptChoice("dismissed");
      closeOnboard();
    });
    onboard.querySelector("#pushOnboardAllowBtn")?.addEventListener("click", async (ev) => {
      const btn = ev.currentTarget;
      if (btn) btn.disabled = true;
      const ok = await enablePushOnThisDevice();
      if (ok) {
        closeOnboard();
      } else if (btn) {
        btn.disabled = false;
      }
    });
    document.body.appendChild(onboard);
  }

  if (isCapacitorNative() && getNativePushPlugin()) {
    void ensureNativePushChannelAndListeners().then(async (plugin) => {
      try {
        const status = await plugin?.checkPermissions?.();
        if (status?.receive === "granted" && (await isFcmSupportedApk())) {
          await plugin.register();
        }
      } catch {
        // Ignore startup check errors.
      }
    });
  }

  window.setTimeout(() => {
    void maybeShowPushOnboardingPopup();
  }, 900);

  pushDisableBtn?.addEventListener("click", async () => {
    try {
      if (isCapacitorNative()) {
        if (localEndpoint) {
          await client.apiFetch("/api/push/unsubscribe", {
            method: "POST",
            body: JSON.stringify({ endpoint: localEndpoint }),
          });
        }
        localEndpoint = "";
        nativeDisabledByUser = true;
        showToast(toastHost, "이 기기의 안드로이드 푸시 알림을 해제했습니다.");
        await refreshPushAndPrefs();
        return;
      }
      const reg = await getReadySwRegistration(4000);
      const sub = reg?.pushManager ? await reg.pushManager.getSubscription() : null;
      if (sub) {
        await client.apiFetch("/api/push/unsubscribe", {
          method: "POST",
          body: JSON.stringify({ endpoint: sub.endpoint }),
        });
        await sub.unsubscribe();
      }
      localEndpoint = "";
      showToast(toastHost, "백그라운드 푸시를 해제했습니다.");
      await refreshPushAndPrefs();
    } catch (err) {
      showToast(toastHost, `푸시 해제 실패: ${err.message}`);
    }
  });

  async function runPushTest(delaySeconds = 0, btn = pushTestBtn) {
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/push/test", {
        method: "POST",
        body: JSON.stringify(delaySeconds > 0 ? { delay_seconds: delaySeconds } : {}),
      });
      if (res.ok && res.scheduled) {
        showToast(
          toastHost,
          `${res.delay_seconds || delaySeconds}초 뒤 실제 OS 백그라운드 알림이 발송됩니다. 지금 홈 화면으로 나가거나 화면을 잠가보세요!`,
          { durationMs: 6500 },
        );
      } else if (res.ok) {
        showToast(toastHost, `실제 OS 푸시 발송 완료 (${res.sent || 1}대)`);
      } else {
        showToast(toastHost, res.error || "발송 실패", { durationMs: 5500 });
        if (res.stale_removed > 0) {
          await refreshPushAndPrefs();
        }
      }
    } catch (err) {
      showToast(toastHost, `테스트 실패: ${err.message}`, { durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  pushTestBtn?.addEventListener("click", () => {
    void runPushTest(0, pushTestBtn);
  });

  pushTestDelayBtn?.addEventListener("click", () => {
    void runPushTest(5, pushTestDelayBtn);
  });

  if (pushClearAllBtn && surface === "admin") {
    pushClearAllBtn.style.display = "";
    pushClearAllBtn.addEventListener("click", async () => {
      if (
        !window.confirm(
          "모든 토큰·기기의 기존 푸시 구독을 전부 해제할까요?\n해제 후 필요한 기기에서만 [🔔 푸시 켜기]를 다시 누르시면 됩니다.",
        )
      ) {
        return;
      }
      pushClearAllBtn.disabled = true;
      try {
        const res = await client.apiFetch("/api/push/subscriptions/clear-all", {
          method: "POST",
          body: JSON.stringify({}),
        });
        localEndpoint = "";
        if (isCapacitorNative()) nativeDisabledByUser = true;
        showToast(toastHost, `전체 기기 푸시 구독 ${Number(res.removed || 0)}건을 모두 초기화했습니다.`, {
          durationMs: 5500,
        });
        await refreshPushAndPrefs();
      } catch (err) {
        showToast(toastHost, `전체 초기화 실패: ${err?.message || err}`, { durationMs: 5000 });
      } finally {
        pushClearAllBtn.disabled = false;
      }
    });
  }

  hudBtn?.addEventListener("click", () => {
    modal.classList.add("open");
    pushOverlay("notif-modal", () => closeNotifModal(true));
    void refreshPushAndPrefs();
  });

  // Browser-only PWA Install Button & Floating Popup (completely hidden inside installed Web App)
  const isStandalone = () =>
    isCapacitorNative() ||
    window.matchMedia("(display-mode: standalone)").matches ||
    window.navigator.standalone === true;

  const ua = navigator.userAgent || "";
  if (installBtn) {
    installBtn.style.display = "none";
  }
  document.getElementById("pwaInstallBanner")?.remove();

  return {
    recordNotification: (text) => {
      const now = new Date(Date.now() + 9 * 3600 * 1000);
      const time = now.toISOString().slice(11, 19);
      history.unshift({ text, time });
      if (history.length > 40) history.pop();
    },
    openSettings: () => {
      modal.classList.add("open");
      void refreshPushAndPrefs();
    },
  };
}
