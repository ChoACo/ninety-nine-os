/**
 * Admin Command Center v3 — Rotation scheduled publisher tab (Main PC OS parity).
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js?v=208";
import { showToast } from "/shared/hud.js";
import { client, hud, lightbox, sheet, state, storeLabel, toastHost } from "../core/context.js?v=304";
import { renderJobCardHtml, updateLiveRotJob, updateMobileNavIndicators } from "../core/live_ops.js?v=306";

let rotSortBy = "tier";
let rotIncludeUnlistedBunjang = true;

export function buildRotationTimelineText(count, dateStr, timeStr, intervalMin, accountMode, customPrice) {
  if (count <= 0) return "";
  const [hh, mm] = String(timeStr || "10:00").split(":").map((n) => Number(n || 0));
  const startTotal = hh * 60 + mm;
  const iv = Math.max(0, Number(intervalMin || 0));
  const endTotal = startTotal + Math.max(0, count - 1) * iv;
  const fmt = (mins) =>
    `${String(Math.floor(mins / 60) % 24).padStart(2, "0")}:${String(mins % 60).padStart(2, "0")}`;
  const acctText =
    accountMode === "both"
      ? `계정 1↔2 교차 (${Math.ceil(count / 2)}+${Math.floor(count / 2)}건)`
      : accountMode === "slot2"
        ? "계정 2 단독"
        : "계정 1 단독";
  const priceText = customPrice > 0 ? ` · 일괄 시작가 ${formatKrw(customPrice)}` : " · 기본/AI 인하가 기준";
  const timeRange = iv > 0 ? `${fmt(startTotal)} ~ ${fmt(endTotal)} (${iv}분 간격)` : `${fmt(startTotal)} 일괄 예약 (간격 없음)`;
  return `🗓 ${String(dateStr || "").slice(5)} ${timeRange} · ${count}건 · ${acctText}${priceText}`;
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
    `/api/stores/${sid}/rotation/candidates?limit=200&sort_by=${encodeURIComponent(rotSortBy)}&search=${encodeURIComponent(state.rotQuery)}&include_unlisted=${rotIncludeUnlistedBunjang ? "true" : "false"}`,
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
  const rotRows = items.map((c, idx) => {
    const exp = Number(c.exposure_count || 0);
    const selectable = c.selectable !== false;
    const rotState = c.rotation_status_label || (exp > 0 ? `노출 ${exp}회` : "신규 대기");
    const acctBadge = c.planned_account ? ` · ${c.planned_account}` : "";
    return {
      c,
      idx,
      selectable,
      checked: selectable && state.rotSelected.has(c.sku_id),
      thumb: photoThumbUrl(c, client),
      exp,
      rotState: `${rotState}${acctBadge}`,
      reasonText: c.reason || c.ai_reason || "-",
    };
  });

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
          <option value="tier" ${rotSortBy === "tier" ? "selected" : ""}>Tier+AI 추천순</option>
          <option value="ai" ${rotSortBy === "ai" ? "selected" : ""}>AI 점수순</option>
          <option value="oldest" ${rotSortBy === "oldest" ? "selected" : ""}>체류일 오래된순</option>
          <option value="price_asc" ${rotSortBy === "price_asc" ? "selected" : ""}>가격 낮은순</option>
          <option value="price_desc" ${rotSortBy === "price_desc" ? "selected" : ""}>가격 높은순</option>
        </select>
        <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;">
          <input type="checkbox" id="rotUnlistedChk" ${rotIncludeUnlistedBunjang ? "checked" : ""} />
          <span>번장 미등록 포함</span>
        </label>
        <button type="button" class="btn btn-primary" id="rotAuto60Btn">🎯 오늘 60벌 자동 편성</button>
        <button type="button" class="btn" id="rotSelectAllBtn">현재 목록 선택 (${Math.min(60, items.filter((c) => c.selectable !== false).length)})</button>
        <button type="button" class="btn" id="rotClearSelBtn">선택 해제 (${state.rotSelected.size})</button>
      </div>
      <div class="filter-chips-row">
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "all" ? "active" : ""}" data-pband="all">전체 (${rawItems.length})</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "under15" ? "active" : ""}" data-pband="under15">~1.5만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "15to30" ? "active" : ""}" data-pband="15to30">1.5~3만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "over30" ? "active" : ""}" data-pband="over30">3만원+</button>
      </div>
    </div>

    <div class="card rot-table-wrap" style="padding:0;overflow-x:auto;margin-bottom:76px;">
      <table class="rot-table" style="width:100%;border-collapse:collapse;font-size:12px;">
        <thead>
          <tr style="border-bottom:1px solid rgb(var(--theme-line));text-align:left;color:rgb(var(--theme-muted));font-size:11px;">
            <th style="padding:10px 8px;">선택</th>
            <th style="padding:10px 8px;">사진</th>
            <th style="padding:10px 8px;">SKU / 상품</th>
            <th style="padding:10px 8px;">브랜드</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:64px;">사이즈</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:96px;">번개 현재가</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:96px;">밴드 시작가</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:88px;">로테이션 상태</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:56px;">상세</th>
          </tr>
        </thead>
        <tbody>
          ${
            rotRows
              .map(({ c, idx, selectable, checked, thumb, exp, rotState, reasonText }) => {
                return `<tr style="border-bottom:1px solid rgb(var(--theme-line));${selectable ? "" : "opacity:0.55;"}">
                  <td style="padding:8px;"><input type="checkbox" class="rot-chk" data-sku="${escapeHtml(c.sku_id)}" ${checked ? "checked" : ""} ${selectable ? "" : "disabled"} style="width:17px;height:17px;accent-color:var(--accent-emerald);" /></td>
                  <td style="padding:8px;">
                    <button type="button" class="rot-photo-btn" data-idx="${idx}" style="border:none;padding:0;background:none;cursor:pointer;">
                      ${thumb ? `<img src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" loading="lazy" style="width:44px;height:44px;object-fit:cover;border-radius:8px;" />` : `<div style="width:44px;height:44px;border-radius:8px;background:rgb(var(--theme-surface));display:grid;place-items:center;">🏷️</div>`}
                    </button>
                  </td>
                  <td class="rot-col-product" style="padding:8px;min-width:190px;cursor:pointer;" data-sku-label="${escapeHtml(c.sku_id)}">
                    <div style="font-weight:700;">${escapeHtml(c.title || c.sku_code || "")}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml(c.sku_code || c.sku_id)}</div>
                    <div class="rot-reason-row" style="margin-top:4px;">
                      <span class="chip rot-reason-chip" title="${escapeHtml(reasonText)}">${escapeHtml(reasonText)}</span>
                    </div>
                  </td>
                  <td style="padding:8px;white-space:nowrap;">${escapeHtml(c.brand || "-")}</td>
                  <td class="rot-col-size" style="padding:8px;white-space:nowrap;min-width:64px;">${escapeHtml(c.size || "-")}</td>
                  <td class="rot-col-price" style="padding:8px;font-family:var(--font-mono);white-space:nowrap;min-width:96px;">${formatKrw(c.current_price_krw)}</td>
                  <td class="rot-col-band-price" style="padding:8px;font-family:var(--font-mono);font-weight:800;color:var(--accent-emerald);white-space:nowrap;min-width:96px;">${formatKrw(c.suggested_band_price_krw)}</td>
                  <td class="rot-col-state" style="padding:8px;white-space:nowrap;min-width:88px;"><span class="chip ${exp > 0 ? "sky" : "ok"}">${escapeHtml(rotState)}</span></td>
                  <td style="padding:8px;"><button type="button" class="btn btn-sm rot-detail-btn" data-idx="${idx}" style="white-space:nowrap;min-width:56px;">상세</button></td>
                </tr>`;
              })
              .join("") || `<tr><td colspan="9" style="padding:24px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 로테이션 후보가 없습니다.</td></tr>`
          }
        </tbody>
      </table>
    </div>

    <div class="admin-item-grid rot-mobile-list">
      ${
        rotRows
          .map(({ c, idx, selectable, checked, thumb, exp, rotState, reasonText }) => {
            return `<div class="admin-item-card rot-mobile-card ${checked ? "selected" : ""}" data-sku="${escapeHtml(c.sku_id)}" style="${selectable ? "" : "opacity:0.55;"}">
              <div class="rot-card-top">
                <input type="checkbox" class="rot-chk" data-sku="${escapeHtml(c.sku_id)}" ${checked ? "checked" : ""} ${selectable ? "" : "disabled"} style="width:18px;height:18px;flex-shrink:0;accent-color:var(--accent-emerald);" />
                <button type="button" class="rot-photo-btn rot-card-thumb-btn" data-idx="${idx}">
                  ${thumb ? `<img class="rot-card-thumb" src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" loading="lazy" />` : `<div class="rot-card-thumb-empty">🏷️</div>`}
                </button>
                <div class="rot-card-title-wrap" data-sku-label="${escapeHtml(c.sku_id)}">
                  <div class="rot-card-title">${escapeHtml(c.title || c.sku_code || "")}</div>
                  <div class="rot-card-sku">${escapeHtml(c.sku_code || c.sku_id)}</div>
                </div>
                <span class="chip ${exp > 0 ? "sky" : "ok"} rot-card-state">${escapeHtml(rotState)}</span>
              </div>
              <div class="rot-card-mid">
                <span>브랜드 <strong>${escapeHtml(c.brand || "-")}</strong></span>
                <span>사이즈 <strong>${escapeHtml(c.size || "-")}</strong></span>
                <span>번개 <strong>${formatKrw(c.current_price_krw)}</strong></span>
                <span>밴드 <strong style="color:var(--accent-emerald);">${formatKrw(c.suggested_band_price_krw)}</strong></span>
              </div>
              <div class="rot-card-bottom">
                <span class="chip rot-reason-chip" title="${escapeHtml(reasonText)}">${escapeHtml(reasonText)}</span>
                <button type="button" class="btn btn-sm rot-detail-btn" data-idx="${idx}" style="white-space:nowrap;min-width:56px;">상세</button>
              </div>
            </div>`;
          })
          .join("") || `<div style="padding:24px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 로테이션 후보가 없습니다.</div>`
      }
    </div>

    <div class="float-bar rot-footer-bar">
      <div id="rotOptionsPanel" class="rot-options-panel" hidden>
        <div id="rotTimelinePreview" class="rot-preview-strip" style="display:${state.rotSelected.size > 0 ? "flex" : "none"};"></div>
        <div class="rot-options-grid">
          <label class="rot-option-field">
            <span>날짜</span>
            <input id="rotDate" type="date" class="input" value="${todayKst}" />
          </label>
          <label class="rot-option-field">
            <span>시간</span>
            <input id="rotTime" type="time" class="input" value="10:00" />
          </label>
          <label class="rot-option-field">
            <span>예약 간격</span>
            <input id="rotInterval" type="hidden" value="0" />
            <div class="input" style="display:flex;align-items:center;opacity:0.85;font-size:12px;">간격 없음 (일괄 예약)</div>
          </label>
          <label class="rot-option-field">
            <span>시작가 (선택)</span>
            <input id="rotStartPrice" type="number" class="input" placeholder="비워두면 추천가 적용" min="1000" step="1000" title="비워두면 추천가 적용" />
          </label>
          <label class="rot-option-field">
            <span>교차 계정</span>
            <select id="rotAccount" class="select">
              <option value="both">교차 (계정 1+2)</option>
              <option value="default">계정 1</option>
              <option value="slot2">계정 2</option>
            </select>
          </label>
        </div>
      </div>
      <div class="rot-footer-row">
        <strong id="rotSelCount" style="font-size:12px;white-space:nowrap;">선택 ${state.rotSelected.size}건</strong>
        <button type="button" id="rotOptionsToggleBtn" class="btn" aria-expanded="false" aria-controls="rotOptionsPanel" style="white-space:nowrap;">⚙ 예약 옵션</button>
        <button type="button" id="rotPublishBtn" class="btn btn-primary" ${state.rotSelected.size === 0 ? "disabled" : ""} title="이번 회차 밴드 예약 (최대 60건)" style="white-space:nowrap;margin-left:auto;">🚀 밴드 예약</button>
      </div>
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

  const rotOptionsToggleBtn = document.getElementById("rotOptionsToggleBtn");
  const rotOptionsPanel = document.getElementById("rotOptionsPanel");
  rotOptionsToggleBtn?.addEventListener("click", () => {
    if (!rotOptionsPanel) return;
    const willOpen = rotOptionsPanel.hidden;
    rotOptionsPanel.hidden = !willOpen;
    rotOptionsToggleBtn.setAttribute("aria-expanded", String(willOpen));
    rotOptionsToggleBtn.classList.toggle("active", willOpen);
  });

  const syncRotCheckboxes = (sku, checked) => {
    host.querySelectorAll(".rot-chk").forEach((box) => {
      if (box.dataset.sku === sku) box.checked = checked;
    });
    host.querySelectorAll(".rot-mobile-card").forEach((card) => {
      if (card.dataset.sku === sku) card.classList.toggle("selected", checked);
    });
  };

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
  document.getElementById("rotAuto60Btn")?.addEventListener("click", () => {
    state.rotSelected.clear();
    const autoBatch = items.filter((c) => c.selectable !== false && c.in_auto_batch);
    const chosen = (autoBatch.length ? autoBatch : items.filter((c) => c.selectable !== false)).slice(0, 60);
    chosen.forEach((c) => state.rotSelected.add(c.sku_id));
    host.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = !chk.disabled && state.rotSelected.has(chk.dataset.sku);
    });
    host.querySelectorAll(".rot-mobile-card").forEach((card) => {
      card.classList.toggle("selected", state.rotSelected.has(card.dataset.sku));
    });
    syncRotSelUi();
    showToast(toastHost, `오늘 ${chosen.length}벌 자동 편성 완료 (계정1·2 교차)`, { kind: "success" });
  });
  document.getElementById("rotSelectAllBtn")?.addEventListener("click", () => {
    items.filter((c) => c.selectable !== false).slice(0, 60).forEach((c) => state.rotSelected.add(c.sku_id));
    host.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = !chk.disabled && state.rotSelected.has(chk.dataset.sku);
    });
    host.querySelectorAll(".rot-mobile-card").forEach((card) => {
      card.classList.toggle("selected", state.rotSelected.has(card.dataset.sku));
    });
    syncRotSelUi();
  });
  document.getElementById("rotClearSelBtn")?.addEventListener("click", () => {
    state.rotSelected.clear();
    host.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = false;
    });
    host.querySelectorAll(".rot-mobile-card").forEach((card) => {
      card.classList.remove("selected");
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
      syncRotCheckboxes(chk.dataset.sku, chk.checked);
      syncRotSelUi();
    });
  });
  host.querySelectorAll("[data-sku-label]").forEach((lbl) => {
    lbl.addEventListener("click", () => {
      const sku = lbl.dataset.skuLabel;
      const nextChecked = !state.rotSelected.has(sku);
      if (nextChecked) state.rotSelected.add(sku);
      else state.rotSelected.delete(sku);
      syncRotCheckboxes(sku, nextChecked);
      syncRotSelUi();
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
        interval_minutes: 0,
        account_mode: document.getElementById("rotAccount").value,
      };
      if (rawPrice >= 1000) body.start_price_krw = rawPrice;
      const res = await client.apiFetch(`/api/stores/${sid}/rotation/publish/start`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      const job = res?.job || res || { status: "RUNNING", requested_count: skuIds.length, completed_count: 0 };
      updateLiveRotJob(job);
      const st = String(job.status || "").toUpperCase();
      if (st === "FAILED" || st === "SKIPPED_LOCKOUT" || (job.error && !job.queued_count)) {
        showToast(toastHost, job.message || job.error || "밴드 예약 발행이 거부되었습니다.", {
          kind: "error",
          durationMs: 4500,
        });
        if (btn) btn.disabled = false;
        return;
      }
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
