/**
 * Ninety-Nine OS Store Pickup Floor App v4.0 (PR-128 Phase B)
 * Large Photo Card / Compact List toggle, Swipe-to-Pickup, Buyer Batch Packing,
 * Detail Bottom Sheet, Progress & Revenue Bar, and Offline Optimistic Retry Queue.
 */

import {
  createHubClient,
  escapeHtml,
  formatKrw,
  photoOrigUrls,
  photoThumbUrl,
} from "/shared/api.js";
import { attachPullToRefresh, renderSkeletonCards } from "/shared/gestures.js";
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
  statusFilter: "pending",
  viewMode: loadSavedViewMode(),
  buyerGroup: false,
  query: "",
  items: [],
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

function haptic(ms = 22) {
  try {
    navigator.vibrate?.(ms);
  } catch {
    // Ignore unsupported vibration.
  }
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
      void loadPickup();
    });
  });
}

function openItemDetailSheet(item) {
  if (!item) return;
  const origUrls = photoOrigUrls(item, client);
  const picked = Boolean(item.picked_up);
  const chLabel = (item.channel_code || state.channel) === "bunjang" ? "번개장터" : "네이버밴드";
  const galleryHtml = origUrls.length
    ? `<div class="pickup-gallery-strip">${origUrls
        .map(
          (url, i) => `<button type="button" class="sheet-gallery-thumb" data-gidx="${i}">
            <img src="${escapeHtml(url)}" alt="" referrerpolicy="no-referrer" loading="lazy" />
          </button>`,
        )
        .join("")}</div>`
    : `<div style="padding:20px;text-align:center;color:rgb(var(--theme-muted));background:rgb(var(--theme-surface));border-radius:12px;">등록된 사진이 없습니다.</div>`;

  const bodyHtml = `
    <div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">구매자</span><div style="font-weight:800;margin-top:2px;">${escapeHtml(item.buyer_name || "구매자 미상")}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매가</span><div style="font-weight:800;margin-top:2px;font-variant-numeric:tabular-nums;">${formatKrw(item.sold_price_krw)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매 채널</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(chLabel)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매 일시</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(String(item.sold_at || "-").replace("T", " ").slice(0, 16))}</div></div>
        ${item.sku_code ? `<div><span style="color:rgb(var(--theme-muted));">SKU</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(item.sku_code)}</div></div>` : ""}
        ${item.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(item.brand)}</div></div>` : ""}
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
          lightbox.open(origUrls, `${item.title || ""} · ${item.buyer_name || ""}`);
        });
      });
      footerEl.querySelector("#sheetZoomAllBtn")?.addEventListener("click", () => {
        lightbox.open(origUrls, `${item.title || ""} · ${item.buyer_name || ""}`);
      });
      footerEl.querySelector("#sheetTogglePickupBtn")?.addEventListener("click", async () => {
        close();
        await togglePickup(item.channel_code || state.channel, item.item_key, !picked);
      });
    },
  });
}

function buildCompactCardHtml(it, idx) {
  const photos = Array.isArray(it.photos) ? it.photos : [];
  const thumbUrl = photoThumbUrl(it, client);
  const picked = Boolean(it.picked_up);
  const photoCountBadge =
    photos.length > 1
      ? `<span class="photo-count-pill">+${photos.length - 1}</span>`
      : "";
  return `<div class="pickup-swipe-shell" data-idx="${idx}" data-ch="${escapeHtml(it.channel_code || state.channel)}" data-key="${escapeHtml(it.item_key)}" data-next="${picked ? "0" : "1"}">
    <div class="pickup-swipe-bg ${picked ? "undo" : "done"}">${picked ? "↩ 밀어서 픽업 취소" : "✓ 밀어서 픽업 완료"}</div>
    <article class="card pickup-card-swipe" style="display:flex;gap:12px;align-items:center;margin:0;">
      <button type="button" class="photo-open-btn" data-idx="${idx}" style="position:relative;padding:0;border:none;background:none;cursor:pointer;flex-shrink:0;" aria-label="사진 확대 보기">
        ${
          thumbUrl
            ? `<img src="${escapeHtml(thumbUrl)}" alt="" referrerpolicy="no-referrer" loading="lazy" style="width:76px;height:76px;object-fit:cover;border-radius:10px;border:1px solid rgb(var(--theme-line));display:block;" />${photoCountBadge}`
            : `<div style="width:76px;height:76px;border-radius:10px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:22px;">🧥</div>`
        }
      </button>
      <div class="detail-open-hit" data-idx="${idx}" style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;cursor:pointer;">
        <div style="font-weight:800;font-size:13px;line-height:1.3;">${escapeHtml(it.title || it.item_key)}</div>
        <div style="font-size:12px;color:rgb(var(--theme-muted));">${escapeHtml(it.buyer_name || "구매자 미상")} · <strong style="color:rgb(var(--theme-ink));font-variant-numeric:tabular-nums;">${formatKrw(it.sold_price_krw)}</strong></div>
        <div style="display:flex;align-items:center;gap:6px;margin-top:4px;flex-wrap:wrap;">
          <button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn"
            data-ch="${escapeHtml(it.channel_code || state.channel)}"
            data-key="${escapeHtml(it.item_key)}"
            data-next="${picked ? "0" : "1"}">
            ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
          </button>
          ${it.sold_at ? `<span style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml(String(it.sold_at).slice(5, 16))}</span>` : ""}
        </div>
      </div>
    </article>
  </div>`;
}

function buildLargeCardHtml(it, idx) {
  const photos = Array.isArray(it.photos) ? it.photos : [];
  const thumbUrl = photoThumbUrl(it, client);
  const picked = Boolean(it.picked_up);
  const photoCountBadge =
    photos.length > 1
      ? `<span class="photo-count-pill">+${photos.length - 1}장</span>`
      : "";
  return `<div class="pickup-swipe-shell" data-idx="${idx}" data-ch="${escapeHtml(it.channel_code || state.channel)}" data-key="${escapeHtml(it.item_key)}" data-next="${picked ? "0" : "1"}">
    <div class="pickup-swipe-bg ${picked ? "undo" : "done"}">${picked ? "↩ 밀어서 픽업 취소" : "✓ 밀어서 픽업 완료"}</div>
    <article class="card pickup-card-large pickup-card-swipe ${picked ? "is-picked" : ""}">
      <button type="button" class="photo-open-btn pickup-large-photo-btn" data-idx="${idx}" aria-label="사진 확대 보기">
        ${
          thumbUrl
            ? `<img src="${escapeHtml(thumbUrl)}" alt="" referrerpolicy="no-referrer" loading="lazy" class="pickup-large-img" />`
            : `<div class="pickup-large-empty">🧥</div>`
        }
        ${photoCountBadge}
        <span class="pickup-status-pill ${picked ? "done" : "pending"}">${picked ? "완료" : "대기"}</span>
      </button>
      <div class="detail-open-hit pickup-large-body" data-idx="${idx}">
        <div class="pickup-large-title">${escapeHtml(it.title || it.item_key)}</div>
        <div class="pickup-large-meta">
          <span>👤 ${escapeHtml(it.buyer_name || "구매자 미상")}</span>
          <strong style="font-variant-numeric:tabular-nums;">${formatKrw(it.sold_price_krw)}</strong>
        </div>
        ${it.sold_at ? `<div style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml(String(it.sold_at).replace("T", " ").slice(5, 16))}</div>` : ""}
      </div>
      <button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn pickup-large-cta"
        data-ch="${escapeHtml(it.channel_code || state.channel)}"
        data-key="${escapeHtml(it.item_key)}"
        data-next="${picked ? "0" : "1"}">
        ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
      </button>
    </article>
  </div>`;
}

function buildItemCardHtml(it, idx) {
  return state.viewMode === "compact" ? buildCompactCardHtml(it, idx) : buildLargeCardHtml(it, idx);
}

function bindSwipeGestures() {
  const THRESHOLD = 84;
  pickupListEl.querySelectorAll(".pickup-swipe-shell").forEach((shell) => {
    const card = shell.querySelector(".pickup-card-swipe");
    if (!card) return;
    let startX = 0;
    let startY = 0;
    let tracking = false;
    let lockedAxis = "";
    let currentDx = 0;

    card.addEventListener(
      "touchstart",
      (e) => {
        if (!e.touches || e.touches.length !== 1) return;
        startX = e.touches[0].clientX;
        startY = e.touches[0].clientY;
        tracking = true;
        lockedAxis = "";
        currentDx = 0;
        card.style.transition = "none";
      },
      { passive: true },
    );

    card.addEventListener(
      "touchmove",
      (e) => {
        if (!tracking || !e.touches || e.touches.length !== 1) return;
        const dx = e.touches[0].clientX - startX;
        const dy = e.touches[0].clientY - startY;
        if (!lockedAxis) {
          if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
          lockedAxis = Math.abs(dx) > Math.abs(dy) * 1.25 ? "x" : "y";
        }
        if (lockedAxis !== "x") return;
        currentDx = Math.max(0, Math.min(130, dx));
        card.style.transform = `translateX(${currentDx}px)`;
        shell.classList.toggle("swipe-armed", currentDx >= THRESHOLD);
      },
      { passive: true },
    );

    const finish = () => {
      if (!tracking) return;
      tracking = false;
      const triggered = lockedAxis === "x" && currentDx >= THRESHOLD;
      card.style.transition = "transform 180ms ease";
      card.style.transform = "translateX(0px)";
      shell.classList.remove("swipe-armed");
      if (triggered) {
        void togglePickup(shell.dataset.ch, shell.dataset.key, shell.dataset.next === "1");
      }
    };

    card.addEventListener("touchend", finish, { passive: true });
    card.addEventListener("touchcancel", finish, { passive: true });
  });
}

function updateSummaryBar() {
  const total = state.items.length;
  const doneItems = state.items.filter((i) => Boolean(i.picked_up));
  const pendingItems = state.items.filter((i) => !i.picked_up);
  const doneCount = doneItems.length;
  const pendingCount = pendingItems.length;
  const pct = total > 0 ? Math.round((doneCount / total) * 100) : 0;

  const pendingSum = pendingItems.reduce((acc, i) => acc + Number(i.sold_price_krw || 0), 0);
  const doneSum = doneItems.reduce((acc, i) => acc + Number(i.sold_price_krw || 0), 0);

  document.getElementById("kpiTotal").textContent = String(total);
  document.getElementById("kpiPending").textContent = String(pendingCount);
  document.getElementById("kpiDone").textContent = String(doneCount);

  const labelEl = document.getElementById("pickupProgressLabel");
  const amtEl = document.getElementById("pickupAmountSummary");
  const fillEl = document.getElementById("pickupProgressFill");
  if (labelEl) labelEl.textContent = `진행률 ${pct}% (${doneCount} / ${total})`;
  if (amtEl) amtEl.textContent = `대기 ${formatKrw(pendingSum)} · 완료 ${formatKrw(doneSum)}`;
  if (fillEl) fillEl.style.width = `${pct}%`;
}

function renderList() {
  updateSummaryBar();
  syncOfflineQueueBadge();

  const q = state.query.trim().toLowerCase();
  const visible = state.items.filter((it) => {
    if (state.statusFilter === "pending" && it.picked_up) return false;
    if (state.statusFilter === "done" && !it.picked_up) return false;
    if (!q) return true;
    const hay = `${it.title || ""} ${it.brand || ""} ${it.buyer_name || ""} ${it.sku_code || ""}`.toLowerCase();
    return hay.includes(q);
  });

  if (!visible.length) {
    pickupListEl.innerHTML = `<div class="card" style="grid-column:1/-1;text-align:center;color:rgb(var(--theme-muted));padding:28px;">조건에 맞는 상품이 없습니다.</div>`;
    return;
  }

  if (state.buyerGroup) {
    const groups = new Map();
    visible.forEach((it, idx) => {
      const buyer = (it.buyer_name || "구매자 미상").trim() || "구매자 미상";
      if (!groups.has(buyer)) groups.set(buyer, []);
      groups.get(buyer).push({ it, idx });
    });
    pickupListEl.innerHTML = Array.from(groups.entries())
      .map(([buyer, entries], gIdx) => {
        const sumKrw = entries.reduce((acc, e) => acc + Number(e.it.sold_price_krw || 0), 0);
        const pendingEntries = entries.filter((e) => !e.it.picked_up);
        return `<div class="card" style="grid-column:1/-1;display:flex;flex-direction:column;gap:10px;">
          <div class="buyer-group-header">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong>👤 ${escapeHtml(buyer)} (${entries.length}건)</strong>
              <span class="chip sky" style="font-variant-numeric:tabular-nums;">${formatKrw(sumKrw)}</span>
            </div>
            ${
              pendingEntries.length > 0
                ? `<button type="button" class="btn btn-emerald batch-buyer-btn" data-gidx="${gIdx}">✓ ${pendingEntries.length}건 일괄 픽업</button>`
                : `<span class="chip ok">합포장 완료</span>`
            }
          </div>
          <div class="grid-cards">${entries.map((e) => buildItemCardHtml(e.it, e.idx)).join("")}</div>
        </div>`;
      })
      .join("");

    const groupList = Array.from(groups.values());
    pickupListEl.querySelectorAll(".batch-buyer-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const entries = groupList[Number(btn.dataset.gidx)] || [];
        const pendingEntries = entries.filter((e) => !e.it.picked_up);
        if (!pendingEntries.length) return;
        btn.disabled = true;
        await batchTogglePickup(pendingEntries.map((e) => e.it), true);
      });
    });
  } else {
    pickupListEl.innerHTML = visible.map((it, idx) => buildItemCardHtml(it, idx)).join("");
  }

  pickupListEl.querySelectorAll(".photo-open-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const item = visible[Number(btn.dataset.idx)];
      if (!item) return;
      const urls = photoOrigUrls(item, client);
      if (urls.length) {
        lightbox.open(urls, `${item.title || ""} · ${item.buyer_name || ""}`);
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

  bindSwipeGestures();
}

async function batchTogglePickup(itemsList, picked_up) {
  haptic(30);
  const storeId = state.activeStore;
  let queued = 0;
  for (const it of itemsList) {
    it.picked_up = picked_up;
  }
  renderList();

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
  haptic(25);
  renderList();

  try {
    await client.apiFetch(`/api/stores/${encodeURIComponent(storeId)}/pickup/toggle`, {
      method: "POST",
      body: JSON.stringify({ channel_code, item_key, picked_up }),
    });
    showToast(toastHost, picked_up ? "픽업 완료로 처리했습니다." : "픽업 대기로 되돌렸습니다.", {
      durationMs: 3200,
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
    showToast(toastHost, "통신 지연으로 기기에 임시 저장했습니다. 연결 시 자동 반영됩니다.");
  }
}

async function loadPickup() {
  if (!state.activeStore) return;
  if (!state.items.length) {
    pickupListEl.innerHTML = renderSkeletonCards(6);
  }
  await flushOfflineQueue();
  const sid = encodeURIComponent(state.activeStore);
  try {
    const res = await client.apiFetch(
      `/api/stores/${sid}/pickup/sold?channel=${encodeURIComponent(state.channel)}&period=${encodeURIComponent(state.period)}`,
    );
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
    if (err?.status === 401) {
      openAuth("토큰이 만료되었거나 폐기되었습니다. 새 토큰을 입력하세요.");
      return;
    }
    showToast(toastHost, `픽업 목록 불러오기 실패: ${err?.message || "네트워크 오류"}`, {
      durationMs: 4000,
      actionLabel: "다시 시도",
      onAction: () => void loadPickup(),
    });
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
    document.getElementById("kpiScope").textContent = scopeText;
    authOverlay.classList.remove("open");
    renderStoreTabs();
    void loadPickup();
    state.sse?.close();
    state.sse = client.connectSse({
      onStatus: (lvl, txt) => hud.setStatus(lvl, txt),
      onEvent: (evt) => {
        if (
          evt === "pickup_updated" ||
          evt === "sale_confirmed" ||
          evt === "band_sold_detected" ||
          evt === "bunjang_sold_detected"
        ) {
          pwaNotif.recordNotification("새 매장 픽업 목록이 갱신되었습니다.");
          void loadPickup();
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
  void loadPickup();
});
document.getElementById("buyerGroupToggle")?.addEventListener("change", (e) => {
  state.buyerGroup = Boolean(e.target.checked);
  renderList();
});
document.getElementById("searchInput")?.addEventListener("input", (e) => {
  state.query = e.target.value;
  renderList();
});
document.getElementById("refreshBtn")?.addEventListener("click", () => void loadPickup());
document.getElementById("logoutBtn")?.addEventListener("click", () => openAuth("새 픽업 토큰을 입력하세요."));
authForm?.addEventListener("submit", async (e) => {
  e.preventDefault();
  client.setToken(authTokenInput.value);
  authTokenInput.value = "";
  await bootstrap();
});

attachPullToRefresh(document.querySelector(".page-body"), () => loadPickup());
bootstrap();
