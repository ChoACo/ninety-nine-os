/**
 * Ninety-Nine OS Admin Command Center v3.2 — Thin Modular Entry Point.
 */
import { escapeHtml } from "/shared/api.js?v=341";
import { initBackNav } from "/shared/backnav.js";
import { enforceApkOrAllowedIpGate } from "/shared/access_gate.js?v=341";
import { openQrScanner } from "/shared/qr_scanner.js?v=341";
import { attachPullToRefresh } from "/shared/gestures.js?v=341";
import { showToast } from "/shared/hud.js";

import {
  authForm,
  authTokenInput,
  client,
  closeAuth,
  hooks,
  hud,
  openAuth,
  pwaNotif,
  state,
  storeLabel,
  storeTabsEl,
  toastHost,
} from "./core/context.js?v=341";
import {
  refreshLiveOpsCardOnly,
  updateLiveBandJob,
  updateLiveRotJob,
  updateMobileNavIndicators,
} from "./core/live_ops.js?v=341";
import "./core/qr_modal.js?v=341";
import { renderControlView } from "./tabs/control.js?v=341";
import { renderInventoryView } from "./tabs/inventory.js?v=341";
import { renderBandView } from "./tabs/band.js?v=341";
import { renderRotationView } from "./tabs/rotation.js?v=341";
import { renderAiCoachView } from "./tabs/ai_coach.js?v=341";
import { renderSystemView } from "./tabs/system.js?v=341";

function renderStoreTabs() {
  storeTabsEl.innerHTML = state.stores
    .map(
      (sid) =>
        `<button type="button" class="store-tab ${sid === state.activeStore ? "active" : ""}" data-store="${escapeHtml(sid)}">${escapeHtml(storeLabel(sid))}</button>`,
    )
    .join("");
  storeTabsEl.querySelectorAll(".store-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.activeStore === btn.dataset.store) return;
      state.activeStore = btn.dataset.store;
      try {
        localStorage.setItem("nnos_last_store_admin", state.activeStore);
      } catch {
        // Ignore storage errors.
      }
      state.rotSelected.clear();
      renderStoreTabs();
      void refreshActiveTab({ force: true });
    });
  });
}

const ADMIN_TAB_TITLES = {
  control: "관제 대시보드",
  inventory: "통합재고 관리",
  band: "네이버 밴드",
  rotation: "로테이션 발행",
  "ai-coach": "AI 경영 코치",
  system: "토큰 · 서버",
};

function switchTab(tab) {
  const changed = state.activeTab !== tab;
  state.activeTab = tab;
  if (changed) {
    try {
      window.scrollTo({ top: 0, behavior: "instant" });
    } catch {
      window.scrollTo(0, 0);
    }
  }
  const titleEl = document.getElementById("adminTabTitle");
  if (titleEl) titleEl.textContent = ADMIN_TAB_TITLES[tab] || "관제 대시보드";
  document.querySelectorAll(".nav-item[data-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  document.querySelectorAll(".view-pane").forEach((el) => {
    el.style.display = el.id === `view-${tab}` ? "" : "none";
  });
  // Instant switch: keep already-rendered DOM for same store and revalidate in background if > 2.5s old
  const key = `${state.activeStore}:${tab}`;
  const renderedSameStore = state.tabRenderedStore[tab] === state.activeStore;
  const ageMs = Date.now() - (state.tabLastFetchedAt[key] || 0);
  if (changed && renderedSameStore && ageMs < 2500) {
    return;
  }
  void refreshActiveTab({ force: !renderedSameStore });
}

function invalidateStoreAndRefresh(eventStoreId, delayMs = 300) {
  const sid = String(eventStoreId || "");
  if (sid && sid !== "all" && sid !== state.activeStore) {
    return;
  }
  client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
  client.invalidateCache("/api/consolidated/");
  scheduleSseRefresh(delayMs);
}

function scheduleSseRefresh(delayMs = 450) {
  client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
  client.invalidateCache("/api/consolidated/");
  if (state.sseRefreshTimer) clearTimeout(state.sseRefreshTimer);
  state.sseRefreshTimer = window.setTimeout(() => {
    state.sseRefreshTimer = null;
    if (!document.hidden) void refreshActiveTab({ force: true });
  }, delayMs);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && client.getToken() && state.activeStore) {
    client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
    void refreshActiveTab({ force: false });
  }
});

client.startBuildVersionWatch((newBuild) => {
  showToast(toastHost, `서버가 새 버전(${newBuild})으로 업데이트되었습니다.`, {
    kind: "info",
    durationMs: 0,
    actionLabel: "새로고침",
    onAction: () => window.location.reload(),
  });
});

function scheduleLiveOpsRefresh(delayMs = 450) {
  if (state.liveOpsDebounceTimer) clearTimeout(state.liveOpsDebounceTimer);
  state.liveOpsDebounceTimer = window.setTimeout(() => {
    state.liveOpsDebounceTimer = null;
    if (!document.hidden) void refreshLiveOpsCardOnly();
  }, delayMs);
}

function handleSessionExpired(msg) {
  if (state.sse) {
    try {
      state.sse.close();
    } catch {
      // Ignore SSE close errors.
    }
    state.sse = null;
  }
  hud.setStatus("err", "미인증");
  openAuth(msg);
}

async function refreshActiveTab({ force = false } = {}) {
  const tab = state.activeTab;
  const store = state.activeStore;
  if (state.tabAbort) {
    try {
      state.tabAbort.abort();
    } catch {
      // Ignore abort errors.
    }
  }
  const ac = new AbortController();
  state.tabAbort = ac;
  const seq = ++state.navSeq;
  try {
    if (tab === "control") await renderControlView(ac.signal);
    else if (tab === "inventory") await renderInventoryView(ac.signal);
    else if (tab === "band") await renderBandView(ac.signal);
    else if (tab === "rotation") await renderRotationView(ac.signal);
    else if (tab === "ai-coach") await renderAiCoachView(ac.signal);
    else if (tab === "system") await renderSystemView(ac.signal);
    if (seq === state.navSeq) {
      state.tabRenderedStore[tab] = store;
      state.tabLastFetchedAt[`${store}:${tab}`] = Date.now();
    }
  } catch (err) {
    if (err?.name === "AbortError" || ac.signal.aborted || seq !== state.navSeq) {
      return;
    }
    if (err.status === 401) {
      handleSessionExpired("토큰이 유효하지 않습니다. 다시 입력하세요.");
    } else if (err.status === 403) {
      handleSessionExpired("관리자 권한이 없는 토큰입니다. 픽업 전용 토큰은 /pickup을 이용해 주세요.");
    } else if (force || !state.tabRenderedStore[tab]) {
      showToast(toastHost, `불러오기 실패: ${err.message}`, { kind: "error" });
    }
  } finally {
    if (state.tabAbort === ac) state.tabAbort = null;
  }
}

async function bootstrap(gatePromise = null) {
  client.captureUrlToken();
  const gateOk = await (gatePromise ?? Promise.resolve(true));
  if (!gateOk) return;
  if (!client.getToken()) {
    openAuth();
    return;
  }
  try {
    const cachedStore = (() => {
      try {
        return localStorage.getItem("nnos_last_store_admin") || state.activeStore || "ninety_nine";
      } catch {
        return state.activeStore || "ninety_nine";
      }
    })();
    if (state.activeTab === "control" && cachedStore) {
      const cSid = encodeURIComponent(cachedStore);
      void client.apiFetchCached(`/api/stores/${cSid}/mission-control`).catch(() => {});
      void client.apiFetchCached(`/api/stores/${cSid}/live-ops`).catch(() => {});
    }
    const [me, storeRes] = await Promise.all([
      client.whoami(),
      client.apiFetch("/api/stores"),
    ]);
    if (!me.is_admin) {
      handleSessionExpired("현재 토큰은 매장 픽업 전용입니다. 아래 버튼으로 /pickup으로 이동하세요.");
      return;
    }
    hud.setRoleBadge(me.label || "관리자", "admin");
    state.stores = storeRes.stores || [];
    if (state.stores.includes(cachedStore)) {
      state.activeStore = cachedStore;
    } else if (state.stores.length && !state.stores.includes(state.activeStore)) {
      state.activeStore = state.stores[0];
    }
    try {
      localStorage.setItem("nnos_last_store_admin", state.activeStore);
    } catch {
      // Ignore storage errors.
    }
    closeAuth();
    renderStoreTabs();
    await refreshActiveTab();
    // Idle-warm adjacent tabs so first click on Pickup / Band renders in 0ms
    const warmAdjacentTabs = () => {
      if (!state.activeStore || document.hidden) return;
      const enc = encodeURIComponent(state.activeStore);
      client.prefetch(`/api/stores/${enc}/band/overview`);
    };
    if (typeof window.requestIdleCallback === "function") {
      window.requestIdleCallback(warmAdjacentTabs, { timeout: 1500 });
    } else {
      window.setTimeout(warmAdjacentTabs, 600);
    }
    state.sse?.close();
    state.sse = client.connectSse({
      onStatus: (lvl, txt) => hud.setStatus(lvl, txt),
      onAuthError: (msg) => handleSessionExpired(msg),
      onEvent: (evt, data) => {
        if (evt === "band_scan_progress") {
          const p = data.payload || {};
          const cur = p.progress_current ?? p.done;
          const tot = p.progress_total ?? p.total;
          const pct = p.progress_pct;
          const label =
            tot > 0
              ? `밴드 스캔 ${cur ?? 0}/${tot}${pct != null ? ` (${pct}%)` : ""}`
              : `밴드 스캔 ${p.message || "진행 중"}`;
          hud.setJob(label);
          updateLiveBandJob(p);
          updateMobileNavIndicators({ bandScanRunning: true });
        } else if (evt === "band_scan_finished") {
          hud.setJob("");
          updateLiveBandJob(data.payload || { status: "DONE", progress_pct: 100, result_summary: "밴드 스캔 완료" });
          updateMobileNavIndicators({ bandScanRunning: false });
          showToast(toastHost, "밴드 스캔이 완료되었습니다.", {
            kind: "success",
            durationMs: 4500,
            actionLabel: "결과 보기",
            onAction: () => switchTab("band"),
          });
          pwaNotif.recordNotification("밴드 스캔 완료");
          invalidateStoreAndRefresh(data?.store_id, 150);
        } else if (evt === "rotation_publish_progress" || evt === "band_rotation_progress") {
          const p = data.payload || {};
          const cur = p.completed_count ?? p.progress_current ?? p.done;
          const tot = p.requested_count ?? p.progress_total ?? p.total;
          hud.setJob(tot > 0 ? `로테이션 발행 ${cur ?? 0}/${tot}` : "로테이션 발행 진행 중");
          updateLiveRotJob(p);
          updateMobileNavIndicators({ rotPublishRunning: true });
        } else if (evt === "rotation_publish_finished" || evt === "band_rotation_finished") {
          const p = data.payload || { status: "DONE", progress_pct: 100, result_summary: "예약 발행 완료" };
          hud.setJob("");
          if (Array.isArray(p.failed) && p.failed.length > 0) {
            p.failed.forEach((f) => {
              const sid_f = String(f?.sku_id || "").trim();
              if (sid_f) state.rotSelected.add(sid_f);
            });
          }
          updateLiveRotJob(p);
          updateMobileNavIndicators({ rotPublishRunning: false });
          showToast(
            toastHost,
            Array.isArray(p.failed) && p.failed.length > 0
              ? `예약 발행 완료 (실패 ${p.failed.length}건 자동 재선택됨)`
              : "로테이션 예약 발행이 완료되었습니다.",
            {
              kind: Array.isArray(p.failed) && p.failed.length > 0 ? "warning" : "success",
              durationMs: 4500,
              actionLabel: "결과 보기",
              onAction: () => switchTab("rotation"),
            },
          );
          invalidateStoreAndRefresh(data?.store_id, 150);
        } else if (evt === "bunjang_sync_progress") {
          const p = data.payload || {};
          hud.setJob(p.message || "서버 PC 번개장터 동기화 진행 중...");
          scheduleLiveOpsRefresh(600);
        } else if (evt === "bunjang_sync_finished") {
          const p = data.payload || {};
          hud.setJob("");
          const failed = String(p.status || "").toUpperCase() === "FAILED";
          showToast(
            toastHost,
            failed
              ? `번개장터 동기화 실패: ${p.error || p.message || "오류"}`
              : p.result_summary || p.message || "번개장터 동기화가 완료되었습니다.",
            { kind: failed ? "error" : "success", durationMs: 4800 },
          );
          scheduleLiveOpsRefresh(450);
          invalidateStoreAndRefresh(data?.store_id, 150);
        } else if (evt === "sku_synced" || evt === "media_synced" || evt === "live_ops_refreshed") {
          scheduleLiveOpsRefresh(350);
        } else if (evt === "band_overview_refreshed") {
          if (state.activeTab === "band") {
            invalidateStoreAndRefresh(data?.store_id, 150);
          }
        } else if (evt === "damine_unconfirmed_winner_alert") {
          const p = data.payload || {};
          showToast(toastHost, p.message || "다미네 미확인 낙찰자 확인이 필요합니다.", {
            kind: "warning",
            durationMs: 6500,
          });
          invalidateStoreAndRefresh(data?.store_id, 250);
        } else if (
          evt === "damine_comment_permission" ||
          evt === "damine_winner_mention_finished" ||
          evt === "damine_tie_break_applied" ||
          evt === "closing_result" ||
          evt === "band_session_alert"
        ) {
          const p = data.payload || {};
          if (p.message) {
            showToast(toastHost, p.message, {
              kind: evt === "band_session_alert" ? "warning" : "info",
              durationMs: 5000,
            });
          }
          scheduleLiveOpsRefresh(300);
          invalidateStoreAndRefresh(data?.store_id, 300);
        } else if (evt === "token_rotated") {
          void client.whoami().catch((err) => {
            if (err?.status === 401 || err?.status === 403) {
              handleSessionExpired("마스터 토큰이 회전되었습니다. 새 토큰으로 다시 인증하세요.");
            }
          });
        } else if (
          evt === "hub_token_created" ||
          evt === "hub_token_rotated" ||
          evt === "hub_token_revoked"
        ) {
          client.invalidateCache("/api/hub/tokens");
          if (state.activeTab === "system") {
            void refreshActiveTab({ force: true });
          }
        } else if (
          evt === "ledger_changed" ||
          evt === "pickup_updated" ||
          evt === "sale_confirmed" ||
          evt === "band_posts_synced" ||
          evt === "band_updated" ||
          evt === "rotation_start_price_updated" ||
          evt === "clockwork_finished" ||
          evt === "clockwork_state_changed" ||
          evt === "exception_resolved" ||
          evt === "band_sold_detected" ||
          evt === "bunjang_sold_detected"
        ) {
          invalidateStoreAndRefresh(data?.store_id, 300);
        }
      },
    });
  } catch (err) {
    openAuth(err.status === 401 ? "인증에 실패했습니다. 관리자 토큰을 확인하세요." : err.message);
  }
}

document.getElementById("adminLogoutBtn")?.addEventListener("click", () => {
  if (!window.confirm("현재 기기에서 관리자 세션을 로그아웃할까요?")) return;
  client.setToken("");
  state.tabRenderedStore = {};
  state.tabLastFetchedAt = {};
  handleSessionExpired("로그아웃되었습니다. 관리자 토큰을 입력해 다시 연결하세요.");
});

document.querySelectorAll(".nav-item[data-tab]").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});
document.querySelectorAll("[data-open-pickup='1']").forEach((link) => {
  link.addEventListener("click", (e) => {
    e.preventDefault();
    const tok = client.getToken();
    if (!tok) {
      window.location.href = "/pickup";
      return;
    }
    try {
      const payload = btoa(
        unescape(encodeURIComponent(JSON.stringify({ t: tok, s: state.activeStore }))),
      )
        .replace(/\+/g, "-")
        .replace(/\//g, "_")
        .replace(/=+$/, "");
      window.location.href = `/pickup#nnos_handoff=${payload}`;
    } catch {
      window.location.href = "/pickup";
    }
  });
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
attachPullToRefresh(document.querySelector(".page-body"), () => refreshActiveTab());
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


hooks.refreshActiveTab = refreshActiveTab;
hooks.switchTab = switchTab;
