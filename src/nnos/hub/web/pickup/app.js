/**
 * Ninety-Nine OS Store Pickup Dedicated App v3 (PR-123 Step 2)
 * Light-first, store-scoped, fast search, 3s Undo toast & haptic feedback.
 */

import { createHubClient, escapeHtml, formatKrw } from "/shared/api.js";
import { initHudBar, showToast } from "/shared/hud.js";
import { initTheme } from "/shared/theme.js";

const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};

const client = createHubClient("pickup");
const themeCtrl = initTheme("pickup", "light");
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
  unpickedOnly: true,
  query: "",
  items: [],
  sse: null,
};

const authOverlay = document.getElementById("authOverlay");
const authForm = document.getElementById("authForm");
const authTokenInput = document.getElementById("authTokenInput");
const authMsg = document.getElementById("authMsg");
const storeTabsEl = document.getElementById("storeTabs");
const pickupListEl = document.getElementById("pickupList");

function storeLabel(id) {
  return STORE_LABELS[id] || id;
}

function openAuth(msg = "") {
  if (msg) authMsg.textContent = msg;
  authOverlay.classList.add("open");
  authTokenInput.focus();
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
      loadPickup();
    });
  });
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
    if (state.unpickedOnly && it.picked_up) return false;
    if (!q) return true;
    const hay = `${it.title || ""} ${it.brand || ""} ${it.buyer_name || ""} ${it.sku_code || ""}`.toLowerCase();
    return hay.includes(q);
  });

  if (!visible.length) {
    pickupListEl.innerHTML = `<div class="card" style="grid-column:1/-1;text-align:center;color:rgb(var(--theme-muted));padding:28px;">표시할 픽업 대기 상품이 없습니다.</div>`;
    return;
  }

  pickupListEl.innerHTML = visible
    .map((it) => {
      const photos = Array.isArray(it.photos) ? it.photos : [];
      const thumbUrl = photos.length ? client.withTokenUrl(photos[0]) : "";
      const picked = Boolean(it.picked_up);
      return `<article class="card" style="display:flex;gap:12px;align-items:center;">
        ${
          thumbUrl
            ? `<img src="${escapeHtml(thumbUrl)}" alt="" referrerpolicy="no-referrer" loading="lazy" style="width:76px;height:76px;object-fit:cover;border-radius:10px;border:1px solid rgb(var(--theme-line));flex-shrink:0;" />`
            : `<div style="width:76px;height:76px;border-radius:10px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:22px;flex-shrink:0;">🧥</div>`
        }
        <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;">
          <div style="font-weight:800;font-size:13px;line-height:1.3;">${escapeHtml(it.title || it.item_key)}</div>
          <div style="font-size:12px;color:rgb(var(--theme-muted));">${escapeHtml(it.buyer_name || "구매자 미상")} · ${formatKrw(it.sold_price_krw)}</div>
          <div style="display:flex;align-items:center;gap:6px;margin-top:4px;">
            <button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn"
              data-ch="${escapeHtml(it.channel_code || state.channel)}"
              data-key="${escapeHtml(it.item_key)}"
              data-next="${picked ? "0" : "1"}">
              ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
            </button>
          </div>
        </div>
      </article>`;
    })
    .join("");

  pickupListEl.querySelectorAll(".toggle-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const ch = btn.dataset.ch;
      const key = btn.dataset.key;
      const nextVal = btn.dataset.next === "1";
      await togglePickup(ch, key, nextVal);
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
  const sid = encodeURIComponent(state.activeStore);
  const res = await client.apiFetch(
    `/api/stores/${sid}/pickup/sold?channel=${encodeURIComponent(state.channel)}&period=${encodeURIComponent(state.period)}`,
  );
  state.items = res.items || [];
  renderList();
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
    await loadPickup();
    state.sse?.close();
    state.sse = client.connectSse({
      onStatus: (lvl, txt) => hud.setStatus(lvl, txt),
      onEvent: (evt) => {
        if (evt === "pickup_updated" || evt === "sale_confirmed" || evt === "band_sold_detected" || evt === "bunjang_sold_detected") {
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
document.getElementById("periodSelect")?.addEventListener("change", (e) => {
  state.period = e.target.value;
  void loadPickup();
});
document.getElementById("unpickedOnly")?.addEventListener("change", (e) => {
  state.unpickedOnly = Boolean(e.target.checked);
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

bootstrap();
