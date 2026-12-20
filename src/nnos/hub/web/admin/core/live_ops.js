/**
 * Admin Command Center v3 — Live-Ops telemetry card, mobile nav badges, & job progress cards.
 */
import { escapeHtml } from "/shared/api.js?v=341";
import { client, state } from "./context.js?v=341";

export function formatLiveSourceBadge(source) {
  const s = String(source || "hub");
  if (s === "main_pc" || s === "ingest") return { label: "메인PC 업로드", color: "#34d399", bg: "rgba(16,185,129,0.14)" };
  if (s === "media") return { label: "미디어", color: "#38bdf8", bg: "rgba(56,189,248,0.14)" };
  if (s === "band") return { label: "밴드", color: "#fbbf24", bg: "rgba(251,191,36,0.14)" };
  if (s === "bunjang") return { label: "번개장터", color: "#f97316", bg: "rgba(249,115,22,0.14)" };
  if (s === "clockwork") return { label: "자율 엔진", color: "#a78bfa", bg: "rgba(167,139,250,0.14)" };
  if (s === "job" || s === "scheduler") return { label: "v3 작업", color: "#60a5fa", bg: "rgba(96,165,250,0.14)" };
  return { label: "v3 서버", color: "#cbd5e1", bg: "rgba(148,163,184,0.14)" };
}

export function renderLiveOpsCardHtml(live) {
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

export async function refreshLiveOpsCardOnly({ force = false } = {}) {
  const card = document.getElementById("liveOpsBoardCard");
  if (!card || state.activeTab !== "control" || document.hidden || state.liveOpsInFlight) return;
  state.liveOpsInFlight = true;
  try {
    const sid = encodeURIComponent(state.activeStore);
    const livePath = `/api/stores/${sid}/live-ops`;
    const fetchUrl = force ? `${livePath}?refresh=true` : livePath;
    if (force) client.invalidateCache?.(livePath);
    const live = await client.apiFetchCached(fetchUrl, { force });
    if (live?.status === "warming") {
      client.invalidateCache?.(livePath);
      if (card.dataset.ready !== "1") {
        card.innerHTML = `<div style="font-size:12px;color:rgb(var(--theme-muted));">실시간 OS · 사진 현황을 준비하는 중...</div>`;
      }
      if (!state.liveOpsWarmTimer) {
        state.liveOpsWarmTimer = window.setTimeout(() => {
          state.liveOpsWarmTimer = null;
          void refreshLiveOpsCardOnly();
        }, 1200);
      }
      return;
    }
    if (state.liveOpsWarmTimer) {
      window.clearTimeout(state.liveOpsWarmTimer);
      state.liveOpsWarmTimer = null;
    }
    card.dataset.ready = "1";
    card.innerHTML = renderLiveOpsCardHtml(live);
    document.getElementById("liveOpsRefreshBtn")?.addEventListener("click", () => void refreshLiveOpsCardOnly({ force: true }));
  } catch {
    // Ignore transient background poll errors.
  } finally {
    state.liveOpsInFlight = false;
  }
}

export function updateMobileNavIndicators({ exceptionCount, bandScanRunning, rotPublishRunning } = {}) {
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
        badge.style.display = "";
        badge.textContent = n > 99 ? "99+" : String(n);
      } else if (badge) {
        if (badge.id === "excBadgeSide") {
          badge.style.display = "none";
          badge.textContent = "0";
        } else {
          badge.remove();
        }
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

export function ensureLiveOpsPolling() {
  if (state.liveOpsTimer) return;
  state.liveOpsTimer = window.setInterval(() => {
    if (state.activeTab === "control" && !document.hidden) {
      void refreshLiveOpsCardOnly();
    }
  }, 15000);
}

export function renderJobCardHtml(job, titleLabel) {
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
  const failedCount = Array.isArray(job.failed) ? job.failed.length : Number(job.failed_count || 0);
  const canRetry = !running && failedCount > 0 && String(titleLabel || "").includes("예약 발행");
  return `<div class="admin-job-card ${running ? "is-running" : ""}">
    <div class="admin-job-head">
      <span>${escapeHtml(titleLabel)}</span>
      <span class="chip ${chipCls}">${escapeHtml(statusText)}</span>
    </div>
    ${running ? `<div class="admin-job-track"><div class="admin-job-fill" style="width:${pct}%"></div></div>` : ""}
    ${msg ? `<div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(msg)}</div>` : ""}
    ${canRetry ? `<div style="display:flex;gap:6px;margin-top:4px;"><button type="button" class="btn btn-sm btn-primary rot-retry-failed-btn">🔄 실패 ${failedCount}건만 즉시 재시도</button></div>` : ""}
  </div>`;
}

export function updateLiveBandJob(job) {
  state.bandScanJob = job;
  const host = document.getElementById("bandJobHost");
  if (host) host.innerHTML = renderJobCardHtml(job, "🔍 밴드 동기화 작업");
}

export function updateLiveRotJob(job) {
  state.rotPublishJob = job;
  const host = document.getElementById("rotJobHost");
  if (host) host.innerHTML = renderJobCardHtml(job, "🚀 밴드 예약 발행 작업");
}
