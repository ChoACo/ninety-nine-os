/**
 * Admin Command Center v3 — Rotation scheduled publisher tab (Main PC OS parity).
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js";
import { showToast } from "/shared/hud.js";
import { client, hud, lightbox, sheet, state, storeLabel, toastHost } from "../core/context.js?v=304";
import { renderJobCardHtml, updateLiveRotJob, updateMobileNavIndicators } from "../core/live_ops.js?v=304";

let rotSortBy = "ai";
let rotIncludeUnlistedBunjang = true;

export function buildRotationTimelineText(count, dateStr, timeStr, intervalMin, accountMode, customPrice) {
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
  const priceText = customPrice > 0 ? ` · 일괄 시작가 ${formatKrw(customPrice)}` : " · 추천가 기준";
  return `🗓 ${String(dateStr || "").slice(5)} ${fmt(startTotal)} ~ ${fmt(endTotal)} · ${count}건 (${iv}분 간격) · ${acctText}${priceText}`;
}

export function openRotationDetailSheet(c) {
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
        ${(c.reason || c.ai_reason) ? `<div style="grid-column:1/-1;"><span style="color:rgb(var(--theme-muted));">선정 근거</span><div style="font-weight:600;margin-top:2px;">${escapeHtml(c.reason || c.ai_reason)}</div></div>` : ""}
      </div>
    </div>`,
    footerHtml: `<button type="button" id="rotSheetSelectBtn" class="btn ${selected ? "" : "btn-primary"}" style="flex:1;height:42px;">${selected ? "선택 해제" : "✓ 로테이션 대상에 담기"}</button>`,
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

export async function renderRotationView(signal) {
  const host = document.getElementById("view-rotation");
  const sid = encodeURIComponent(state.activeStore);
  const data = await client.apiFetchCached(
    `/api/stores/${sid}/rotation/candidates?limit=80&sort_by=${encodeURIComponent(rotSortBy)}&search=${encodeURIComponent(state.rotQuery)}`,
    signal ? { signal } : {},
  );
  if (data.publish_job) state.rotPublishJob = data.publish_job;
  updateMobileNavIndicators({
    rotPublishRunning: String(state.rotPublishJob?.status || "").toUpperCase() === "RUNNING",
  });
  const rawItems = data.items || [];
  const items = rawItems.filter((c) => {
    if (!rotIncludeUnlistedBunjang && !c.bunjang_pid && !c.bj_pid && !c.bunjang_active) return false;
    const price = Number(c.current_price_krw || 0);
    if (state.rotPriceBand === "under15") return price > 0 && price <= 15000;
    if (state.rotPriceBand === "15to30") return price > 15000 && price <= 30000;
    if (state.rotPriceBand === "over30") return price > 30000;
    return true;
  });
  const todayKst = new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10);
  const selectedSum = items
    .filter((c) => state.rotSelected.has(c.sku_id))
    .reduce((acc, c) => acc + Number(c.suggested_band_price_krw || 0), 0);

  host.innerHTML = `
    <div id="rotJobHost">${renderJobCardHtml(state.rotPublishJob, "🚀 밴드 예약 발행 작업")}</div>
    ${data.damine_lockout ? `<div class="damine-closing-card lockout"><strong>🔒 다미네 21:00/21:30 마감 보호 모드 중 — 예약 발행 일시 차단</strong></div>` : ""}

    <div class="grid-kpi" style="margin-bottom:12px;">
      <div class="kpi-tile"><div class="kpi-label">밴드 대상 풀</div><div class="kpi-val">${rawItems.length}건</div><div class="kpi-meta">회전 가능 원장 재고</div></div>
      <div class="kpi-tile"><div class="kpi-label">이번 회차 예약 예정</div><div class="kpi-val" style="color:var(--accent-blue);">${state.rotSelected.size}건</div><div class="kpi-meta">1회차 최대 60건 (계정당 30)</div></div>
      <div class="kpi-tile"><div class="kpi-label">이번 회차 시작가 합계</div><div class="kpi-val" style="color:var(--accent-emerald);">${formatKrw(selectedSum)}</div><div class="kpi-meta">추천 시작가 기준</div></div>
    </div>

    <div class="card" style="display:flex;flex-direction:column;gap:8px;margin-bottom:12px;">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <input id="rotSearchInput" class="input" style="flex:1;min-width:150px;" placeholder="로테이션 후보 검색..." value="${escapeHtml(state.rotQuery)}" />
        <select id="rotSortSelect" class="select" style="width:auto;">
          <option value="ai" ${rotSortBy === "ai" ? "selected" : ""}>AI 추천순</option>
          <option value="oldest" ${rotSortBy === "oldest" ? "selected" : ""}>체류일 오래된순</option>
          <option value="price_asc" ${rotSortBy === "price_asc" ? "selected" : ""}>가격 낮은순</option>
        </select>
        <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;">
          <input type="checkbox" id="rotUnlistedChk" ${rotIncludeUnlistedBunjang ? "checked" : ""} />
          <span>번장 미등록 포함</span>
        </label>
        <button type="button" class="btn" id="rotSelectAllBtn">현재 목록 전체 선택 (${Math.min(60, items.length)})</button>
        <button type="button" class="btn" id="rotClearSelBtn">선택 해제 (${state.rotSelected.size})</button>
      </div>
      <div class="filter-chips-row">
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "all" ? "active" : ""}" data-pband="all">전체 (${rawItems.length})</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "under15" ? "active" : ""}" data-pband="under15">~1.5만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "15to30" ? "active" : ""}" data-pband="15to30">1.5~3만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "over30" ? "active" : ""}" data-pband="over30">3만원+</button>
      </div>
    </div>

    <div class="card" style="padding:0;overflow-x:auto;margin-bottom:76px;">
      <table style="width:100%;border-collapse:collapse;font-size:12px;">
        <thead>
          <tr style="border-bottom:1px solid rgb(var(--theme-line));text-align:left;color:rgb(var(--theme-muted));font-size:11px;">
            <th style="padding:10px 8px;">선택</th>
            <th style="padding:10px 8px;">사진</th>
            <th style="padding:10px 8px;">SKU / 상품</th>
            <th style="padding:10px 8px;">브랜드</th>
            <th style="padding:10px 8px;">사이즈</th>
            <th style="padding:10px 8px;">번개 현재가</th>
            <th style="padding:10px 8px;">밴드 시작가</th>
            <th style="padding:10px 8px;">선정 근거</th>
            <th style="padding:10px 8px;">로테이션 상태</th>
            <th style="padding:10px 8px;">상세</th>
          </tr>
        </thead>
        <tbody>
          ${
            items
              .map((c, idx) => {
                const checked = state.rotSelected.has(c.sku_id);
                const thumb = photoThumbUrl(c, client);
                const exp = Number(c.exposure_count || 0);
                const rotState = exp > 0 ? `노출 ${exp}회` : "신규 대기";
                const reasonText = c.reason || c.ai_reason || "-";
                return `<tr style="border-bottom:1px solid rgb(var(--theme-line));">
                  <td style="padding:8px;"><input type="checkbox" class="rot-chk" data-sku="${escapeHtml(c.sku_id)}" ${checked ? "checked" : ""} style="width:17px;height:17px;accent-color:var(--accent-emerald);" /></td>
                  <td style="padding:8px;">
                    <button type="button" class="rot-photo-btn" data-idx="${idx}" style="border:none;padding:0;background:none;cursor:pointer;">
                      ${thumb ? `<img src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" loading="lazy" style="width:44px;height:44px;object-fit:cover;border-radius:8px;" />` : `<div style="width:44px;height:44px;border-radius:8px;background:rgb(var(--theme-surface));display:grid;place-items:center;">🏷️</div>`}
                    </button>
                  </td>
                  <td style="padding:8px;cursor:pointer;" data-sku-label="${escapeHtml(c.sku_id)}">
                    <div style="font-weight:700;">${escapeHtml(c.title || c.sku_code || "")}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml(c.sku_code || c.sku_id)}</div>
                  </td>
                  <td style="padding:8px;">${escapeHtml(c.brand || "-")}</td>
                  <td style="padding:8px;">${escapeHtml(c.size || "-")}</td>
                  <td style="padding:8px;font-family:var(--font-mono);">${formatKrw(c.current_price_krw)}</td>
                  <td style="padding:8px;font-family:var(--font-mono);font-weight:800;color:var(--accent-emerald);">${formatKrw(c.suggested_band_price_krw)}</td>
                  <td style="padding:8px;font-size:11px;color:rgb(var(--theme-muted));max-width:180px;">${escapeHtml(reasonText)}</td>
                  <td style="padding:8px;white-space:nowrap;"><span class="chip ${exp > 0 ? "sky" : "ok"}">${escapeHtml(rotState)}</span></td>
                  <td style="padding:8px;"><button type="button" class="btn btn-sm rot-detail-btn" data-idx="${idx}">상세</button></td>
                </tr>`;
              })
              .join("") || `<tr><td colspan="10" style="padding:24px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 로테이션 후보가 없습니다.</td></tr>`
          }
        </tbody>
      </table>
    </div>

    <div class="float-bar">
      <div id="rotTimelinePreview" class="rot-preview-strip" style="display:${state.rotSelected.size > 0 ? "flex" : "none"};"></div>
      <strong id="rotSelCount" style="font-size:12px;">선택 ${state.rotSelected.size}건</strong>
      <input id="rotDate" type="date" class="input" style="width:auto;" value="${todayKst}" />
      <input id="rotTime" type="time" class="input" style="width:auto;" value="10:00" />
      <input id="rotInterval" type="number" class="input" style="width:66px;" value="10" min="10" max="120" title="간격(분)" />
      <input id="rotStartPrice" type="number" class="input" style="width:104px;" placeholder="시작가(선택)" min="1000" step="1000" title="비워두면 추천가 적용" />
      <select id="rotAccount" class="select" style="width:auto;">
        <option value="both">교차 (계정 1+2)</option>
        <option value="default">계정 1</option>
        <option value="slot2">계정 2</option>
      </select>
      <button type="button" id="rotPublishBtn" class="btn btn-primary" ${state.rotSelected.size === 0 ? "disabled" : ""}>🚀 이번 회차 밴드 예약 (최대 60건)</button>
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
  document.getElementById("rotSortSelect")?.addEventListener("change", (e) => {
    rotSortBy = e.target.value || "ai";
    void renderRotationView();
  });
  document.getElementById("rotUnlistedChk")?.addEventListener("change", (e) => {
    rotIncludeUnlistedBunjang = Boolean(e.target.checked);
    void renderRotationView();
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
    const skuIds = Array.from(state.rotSelected).slice(0, 60);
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
      hud.setJob(`로테이션 예약 시작 (${skuIds.length}건)...`);
      showToast(toastHost, `${skuIds.length}건 밴드 예약 발행을 시작했습니다.`, { kind: "success" });
      state.rotSelected.clear();
      void renderRotationView();
    } catch (err) {
      showToast(toastHost, `예약 발행 오류: ${err?.message || err}`, { kind: "error", durationMs: 4500 });
      if (btn) btn.disabled = false;
    }
  });
}
