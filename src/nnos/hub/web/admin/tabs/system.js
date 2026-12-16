/**
 * Admin Command Center v3 — Tokens, Diagnostics, & Server PC Control tab (view).
 */
import { escapeHtml, formatKrw } from "/shared/api.js";
import { client, state, storeLabel } from "../core/context.js?v=304";
import { bindSystemHandlers } from "./system_ops.js?v=304";

export async function renderSystemView(signal) {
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


  bindSystemHandlers({ host, tokens, origin, renderSystemView });
}
