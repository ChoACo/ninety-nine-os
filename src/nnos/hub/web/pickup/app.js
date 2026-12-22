/**
 * Ninety-Nine OS Store Pickup Floor App v4.1 — Thin Modular Entry Point.
 */
import { escapeHtml } from "/shared/api.js?v=341";
import { initBackNav } from "/shared/backnav.js";
import { enforceApkOrAllowedIpGate } from "/shared/access_gate.js?v=341";
import { openQrScanner } from "/shared/qr_scanner.js?v=341";
import { attachPullToRefresh } from "/shared/gestures.js?v=341";
import { showToast } from "/shared/hud.js";

import {
  authForm,
  authOverlay,
  authTokenInput,
  client,
  haptic,
  hooks,
  hud,
  openAuth,
  pwaNotif,
  state,
  storeLabel,
  storeTabsEl,
  syncViewModeButtons,
  syncWakeLock,
  toastHost,
  updateScopeKpi,
  VIEW_MODE_KEY,
  wakeLockBtn,
} from "./core/context.js?v=341";
import {
  bindOfflineQueueListeners,
  enqueueOfflineToggle,
  flushOfflineQueue,
  syncOfflineQueueBadge,
} from "./modules/offline_queue.js?v=341";
import {
  batchTogglePickup,
  cancelSale,
  loadPickup,
  renderList,
  schedulePickupReload,
  togglePickup,
} from "./modules/pickup_actions.js?v=341";
import {
  checkDamineUnconfirmedQueue,
  mountConsolidatedSessionIfAllowed,
  refreshActiveSessionOrPickup,
  refreshConsolidatedIfActive,
  refreshUnconfirmedIfActive,
  switchPickupSession,
  teardownConsolidatedSession,
} from "./modules/sessions.js?v=341";

hooks.loadPickup = loadPickup;
hooks.renderList = renderList;
hooks.syncOfflineQueueBadge = syncOfflineQueueBadge;
hooks.enqueueOfflineToggle = enqueueOfflineToggle;
hooks.flushOfflineQueue = flushOfflineQueue;
hooks.togglePickup = togglePickup;
hooks.cancelSale = cancelSale;
hooks.batchTogglePickup = batchTogglePickup;
hooks.schedulePickupReload = schedulePickupReload;
hooks.checkDamineUnconfirmedQueue = checkDamineUnconfirmedQueue;
hooks.switchPickupSession = switchPickupSession;
hooks.refreshActiveSessionOrPickup = refreshActiveSessionOrPickup;
hooks.mountConsolidatedSessionIfAllowed = mountConsolidatedSessionIfAllowed;
hooks.teardownConsolidatedSession = teardownConsolidatedSession;

wakeLockBtn?.addEventListener("click", () => {
  state.wakeLockEnabled = !state.wakeLockEnabled;
  void syncWakeLock();
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.wakeLockEnabled) {
    void syncWakeLock();
  }
});
bindOfflineQueueListeners();

let pickupSearchTimer = null;

function renderStoreTabs() {
  if (state.stores.length <= 1) {
    storeTabsEl.style.display = "none";
    return;
  }
  storeTabsEl.style.display = "inline-flex";
  storeTabsEl.innerHTML = state.stores
    .map(
      (sid) =>
        `<button type="button" class="store-tab ${sid === state.activeStore ? "active" : ""}" data-store="${escapeHtml(sid)}">${escapeHtml(storeLabel(sid))}</button>`,
    )
    .join("");
  storeTabsEl.querySelectorAll(".store-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeStore = btn.dataset.store;
      renderStoreTabs();
      updateScopeKpi();
      void loadPickup();
    });
  });
}

async function bootstrap(gatePromise = null) {
  syncViewModeButtons();
  syncOfflineQueueBadge();
  client.captureUrlToken();
  const gateOk = await (gatePromise ?? Promise.resolve(true));
  if (!gateOk) return;
  if (!client.getToken()) {
    openAuth();
    return;
  }
  try {
    const [me, storeRes] = await Promise.all([
      client.whoami(),
      client.apiFetch("/api/stores"),
    ]);
    state.stores = storeRes.stores || [];
    if (!state.stores.length) {
      openAuth("접근 가능한 매장이 없습니다. 관리자에게 토큰 권한을 확인하세요.");
      return;
    }
    let handoffStore = "";
    try {
      handoffStore = (localStorage.getItem("nnos_handoff_store") || "").trim();
      if (handoffStore) localStorage.removeItem("nnos_handoff_store");
    } catch {
      // Ignore storage errors.
    }
    state.activeStore =
      handoffStore && state.stores.includes(handoffStore) ? handoffStore : state.stores[0];
    const scopeText =
      me.store_scope === "all" || state.stores.length > 1
        ? "전체 매장"
        : storeLabel(state.stores[0]);
    hud.setRoleBadge(me.label || `${scopeText} 픽업`, "pickup");
    updateScopeKpi();
    authOverlay.classList.remove("open");
    state.whoami = me;
    mountConsolidatedSessionIfAllowed(me);
    void checkDamineUnconfirmedQueue({ allowPopup: true, force: true });
    renderStoreTabs();
    void loadPickup();
    state.sse?.close();
    const handlePickupSessionExpired = (msg) => {
      if (state.sse) {
        try {
          state.sse.close();
        } catch {
          // Ignore close errors.
        }
        state.sse = null;
      }
      hud.setStatus("err", "미인증");
      openAuth(msg);
    };
    state.sse = client.connectSse({
      onStatus: (lvl, txt) => hud.setStatus(lvl, txt),
      onAuthError: (msg) => handlePickupSessionExpired(msg),
      onEvent: (evt, data) => {
        if (evt === "damine_unconfirmed_winner_alert") {
          void checkDamineUnconfirmedQueue({ allowPopup: true, force: true });
          refreshUnconfirmedIfActive();
          return;
        }
        if (evt === "custom_alert") {
          const pl = data?.payload || data || {};
          const target = String(pl.target_token_id || "all_pickup");
          const myTid = String(state.whoami?.token_id || "");
          if (target === "all_pickup" || (myTid && target === myTid)) {
            const title = String(pl.title || "매장 안내");
            const msg = String(pl.body || "");
            haptic([120, 60, 120]);
            showToast(toastHost, `📢 ${title}: ${msg}`, { durationMs: 8000 });
            pwaNotif.recordNotification(`${title}: ${msg}`);
          }
          return;
        }
        if (
          evt === "ledger_changed" ||
          evt === "pickup_updated" ||
          evt === "sale_confirmed" ||
          evt === "band_sold_detected" ||
          evt === "bunjang_sold_detected" ||
          evt === "band_posts_synced"
        ) {
          const evSid = String(data?.store_id || "");
          if (evSid && evSid !== "all" && state.activeStore && evSid !== state.activeStore) {
            return;
          }
          pwaNotif.recordNotification("새 매장 픽업 목록이 갱신되었습니다.");
          if (state.activeStore) {
            client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
          }
          client.invalidateCache("/api/consolidated/");
          if (!refreshConsolidatedIfActive()) {
            schedulePickupReload(350);
          }
        }
      },
    });
  } catch (err) {
    openAuth(err.status === 401 ? "유효하지 않은 토큰입니다. 다시 입력하세요." : err.message);
  }
}

document.querySelectorAll("[data-ch]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.channel = btn.dataset.ch;
    document.querySelectorAll("[data-ch]").forEach((b) => b.classList.toggle("active", b === btn));
    updateScopeKpi();
    haptic(14);
    void loadPickup();
  });
});
document.querySelectorAll("[data-status]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.statusFilter = btn.dataset.status;
    document.querySelectorAll("[data-status]").forEach((b) => b.classList.toggle("active", b === btn));
    renderList();
  });
});
document.querySelectorAll("[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.viewMode = btn.dataset.view === "compact" ? "compact" : "card";
    try {
      localStorage.setItem(VIEW_MODE_KEY, state.viewMode);
    } catch {
      // Ignore storage errors.
    }
    syncViewModeButtons();
    renderList();
  });
});
document.getElementById("periodSelect")?.addEventListener("change", (e) => {
  state.period = e.target.value;
  state.selectedDate = "";
  state.customDate = "";
  void loadPickup();
});
document.getElementById("searchInput")?.addEventListener("input", (e) => {
  state.query = e.target.value;
  if (pickupSearchTimer) clearTimeout(pickupSearchTimer);
  pickupSearchTimer = window.setTimeout(() => {
    pickupSearchTimer = null;
    renderList();
  }, 120);
});
document.getElementById("refreshBtn")?.addEventListener("click", () => {
  if (!refreshConsolidatedIfActive() && !refreshUnconfirmedIfActive()) {
    void loadPickup();
    void checkDamineUnconfirmedQueue({ allowPopup: false, force: true });
  }
});
document.getElementById("logoutBtn")?.addEventListener("click", () => {
  if (!window.confirm("현재 기기에서 픽업 토큰을 로그아웃할까요?")) return;
  if (state.sse) {
    try {
      state.sse.close();
    } catch {
      // Ignore close errors.
    }
    state.sse = null;
  }
  teardownConsolidatedSession();
  client.setToken("");
  hud.setStatus("err", "미인증");
  openAuth("로그아웃되었습니다. 새 픽업 토큰을 입력하세요.");
});
authForm?.addEventListener("submit", async (e) => {
  e.preventDefault();
  client.setToken(authTokenInput.value);
  authTokenInput.value = "";
  await bootstrap();
});
document.getElementById("authScanQrBtn")?.addEventListener("click", () => {
  openQrScanner({
    toastHost,
    onDetected: async (token) => {
      client.setToken(token);
      if (authTokenInput) authTokenInput.value = "";
      await bootstrap();
      void enforceApkOrAllowedIpGate();
    },
  });
});

const gatePromise = enforceApkOrAllowedIpGate();
initBackNav({ toastHost });
attachPullToRefresh(document.querySelector(".page-body"), () =>
  refreshActiveSessionOrPickup(),
);

export function showShipmentHoldBanner(detail = "결제 취소/환불이 감지되었습니다. 출고를 즉시 보류하세요.") {
  const existing = document.getElementById("shipmentHoldBanner");
  if (existing) {
    existing.textContent = `🚨 [출고 보류] ${detail}`;
    return;
  }
  const banner = document.createElement("div");
  banner.id = "shipmentHoldBanner";
  banner.setAttribute("role", "alert");
  banner.style.cssText =
    "background:#b91c1c;color:#fff;padding:10px 14px;font-weight:700;font-size:13px;text-align:center;";
  banner.textContent = `🚨 [출고 보류] ${detail}`;
  document.body.prepend(banner);
}

void bootstrap(gatePromise);
void gatePromise.then((allowed) => {
  if (!allowed) return;
  const curUrl = new URL(window.location.href);
  if (curUrl.searchParams.get("auto_qr") === "1") {
    curUrl.searchParams.delete("auto_qr");
    window.history.replaceState({}, "", curUrl.pathname + curUrl.search + curUrl.hash);
    setTimeout(() => document.getElementById("authScanQrBtn")?.click(), 120);
  }
});
