/**
 * Ninety-Nine OS Store Pickup Dedicated App v3.1 (PR-124 Step 3)
 * Pinch-Zoom Lightbox, Wake Lock, Buyer Grouping, 3s Undo Toast & Haptics.
 */

import { createHubClient, escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js";
import { attachPullToRefresh, renderSkeletonCards } from "/shared/gestures.js";
import { initHudBar, showToast } from "/shared/hud.js";
import { createLightbox } from "/shared/lightbox.js";
import { initPwaAndNotifications } from "/shared/pwa.js";
import { initTheme } from "/shared/theme.js";

const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};

const client = createHubClient("pickup");
const themeCtrl = initTheme("pickup", "light");
const lightbox = createLightbox();
const pwaNotif = initPwaAndNotifications({
  client,
  surface: "pickup",
  hudBtn: document.getElementById("notifOpenBtn"),
  toastHost: document.getElementById("toastHost"),
});
const toastHost = document.getElementById("toastHost");
const hud = initHudBar({
  dotEl: document.getElementById("hudDot"),
  statusEl: document.getElementById("hudStatus"),
  roleEl: document.getElementById("hudRole"),
  clockEl: document.getElementById("hudClock"),
  themeBtn: document.getElementById("themeToggleBtn"),
  themeCtrl,
  offlineBannerEl: document.getElementById("offlineBanner"),
});

const state = {
  stores: [],
  activeStore: "",
  channel: "band",
  period: "7d",
  statusFilter: "pending",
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

function storeLabel(id) {
  return STORE_LABELS[id] || id;
}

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
    if (wakeLockBtn) wakeLockBtn.innerHTML = `<span aria-hidden="true">💡</span><span class="hud-btn-label">화면유지 꺼짐</span>`;
    return;
  }
  try {
    state.wakeSentinel = await navigator.wakeLock.request("screen");
    if (wakeLockBtn) wakeLockBtn.innerHTML = `<span aria-hidden="true">🔆</span><span class="hud-btn-label">화면유지 켜짐</span>`;
  } catch {
    state.wakeLockEnabled = false;
    if (wakeLockBtn) wakeLockBtn.innerHTML = `<span aria-hidden="true">💡</span><span class="hud-btn-label">화면유지 꺼짐</span>`;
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

function buildItemCardHtml(it, idx) {
  const photos = Array.isArray(it.photos) ? it.photos : [];
  const thumbUrl = photoThumbUrl(it, client);
  const picked = Boolean(it.picked_up);
  const photoCountBadge =
    photos.length > 1
      ? `<span style="position:absolute;right:4px;bottom:4px;background:rgb(0 0 0 / 0.72);color:#fff;font-size:10px;font-weight:700;padding:1px 5px;border-radius:6px;">+${photos.length - 1}</span>`
      : "";
  return `<article class="card" style="display:flex;gap:12px;align-items:center;">
    <button type="button" class="photo-open-btn" data-idx="${idx}" style="position:relative;padding:0;border:none;background:none;cursor:pointer;flex-shrink:0;" aria-label="사진 확대 보기">
      ${
        thumbUrl
          ? `<img src="${escapeHtml(thumbUrl)}" alt="" referrerpolicy="no-referrer" loading="lazy" style="width:80px;height:80px;object-fit:cover;border-radius:10px;border:1px solid rgb(var(--theme-line));display:block;" />${photoCountBadge}`
          : `<div style="width:80px;height:80px;border-radius:10px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:22px;">🧥</div>`
      }
    </button>
    <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;">
      <div style="font-weight:800;font-size:13px;line-height:1.3;">${escapeHtml(it.title || it.item_key)}</div>
      <div style="font-size:12px;color:rgb(var(--theme-muted));">${escapeHtml(it.buyer_name || "구매자 미상")} · ${formatKrw(it.sold_price_krw)}</div>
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
  </article>`;
}

function renderList() {
  const q = state.query.trim().toLowerCase();
  const total = state.items.length;
  const doneCount = state.items.filter((i) => Boolean(i.picked_up)).length;
  const pendingCount = total - doneCount;
  document.getElementById("kpiTotal").textContent = String(total);
  document.getElementById("kpiPending").textContent = String(pendingCount);
  document.getElementById("kpiDone").textContent = String(doneCount);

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
      .map(([buyer, entries]) => {
        const sumKrw = entries.reduce((acc, e) => acc + Number(e.it.sold_price_krw || 0), 0);
        return `<div class="card" style="grid-column:1/-1;display:flex;flex-direction:column;gap:10px;">
          <div class="card-title" style="margin-bottom:0;">
            <span>👤 ${escapeHtml(buyer)} (${entries.length}건)</span>
            <span class="chip sky">${formatKrw(sumKrw)}</span>
          </div>
          <div class="grid-cards">${entries.map((e) => buildItemCardHtml(e.it, e.idx)).join("")}</div>
        </div>`;
      })
      .join("");
  } else {
    pickupListEl.innerHTML = visible.map((it, idx) => buildItemCardHtml(it, idx)).join("");
  }

  pickupListEl.querySelectorAll(".photo-open-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = visible[Number(btn.dataset.idx)];
      if (!item) return;
      const urls = photoOrigUrls(item, client);
      if (urls.length) {
        lightbox.open(urls, `${item.title || ""} · ${item.buyer_name || ""}`);
      }
    });
  });

  pickupListEl.querySelectorAll(".toggle-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await togglePickup(btn.dataset.ch, btn.dataset.key, btn.dataset.next === "1");
    });
  });
}

async function togglePickup(channel_code, item_key, picked_up) {
  const sid = encodeURIComponent(state.activeStore);
  await client.apiFetch(`/api/stores/${sid}/pickup/toggle`, {
    method: "POST",
    body: JSON.stringify({ channel_code, item_key, picked_up }),
  });
  try {
    navigator.vibrate?.(25);
  } catch {
    // Ignore unsupported vibration.
  }
  const target = state.items.find((x) => x.item_key === item_key);
  if (target) target.picked_up = picked_up;
  renderList();
  showToast(toastHost, picked_up ? "픽업 완료로 처리했습니다." : "픽업 대기로 되돌렸습니다.", {
    durationMs: 3200,
    actionLabel: "되돌리기",
    onAction: () => {
      void togglePickup(channel_code, item_key, !picked_up);
    },
  });
}

async function loadPickup() {
  if (!state.activeStore) return;
  if (!state.items.length) {
    pickupListEl.innerHTML = renderSkeletonCards(6);
  }
  const sid = encodeURIComponent(state.activeStore);
  try {
    const res = await client.apiFetch(
      `/api/stores/${sid}/pickup/sold?channel=${encodeURIComponent(state.channel)}&period=${encodeURIComponent(state.period)}`,
    );
    state.items = res.items || [];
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
  await attachPullToRefresh(document.querySelector(".page-body"), () => loadPickup());
bootstrap();
});

attachPullToRefresh(document.querySelector(".page-body"), () => loadPickup());
bootstrap();
