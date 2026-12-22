/**
 * Executive CFO P&L, 4-Sheet Tax Export, Executive Briefing, and Bunjang UP Credits panel.
 */
import { escapeHtml, formatKrw } from "/shared/api.js?v=341";
import { client } from "../core/context.js?v=341";

export async function mountExecutivePanel(container, storeId, signal) {
  if (!container) return;
  const [pnlRes, upRes, briefRes] = await Promise.all([
    client.apiFetch(`/api/v3/executive/cfo/pnl?store_id=${encodeURIComponent(storeId)}`, { signal }).catch(() => null),
    client.apiFetch("/api/v3/bunjang/up-credits", { signal }).catch(() => null),
    client.apiFetch(`/api/v3/executive/briefing/morning?store_id=${encodeURIComponent(storeId)}`, { signal }).catch(() => null),
  ]);
  if (signal?.aborted) return;

  const pnl = pnlRes?.pnl || {};
  const credits = upRes?.credits || {};
  const brief = briefRes?.briefing || {};
  const alerts = Array.isArray(brief.risk_alerts) ? brief.risk_alerts : [];

  container.innerHTML = `
    <div class="card" style="margin-bottom:12px;">
      <div class="card-title">
        <span>💼 AI CFO 손익 · 세무사 엑셀 · 번개장터 UP 관리</span>
        <span class="chip ${pnl.cashflow_acceleration_triggered ? "warn" : "ok"}">
          ${pnl.cashflow_acceleration_triggered ? "현금흐름 가속 경보" : "정상 운영"}
        </span>
      </div>
      <div class="kpi-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin-bottom:10px;">
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">당월 총매출</div>
          <div style="font-weight:800;font-size:16px;">${escapeHtml(formatKrw(pnl.gross_revenue_krw || 0))}</div>
        </div>
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">공헌이익 (1kg=5천원 기준)</div>
          <div style="font-weight:800;font-size:16px;color:#34d399;">${escapeHtml(formatKrw(pnl.contribution_margin_krw || 0))}</div>
        </div>
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">30일+ 체류 재고</div>
          <div style="font-weight:800;font-size:16px;">${escapeHtml(String(pnl.stale_30d_ratio_pct ?? 0))}%</div>
        </div>
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">번장 무료 UP (일 5개)</div>
          <div style="font-weight:800;font-size:16px;">${escapeHtml(String(credits.free_remaining_today ?? 5))} / ${escapeHtml(String(credits.free_daily_limit ?? 5))}</div>
        </div>
      </div>

      <div class="kpi-tile" style="margin-bottom:10px;display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <label for="paidUpCreditsInput" style="font-size:12px;font-weight:700;">⚡ 번개장터 유료 UP 잔여량:</label>
          <input id="paidUpCreditsInput" type="number" min="0" max="100000" value="${escapeHtml(String(credits.paid_credits_remaining ?? 0))}" style="width:90px;padding:4px 8px;border-radius:6px;border:1px solid rgba(148,163,184,0.35);background:transparent;color:inherit;" />
          <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;">
            <input id="paidUpAutoToggle" type="checkbox" ${credits.auto_use_paid_enabled ? "checked" : ""} />
            유료 UP 자동 소진 허용
          </label>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn btn-primary" id="savePaidUpBtn">UP 잔여량 저장</button>
          <button type="button" class="btn btn-emerald" id="downloadTaxXlsxBtn">📊 세무사 4시트 엑셀</button>
          <button type="button" class="btn btn-ghost" id="rollbackMarkdownBtn">↩️ 마크다운 24h 롤백</button>
        </div>
      </div>

      ${
        alerts.length > 0
          ? `<div style="font-size:12px;color:#fbbf24;line-height:1.5;">${alerts.map((a) => `⚠️ ${escapeHtml(String(a))}`).join("<br/>")}</div>`
          : ""
      }
      <div id="execPanelStatus" style="font-size:11px;color:rgb(var(--theme-muted));margin-top:4px;"></div>
    </div>
  `;

  const saveBtn = container.querySelector("#savePaidUpBtn");
  const statusEl = container.querySelector("#execPanelStatus");
  if (saveBtn) {
    saveBtn.addEventListener("click", async () => {
      const numEl = container.querySelector("#paidUpCreditsInput");
      const autoEl = container.querySelector("#paidUpAutoToggle");
      const paidVal = Math.max(0, Number.parseInt(numEl?.value || "0", 10) || 0);
      const autoEnabled = Boolean(autoEl?.checked);
      try {
        await client.apiFetch("/api/v3/bunjang/up-credits", {
          method: "PUT",
          body: JSON.stringify({
            paid_credits_remaining: paidVal,
            auto_use_paid_enabled: autoEnabled,
            auto_paid_daily_cap: autoEnabled ? 5 : 0,
          }),
        });
        if (statusEl) statusEl.textContent = `✅ 번개장터 유료 UP 잔여량 ${paidVal}개 저장 완료`;
      } catch (err) {
        if (statusEl) statusEl.textContent = `❌ 저장 실패: ${err?.message || err}`;
      }
    });
  }

  const taxBtn = container.querySelector("#downloadTaxXlsxBtn");
  if (taxBtn) {
    taxBtn.addEventListener("click", async () => {
      try {
        const tok = client.getToken ? client.getToken() : "";
        const resp = await fetch(
          `/api/v3/executive/cfo/tax-export?store_id=${encodeURIComponent(storeId)}`,
          { headers: tok ? { Authorization: `Bearer ${tok}` } : {} },
        );
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `nnos_tax_${storeId}.xlsx`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        if (statusEl) statusEl.textContent = "✅ 세무사 4시트 엑셀 다운로드 완료";
      } catch (err) {
        if (statusEl) statusEl.textContent = `❌ 엑셀 다운로드 실패: ${err?.message || err}`;
      }
    });
  }

  const rollbackBtn = container.querySelector("#rollbackMarkdownBtn");
  if (rollbackBtn) {
    rollbackBtn.addEventListener("click", async () => {
      try {
        const res = await client.apiFetch(
          `/api/stores/${encodeURIComponent(storeId)}/ai/auto-markdown/rollback`,
          { method: "POST" },
        );
        if (statusEl) {
          statusEl.textContent = res?.ok
            ? `✅ 마크다운 롤백 완료 (${res.restored_count || 0}건 복원)`
            : `ℹ️ ${res?.error || "롤백 대상 없음"}`;
        }
      } catch (err) {
        if (statusEl) statusEl.textContent = `❌ 롤백 실패: ${err?.message || err}`;
      }
    });
  }
}
