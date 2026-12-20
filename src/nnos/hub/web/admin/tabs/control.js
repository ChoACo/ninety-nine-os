/**
 * Admin Command Center v3 — Control Dashboard tab.
 */
import { escapeHtml, formatKrw } from "/shared/api.js?v=341";
import { showToast } from "/shared/hud.js";
import { client, hooks, state, storeLabel, toastHost } from "../core/context.js?v=341";
import {
  ensureLiveOpsPolling,
  refreshLiveOpsCardOnly,
  renderLiveOpsCardHtml,
  updateMobileNavIndicators,
} from "../core/live_ops.js?v=341";

export async function renderControlView(signal) {
  const host = document.getElementById("view-control");
  const sid = encodeURIComponent(state.activeStore);
  const reqOpts = signal ? { signal } : {};
  const mcPath = `/api/stores/${sid}/mission-control`;
  const livePath = `/api/stores/${sid}/live-ops`;
  const aiPropPath = `/api/stores/${sid}/ai/proposals?limit=12`;
  const aiImpactPath = `/api/stores/${sid}/ai/impact?limit=8`;
  const [mc, liveOps, aiProps, aiImpact] = await Promise.all([
    client.apiFetchCached(mcPath, reqOpts),
    client.apiFetchCached(livePath, reqOpts).catch((e) => {
      if (e?.name === "AbortError") throw e;
      return client.getCached(livePath, 60000);
    }),
    client.apiFetchCached(aiPropPath, reqOpts).catch((e) => {
      if (e?.name === "AbortError") throw e;
      return null;
    }),
    client.apiFetchCached(aiImpactPath, reqOpts).catch((e) => {
      if (e?.name === "AbortError") throw e;
      return null;
    }),
  ]);
  const bj = mc.bunjang || {};
  const bd = mc.band || {};
  const ops = mc.ops_health || {};
  const mcCw = mc.clockwork || {};
  const tel = mcCw.telemetry || {};
  const cwState = String(tel.state || (mcCw.paused ? "PAUSED" : "IDLE")).toUpperCase();
  const cwStateKo = { IDLE: "대기 중", RUNNING: "실행 중", PAUSED: "일시정지" }[cwState] || cwState;
  const paused = cwState === "PAUSED" || Boolean(tel.paused) || Boolean(mcCw.paused);
  const gears = Array.isArray(mcCw.gears) ? mcCw.gears : [];
  const recentActivity = Array.isArray(mcCw.recent_activity) ? mcCw.recent_activity : [];
  const exceptions = Array.isArray(mc.exceptions_preview) ? mc.exceptions_preview : [];
  const totalExceptions = Number(mc.exception_count ?? exceptions.length ?? 0);
  updateMobileNavIndicators({
    exceptionCount: totalExceptions,
  });

  const badge = document.getElementById("excBadgeSide");
  if (badge) {
    badge.style.display = totalExceptions > 0 ? "" : "none";
    badge.textContent = totalExceptions > 99 ? "99+" : String(totalExceptions);
  }

  host.innerHTML = `
    <div class="grid-kpi">
      <div class="kpi-tile">
        <div class="kpi-label">${escapeHtml(mc.month || "")}월 통합 매출</div>
        <div class="kpi-val" style="font-size:18px;">${formatKrw(mc.combined_month_revenue_krw)}</div>
        <div class="kpi-meta">번장 ${formatKrw(bj.sold_30d_revenue_krw || 0)} · 밴드 ${formatKrw(bd.sold_30d_revenue_krw || 0)}${(mc.karrot_channels?.revenue_krw || 0) > 0 ? ` · 당근 ${formatKrw(mc.karrot_channels.revenue_krw)}` : ""}${(mc.offline_channels?.revenue_krw || 0) > 0 ? ` · 매장 ${formatKrw(mc.offline_channels.revenue_krw)}` : ""}${(mc.other_channels?.revenue_krw || 0) > 0 ? ` · 기타 ${formatKrw(mc.other_channels.revenue_krw)}` : ""}</div>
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
        <div class="kpi-val" style="color:${totalExceptions || ops.double_sale_warning_count ? "var(--accent-rose)" : "inherit"};">${totalExceptions}</div>
        <div class="kpi-meta">숨김필요 ${ops.need_hide_count || 0} · 이중경고 ${ops.double_sale_warning_count || 0}</div>
      </div>
    </div>
    <div class="card" id="liveOpsBoardCard" data-ready="${liveOps && liveOps.status !== "warming" ? "1" : "0"}" style="margin-bottom:14px;">
      ${liveOps && liveOps.status !== "warming" ? renderLiveOpsCardHtml(liveOps) : `<div style="font-size:12px;color:rgb(var(--theme-muted));">실시간 OS · 사진 현황을 불러오는 중...</div>`}
    </div>
    <div class="grid-split">
      <div class="card">
        <div class="card-title">
          <span>예외 승인함 (${totalExceptions})</span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn" id="cwToggleBtn">${paused ? "▶ 자율 재개" : "⏸ 일시정지"}</button>
            <button type="button" class="btn btn-primary" id="cwRunBtn">⚡ 지금 1회 실행</button>
          </div>
        </div>
        <div style="font-size:12px;color:rgb(var(--theme-muted));margin-bottom:10px;">
          자율 엔진: <strong>${escapeHtml(cwStateKo)}</strong> · ${escapeHtml(tel.active_label || (tel.last_summary ? `최근: ${tel.last_summary}` : "대기 중"))}
        </div>
        ${
          exceptions.length === 0
            ? `<div style="color:rgb(var(--theme-muted));font-size:13px;">처리할 예외 항목이 없습니다.</div>`
            : `<div class="grid-cards">${exceptions
                .slice(0, 18)
                .map(
                  (it) => `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:6px;">
                    <div style="font-weight:700;font-size:13px;">${escapeHtml(it.title || it.sku_code || it.item_id)}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(it.error_reason || it.reason || it.kind || "")} ${it.price_krw ? `· ${formatKrw(it.price_krw)}` : ""}</div>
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
        <div class="card-title"><span>AI 자율 OS · 톱니바퀴 · 최근 활동</span></div>
        ${(() => {
          const aos = mcCw.autonomous_os || liveOps?.autonomous_os || {};
          const score = Number.isFinite(Number(aos.health_score)) ? Number(aos.health_score) : null;
          const drift = Number(aos.total_drift || 0);
          const reason = aos.policy_reason || "원장 가계도 정상 감시 중";
          const resSync = aos.band_reserved_synced_at ? ` · 예약대조 ${String(aos.band_reserved_synced_at).slice(5, 16)}` : "";
          const badgeColor = score === null ? "var(--theme-muted)" : score >= 95 ? "var(--accent-emerald)" : score >= 75 ? "var(--accent-amber)" : "var(--accent-rose)";
          return score !== null
            ? `<div style="font-size:12px;margin-bottom:10px;padding:8px 10px;border-radius:10px;border:1px solid rgb(var(--theme-line));background:rgba(255,255,255,0.02);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                <div><strong style="color:${badgeColor};">🧠 자율 OS 헬스 ${score}점</strong> · 드리프트 <strong>${drift}건</strong></div>
                <div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(reason)}${escapeHtml(resSync)}</div>
              </div>`
            : "";
        })()}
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
                <span style="color:rgb(var(--theme-muted));font-family:var(--font-mono);font-size:11px;white-space:nowrap;">${escapeHtml(String(act.finished_at || act.started_at || act.timestamp || act.at || "").replace("T", " ").slice(5, 19))}</span>
              </div>`,
            )
            .join("") || `<div style="color:rgb(var(--theme-muted));font-size:12px;">최근 활동 기록 없음</div>`}
        </div>
      </div>
    </div>
    <div class="card" style="margin-top:14px;">
      <div class="card-title" style="flex-wrap:wrap;gap:6px;">
        <span>💰 자금흐름 · 마진 정산 요약</span>
        <span style="font-size:11px;color:rgb(var(--theme-muted));">누적 매출 ${formatKrw(mc.inventory?.revenue_krw || 0)} · 사입원가(1kg당 5,000원 자동) ${formatKrw(mc.inventory?.cost_krw || 0)} · 순마진 ${formatKrw(mc.inventory?.net_margin_krw || 0)}</span>
      </div>
      ${
        Array.isArray(mc.daily_sales_14d) && mc.daily_sales_14d.length
          ? `<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">
              <thead><tr style="border-bottom:1px solid rgb(var(--theme-line));color:rgb(var(--theme-muted));text-align:left;">
                <th style="padding:6px;">일자</th>
                <th style="padding:6px;">번장</th>
                <th style="padding:6px;">밴드</th>
                <th style="padding:6px;">당근/매장/기타</th>
                <th style="padding:6px;text-align:right;">일 매출 합계</th>
              </tr></thead>
              <tbody>${mc.daily_sales_14d
                .slice(0, 7)
                .map((r) => {
                  const total = Number(r.bunjang_revenue_krw || 0) + Number(r.band_revenue_krw || 0) + Number(r.other_revenue_krw || 0);
                  return `<tr style="border-bottom:1px solid rgb(var(--theme-line));">
                    <td style="padding:6px;font-family:var(--font-mono);">${escapeHtml(r.sale_date || "")}</td>
                    <td style="padding:6px;">${Number(r.bunjang_count || 0)}건 · ${formatKrw(r.bunjang_revenue_krw || 0)}</td>
                    <td style="padding:6px;">${Number(r.band_count || 0)}건 · ${formatKrw(r.band_revenue_krw || 0)}</td>
                    <td style="padding:6px;">${Number(r.other_count || 0)}건 · ${formatKrw(r.other_revenue_krw || 0)}</td>
                    <td style="padding:6px;text-align:right;font-weight:700;">${formatKrw(total)}</td>
                  </tr>`;
                })
                .join("")}</tbody>
            </table></div>`
          : `<div style="font-size:12px;color:rgb(var(--theme-muted));">최근 판매 정산 내역이 없습니다.</div>`
      }
    </div>
    ${(() => {
      const propCounts = aiProps?.status_counts || {};
      const pendingCnt = Number(propCounts.PENDING ?? mc.business?.optimization_pending_count ?? 0);
      const approvedCnt = Number(propCounts.APPROVED ?? 0);
      const appliedCnt = Number(propCounts.APPLIED ?? aiImpact?.total_applied ?? 0);
      const propItems = Array.isArray(aiProps?.items) ? aiProps.items : [];
      const autoPolicy = aiProps?.auto_markdown || {};
      const autoOn = Boolean(autoPolicy.enabled);
      const diagKo = {
        PRICE_RESISTANCE: "가격저항",
        LOW_EXPOSURE: "노출부족",
        LOW_CONVERSION: "전환부족",
        SEASON_READY: "제철도래",
      };
      const impactHtml = aiImpact && Number(aiImpact.total_applied || 0) > 0
        ? `<div style="font-size:11px;color:rgb(var(--theme-muted));margin-bottom:10px;padding:8px 10px;border-radius:10px;border:1px solid rgb(var(--theme-line));background:rgba(255,255,255,0.02);display:flex;gap:12px;flex-wrap:wrap;">
            <span>📊 <strong>7일 노출 임팩트</strong> (${Number(aiImpact.total_applied)}건 적용)</span>
            <span>🎉 판매완료 <strong>${Number(aiImpact.sold_count || 0)}건</strong> (${Number(aiImpact.conversion_rate_pct || 0)}%)</span>
            <span>📈 반응상승 <strong>${Number(aiImpact.improved_count || 0)}건</strong></span>
            <span>👁 평균 조회 <strong>+${Number(aiImpact.avg_view_delta || 0)}</strong> · 찜 <strong>${Number(aiImpact.avg_like_delta || 0) >= 0 ? "+" : ""}${Number(aiImpact.avg_like_delta || 0)}</strong></span>
          </div>`
        : `<div style="font-size:11px;color:rgb(var(--theme-muted));margin-bottom:10px;">📊 적용 완료 ${appliedCnt}건 · 승인된 제안이 번장에 반영되면 7일 전후 조회·찜·판매전환율이 자동 추적됩니다.</div>`;
      return `<div class="card" style="margin-top:14px;">
        <div class="card-title">
          <span>🧠 학습 AI 최적화 · 번장 자동 인하 (대기 ${pendingCnt} · 승인 ${approvedCnt} · 적용 ${appliedCnt})</span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn ${autoOn ? "btn-emerald" : ""}" id="aiAutoMdToggleBtn" data-enabled="${autoOn ? "1" : "0"}">${autoOn ? "🟢 가드레일 자동인하 ON" : "⚪ 가드레일 자동인하 OFF"}</button>
            <button type="button" class="btn" id="aiDiagnoseBtn">🔎 재진단</button>
            <button type="button" class="btn btn-primary" id="aiBatchApprovePriceBtn" ${pendingCnt === 0 ? "disabled" : ""}>✓ 가격저항 일괄승인</button>
            <button type="button" class="btn btn-emerald" id="aiApplyApprovedBtn" ${approvedCnt === 0 ? "disabled" : ""}>🚀 승인분 번장 반영 (${approvedCnt})</button>
          </div>
        </div>
        <div style="font-size:11px;color:rgb(var(--theme-muted));margin-bottom:8px;">
          가드레일 규칙: 가격저항 전용 · 고가/역시즌 제외 · 1회 최대 -${Number(autoPolicy.max_discount_pct || 15)}% · 금일 ${Number(autoPolicy.today_approved_count || 0)}/${Number(autoPolicy.max_daily_count || 10)}건${autoPolicy.last_summary ? ` · ${escapeHtml(autoPolicy.last_summary)}` : ""}
        </div>
        ${impactHtml}
        ${
          propItems.length === 0
            ? `<div style="font-size:12px;color:rgb(var(--theme-muted));">대기 중인 AI 최적화 제안이 없습니다.</div>`
            : `<div class="grid-cards">${propItems
                .map((p) => {
                  const hasDrop = Number(p.proposed_price_krw || 0) < Number(p.current_price_krw || 0);
                  const priceLine = hasDrop
                    ? `${formatKrw(p.current_price_krw)} → <strong>${formatKrw(p.proposed_price_krw)}</strong> <span style="color:var(--accent-amber);">(-${Number(p.discount_pct || 0)}%)</span>`
                    : `${formatKrw(p.current_price_krw)}`;
                  return `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:5px;">
                    <div style="display:flex;justify-content:space-between;gap:6px;align-items:center;">
                      <strong style="font-size:12px;">${escapeHtml(p.title || p.sku_code || p.sku_id)}</strong>
                      <span class="chip" style="font-size:10px;padding:2px 6px;">${escapeHtml(diagKo[p.diagnosis_code] || p.diagnosis_code)}</span>
                    </div>
                    <div style="font-size:12px;">${priceLine}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));line-height:1.35;">${escapeHtml(p.reason_text || "")}</div>
                    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:3px;">
                      <button type="button" class="btn btn-emerald ai-prop-act-btn" data-id="${escapeHtml(p.proposal_id)}" data-act="approve">✓ 승인</button>
                      <button type="button" class="btn ai-prop-act-btn" data-id="${escapeHtml(p.proposal_id)}" data-act="rewrite">✨ AI문구</button>
                      <button type="button" class="btn btn-danger ai-prop-act-btn" data-id="${escapeHtml(p.proposal_id)}" data-act="reject">✕ 거절</button>
                    </div>
                  </div>`;
                })
                .join("")}</div>`
        }
      </div>`;
    })()}
  `;
  document.getElementById("liveOpsRefreshBtn")?.addEventListener("click", () => void refreshLiveOpsCardOnly({ force: true }));
  ensureLiveOpsPolling();
  if (liveOps?.status === "warming") {
    client.invalidateCache?.(livePath);
    if (!state.liveOpsWarmTimer) {
      state.liveOpsWarmTimer = window.setTimeout(() => {
        state.liveOpsWarmTimer = null;
        void refreshLiveOpsCardOnly({ force: true });
      }, 1200);
    }
  }
  document.getElementById("cwToggleBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await client.apiFetch(`/api/stores/${sid}/clockwork/${paused ? "resume" : "pause"}`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      client.invalidateCache?.(mcPath);
      client.invalidateCache?.(livePath);
      showToast(toastHost, paused ? "자율 엔진을 재개했습니다." : "자율 엔진을 일시정지했습니다.");
      await hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `자율 엔진 전환 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("cwRunBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await client.apiFetch(`/api/stores/${sid}/clockwork/run`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      client.invalidateCache?.(mcPath);
      client.invalidateCache?.(livePath);
      showToast(toastHost, "자율 1회 실행을 요청했습니다.");
      await hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `자율 실행 요청 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
  host.querySelectorAll(".gear-run-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${sid}/clockwork/run`, {
          method: "POST",
          body: JSON.stringify({ gear_id: btn.dataset.gear }),
        });
        client.invalidateCache?.(mcPath);
        client.invalidateCache?.(livePath);
        showToast(toastHost, `${btn.textContent.replace("▶ ", "")} 실행 요청 완료`);
        await hooks.refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `기어 실행 실패: ${err?.message || err}`, "error");
      } finally {
        btn.disabled = false;
      }
    });
  });
  host.querySelectorAll(".exc-act-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const card = btn.closest(".kpi-tile");
      const cardBtns = card ? Array.from(card.querySelectorAll(".exc-act-btn")) : [btn];
      cardBtns.forEach((b) => {
        b.disabled = true;
      });
      try {
        const payload = { item_id: btn.dataset.id, action: btn.dataset.act };
        if (btn.dataset.price) payload.price_krw = Number(btn.dataset.price);
        const res = await client.apiFetch(`/api/stores/${sid}/exceptions/action`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        client.invalidateCache?.(`/api/stores/${sid}/mission-control`);
        client.invalidateCache?.(`/api/stores/${sid}/exceptions`);
        showToast(toastHost, res?.detail || `예외 항목(${btn.dataset.act})을 처리했습니다.`);
        await hooks.refreshActiveTab();
      } catch (err) {
        showToast(toastHost, `예외 처리 실패: ${err?.message || err}`, "error");
        cardBtns.forEach((b) => {
          b.disabled = false;
        });
      }
    });
  });

  const invalidateAiCaches = () => {
    client.invalidateCache?.(mcPath);
    client.invalidateCache?.(aiPropPath);
    client.invalidateCache?.(aiImpactPath);
  };
  document.getElementById("aiAutoMdToggleBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const nextEnabled = btn.dataset.enabled !== "1";
    btn.disabled = true;
    try {
      await client.apiFetch(`/api/stores/${sid}/ai/auto-markdown`, {
        method: "PUT",
        body: JSON.stringify({ enabled: nextEnabled }),
      });
      invalidateAiCaches();
      showToast(
        toastHost,
        nextEnabled
          ? "가드레일 번장 자동 인하를 활성화했습니다."
          : "가드레일 번장 자동 인하를 중지했습니다.",
      );
      await hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `자동 인하 설정 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("aiDiagnoseBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/ai/proposals/diagnose`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      invalidateAiCaches();
      showToast(toastHost, `AI 재진단 완료 (신규/갱신 ${Number(res?.created_count || 0)}건)`);
      await hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `AI 재진단 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("aiBatchApprovePriceBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/ai/proposals/approve-batch`, {
        method: "POST",
        body: JSON.stringify({ diagnosis_code: "PRICE_RESISTANCE", limit: 20 }),
      });
      invalidateAiCaches();
      showToast(
        toastHost,
        `가격저항 ${Number(res?.approved_count || 0)}건 일괄 승인 완료 (번장 자동 반영 대기)`,
      );
      await hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `일괄 승인 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
  document.getElementById("aiApplyApprovedBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/ai/proposals/apply`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      invalidateAiCaches();
      showToast(
        toastHost,
        `번장 반영 완료 (성공 ${Number(res?.applied_count || 0)}건 / 실패 ${Number(res?.failed_count || 0)}건)`,
      );
      await hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `번장 반영 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
  host.querySelectorAll(".ai-prop-act-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const pid = encodeURIComponent(btn.dataset.id || "");
      const act = btn.dataset.act;
      const card = btn.closest(".kpi-tile");
      const cardBtns = card ? Array.from(card.querySelectorAll(".ai-prop-act-btn")) : [btn];
      cardBtns.forEach((b) => {
        b.disabled = true;
      });
      try {
        if (act === "approve") {
          await client.apiFetch(`/api/stores/${sid}/ai/proposals/${pid}/approve`, {
            method: "POST",
            body: JSON.stringify({ apply_immediately: false }),
          });
          showToast(toastHost, "최적화 제안을 승인했습니다 (번장 자동 푸시 대기).");
        } else if (act === "rewrite") {
          const res = await client.apiFetch(`/api/stores/${sid}/ai/proposals/${pid}/rewrite`, {
            method: "POST",
            body: JSON.stringify({}),
          });
          showToast(toastHost, res?.summary || "AI 문구 리라이팅을 반영했습니다.");
        } else if (act === "reject") {
          await client.apiFetch(`/api/stores/${sid}/ai/proposals/${pid}/reject`, {
            method: "POST",
            body: JSON.stringify({ reason: "어드민 거절" }),
          });
          showToast(toastHost, "최적화 제안을 거절했습니다 (14일 재제안 보류).");
        }
        invalidateAiCaches();
        await hooks.refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `제안 처리 실패: ${err?.message || err}`, "error");
        cardBtns.forEach((b) => {
          b.disabled = false;
        });
      }
    });
  });
}
