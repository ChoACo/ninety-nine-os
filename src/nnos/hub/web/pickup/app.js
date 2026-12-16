/**
 * Ninety-Nine OS Store Pickup Floor App v4.1 (PR-129)
 * - Real buyer_nickname binding + brand/size/SKU tags
 * - Bidirectional infinite-loop photo swipe carousel on Large Cards
 * - Dopamine progress bar (animated stripe, combo streak, confetti burst, milestones)
 * - Floating bottom-center Band/Bunjang channel switcher pill
 * - Native Back-button stack & double-back-to-exit guard
 * - Browser-only PWA install button & popup (hidden in installed Web App)
 */

import {
  createHubClient,
  escapeHtml,
  formatKrw,
  photoOrigUrls,
  photoThumbUrl,
} from "/shared/api.js";
import { initBackNav } from "/shared/backnav.js";
import { enforceApkOrAllowedIpGate } from "/shared/access_gate.js";
import { openQrScanner } from "/shared/qr_scanner.js";
import { attachPullToRefresh, renderSkeletonCards } from "/shared/gestures.js?v=167";
import { initHudBar, showToast } from "/shared/hud.js";
import { createLightbox } from "/shared/lightbox.js";
import { initPwaAndNotifications } from "/shared/pwa.js";
import { createBottomSheet } from "/shared/sheet.js";
import { initTheme } from "/shared/theme.js";

const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};
const VIEW_MODE_KEY = "nnos_pickup_view_mode";
const OFFLINE_QUEUE_KEY = "nnos_pickup_offline_queue_v1";

const client = createHubClient("pickup");
const themeCtrl = initTheme("pickup", "light");
const lightbox = createLightbox();
const sheet = createBottomSheet();
const toastHost = document.getElementById("toastHost");
const pwaNotif = initPwaAndNotifications({
  client,
  surface: "pickup",
  hudBtn: document.getElementById("notifOpenBtn"),
  installBtn: document.getElementById("installAppBtn"),
  toastHost,
});
const hud = initHudBar({
  dotEl: document.getElementById("hudDot"),
  statusEl: document.getElementById("hudStatus"),
  roleEl: document.getElementById("hudRole"),
  clockEl: document.getElementById("hudClock"),
  themeBtn: document.getElementById("themeToggleBtn"),
  themeCtrl,
  offlineBannerEl: document.getElementById("offlineBanner"),
});

function loadSavedViewMode() {
  try {
    return localStorage.getItem(VIEW_MODE_KEY) === "compact" ? "compact" : "card";
  } catch {
    return "card";
  }
}

function readOfflineQueue() {
  try {
    const raw = JSON.parse(localStorage.getItem(OFFLINE_QUEUE_KEY) || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch {
    return [];
  }
}

function writeOfflineQueue(entries) {
  try {
    localStorage.setItem(OFFLINE_QUEUE_KEY, JSON.stringify(entries));
  } catch {
    // Ignore storage quota errors.
  }
  syncOfflineQueueBadge();
}

const state = {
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

const authOverlay = document.getElementById("authOverlay");
const authForm = document.getElementById("authForm");
const authTokenInput = document.getElementById("authTokenInput");
const authMsg = document.getElementById("authMsg");
const storeTabsEl = document.getElementById("storeTabs");
const pickupListEl = document.getElementById("pickupList");
const wakeLockBtn = document.getElementById("wakeLockBtn");
const offlineQueueBadge = document.getElementById("offlineQueueBadge");

function storeLabel(id) {
  return STORE_LABELS[id] || id;
}

function channelMeta(code) {
  const c = String(code || "band").toLowerCase();
  if (c === "bunjang") return { icon: "⚡", label: "번장", full: "번개장터", cls: "warn" };
  if (c === "karrot") return { icon: "🥕", label: "당근", full: "당근마켓", cls: "warn" };
  if (c === "offline") return { icon: "🏪", label: "매장", full: "매장 판매", cls: "ok" };
  if (c === "direct") return { icon: "🤝", label: "직거래", full: "직거래", cls: "ok" };
  if (c === "all") return { icon: "📦", label: "전체", full: "전체 채널", cls: "sky" };
  return { icon: "📢", label: "밴드", full: "네이버밴드", cls: "emerald" };
}

function updateScopeKpi() {
  const el = document.getElementById("kpiScope");
  if (!el) return;
  const sName = state.activeStore ? storeLabel(state.activeStore) : "전체 매장";
  const ch = channelMeta(state.channel);
  el.textContent = `${sName} · ${ch.label}`;
}

function buyerLabel(it) {
  return String(it?.buyer_nickname || it?.buyer_name || "").trim() || "구매자 미상";
}

function haptic(ms = 24) {
  try {
    navigator.vibrate?.(ms);
  } catch {
    // Ignore unsupported vibration (or OS silent mode).
  }
}

function getCardPhotoUrls(item) {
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

function syncOfflineQueueBadge() {
  if (!offlineQueueBadge) return;
  const count = readOfflineQueue().length;
  offlineQueueBadge.style.display = count > 0 ? "" : "none";
  offlineQueueBadge.textContent = `미전송 ${count}건`;
}

function enqueueOfflineToggle(entry) {
  const queue = readOfflineQueue().filter(
    (q) => !(q.store_id === entry.store_id && q.item_key === entry.item_key),
  );
  queue.push({ ...entry, queued_at: Date.now() });
  writeOfflineQueue(queue);
}

async function flushOfflineQueue() {
  const queue = readOfflineQueue();
  if (!queue.length || !navigator.onLine) return;
  const remaining = [];
  let flushed = 0;
  for (const job of queue) {
    try {
      await client.apiFetch(`/api/stores/${encodeURIComponent(job.store_id)}/pickup/toggle`, {
        method: "POST",
        body: JSON.stringify({
          channel_code: job.channel_code,
          item_key: job.item_key,
          picked_up: job.picked_up,
        }),
      });
      flushed += 1;
    } catch {
      remaining.push(job);
    }
  }
  writeOfflineQueue(remaining);
  if (flushed > 0) {
    showToast(toastHost, `오프라인 대기 픽업 ${flushed}건을 서버에 자동 반영했습니다.`);
  }
}

window.addEventListener("online", () => {
  void flushOfflineQueue().then(() => loadPickup());
});

function openAuth(msg = "") {
  if (msg) authMsg.textContent = msg;
  authOverlay.classList.add("open");
  authTokenInput.focus();
}

async function syncWakeLock() {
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

wakeLockBtn?.addEventListener("click", () => {
  state.wakeLockEnabled = !state.wakeLockEnabled;
  void syncWakeLock();
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.wakeLockEnabled) {
    void syncWakeLock();
  }
});

function syncViewModeButtons() {
  document.querySelectorAll("[data-view]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.viewMode);
  });
}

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

function triggerProgressCelebration(pct, isMilestone = false) {
  const wrap = document.getElementById("pickupProgressWrap");
  const burstHost = document.getElementById("progressBurstHost");
  if (wrap) {
    wrap.classList.remove("milestone-glow");
    void wrap.offsetWidth;
    wrap.classList.add("milestone-glow");
    window.setTimeout(() => wrap.classList.remove("milestone-glow"), 900);
  }
  if (!burstHost) return;
  const colors = ["#10b981", "#34d399", "#f59e0b", "#38bdf8", "#f43f5e", "#a855f7"];
  const count = isMilestone ? 18 : 10;
  const originX = Math.max(8, Math.min(92, pct));
  for (let i = 0; i < count; i += 1) {
    const dot = document.createElement("span");
    dot.className = "confetti-dot";
    dot.style.left = `${originX}%`;
    dot.style.top = "60%";
    dot.style.background = colors[i % colors.length];
    const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.4;
    const dist = (isMilestone ? 48 : 28) + Math.random() * 28;
    dot.style.setProperty("--dx", `${Math.round(Math.cos(angle) * dist)}px`);
    dot.style.setProperty("--dy", `${Math.round(Math.sin(angle) * dist - 14)}px`);
    burstHost.appendChild(dot);
    window.setTimeout(() => dot.remove(), 760);
  }
}

function bumpComboStreak(addedCount = 1) {
  const now = Date.now();
  if (now - state.lastComboAt > 45000) {
    state.comboCount = 0;
  }
  state.comboCount += addedCount;
  state.lastComboAt = now;
  const badge = document.getElementById("comboBadge");
  if (badge) {
    if (state.comboCount >= 2) {
      const icon = state.comboCount >= 10 ? "👑" : state.comboCount >= 5 ? "⚡" : "🔥";
      badge.textContent = `${icon} ${state.comboCount}연속!`;
      badge.style.display = "inline-flex";
      badge.style.animation = "none";
      void badge.offsetWidth;
      badge.style.animation = "";
    } else {
      badge.style.display = "none";
    }
  }
}

function openItemDetailSheet(item) {
  if (!item) return;
  const origUrls = photoOrigUrls(item, client);
  const picked = Boolean(item.picked_up);
  const buyer = buyerLabel(item);
  const chCode = item.channel_code || state.channel;
  const chInfo = channelMeta(chCode);
  const chLabel = `${chInfo.icon} ${chInfo.full}`;
  const galleryHtml = origUrls.length
    ? `<div class="pickup-gallery-strip">${origUrls
        .map(
          (url, i) => `<button type="button" class="sheet-gallery-thumb" data-gidx="${i}">
            <img src="${escapeHtml(url)}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" />
          </button>`,
        )
        .join("")}</div>`
    : `<div style="padding:20px;text-align:center;color:rgb(var(--theme-muted));background:rgb(var(--theme-surface));border-radius:12px;">등록된 사진이 없습니다.</div>`;

  const bodyHtml = `
    <div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">구매자</span><div style="font-weight:800;margin-top:2px;">@${escapeHtml(buyer)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매가</span><div style="font-weight:800;margin-top:2px;font-variant-numeric:tabular-nums;">${formatKrw(item.sold_price_krw)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매 채널</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(chLabel)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매 일시</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(String(item.sold_at || "-").replace("T", " ").slice(0, 16))}</div></div>
        ${item.sku_code ? `<div><span style="color:rgb(var(--theme-muted));">SKU</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(item.sku_code)}</div></div>` : ""}
        ${item.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(item.brand)}</div></div>` : ""}
        ${item.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(item.size)}</div></div>` : ""}
      </div>
    </div>
  `;

  const footerHtml = `
    <button type="button" id="sheetTogglePickupBtn" class="btn ${picked ? "" : "btn-emerald"}" style="flex:1;height:44px;font-size:14px;">
      ${picked ? "↩ 픽업 대기로 되돌리기" : "✓ 픽업 완료 처리"}
    </button>
    ${origUrls.length ? `<button type="button" id="sheetZoomAllBtn" class="btn" style="height:44px;">🔍 사진 확대 (${origUrls.length})</button>` : ""}
  `;

  sheet.open({
    title: item.title || item.item_key,
    subtitle: `${storeLabel(state.activeStore)} · ${picked ? "픽업 완료" : "픽업 대기"}`,
    html: bodyHtml,
    footerHtml,
    onMount: ({ bodyEl, footerEl, close }) => {
      bodyEl.querySelectorAll(".sheet-gallery-thumb").forEach((btn) => {
        btn.addEventListener("click", () => {
          lightbox.open(origUrls, `${item.title || ""} · @${buyer}`, Number(btn.dataset.gidx || 0));
        });
      });
      footerEl.querySelector("#sheetZoomAllBtn")?.addEventListener("click", () => {
        lightbox.open(origUrls, `${item.title || ""} · @${buyer}`, 0);
      });
      footerEl.querySelector("#sheetTogglePickupBtn")?.addEventListener("click", async () => {
        close(false);
        await togglePickup(item.channel_code || state.channel, item.item_key, !picked);
      });
    },
  });
}

function buildCompactCardHtml(it, idx) {
  const photos = getCardPhotoUrls(it);
  const thumbUrl = photos[0] || "";
  const picked = Boolean(it.picked_up);
  const buyer = buyerLabel(it);
  const photoCountBadge =
    photos.length > 1 ? `<span class="photo-count-pill">+${photos.length - 1}</span>` : "";
  return `<article class="card" style="display:flex;gap:12px;align-items:center;margin:0;${picked ? "opacity:0.74;" : ""}">
    <button type="button" class="photo-open-btn" data-idx="${idx}" style="position:relative;padding:0;border:none;background:none;cursor:pointer;flex-shrink:0;" aria-label="사진 확대 보기">
      ${
        thumbUrl
          ? `<img class="pickup-thumb" src="${escapeHtml(thumbUrl)}" alt="" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" style="width:76px;height:76px;object-fit:cover;border-radius:10px;border:1px solid rgb(var(--theme-line));display:block;" />${photoCountBadge}`
          : `<div style="width:76px;height:76px;border-radius:10px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:22px;">🧥</div>`
      }
    </button>
    <div class="detail-open-hit" data-idx="${idx}" style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;cursor:pointer;">
      <div style="font-weight:800;font-size:13px;line-height:1.3;">${escapeHtml(it.title || it.item_key)}</div>
      <div style="font-size:12px;color:rgb(var(--theme-muted));">@${escapeHtml(buyer)} · <strong style="color:rgb(var(--theme-ink));font-variant-numeric:tabular-nums;">${formatKrw(it.sold_price_krw)}</strong></div>
      <div style="display:flex;align-items:center;gap:6px;margin-top:4px;flex-wrap:wrap;">
        <button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn"
          data-ch="${escapeHtml(it.channel_code || state.channel)}"
          data-key="${escapeHtml(it.item_key)}"
          data-next="${picked ? "0" : "1"}">
          ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
        </button>
        ${(() => {
          const cm = channelMeta(it.channel_code || state.channel);
          return `<span class="chip ${cm.cls}">${cm.icon} ${escapeHtml(cm.label)}</span>`;
        })()}
        ${it.sku_code ? `<span class="chip sky" style="font-family:var(--font-mono);">${escapeHtml(it.sku_code)}</span>` : ""}
      </div>
    </div>
  </article>`;
}

function buildLargeCardHtml(it, idx) {
  const photos = getCardPhotoUrls(it);
  const total = photos.length;
  const curIdx = total ? ((state.carouselIndexMap.get(it.item_key) || 0) % total + total) % total : 0;
  const prevIdx = total ? (curIdx - 1 + total) % total : 0;
  const nextIdx = total ? (curIdx + 1) % total : 0;
  const currentUrl = photos[curIdx] || "";
  const picked = Boolean(it.picked_up);
  const buyer = buyerLabel(it);
  const multi = total > 1;
  const dotsHtml = multi
    ? `<div class="carousel-dots">${photos
        .slice(0, 8)
        .map((_, d) => `<span class="carousel-dot ${d === curIdx % 8 ? "active" : ""}"></span>`)
        .join("")}</div>`
    : "";

  const mediaHtml = multi
    ? `<div class="carousel-track">
        <div class="carousel-slide"><img src="${escapeHtml(photos[prevIdx])}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" class="pickup-large-img carousel-img-prev" draggable="false" /></div>
        <div class="carousel-slide"><img src="${escapeHtml(currentUrl)}" alt="" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" class="pickup-large-img pickup-thumb carousel-img-cur" draggable="false" /></div>
        <div class="carousel-slide"><img src="${escapeHtml(photos[nextIdx])}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" class="pickup-large-img carousel-img-next" draggable="false" /></div>
      </div>`
    : currentUrl
      ? `<img src="${escapeHtml(currentUrl)}" alt="" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" class="pickup-large-img pickup-thumb carousel-img-cur" draggable="false" />`
      : `<div class="pickup-large-empty">🧥</div>`;

  return `<article class="card pickup-card-large ${picked ? "is-picked" : ""}" data-card-key="${escapeHtml(it.item_key)}">
    <div class="pickup-carousel-wrap" data-idx="${idx}" data-key="${escapeHtml(it.item_key)}" data-total="${total}">
      ${mediaHtml}
      ${multi ? `<button type="button" class="carousel-arrow prev" data-dir="-1" aria-label="이전 사진">‹</button><button type="button" class="carousel-arrow next" data-dir="1" aria-label="다음 사진">›</button>` : ""}
      ${multi ? `<span class="photo-count-pill carousel-counter">${curIdx + 1} / ${total}</span>` : ""}
      ${dotsHtml}
      <span class="pickup-status-pill ${picked ? "done" : "pending"}">${picked ? "완료" : "대기"}</span>
    </div>
    <div class="detail-open-hit pickup-large-body" data-idx="${idx}">
      <div class="pickup-large-title">${escapeHtml(it.title || it.item_key)}</div>
      <div class="pickup-large-meta">
        <span>👤 @${escapeHtml(buyer)}</span>
        <strong style="font-variant-numeric:tabular-nums;">${formatKrw(it.sold_price_krw)}</strong>
      </div>
      <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;">
        ${(() => {
          const cm = channelMeta(it.channel_code || state.channel);
          return `<span class="chip ${cm.cls}">${cm.icon} ${escapeHtml(cm.label)}</span>`;
        })()}
        ${it.brand ? `<span class="chip">${escapeHtml(it.brand)}</span>` : ""}
        ${it.size ? `<span class="chip">${escapeHtml(it.size)}</span>` : ""}
        ${it.sku_code ? `<span class="chip sky" style="font-family:var(--font-mono);">${escapeHtml(it.sku_code)}</span>` : ""}
        ${it.sold_at ? `<span style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);margin-left:auto;">${escapeHtml(String(it.sold_at).replace("T", " ").slice(5, 16))}</span>` : ""}
      </div>
    </div>
    <button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn pickup-large-cta"
      data-ch="${escapeHtml(it.channel_code || state.channel)}"
      data-key="${escapeHtml(it.item_key)}"
      data-next="${picked ? "0" : "1"}">
      ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
    </button>
  </article>`;
}

function buildItemCardHtml(it, idx) {
  return state.viewMode === "compact" ? buildCompactCardHtml(it, idx) : buildLargeCardHtml(it, idx);
}

function bindPhotoCarousels(visibleItems) {
  pickupListEl.querySelectorAll(".pickup-carousel-wrap").forEach((wrap) => {
    const idx = Number(wrap.dataset.idx);
    const item = visibleItems[idx];
    if (!item) return;
    const photos = getCardPhotoUrls(item);
    const total = photos.length;
    const track = wrap.querySelector(".carousel-track");
    const prevImg = wrap.querySelector(".carousel-img-prev");
    const curImg = wrap.querySelector(".carousel-img-cur");
    const nextImg = wrap.querySelector(".carousel-img-next");
    const counterEl = wrap.querySelector(".carousel-counter");
    const dots = Array.from(wrap.querySelectorAll(".carousel-dot"));

    let animating = false;
    let snapTimer = 0;

    const syncSlots = (cur) => {
      const prevIdx = (cur - 1 + total) % total;
      const nextIdx = (cur + 1) % total;
      if (prevImg) prevImg.src = photos[prevIdx];
      if (curImg) curImg.src = photos[cur];
      if (nextImg) nextImg.src = photos[nextIdx];
      if (counterEl) counterEl.textContent = `${cur + 1} / ${total}`;
      dots.forEach((d, i) => d.classList.toggle("active", i === cur % 8));
    };

    const slideTo = (delta) => {
      if (total <= 1 || !track || animating) return;
      animating = true;
      haptic(18);
      const cur = state.carouselIndexMap.get(item.item_key) || 0;
      const next = ((cur + delta) % total + total) % total;
      state.carouselIndexMap.set(item.item_key, next);
      track.classList.add("is-animating");
      track.style.transform = delta > 0 ? "translate3d(-66.666667%, 0, 0)" : "translate3d(0%, 0, 0)";

      const finish = () => {
        window.clearTimeout(snapTimer);
        track.removeEventListener("transitionend", finish);
        track.classList.remove("is-animating");
        syncSlots(next);
        track.style.transform = "translate3d(-33.333333%, 0, 0)";
        animating = false;
      };
      track.addEventListener("transitionend", finish, { once: true });
      snapTimer = window.setTimeout(finish, 290);
    };

    const snapBack = () => {
      if (!track) return;
      track.classList.add("is-animating");
      track.style.transform = "translate3d(-33.333333%, 0, 0)";
      const done = () => {
        track.classList.remove("is-animating");
      };
      track.addEventListener("transitionend", done, { once: true });
      window.setTimeout(done, 270);
    };

    wrap.querySelectorAll(".carousel-arrow").forEach((arrow) => {
      arrow.addEventListener("click", (e) => {
        e.stopPropagation();
        slideTo(Number(arrow.dataset.dir || 1));
      });
    });

    let sx = 0;
    let sy = 0;
    let startAt = 0;
    let lastDx = 0;
    let lockAxis = "";
    let swiped = false;

    wrap.addEventListener(
      "touchstart",
      (e) => {
        if (!e.touches || e.touches.length !== 1 || total <= 1 || animating) return;
        sx = e.touches[0].clientX;
        sy = e.touches[0].clientY;
        startAt = Date.now();
        lastDx = 0;
        lockAxis = "";
        swiped = false;
        track?.classList.remove("is-animating");
      },
      { passive: true },
    );

    wrap.addEventListener(
      "touchmove",
      (e) => {
        if (!e.touches || e.touches.length !== 1 || total <= 1 || !track || animating) return;
        const dx = e.touches[0].clientX - sx;
        const dy = e.touches[0].clientY - sy;
        if (!lockAxis) {
          if (Math.abs(dx) > 6 && Math.abs(dx) > Math.abs(dy)) lockAxis = "x";
          else if (Math.abs(dy) > 8) lockAxis = "y";
        }
        if (lockAxis === "x") {
          e.preventDefault();
          swiped = true;
          const maxDrag = wrap.clientWidth || 320;
          lastDx = Math.max(-maxDrag, Math.min(maxDrag, dx));
          track.style.transform = `translate3d(calc(-33.333333% + ${lastDx}px), 0, 0)`;
        }
      },
      { passive: false },
    );

    const onTouchFinish = () => {
      if (total <= 1 || !track || lockAxis !== "x") {
        lockAxis = "";
        return;
      }
      const width = wrap.clientWidth || 300;
      const dt = Math.max(1, Date.now() - startAt);
      const velocity = Math.abs(lastDx) / dt;
      if (Math.abs(lastDx) > width * 0.16 || (velocity > 0.32 && Math.abs(lastDx) > 20)) {
        slideTo(lastDx < 0 ? 1 : -1);
      } else {
        snapBack();
      }
      lockAxis = "";
      lastDx = 0;
    };

    wrap.addEventListener("touchend", onTouchFinish, { passive: true });
    wrap.addEventListener("touchcancel", onTouchFinish, { passive: true });

    wrap.addEventListener("click", (e) => {
      if (swiped || e.target.closest(".carousel-arrow")) {
        swiped = false;
        return;
      }
      const origUrls = photoOrigUrls(item, client);
      const cur = state.carouselIndexMap.get(item.item_key) || 0;
      if (origUrls.length) {
        lightbox.open(origUrls, `${item.title || ""} · @${buyerLabel(item)}`, cur);
      }
    });
  });
}

const KO_WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];

function getKstTodayIso() {
  const now = new Date();
  const kstMs = now.getTime() + 9 * 60 * 60 * 1000;
  return new Date(kstMs).toISOString().slice(0, 10);
}

function shiftIsoDate(iso, deltaDays) {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return dt.toISOString().slice(0, 10);
}

function getWeekdayIndex(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay();
}

function formatKoreanDateLabel(iso) {
  if (!iso || iso.length < 10) return "";
  const [, m, d] = iso.split("-").map(Number);
  const wd = KO_WEEKDAYS[getWeekdayIndex(iso)] || "";
  return `${m}월 ${d}일 (${wd})`;
}

function getDateScopedItems() {
  if (!state.selectedDate) return state.items;
  return state.items.filter((it) => String(it.sold_at || "").slice(0, 10) === state.selectedDate);
}

function renderDateStrip() {
  const host = document.getElementById("dateStripCard");
  if (!host) return;
  const todayIso = getKstTodayIso();
  const countsByDate = new Map();
  for (const it of state.items) {
    const d = String(it.sold_at || "").slice(0, 10);
    if (!d || d.length !== 10) continue;
    const entry = countsByDate.get(d) || { total: 0, pending: 0, done: 0 };
    entry.total += 1;
    if (it.picked_up) entry.done += 1;
    else entry.pending += 1;
    countsByDate.set(d, entry);
  }

  const stripDays = state.period === "30d" ? 14 : state.period === "today" ? 7 : state.period === "3d" ? 7 : 7;
  const dateSet = new Set();
  if (state.customDate) {
    dateSet.add(state.customDate);
  } else {
    for (let i = 0; i < stripDays; i += 1) {
      dateSet.add(shiftIsoDate(todayIso, -i));
    }
    for (const d of countsByDate.keys()) {
      dateSet.add(d);
    }
  }
  const dates = Array.from(dateSet).sort((a, b) => (a < b ? 1 : a > b ? -1 : 0));

  const totalAll = state.items.length;
  const pendingAll = state.items.filter((i) => !i.picked_up).length;
  const periodNames = { today: "오늘", "3d": "최근 3일", "7d": "최근 7일", "30d": "최근 30일" };

  let summaryText = state.customDate
    ? `📅 ${formatKoreanDateLabel(state.customDate)} 지정 보기 · ${totalAll}건`
    : state.selectedDate
      ? `📅 ${formatKoreanDateLabel(state.selectedDate)} · 대기 ${countsByDate.get(state.selectedDate)?.pending || 0}건 / 전체 ${countsByDate.get(state.selectedDate)?.total || 0}건`
      : `📅 ${periodNames[state.period] || "전체"} 날짜별 보기 · 대기 ${pendingAll}건`;

  const allPillHtml = state.customDate
    ? ""
    : `<button type="button" class="date-pill ${!state.selectedDate ? "active" : ""}" data-date="">
        <span class="date-pill-top">전체</span>
        <span class="date-pill-day">${totalAll}</span>
        <span class="date-pill-badge ${pendingAll > 0 ? "pending" : totalAll > 0 ? "done" : "zero"}">${pendingAll > 0 ? `대기 ${pendingAll}` : totalAll > 0 ? "✓ 완료" : "—"}</span>
      </button>`;

  let prevMonth = "";
  const dayPillsHtml = dates
    .map((iso, idx) => {
      const [, mStr, dStr] = iso.split("-");
      const mNum = Number(mStr);
      const dNum = Number(dStr);
      const wdIdx = getWeekdayIndex(iso);
      const wdLabel = KO_WEEKDAYS[wdIdx] || "";
      const isToday = iso === todayIso;
      const isActive = state.customDate ? iso === state.customDate : state.selectedDate === iso;
      const stat = countsByDate.get(iso) || { total: 0, pending: 0, done: 0 };
      const cls = [
        "date-pill",
        isActive ? "active" : "",
        isToday ? "is-today" : "",
        wdIdx === 6 ? "is-sat" : "",
        wdIdx === 0 ? "is-sun" : "",
        stat.total === 0 ? "is-empty" : "",
      ]
        .filter(Boolean)
        .join(" ");
      const showMonth = idx === 0 || mStr !== prevMonth;
      prevMonth = mStr;
      const badgeCls = stat.pending > 0 ? "pending" : stat.total > 0 ? "done" : "zero";
      const badgeTxt =
        stat.pending > 0
          ? `대기 ${stat.pending}`
          : stat.total > 0
            ? `✓ ${stat.done}`
            : "—";
      return `<button type="button" class="${cls}" data-date="${escapeHtml(iso)}" title="${escapeHtml(formatKoreanDateLabel(iso))}">
        <span class="date-pill-top">${isToday ? '<span class="date-pill-today-dot"></span>오늘' : escapeHtml(wdLabel)}</span>
        <span class="date-pill-day">${showMonth ? `<span class="date-pill-month">${mNum}/</span>` : ""}${dNum}</span>
        <span class="date-pill-badge ${badgeCls}">${badgeTxt}</span>
      </button>`;
    })
    .join("");

  host.innerHTML = `
    <div class="date-strip-head">
      <div class="date-strip-summary">${escapeHtml(summaryText)}</div>
      <div class="date-strip-actions">
        ${
          state.selectedDate || state.customDate
            ? `<button type="button" class="btn" id="dateResetBtn" title="전체보기" aria-label="전체보기" style="padding:3px 8px;font-size:11px;min-height:26px;">✕</button>`
            : ""
        }
        <label class="date-picker-label" title="원하는 날짜 직접 선택">
          <span>📆 날짜 지정</span>
          <input id="customDateInput" type="date" value="${escapeHtml(state.customDate || state.selectedDate || todayIso)}" max="${escapeHtml(todayIso)}" />
        </label>
      </div>
    </div>
    <div class="date-strip-track" role="tablist" aria-label="날짜 선택">
      ${allPillHtml}
      ${dayPillsHtml}
    </div>
  `;

  host.querySelectorAll(".date-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const picked = btn.dataset.date || "";
      if (state.customDate) {
        if (!picked) {
          state.customDate = "";
          state.selectedDate = "";
          void loadPickup();
        }
        return;
      }
      state.selectedDate = state.selectedDate === picked ? "" : picked;
      renderList();
    });
  });

  host.querySelector("#dateResetBtn")?.addEventListener("click", () => {
    const hadCustom = Boolean(state.customDate);
    state.selectedDate = "";
    state.customDate = "";
    if (hadCustom) void loadPickup();
    else renderList();
  });

  host.querySelector("#customDateInput")?.addEventListener("change", (e) => {
    const val = String(e.target.value || "").trim();
    if (!val) return;
    state.customDate = val;
    state.selectedDate = val;
    void loadPickup();
  });
}

function updateSummaryBar({ celebrate = false } = {}) {
  const scopedItems = getDateScopedItems();
  const total = scopedItems.length;
  const doneItems = scopedItems.filter((i) => Boolean(i.picked_up));
  const pendingItems = scopedItems.filter((i) => !i.picked_up);
  const doneCount = doneItems.length;
  const pendingCount = pendingItems.length;
  const pct = total > 0 ? Math.round((doneCount / total) * 100) : 0;

  const pendingSum = pendingItems.reduce((acc, i) => acc + Number(i.sold_price_krw || 0), 0);
  const doneSum = doneItems.reduce((acc, i) => acc + Number(i.sold_price_krw || 0), 0);

  document.getElementById("kpiTotal").textContent = String(total);
  document.getElementById("kpiPending").textContent = String(pendingCount);
  document.getElementById("kpiDone").textContent = String(doneCount);

  const wrapEl = document.getElementById("pickupProgressWrap");
  const labelEl = document.getElementById("pickupProgressLabel");
  const amtEl = document.getElementById("pickupAmountSummary");
  const fillEl = document.getElementById("pickupProgressFill");

  if (wrapEl) wrapEl.classList.toggle("all-clear", total > 0 && pct === 100);
  if (labelEl) {
    labelEl.textContent =
      total > 0 && pct === 100
        ? `🎉 올클리어 100% (${doneCount} / ${total})`
        : `진행률 ${pct}% (${doneCount} / ${total})`;
  }
  if (amtEl) amtEl.textContent = `대기 ${formatKrw(pendingSum)} · 완료 ${formatKrw(doneSum)}`;
  if (fillEl) fillEl.style.width = `${pct}%`;

  if (celebrate && total > 0) {
    const prev = state.lastPct;
    const hitMilestone =
      (prev < 25 && pct >= 25) ||
      (prev < 50 && pct >= 50) ||
      (prev < 75 && pct >= 75) ||
      (prev < 100 && pct === 100);
    triggerProgressCelebration(pct, hitMilestone);
    if (prev < 100 && pct === 100) {
      haptic([35, 45, 35, 45, 80]);
      showToast(toastHost, "🎉 오늘 픽업 100% 올클리어! 수고하셨습니다!", { durationMs: 4200 });
    } else if (prev < 75 && pct >= 75) {
      showToast(toastHost, "⚡ 75% 돌파! 거의 다 끝났어요!", { durationMs: 2600 });
    } else if (prev < 50 && pct >= 50) {
      showToast(toastHost, "🔥 절반 돌파! 페이스 좋아요!", { durationMs: 2600 });
    } else if (prev < 25 && pct >= 25) {
      showToast(toastHost, "✨ 25% 달성! 순조롭게 출발!", { durationMs: 2400 });
    }
  }
  state.lastPct = pct;
}

function renderList({ celebrate = false } = {}) {
  renderDateStrip();
  updateSummaryBar({ celebrate });
  syncOfflineQueueBadge();

  const q = state.query.trim().toLowerCase();
  const visible = getDateScopedItems().filter((it) => {
    if (state.statusFilter === "pending" && it.picked_up) return false;
    if (state.statusFilter === "done" && !it.picked_up) return false;
    if (!q) return true;
    const hay = `${it.title || ""} ${it.brand || ""} ${buyerLabel(it)} ${it.sku_code || ""}`.toLowerCase();
    return hay.includes(q);
  });

  const batchBtn = document.getElementById("batchCompleteBtn");
  const visiblePending = visible.filter((it) => !it.picked_up);
  if (batchBtn) {
    if (state.statusFilter === "pending" && visiblePending.length >= 2) {
      batchBtn.style.display = "inline-flex";
      batchBtn.textContent = `✓ ${visiblePending.length}건 일괄 완료`;
      batchBtn.onclick = () => {
        if (!window.confirm(`현재 화면의 미픽업 ${visiblePending.length}건을 모두 픽업 완료 처리할까요?`)) {
          return;
        }
        void batchTogglePickup(visiblePending, true);
      };
    } else {
      batchBtn.style.display = "none";
      batchBtn.onclick = null;
    }
  }

  if (!visible.length) {
    const cm = channelMeta(state.channel);
    pickupListEl.innerHTML = `<div class="card" style="grid-column:1/-1;text-align:center;color:rgb(var(--theme-muted));padding:28px;">선택한 조건(${escapeHtml(cm.full)})에 맞는 상품이 없습니다.</div>`;
    return;
  }

  pickupListEl.innerHTML = visible.map((it, idx) => buildItemCardHtml(it, idx)).join("");

  pickupListEl.querySelectorAll(".photo-open-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const item = visible[Number(btn.dataset.idx)];
      if (!item) return;
      const urls = photoOrigUrls(item, client);
      if (urls.length) {
        lightbox.open(urls, `${item.title || ""} · @${buyerLabel(item)}`, 0);
      }
    });
  });

  pickupListEl.querySelectorAll(".detail-open-hit").forEach((el) => {
    el.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      const item = visible[Number(el.dataset.idx)];
      openItemDetailSheet(item);
    });
  });

  pickupListEl.querySelectorAll(".toggle-btn").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      await togglePickup(btn.dataset.ch, btn.dataset.key, btn.dataset.next === "1");
    });
  });

  bindPhotoCarousels(visible);
}

async function batchTogglePickup(itemsList, picked_up) {
  haptic([30, 35, 50]);
  const storeId = state.activeStore;
  let queued = 0;
  for (const it of itemsList) {
    it.picked_up = picked_up;
  }
  if (picked_up) bumpComboStreak(itemsList.length);
  renderList({ celebrate: picked_up });

  for (const it of itemsList) {
    const ch = it.channel_code || state.channel;
    try {
      await client.apiFetch(`/api/stores/${encodeURIComponent(storeId)}/pickup/toggle`, {
        method: "POST",
        body: JSON.stringify({ channel_code: ch, item_key: it.item_key, picked_up }),
      });
    } catch {
      enqueueOfflineToggle({ store_id: storeId, channel_code: ch, item_key: it.item_key, picked_up });
      queued += 1;
    }
  }
  client.invalidateCache(`/api/stores/${encodeURIComponent(storeId)}`);
  client.invalidateCache("/api/consolidated/");
  showToast(
    toastHost,
    queued > 0
      ? `${itemsList.length}건 중 ${queued}건은 오프라인 대기열에 저장되었습니다.`
      : `${itemsList.length}건을 일괄 픽업 완료했습니다.`,
  );
}

async function togglePickup(channel_code, item_key, picked_up) {
  const storeId = state.activeStore;
  const target = state.items.find((x) => x.item_key === item_key);
  if (target) target.picked_up = picked_up;
  haptic(picked_up ? [24, 30, 42] : 18);
  if (picked_up) bumpComboStreak(1);
  renderList({ celebrate: picked_up });

  const cardEl = pickupListEl.querySelector(`[data-card-key="${CSS.escape(item_key)}"]`);
  if (cardEl && picked_up) {
    cardEl.classList.add("just-completed");
    const mediaWrap = cardEl.querySelector(".pickup-carousel-wrap");
    if (mediaWrap) {
      const pop = document.createElement("span");
      pop.className = "card-check-pop";
      pop.textContent = "✓";
      mediaWrap.appendChild(pop);
      window.setTimeout(() => pop.remove(), 540);
    }
  }

  try {
    await client.apiFetch(`/api/stores/${encodeURIComponent(storeId)}/pickup/toggle`, {
      method: "POST",
      body: JSON.stringify({ channel_code, item_key, picked_up }),
    });
    client.invalidateCache(`/api/stores/${encodeURIComponent(storeId)}`);
    client.invalidateCache("/api/consolidated/");
    showToast(toastHost, picked_up ? "픽업 완료! (+1)" : "픽업 대기로 되돌렸습니다.", {
      kind: picked_up ? "success" : "info",
      durationMs: 3500,
      actionLabel: "되돌리기",
      onAction: () => {
        void togglePickup(channel_code, item_key, !picked_up);
      },
    });
  } catch (err) {
    if (err?.status === 401) {
      openAuth("토큰이 만료되었습니다. 새 토큰을 입력하세요.");
      return;
    }
    enqueueOfflineToggle({ store_id: storeId, channel_code, item_key, picked_up });
    showToast(toastHost, "통신 지연으로 기기에 임시 저장했습니다. 연결 시 자동 반영됩니다.", {
      kind: "warning",
      durationMs: 4200,
    });
  }
}

let pickupLoadAbort = null;
let pickupLoadSeq = 0;
let pickupSseTimer = null;
let pickupSearchTimer = null;

function schedulePickupReload(delayMs = 450) {
  if (state.activeStore) {
    client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
  }
  if (pickupSseTimer) clearTimeout(pickupSseTimer);
  pickupSseTimer = window.setTimeout(() => {
    pickupSseTimer = null;
    if (!document.hidden) void loadPickup();
  }, delayMs);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && client.getToken() && state.activeStore) {
    client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
    void loadPickup();
  }
});

client.startBuildVersionWatch((newBuild) => {
  showToast(toastHost, `새 버전(${newBuild})이 반영되었습니다.`, {
    kind: "info",
    durationMs: 0,
    actionLabel: "새로고침",
    onAction: () => window.location.reload(),
  });
});

async function loadPickup() {
  if (!state.activeStore) return;
  if (pickupLoadAbort) {
    try {
      pickupLoadAbort.abort();
    } catch {
      // Ignore abort errors.
    }
  }
  const ac = new AbortController();
  pickupLoadAbort = ac;
  const seq = ++pickupLoadSeq;
  const sid = encodeURIComponent(state.activeStore);
  const dateParam = state.customDate ? `&date=${encodeURIComponent(state.customDate)}` : "";
  const reqPath = `/api/stores/${sid}/pickup/sold?channel=${encodeURIComponent(state.channel)}&period=${encodeURIComponent(state.period)}${dateParam}`;
  const cachedRes = client.getCached(reqPath, 30000);
  if (cachedRes && Array.isArray(cachedRes.items)) {
    const pendingMap = new Map(
      readOfflineQueue()
        .filter((q) => q.store_id === state.activeStore)
        .map((q) => [q.item_key, q.picked_up]),
    );
    state.items = cachedRes.items.map((it) =>
      pendingMap.has(it.item_key) ? { ...it, picked_up: pendingMap.get(it.item_key) } : it,
    );
    renderList();
  } else if (!state.items.length) {
    pickupListEl.innerHTML = renderSkeletonCards(6);
  }
  await flushOfflineQueue();
  if (ac.signal.aborted || seq !== pickupLoadSeq) return;
  try {
    const res = await client.apiFetchCached(reqPath, { signal: ac.signal });
    if (ac.signal.aborted || seq !== pickupLoadSeq) return;
    const pendingMap = new Map(
      readOfflineQueue()
        .filter((q) => q.store_id === state.activeStore)
        .map((q) => [q.item_key, q.picked_up]),
    );
    state.items = (res.items || []).map((it) =>
      pendingMap.has(it.item_key) ? { ...it, picked_up: pendingMap.get(it.item_key) } : it,
    );
    renderList();
  } catch (err) {
    if (err?.name === "AbortError" || ac.signal.aborted || seq !== pickupLoadSeq) {
      return;
    }
    if (err?.status === 401) {
      openAuth("토큰이 만료되었거나 폐기되었습니다. 새 토큰을 입력하세요.");
      return;
    }
    showToast(toastHost, `픽업 목록 불러오기 실패: ${err?.message || "네트워크 오류"}`, {
      durationMs: 4000,
      actionLabel: "다시 시도",
      onAction: () => void loadPickup(),
    });
  } finally {
    if (pickupLoadAbort === ac) pickupLoadAbort = null;
  }
}

let consolidatedCtrl = null;
let consolidatedHostEl = null;
let consolidatedNavEl = null;
let unconfirmedCtrl = null;
let unconfirmedHostEl = null;
let unconfirmedTabBtn = null;
let unconfirmedPopupEl = null;
let unconfirmedPopupShown = false;
let unconfirmedPendingCount = 0;

function removeUnconfirmedPopup() {
  if (unconfirmedPopupEl) {
    unconfirmedPopupEl.remove();
    unconfirmedPopupEl = null;
  }
}

function removeUnconfirmedSessionDom() {
  removeUnconfirmedPopup();
  if (unconfirmedTabBtn) {
    unconfirmedTabBtn.remove();
    unconfirmedTabBtn = null;
  }
  if (unconfirmedHostEl) {
    unconfirmedHostEl.remove();
    unconfirmedHostEl = null;
  }
  unconfirmedCtrl = null;
  if (state.sessionMode === "unconfirmed") {
    void switchPickupSession("pickup");
  }
}

function showUnconfirmedWarningPopup(count) {
  if (!state.canAccessConsolidated || count <= 0) return;
  removeUnconfirmedPopup();
  const overlay = document.createElement("div");
  overlay.id = "unconfirmedWinnerPopup";
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  overlay.style.cssText = [
    "position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center;",
    "padding:20px;background:rgba(10,12,16,0.72);backdrop-filter:blur(4px);",
  ].join("");
  overlay.innerHTML = `
    <div class="card" style="max-width:440px;width:100%;padding:26px 22px;text-align:center;border:2px solid var(--accent-amber);box-shadow:0 24px 60px rgba(0,0,0,0.45);">
      <div style="font-size:42px;line-height:1;margin-bottom:12px;">⚠️</div>
      <div style="font-size:20px;font-weight:900;letter-spacing:-0.02em;margin-bottom:8px;">
        미확인 낙찰자 ${escapeHtml(String(count))}건 확인 필요
      </div>
      <div style="font-size:13px;line-height:1.55;color:rgb(var(--theme-muted));margin-bottom:20px;">
        숫자 입찰 이후 단순 표기(ㄱ/1/ㅈㅇ/저/ㅁ) 또는 수동 확인이 필요한 댓글이 있습니다.<br/>
        확인 처리 완료 시 밴드 동기화 후 댓글이 자동 오픈됩니다.
      </div>
      <div style="display:flex;gap:10px;justify-content:center;">
        <button type="button" id="unconfirmedPopupLaterBtn" class="btn" style="flex:1;padding:12px 14px;font-weight:700;">
          나중에 보기
        </button>
        <button type="button" id="unconfirmedPopupGoBtn" class="btn btn-primary" style="flex:1.4;padding:12px 14px;font-weight:800;">
          확인하기 →
        </button>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);
  unconfirmedPopupEl = overlay;
  unconfirmedPopupShown = true;
  overlay.querySelector("#unconfirmedPopupLaterBtn")?.addEventListener("click", () => {
    removeUnconfirmedPopup();
  });
  overlay.querySelector("#unconfirmedPopupGoBtn")?.addEventListener("click", () => {
    removeUnconfirmedPopup();
    void switchPickupSession("unconfirmed");
  });
}

function syncUnconfirmedSessionUi(data, { allowPopup = false } = {}) {
  if (!state.canAccessConsolidated) {
    removeUnconfirmedSessionDom();
    return;
  }
  const count = Number(data?.pending_count || 0);
  const prevCount = unconfirmedPendingCount;
  unconfirmedPendingCount = count;

  // Strict 0-DOM rule: when 0 unconfirmed winners remain, remove all related DOM nodes.
  if (count <= 0) {
    removeUnconfirmedSessionDom();
    return;
  }

  if (consolidatedNavEl && !unconfirmedTabBtn) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = "unconfirmedSessionBtn";
    btn.className = "store-tab";
    btn.dataset.session = "unconfirmed";
    btn.addEventListener("click", () => void switchPickupSession("unconfirmed"));
    consolidatedNavEl.appendChild(btn);
    unconfirmedTabBtn = btn;
  }
  if (unconfirmedTabBtn) {
    unconfirmedTabBtn.textContent = `⚠️ 미확인 낙찰자 (${count})`;
    unconfirmedTabBtn.classList.toggle("active", state.sessionMode === "unconfirmed");
  }

  const mainEl = document.querySelector(".page-body");
  if (mainEl && !unconfirmedHostEl) {
    const host = document.createElement("section");
    host.id = "unconfirmedSessionPane";
    host.style.display = state.sessionMode === "unconfirmed" ? "" : "none";
    mainEl.appendChild(host);
    unconfirmedHostEl = host;
  }

  if (window.location.hash === "#unconfirmed" && state.sessionMode !== "unconfirmed") {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    void switchPickupSession("unconfirmed");
    return;
  }

  if (allowPopup && state.sessionMode === "pickup" && (!unconfirmedPopupShown || prevCount === 0)) {
    showUnconfirmedWarningPopup(count);
  }
}

async function checkDamineUnconfirmedQueue({ allowPopup = false, force = false } = {}) {
  if (!state.canAccessConsolidated) return;
  try {
    if (force) {
      client.invalidateCache("/api/stores/damine/band/winner-mention/review-queue");
    }
    const res = await client.apiFetch(
      "/api/stores/damine/band/winner-mention/review-queue",
      { cacheMs: force ? 0 : 4000 }
    );
    syncUnconfirmedSessionUi(res, { allowPopup });
  } catch {
    // Non-admin/non-damine or offline: keep zero DOM.
  }
}

function teardownConsolidatedSession() {
  state.canAccessConsolidated = false;
  state.sessionMode = "pickup";
  consolidatedCtrl = null;
  unconfirmedPopupShown = false;
  unconfirmedPendingCount = 0;
  removeUnconfirmedSessionDom();
  if (consolidatedNavEl) {
    consolidatedNavEl.remove();
    consolidatedNavEl = null;
  }
  if (consolidatedHostEl) {
    consolidatedHostEl.remove();
    consolidatedHostEl = null;
  }
  const mainEl = document.querySelector(".page-body");
  if (mainEl) {
    Array.from(mainEl.children).forEach((el) => {
      el.style.display = "";
    });
  }
  const pill = document.querySelector(".floating-channel-pill");
  if (pill) pill.style.display = "";
}

async function switchPickupSession(mode) {
  if (!state.canAccessConsolidated) mode = "pickup";
  if (mode === "unconfirmed" && !unconfirmedHostEl) mode = "pickup";
  state.sessionMode =
    mode === "consolidated" || mode === "unconfirmed" ? mode : "pickup";
  if (consolidatedNavEl) {
    consolidatedNavEl.querySelectorAll("[data-session]").forEach((b) => {
      b.classList.toggle("active", b.dataset.session === state.sessionMode);
    });
  }
  const mainEl = document.querySelector(".page-body");
  const pill = document.querySelector(".floating-channel-pill");
  if (state.sessionMode === "consolidated") {
    if (mainEl) {
      Array.from(mainEl.children).forEach((el) => {
        if (el !== consolidatedHostEl) el.style.display = "none";
      });
    }
    if (pill) pill.style.display = "none";
    if (consolidatedHostEl) consolidatedHostEl.style.display = "";
    if (!consolidatedCtrl && consolidatedHostEl) {
      const mod = await import("/shared/consolidated_view.js?v=302");
      consolidatedCtrl = mod.createConsolidatedBuyerView({
        container: consolidatedHostEl,
        client,
        lightbox,
        showToast: (msg, kind) =>
          showToast(toastHost, msg, { durationMs: kind === "error" ? 4000 : 2400 }),
      });
    }
    await consolidatedCtrl?.load({ force: false });
  } else if (state.sessionMode === "unconfirmed") {
    removeUnconfirmedPopup();
    if (mainEl) {
      Array.from(mainEl.children).forEach((el) => {
        if (el !== unconfirmedHostEl) el.style.display = "none";
      });
    }
    if (pill) pill.style.display = "none";
    if (unconfirmedHostEl) unconfirmedHostEl.style.display = "";
    if (!unconfirmedCtrl && unconfirmedHostEl) {
      const mod = await import("/shared/unconfirmed_winner_view.js?v=183");
      unconfirmedCtrl = mod.createUnconfirmedWinnerView({
        container: unconfirmedHostEl,
        client,
        showToast: (msg, kind) =>
          showToast(toastHost, msg, { durationMs: kind === "error" ? 4000 : 2400 }),
        onQueueChanged: (res) => syncUnconfirmedSessionUi(res, { allowPopup: false }),
      });
    }
    await unconfirmedCtrl?.load({ force: true });
  } else {
    if (mainEl) {
      Array.from(mainEl.children).forEach((el) => {
        if (el !== consolidatedHostEl && el !== unconfirmedHostEl) el.style.display = "";
      });
    }
    if (consolidatedHostEl) consolidatedHostEl.style.display = "none";
    if (unconfirmedHostEl) unconfirmedHostEl.style.display = "none";
    if (pill) pill.style.display = "";
    void loadPickup();
  }
}

function mountConsolidatedSessionIfAllowed(me) {
  teardownConsolidatedSession();
  if (!me || me.can_access_consolidated !== true) return;
  state.canAccessConsolidated = true;
  const subHeaderLeft = document.querySelector(".sub-header > div:first-child");
  if (subHeaderLeft) {
    const nav = document.createElement("div");
    nav.id = "sessionModeTabs";
    nav.className = "store-tabs";
    nav.setAttribute("role", "tablist");
    nav.innerHTML = `
      <button type="button" class="store-tab active" data-session="pickup">🛍️ 매장 픽업</button>
      <button type="button" class="store-tab" data-session="consolidated">📦 구매자 통합</button>
    `;
    nav.querySelectorAll("[data-session]").forEach((btn) => {
      btn.addEventListener("click", () => void switchPickupSession(btn.dataset.session));
    });
    subHeaderLeft.appendChild(nav);
    consolidatedNavEl = nav;
  }
  const mainEl = document.querySelector(".page-body");
  if (mainEl) {
    const host = document.createElement("section");
    host.id = "consolidatedSessionPane";
    host.style.display = "none";
    mainEl.appendChild(host);
    consolidatedHostEl = host;
  }
}

async function bootstrap() {
  syncViewModeButtons();
  syncOfflineQueueBadge();
  client.captureUrlToken();
  if (!client.getToken()) {
    openAuth();
    return;
  }
  try {
    const me = await client.whoami();
    const storeRes = await client.apiFetch("/api/stores");
    state.stores = storeRes.stores || [];
    if (!state.stores.length) {
      openAuth("접근 가능한 매장이 없습니다. 관리자에게 토큰 권한을 확인하세요.");
      return;
    }
    state.activeStore = state.stores[0];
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
    state.sse = client.connectSse({
      onStatus: (lvl, txt) => hud.setStatus(lvl, txt),
      onEvent: (evt, data) => {
        if (evt === "damine_unconfirmed_winner_alert") {
          void checkDamineUnconfirmedQueue({ allowPopup: true, force: true });
          if (state.sessionMode === "unconfirmed" && unconfirmedCtrl) {
            void unconfirmedCtrl.refresh();
          }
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
          evt === "pickup_updated" ||
          evt === "sale_confirmed" ||
          evt === "band_sold_detected" ||
          evt === "bunjang_sold_detected" ||
          evt === "band_posts_synced"
        ) {
          pwaNotif.recordNotification("새 매장 픽업 목록이 갱신되었습니다.");
          client.invalidateCache("/api/consolidated/");
          if (state.sessionMode === "consolidated" && consolidatedCtrl) {
            void consolidatedCtrl.refresh();
          } else {
            schedulePickupReload(450);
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
  if (state.sessionMode === "consolidated" && consolidatedCtrl) {
    void consolidatedCtrl.refresh();
  } else if (state.sessionMode === "unconfirmed" && unconfirmedCtrl) {
    void unconfirmedCtrl.refresh();
  } else {
    void loadPickup();
    void checkDamineUnconfirmedQueue({ allowPopup: false, force: true });
  }
});
document.getElementById("logoutBtn")?.addEventListener("click", () => openAuth("새 픽업 토큰을 입력하세요."));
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
    },
  });
});

void enforceApkOrAllowedIpGate().then((allowed) => {
  if (!allowed) return;
  initBackNav({ toastHost });
  attachPullToRefresh(document.querySelector(".page-body"), () =>
    state.sessionMode === "consolidated" && consolidatedCtrl
      ? consolidatedCtrl.refresh()
      : state.sessionMode === "unconfirmed" && unconfirmedCtrl
        ? unconfirmedCtrl.refresh()
        : loadPickup(),
  );
  void bootstrap();
});
