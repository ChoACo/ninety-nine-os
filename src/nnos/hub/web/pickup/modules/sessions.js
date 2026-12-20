/**
 * Store Pickup Floor App v4.1 — Consolidated & Damine Unconfirmed session controllers.
 */
import { escapeHtml } from "/shared/api.js?v=341";
import { showToast } from "/shared/hud.js";
import { client, hooks, lightbox, sheet, state, storeLabel, toastHost } from "../core/context.js?v=341";

let consolidatedCtrl = null;
let consolidatedHostEl = null;
let consolidatedNavEl = null;
let unconfirmedCtrl = null;
let unconfirmedHostEl = null;
let unconfirmedTabBtn = null;
let unconfirmedPopupEl = null;
let unconfirmedPopupShown = false;
let unconfirmedPendingCount = 0;

export function removeUnconfirmedPopup() {
  if (unconfirmedPopupEl) {
    unconfirmedPopupEl.remove();
    unconfirmedPopupEl = null;
  }
}

export function removeUnconfirmedSessionDom() {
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

export function showUnconfirmedWarningPopup(count) {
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

export function syncUnconfirmedSessionUi(data, { allowPopup = false } = {}) {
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

export async function checkDamineUnconfirmedQueue({ allowPopup = false, force = false } = {}) {
  if (!state.canAccessConsolidated) return;
  try {
    if (force) {
      client.invalidateCache("/api/stores/damine/band/winner-mention/review-queue");
    }
    const res = await client.apiFetchCached(
      "/api/stores/damine/band/winner-mention/review-queue",
      { force, ttlMs: 4000 },
    );
    syncUnconfirmedSessionUi(res, { allowPopup });
  } catch {
    // Non-admin/non-damine or offline: keep zero DOM.
  }
}

export function teardownConsolidatedSession() {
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

export async function switchPickupSession(mode) {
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
      const mod = await import("/shared/consolidated_view.js?v=341");
      consolidatedCtrl = mod.createConsolidatedBuyerView({
        container: consolidatedHostEl,
        client,
        lightbox,
        showToast: (msg, kind) =>
          showToast(toastHost, msg, {
            kind: kind === "error" ? "error" : kind === "warning" ? "warning" : "success",
            durationMs: kind === "error" ? 4000 : 2400,
          }),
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
      const mod = await import("/shared/unconfirmed_winner_view.js?v=341");
      unconfirmedCtrl = mod.createUnconfirmedWinnerView({
        container: unconfirmedHostEl,
        client,
        showToast: (msg, kind) =>
          showToast(toastHost, msg, {
            kind: kind === "error" ? "error" : kind === "warning" ? "warning" : "success",
            durationMs: kind === "error" ? 4000 : 2400,
          }),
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
    void hooks.loadPickup();
  }
}

export function mountConsolidatedSessionIfAllowed(me) {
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

export function refreshConsolidatedIfActive() {
  if (state.sessionMode === "consolidated" && consolidatedCtrl) {
    void consolidatedCtrl.refresh();
    return true;
  }
  return false;
}

export function refreshUnconfirmedIfActive() {
  if (state.sessionMode === "unconfirmed" && unconfirmedCtrl) {
    void unconfirmedCtrl.refresh();
    return true;
  }
  return false;
}

export function refreshActiveSessionOrPickup() {
  if (state.sessionMode === "consolidated" && consolidatedCtrl) {
    return consolidatedCtrl.refresh();
  }
  if (state.sessionMode === "unconfirmed" && unconfirmedCtrl) {
    return unconfirmedCtrl.refresh();
  }
  return hooks.loadPickup();
}
