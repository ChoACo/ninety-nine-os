/**
 * Ninety-Nine OS Admin Command Center v3 (PR-123 Step 2)
 */

import { createHubClient, escapeHtml, formatKrw } from "/shared/api.js";
import { initHudBar, showToast } from "/shared/hud.js";
import { initTheme } from "/shared/theme.js";

const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};

const client = createHubClient("admin");
const themeCtrl = initTheme("admin", "dark");
const toastHost = document.getElementById("toastHost");
const hud = initHudBar({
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

const state = {
  stores: [],
  activeStore: "ninety_nine",
  activeTab: "control",
  sse: null,
};

const authOverlay = document.getElementById("authOverlay");
const authForm = document.getElementById("authForm");
const authTokenInput = document.getElementById("authTokenInput");
const authMsg = document.getElementById("authMsg");
const storeTabsEl = document.getElementById("storeTabs");

function storeLabel(id) {
  return STORE_LABELS[id] || id;
}

function openAuth(msg = "") {
  if (msg) authMsg.textContent = msg;
  authOverlay.classList.add("open");
  authTokenInput.focus();
}

function closeAuth() {
  authOverlay.classList.remove("open");
}

function renderStoreTabs() {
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
      refreshActiveTab();
    });
  });
}

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".nav-item[data-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  document.querySelectorAll(".view-pane").forEach((el) => {
    el.style.display = el.id === `view-${tab}` ? "" : "none";
  });
  refreshActiveTab();
}

async function renderControlView() {
  const host = document.getElementById("view-control");
  const sid = encodeURIComponent(state.activeStore);
  const [mc, excData, cw] = await Promise.all([
    client.apiFetch(`/api/stores/${sid}/mission-control`),
    client.apiFetch(`/api/stores/${sid}/exceptions`),
    client.apiFetch(`/api/stores/${sid}/clockwork?limit=10`),
  ]);
  const summary = mc.summary || mc || {};
  const exceptions = excData.items || [];
  const badge = document.getElementById("excBadgeSide");
  if (badge) {
    badge.style.display = exceptions.length > 0 ? "" : "none";
    badge.textContent = String(exceptions.length);
  }
  const paused = Boolean(cw.paused);
  host.innerHTML = `
    <div class="grid-kpi">
      <div class="kpi-tile"><div class="kpi-label">판매중 재고</div><div class="kpi-val">${escapeHtml(summary.active_count ?? summary.listed_count ?? 0)}</div></div>
      <div class="kpi-tile"><div class="kpi-label">예외 승인 대기</div><div class="kpi-val">${exceptions.length}</div></div>
      <div class="kpi-tile"><div class="kpi-label">자율 톱니바퀴</div><div class="kpi-val">${paused ? "일시정지" : "가동 중"}</div></div>
      <div class="kpi-tile"><div class="kpi-label">활성 스토어</div><div class="kpi-val" style="font-size:16px;">${escapeHtml(storeLabel(state.activeStore))}</div></div>
    </div>
    <div class="grid-split">
      <div class="card">
        <div class="card-title">
          <span>예외 승인함 (${exceptions.length})</span>
          <div style="display:flex;gap:6px;">
            <button type="button" class="btn" id="cwToggleBtn">${paused ? "▶ 자율 재개" : "⏸ 일시정지"}</button>
            <button type="button" class="btn btn-primary" id="cwRunBtn">⚡ 지금 1회 실행</button>
          </div>
        </div>
        ${
          exceptions.length === 0
            ? `<div style="color:rgb(var(--theme-muted));font-size:13px;">처리할 예외 항목이 없습니다.</div>`
            : `<div class="grid-cards">${exceptions
                .slice(0, 12)
                .map(
                  (it) => `<div class="kpi-tile">
                    <div style="font-weight:700;font-size:13px;">${escapeHtml(it.title || it.sku_code || it.item_id)}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));margin-top:3px;">${escapeHtml(it.reason || it.kind || "")}</div>
                  </div>`,
                )
                .join("")}</div>`
        }
      </div>
      <div class="card">
        <div class="card-title"><span>최근 자율 활동</span></div>
        <div style="display:flex;flex-direction:column;gap:6px;">
          ${(cw.recent_activity || [])
            .slice(0, 8)
            .map(
              (act) => `<div style="font-size:12px;display:flex;justify-content:space-between;gap:8px;border-bottom:1px solid rgb(var(--theme-line));padding-bottom:6px;">
                <span>${escapeHtml(act.message || act.gear_id || act.event || "활동")}</span>
                <span style="color:rgb(var(--theme-muted));font-family:var(--font-mono);font-size:11px;">${escapeHtml((act.timestamp || "").slice(11, 19))}</span>
              </div>`,
            )
            .join("") || `<div style="color:rgb(var(--theme-muted));font-size:12px;">최근 활동 기록 없음</div>`}
        </div>
      </div>
    </div>
  `;
  document.getElementById("cwToggleBtn")?.addEventListener("click", async () => {
    await client.apiFetch(`/api/stores/${sid}/clockwork/${paused ? "resume" : "pause"}`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    showToast(toastHost, paused ? "자율 엔진을 재개했습니다." : "자율 엔진을 일시정지했습니다.");
    refreshActiveTab();
  });
  document.getElementById("cwRunBtn")?.addEventListener("click", async () => {
    await client.apiFetch(`/api/stores/${sid}/clockwork/run`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    showToast(toastHost, "자율 1회 실행을 요청했습니다.");
  });
}

async function renderPickupView() {
  const host = document.getElementById("view-pickup");
  const sid = encodeURIComponent(state.activeStore);
  const data = await client.apiFetch(`/api/stores/${sid}/pickup/sold?channel=band&period=7d`);
  const items = data.items || [];
  host.innerHTML = `
    <div class="card">
      <div class="card-title">
        <span>매장 픽업 (${items.length}건 · 최근 7일 밴드)</span>
        <a href="/pickup" class="btn btn-primary">픽업 전용 앱 열기 ↗</a>
      </div>
      <div class="grid-cards">
        ${
          items
            .slice(0, 24)
            .map(
              (it) => `<div class="kpi-tile" style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
                <div style="min-width:0;">
                  <div style="font-weight:700;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(it.title || it.item_key)}</div>
                  <div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(it.buyer_name || "")} · ${formatKrw(it.sold_price_krw)}</div>
                </div>
                <span class="chip ${it.picked_up ? "ok" : "warn"}">${it.picked_up ? "픽업완료" : "대기"}</span>
              </div>`,
            )
            .join("") || `<div style="color:rgb(var(--theme-muted));">표시할 픽업 항목이 없습니다.</div>`
        }
      </div>
    </div>
  `;
}

async function renderBandView() {
  const host = document.getElementById("view-band");
  const sid = encodeURIComponent(state.activeStore);
  const data = await client.apiFetch(`/api/stores/${sid}/band/overview?limit=30`);
  const items = data.items || data.posts || [];
  host.innerHTML = `
    <div class="card">
      <div class="card-title">
        <span>네이버밴드 현황 (${items.length})</span>
        <button type="button" class="btn btn-primary" id="bandScanBtn">🔍 증분 스캔 (3일)</button>
      </div>
      <div class="grid-cards">
        ${
          items
            .slice(0, 18)
            .map(
              (p) => `<div class="kpi-tile">
                <div style="font-weight:700;font-size:13px;">${escapeHtml(p.title || p.band_pid || "")}</div>
                <div style="font-size:11px;color:rgb(var(--theme-muted));margin-top:4px;">${escapeHtml(p.status || "")} · ${formatKrw(p.price_krw)}</div>
              </div>`,
            )
            .join("") || `<div style="color:rgb(var(--theme-muted));">표시할 밴드 게시물이 없습니다.</div>`
        }
      </div>
    </div>
  `;
  document.getElementById("bandScanBtn")?.addEventListener("click", async () => {
    await client.apiFetch(`/api/stores/${sid}/band/scan/start`, {
      method: "POST",
      body: JSON.stringify({ mode: "incremental", days: 3 }),
    });
    hud.setJob("밴드 3일 증분 스캔 진행 중...");
    showToast(toastHost, "밴드 3일 증분 스캔을 시작했습니다.");
  });
}

async function renderRotationView() {
  const host = document.getElementById("view-rotation");
  const sid = encodeURIComponent(state.activeStore);
  const data = await client.apiFetch(`/api/stores/${sid}/rotation/candidates?limit=30`);
  const items = data.items || [];
  host.innerHTML = `
    <div class="card">
      <div class="card-title"><span>로테이션 후보 (${items.length})</span></div>
      <div class="grid-cards">
        ${
          items
            .slice(0, 18)
            .map(
              (c) => `<div class="kpi-tile">
                <div style="font-weight:700;font-size:13px;">${escapeHtml(c.title || c.sku_code || "")}</div>
                <div style="font-size:11px;color:rgb(var(--theme-muted));margin-top:4px;">${escapeHtml(c.brand || "")} · ${formatKrw(c.price_krw)}</div>
              </div>`,
            )
            .join("") || `<div style="color:rgb(var(--theme-muted));">로테이션 후보가 없습니다.</div>`
        }
      </div>
    </div>
  `;
}

async function renderSystemView() {
  const host = document.getElementById("view-system");
  const [diag, tokData] = await Promise.all([
    client.apiFetch("/api/hub/diagnostics"),
    client.apiFetch("/api/hub/tokens"),
  ]);
  const tokens = tokData.tokens || [];
  const origin = window.location.origin;
  host.innerHTML = `
    <div class="grid-split">
      <div class="card">
        <div class="card-title"><span>매장 픽업 토큰 발급 (스코프 분리)</span></div>
        <form id="createTokForm" style="display:grid;gap:8px;">
          <input id="tokLabel" class="input" placeholder="이름 (예: 다미네 매장 폰, 어머니 픽업용)" />
          <select id="tokScope" class="select">
            <option value="all">전체 매장 (나인티나인 + 다미네)</option>
            <option value="ninety_nine">나인티나인 전용</option>
            <option value="damine">다미네옷가게 전용</option>
          </select>
          <button type="submit" class="btn btn-primary">+ 픽업 전용 토큰 발급</button>
        </form>
        <div style="margin-top:14px;display:flex;flex-direction:column;gap:8px;">
          ${
            tokens
              .map((t) => {
                const fullUrl = `${origin}${t.pairing_path}`;
                return `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <strong>${escapeHtml(t.label)}</strong>
                    <span class="chip ok">${escapeHtml(t.store_scope === "all" ? "전체" : storeLabel(t.store_scope))}</span>
                  </div>
                  <div style="font-family:var(--font-mono);font-size:11px;color:rgb(var(--theme-muted));word-break:break-all;">${escapeHtml(fullUrl)}</div>
                  <div style="display:flex;gap:6px;flex-wrap:wrap;">
                    <button type="button" class="btn copy-tok-btn" data-url="${escapeHtml(fullUrl)}">링크 복사</button>
                    <button type="button" class="btn rot-tok-btn" data-id="${escapeHtml(t.token_id)}">재발급</button>
                    <button type="button" class="btn btn-danger rev-tok-btn" data-id="${escapeHtml(t.token_id)}">폐기</button>
                  </div>
                </div>`;
              })
              .join("") || `<div style="color:rgb(var(--theme-muted));font-size:12px;">발급된 픽업 전용 토큰이 없습니다.</div>`
          }
        </div>
      </div>
      <div class="card">
        <div class="card-title"><span>24시간 허브 서버 제어</span></div>
        <div style="font-size:12px;color:rgb(var(--theme-muted));margin-bottom:10px;">
          가동 스토어: ${escapeHtml((diag.stores || state.stores).join(", "))}
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;">
          <button type="button" class="btn" id="hubBackupBtn">💾 지금 DB 백업</button>
          <button type="button" class="btn" id="hubChromeBtn">🧹 크롬 정리</button>
          <button type="button" class="btn btn-primary" id="hubUpdateBtn">⬆ 원격 업데이트</button>
        </div>
      </div>
    </div>
  `;

  document.getElementById("createTokForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const label = document.getElementById("tokLabel").value.trim();
    const store_scope = document.getElementById("tokScope").value;
    await client.apiFetch("/api/hub/tokens", {
      method: "POST",
      body: JSON.stringify({ label, role: "pickup", store_scope }),
    });
    showToast(toastHost, "새 매장 픽업 토큰을 발급했습니다.");
    renderSystemView();
  });

  host.querySelectorAll(".copy-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.url);
        showToast(toastHost, "픽업 접속 링크를 복사했습니다.");
      } catch {
        showToast(toastHost, btn.dataset.url);
      }
    });
  });
  host.querySelectorAll(".rot-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/rotate`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      showToast(toastHost, "토큰을 재발급했습니다.");
      renderSystemView();
    });
  });
  host.querySelectorAll(".rev-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/revoke`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      showToast(toastHost, "토큰을 즉시 폐기했습니다.");
      renderSystemView();
    });
  });

  document.getElementById("hubBackupBtn")?.addEventListener("click", async () => {
    await client.apiFetch("/api/hub/backup/run", { method: "POST", body: JSON.stringify({}) });
    showToast(toastHost, "SQLite 백업을 완료했습니다.");
  });
  document.getElementById("hubChromeBtn")?.addEventListener("click", async () => {
    await client.apiFetch("/api/hub/chrome/cleanup", { method: "POST", body: JSON.stringify({}) });
    showToast(toastHost, "유휴 크롬 프로세스를 정리했습니다.");
  });
  document.getElementById("hubUpdateBtn")?.addEventListener("click", async () => {
    const res = await client.apiFetch("/api/hub/self-update", {
      method: "POST",
      body: JSON.stringify({}),
    });
    showToast(toastHost, res.updated ? "업데이트 완료, 5초 후 재기동됩니다." : "이미 최신 버전입니다.");
  });
}

async function refreshActiveTab() {
  try {
    if (state.activeTab === "control") await renderControlView();
    else if (state.activeTab === "pickup") await renderPickupView();
    else if (state.activeTab === "band") await renderBandView();
    else if (state.activeTab === "rotation") await renderRotationView();
    else if (state.activeTab === "system") await renderSystemView();
  } catch (err) {
    if (err.status === 401) {
      openAuth("토큰이 유효하지 않습니다. 다시 입력하세요.");
    } else if (err.status === 403) {
      openAuth("관리자 권한이 없는 토큰입니다. 픽업 전용 토큰은 /pickup을 이용해 주세요.");
    } else {
      showToast(toastHost, `불러오기 실패: ${err.message}`);
    }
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
    if (!me.is_admin) {
      openAuth("현재 토큰은 매장 픽업 전용입니다. 아래 버튼으로 /pickup으로 이동하세요.");
      return;
    }
    hud.setRoleBadge(me.label || "관리자", "admin");
    const storeRes = await client.apiFetch("/api/stores");
    state.stores = storeRes.stores || [];
    if (state.stores.length && !state.stores.includes(state.activeStore)) {
      state.activeStore = state.stores[0];
    }
    closeAuth();
    renderStoreTabs();
    await refreshActiveTab();
    state.sse?.close();
    state.sse = client.connectSse({
      onStatus: (lvl, txt) => hud.setStatus(lvl, txt),
      onEvent: (evt, data) => {
        if (evt === "band_scan_progress") {
          hud.setJob(`밴드 스캔 ${data.payload?.done ?? ""}/${data.payload?.total ?? ""}`);
        } else if (evt === "band_scan_finished") {
          hud.setJob("");
          showToast(toastHost, "밴드 스캔이 완료되었습니다.");
          refreshActiveTab();
        } else if (evt === "pickup_updated" || evt === "sale_confirmed") {
          refreshActiveTab();
        }
      },
    });
  } catch (err) {
    openAuth(err.status === 401 ? "인증에 실패했습니다. 관리자 토큰을 확인하세요." : err.message);
  }
}

document.querySelectorAll(".nav-item[data-tab]").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});
document.getElementById("refreshBtn")?.addEventListener("click", () => refreshActiveTab());
document.getElementById("logoutBtn")?.addEventListener("click", () => openAuth("새 토큰을 입력하세요."));
authForm?.addEventListener("submit", async (e) => {
  e.preventDefault();
  client.setToken(authTokenInput.value);
  authTokenInput.value = "";
  await bootstrap();
});

bootstrap();
