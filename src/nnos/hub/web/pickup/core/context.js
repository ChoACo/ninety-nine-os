/**
 * Store Pickup Floor App v4.1 — Shared runtime context, state, DOM refs, and UI singletons.
 */
import {
  createHubClient,
  photoOrigUrls,
  photoThumbUrl,
} from "/shared/api.js?v=331";
import { initHudBar, showToast } from "/shared/hud.js";
import { createLightbox } from "/shared/lightbox.js";
import { initPwaAndNotifications } from "/shared/pwa.js?v=331";
import { createBottomSheet } from "/shared/sheet.js";
import { initTheme } from "/shared/theme.js";

export const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};
export const VIEW_MODE_KEY = "nnos_pickup_view_mode";
export const OFFLINE_QUEUE_KEY = "nnos_pickup_offline_queue_v1";

export const client = createHubClient("pickup");
export const themeCtrl = initTheme("pickup", "light");
export const lightbox = createLightbox();
export const sheet = createBottomSheet();
export const toastHost = document.getElementById("toastHost");
export const pwaNotif = initPwaAndNotifications({
  client,
  surface: "pickup",
  hudBtn: document.getElementById("notifOpenBtn"),
  installBtn: document.getElementById("installAppBtn"),
  toastHost,
});
export const hud = initHudBar({
  dotEl: document.getElementById("hudDot"),
  statusEl: document.getElementById("hudStatus"),
  roleEl: document.getElementById("hudRole"),
  clockEl: document.getElementById("hudClock"),
  themeBtn: document.getElementById("themeToggleBtn"),
  themeCtrl,
  offlineBannerEl: document.getElementById("offlineBanner"),
});

export function loadSavedViewMode() {
  try {
    return localStorage.getItem(VIEW_MODE_KEY) === "compact" ? "compact" : "card";
  } catch {
    return "card";
  }
}

export const state = {
  stores: [],
  activeStore: "",
  channel: "band",
  period: "7d",
  selectedDate: "",
  customDate: "",
  statusFilter: "pending",
  viewMode: loadSavedViewMode(),
  sessionMode: "pickup",
  canAccessConsolidated: false,
  query: "",
  items: [],
  carouselIndexMap: new Map(),
  comboCount: 0,
  lastComboAt: 0,
  lastPct: 0,
  sse: null,
  wakeLockEnabled: false,
  wakeSentinel: null,
};

export const authOverlay = document.getElementById("authOverlay");
export const authForm = document.getElementById("authForm");
export const authTokenInput = document.getElementById("authTokenInput");
export const authMsg = document.getElementById("authMsg");
export const storeTabsEl = document.getElementById("storeTabs");
export const pickupListEl = document.getElementById("pickupList");
export const wakeLockBtn = document.getElementById("wakeLockBtn");
export const offlineQueueBadge = document.getElementById("offlineQueueBadge");

export const hooks = {
  loadPickup: async () => {},
  renderList: () => {},
  syncOfflineQueueBadge: () => {},
  enqueueOfflineToggle: () => {},
  flushOfflineQueue: async () => {},
  togglePickup: async () => {},
  batchTogglePickup: async () => {},
  schedulePickupReload: () => {},
  checkDamineUnconfirmedQueue: async () => {},
  switchPickupSession: async () => {},
  mountConsolidatedSessionIfAllowed: () => {},
  teardownConsolidatedSession: () => {},
};

export function storeLabel(id) {
  return STORE_LABELS[id] || id;
}

export function channelMeta(code) {
  const c = String(code || "band").toLowerCase();
  if (c === "bunjang") return { icon: "⚡", label: "번장", full: "번개장터", cls: "warn" };
  if (c === "karrot") return { icon: "🥕", label: "당근", full: "당근마켓", cls: "warn" };
  if (c === "offline") return { icon: "🏪", label: "매장", full: "매장 판매", cls: "ok" };
  if (c === "direct") return { icon: "🤝", label: "직거래", full: "직거래", cls: "ok" };
  if (c === "all") return { icon: "📦", label: "전체", full: "전체 채널", cls: "sky" };
  return { icon: "📢", label: "밴드", full: "네이버밴드", cls: "emerald" };
}

export function updateScopeKpi() {
  const el = document.getElementById("kpiScope");
  if (!el) return;
  const sName = state.activeStore ? storeLabel(state.activeStore) : "전체 매장";
  const ch = channelMeta(state.channel);
  el.textContent = `${sName} · ${ch.label}`;
}

export function buyerLabel(it) {
  return String(it?.buyer_nickname || it?.buyer_name || "").trim() || "구매자 미상";
}

export function haptic(ms = 24) {
  try {
    navigator.vibrate?.(ms);
  } catch {
    // Ignore unsupported vibration (or OS silent mode).
  }
}

export function getCardPhotoUrls(item) {
  const photos = Array.isArray(item?.photos) ? item.photos : [];
  const list = photos
    .map((entry) => {
      if (typeof entry === "string") return client.withTokenUrl(entry);
      if (entry && typeof entry === "object") {
        return client.withTokenUrl(entry.thumb_url || entry.orig_url || entry.url || "");
      }
      return "";
    })
    .filter(Boolean);
  if (!list.length) {
    const fallback = photoThumbUrl(item, client);
    if (fallback) list.push(fallback);
  }
  return list;
}

export function openAuth(msg = "") {
  if (msg) authMsg.textContent = msg;
  authOverlay.classList.add("open");
  authTokenInput.focus();
}

export async function syncWakeLock() {
  if (!("wakeLock" in navigator)) {
    if (wakeLockBtn) wakeLockBtn.style.display = "none";
    return;
  }
  if (!state.wakeLockEnabled) {
    if (state.wakeSentinel) {
      try {
        await state.wakeSentinel.release();
      } catch {
        // Ignore release errors.
      }
      state.wakeSentinel = null;
    }
    if (wakeLockBtn) {
      wakeLockBtn.innerHTML = `<span aria-hidden="true">💡</span><span class="hud-btn-label">화면유지 꺼짐</span>`;
    }
    return;
  }
  try {
    state.wakeSentinel = await navigator.wakeLock.request("screen");
    if (wakeLockBtn) {
      wakeLockBtn.innerHTML = `<span aria-hidden="true">🔆</span><span class="hud-btn-label">화면유지 켜짐</span>`;
    }
  } catch {
    state.wakeLockEnabled = false;
    if (wakeLockBtn) {
      wakeLockBtn.innerHTML = `<span aria-hidden="true">💡</span><span class="hud-btn-label">화면유지 꺼짐</span>`;
    }
    showToast(toastHost, "이 브라우저에서는 화면 꺼짐 방지를 사용할 수 없습니다.");
  }
}

export function syncViewModeButtons() {
  document.querySelectorAll("[data-view]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.viewMode);
  });
}

export { photoOrigUrls, photoThumbUrl };
