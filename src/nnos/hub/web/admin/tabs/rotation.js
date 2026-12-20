/**
 * Admin Command Center v3 — Rotation scheduled publisher tab (High-End AI + Custom Start Price).
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js?v=341";
import { showToast } from "/shared/hud.js";
import { client, hud, lightbox, sheet, state, storeLabel, toastHost } from "../core/context.js?v=341";
import { renderJobCardHtml, updateLiveRotJob, updateMobileNavIndicators } from "../core/live_ops.js?v=341";

let rotSortBy = "tier";
let rotIncludeUnlistedBunjang = true;
let rotRenderedStore = "";

function getRotationPhotoUrls(c) {
  const existing = photoOrigUrls(c, client);
  if (Array.isArray(c?.photos) && c.photos.length > 0) return existing;
  const count = Math.max(0, Number(c?.photo_count || 0));
  if (count <= 0 || !c?.sku_id) return existing;
  const sid = encodeURIComponent(state.activeStore);
  const skuId = encodeURIComponent(c.sku_id);
  const urls = [];
  for (let i = 0; i < count; i += 1) {
    urls.push(client.withTokenUrl(`/api/stores/${sid}/media/sku/${skuId}/${i}?size=orig`));
  }
  return urls;
}

function getMaxSelectableForMode(acctSlots) {
  const mode = rotScheduleState.accountMode || "both";
  const defRem = Math.max(0, Number(acctSlots?.default?.remaining ?? 30));
  const slot2Rem = Math.max(0, Number(acctSlots?.slot2?.remaining ?? 30));
  if (mode === "default") return Math.min(30, defRem);
  if (mode === "slot2") return Math.min(30, slot2Rem);
  return Math.min(60, defRem + slot2Rem);
}

function kstNowIsoMinute() {
  return new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 16).replace("T", " ");
}

function kstDateOffset(daysOffset = 0) {
  return new Date(Date.now() + (9 * 3600 + daysOffset * 86400) * 1000).toISOString().slice(0, 10);
}

// Persist schedule options across re-renders (search/filter/detail sheet/SSE refresh)
const rotScheduleState = {
  date: "",
  hour: "10",
  minute: "00",
  accountMode: "both",
  startPrice: "",
  optionsOpen: false,
};

function currentScheduleTimeStr() {
  const hh = String(rotScheduleState.hour || "10").padStart(2, "0");
  const mm = String(rotScheduleState.minute || "00").padStart(2, "0");
  return `${hh}:${mm}`;
}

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
  const priceText = customPrice > 0 ? ` · 일괄 시작가 ${formatKrw(customPrice)}` : " · 개별/AI 감가가 기준";
  const timeRange = iv > 0 ? `${fmt(startTotal)} ~ ${fmt(endTotal)} (${iv}분 간격)` : `${fmt(startTotal)} 일괄 예약 (간격 없음)`;
  return `🗓 ${String(dateStr || "").slice(5)} ${timeRange} · ${count}건 · ${acctText}${priceText}`;
}

async function applyRotationStartPrice(skuIds, { startPriceKrw = null, discountPct = null } = {}) {
  const sid = encodeURIComponent(state.activeStore);
  const body = { sku_ids: skuIds };
  if (discountPct !== null && discountPct !== undefined) {
    body.discount_pct = Number(discountPct);
  } else if (startPriceKrw !== null && startPriceKrw !== undefined && Number(startPriceKrw) > 0) {
    body.start_price_krw = Number(startPriceKrw);
  } else {
    body.start_price_krw = null;
  }
  const res = await client.apiFetch(`/api/stores/${sid}/rotation/start-price`, {
    method: "POST",
    body: JSON.stringify(body),
  });
  client.invalidateCache(state.activeStore);
  return res;
}

export function openStartPriceSheet(skuIds, sampleItem = null) {
  const ids = Array.from(new Set((skuIds || []).filter(Boolean)));
  if (!ids.length) return;
  const isBulk = ids.length > 1;
  const curVal = !isBulk && sampleItem ? Number(sampleItem.suggested_band_price_krw || 0) : "";
  const refPrice = !isBulk && sampleItem ? Number(sampleItem.current_price_krw || 0) : 0;

  sheet.open({
    title: isBulk ? `선택 ${ids.length}건 시작가 일괄 수정` : "밴드 시작가 수정",
    subtitle: isBulk
      ? `${storeLabel(state.activeStore)} · 선택된 ${ids.length}개 상품에 일괄 적용`
      : `${sampleItem?.title || sampleItem?.sku_code || ids[0]} · 번장가 ${formatKrw(refPrice)}`,
    html: `<div style="display:flex;flex-direction:column;gap:14px;">
      <div>
        <div style="font-size:12px;font-weight:700;color:rgb(var(--theme-muted));margin-bottom:6px;">고정 시작가 직접 입력 (1,000원 단위)</div>
        <div style="display:flex;gap:8px;">
          <input id="rotEditPriceInput" type="number" class="input" min="1000" step="1000" value="${curVal ? escapeHtml(String(curVal)) : ""}" placeholder="예: 15000" style="flex:1;" />
          <button type="button" id="rotEditPriceSaveBtn" class="btn btn-primary" style="white-space:nowrap;">저장</button>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;">
          ${[5000, 10000, 15000, 20000, 25000, 30000]
            .map(
              (p) =>
                `<button type="button" class="btn btn-sm rot-preset-price-btn" data-price="${p}">${p / 1000}천원</button>`,
            )
            .join("")}
        </div>
      </div>

      <div>
        <div style="font-size:12px;font-weight:700;color:rgb(var(--theme-muted));margin-bottom:6px;">번장 현재가 대비 감가율 일괄 적용</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          ${[50, 60, 70, 80]
            .map(
              (pct) =>
                `<button type="button" class="btn btn-sm rot-preset-disc-btn" data-disc="${pct}">-${pct}% 감가</button>`,
            )
            .join("")}
        </div>
      </div>
    </div>`,
    footerHtml: `<button type="button" id="rotEditPriceResetBtn" class="btn" style="flex:1;height:40px;">🤖 AI 추천가로 복원</button>`,
    onMount: ({ bodyEl, footerEl, close }) => {
      const inputEl = bodyEl.querySelector("#rotEditPriceInput");
      const runSave = async (opts, okMsg) => {
        try {
          const res = await applyRotationStartPrice(ids, opts);
          const cnt = Number(res?.updated_count ?? ids.length);
          showToast(toastHost, `${okMsg} (${cnt}건)`, { kind: "success" });
          close(false);
          void renderRotationView();
        } catch (err) {
          showToast(toastHost, `시작가 수정 실패: ${err?.message || err}`, { kind: "error" });
        }
      };

      bodyEl.querySelector("#rotEditPriceSaveBtn")?.addEventListener("click", () => {
        const val = Number(inputEl?.value || 0);
        if (!Number.isFinite(val) || val < 1000) {
          showToast(toastHost, "1,000원 이상의 금액을 입력해 주세요.", { kind: "error" });
          return;
        }
        void runSave({ startPriceKrw: val }, `밴드 시작가 ${formatKrw(val)} 적용`);
      });

      bodyEl.querySelectorAll(".rot-preset-price-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const val = Number(btn.dataset.price || 0);
          if (val >= 1000) void runSave({ startPriceKrw: val }, `밴드 시작가 ${formatKrw(val)} 적용`);
        });
      });

      bodyEl.querySelectorAll(".rot-preset-disc-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const pct = Number(btn.dataset.disc || 0);
          if (pct >= 10) void runSave({ discountPct: pct }, `번장가 -${pct}% 감가 적용`);
        });
      });

      footerEl.querySelector("#rotEditPriceResetBtn")?.addEventListener("click", () => {
        void runSave({ startPriceKrw: null }, "AI 추천가로 복원 완료");
      });
    },
  });
}

export function openRotationDetailSheet(c) {
  if (!c) return;
  const urls = getRotationPhotoUrls(c);
  const selectable = c.selectable !== false;
  const selected = selectable && state.rotSelected.has(c.sku_id);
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
        <div><span style="color:rgb(var(--theme-muted));">밴드 시작가 ${c.is_custom_band_price ? "(지정)" : "(AI/기본)"}</span><div style="font-weight:800;margin-top:2px;color:var(--accent-emerald);">${formatKrw(c.suggested_band_price_krw)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">AI 로테이션 점수</span><div style="font-weight:800;margin-top:2px;">${Number(c.ai_recommend_score || 0)}점 · 체류 ${Number(c.age_days || 0)}일</div></div>
        <div><span style="color:rgb(var(--theme-muted));">번장 반응 / 밴드 노출</span><div style="font-weight:700;margin-top:2px;">조회 ${Number(c.views || 0)} · 찜 ${Number(c.likes || 0)} · 노출 ${Number(c.exposure_count || 0)}회</div></div>
        ${c.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(c.brand)}</div></div>` : ""}
        ${c.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(c.size)}</div></div>` : ""}
        ${(c.reason || c.ai_reason) ? `<div style="grid-column:1/-1;"><span style="color:rgb(var(--theme-muted));">선정 근거</span><div style="font-weight:600;margin-top:2px;">${escapeHtml(c.reason || c.ai_reason)}</div></div>` : ""}
      </div>
    </div>`,
    footerHtml: `
      <button type="button" id="rotSheetEditPriceBtn" class="btn" style="height:42px;white-space:nowrap;">✏️ 시작가 수정</button>
      <button type="button" id="rotSheetSelectBtn" class="btn ${selected ? "" : "btn-primary"}" style="flex:1;height:42px;" ${selectable ? "" : "disabled"}>${!selectable ? "선택 불가 (쿨다운/보호)" : selected ? "선택 해제" : "✓ 로테이션 대상에 담기"}</button>
    `,
    onMount: ({ bodyEl, footerEl, close }) => {
      bodyEl.querySelectorAll(".sheet-gallery-thumb").forEach((b) => {
        b.addEventListener("click", () => lightbox.open(urls, c.title || "", Number(b.dataset.gidx || 0)));
      });
      footerEl.querySelector("#rotSheetEditPriceBtn")?.addEventListener("click", () => {
        close(false);
        openStartPriceSheet([c.sku_id], c);
      });
      footerEl.querySelector("#rotSheetSelectBtn")?.addEventListener("click", () => {
        if (!selectable) return;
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
  if (rotRenderedStore && rotRenderedStore !== state.activeStore) {
    state.rotQuery = "";
    state.rotPriceBand = "all";
    state.rotSelected.clear();
  }
  rotRenderedStore = state.activeStore;

  const sid = encodeURIComponent(state.activeStore);
  const data = await client.apiFetchCached(
    `/api/stores/${sid}/rotation/candidates?limit=1000&sort_by=${encodeURIComponent(rotSortBy)}&search=&include_unlisted=${rotIncludeUnlistedBunjang ? "true" : "false"}&include_photos=false`,
    signal ? { signal } : {},
  );
  if (data.publish_job) state.rotPublishJob = data.publish_job;
  updateMobileNavIndicators({
    rotPublishRunning: String(state.rotPublishJob?.status || "").toUpperCase() === "RUNNING",
  });

  const todayKst = kstDateOffset(0);
  const tomorrowKst = kstDateOffset(1);
  if (!rotScheduleState.date) rotScheduleState.date = todayKst;

  const rawItems = data.items || [];
  const rawItemById = new Map(rawItems.map((it) => [String(it.sku_id), it]));
  const filterItems = () => {
    const q = String(state.rotQuery || "").trim().toLowerCase();
    return rawItems.filter((c) => {
      if (!rotIncludeUnlistedBunjang && !c.bunjang_pid && !c.bj_pid && !c.bunjang_active) return false;
      if (q) {
        const hay = `${c.title || ""} ${c.brand || ""} ${c.size || ""} ${c.sku_code || ""} ${c.sku_id || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      const price = Number(c.current_price_krw || 0);
      if (state.rotPriceBand === "under15") return price > 0 && price <= 15000;
      if (state.rotPriceBand === "15to30") return price > 15000 && price <= 30000;
      if (state.rotPriceBand === "over30") return price > 30000;
      if (state.rotPriceBand === "over40") return price >= 40000;
      return true;
    });
  };
  let items = filterItems();

  const over40Count = rawItems.filter((c) => Number(c.current_price_krw || 0) >= 40000).length;
  const acctSlots = data.account_slots || {
    default: { used: 0, limit: 30, remaining: 30 },
    slot2: { used: 0, limit: 30, remaining: 30 },
  };
  const reservedLedger = Array.isArray(data.reserved_ledger) ? data.reserved_ledger : [];
  const reservedSummary = data.reserved_summary || {
    count: reservedLedger.length,
    price_sum_krw: reservedLedger.reduce((acc, r) => acc + Number(r.listed_price_krw || 0), 0),
  };
  const selectedSum = rawItems
    .filter((c) => state.rotSelected.has(c.sku_id))
    .reduce((acc, c) => acc + Number(c.suggested_band_price_krw || 0), 0);

  const buildRotRows = (list) =>
    list.map((c) => {
      const exp = Number(c.exposure_count || 0);
      const selectable = c.selectable !== false;
      const rotState = c.rotation_status_label || (exp > 0 ? `노출 ${exp}회` : "신규 대기");
      const acctBadge = c.planned_account ? ` · ${c.planned_account}` : "";
      const priceTag = c.is_custom_band_price
        ? "✏️ 지정"
        : Number(c.current_price_krw || 0) >= 40000
          ? "🤖 감가"
          : "기본";
      return {
        c,
        selectable,
        checked: selectable && state.rotSelected.has(c.sku_id),
        thumb: photoThumbUrl(c, client),
        exp,
        priceTag,
        rotState: `${rotState}${acctBadge}`,
        reasonText: c.reason || c.ai_reason || "-",
      };
    });

  const renderResultsHtml = (list) => {
    const rotRows = buildRotRows(list);
    return `
    <div class="card rot-table-wrap" style="padding:0;overflow-x:auto;margin-bottom:76px;">
      <table class="rot-table" style="width:100%;border-collapse:collapse;font-size:12px;">
        <thead>
          <tr style="border-bottom:1px solid rgb(var(--theme-line));text-align:left;color:rgb(var(--theme-muted));font-size:11px;">
            <th style="padding:10px 8px;">선택</th>
            <th style="padding:10px 8px;">사진</th>
            <th style="padding:10px 8px;">SKU / 상품 · AI 점수</th>
            <th style="padding:10px 8px;">브랜드</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:64px;">사이즈</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:92px;">번개 현재가</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:128px;">밴드 시작가 (수정)</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:88px;">로테이션 상태</th>
            <th style="padding:10px 8px;white-space:nowrap;min-width:56px;">상세</th>
          </tr>
        </thead>
        <tbody>
          ${
            rotRows
              .map(({ c, selectable, checked, thumb, exp, priceTag, rotState, reasonText }) => {
                const sidAttr = escapeHtml(c.sku_id);
                return `<tr style="border-bottom:1px solid rgb(var(--theme-line));${selectable ? "" : "opacity:0.55;"}">
                  <td style="padding:8px;"><input type="checkbox" class="rot-chk" data-sku="${sidAttr}" ${checked ? "checked" : ""} ${selectable ? "" : "disabled"} style="width:17px;height:17px;accent-color:var(--accent-emerald);" /></td>
                  <td style="padding:8px;">
                    <button type="button" class="rot-photo-btn" data-sku="${sidAttr}" style="border:none;padding:0;background:none;cursor:pointer;">
                      ${thumb ? `<img src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" loading="lazy" style="width:44px;height:44px;object-fit:cover;border-radius:8px;" />` : `<div style="width:44px;height:44px;border-radius:8px;background:rgb(var(--theme-surface));display:grid;place-items:center;">🏷️</div>`}
                    </button>
                  </td>
                  <td class="rot-col-product" style="padding:8px;min-width:190px;cursor:${selectable ? "pointer" : "not-allowed"};" data-sku-label="${sidAttr}">
                    <div style="font-weight:700;">${escapeHtml(c.title || c.sku_code || "")}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml(c.sku_code || c.sku_id)} · AI ${Number(c.ai_recommend_score || 0)}점 · ${Number(c.age_days || 0)}일</div>
                    <div class="rot-reason-row" style="margin-top:4px;">
                      <span class="chip rot-reason-chip" title="${escapeHtml(reasonText)}">${escapeHtml(reasonText)}</span>
                    </div>
                  </td>
                  <td style="padding:8px;white-space:nowrap;">${escapeHtml(c.brand || "-")}</td>
                  <td class="rot-col-size" style="padding:8px;white-space:nowrap;min-width:64px;">${escapeHtml(c.size || "-")}</td>
                  <td class="rot-col-price" style="padding:8px;font-family:var(--font-mono);white-space:nowrap;min-width:92px;">${formatKrw(c.current_price_krw)}</td>
                  <td class="rot-col-band-price" style="padding:8px;white-space:nowrap;min-width:128px;">
                    <div style="display:flex;align-items:center;gap:6px;">
                      <span style="font-family:var(--font-mono);font-weight:800;color:var(--accent-emerald);">${formatKrw(c.suggested_band_price_krw)}</span>
                      <button type="button" class="btn btn-sm rot-edit-price-btn" data-sku="${sidAttr}" title="시작가 수정" style="padding:2px 6px;font-size:11px;">${priceTag}</button>
                    </div>
                  </td>
                  <td class="rot-col-state" style="padding:8px;white-space:nowrap;min-width:88px;"><span class="chip ${exp > 0 ? "sky" : "ok"}">${escapeHtml(rotState)}</span></td>
                  <td style="padding:8px;"><button type="button" class="btn btn-sm rot-detail-btn" data-sku="${sidAttr}" style="white-space:nowrap;min-width:56px;">상세</button></td>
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
          .map(({ c, selectable, checked, thumb, exp, priceTag, rotState, reasonText }) => {
            const sidAttr = escapeHtml(c.sku_id);
            return `<div class="admin-item-card rot-mobile-card ${checked ? "selected" : ""}" data-sku="${sidAttr}" style="${selectable ? "" : "opacity:0.55;"}">
              <div class="rot-card-top">
                <input type="checkbox" class="rot-chk" data-sku="${sidAttr}" ${checked ? "checked" : ""} ${selectable ? "" : "disabled"} style="width:18px;height:18px;flex-shrink:0;accent-color:var(--accent-emerald);" />
                <button type="button" class="rot-photo-btn rot-card-thumb-btn" data-sku="${sidAttr}">
                  ${thumb ? `<img class="rot-card-thumb" src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" loading="lazy" />` : `<div class="rot-card-thumb-empty">🏷️</div>`}
                </button>
                <div class="rot-card-title-wrap" data-sku-label="${sidAttr}">
                  <div class="rot-card-title">${escapeHtml(c.title || c.sku_code || "")}</div>
                  <div class="rot-card-sku">${escapeHtml(c.sku_code || c.sku_id)} · AI ${Number(c.ai_recommend_score || 0)}점 · ${Number(c.age_days || 0)}일</div>
                </div>
                <span class="chip ${exp > 0 ? "sky" : "ok"} rot-card-state">${escapeHtml(rotState)}</span>
              </div>
              <div class="rot-card-mid">
                <span>브랜드 <strong>${escapeHtml(c.brand || "-")}</strong></span>
                <span>사이즈 <strong>${escapeHtml(c.size || "-")}</strong></span>
                <span>번개 <strong>${formatKrw(c.current_price_krw)}</strong></span>
                <span>밴드 <strong style="color:var(--accent-emerald);">${formatKrw(c.suggested_band_price_krw)}</strong> <button type="button" class="btn btn-sm rot-edit-price-btn" data-sku="${sidAttr}" style="padding:1px 6px;font-size:11px;margin-left:4px;">${priceTag}</button></span>
              </div>
              <div class="rot-card-bottom">
                <span class="chip rot-reason-chip" title="${escapeHtml(reasonText)}">${escapeHtml(reasonText)}</span>
                <button type="button" class="btn btn-sm rot-detail-btn" data-sku="${sidAttr}" style="white-space:nowrap;min-width:56px;">상세</button>
              </div>
            </div>`;
          })
          .join("") || `<div style="padding:24px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 로테이션 후보가 없습니다.</div>`
      }
    </div>`;
  };

  const hourOptions = Array.from({ length: 24 }, (_, h) => {
    const val = String(h).padStart(2, "0");
    return `<option value="${val}" ${rotScheduleState.hour === val ? "selected" : ""}>${val}시</option>`;
  }).join("");
  const minuteOptions = ["00", "10", "20", "30", "40", "50"]
    .map((m) => `<option value="${m}" ${rotScheduleState.minute === m ? "selected" : ""}>${m}분</option>`)
    .join("");

  const totalPoolCount = Number(data.total_count ?? rawItems.length);
  const selectablePoolCount = Number(data.tier_counts?.selectable ?? rawItems.filter((c) => c.selectable !== false).length);
  const initialCap = getMaxSelectableForMode(acctSlots);

  host.innerHTML = `
    <div id="rotJobHost">${renderJobCardHtml(state.rotPublishJob, "🚀 밴드 예약 발행 작업")}</div>
    ${data.damine_lockout ? `<div class="damine-closing-card lockout"><strong>🔒 다미네 21:00 마감 / 22:00 비상 열기 보호 모드 중 — 예약 발행 일시 차단</strong></div>` : ""}

    <div class="grid-kpi" style="margin-bottom:12px;">
      <div class="kpi-tile"><div class="kpi-label">밴드 대상 풀</div><div class="kpi-val">${totalPoolCount}건</div><div class="kpi-meta">선택가능 ${selectablePoolCount}건 · 기존노출 포함</div></div>
      <div class="kpi-tile"><div class="kpi-label">이번 회차 예약 예정</div><div id="rotPlannedCountVal" class="kpi-val" style="color:var(--accent-blue);">${state.rotSelected.size}건</div><div id="rotPlannedSumMeta" class="kpi-meta">시작가 합계 ${formatKrw(selectedSum)}</div></div>
      <div class="kpi-tile"><div class="kpi-label">계정 예약 슬롯 잔여</div><div class="kpi-val kpi-val--compact" style="color:var(--accent-emerald);">계정1 ${acctSlots.default?.used ?? 0}/30 · 계정2 ${acctSlots.slot2?.used ?? 0}/30</div><div class="kpi-meta">잔여 ${acctSlots.default?.remaining ?? 30} + ${acctSlots.slot2?.remaining ?? 30}건</div></div>
      <div class="kpi-tile"><div class="kpi-label">예약예정 실원장</div><div class="kpi-val">${reservedSummary.count}건</div><div class="kpi-meta">합계 ${formatKrw(reservedSummary.price_sum_krw)}</div></div>
    </div>

    <div id="rotReservedLedgerCard" class="card" style="margin-bottom:12px;padding:10px 12px;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <strong style="font-size:13px;">📋 예약예정 원장 (${reservedSummary.count}건 · 시작가 합계 ${formatKrw(reservedSummary.price_sum_krw)})</strong>
        <span style="font-size:11px;color:rgb(var(--theme-muted));">DB RESERVED 실원장 기준</span>
      </div>
      ${
        reservedLedger.length > 0
          ? `<div style="margin-top:8px;max-height:150px;overflow-y:auto;display:grid;gap:4px;font-size:12px;">
              ${reservedLedger
                .map(
                  (r) =>
                    `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:4px 6px;border-radius:6px;background:rgba(148,163,184,0.08);">
                      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"><strong>${escapeHtml(r.sku_code || r.sku_id)}</strong> · ${escapeHtml(r.title || "")}</span>
                      <span style="white-space:nowrap;font-family:var(--font-mono);color:var(--accent-emerald);">${escapeHtml(r.account_id === "slot2" ? "계정2" : "계정1")} · ${formatKrw(r.listed_price_krw)}${r.scheduled_for_kst ? ` · ${escapeHtml(String(r.scheduled_for_kst).slice(5, 16))}` : ""}</span>
                    </div>`,
                )
                .join("")}
            </div>`
          : `<div style="margin-top:6px;font-size:12px;color:rgb(var(--theme-muted));">현재 예약 대기 중인 밴드 원장이 없습니다.</div>`
      }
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
        <button type="button" class="btn btn-primary" id="rotAuto60Btn">🎯 오늘 ${initialCap}벌 자동 편성</button>
        <button type="button" class="btn" id="rotSelectAllBtn">현재 목록 선택 (${Math.min(initialCap, items.filter((c) => c.selectable !== false).length)})</button>
        <button type="button" class="btn" id="rotClearSelBtn">선택 해제 (${state.rotSelected.size})</button>
      </div>
      <div class="filter-chips-row">
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "all" ? "active" : ""}" data-pband="all">전체 (${totalPoolCount})</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "under15" ? "active" : ""}" data-pband="under15">~1.5만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "15to30" ? "active" : ""}" data-pband="15to30">1.5~3만원</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "over30" ? "active" : ""}" data-pband="over30">3만원+</button>
        <button type="button" class="filter-chip-btn ${state.rotPriceBand === "over40" ? "active" : ""}" data-pband="over40">💎 4만원+ 감가 (${over40Count})</button>
      </div>
    </div>

    <div id="rotResultsHost">${renderResultsHtml(items)}</div>

    <div class="float-bar rot-footer-bar">
      <div id="rotOptionsPanel" class="rot-options-panel" ${rotScheduleState.optionsOpen ? "" : "hidden"}>
        <div id="rotTimelinePreview" class="rot-preview-strip" style="display:${state.rotSelected.size > 0 ? "flex" : "none"};"></div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;">
          <button type="button" class="btn btn-sm rot-time-preset-btn" data-date="${todayKst}" data-h="10" data-m="00">오늘 10:00</button>
          <button type="button" class="btn btn-sm rot-time-preset-btn" data-date="${todayKst}" data-h="14" data-m="00">오늘 14:00</button>
          <button type="button" class="btn btn-sm rot-time-preset-btn" data-date="${tomorrowKst}" data-h="10" data-m="00">내일 10:00</button>
          <button type="button" id="rotOptionsCloseBtn" class="btn btn-sm" style="margin-left:auto;">✕ 닫기</button>
        </div>
        <div class="rot-options-grid">
          <label class="rot-option-field">
            <span>날짜</span>
            <input id="rotDate" type="date" class="input" value="${escapeHtml(rotScheduleState.date)}" />
          </label>
          <label class="rot-option-field">
            <span>시간 (10분 단위)</span>
            <div style="display:flex;gap:4px;">
              <select id="rotHour" class="select" style="flex:1;">${hourOptions}</select>
              <select id="rotMinute" class="select" style="flex:1;">${minuteOptions}</select>
            </div>
          </label>
          <label class="rot-option-field">
            <span>예약 간격</span>
            <input id="rotInterval" type="hidden" value="0" />
            <div class="input" style="display:flex;align-items:center;opacity:0.85;font-size:12px;">간격 없음 (일괄 예약)</div>
          </label>
          <label class="rot-option-field">
            <span>일괄 시작가 (선택)</span>
            <input id="rotStartPrice" type="number" class="input" value="${escapeHtml(rotScheduleState.startPrice)}" placeholder="비워두면 개별/AI가" min="1000" step="1000" title="비워두면 개별/AI 추천가 적용" />
          </label>
          <label class="rot-option-field">
            <span>교차 계정</span>
            <select id="rotAccount" class="select">
              <option value="both" ${rotScheduleState.accountMode === "both" ? "selected" : ""}>교차 (계정 1+2)</option>
              <option value="default" ${rotScheduleState.accountMode === "default" ? "selected" : ""}>계정 1</option>
              <option value="slot2" ${rotScheduleState.accountMode === "slot2" ? "selected" : ""}>계정 2</option>
            </select>
          </label>
        </div>
      </div>
      <div class="rot-footer-row" style="gap:6px;">
        <strong id="rotSelCount" style="font-size:12px;white-space:nowrap;">선택 ${state.rotSelected.size}건</strong>
        <button type="button" id="rotBulkPriceBtn" class="btn" ${state.rotSelected.size === 0 ? "disabled" : ""} style="white-space:nowrap;">💰 시작가 수정</button>
        <button type="button" id="rotOptionsToggleBtn" class="btn ${rotScheduleState.optionsOpen ? "active" : ""}" aria-expanded="${rotScheduleState.optionsOpen ? "true" : "false"}" aria-controls="rotOptionsPanel" style="white-space:nowrap;">⚙ 예약 옵션</button>
        <button type="button" id="rotPublishBtn" class="btn btn-primary" ${state.rotSelected.size === 0 ? "disabled" : ""} title="이번 회차 밴드 예약 (최대 60건)" style="white-space:nowrap;margin-left:auto;">🚀 밴드 예약</button>
      </div>
    </div>
  `;

  const syncRotSelUi = () => {
    const count = state.rotSelected.size;
    const batchOverride = Number(rotScheduleState.startPrice || 0);
    const liveSelectedSum = rawItems
      .filter((c) => state.rotSelected.has(c.sku_id))
      .reduce(
        (acc, c) =>
          acc + (batchOverride >= 1000 ? batchOverride : Number(c.suggested_band_price_krw || 0)),
        0,
      );
    const plannedCntEl = document.getElementById("rotPlannedCountVal");
    if (plannedCntEl) plannedCntEl.textContent = `${count}건`;
    const plannedSumEl = document.getElementById("rotPlannedSumMeta");
    if (plannedSumEl) plannedSumEl.textContent = `시작가 합계 ${formatKrw(liveSelectedSum)}`;
    const btn = document.getElementById("rotPublishBtn");
    if (btn) btn.disabled = count === 0;
    const bulkBtn = document.getElementById("rotBulkPriceBtn");
    if (bulkBtn) bulkBtn.disabled = count === 0;
    const clr = document.getElementById("rotClearSelBtn");
    if (clr) clr.textContent = `선택 해제 (${count})`;
    const cnt = document.getElementById("rotSelCount");
    if (cnt) cnt.textContent = `선택 ${count}건`;
    const capNow = getMaxSelectableForMode(acctSlots);
    const autoBtn = document.getElementById("rotAuto60Btn");
    if (autoBtn) autoBtn.textContent = `🎯 오늘 ${capNow}벌 자동 편성`;
    const selAllBtn = document.getElementById("rotSelectAllBtn");
    if (selAllBtn) {
      const avail = items.filter((c) => c.selectable !== false).length;
      selAllBtn.textContent = `현재 목록 선택 (${Math.min(capNow, avail)})`;
    }
    const preview = document.getElementById("rotTimelinePreview");
    if (preview) {
      if (count > 0) {
        preview.style.display = "flex";
        preview.textContent = buildRotationTimelineText(
          count,
          rotScheduleState.date,
          currentScheduleTimeStr(),
          document.getElementById("rotInterval")?.value,
          rotScheduleState.accountMode,
          Number(rotScheduleState.startPrice || 0),
        );
      } else {
        preview.style.display = "none";
      }
    }
  };

  const resultsHost = document.getElementById("rotResultsHost");
  const renderResultsOnly = () => {
    items = filterItems();
    if (resultsHost) resultsHost.innerHTML = renderResultsHtml(items);
    syncRotSelUi();
  };

  syncRotSelUi();

  const rotOptionsToggleBtn = document.getElementById("rotOptionsToggleBtn");
  const rotOptionsPanel = document.getElementById("rotOptionsPanel");
  const setOptionsOpen = (willOpen) => {
    if (!rotOptionsPanel || !rotOptionsToggleBtn) return;
    rotOptionsPanel.hidden = !willOpen;
    rotScheduleState.optionsOpen = willOpen;
    rotOptionsToggleBtn.setAttribute("aria-expanded", String(willOpen));
    rotOptionsToggleBtn.classList.toggle("active", willOpen);
  };
  rotOptionsToggleBtn?.addEventListener("click", () => {
    if (!rotOptionsPanel) return;
    setOptionsOpen(rotOptionsPanel.hidden);
  });
  document.getElementById("rotOptionsCloseBtn")?.addEventListener("click", () => setOptionsOpen(false));

  host.querySelector("#rotJobHost")?.addEventListener("click", (e) => {
    const retryBtn = e.target.closest(".rot-retry-failed-btn");
    if (!retryBtn) return;
    const failedIds = (state.rotPublishJob?.failed || [])
      .map((f) => String(f?.sku_id || "").trim())
      .filter((id) => {
        const item = rawItemById.get(id);
        return Boolean(id) && (!item || item.selectable !== false);
      })
      .slice(0, 60);
    if (!failedIds.length) return;
    state.rotSelected.clear();
    failedIds.forEach((id) => state.rotSelected.add(id));
    renderResultsOnly();
    document.getElementById("rotPublishBtn")?.click();
  });

  document.getElementById("rotBulkPriceBtn")?.addEventListener("click", () => {
    const ids = Array.from(state.rotSelected);
    if (!ids.length) return;
    const firstItem = rawItemById.get(ids[0]) || items.find((it) => it.sku_id === ids[0]) || null;
    openStartPriceSheet(ids, firstItem);
  });

  host.querySelectorAll(".rot-time-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      rotScheduleState.date = btn.dataset.date || todayKst;
      rotScheduleState.hour = btn.dataset.h || "10";
      rotScheduleState.minute = btn.dataset.m || "00";
      const dEl = document.getElementById("rotDate");
      const hEl = document.getElementById("rotHour");
      const mEl = document.getElementById("rotMinute");
      if (dEl) dEl.value = rotScheduleState.date;
      if (hEl) hEl.value = rotScheduleState.hour;
      if (mEl) mEl.value = rotScheduleState.minute;
      syncRotSelUi();
    });
  });

  const bindScheduleSync = () => {
    rotScheduleState.date = document.getElementById("rotDate")?.value || todayKst;
    rotScheduleState.hour = document.getElementById("rotHour")?.value || "10";
    rotScheduleState.minute = document.getElementById("rotMinute")?.value || "00";
    rotScheduleState.accountMode = document.getElementById("rotAccount")?.value || "both";
    rotScheduleState.startPrice = document.getElementById("rotStartPrice")?.value || "";
    syncRotSelUi();
  };
  ["rotDate", "rotHour", "rotMinute", "rotAccount", "rotStartPrice"].forEach((id) => {
    document.getElementById(id)?.addEventListener("input", bindScheduleSync);
    document.getElementById(id)?.addEventListener("change", bindScheduleSync);
  });

  const syncRotCheckboxes = (sku, checked) => {
    if (!resultsHost) return;
    resultsHost.querySelectorAll(".rot-chk").forEach((box) => {
      if (box.dataset.sku === sku) box.checked = checked;
    });
    resultsHost.querySelectorAll(".rot-mobile-card").forEach((card) => {
      if (card.dataset.sku === sku) card.classList.toggle("selected", checked);
    });
  };

  const rotSearchEl = document.getElementById("rotSearchInput");
  if (rotSearchEl) {
    let rotSearchTimer = null;
    rotSearchEl.addEventListener("input", (e) => {
      state.rotQuery = e.target.value;
      clearTimeout(rotSearchTimer);
      rotSearchTimer = setTimeout(renderResultsOnly, 120);
    });
    rotSearchEl.addEventListener("change", (e) => {
      state.rotQuery = e.target.value;
      clearTimeout(rotSearchTimer);
      renderResultsOnly();
    });
  }
  host.querySelectorAll("[data-pband]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.rotPriceBand = btn.dataset.pband;
      host.querySelectorAll("[data-pband]").forEach((b) => b.classList.toggle("active", b === btn));
      renderResultsOnly();
    });
  });
  document.getElementById("rotSortSelect")?.addEventListener("change", (e) => {
    rotSortBy = e.target.value || "tier";
    void renderRotationView();
  });
  document.getElementById("rotUnlistedChk")?.addEventListener("change", (e) => {
    rotIncludeUnlistedBunjang = Boolean(e.target.checked);
    void renderRotationView();
  });
  document.getElementById("rotAuto60Btn")?.addEventListener("click", () => {
    const cap = getMaxSelectableForMode(acctSlots);
    if (cap <= 0) {
      showToast(toastHost, "선택한 계정의 오늘 예약 슬롯이 모두 찼습니다.", { kind: "error" });
      return;
    }
    state.rotSelected.clear();
    const autoBatch = items.filter((c) => c.selectable !== false && c.in_auto_batch);
    const chosen = (autoBatch.length ? autoBatch : items.filter((c) => c.selectable !== false)).slice(0, cap);
    chosen.forEach((c) => state.rotSelected.add(c.sku_id));
    resultsHost?.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = !chk.disabled && state.rotSelected.has(chk.dataset.sku);
    });
    resultsHost?.querySelectorAll(".rot-mobile-card").forEach((card) => {
      card.classList.toggle("selected", state.rotSelected.has(card.dataset.sku));
    });
    syncRotSelUi();
    showToast(toastHost, `오늘 ${chosen.length}벌 자동 편성 완료 (슬롯 상한 ${cap}건)`, { kind: "success" });
  });
  document.getElementById("rotSelectAllBtn")?.addEventListener("click", () => {
    const cap = getMaxSelectableForMode(acctSlots);
    if (cap <= 0) {
      showToast(toastHost, "선택한 계정의 오늘 예약 슬롯이 모두 찼습니다.", { kind: "error" });
      return;
    }
    const remainingCap = Math.max(0, cap - state.rotSelected.size);
    const toAdd = items.filter((c) => c.selectable !== false && !state.rotSelected.has(c.sku_id)).slice(0, remainingCap);
    toAdd.forEach((c) => state.rotSelected.add(c.sku_id));
    resultsHost?.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = !chk.disabled && state.rotSelected.has(chk.dataset.sku);
    });
    resultsHost?.querySelectorAll(".rot-mobile-card").forEach((card) => {
      card.classList.toggle("selected", state.rotSelected.has(card.dataset.sku));
    });
    syncRotSelUi();
    if (remainingCap === 0 && items.some((c) => c.selectable !== false && !state.rotSelected.has(c.sku_id))) {
      showToast(toastHost, `최대 선택 가능 수량(${cap}건)에 도달했습니다.`, { kind: "error" });
    }
  });
  document.getElementById("rotClearSelBtn")?.addEventListener("click", () => {
    state.rotSelected.clear();
    resultsHost?.querySelectorAll(".rot-chk").forEach((chk) => {
      chk.checked = false;
    });
    resultsHost?.querySelectorAll(".rot-mobile-card").forEach((card) => {
      card.classList.remove("selected");
    });
    syncRotSelUi();
  });

  if (resultsHost) {
    resultsHost.addEventListener("change", (e) => {
      const chk = e.target.closest(".rot-chk");
      if (!chk) return;
      const sku = chk.dataset.sku;
      const item = rawItemById.get(sku);
      if (!item || item.selectable === false) {
        chk.checked = false;
        return;
      }
      if (chk.checked) state.rotSelected.add(sku);
      else state.rotSelected.delete(sku);
      syncRotCheckboxes(sku, chk.checked);
      syncRotSelUi();
    });
    resultsHost.addEventListener("click", (e) => {
      const editBtn = e.target.closest(".rot-edit-price-btn");
      if (editBtn) {
        e.stopPropagation();
        const c = rawItemById.get(editBtn.dataset.sku);
        if (c) openStartPriceSheet([c.sku_id], c);
        return;
      }
      const photoBtn = e.target.closest(".rot-photo-btn");
      if (photoBtn) {
        const c = rawItemById.get(photoBtn.dataset.sku);
        const urls = getRotationPhotoUrls(c);
        if (urls.length) lightbox.open(urls, c?.title || "");
        return;
      }
      const detailBtn = e.target.closest(".rot-detail-btn");
      if (detailBtn) {
        e.stopPropagation();
        openRotationDetailSheet(rawItemById.get(detailBtn.dataset.sku));
        return;
      }
      const lbl = e.target.closest("[data-sku-label]");
      if (lbl) {
        const sku = lbl.dataset.skuLabel;
        const item = rawItemById.get(sku);
        if (!item || item.selectable === false) {
          showToast(toastHost, "쿨다운/신상보호/예약중 상품은 선택할 수 없습니다.", { kind: "error" });
          return;
        }
        const nextChecked = !state.rotSelected.has(sku);
        if (nextChecked) state.rotSelected.add(sku);
        else state.rotSelected.delete(sku);
        syncRotCheckboxes(sku, nextChecked);
        syncRotSelUi();
      }
    });
  }

  document.getElementById("rotPublishBtn")?.addEventListener("click", async () => {
    const allSelected = Array.from(state.rotSelected);
    if (!allSelected.length) return;
    if (allSelected.length > 60) {
      showToast(toastHost, `선택 ${allSelected.length}건 중 상위 60건만 예약 발행합니다.`, { kind: "error" });
    }
    const skuIds = allSelected.slice(0, 60);
    bindScheduleSync();
    const schedStr = `${rotScheduleState.date} ${currentScheduleTimeStr()}`;
    if (schedStr < kstNowIsoMinute()) {
      if (!window.confirm(`예약 일시(${schedStr})가 현재 시각 이전입니다. 계속 진행할까요?`)) {
        return;
      }
    }
    const btn = document.getElementById("rotPublishBtn");
    if (btn) btn.disabled = true;
    try {
      const rawPrice = Number(rotScheduleState.startPrice || 0);
      const body = {
        sku_ids: skuIds,
        schedule_date: rotScheduleState.date,
        start_time: currentScheduleTimeStr(),
        interval_minutes: 0,
        account_mode: rotScheduleState.accountMode,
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
      client.invalidateCache(`/api/stores/${sid}/rotation/`);
      client.invalidateCache(`/api/stores/${sid}/band/`);
      hud.setJob(`로테이션 예약 시작 (${skuIds.length}건 · ${body.schedule_date} ${body.start_time})...`);
      showToast(
        toastHost,
        `${skuIds.length}건 밴드 예약 발행 시작 (${body.schedule_date} ${body.start_time})`,
        { kind: "success" },
      );
      state.rotSelected.clear();
      void renderRotationView();
    } catch (err) {
      showToast(toastHost, `예약 발행 오류: ${err?.message || err}`, { kind: "error", durationMs: 4500 });
      if (btn) btn.disabled = false;
    }
  });
}
