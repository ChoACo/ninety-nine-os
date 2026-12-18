/**
 * Admin Command Center v3 — Shared runtime context, state, and UI singletons.
 */
import { createHubClient } from "/shared/api.js?v=208";
import { initHudBar } from "/shared/hud.js";
import { createLightbox } from "/shared/lightbox.js";
import { initPwaAndNotifications } from "/shared/pwa.js?v=219";
import { createBottomSheet } from "/shared/sheet.js";
import { initTheme } from "/shared/theme.js";

export const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};

export const client = createHubClient("admin");
export const themeCtrl = initTheme("admin", "dark");
export const lightbox = createLightbox();
export const sheet = createBottomSheet();
export const pwaNotif = initPwaAndNotifications({
  client,
  surface: "admin",
  hudBtn: document.getElementById("notifOpenBtn"),
  installBtn: document.getElementById("installAppBtn"),
  toastHost: document.getElementById("toastHost"),
});
export const toastHost = document.getElementById("toastHost");
export const hud = initHudBar({
  dotEl: document.getElementById("hudDot"),
  statusEl: document.getElementById("hudStatus"),
  roleEl: document.getElementById("hudRole"),
  jobEl: document.getElementById("hudJob"),
  clockEl: document.getElementById("hudClock"),
  countdownEl: document.getElementById("hudCountdown"),
  themeBtn: document.getElementById("themeToggleBtn"),
  themeCtrl,
  offlineBannerEl: document.getElementById("offlineBanner"),
});

export const state = {
  stores: [],
  activeStore: "ninety_nine",
  activeTab: "control",
  navSeq: 0,
  tabAbort: null,
  tabLastFetchedAt: {},
  tabRenderedStore: {},
  sseRefreshTimer: null,
  liveOpsDebounceTimer: null,
  bandSubTab: "active",
  bandQuery: "",
  sse: null,
  rotSelected: new Set(),
  rotQuery: "",
  rotPriceBand: "all",
  bandScanJob: null,
  rotPublishJob: null,
  qrUrl: "",
  liveOpsTimer: null,
};

export const authOverlay = document.getElementById("authOverlay");
export const authForm = document.getElementById("authForm");
export const authTokenInput = document.getElementById("authTokenInput");
export const authMsg = document.getElementById("authMsg");
export const storeTabsEl = document.getElementById("storeTabs");

export const hooks = {
  refreshActiveTab: async () => {},
  switchTab: () => {},
};

export function storeLabel(id) {
  return STORE_LABELS[id] || id;
}

export function openAuth(msg = "") {
  if (msg) authMsg.textContent = msg;
  authOverlay.classList.add("open");
  authTokenInput.focus();
}

export function closeAuth() {
  authOverlay.classList.remove("open");
}
