/**
 * Ninety-Nine OS Admin Command Center v3.1 (PR-124 Step 3)
 * Full practical OS control: Exception actions, Band scan, Rotation publisher,
 * Scoped Token & QR Manager, Pinch-Zoom Lightbox, and Live Hub Log Viewer.
 */

import { createHubClient, escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js";
import { initBackNav, popOverlay, pushOverlay } from "/shared/backnav.js";
import { enforceApkOrAllowedIpGate } from "/shared/access_gate.js";
import { openQrScanner } from "/shared/qr_scanner.js";
import { attachPullToRefresh } from "/shared/gestures.js?v=167";
import { initHudBar, showToast } from "/shared/hud.js";
import { createLightbox } from "/shared/lightbox.js";
import { initPwaAndNotifications } from "/shared/pwa.js";
import { createBottomSheet } from "/shared/sheet.js";
import { initTheme } from "/shared/theme.js";

const STORE_LABELS = {
  ninety_nine: "나인티나인",
  damine: "다미네옷가게",
};

const client = createHubClient("admin");
const themeCtrl = initTheme("admin", "dark");
const lightbox = createLightbox();
const sheet = createBottomSheet();
const pwaNotif = initPwaAndNotifications({
  client,
  surface: "admin",
  hudBtn: document.getElementById("notifOpenBtn"),
  installBtn: document.getElementById("installAppBtn"),
  toastHost: document.getElementById("toastHost"),
});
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

const authOverlay = document.getElementById("authOverlay");
const authForm = document.getElementById("authForm");
const authTokenInput = document.getElementById("authTokenInput");
const authMsg = document.getElementById("authMsg");
const storeTabsEl = document.getElementById("storeTabs");

const qrModal = document.getElementById("qrModal");
const qrModalTitle = document.getElementById("qrModalTitle");
const qrModalSub = document.getElementById("qrModalSub");
const qrModalImg = document.getElementById("qrModalImg");
const qrModalUrl = document.getElementById("qrModalUrl");
const qrShareBtn = document.getElementById("qrShareBtn");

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

function openQrModal({ tokenId, title, subtitle, rawToken = "", qrUrlOverride = "", displayValue = "", isApk = false }) {
  const origin = window.location.origin;
  const copyVal = isApk ? displayValue || `${origin}/download/99-os.apk` : rawToken || displayValue;
  state.qrUrl = copyVal;
  qrModalTitle.textContent = title;
  qrModalSub.textContent = subtitle;
  qrModalUrl.textContent = isApk ? copyVal : "앱 로그인 화면 → [📷 QR코드 스캔하기]로 스캔하세요";
  const qrEndpoint =
    qrUrlOverride || `/api/hub/tokens/${encodeURIComponent(tokenId)}/qr?origin=${encodeURIComponent(origin)}`;
  qrModalImg.src = client.withTokenUrl(qrEndpoint);
  const copyBtn = document.getElementById("qrCopyBtn");
  if (copyBtn) copyBtn.textContent = isApk ? "다운로드 링크 복사" : "토큰 복사";
  if (qrShareBtn) {
    qrShareBtn.style.display = isApk && typeof navigator.share === "function" ? "" : "none";
  }
  qrModal.classList.add("open");
  pushOverlay("qr-modal", () => qrModal.classList.remove("open"));
}

document.getElementById("qrCloseBtn")?.addEventListener("click", () => { qrModal.classList.remove("open"); popOverlay("qr-modal"); });
document.getElementById("qrCopyBtn")?.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(state.qrUrl);
    showToast(toastHost, "페어링 링크를 복사했습니다.");
  } catch {
    showToast(toastHost, state.qrUrl);
  }
});
qrShareBtn?.addEventListener("click", async () => {
  try {
    await navigator.share({ title: qrModalTitle.textContent, url: state.qrUrl });
  } catch {
    // Ignore share cancel.
  }
});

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
  system: "토큰 · 서버",
};

function switchTab(tab) {
  const changed = state.activeTab !== tab;
  state.activeTab = tab;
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

function formatLiveSourceBadge(source) {
  const s = String(source || "hub");
  if (s === "main_pc" || s === "ingest") return { label: "메인PC 업로드", color: "#34d399", bg: "rgba(16,185,129,0.14)" };
  if (s === "media") return { label: "미디어", color: "#38bdf8", bg: "rgba(56,189,248,0.14)" };
  if (s === "band") return { label: "밴드", color: "#fbbf24", bg: "rgba(251,191,36,0.14)" };
  if (s === "bunjang") return { label: "번개장터", color: "#f97316", bg: "rgba(249,115,22,0.14)" };
  if (s === "clockwork") return { label: "자율 엔진", color: "#a78bfa", bg: "rgba(167,139,250,0.14)" };
  if (s === "job" || s === "scheduler") return { label: "v3 작업", color: "#60a5fa", bg: "rgba(96,165,250,0.14)" };
  return { label: "v3 서버", color: "#cbd5e1", bg: "rgba(148,163,184,0.14)" };
}

function renderLiveOpsCardHtml(live) {
  const ws = live?.workstation || {};
  const v3 = live?.v3_server || {};
  const ch = live?.channels || {};
  const bj = ch.bunjang || {};
  const bandAccounts = Array.isArray(ch.band_accounts) ? ch.band_accounts : [];
  const mp = live?.media_pipeline || {};
  const jobs = live?.active_jobs || {};
  const feed = Array.isArray(live?.live_feed) ? live.live_feed : [];

  const upSec = Number(v3.uptime_sec || 0);
  const upText = upSec > 0 ? `${Math.floor(upSec / 3600)}시간 ${Math.floor((upSec % 3600) / 60)}분` : "24/7 가동 중";
  const ingestCount = Number(v3.ingest_count ?? ws.total_media_uploads ?? 0);
  const ingestText =
    ws.seconds_ago != null
      ? `최근 업로드 ${Math.round(ws.seconds_ago)}초 전 · 누적 ${ingestCount}건`
      : ingestCount > 0
        ? `누적 단방향 업로드 ${ingestCount}건`
        : "대기 중 · 메인 PC 작업 시 자동 단방향 수신";

  const isFetching = Number(mp.active_fetches || 0) > 0 || String(mp.source_mode || "") === "fetching";
  const mpBadgeColor = isFetching ? "#f59e0b" : "#38bdf8";
  const mpBadgeBg = isFetching ? "rgba(245,158,11,0.15)" : "rgba(56,189,248,0.14)";
  const mpIcon = isFetching ? "⏳" : "🖼️";
  const rawMpLabel = String(mp.source_label || "");
  const mpLabel =
    !rawMpLabel || rawMpLabel.includes("메인 PC")
      ? isFetching
        ? "서버 미디어 수집 중..."
        : "서버 직접 서빙 (로컬 미디어 → 밴드 원격 폴백)"
      : rawMpLabel;

  const cwJob = jobs.clockwork || {};
  const scanJob = jobs.band_scan || {};
  const rotJob = jobs.rotation || {};
  const activeJobPills = [];
  if (Number(mp.active_fetches || 0) > 0) {
    activeJobPills.push(`⏳ 사진 수집 중 ${mp.active_fetches}건`);
  }
  if (String(scanJob.status || "").toUpperCase() === "RUNNING") {
    activeJobPills.push(`🔍 밴드 스캔 ${scanJob.progress_pct || 0}% · ${scanJob.message || ""}`);
  }
  if (String(rotJob.status || "").toUpperCase() === "RUNNING") {
    activeJobPills.push(`🔄 로테이션 발행 ${rotJob.progress_pct || 0}%`);
  }
  if (String(cwJob.state || "").toUpperCase() === "RUNNING") {
    activeJobPills.push(`⚙️ 자율 엔진 · ${cwJob.active_label || "실행 중"}`);
  }
  if (Number(v3.running_jobs || 0) > 0) {
    activeJobPills.push(`⚡ v3 작업 큐 실행 중 (${v3.running_jobs}건)`);
  }

  return `
    <div class="card-title" style="gap:8px;flex-wrap:wrap;">
      <span style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span>📡 v3 서버 운영 · 채널링 · 미디어 현황판</span>
        <span style="font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;background:rgba(16,185,129,0.14);color:#34d399;border:1px solid rgba(16,185,129,0.35);">
          ● v3 서버 단독 원본 (${escapeHtml(upText)})
        </span>
      </span>
      <div style="display:flex;align-items:center;gap:8px;">
        <span style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml((live?.captured_at || "").slice(11, 19))}</span>
        <button type="button" class="btn" id="liveOpsRefreshBtn" style="padding:4px 10px;font-size:12px;">↻ 현황 갱신</button>
      </div>
    </div>

    <div class="live-ops-grid" style="margin-bottom:14px;">
      <div class="live-ops-step">
        <div style="font-size:11px;font-weight:700;color:rgb(var(--theme-muted));">1. v3 서버 엔진 &amp; 단방향 업로드</div>
        <div style="font-size:13px;font-weight:700;color:#34d399;">
          🟢 서버 PC 단일 원본 (SQLite WAL)
        </div>
        <div style="font-size:11px;color:rgb(var(--theme-muted));">
          가동 ${escapeHtml(upText)} · ${escapeHtml(ingestText)}
        </div>
        ${ws.last_detail ? `<div style="font-size:11px;color:rgb(var(--theme-fg));opacity:0.88;">최근 수신: ${escapeHtml(ws.last_detail)}</div>` : ""}
      </div>

      <div class="live-ops-step">
        <div style="font-size:11px;font-weight:700;color:rgb(var(--theme-muted));">2. 채널링 연결 상태</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:1px;">
          <span style="font-size:11px;font-weight:700;padding:3px 8px;border-radius:8px;background:${bj.connected ? "rgba(16,185,129,0.14)" : "rgba(148,163,184,0.12)"};color:${bj.connected ? "#34d399" : "#94a3b8"};">
            ⚡ 번개장터 ${bj.session_logged_in ? (Number(bj.active_count || 0) > 0 ? `로그인됨 (${bj.active_count}건)` : "로그인됨") : (bj.connected ? `연결 (${bj.active_count || 0}건)` : "미동기화")}
          </span>
          ${bandAccounts
            .map(
              (acc) => `<span style="font-size:11px;font-weight:700;padding:3px 8px;border-radius:8px;background:${acc.connected ? "rgba(16,185,129,0.14)" : "rgba(245,158,11,0.14)"};color:${acc.connected ? "#34d399" : "#fbbf24"};">
                📢 ${escapeHtml(acc.label || acc.account_id)} ${acc.connected ? "로그인됨" : "미확인"}
              </span>`,
            )
            .join("")}
        </div>
        <div style="font-size:11px;color:rgb(var(--theme-muted));">
          번장 숨김 ${Number(bj.hidden_count || 0)}건${bj.last_synced_at ? ` · 최근 동기화 ${escapeHtml(String(bj.last_synced_at).slice(5, 16))}` : ""}
        </div>
      </div>

      <div class="live-ops-step">
        <div style="font-size:11px;font-weight:700;color:rgb(var(--theme-muted));">3. v3 서버 미디어 &amp; 캐시 현황</div>
        <div>
          <span style="display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:700;padding:3px 9px;border-radius:8px;background:${mpBadgeBg};color:${mpBadgeColor};">
            ${mpIcon} ${escapeHtml(mpLabel)}
          </span>
        </div>
        <div style="font-size:11px;color:rgb(var(--theme-muted));">
          서버 로컬 미디어 <strong>${Number(mp.main_pc_vault_files || 0)}</strong>장 · 원격 캐시 <strong>${Number(mp.hub_fetched_files || 0)}</strong>장
        </div>
        <div style="font-size:11px;color:rgb(var(--theme-muted));">
          로컬 서빙 ${Number(mp.main_pc_served || 0)} · 원격 폴백 ${Number(mp.hub_fetched_served || 0)} (신규수집 ${Number(mp.hub_downloaded || 0)}) · 미확보 ${Number(mp.missing_count || 0)}
        </div>
        ${mp.last_detail ? `<div style="font-size:11px;color:rgb(var(--theme-fg));opacity:0.88;">최근: ${escapeHtml(mp.last_detail)} ${mp.last_at ? `(${escapeHtml(mp.last_at)})` : ""}</div>` : ""}
      </div>
    </div>

    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:10px;">
      <span style="font-size:11px;font-weight:700;color:rgb(var(--theme-muted));">현재 진행 작업:</span>
      ${
        activeJobPills.length
          ? activeJobPills
              .map(
                (txt) => `<span style="font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;background:rgba(56,189,248,0.16);color:#38bdf8;border:1px solid rgba(56,189,248,0.35);">${escapeHtml(txt)}</span>`,
              )
              .join("")
          : `<span style="font-size:11px;color:rgb(var(--theme-muted));">현재 대기 중 (자율 엔진: ${escapeHtml(cwJob.state || "IDLE")}${cwJob.last_summary ? ` · ${escapeHtml(cwJob.last_summary)}` : ""})</span>`
      }
    </div>

    <div style="border-top:1px solid rgb(var(--theme-line));padding-top:8px;">
      <div style="font-size:11px;font-weight:700;color:rgb(var(--theme-muted));margin-bottom:6px;">v3 최근 서버 작업 로그</div>
      <div style="display:flex;flex-direction:column;gap:5px;max-height:165px;overflow-y:auto;">
        ${
          feed.length
            ? feed
                .slice(0, 10)
                .map((ev) => {
                  const b = formatLiveSourceBadge(ev.source);
                  return `<div style="font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:8px;">
                    <span style="display:inline-flex;align-items:center;gap:6px;min-width:0;">
                      <span style="font-size:10px;font-weight:700;padding:1px 6px;border-radius:6px;background:${b.bg};color:${b.color};white-space:nowrap;">${escapeHtml(b.label)}</span>
                      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(ev.message || "")}</span>
                    </span>
                    <span style="color:rgb(var(--theme-muted));font-family:var(--font-mono);font-size:11px;white-space:nowrap;">${escapeHtml(ev.ts || "")}</span>
                  </div>`;
                })
                .join("")
            : `<div style="font-size:12px;color:rgb(var(--theme-muted));">아직 기록된 서버 작업이 없습니다. 밴드 스캔, 번장 동기화, 사진 조회가 일어나면 즉시 표시됩니다.</div>`
        }
      </div>
    </div>
  `;
}

async function refreshLiveOpsCardOnly() {
  const card = document.getElementById("liveOpsBoardCard");
  if (!card || state.activeTab !== "control" || document.hidden || state.liveOpsInFlight) return;
  state.liveOpsInFlight = true;
  try {
    const sid = encodeURIComponent(state.activeStore);
    const live = await client.apiFetchCached(`/api/stores/${sid}/live-ops`);
    card.innerHTML = renderLiveOpsCardHtml(live);
    document.getElementById("liveOpsRefreshBtn")?.addEventListener("click", () => void refreshLiveOpsCardOnly());
  } catch {
    // Ignore transient background poll errors.
  } finally {
    state.liveOpsInFlight = false;
  }
}

function updateMobileNavIndicators({ exceptionCount, bandScanRunning, rotPublishRunning } = {}) {
  const setBadge = (tabName, count) => {
    document.querySelectorAll(`.nav-item[data-tab="${tabName}"]`).forEach((btn) => {
      let badge = btn.querySelector(".nav-badge");
      const n = Number(count || 0);
      if (n > 0) {
        if (!badge) {
          badge = document.createElement("span");
          badge.className = "nav-badge";
          btn.style.position = "relative";
          btn.appendChild(badge);
        }
        badge.textContent = n > 99 ? "99+" : String(n);
      } else if (badge) {
        badge.remove();
      }
    });
  };
  const setLiveDot = (tabName, active) => {
    document.querySelectorAll(`.nav-item[data-tab="${tabName}"]`).forEach((btn) => {
      let dot = btn.querySelector(".nav-live-dot");
      if (active) {
        if (!dot) {
          dot = document.createElement("span");
          dot.className = "nav-live-dot";
          dot.setAttribute("aria-label", "작업 진행 중");
          btn.style.position = "relative";
          btn.appendChild(dot);
        }
      } else if (dot) {
        dot.remove();
      }
    });
  };
  if (exceptionCount !== undefined) setBadge("control", exceptionCount);
  if (bandScanRunning !== undefined) setLiveDot("band", Boolean(bandScanRunning));
  if (rotPublishRunning !== undefined) setLiveDot("rotation", Boolean(rotPublishRunning));
}

function ensureLiveOpsPolling() {
  if (state.liveOpsTimer) return;
  state.liveOpsTimer = window.setInterval(() => {
    if (state.activeTab === "control" && !document.hidden) {
      void refreshLiveOpsCardOnly();
    }
  }, 15000);
}

async function renderControlView(signal) {
  const host = document.getElementById("view-control");
  const sid = encodeURIComponent(state.activeStore);
  const reqOpts = signal ? { signal } : {};
  const mcPath = `/api/stores/${sid}/mission-control`;
  const livePath = `/api/stores/${sid}/live-ops`;
  const [mc, liveOps] = await Promise.all([
    client.apiFetchCached(mcPath, reqOpts),
    client.apiFetchCached(livePath, reqOpts).catch((e) => {
      if (e?.name === "AbortError") throw e;
      return client.getCached(livePath, 60000);
    }),
  ]);
  const bj = mc.bunjang || {};
  const bd = mc.band || {};
  const ops = mc.ops_health || {};
  updateMobileNavIndicators({
    exceptionCount: Array.isArray(mc.exceptions) ? mc.exceptions.length : Number(ops.exception_count || 0),
  });
  const mcCw = mc.clockwork || {};
  const tel = mcCw.telemetry || {};
  const cwState = String(tel.state || (mcCw.paused ? "PAUSED" : "IDLE")).toUpperCase();
  const paused = cwState === "PAUSED" || Boolean(tel.paused) || Boolean(mcCw.paused);
  const gears = Array.isArray(mcCw.gears) ? mcCw.gears : [];
  const recentActivity = Array.isArray(mcCw.recent_activity) ? mcCw.recent_activity : [];
  const exceptions = Array.isArray(mc.exceptions_preview) ? mc.exceptions_preview : [];

  const badge = document.getElementById("excBadgeSide");
  if (badge) {
    badge.style.display = exceptions.length > 0 ? "" : "none";
    badge.textContent = String(exceptions.length);
  }

  host.innerHTML = `
    <div class="grid-kpi">
      <div class="kpi-tile">
        <div class="kpi-label">${escapeHtml(mc.month || "")}월 통합 매출</div>
        <div class="kpi-val" style="font-size:18px;">${formatKrw(mc.combined_month_revenue_krw)}</div>
        <div class="kpi-meta">번장 ${formatKrw(bj.sold_30d_revenue_krw || 0)} · 밴드 ${formatKrw(bd.sold_30d_revenue_krw || 0)}${(mc.karrot_channels?.revenue_krw || 0) > 0 ? ` · 당근 ${formatKrw(mc.karrot_channels.revenue_krw)}` : ""}${(mc.other_channels?.revenue_krw || 0) > 0 ? ` · 기타 ${formatKrw(mc.other_channels.revenue_krw)}` : ""}</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">번장 활성 재고</div>
        <div class="kpi-val">${escapeHtml(bj.active_count ?? 0)}</div>
        <div class="kpi-meta">숨김 ${bj.hidden_or_reserved_count || 0} · ${escapeHtml(mc.month || "")}월 ${bj.sold_30d_count || 0}건</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">밴드 활성 게시</div>
        <div class="kpi-val">${escapeHtml(bd.active_count ?? 0)}</div>
        <div class="kpi-meta">예약 ${bd.hidden_or_reserved_count || 0} · ${escapeHtml(mc.month || "")}월 ${bd.sold_30d_count || 0}건</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">예외 · 운영경고</div>
        <div class="kpi-val" style="color:${exceptions.length || ops.double_sale_warning_count ? "var(--accent-rose)" : "inherit"};">${exceptions.length}</div>
        <div class="kpi-meta">숨김필요 ${ops.need_hide_count || 0} · 이중경고 ${ops.double_sale_warning_count || 0}</div>
      </div>
    </div>
    <div class="card" id="liveOpsBoardCard" style="margin-bottom:14px;">
      ${liveOps ? renderLiveOpsCardHtml(liveOps) : `<div style="font-size:12px;color:rgb(var(--theme-muted));">실시간 OS · 사진 현황을 불러오는 중...</div>`}
    </div>
    <div class="grid-split">
      <div class="card">
        <div class="card-title">
          <span>예외 승인함 (${exceptions.length})</span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn" id="cwToggleBtn">${paused ? "▶ 자율 재개" : "⏸ 일시정지"}</button>
            <button type="button" class="btn btn-primary" id="cwRunBtn">⚡ 지금 1회 실행</button>
          </div>
        </div>
        <div style="font-size:12px;color:rgb(var(--theme-muted));margin-bottom:10px;">
          자율 엔진: <strong>${escapeHtml(cwState)}</strong> · ${escapeHtml(tel.active_label || tel.last_summary || "대기 중")}
        </div>
        ${
          exceptions.length === 0
            ? `<div style="color:rgb(var(--theme-muted));font-size:13px;">처리할 예외 항목이 없습니다.</div>`
            : `<div class="grid-cards">${exceptions
                .slice(0, 18)
                .map(
                  (it) => `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
                    <div style="font-weight:700;font-size:13px;">${escapeHtml(it.title || it.sku_code || it.item_id)}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(it.reason || it.kind || "")} ${it.price_krw ? `· ${formatKrw(it.price_krw)}` : ""}</div>
                    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:2px;">
                      <button type="button" class="btn btn-emerald exc-act-btn" data-id="${escapeHtml(it.item_id)}" data-act="confirm_sold" data-price="${escapeHtml(it.price_krw ?? "")}">✓ 판매확정</button>
                      <button type="button" class="btn exc-act-btn" data-id="${escapeHtml(it.item_id)}" data-act="hide">숨김</button>
                      <button type="button" class="btn btn-danger exc-act-btn" data-id="${escapeHtml(it.item_id)}" data-act="dismiss">무시</button>
                    </div>
                  </div>`,
                )
                .join("")}</div>`
        }
      </div>
      <div class="card">
        <div class="card-title"><span>자율 톱니바퀴 · 최근 활동</span></div>
        ${
          gears.length
            ? `<div class="gear-grid">${gears
                .map(
                  (g) => `<button type="button" class="btn gear-run-btn" data-gear="${escapeHtml(g.gear_id)}" title="${escapeHtml(g.channel_scope || "")}">▶ ${escapeHtml(g.label)}</button>`,
                )
                .join("")}</div>`
            : ""
        }
        <div style="display:flex;flex-direction:column;gap:6px;">
          ${recentActivity
            .slice(0, 10)
            .map(
              (act) => `<div style="font-size:12px;display:flex;justify-content:space-between;gap:8px;border-bottom:1px solid rgb(var(--theme-line));padding-bottom:6px;">
                <span>${escapeHtml(act.message || act.summary || act.gear_id || act.event || "활동")}</span>
                <span style="color:rgb(var(--theme-muted));font-family:var(--font-mono);font-size:11px;white-space:nowrap;">${escapeHtml((act.timestamp || act.at || "").slice(11, 19))}</span>
              </div>`,
            )
            .join("") || `<div style="color:rgb(var(--theme-muted));font-size:12px;">최근 활동 기록 없음</div>`}
        </div>
      </div>
    </div>
  `;
  document.getElementById("liveOpsRefreshBtn")?.addEventListener("click", () => void refreshLiveOpsCardOnly());
  ensureLiveOpsPolling();
  document.getElementById("cwToggleBtn")?.addEventListener("click", async () => {
    await client.apiFetch(`/api/stores/${sid}/clockwork/${paused ? "resume" : "pause"}`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    showToast(toastHost, paused ? "자율 엔진을 재개했습니다." : "자율 엔진을 일시정지했습니다.");
    void refreshActiveTab();
  });
  document.getElementById("cwRunBtn")?.addEventListener("click", async () => {
    await client.apiFetch(`/api/stores/${sid}/clockwork/run`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    showToast(toastHost, "자율 1회 실행을 요청했습니다.");
  });
  host.querySelectorAll(".gear-run-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/stores/${sid}/clockwork/run`, {
        method: "POST",
        body: JSON.stringify({ gear_id: btn.dataset.gear }),
      });
      showToast(toastHost, `${btn.textContent.replace("▶ ", "")} 실행 요청 완료`);
      void refreshActiveTab();
    });
  });
  host.querySelectorAll(".exc-act-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const payload = { item_id: btn.dataset.id, action: btn.dataset.act };
      if (btn.dataset.price) payload.price_krw = Number(btn.dataset.price);
      await client.apiFetch(`/api/stores/${sid}/exceptions/action`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      showToast(toastHost, `예외 항목(${btn.dataset.act})을 처리했습니다.`);
      void refreshActiveTab();
    });
  });
}

function renderJobCardHtml(job, titleLabel) {
  if (!job || !job.status || job.status === "IDLE") return "";
  const running = job.status === "RUNNING";
  const cur = Number(job.completed_count ?? job.progress_current ?? job.done ?? 0);
  const tot = Number(job.requested_count ?? job.progress_total ?? job.total ?? 0);
  const pct =
    job.progress_pct != null
      ? Math.max(0, Math.min(100, Number(job.progress_pct)))
      : tot > 0
        ? Math.min(100, Math.round((cur / tot) * 100))
        : running
          ? 25
          : 100;
  const chipCls = running ? "emerald" : job.status === "FAILED" ? "rose" : "sky";
  const statusText = running
    ? `진행 중 ${tot > 0 ? `${cur}/${tot} (${pct}%)` : `${pct}%`}`
    : job.status === "FAILED"
      ? "오류"
      : job.status === "SKIPPED_LOCKOUT"
        ? "락아웃 보호"
        : "완료";
  const msg = job.result_summary || job.error || job.message || "";
  return `<div class="admin-job-card ${running ? "is-running" : ""}">
    <div class="admin-job-head">
      <span>${escapeHtml(titleLabel)}</span>
      <span class="chip ${chipCls}">${escapeHtml(statusText)}</span>
    </div>
    ${running ? `<div class="admin-job-track"><div class="admin-job-fill" style="width:${pct}%"></div></div>` : ""}
    ${msg ? `<div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(msg)}</div>` : ""}
  </div>`;
}

function updateLiveBandJob(job) {
  state.bandScanJob = job;
  const host = document.getElementById("bandJobHost");
  if (host) host.innerHTML = renderJobCardHtml(job, "🔍 밴드 동기화 작업");
}

function updateLiveRotJob(job) {
  state.rotPublishJob = job;
  const host = document.getElementById("rotJobHost");
  if (host) host.innerHTML = renderJobCardHtml(job, "🚀 밴드 예약 발행 작업");
}

function openBandDetailSheet(p) {
  if (!p) return;
  const urls = photoOrigUrls(p, client);
  const galleryHtml = urls.length
    ? `<div class="pickup-gallery-strip">${urls
        .map(
          (u, i) => `<button type="button" class="sheet-gallery-thumb" data-gidx="${i}">
            <img src="${escapeHtml(u)}" alt="" referrerpolicy="no-referrer" loading="lazy" />
          </button>`,
        )
        .join("")}</div>`
    : `<div style="padding:18px;text-align:center;color:rgb(var(--theme-muted));background:rgb(var(--theme-surface));border-radius:12px;">등록된 사진이 없습니다.</div>`;
  const priceVal = p.sold_price_krw ?? p.listed_price_krw ?? p.list_price_krw;
  const buyer = String(p.buyer_nickname || p.buyer_name || "").trim();
  const postUrl = String(p.post_url || p.remote_url || "").trim();
  const bodyHtml = `
    <div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">가격</span><div style="font-weight:800;margin-top:2px;">${formatKrw(priceVal)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">상태</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.post_status || p.rotation_status || state.bandSubTab)}</div></div>
        ${buyer ? `<div><span style="color:rgb(var(--theme-muted));">구매자</span><div style="font-weight:800;margin-top:2px;">@${escapeHtml(buyer)}</div></div>` : ""}
        ${p.account_id ? `<div><span style="color:rgb(var(--theme-muted));">계정</span><div style="font-weight:700;margin-top:2px;">${p.account_id === "slot2" ? "계정 2" : "계정 1"}</div></div>` : ""}
        ${p.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.brand)}</div></div>` : ""}
        ${p.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.size)}</div></div>` : ""}
      </div>
      ${p.comments_summary ? `<div class="kpi-tile" style="font-size:12px;"><div style="color:rgb(var(--theme-muted));margin-bottom:4px;">댓글 요약</div><div>${escapeHtml(p.comments_summary)}</div></div>` : ""}
    </div>
  `;
  const footerHtml = `
    ${urls.length ? `<button type="button" id="bandSheetZoomBtn" class="btn btn-primary" style="flex:1;">🔍 사진 확대 (${urls.length})</button>` : ""}
    ${postUrl ? `<a class="btn" href="${escapeHtml(postUrl)}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;">밴드 원글 ↗</a>` : ""}
  `;
  sheet.open({
    title: p.title || p.band_pid || "밴드 게시물",
    subtitle: `${storeLabel(state.activeStore)} · ${p.sku_code ? `SKU ${p.sku_code}` : "밴드 게시물"}`,
    html: bodyHtml,
    footerHtml,
    onMount: ({ bodyEl, footerEl }) => {
      bodyEl.querySelectorAll(".sheet-gallery-thumb").forEach((b) => {
        b.addEventListener("click", () => lightbox.open(urls, p.title || "밴드 사진", Number(b.dataset.gidx || 0)));
      });
      footerEl.querySelector("#bandSheetZoomBtn")?.addEventListener("click", () => {
        lightbox.open(urls, p.title || "밴드 사진", 0);
      });
    },
  });
}

async function renderBandView(signal) {
  const host = document.getElementById("view-band");
  const sid = encodeURIComponent(state.activeStore);
  const url = `/api/stores/${sid}/band/overview`;
  const data = await client.apiFetchCached(url, signal ? { signal } : {});
  const accts = data.accounts || [];
  const dm = data.damine_closing || {};
  const counts = data.counts || {};
  if (data.scan_job) state.bandScanJob = data.scan_job;
  updateMobileNavIndicators({
    bandScanRunning: String(state.bandScanJob?.status || "").toUpperCase() === "RUNNING",
  });

  const rawList =
    state.bandSubTab === "scheduled"
      ? data.scheduled_queue || []
      : state.bandSubTab === "sold"
        ? data.sold_posts || []
        : data.active_posts || [];
  const q = state.bandQuery.trim().toLowerCase();
  const list = q
    ? rawList.filter((p) =>
        `${p.title || ""} ${p.brand || ""} ${p.buyer_nickname || p.buyer_name || ""} ${p.sku_code || ""}`
          .toLowerCase()
          .includes(q),
      )
    : rawList;

  const dmLast = dm.last_succeeded_at
    ? `최근 완료: ${String(dm.last_succeeded_at).replace("T", " ").slice(5, 16)} (${dm.last_status || "OK"})`
    : `상태: ${dm.last_status || "대기"}`;

  host.innerHTML = `
    <div class="card">
      <div class="card-title">
        <span>네이버밴드 현황</span>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn btn-primary" id="bandScanQuickBtn">🔍 3일 증분 스캔</button>
          <button type="button" class="btn" id="bandScanFullBtn">📋 30일 전체 스캔</button>
        </div>
      </div>
      <div id="bandJobHost">${renderJobCardHtml(state.bandScanJob, "🔍 밴드 동기화 작업")}</div>
      <div class="damine-closing-card ${dm.lockout_active ? "lockout" : ""}">
        <div>
          <div style="font-weight:800;font-size:12px;">${escapeHtml(dm.window_label || (state.activeStore === "damine" ? "다미네 21:00 마감 / 21:30 열기" : "상시 운영 (나인티나인)"))}</div>
          <div class="kpi-meta">${escapeHtml(dmLast)}</div>
        </div>
        <span class="chip ${dm.lockout_active ? "rose" : "emerald"}">${dm.lockout_active ? "🔒 락아웃 보호 중" : dm.is_damine ? "✓ 정상 대기" : "상시 운영"}</span>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;align-items:center;">
        ${accts
          .map(
            (a) => `<span class="chip ${a.connected ? "emerald" : "rose"}">${escapeHtml(a.label)}: ${escapeHtml(a.status)}</span>`,
          )
          .join("")}
        <span class="chip sky">v3 규칙: @멘션 댓글 절대 낙찰 · 다미네 외 전원 고객</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px;">
        <div class="store-tabs">
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "active" ? "active" : ""}" data-sub="active">게시중 (${counts.active || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "scheduled" ? "active" : ""}" data-sub="scheduled">예약 대기 (${counts.scheduled || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "sold" ? "active" : ""}" data-sub="sold">판매확정 (${counts.sold_14d || 0})</button>
        </div>
        <input id="bandSearchInput" class="input" style="flex:1;min-width:140px;" placeholder="게시물 · 브랜드 · 구매자 검색..." value="${escapeHtml(state.bandQuery)}" />
      </div>
      <div class="admin-item-grid">
        ${
          list
            .slice(0, 80)
            .map((p, idx) => {
              const thumb = photoThumbUrl(p, client);
              const priceVal =
                state.bandSubTab === "sold"
                  ? p.sold_price_krw
                  : state.bandSubTab === "scheduled"
                    ? p.listed_price_krw
                    : p.list_price_krw;
              const tsRaw =
                state.bandSubTab === "sold"
                  ? p.sold_at
                  : state.bandSubTab === "scheduled"
                    ? p.scheduled_at
                    : p.posted_at;
              const buyer = String(p.buyer_nickname || p.buyer_name || "").trim();
              return `<div class="admin-item-card band-detail-card" data-idx="${idx}" style="cursor:pointer;">
                <button type="button" class="band-photo-btn" data-idx="${idx}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;">
                  ${thumb ? `<img class="admin-item-thumb" src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" />` : `<div class="admin-item-thumb-empty">📢</div>`}
                </button>
                <div class="admin-item-body">
                  <div class="admin-item-title">${escapeHtml(p.title || p.band_pid || "")}</div>
                  <div class="admin-item-meta">${formatKrw(priceVal)}${buyer ? ` · @${escapeHtml(buyer)}` : ""}${tsRaw ? ` · ${escapeHtml(String(tsRaw).replace("T", " ").slice(5, 16))}` : ""}</div>
                </div>
              </div>`;
            })
            .join("") || `<div style="color:rgb(var(--theme-muted));">표시할 밴드 게시물이 없습니다.</div>`
        }
      </div>
    </div>
  `;
  host.querySelectorAll(".band-sub-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.bandSubTab = btn.dataset.sub;
      void renderBandView();
    });
  });
  const bandSearchEl = document.getElementById("bandSearchInput");
  if (bandSearchEl) {
    let bandSearchTimer = null;
    bandSearchEl.addEventListener("input", (e) => {
      state.bandQuery = e.target.value;
      clearTimeout(bandSearchTimer);
      bandSearchTimer = setTimeout(() => void renderBandView(), 220);
    });
    bandSearchEl.addEventListener("change", (e) => {
      state.bandQuery = e.target.value;
      void renderBandView();
    });
  }
  host.querySelectorAll(".band-photo-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const p = list[Number(btn.dataset.idx)];
      const urls = photoOrigUrls(p, client);
      if (urls.length) lightbox.open(urls, p?.title || "밴드 사진");
    });
  });
  host.querySelectorAll(".band-detail-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      openBandDetailSheet(list[Number(card.dataset.idx)]);
    });
  });
  const triggerScan = async (mode, days) => {
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/band/scan/start`, {
        method: "POST",
        body: JSON.stringify({ mode, days }),
      });
      updateLiveBandJob(res?.job || res || { status: "RUNNING", progress_pct: 5, message: `밴드 ${days}일 스캔 시작...` });
      hud.setJob(`밴드 ${days}일 스캔 진행 중...`);
      showToast(toastHost, `밴드 ${days}일 스캔을 시작했습니다.`);
    } catch (err) {
      showToast(toastHost, `밴드 스캔 시작 실패: ${err?.message || err}`, "error");
    }
  };
  document.getElementById("bandScanQuickBtn")?.addEventListener("click", () => void triggerScan("incremental", 3));
  document.getElementById("bandScanFullBtn")?.addEventListener("click", () => void triggerScan("full", 30));
}

function buildRotationTimelineText(count, dateStr, timeStr, intervalMin, accountMode, customPrice) {
  if (count <= 0) return "";
  const [hh, mm] = String(timeStr || "10:00").split(":").map((n) => Number(n || 0));
  const startTotal = hh * 60 + mm;
  const iv = Math.max(10, Number(intervalMin || 10));
  const endTotal = startTotal + Math.max(0, count - 1) * iv;
  const fmt = (mins) =>
    `${String(Math.floor(mins / 60) % 24).padStart(2, "0")}:${String(mins % 60).padStart(2, "0")}`;
  const acctText =
    accountMode === "both"
      ? `계정 1↔2 교차 (${Math.ceil(count / 2)}+${Math.floor(count / 2)}건)`
      : accountMode === "slot2"
        ? "계정 2 단독"
        : "계정 1 단독";
  const priceText = customPrice > 0 ? ` · 일괄 시작가 ${formatKrw(customPrice)}` : " · 추천가 자동";
  return `📅 ${String(dateStr || "").slice(5)} ${fmt(startTotal)} ~ ${fmt(endTotal)} · ${count}건 (${iv}분 간격) · ${acctText}${priceText}`;
}

function openRotationDetailSheet(c) {
  if (!c) return;
  const urls = photoOrigUrls(c, client);
  const selected = state.rotSelected.has(c.sku_id);
  const galleryHtml = urls.length
    ? `<div class="pickup-gallery-strip">${urls
        .map(
          (u, i) => `<button type="button" class="sheet-gallery-thumb" data-gidx="${i}">
            <img src="${escapeHtml(u)}" alt="" referrerpolicy="no-referrer" loading="lazy" />
          </button>`,
        )
        .join("")}</div>`
    : `<div style="padding:18px;text-align:center;color:rgb(var(--theme-muted));background:rgb(var(--theme-surface));border-radius:12px;">등록된 사진이 없습니다.</div>`;
  sheet.open({
    title: c.title || c.sku_code || "로테이션 후보",
    subtitle: `${storeLabel(state.activeStore)} · SKU ${c.sku_code || c.sku_id}`,
    html: `<div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">번장 현재가</span><div style="font-weight:800;margin-top:2px;">${formatKrw(c.current_price_krw)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">추천 밴드가</span><div style="font-weight:800;margin-top:2px;color:var(--accent-emerald);">${formatKrw(c.suggested_band_price_krw)}</div></div>
        ${c.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(c.brand)}</div></div>` : ""}
        ${c.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(c.size)}</div></div>` : ""}
      </div>
    </div>`,
    footerHtml: `<button type="button" id="rotSheetSelectBtn" class="btn ${selected ? "" : "btn-primary"}" style="flex:1;height:42px;">${selected ? "선택 해제" : "✓ 예약 발행 목록에 담기"}</button>`,
    onMount: ({ bodyEl, footerEl, close }) => {
      bodyEl.querySelectorAll(".sheet-gallery-thumb").forEach((b) => {
        b.addEventListener("click", () => lightbox.open(urls, c.title || "", Number(b.dataset.gidx || 0)));
      });
      footerEl.querySelector("#rotSheetSelectBtn")?.addEventListener("click", () => {
        if (state.rotSelected.has(c.sku_id)) state.rotSelected.delete(c.sku_id);
        else state.rotSelected.add(c.sku_id);
        close(false);
        void renderRotationView();
      });
    },
  });
}

async function renderRotationView(signal) {
  const host = document.getElementById("view-rotation");
  const sid = encodeURIComponent(state.activeStore);
  const data = await client.apiFetchCached(
    `/api/stores/${sid}/rotation/candidates?limit=60&q=${encodeURIComponent(state.rotQuery)}`,
    signal ? { signal } : {},
  );
  if (data.publish_job) state.rotPublishJob = data.publish_job;
  updateMobileNavIndicators({
    rotPublishRunning: String(state.rotPublishJob?.status || "").toUpperCase() === "RUNNING",
  });
  const rawItems = data.items || [];
  const items = rawItems.filter((c) => {
    const price = Number(c.current_price_krw || 0);
    if (state.rotPriceBand === "under15") return price > 0 && price <= 15000;
    if (state.rotPriceBand === "15to30") return price > 15000 && price <= 30000;
    if (state.rotPriceBand === "over30") return price > 30000;
    return true;
  });
  const todayKst = new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10);

  host.innerHTML = `
    <div id="rotJobHost">${renderJobCardHtml(state.rotPublishJob, "🚀 밴드 예약 발행 작업")}</div>
    ${data.damine_lockout ? `<div class="damine-closing-card lockout"><strong>🔒 다미네 21:00/21:30 마감 락아웃 보호 중 — 예약 발행 일시 차단</strong></div>` : ""}
    <div class="card" style="display:flex;flex-direction:column;gap:8px;">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <input id="rotSearchInput" class="input" style="flex:1;min-width:150px;" placeholder="로테이션 후보 검색..." value="${escapeHtml(state.rotQuery)}" />
        <button type="button" class="btn" id="rotSelectAllBtn">현재 목록 전체 선택 (${items.length})</button>
        <button type="button" class="btn" id="rotClearSelBtn">선택 해제 (${state.rotSelected.size})</button>
      </div>
      <div class="filter-chips-row">
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "all" ? "active" : ""}" data-pband="all">전체 (${rawItems.length})</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "under15" ? "active" : ""}" data-pband="under15">~1.5만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "15to30" ? "active" : ""}" data-pband="15to30">1.5~3만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "over30" ? "active" : ""}" data-pband="over30">3만원+</button>
      </div>
    </div>
    <div class="admin-item-grid">
      ${
        items
          .map((c, idx) => {
            const checked = state.rotSelected.has(c.sku_id);
            const thumb = photoThumbUrl(c, client);
            return `<div class="admin-item-card">
              <input type="checkbox" class="rot-chk" data-sku="${escapeHtml(c.sku_id)}" ${checked ? "checked" : ""} style="width:18px;height:18px;flex-shrink:0;accent-color:var(--accent-emerald);" />
              <button type="button" class="rot-photo-btn" data-idx="${idx}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;">
                ${thumb ? `<img class="admin-item-thumb" src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" />` : `<div class="admin-item-thumb-empty">🔄</div>`}
              </button>
              <label class="admin-item-body" style="cursor:pointer;" data-sku-label="${escapeHtml(c.sku_id)}">
                <div class="admin-item-title">${escapeHtml(c.title || c.sku_code || "")}</div>
                <div class="admin-item-meta">번장 ${formatKrw(c.current_price_krw)} · <strong style="color:rgb(var(--theme-ink));">추천 ${formatKrw(c.suggested_band_price_krw)}</strong></div>
              </label>
              <button type="button" class="btn rot-detail-btn" data-idx="${idx}" style="padding:0 10px;height:32px;font-size:11.5px;flex-shrink:0;">상세</button>
            </div>`;
          })
          .join("") || `<div class="card" style="grid-column:1/-1;color:rgb(var(--theme-muted));">조건에 맞는 로테이션 후보가 없습니다.</div>`
      }
    </div>
    <div class="float-bar">
      <div id="rotTimelinePreview" class="rot-preview-strip" style="display:${state.rotSelected.size > 0 ? "flex" : "none"};"></div>
      <strong id="rotSelCount" style="font-size:12px;">선택 ${state.rotSelected.size}건</strong>
      <input id="rotDate" type="date" class="input" style="width:auto;" value="${todayKst}" />
      <input id="rotTime" type="time" class="input" style="width:auto;" value="10:00" />
      <input id="rotInterval" type="number" class="input" style="width:66px;" value="10" min="10" max="120" title="간격(분)" />
      <input id="rotStartPrice" type="number" class="input" style="width:104px;" placeholder="시작가(선택)" min="1000" step="1000" title="비우면 추천가 자동" />
      <select id="rotAccount" class="select" style="width:auto;">
        <option value="both">교차 (계정 1+2)</option>
        <option value="default">계정 1</option>
        <option value="slot2">계정 2</option>
      </select>
      <button type="button" id="rotPublishBtn" class="btn btn-primary" ${state.rotSelected.size === 0 ? "disabled" : ""}>🚀 예약 발행</button>
    </div>
  `;

  const syncRotSelUi = () => {
    const count = state.rotSelected.size;
    const btn = document.getElementById("rotPublishBtn");
    if (btn) btn.disabled = count === 0;
    const clr = document.getElementById("rotClearSelBtn");
    if (clr) clr.textContent = `선택 해제 (${count})`;
    const cnt = document.getElementById("rotSelCount");
    if (cnt) cnt.textContent = `선택 ${count}건`;
    const preview = document.getElementById("rotTimelinePreview");
    if (preview) {
      if (count > 0) {
        preview.style.display = "flex";
        preview.textContent = buildRotationTimelineText(
          count,
          document.getElementById("rotDate")?.value,
          document.getElementById("rotTime")?.value,
          document.getElementById("rotInterval")?.value,
          document.getElementById("rotAccount")?.value,
          Number(document.getElementById("rotStartPrice")?.value || 0),
        );
      } else {
        preview.style.display = "none";
      }
    }
  };

  syncRotSelUi();

  const rotSearchEl = document.getElementById("rotSearchInput");
  if (rotSearchEl) {
    let rotSearchTimer = null;
    rotSearchEl.addEventListener("input", (e) => {
      state.rotQuery = e.target.value;
      clearTimeout(rotSearchTimer);
      rotSearchTimer = setTimeout(() => void renderRotationView(), 240);
    });
    rotSearchEl.addEventListener("change", (e) => {
      state.rotQuery = e.target.value;
      void renderRotationView();
    });
  }
  host.querySelectorAll("[data-pband]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.rotPriceBand = btn.dataset.pband;
      void renderRotationView();
    });
  });
  document.getElementById("rotSelectAllBtn")?.addEventListener("click", () => {
    items.slice(0, 60).forEach((c) => state.rotSelected.add(c.sku_id));
    host.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = state.rotSelected.has(chk.dataset.sku);
    });
    syncRotSelUi();
  });
  document.getElementById("rotClearSelBtn")?.addEventListener("click", () => {
    state.rotSelected.clear();
    host.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = false;
    });
    syncRotSelUi();
  });
  ["rotDate", "rotTime", "rotInterval", "rotAccount", "rotStartPrice"].forEach((id) => {
    document.getElementById(id)?.addEventListener("input", syncRotSelUi);
    document.getElementById(id)?.addEventListener("change", syncRotSelUi);
  });
  host.querySelectorAll(".rot-chk").forEach((chk) => {
    chk.addEventListener("change", () => {
      if (chk.checked) state.rotSelected.add(chk.dataset.sku);
      else state.rotSelected.delete(chk.dataset.sku);
      syncRotSelUi();
    });
  });
  host.querySelectorAll("[data-sku-label]").forEach((lbl) => {
    lbl.addEventListener("click", () => {
      const sku = lbl.dataset.skuLabel;
      const chk = host.querySelector(`.rot-chk[data-sku="${CSS.escape(sku)}"]`);
      if (chk) {
        chk.checked = !chk.checked;
        if (chk.checked) state.rotSelected.add(sku);
        else state.rotSelected.delete(sku);
        syncRotSelUi();
      }
    });
  });
  host.querySelectorAll(".rot-photo-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const c = items[Number(btn.dataset.idx)];
      const urls = photoOrigUrls(c, client);
      if (urls.length) lightbox.open(urls, c?.title || "");
    });
  });
  host.querySelectorAll(".rot-detail-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openRotationDetailSheet(items[Number(btn.dataset.idx)]);
    });
  });
  document.getElementById("rotPublishBtn")?.addEventListener("click", async () => {
    const skuIds = Array.from(state.rotSelected);
    if (!skuIds.length) return;
    const btn = document.getElementById("rotPublishBtn");
    if (btn) btn.disabled = true;
    try {
      const rawPrice = Number(document.getElementById("rotStartPrice")?.value || 0);
      const body = {
        sku_ids: skuIds,
        schedule_date: document.getElementById("rotDate").value,
        start_time: document.getElementById("rotTime").value,
        interval_minutes: Math.max(10, Number(document.getElementById("rotInterval").value || 10)),
        account_mode: document.getElementById("rotAccount").value,
      };
      if (rawPrice >= 1000) body.start_price_krw = rawPrice;
      const res = await client.apiFetch(`/api/stores/${sid}/rotation/publish/start`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      updateLiveRotJob(res?.job || res || { status: "RUNNING", requested_count: skuIds.length, completed_count: 0 });
      hud.setJob(`로테이션 예약 발행 시작 (${skuIds.length}건)...`);
      showToast(toastHost, `${skuIds.length}건 밴드 예약 발행을 시작했습니다.`, { kind: "success" });
      state.rotSelected.clear();
      void renderRotationView();
    } catch (err) {
      showToast(toastHost, `예약 발행 실패: ${err?.message || err}`, { kind: "error", durationMs: 4500 });
      if (btn) btn.disabled = false;
    }
  });
}

async function renderSystemView(signal) {
  const host = document.getElementById("view-system");
  const reqOpts = signal ? { signal } : {};
  const [diag, tokData, storageData, aiUsage] = await Promise.all([
    client.apiFetchCached("/api/hub/diagnostics", reqOpts),
    client.apiFetchCached("/api/hub/tokens", reqOpts),
    client.apiFetchCached("/api/hub/storage/status", { ...reqOpts, ttlMs: 15000 }).catch(() => ({})),
    client.apiFetchCached("/api/hub/ai-usage/summary", { ...reqOpts, ttlMs: 15000 }).catch(() => ({})),
  ]);
  const aiToday = aiUsage.today || {};
  const ai7d = aiUsage.last_7d || {};
  const ai30d = aiUsage.last_30d || {};
  const aiCache = aiUsage.cache_stats || {};
  const master = tokData.master || {};
  const tokens = tokData.tokens || [];
  const origin = window.location.origin;

  host.innerHTML = `
    <div class="grid-split">
      <div class="card">
        <div class="card-title"><span>🔐 관리자 마스터 토큰 & 매장 픽업 토큰 (QR 관리)</span></div>

        <div class="kpi-tile" style="margin-bottom:12px;display:flex;flex-direction:column;gap:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>📲 Android 전용 앱(.apk) 직접 다운로드 QR</strong>
            <span class="chip ok">APK</span>
          </div>
          <div style="font-size:11px;color:rgb(var(--theme-muted));">폰 기본 카메라로 스캔하면 99 OS 안드로이드 앱(.apk)이 바로 다운로드됩니다.</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn btn-emerald" id="openApkQrBtn">📱 앱 다운로드 QR 보기</button>
            <button type="button" class="btn copy-tok-btn" data-url="${escapeHtml(origin + "/download/99-os.apk")}">다운로드 링크 복사</button>
          </div>
        </div>

        <div class="kpi-tile" style="margin-bottom:12px;display:flex;flex-direction:column;gap:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>관리자 마스터 토큰 (전체 OS 제어)</strong>
            <span class="chip sky">ADMIN</span>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn btn-primary open-qr-btn"
              data-id="master" data-title="관리자 마스터 QR" data-sub="전체 권한 OS 관제 (/admin)"
              data-path="${escapeHtml(master.pairing_path || "/admin")}">📱 QR 보기</button>
            <button type="button" class="btn copy-tok-btn" data-url="${escapeHtml(origin + (master.pairing_path || "/admin"))}">링크 복사</button>
          </div>
        </div>

        <form id="createTokForm" style="display:grid;gap:8px;margin-bottom:14px;">
          <input id="tokLabel" class="input" placeholder="토큰 이름 (예: 다미네 매장 폰, 어머니 픽업용)" />
          <select id="tokScope" class="select">
            <option value="all">전체 매장 픽업 (나인티나인 + 다미네)</option>
            <option value="ninety_nine">나인티나인 전용 픽업</option>
            <option value="damine">다미네옷가게 전용 픽업</option>
          </select>
          <button type="submit" class="btn btn-emerald">+ 매장 픽업 전용 토큰 발급</button>
        </form>

        <div style="display:flex;flex-direction:column;gap:8px;">
          ${
            tokens
              .map((t) => {
                const fullUrl = `${origin}${t.pairing_path}`;
                const scopeLabel = t.store_scope === "all" ? "전체 매장" : storeLabel(t.store_scope);
                return `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <strong>${escapeHtml(t.label)}</strong>
                    <span class="chip ok">${escapeHtml(scopeLabel)}</span>
                  </div>
                  <div style="font-family:var(--font-mono);font-size:11px;color:rgb(var(--theme-muted));word-break:break-all;">${escapeHtml(fullUrl)}</div>
                  <div style="display:flex;gap:6px;flex-wrap:wrap;">
                    <button type="button" class="btn btn-primary open-qr-btn"
                      data-id="${escapeHtml(t.token_id)}"
                      data-title="${escapeHtml(t.label)} QR"
                      data-sub="매장 픽업 전용 · ${escapeHtml(scopeLabel)} (/pickup)"
                      data-path="${escapeHtml(t.pairing_path)}">📱 QR 보기</button>
                    <button type="button" class="btn copy-tok-btn" data-url="${escapeHtml(fullUrl)}">링크 복사</button>
                    <button type="button" class="btn copy-raw-tok-btn" data-id="${escapeHtml(t.token_id)}">토큰 복사</button>
                    <button type="button" class="btn alert-tok-btn" data-id="${escapeHtml(t.token_id)}" data-label="${escapeHtml(t.label)}">🔔 알림</button>
                    <button type="button" class="btn rot-tok-btn" data-id="${escapeHtml(t.token_id)}">재발급</button>
                    <button type="button" class="btn btn-danger rev-tok-btn" data-id="${escapeHtml(t.token_id)}">폐기</button>
                  </div>
                </div>`;
              })
              .join("") || `<div style="color:rgb(var(--theme-muted));font-size:12px;">발급된 픽업 전용 토큰이 없습니다.</div>`
          }
        </div>
      </div>

      <div class="card" style="display:flex;flex-direction:column;gap:10px;">
        <div class="card-title" style="margin-bottom:0;"><span>📢 토큰별 커스텀 · 테스트 알림 발송</span></div>
        <form id="customPushForm" style="display:grid;gap:8px;">
          <select id="customPushTarget" class="select">
            <option value="admin_self">관리자 토큰 (내 기기만 테스트)</option>
            <option value="all_pickup">전체 매장 픽업 기기</option>
            ${tokens
              .map(
                (t) => `<option value="${escapeHtml(t.token_id)}">${escapeHtml(t.label)} (${t.store_scope === "all" ? "전체" : storeLabel(t.store_scope)})</option>`,
              )
              .join("")}
          </select>
          <input id="customPushTitle" class="input" placeholder="알림 제목 (기본: 매장 안내)" value="매장 안내" />
          <input id="customPushBody" class="input" placeholder="픽업 기기에 울릴 메시지를 입력하세요 (예: 랄프로렌 니트 택배 보류)" />
          <button type="submit" id="customPushSubmitBtn" class="btn btn-primary">🔔 지금 알림 발송</button>
        </form>
      </div>

      <div class="card" style="display:flex;flex-direction:column;gap:12px;">
        <div class="card-title" style="margin-bottom:0;">
          <span>🩺 24시간 허브 헬스 대시보드</span>
          <span class="chip ${diag.band_session_alerts?.length ? "warn" : "ok"}">
            ${diag.band_session_alerts?.length ? `세션 주의 ${diag.band_session_alerts.length}` : "정상 가동"}
          </span>
        </div>
        ${(() => {
          const sm = diag.system_metrics || {};
          const cpuPct = Number(sm.cpu_pct ?? diag.cpu_pct ?? 0);
          const ramPct = Number(sm.ram_used_pct ?? diag.ram_used_pct ?? 0);
          const ramUsed = Number(sm.ram_used_gb ?? diag.ram_used_gb ?? 0);
          const ramTotal = Number(sm.ram_total_gb ?? diag.ram_total_gb ?? 0);
          const osUp = Number(sm.os_uptime_sec ?? diag.os_uptime_sec ?? 0);
          const osDays = Math.floor(osUp / 86400);
          const osHrs = Math.floor((osUp % 86400) / 3600);
          const osMins = Math.floor((osUp % 3600) / 60);
          const osUpText = osDays > 0 ? `${osDays}일 ${osHrs}시간` : `${osHrs}시간 ${osMins}분`;
          const cpuCol = cpuPct >= 88 ? "#fb7185" : cpuPct >= 70 ? "#fbbf24" : "#34d399";
          const ramCol = ramPct >= 90 ? "#fb7185" : ramPct >= 75 ? "#fbbf24" : "#34d399";
          const guardAlert = Boolean(sm.overload_alert);
          const guardCount = Number(sm.total_interventions || 0);
          const rebootTime = sm.daily_reboot_time || "03:00";
          const autoOk = Boolean(sm.autologon_ok) && Boolean(sm.daily_reboot_ok);
          return `<div class="kpi-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">CPU 사용률</div>
              <div style="font-weight:800;font-family:var(--font-mono);color:${cpuCol};">${cpuPct.toFixed(1)}%</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">RAM 사용량</div>
              <div style="font-weight:800;font-family:var(--font-mono);color:${ramCol};">${ramUsed.toFixed(1)}/${ramTotal.toFixed(1)} GB (${ramPct.toFixed(0)}%)</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">서버 PC 부팅 가동</div>
              <div style="font-weight:800;font-family:var(--font-mono);">${escapeHtml(osUpText)}</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">v3 서버 가동</div>
              <div style="font-weight:800;font-family:var(--font-mono);">${escapeHtml(Math.floor(Number(diag.uptime_sec || 0) / 3600) + "시간 " + Math.floor((Number(diag.uptime_sec || 0) % 3600) / 60) + "분")}</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">디스크 여유</div>
              <div style="font-weight:800;font-family:var(--font-mono);">${escapeHtml(String(diag.disk_free_gb ?? "-"))} / ${escapeHtml(String(diag.disk_total_gb ?? "-"))} GB</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">실시간 SSE / 푸시</div>
              <div style="font-weight:800;font-family:var(--font-mono);">${escapeHtml(String(diag.sse_clients ?? 0))}/${escapeHtml(String(diag.max_sse_clients ?? 32))} · 🔔${escapeHtml(String(diag.push_subscriptions_total ?? 0))}</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">Google Drive 미러</div>
              <div style="font-weight:800;">${diag.backup_mirror_exists ? "✅ 연결됨" : diag.backup_mirror_dir ? "⚠ 경로 확인" : "미설정"}</div>
            </div>
            <div class="kpi-tile">
              <div style="font-size:11px;color:rgb(var(--theme-muted));">과부하 보호 · 자동 재부팅</div>
              <div style="font-weight:800;font-size:12px;color:${guardAlert ? "#fb7185" : "#34d399"};">${guardAlert ? "⚠ 과부하 보호 발동" : `🛡️ 감시 중 (조치 ${guardCount}회)`}</div>
              <div style="font-size:10.5px;color:rgb(var(--theme-muted));">매일 ${escapeHtml(rebootTime)} 재부팅 · 자동로그인 ${autoOk ? "✅" : "확인필요"}</div>
            </div>
          </div>`;
        })()}
        <div style="display:flex;flex-direction:column;gap:6px;">
          ${Object.entries(diag.store_health || {})
            .map(([sid, sh]) => {
              const bkChip =
                sh.backup_ok === true
                  ? `<span class="chip ok">백업 정상${sh.backup_fk_ok ? " · FK OK" : ""}</span>`
                  : sh.backup_ok === false
                    ? `<span class="chip err">백업 오류</span>`
                    : `<span class="chip">백업 없음</span>`;
              const bandChip =
                Number(sh.band_total || 0) > 0 && Number(sh.band_connected || 0) === Number(sh.band_total || 0)
                  ? `<span class="chip ok">밴드 ${sh.band_connected}/${sh.band_total}</span>`
                  : `<span class="chip warn">밴드 ${sh.band_connected || 0}/${sh.band_total || 0}</span>`;
              return `<div class="kpi-tile" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                <div>
                  <strong>${escapeHtml(storeLabel(sid))}</strong>
                  <div style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">DB ${escapeHtml(String(sh.db_size_mb ?? 0))}MB (WAL ${escapeHtml(String(sh.wal_size_mb ?? 0))}MB)</div>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">${bkChip}${bandChip}</div>
              </div>`;
            })
            .join("")}
        </div>
      </div>

      <div class="card" style="display:flex;flex-direction:column;gap:12px;">
        <div class="card-title" style="margin-bottom:0;">
          <span>🖥 v3 서버 제어 &amp; 로그</span>
          <span class="chip sky">Server-First v3</span>
        </div>
        <div style="font-size:12px;color:rgb(var(--theme-muted));">
          가동 스토어: ${escapeHtml((diag.stores || state.stores).map(storeLabel).join(", "))} · 현재 선택: <strong>${escapeHtml(storeLabel(state.activeStore))}</strong>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;">
          <button type="button" class="btn btn-primary" id="hubBandScanQuickBtn">🔍 밴드 3일 증분 스캔</button>
          <button type="button" class="btn" id="hubBandScanFullBtn">📋 밴드 30일 전체 스캔</button>
          <button type="button" class="btn btn-primary" id="hubBunjangSold30dBtn">⚡ 번장 30일 판매완료 동기화</button>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;">
          <button type="button" class="btn" id="hubBackupBtn">💾 지금 DB 백업</button>
          <button type="button" class="btn" id="hubChromeBtn">🧹 크롬 정리</button>
          <button type="button" class="btn" id="hubLogsBtn">📄 실시간 로그 보기</button>
          <button type="button" class="btn btn-primary" id="hubUpdateBtn">⬆ 원격 업데이트 (v3)</button>
          <button type="button" class="btn" id="hubRestartBtn">🔄 v3 프로세스 재기동</button>
          <button type="button" class="btn btn-danger" id="hubRebootPcBtn">🔌 서버 PC 재부팅</button>
          <button type="button" class="btn" id="hubConfigRebootBtn">⚙ 03:00 재부팅·자동로그인</button>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <button type="button" class="btn" id="hubStorageCleanupBtn">🧹 캐시·디스크 정리</button>
          <span style="font-size:11px;color:rgb(var(--theme-muted));">
            디스크 여유 <strong>${Number(storageData.disk_free_gb || 0).toFixed(1)} GB</strong>
            (${Number(storageData.disk_used_pct || 0).toFixed(0)}% 사용) · 관리 캐시 <strong>${Number(storageData.managed_total_mb || 0).toFixed(1)} MB</strong>
          </span>
        </div>
        <div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>🤖 서버 AI 토큰 · 비용 일일 추적 (전체 스토어)</strong>
            <span class="chip sky">캐시 ${Number(aiCache.vision_cache_entries || 0) + Number(aiCache.response_cache_entries || 0)}건</span>
          </div>
          <div style="font-size:12px;color:rgb(var(--theme-fg));">
            오늘 <strong>${Number(aiToday.calls || 0)}회</strong> · ${Number(aiToday.total_tokens || 0).toLocaleString()} tok · <strong>${formatKrw(aiToday.cost_krw || 0)}</strong>
            (캐시 적중 ${Number(aiToday.cache_hit_pct || 0).toFixed(0)}%)
          </div>
          <div style="font-size:11px;color:rgb(var(--theme-muted));">
            최근 7일: ${Number(ai7d.calls || 0)}회 · ${formatKrw(ai7d.cost_krw || 0)} &nbsp;|&nbsp;
            최근 30일: ${Number(ai30d.calls || 0)}회 · ${formatKrw(ai30d.cost_krw || 0)}
          </div>
        </div>
        <pre id="hubLogsPre" class="log-pre" style="display:none;">로그 불러오는 중...</pre>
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
    showToast(toastHost, "새 매장 픽업 토큰을 발급했습니다.", { kind: "success" });
    client.invalidateCache("/api/hub/tokens");
    void renderSystemView();
  });

  document.getElementById("openApkQrBtn")?.addEventListener("click", () => {
    openQrModal({
      tokenId: "apk",
      title: "📲 99 OS Android 앱 다운로드 QR",
      subtitle: "폰 기본 카메라로 스캔하면 앱(.apk) 다운로드로 바로 연결됩니다.",
      qrUrlOverride: `/api/hub/apk-qr?origin=${encodeURIComponent(origin)}`,
      displayValue: `${origin}/download/99-os.apk`,
      isApk: true,
    });
  });
  host.querySelectorAll(".open-qr-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tid = String(btn.dataset.id || "");
      const matched = tokens.find((t) => String(t.token_id || "") === tid);
      const rawTok = tid === "master" ? String(master.token || "") : String(matched?.token || "");
      openQrModal({
        tokenId: tid,
        title: btn.dataset.title,
        subtitle: `${btn.dataset.sub} · 순수 토큰 전용 QR`,
        rawToken: rawTok,
      });
    });
  });
  host.querySelectorAll(".copy-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.url);
        showToast(toastHost, "접속 링크를 복사했습니다.");
      } catch {
        showToast(toastHost, btn.dataset.url);
      }
    });
  });
  const rawTokenById = new Map(tokens.map((t) => [String(t.token_id || ""), String(t.token || "")]));
  host.querySelectorAll(".copy-raw-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const raw = rawTokenById.get(String(btn.dataset.id || "")) || "";
      if (!raw) return;
      try {
        await navigator.clipboard.writeText(raw);
        showToast(toastHost, "픽업 토큰 값을 복사했습니다.");
      } catch {
        showToast(toastHost, raw);
      }
    });
  });
  host.querySelectorAll(".alert-tok-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sel = document.getElementById("customPushTarget");
      const bodyInp = document.getElementById("customPushBody");
      if (sel) sel.value = btn.dataset.id || "all_pickup";
      bodyInp?.scrollIntoView({ behavior: "smooth", block: "center" });
      bodyInp?.focus();
      showToast(toastHost, `[${btn.dataset.label || "픽업"}] 대상이 선택되었습니다.`);
    });
  });

  document.getElementById("customPushForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const target_token_id = document.getElementById("customPushTarget")?.value || "all_pickup";
    const title = (document.getElementById("customPushTitle")?.value || "").trim() || "매장 안내";
    const bodyText = (document.getElementById("customPushBody")?.value || "").trim();
    if (!bodyText) {
      showToast(toastHost, "알림 메시지 내용을 입력하세요.");
      return;
    }
    const submitBtn = document.getElementById("customPushSubmitBtn");
    if (submitBtn) submitBtn.disabled = true;
    try {
      const res = await client.apiFetch("/api/push/send-custom", {
        method: "POST",
        body: JSON.stringify({ target_token_id, title, body: bodyText, urgent: true }),
      });
      const pushSummary =
        res.total > 0 ? `푸시 ${res.sent}/${res.total}대 + 실시간 알림` : "실시간 인앱 알림 & 히스토리 기록";
      showToast(toastHost, `📢 알림 발송 완료 (${pushSummary})`);
      const bodyInp = document.getElementById("customPushBody");
      if (bodyInp) bodyInp.value = "";
    } catch (err) {
      showToast(toastHost, `알림 발송 실패: ${err.message}`);
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  host.querySelectorAll(".rot-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/rotate`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      showToast(toastHost, "토큰을 재발급했습니다.", { kind: "success" });
      client.invalidateCache("/api/hub/tokens");
      void renderSystemView();
    });
  });
  host.querySelectorAll(".rev-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/revoke`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      showToast(toastHost, "토큰을 즉시 폐기했습니다.", { kind: "warning" });
      client.invalidateCache("/api/hub/tokens");
      void renderSystemView();
    });
  });

  const triggerHubBandScan = async (mode, days) => {
    const sid = encodeURIComponent(state.activeStore);
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/band/scan/start`, {
        method: "POST",
        body: JSON.stringify({ mode, days }),
      });
      if (res && res.job) {
        updateLiveBandJob(res.job);
      }
      showToast(
        toastHost,
        `[${storeLabel(state.activeStore)}] 서버 PC 밴드 ${days}일 스캔을 시작했습니다.`,
        { kind: "success" },
      );
      scheduleLiveOpsRefresh(600);
    } catch (err) {
      showToast(toastHost, `밴드 스캔 시작 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
    }
  };
  document.getElementById("hubBandScanQuickBtn")?.addEventListener("click", () => void triggerHubBandScan("incremental", 3));
  document.getElementById("hubBandScanFullBtn")?.addEventListener("click", () => void triggerHubBandScan("full", 30));
  document.getElementById("hubBunjangSold30dBtn")?.addEventListener("click", async () => {
    const sid = encodeURIComponent(state.activeStore);
    const btn = document.getElementById("hubBunjangSold30dBtn");
    if (btn) btn.disabled = true;
    try {
      await client.apiFetch(`/api/stores/${sid}/bunjang/sync/start`, {
        method: "POST",
        body: JSON.stringify({ mode: "sold_30d", days: 30 }),
      });
      showToast(
        toastHost,
        `[${storeLabel(state.activeStore)}] 서버 PC 번장 30일 판매완료 동기화를 시작했습니다.`,
        { kind: "success" },
      );
      scheduleLiveOpsRefresh(600);
    } catch (err) {
      showToast(toastHost, `번장 30일 판매완료 동기화 실패: ${err.message}`, {
        kind: "error",
        durationMs: 4500,
      });
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById("hubBackupBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubBackupBtn");
    if (btn) btn.disabled = true;
    try {
      await client.apiFetch("/api/hub/backup/run", { method: "POST", body: JSON.stringify({}) });
      showToast(toastHost, "SQLite 백업을 완료했습니다.", { kind: "success" });
      client.invalidateCache("/api/hub/diagnostics");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `백업 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  document.getElementById("hubStorageCleanupBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubStorageCleanupBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/storage/cleanup", {
        method: "POST",
        body: JSON.stringify({ dry_run: false }),
      });
      showToast(
        toastHost,
        `서버 디스크 정리 완료: ${Number(res.removed_files || 0)}개 삭제 (${Number(res.freed_mb || 0).toFixed(1)} MB 확보)`,
        { kind: "success" },
      );
      client.invalidateCache("/api/hub/storage/status");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `디스크 정리 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  document.getElementById("hubChromeBtn")?.addEventListener("click", async () => {
    await client.apiFetch("/api/hub/chrome/cleanup", { method: "POST", body: JSON.stringify({}) });
    showToast(toastHost, "유휴 크롬 프로세스를 정리했습니다.");
  });
  document.getElementById("hubLogsBtn")?.addEventListener("click", async () => {
    const pre = document.getElementById("hubLogsPre");
    if (!pre) return;
    pre.style.display = "block";
    pre.textContent = "허브 로그 불러오는 중...";
    const res = await client.apiFetch("/api/hub/logs/tail?lines=120");
    pre.textContent = (res.lines || []).join("\n") || "로그가 비어 있습니다.";
    pre.scrollTop = pre.scrollHeight;
  });
  const runSelfUpdate = async (forceRestart) => {
    const btn = document.getElementById(forceRestart ? "hubRestartBtn" : "hubUpdateBtn");
    if (forceRestart && !window.confirm("v3 서버를 원격으로 재기동할까요? (약 5초간 연결이 끊깁니다)")) {
      return;
    }
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/self-update", {
        method: "POST",
        body: JSON.stringify({ branch: "v3", force_restart: forceRestart }),
      });
      const rev = res.before && res.after ? ` (${res.before} → ${res.after})` : "";
      const msg = res.message || (res.restarting ? `재기동 예약됨${rev}` : `이미 최신 버전입니다${rev}`);
      showToast(toastHost, msg, { kind: "success", durationMs: 5000 });
    } catch (err) {
      showToast(toastHost, `원격 작업 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  };
  document.getElementById("hubUpdateBtn")?.addEventListener("click", () => void runSelfUpdate(false));
  document.getElementById("hubRestartBtn")?.addEventListener("click", () => void runSelfUpdate(true));
  document.getElementById("hubRebootPcBtn")?.addEventListener("click", async () => {
    if (!window.confirm("서버 PC(Windows)를 완전히 재부팅할까요?\n약 1~2분간 연결이 끊긴 뒤 자동 로그인되어 복구됩니다.")) {
      return;
    }
    const btn = document.getElementById("hubRebootPcBtn");
    if (btn) btn.disabled = true;
    try {
      let res = await client.apiFetch("/api/hub/system/reboot", {
        method: "POST",
        body: JSON.stringify({ force: false }),
      });
      if (res.blocked_by_lockout) {
        if (window.confirm(`${res.message}\n그래도 지금 강제 재부팅할까요?`)) {
          res = await client.apiFetch("/api/hub/system/reboot", {
            method: "POST",
            body: JSON.stringify({ force: true }),
          });
        } else {
          return;
        }
      }
      showToast(toastHost, res.message || "서버 PC 재부팅을 시작했습니다.", { kind: "warning", durationMs: 6000 });
    } catch (err) {
      showToast(toastHost, `서버 PC 재부팅 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  document.getElementById("hubConfigRebootBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubConfigRebootBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/system/configure-reboot", {
        method: "POST",
        body: JSON.stringify({}),
      });
      const ok = Boolean(res.autologon_ok) && Boolean(res.daily_reboot_ok);
      showToast(
        toastHost,
        ok
          ? `자동 로그인(${res.username || "나"}) 및 매일 ${res.daily_reboot_time || "03:00"} 재부팅 스케줄 확인 완료`
          : `설정 일부 미완료: ${(res.errors || []).join(", ") || "관리자 권한 확인 필요"}`,
        { kind: ok ? "success" : "warning", durationMs: 5000 },
      );
      client.invalidateCache("/api/hub/diagnostics");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `자동 재부팅 설정 확인 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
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
      openAuth("토큰이 유효하지 않습니다. 다시 입력하세요.");
    } else if (err.status === 403) {
      openAuth("관리자 권한이 없는 토큰입니다. 픽업 전용 토큰은 /pickup을 이용해 주세요.");
    } else if (force || !state.tabRenderedStore[tab]) {
      showToast(toastHost, `불러오기 실패: ${err.message}`);
    }
  } finally {
    if (state.tabAbort === ac) state.tabAbort = null;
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
          void refreshActiveTab();
        } else if (evt === "rotation_publish_progress") {
          const p = data.payload || {};
          const cur = p.completed_count ?? p.progress_current ?? p.done;
          const tot = p.requested_count ?? p.progress_total ?? p.total;
          hud.setJob(tot > 0 ? `로테이션 발행 ${cur ?? 0}/${tot}` : "로테이션 발행 진행 중");
          updateLiveRotJob(p);
          updateMobileNavIndicators({ rotPublishRunning: true });
        } else if (evt === "rotation_publish_finished") {
          hud.setJob("");
          updateLiveRotJob(data.payload || { status: "DONE", progress_pct: 100, result_summary: "예약 발행 완료" });
          updateMobileNavIndicators({ rotPublishRunning: false });
          showToast(toastHost, "로테이션 예약 발행이 완료되었습니다.", {
            kind: "success",
            durationMs: 4500,
            actionLabel: "결과 보기",
            onAction: () => switchTab("rotation"),
          });
          void refreshActiveTab();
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
          void refreshActiveTab();
        } else if (evt === "sku_synced" || evt === "media_synced") {
          scheduleLiveOpsRefresh(450);
        } else if (
          evt === "pickup_updated" ||
          evt === "sale_confirmed" ||
          evt === "band_posts_synced" ||
          evt === "band_sold_detected" ||
          evt === "bunjang_sold_detected"
        ) {
          scheduleSseRefresh(450);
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
document.querySelectorAll("[data-open-pickup='1']").forEach((link) => {
  link.addEventListener("click", (e) => {
    e.preventDefault();
    const tok = client.getToken();
    window.location.href = tok ? `/pickup?token=${encodeURIComponent(tok)}` : "/pickup";
  });
});
document.getElementById("refreshBtn")?.addEventListener("click", () => void refreshActiveTab());
document.getElementById("logoutBtn")?.addEventListener("click", () => openAuth("새 토큰을 입력하세요."));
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
  attachPullToRefresh(document.querySelector(".page-body"), () => refreshActiveTab());
  void bootstrap();
});


// ─── Server-First Unified Inventory View (PR-202) ─────────────────────────
let invSearchQuery = "";
let invStateFilter = "ACTIVE";

async function renderInventoryView(signal) {
  const host = document.getElementById("view-inventory");
  if (!host) return;
  const sid = state.activeStore;
  const qs = new URLSearchParams({
    q: invSearchQuery,
    state: invStateFilter,
    limit: "120",
  });
  const data = await client.apiFetch(
    `/api/stores/${encodeURIComponent(sid)}/inventory?${qs.toString()}`,
    { signal }
  );
  const counts = data.counts || {};
  const items = Array.isArray(data.items) ? data.items : [];

  const cardsHtml = items.length
    ? items
        .map((it) => {
          const isSold = String(it.state || "").toUpperCase() === "SOLD";
          const chBadge = isSold
            ? it.sold_channel === "karrot"
              ? "🥕 당근 판매완료"
              : it.sold_channel === "bunjang"
                ? "⚡ 번장 판매완료"
                : it.sold_channel === "band"
                  ? "📢 밴드 판매완료"
                  : "✅ 판매완료"
            : it.bunjang_active
              ? "⚡ 번장 판매중"
              : "📦 보관중";
          const priceLabel = formatKrw(isSold && it.sold_price_krw > 0 ? it.sold_price_krw : it.price_krw);
          const thumbUrl = it.thumbnail_url ? client.authedUrl(it.thumbnail_url) : "";
          const thumb = thumbUrl
            ? `<button type="button" class="inv-photo-btn" data-url="${escapeHtml(thumbUrl)}" data-title="${escapeHtml(it.title || "")}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;"><img src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" style="width:60px;height:60px;object-fit:cover;border-radius:10px;background:rgb(var(--theme-surface));" /></button>`
            : `<div style="width:60px;height:60px;border-radius:10px;background:rgb(var(--theme-surface));display:flex;align-items:center;justify-content:center;font-size:20px;flex-shrink:0;">👕</div>`;
          const actionsHtml = isSold
            ? `<span class="chip ok">${escapeHtml(chBadge)}</span>`
            : `<div style="display:flex;gap:6px;flex-wrap:wrap;">
                <button type="button" class="btn btn-sm btn-primary inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="karrot" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🥕 당근</button>
                <button type="button" class="btn btn-sm inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="offline" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🏪 매장</button>
                <button type="button" class="btn btn-sm inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="direct" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🤝 직거래</button>
              </div>`;
          return `
            <div class="card" style="padding:12px;display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap;">
              <div style="display:flex;gap:12px;align-items:center;min-width:220px;flex:1;">
                ${thumb}
                <div style="min-width:0;">
                  <div style="font-weight:700;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(it.title)}</div>
                  <div style="font-size:12px;color:rgb(var(--theme-muted));margin-top:2px;">
                    ${escapeHtml(it.sku_code || it.sku_id)} · ${escapeHtml(it.brand || "-")} · ${escapeHtml(it.size || "Free")} · <strong>${priceLabel}</strong>
                  </div>
                  <div style="font-size:11px;color:rgb(var(--theme-muted));margin-top:2px;">${escapeHtml(chBadge)}</div>
                </div>
              </div>
              <div>${actionsHtml}</div>
            </div>`;
        })
        .join("")
    : `<div class="card" style="padding:24px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 재고 상품이 없습니다.</div>`;

  host.innerHTML = `
    <div class="grid-kpi" style="margin-bottom:12px;">
      <div class="kpi-tile"><div class="kpi-label">v3 서버 통합재고</div><div class="kpi-val">${counts.total || 0}</div><div class="kpi-meta">서버 PC 단일 원본 (SSOT)</div></div>
      <div class="kpi-tile"><div class="kpi-label">판매중 / 보관</div><div class="kpi-val" style="color:var(--accent-blue);">${counts.active || 0}</div><div class="kpi-meta">당근 · 매장 · 직거래 즉시 확정</div></div>
      <div class="kpi-tile"><div class="kpi-label">판매완료</div><div class="kpi-val" style="color:var(--accent-emerald);">${counts.sold || 0}</div><div class="kpi-meta">당근 ${counts.karrot_sold || 0}건 포함</div></div>
    </div>
    <div class="card" style="padding:12px;margin-bottom:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <input id="invSearchInput" class="input" type="search" value="${escapeHtml(invSearchQuery)}" placeholder="상품명 · 브랜드 · SKU코드 검색..." style="flex:1;min-width:180px;" />
      <div style="display:flex;gap:6px;">
        <button type="button" class="btn btn-sm ${invStateFilter === "ACTIVE" ? "btn-primary" : ""} inv-filter-btn" data-st="ACTIVE">판매중</button>
        <button type="button" class="btn btn-sm ${invStateFilter === "SOLD" ? "btn-primary" : ""} inv-filter-btn" data-st="SOLD">판매완료</button>
        <button type="button" class="btn btn-sm ${invStateFilter === "ALL" ? "btn-primary" : ""} inv-filter-btn" data-st="ALL">전체</button>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:8px;">${cardsHtml}</div>
  `;

  const searchInput = host.querySelector("#invSearchInput");
  if (searchInput) {
    let timer = null;
    searchInput.addEventListener("input", () => {
      invSearchQuery = searchInput.value.trim();
      clearTimeout(timer);
      timer = setTimeout(() => void refreshActiveTab({ force: true }), 260);
    });
  }
  host.querySelectorAll(".inv-photo-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const u = btn.dataset.url || "";
      if (u) lightbox.open([u], btn.dataset.title || "재고 사진", 0);
    });
  });
  host.querySelectorAll(".inv-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      invStateFilter = btn.dataset.st || "ACTIVE";
      void refreshActiveTab({ force: true });
    });
  });
  host.querySelectorAll(".inv-sell-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const skuId = btn.dataset.sku || "";
      const ch = btn.dataset.ch || "karrot";
      const defPrice = Number(btn.dataset.price || 0);
      const title = btn.dataset.title || skuId;
      const chName = ch === "karrot" ? "🥕 당근마켓" : ch === "offline" ? "🏪 매장 판매" : "🤝 직거래";
      const rawPrice = window.prompt(
        `[${title}]\n${chName} 판매완료 금액(원)을 입력하세요 (번장 자동 숨김):`,
        String(defPrice > 0 ? defPrice : "")
      );
      if (rawPrice === null) return;
      const parsed = Number(String(rawPrice).replace(/[^0-9]/g, ""));
      if (!Number.isFinite(parsed) || parsed <= 0) {
        showToast(toastHost, "올바른 판매 금액을 입력하세요.", "error");
        return;
      }
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/sales/confirm`, {
          method: "POST",
          body: JSON.stringify({
            sku_id: skuId,
            sold_price_krw: Math.round(parsed),
            channel_code: ch,
            hide_bunjang: true,
          }),
        });
        showToast(toastHost, `${chName} 판매완료 반영됨 (${formatKrw(parsed)})`, "success");
        client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
        void refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `판매완료 실패: ${err.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });
}
