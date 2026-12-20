/**
 * Admin Command Center v3 — Tokens, Diagnostics & Server PC Control tab (Progressive Skeleton Hydration).
 */
import { escapeHtml, formatKrw } from "/shared/api.js?v=341";
import { client, state, storeLabel } from "../core/context.js?v=341";
import { bindSystemActionHandlers, bindTokenHandlers } from "./system_ops.js?v=341";

function renderSkeletonTile(label, msg = "불러오는 중...") {
  return `
    <div class="kpi-tile" style="opacity:0.78;">
      <div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(label)}</div>
      <div style="font-size:12px;font-weight:700;margin-top:4px;color:var(--accent-sky, #38bdf8);">⏳ ${escapeHtml(msg)}</div>
    </div>
  `;
}

function renderTokensSectionHtml(tokData, origin) {
  const master = tokData.master || {};
  const tokens = tokData.tokens || [];
  return `
    <div class="card-title"><span>🔐 관리자 마스터 토큰 &amp; 매장 픽업 토큰 (QR 포함)</span></div>

    <div class="kpi-tile" style="margin-bottom:12px;display:flex;flex-direction:column;gap:8px;">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>📱 Android 전용 앱(.apk) 직접 다운로드 QR (어드민 / 픽업 분리)</strong>
        <span class="chip ok">APK 2종</span>
      </div>
      <div style="font-size:11px;color:rgb(var(--theme-muted));">폰 카메라로 스캔하면 어드민 전용(99 OS) 또는 매장 픽업 전용(99 픽업) 앱을 각각 설치할 수 있습니다.</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="btn btn-primary" id="openApkAdminQrBtn">📱 99 OS (어드민용) QR</button>
        <button type="button" class="btn btn-emerald" id="openApkPickupQrBtn">📦 99 픽업 (픽업용) QR</button>
      </div>
    </div>

    <div class="kpi-tile" style="margin-bottom:12px;display:flex;flex-direction:column;gap:8px;">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>관리자 마스터 토큰 (전체 OS 제어)</strong>
        <span class="chip sky">ADMIN</span>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <button type="button" class="btn btn-primary open-qr-btn"
          data-id="master" data-title="관리자 마스터 QR" data-sub="전체 관제 OS 권한 (/admin)"
          data-path="${escapeHtml(master.pairing_path || "/admin")}">📱 QR 보기</button>
      </div>
    </div>

    <form id="createTokForm" style="display:grid;gap:8px;margin-bottom:14px;">
      <input id="tokLabel" class="input" placeholder="토큰 이름 (예: 다미네 매장 폰, 어머니 PC용)" />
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
            const maskedUrl = fullUrl.replace(/([?&]token=)([^&]{4})[^&]*([^&]{4})/i, "$1$2••••$3");
            const scopeLabel = t.store_scope === "all" ? "전체 매장" : storeLabel(t.store_scope);
            return `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                <strong>${escapeHtml(t.label)}</strong>
                <span class="chip ok">${escapeHtml(scopeLabel)}</span>
              </div>
              <div style="font-family:var(--font-mono);font-size:11px;color:rgb(var(--theme-muted));overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="보안상 토큰 일부가 가려져 있습니다. QR 보기 또는 복사를 사용하세요.">${escapeHtml(maskedUrl)}</div>
              <div style="display:flex;gap:6px;flex-wrap:wrap;">
                <button type="button" class="btn btn-primary open-qr-btn"
                  data-id="${escapeHtml(t.token_id)}"
                  data-title="${escapeHtml(t.label)} QR"
                  data-sub="매장 픽업 전용 · ${escapeHtml(scopeLabel)} (/pickup)"
                  data-path="${escapeHtml(t.pairing_path)}">📱 QR 보기</button>
                <button type="button" class="btn rot-tok-btn" data-id="${escapeHtml(t.token_id)}">재발급</button>
                <button type="button" class="btn btn-danger rev-tok-btn" data-id="${escapeHtml(t.token_id)}">폐기</button>
              </div>
            </div>`;
          })
          .join("") || `<div style="color:rgb(var(--theme-muted));font-size:12px;">발급된 매장 픽업 토큰이 없습니다.</div>`
      }
    </div>
  `;
}

function renderDiagnosticsSectionHtml(diag) {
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

  return `
    <div class="card-title" style="margin-bottom:0;">
      <span>🩺 24시간 허브 헬스 대시보드</span>
      <span class="chip ${diag.band_session_alerts?.length ? "warn" : "ok"}">
        ${diag.band_session_alerts?.length ? `세션 주의 ${diag.band_session_alerts.length}` : "세션 정상"}
      </span>
    </div>
    <div class="kpi-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">
      <div class="kpi-tile">
        <div style="font-size:11px;color:rgb(var(--theme-muted));">CPU 사용률</div>
        <div style="font-weight:800;font-family:var(--font-mono);color:${cpuCol};">${cpuPct.toFixed(1)}%</div>
      </div>
      <div class="kpi-tile">
        <div style="font-size:11px;color:rgb(var(--theme-muted));">RAM 사용률</div>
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
        <div style="font-weight:800;font-family:var(--font-mono);font-size:clamp(13px,3.4vw,15px);white-space:nowrap;">${escapeHtml(String(diag.disk_free_gb ?? "-"))}/${escapeHtml(String(diag.disk_total_gb ?? "-"))} GB</div>
      </div>
      <div class="kpi-tile">
        <div style="font-size:11px;color:rgb(var(--theme-muted));">실시간 SSE / 푸시</div>
        <div style="font-weight:800;font-family:var(--font-mono);">${escapeHtml(String(diag.sse_clients ?? 0))}/${escapeHtml(String(diag.max_sse_clients ?? 32))} · 🔔${escapeHtml(String(diag.push_subscriptions_total ?? 0))}</div>
      </div>
      <div class="kpi-tile">
        <div style="font-size:11px;color:rgb(var(--theme-muted));">Google Drive 미러</div>
        <div style="font-weight:800;">${diag.backup_mirror_exists ? "✓ 연결됨" : diag.backup_mirror_dir ? "⚠ 경로 확인" : "미설정"}</div>
      </div>
      <div class="kpi-tile">
        <div style="font-size:11px;color:rgb(var(--theme-muted));">과부하 보호 · 자동 재부팅</div>
        <div style="font-weight:800;font-size:12px;color:${guardAlert ? "#fb7185" : "#34d399"};">${guardAlert ? "⚠ 과부하 보호 작동중" : `🛡️ 감시 중 (누적 ${guardCount}회)`}</div>
        <div style="font-size:10.5px;color:rgb(var(--theme-muted));">매일 ${escapeHtml(rebootTime)} 재부팅 · 자동로그인 ${autoOk ? "✓" : "확인필요"}</div>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:6px;">
      ${
        Array.isArray(diag.band_session_alerts) && diag.band_session_alerts.length > 0
          ? `<div class="kpi-tile" style="border-color:rgba(245,158,11,0.45);background:rgba(245,158,11,0.08);font-size:12px;">
              <strong style="color:#fbbf24;">⚠ 밴드 세션 주의 알림 (${diag.band_session_alerts.length}건)</strong>
              <div style="margin-top:4px;display:grid;gap:2px;font-size:11px;">
                ${diag.band_session_alerts
                  .map(
                    (a) =>
                      `<div>• ${escapeHtml(storeLabel(a.store_id || ""))} (${escapeHtml(a.account_id || "default")}): ${escapeHtml(a.reason || a.status || "재로그인 필요")}</div>`,
                  )
                  .join("")}
              </div>
            </div>`
          : ""
      }
      ${Object.entries(diag.store_health || {})
        .map(([sid, sh]) => {
          const bkChip =
            sh.backup_ok === true
              ? `<span class="chip ok">백업 정상${sh.backup_fk_ok ? " · FK OK" : ""}</span>`
              : sh.backup_ok === false
                ? `<span class="chip err">백업 실패</span>`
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
  `;
}

function renderStorageTextHtml(storageData) {
  return `
    디스크 여유 <strong>${Number(storageData.disk_free_gb || 0).toFixed(1)} GB</strong>
    (${Number(storageData.disk_used_pct || 0).toFixed(0)}% 사용) · 관리 캐시 <strong>${Number(storageData.managed_total_mb || 0).toFixed(1)} MB</strong>
  `;
}

function renderAiUsageCardHtml(aiUsage) {
  const aiToday = aiUsage.today || {};
  const ai7d = aiUsage.last_7d || {};
  const ai30d = aiUsage.last_30d || {};
  const aiCache = aiUsage.cache_stats || {};
  return `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
      <strong>🤖 서버 AI 토큰 · 비용 집계 (전체 스토어)</strong>
      <span class="chip sky" style="white-space:nowrap;flex-shrink:0;">캐시 ${Number(aiCache.vision_cache_entries || 0) + Number(aiCache.response_cache_entries || 0)}건</span>
    </div>
    <div style="font-size:12px;color:rgb(var(--theme-fg));">
      오늘 <strong>${Number(aiToday.calls || 0)}회</strong> · ${Number(aiToday.total_tokens || 0).toLocaleString()} tok · <strong>${formatKrw(aiToday.cost_krw || 0)}</strong>
      (캐시 절약 ${Number(aiToday.cache_hit_pct || 0).toFixed(0)}%)
    </div>
    <div style="font-size:11px;color:rgb(var(--theme-muted));">
      최근 7일: ${Number(ai7d.calls || 0)}회 · ${formatKrw(ai7d.cost_krw || 0)} &nbsp;|&nbsp;
      최근 30일: ${Number(ai30d.calls || 0)}회 · ${formatKrw(ai30d.cost_krw || 0)}
    </div>
  `;
}

export async function renderSystemView(signal) {
  const host = document.getElementById("view-system");
  if (!host) return;
  const reqOpts = signal ? { signal } : {};
  const origin = window.location.origin;

  // 1. Render full layout shell + skeletons IMMEDIATELY (0ms blank-screen wait)
  host.innerHTML = `
    <div class="grid-split">
      <div class="card" id="sysTokensCard">
        <div class="card-title"><span>🔐 관리자 마스터 토큰 &amp; 매장 픽업 토큰 (QR 포함)</span></div>
        <div style="display:grid;gap:8px;">
          ${renderSkeletonTile("토큰 목록", "토큰 정보 불러오는 중...")}
        </div>
      </div>

      <div class="card" style="display:flex;flex-direction:column;gap:12px;">
        <div class="card" style="display:flex;flex-direction:column;gap:10px;" id="sysCustomPushCard">
          <div class="card-title" style="margin-bottom:0;"><span>🔔 휴대폰 · 테스트 알림 발송</span></div>
          <form id="customPushForm" style="display:grid;gap:8px;">
            <select id="customPushTarget" class="select">
              <option value="admin_self">관리자 폰 (내 기기 테스트)</option>
              <option value="all_pickup">전체 매장 픽업 기기</option>
            </select>
            <input id="customPushTitle" class="input" placeholder="알림 제목 (예: 매장 안내)" value="매장 안내" />
            <input id="customPushBody" class="input" placeholder="픽업 기기에 보낼 메시지를 입력하세요 (예: 냉장고 뒤 택배 먼저)" />
            <button type="submit" class="btn btn-primary" id="customPushSubmitBtn">📲 지금 알림 발송</button>
          </form>
        </div>

        <div class="card" id="sysDiagCard" style="display:flex;flex-direction:column;gap:12px;">
          <div class="card-title" style="margin-bottom:0;">
            <span>🩺 24시간 허브 헬스 대시보드</span>
            <span class="chip sky">갱신중...</span>
          </div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">
            ${renderSkeletonTile("CPU / RAM", "계측 중...")}
            ${renderSkeletonTile("가동 시간", "불러오는 중...")}
            ${renderSkeletonTile("디스크 / 백업", "확인 중...")}
          </div>
        </div>

        <div class="card" style="display:flex;flex-direction:column;gap:12px;">
          <div class="card-title" style="margin-bottom:0;">
            <span>🖥️ v3 서버 제어 &amp; 로그</span>
            <span class="chip sky">Server-First v3</span>
          </div>
          <div style="font-size:12px;color:rgb(var(--theme-muted));">
            가동 스토어: ${escapeHtml(state.stores.map(storeLabel).join(", "))} · 현재 선택: <strong>${escapeHtml(storeLabel(state.activeStore))}</strong>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:8px;">
            <button type="button" class="btn" id="hubBackupBtn">💾 지금 DB 백업</button>
            <button type="button" class="btn" id="hubLogsBtn">📜 서버 로그 보기</button>
            <button type="button" class="btn" id="hubSessionWatchdogBtn">🔍 세션 점검</button>
            <button type="button" class="btn" id="hubChromeCleanupBtn">🧹 Chrome 정리</button>
            <button type="button" class="btn btn-primary" id="hubUpdateBtn">⬆ 업데이트 (v3)</button>
            <button type="button" class="btn" id="hubRestartBtn">🔄 v3 프로세스 재시작</button>
            <button type="button" class="btn btn-danger" id="hubRebootPcBtn">🔌 서버 PC 재부팅</button>
            <button type="button" class="btn" id="hubConfigRebootBtn">⏰ 03:00 재부팅+자동로그인</button>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
            <button type="button" class="btn" id="hubStorageCleanupBtn">🧹 디스크·캐시 정리</button>
            <span id="sysStorageStatusText" style="font-size:11px;color:rgb(var(--theme-muted));">
              ⏳ 디스크·미디어 용량 갱신중...
            </span>
          </div>
          <div class="kpi-tile" id="sysAiUsageTile" style="display:flex;flex-direction:column;gap:6px;">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <strong>🤖 서버 AI 토큰 · 비용 집계 (전체 스토어)</strong>
              <span class="chip sky">갱신중...</span>
            </div>
            <div style="font-size:11px;color:rgb(var(--theme-muted));">집계 데이터를 불러오는 중입니다...</div>
          </div>
          <pre id="hubLogsPre" class="log-pre" style="display:none;">로그 불러오는 중...</pre>
        </div>
      </div>
    </div>
  `;

  // Bind server control buttons immediately so user never waits for slow metrics
  bindSystemActionHandlers({ renderSystemView });

  // 2. Progressive hydration in fastest -> slowest order (never blocking each other)
  const loadTokens = () =>
    client
      .apiFetchCached("/api/hub/tokens", reqOpts)
      .then((tokData) => {
        if (signal?.aborted) return;
        const tokCard = document.getElementById("sysTokensCard");
        if (tokCard) {
          tokCard.innerHTML = renderTokensSectionHtml(tokData, origin);
          bindTokenHandlers({ host: tokCard, tokens: tokData.tokens || [], origin, renderSystemView });
        }
        const targetSel = document.getElementById("customPushTarget");
        if (targetSel && Array.isArray(tokData.tokens)) {
          const prevVal = targetSel.value;
          const extra = tokData.tokens
            .map((t) => `<option value="${escapeHtml(t.token_id)}">${escapeHtml(t.label)} (${t.store_scope === "all" ? "전체" : storeLabel(t.store_scope)})</option>`)
            .join("");
          targetSel.innerHTML = `
            <option value="admin_self">관리자 폰 (내 기기 테스트)</option>
            <option value="all_pickup">전체 매장 픽업 기기</option>
            ${extra}
          `;
          if (prevVal && Array.from(targetSel.options).some((o) => o.value === prevVal)) {
            targetSel.value = prevVal;
          }
        }
      })
      .catch((err) => {
        if (signal?.aborted) return;
        const tokCard = document.getElementById("sysTokensCard");
        if (tokCard) {
          tokCard.innerHTML = `
            <div class="card-title"><span>🔐 관리자 마스터 토큰 &amp; 매장 픽업 토큰 (QR 포함)</span></div>
            <div style="font-size:12px;color:#fb7185;margin-bottom:8px;">토큰 목록을 불러오지 못했습니다: ${escapeHtml(err?.message || "오류")}</div>
            <button type="button" class="btn btn-sm" id="sysRetryTokensBtn">🔄 다시 불러오기</button>
          `;
          document.getElementById("sysRetryTokensBtn")?.addEventListener("click", () => void loadTokens());
        }
      });
  void loadTokens();

  const loadDiag = async (attempt = 0) => {
    try {
      const diag = await client.apiFetchCached("/api/hub/diagnostics", {
        ...reqOpts,
        force: attempt > 0,
        ttlMs: 3000,
        swr: false,
      });
      if (signal?.aborted) return;
      if (diag?.status === "warming" && !diag?.system_metrics && attempt < 4) {
        setTimeout(() => {
          if (!signal?.aborted) void loadDiag(attempt + 1);
        }, 350);
        return;
      }
      const diagCard = document.getElementById("sysDiagCard");
      if (diagCard) diagCard.innerHTML = renderDiagnosticsSectionHtml(diag);
    } catch (err) {
      if (signal?.aborted) return;
      const diagCard = document.getElementById("sysDiagCard");
      if (diagCard) {
        diagCard.innerHTML = `
          <div class="card-title" style="margin-bottom:0;">
            <span>🩺 24시간 허브 헬스 대시보드</span>
            <span class="chip err">연결 지연</span>
          </div>
          <div style="font-size:12px;color:#fb7185;">진단 정보를 불러오지 못했습니다: ${escapeHtml(err?.message || "오류")}</div>
          <div><button type="button" class="btn btn-sm" id="sysRetryDiagBtn">🔄 다시 조회</button></div>
        `;
        document.getElementById("sysRetryDiagBtn")?.addEventListener("click", () => void loadDiag(1));
      }
    }
  };
  void loadDiag(0);

  client
    .apiFetchCached("/api/hub/ai-usage/summary", { ...reqOpts, ttlMs: 15000 })
    .then((aiUsage) => {
      if (signal?.aborted) return;
      const aiTile = document.getElementById("sysAiUsageTile");
      if (aiTile) aiTile.innerHTML = renderAiUsageCardHtml(aiUsage || {});
    })
    .catch(() => {
      const aiTile = document.getElementById("sysAiUsageTile");
      if (aiTile) {
        aiTile.innerHTML = `<div style="font-size:11px;color:rgb(var(--theme-muted));">AI 집계 정보를 불러오지 못했습니다.</div>`;
      }
    });

  client
    .apiFetchCached("/api/hub/storage/status", { ...reqOpts, ttlMs: 15000 })
    .then((storageData) => {
      if (signal?.aborted) return;
      const stEl = document.getElementById("sysStorageStatusText");
      if (stEl) stEl.innerHTML = renderStorageTextHtml(storageData || {});
    })
    .catch(() => {
      const stEl = document.getElementById("sysStorageStatusText");
      if (stEl) stEl.textContent = "디스크 상태 확인 실패";
    });
}
