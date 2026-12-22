/**
 * Admin Command Center v3 — Lightweight AI Business Coach & Health Audit View.
 * Reads pre-computed reports synced by Main PC (0ms Skeleton Hydration, Zero Server CPU load).
 */
import { escapeHtml } from "/shared/api.js?v=341";
import { client, state, storeLabel } from "../core/context.js?v=341";
import { mountExecutivePanel } from "./executive_panel.js?v=341";

function renderSkeleton() {
  return `
    <div id="executivePanelHost"></div>
    <div class="card">
      <div class="card-title"><span>🧠 AI 경영 코치 · 실상품 종합검진</span><span class="chip sky">동기화 중</span></div>
      <div class="kpi-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">
        <div class="kpi-tile" style="opacity:0.75;"><div>평균 건강 점수</div><div style="margin-top:4px;">⏳ 불러오는 중...</div></div>
        <div class="kpi-tile" style="opacity:0.75;"><div>치명 불량 상품</div><div style="margin-top:4px;">⏳ 불러오는 중...</div></div>
        <div class="kpi-tile" style="opacity:0.75;"><div>밴드 0댓글률</div><div style="margin-top:4px;">⏳ 불러오는 중...</div></div>
      </div>
    </div>
  `;
}

export async function renderAiCoachView(signal) {
  const host = document.getElementById("view-ai-coach");
  if (!host) return;
  const sid = state.activeStore || "ninety_nine";
  host.innerHTML = renderSkeleton();
  void mountExecutivePanel(host.querySelector("#executivePanelHost"), sid, signal);

  const data = await client.apiFetch(
    `/api/v3/ai-director/stores/${encodeURIComponent(sid)}/latest-report`,
    { signal },
  );
  if (signal?.aborted) return;

  if (!data?.has_report) {
    host.innerHTML = `
      <div id="executivePanelHost"></div>
      <div class="card">
        <div class="card-title"><span>🧠 AI 경영 코치 (${escapeHtml(storeLabel(sid))})</span><span class="chip warn">미동기화</span></div>
        <div style="font-size:13px;color:rgb(var(--theme-muted));line-height:1.6;">
          아직 메인 PC(os-main)에서 동기화된 종합검진/경영 진단 리포트가 없습니다.<br/>
          메인 PC의 <strong>🧠 AI 경영 코치</strong> 또는 <strong>🩺 실상품 종합검진</strong> 탭에서 분석을 실행하면 이곳에 즉시 반영됩니다.
        </div>
      </div>
    `;
    void mountExecutivePanel(host.querySelector("#executivePanelHost"), sid, signal);
    return;
  }

  const health = data.health_summary || {};
  const gap = data.gap_report || {};
  const ownBand = gap.own_band || {};
  const tasks = data.band_diagnosis?.top_5_tasks || [];
  const syncedAt = data.synced_at || "-";

  host.innerHTML = `
    <div id="executivePanelHost"></div>
    <div class="card">
      <div class="card-title">
        <span>🧠 AI 경영 코치 · 종합검진 (${escapeHtml(storeLabel(sid))})</span>
        <span class="chip ok">동기화: ${escapeHtml(syncedAt)}</span>
      </div>
      <div class="kpi-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin-bottom:12px;">
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">번장 평균 건강 점수</div>
          <div style="font-weight:800;font-size:18px;">${escapeHtml(String(health.avg_health_score ?? "-"))}점</div>
        </div>
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">치명 불량 ('상의' 등)</div>
          <div style="font-weight:800;font-size:18px;color:#fb7185;">${escapeHtml(String(health.critical_count ?? 0))}건</div>
        </div>
        <div class="kpi-tile">
          <div style="font-size:11px;color:rgb(var(--theme-muted));">자사 밴드 0댓글률</div>
          <div style="font-weight:800;font-size:18px;color:#fbbf24;">${escapeHtml(String(ownBand.zero_comment_ratio_pct ?? "-"))}%</div>
        </div>
      </div>
      <div style="font-weight:700;margin-bottom:8px;">🔥 네이버밴드 판매 부진 긴급 처방전 Top 5</div>
      <div style="display:flex;flex-direction:column;gap:8px;">
        ${
          tasks
            .map(
              (t) => `
          <div class="kpi-tile">
            <div style="display:flex;justify-content:space-between;gap:8px;">
              <strong>#${escapeHtml(String(t.rank || ""))} ${escapeHtml(t.title || "")}</strong>
              <span class="chip sky">${escapeHtml(t.expected_impact || "")} / ${escapeHtml(t.difficulty || "")}</span>
            </div>
            <div style="font-size:12px;color:rgb(var(--theme-muted));margin-top:4px;">근거: ${escapeHtml(t.evidence || "")}</div>
            <div style="font-size:12px;margin-top:4px;">👉 ${escapeHtml(t.action || "")}</div>
          </div>`,
            )
            .join("") || `<div style="font-size:12px;color:rgb(var(--theme-muted));">진단 과제 없음</div>`
        }
      </div>
    </div>
  `;
  void mountExecutivePanel(host.querySelector("#executivePanelHost"), sid, signal);
}
