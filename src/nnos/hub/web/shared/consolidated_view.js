/**
 * PR-162 / PR-163: Dedicated Consolidated Buyer View (구매자별 통합보기) module.
 * - Matches /pickup session structure (period select, search, recent 7-day date strip, KPIs, progress bar).
 * - Removes redundant status filter tabs (미완료/픽업가능/나인티대기/완료).
 * - Default list of buyers (all closed by default) displaying completed/total garment counts (완료 X / 총 Y벌).
 * - Clicking a buyer opens a responsive photo-first modal (minimized 1-line title, big photos, lightbox zoom).
 * - Responsive across compact phones, Galaxy Fold (cover / unfolded portrait & landscape), tablets, and desktop.
 */

import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js?v=341";

const KO_WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];

function getKstTodayIso() {
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Seoul",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date());
    const y = parts.find((p) => p.type === "year")?.value || "2026";
    const m = parts.find((p) => p.type === "month")?.value || "01";
    const d = parts.find((p) => p.type === "day")?.value || "01";
    return `${y}-${m}-${d}`;
  } catch {
    return new Date().toISOString().slice(0, 10);
  }
}

function shiftIsoDate(iso, deltaDays) {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return dt.toISOString().slice(0, 10);
}

function getWeekdayIndex(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay();
}

function formatKoreanDateLabel(iso) {
  if (!iso || iso.length !== 10) return iso || "";
  const [, m, d] = iso.split("-").map(Number);
  const wd = KO_WEEKDAYS[getWeekdayIndex(iso)] || "";
  return `${m}/${d}(${wd})`;
}

function ensureConsolidatedStyles() {
  if (document.getElementById("nnos-consolidated-css")) return;
  const style = document.createElement("style");
  style.id = "nnos-consolidated-css";
  style.textContent = `
    .cv-wrap {
      display: flex;
      flex-direction: column;
      gap: 12px;
      padding-bottom: calc(20px + env(safe-area-inset-bottom, 0px));
    }
    .cv-toolbar {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      padding: 10px 12px;
      border-radius: 12px;
      background: rgb(var(--theme-surface));
      border: 1px solid rgb(var(--theme-border));
    }
    .cv-buyer-list {
      display: grid;
      grid-template-columns: 1fr;
      gap: 8px;
    }
    @media (min-width: 1080px) {
      .cv-buyer-list {
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 10px;
      }
    }
    .cv-buyer-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      width: 100%;
      text-align: left;
      padding: 12px 14px;
      border-radius: 13px;
      background: rgb(var(--theme-surface));
      border: 1px solid rgb(var(--theme-border));
      color: inherit;
      cursor: pointer;
      touch-action: manipulation;
      transition: border-color 0.14s ease, background 0.14s ease, transform 0.08s ease;
      content-visibility: auto;
      contain-intrinsic-size: 72px;
    }
    .cv-buyer-row:hover {
      border-color: rgba(16, 185, 129, 0.55);
    }
    .cv-buyer-row:active {
      transform: scale(0.992);
    }
    .cv-buyer-row.all-done {
      opacity: 0.68;
      background: rgba(var(--theme-fg), 0.02);
    }
    .cv-buyer-left {
      min-width: 0;
      flex: 1;
      display: flex;
      flex-direction: column;
      gap: 5px;
    }
    .cv-buyer-top {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }
    .cv-buyer-name {
      font-size: 15px;
      font-weight: 800;
      letter-spacing: -0.02em;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 100%;
    }
    .cv-count-badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 800;
      font-variant-numeric: tabular-nums;
      background: rgba(16, 185, 129, 0.14);
      color: #059669;
    }
    [data-theme="dark"] .cv-count-badge {
      color: #34d399;
    }
    .cv-count-badge.done {
      background: rgba(100, 116, 139, 0.18);
      color: rgb(var(--theme-muted));
    }
    .cv-buyer-sub {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 12px;
      color: rgb(var(--theme-muted));
    }
    .cv-store-tag {
      display: inline-flex;
      align-items: center;
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
      line-height: 1.3;
    }
    .cv-store-tag.damine {
      background: rgba(16, 185, 129, 0.16);
      color: #059669;
    }
    [data-theme="dark"] .cv-store-tag.damine {
      color: #34d399;
    }
    .cv-store-tag.ninety_nine {
      background: rgba(59, 130, 246, 0.16);
      color: #2563eb;
    }
    [data-theme="dark"] .cv-store-tag.ninety_nine {
      color: #60a5fa;
    }
    .cv-stage-pill {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
    }
    .cv-stage-pill.waiting {
      background: rgba(245, 158, 11, 0.18);
      color: #d97706;
    }
    [data-theme="dark"] .cv-stage-pill.waiting {
      color: #fbbf24;
    }
    .cv-buyer-right {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-shrink: 0;
    }
    .cv-mini-thumbs {
      display: flex;
      align-items: center;
    }
    .cv-mini-thumb {
      width: 34px;
      height: 34px;
      border-radius: 8px;
      object-fit: cover;
      border: 2px solid rgb(var(--theme-surface));
      background: rgba(var(--theme-fg), 0.08);
      margin-left: -8px;
    }
    .cv-mini-thumb:first-child {
      margin-left: 0;
    }
    .cv-mini-thumb.done {
      filter: blur(1.4px) grayscale(0.4);
      opacity: 0.55;
    }
    .cv-open-caret {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 30px;
      height: 30px;
      border-radius: 8px;
      background: rgba(var(--theme-fg), 0.06);
      font-size: 13px;
      font-weight: 800;
      color: rgb(var(--theme-muted));
    }
    @media (max-width: 420px) {
      .cv-buyer-row {
        padding: 10px 11px;
      }
      .cv-mini-thumbs {
        display: none;
      }
    }

    /* Buyer Detail Modal (Phone bottom-sheet -> Fold/Tablet/Desktop centered dialog) */
    .cv-modal-backdrop {
      position: fixed;
      inset: 0;
      z-index: 1200;
      background: rgba(15, 23, 42, 0.62);
      backdrop-filter: blur(4px);
      -webkit-backdrop-filter: blur(4px);
      display: flex;
      align-items: flex-end;
      justify-content: center;
      padding: 0;
      overscroll-behavior: contain;
    }
    @media (min-width: 640px) {
      .cv-modal-backdrop {
        align-items: center;
        padding: 18px;
      }
    }
    .cv-modal-dialog {
      width: 100%;
      max-height: 90dvh;
      display: flex;
      flex-direction: column;
      background: rgb(var(--theme-bg, var(--theme-surface)));
      border: 1px solid rgb(var(--theme-border));
      border-radius: 18px 18px 0 0;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.45);
      overflow: hidden;
      padding-bottom: env(safe-area-inset-bottom, 0px);
    }
    @media (min-width: 640px) {
      .cv-modal-dialog {
        max-width: 740px;
        max-height: 86dvh;
        border-radius: 18px;
      }
    }
    @media (min-width: 960px) {
      .cv-modal-dialog {
        max-width: 960px;
      }
    }
    .cv-modal-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 13px 16px;
      background: rgb(var(--theme-surface));
      border-bottom: 1px solid rgb(var(--theme-border));
      flex-shrink: 0;
    }
    .cv-modal-title-wrap {
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .cv-modal-title {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 7px;
      font-size: 16px;
      font-weight: 800;
    }
    .cv-modal-sub {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 12px;
      color: rgb(var(--theme-muted));
    }
    .cv-modal-close {
      min-width: 40px;
      min-height: 40px;
      padding: 0 12px;
      border-radius: 10px;
      border: 1px solid rgb(var(--theme-border));
      background: rgba(var(--theme-fg), 0.05);
      color: inherit;
      font-size: 13px;
      font-weight: 800;
      cursor: pointer;
      touch-action: manipulation;
      flex-shrink: 0;
    }
    .cv-modal-body {
      padding: 12px;
      overflow-y: auto;
      -webkit-overflow-scrolling: touch;
      overscroll-behavior: contain;
    }

    /* Photo-first responsive grid inside buyer modal */
    .cv-photo-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    @media (min-width: 640px) {
      .cv-photo-grid {
        grid-template-columns: repeat(3, minmax(0, 1fr));
        gap: 12px;
      }
    }
    @media (min-width: 960px) {
      .cv-photo-grid {
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 12px;
      }
    }
    .cv-photo-card {
      display: flex;
      flex-direction: column;
      border-radius: 12px;
      overflow: hidden;
      background: rgb(var(--theme-surface));
      border: 1px solid rgb(var(--theme-border));
      transition: opacity 0.15s ease, border-color 0.15s ease;
    }
    .cv-photo-card.stage-waiting {
      border-color: rgba(245, 158, 11, 0.48);
    }
    .cv-photo-card.stage-done {
      opacity: 0.78;
    }
    .cv-photo-box {
      position: relative;
      width: 100%;
      aspect-ratio: 1 / 1;
      background: rgba(var(--theme-fg), 0.06);
      overflow: hidden;
      cursor: zoom-in;
    }
    .cv-photo-box img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
      transition: filter 0.2s ease, opacity 0.2s ease;
    }
    .cv-photo-card.stage-done .cv-photo-box img {
      filter: blur(2.8px) grayscale(0.35);
      opacity: 0.62;
    }
    .cv-photo-empty {
      width: 100%;
      height: 100%;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 12px;
      color: rgb(var(--theme-muted));
    }
    .cv-photo-overlay-top {
      position: absolute;
      top: 6px;
      left: 6px;
      right: 6px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 4px;
      pointer-events: none;
    }
    .cv-badge-glass {
      display: inline-flex;
      align-items: center;
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 10.5px;
      font-weight: 800;
      backdrop-filter: blur(6px);
      -webkit-backdrop-filter: blur(6px);
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.25);
    }
    .cv-badge-glass.damine {
      background: rgba(16, 185, 129, 0.88);
      color: #fff;
    }
    .cv-badge-glass.ninety_nine {
      background: rgba(37, 99, 235, 0.88);
      color: #fff;
    }
    .cv-badge-glass.price {
      background: rgba(15, 23, 42, 0.72);
      color: #fff;
      font-variant-numeric: tabular-nums;
    }
    .cv-waiting-ribbon {
      position: absolute;
      left: 0;
      right: 0;
      bottom: 0;
      padding: 4px 6px;
      background: rgba(217, 119, 6, 0.9);
      color: #fff;
      font-size: 11px;
      font-weight: 800;
      text-align: center;
      pointer-events: none;
    }
    .cv-unlocked-ribbon {
      position: absolute;
      left: 0;
      right: 0;
      bottom: 0;
      padding: 3px 6px;
      background: rgba(5, 150, 105, 0.88);
      color: #fff;
      font-size: 10.5px;
      font-weight: 800;
      text-align: center;
      pointer-events: none;
    }
    .cv-done-stamp {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      background: rgba(15, 23, 42, 0.42);
      color: #fff;
      font-size: 13px;
      font-weight: 900;
      letter-spacing: -0.02em;
      text-shadow: 0 1px 4px rgba(0, 0, 0, 0.65);
      pointer-events: none;
    }
    .cv-photo-foot {
      padding: 7px 8px 8px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .cv-mini-title {
      font-size: 11.5px;
      font-weight: 600;
      color: rgb(var(--theme-muted));
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      line-height: 1.3;
    }
    .cv-btn {
      width: 100%;
      min-height: 38px;
      padding: 0 8px;
      border-radius: 9px;
      font-size: 12px;
      font-weight: 800;
      border: 1px solid rgb(var(--theme-border));
      cursor: pointer;
      touch-action: manipulation;
      white-space: nowrap;
      transition: transform 0.08s ease, opacity 0.15s ease;
    }
    .cv-btn:active:not(:disabled) {
      transform: scale(0.97);
    }
    .cv-btn.ready {
      background: #10b981;
      border-color: #10b981;
      color: #fff;
    }
    .cv-btn.done {
      background: transparent;
      color: rgb(var(--theme-muted));
    }
    .cv-btn.locked {
      background: rgba(245, 158, 11, 0.12);
      border-color: rgba(245, 158, 11, 0.38);
      color: #d97706;
      cursor: not-allowed;
      opacity: 0.9;
    }
    [data-theme="dark"] .cv-btn.locked {
      color: #fbbf24;
    }
    .cv-empty {
      padding: 36px 16px;
      text-align: center;
      border-radius: 14px;
      background: rgb(var(--theme-surface));
      border: 1px dashed rgb(var(--theme-border));
      color: rgb(var(--theme-muted));
      font-size: 13px;
    }
  `;
  document.head.appendChild(style);
}

/**
 * Create a self-contained Consolidated Buyer View controller mounted into `container`.
 */
export function createConsolidatedBuyerView({ container, client, lightbox, showToast }) {
  ensureConsolidatedStyles();

  const state = {
    period: "7d",
    selectedDate: "",
    customDate: "",
    search: "",
    statusFilter: "all",
    openBuyer: null, // All buyer modals start closed by default
    data: null,
    loading: false,
    busyKeys: new Set(),
    abortCtrl: null,
  };

  let searchTimer = null;
  let modalHostEl = null;

  function ensureModalHost() {
    if (modalHostEl && document.body.contains(modalHostEl)) return modalHostEl;
    const existing = document.getElementById("cvBuyerModalHost");
    if (existing) {
      modalHostEl = existing;
      return modalHostEl;
    }
    const el = document.createElement("div");
    el.id = "cvBuyerModalHost";
    document.body.appendChild(el);
    modalHostEl = el;
    return modalHostEl;
  }

  function closeBuyerModal() {
    if (!state.openBuyer) return;
    state.openBuyer = null;
    renderModal();
  }

  function onKeyDown(e) {
    if (e.key === "Escape" && state.openBuyer) {
      closeBuyerModal();
    }
  }
  document.addEventListener("keydown", onKeyDown);

  function allItems() {
    return Array.isArray(state.data?.items) ? state.data.items : [];
  }

  function dateFilteredItems() {
    const items = allItems();
    if (!state.selectedDate || state.customDate) return items;
    return items.filter((it) => String(it.sold_at || "").slice(0, 10) === state.selectedDate);
  }

  function buildBuyerGroupsFromItems(items) {
    const q = state.search.trim().toLowerCase();
    const map = new Map();
    for (const it of items) {
      const buyer = String(it.buyer_nickname || "").trim() || "미확인 구매자";
      if (!map.has(buyer)) map.set(buyer, []);
      map.get(buyer).push(it);
    }

    const groups = [];
    for (const [buyer, rawList] of map.entries()) {
      const buyerLower = buyer.toLowerCase();
      const buyerMatches = q && buyerLower.includes(q);
      const matchedItems = q && !buyerMatches
        ? rawList.filter((it) => {
            const hay = [it.title, it.brand, it.sku_code, it.store_label]
              .map((v) => String(v || "").toLowerCase())
              .join(" ");
            return hay.includes(q);
          })
        : rawList;
      if (!matchedItems.length) continue;

      const stageRank = { ready: 0, waiting_nn: 1, done: 2 };
      const ordered = [...matchedItems].sort((a, b) => {
        const ra = stageRank[String(a.display_stage || "ready")] ?? 9;
        const rb = stageRank[String(b.display_stage || "ready")] ?? 9;
        if (ra !== rb) return ra - rb;
        return String(b.sold_at || "").localeCompare(String(a.sold_at || ""));
      });

      const isItemCancelled = (x) =>
        Boolean(
          x.cancelled ||
            x.is_cancelled ||
            x.sale_cancelled ||
            String(x.status || "").toUpperCase() === "CANCELLED" ||
            String(x.display_stage || "").toLowerCase() === "cancelled",
        );
      const cancelledCount = ordered.filter(isItemCancelled).length;
      const activeItems = ordered.filter((x) => !isItemCancelled(x));
      const doneCount = activeItems.filter((x) => x.display_stage === "done").length;
      const readyCount = activeItems.filter((x) => x.display_stage === "ready").length;
      const waitingCount = activeItems.filter((x) => x.display_stage === "waiting_nn").length;
      const damineCount = ordered.filter((x) => x.source_store === "damine").length;
      const nnCount = ordered.filter((x) => x.source_store === "ninety_nine").length;
      const subtotal = activeItems.reduce((acc, x) => acc + Number(x.sold_price_krw || 0), 0);
      const latestSold = ordered.reduce(
        (mx, x) => (String(x.sold_at || "") > mx ? String(x.sold_at || "") : mx),
        "",
      );

      groups.push({
        buyer_nickname: buyer,
        item_count: ordered.length,
        active_count: activeItems.length,
        cancelled_count: cancelledCount,
        done_count: doneCount,
        ready_count: readyCount,
        waiting_nn_count: waitingCount,
        all_done: activeItems.length > 0 && doneCount === activeItems.length,
        damine_count: damineCount,
        nn_count: nnCount,
        subtotal_krw: subtotal,
        latest_sold_at: latestSold,
        items: ordered,
      });
    }

    groups.sort((a, b) => {
      if (a.all_done !== b.all_done) return a.all_done ? 1 : -1;
      const aHasReady = a.ready_count > 0 ? 1 : 0;
      const bHasReady = b.ready_count > 0 ? 1 : 0;
      if (aHasReady !== bHasReady) return bHasReady - aHasReady;
      return String(b.latest_sold_at).localeCompare(String(a.latest_sold_at));
    });
    return groups;
  }

  function isDateItemCancelled(it) {
    return Boolean(
      it &&
        (it.cancelled ||
          it.is_cancelled ||
          it.sale_cancelled ||
          String(it.status || "").toUpperCase() === "CANCELLED" ||
          String(it.display_stage || "").toLowerCase() === "cancelled"),
    );
  }

  function renderDateStripHtml() {
    const items = allItems();
    const todayIso = getKstTodayIso();
    const countsByDate = new Map();
    for (const it of items) {
      const d = String(it.sold_at || "").slice(0, 10);
      if (!d || d.length !== 10) continue;
      const entry = countsByDate.get(d) || { total: 0, pending: 0, done: 0, cancelled: 0 };
      if (isDateItemCancelled(it)) {
        entry.cancelled += 1;
      } else {
        entry.total += 1;
        if (it.display_stage === "done") entry.done += 1;
        else entry.pending += 1;
      }
      countsByDate.set(d, entry);
    }

    const todayStat = countsByDate.get(todayIso) || { total: 0, pending: 0, done: 0, cancelled: 0 };
    const hideEmptyToday = !state.customDate && todayStat.total === 0 && todayStat.cancelled === 0;
    if (hideEmptyToday && state.selectedDate === todayIso) {
      state.selectedDate = "";
    }

    const stripDays = state.period === "30d" ? 14 : 7;
    const dateSet = new Set();
    if (state.customDate) {
      dateSet.add(state.customDate);
    } else {
      const startOffset = hideEmptyToday ? 1 : 0;
      for (let i = startOffset; i < startOffset + stripDays; i += 1) {
        dateSet.add(shiftIsoDate(todayIso, -i));
      }
      for (const d of countsByDate.keys()) {
        if (!(hideEmptyToday && d === todayIso)) {
          dateSet.add(d);
        }
      }
    }
    const dates = Array.from(dateSet).sort((a, b) => (a < b ? 1 : a > b ? -1 : 0));

    const activeAll = items.filter((i) => !isDateItemCancelled(i));
    const totalAll = activeAll.length;
    const pendingAll = activeAll.filter((i) => i.display_stage !== "done").length;
    const cancelledAll = items.length - totalAll;
    const periodNames = { today: "오늘", "3d": "최근 3일", "7d": "최근 7일", "30d": "최근 30일" };

    const selStat = state.selectedDate
      ? countsByDate.get(state.selectedDate) || { total: 0, pending: 0, done: 0, cancelled: 0 }
      : null;
    const summaryText = state.customDate
      ? `📅 ${formatKoreanDateLabel(state.customDate)} 지정 보기 · 총 ${totalAll}벌${cancelledAll > 0 ? ` · 취소 ${cancelledAll}건` : ""}`
      : state.selectedDate && selStat
        ? `📅 ${formatKoreanDateLabel(state.selectedDate)} · 미완료 ${selStat.pending}벌 / 총 ${selStat.total}벌${selStat.cancelled > 0 ? ` · 취소 ${selStat.cancelled}건` : ""}`
        : `📅 ${periodNames[state.period] || "최근 7일"} 날짜별 보기 · 미완료 ${pendingAll}벌${cancelledAll > 0 ? ` · 취소 ${cancelledAll}건` : ""}`;

    const allPillHtml = state.customDate
      ? ""
      : `<button type="button" class="date-pill ${!state.selectedDate ? "active" : ""}" data-cv-date="">
          <span class="date-pill-top">전체</span>
          <span class="date-pill-day">${totalAll}</span>
          <span class="date-pill-badge ${pendingAll > 0 ? "pending" : totalAll > 0 ? "done" : "zero"}">${pendingAll > 0 ? `대기 ${pendingAll}` : totalAll > 0 ? "✓ 완료" : "—"}</span>
        </button>`;

    let prevMonth = "";
    const dayPillsHtml = dates
      .map((iso, idx) => {
        const [, mStr, dStr] = iso.split("-");
        const mNum = Number(mStr);
        const dNum = Number(dStr);
        const wdIdx = getWeekdayIndex(iso);
        const wdLabel = KO_WEEKDAYS[wdIdx] || "";
        const isToday = iso === todayIso;
        const isActive = state.customDate ? iso === state.customDate : state.selectedDate === iso;
        const stat = countsByDate.get(iso) || { total: 0, pending: 0, done: 0 };
        const cls = [
          "date-pill",
          isActive ? "active" : "",
          isToday ? "is-today" : "",
          wdIdx === 6 ? "is-sat" : "",
          wdIdx === 0 ? "is-sun" : "",
          stat.total === 0 ? "is-empty" : "",
        ]
          .filter(Boolean)
          .join(" ");
        const showMonth = idx === 0 || mStr !== prevMonth;
        prevMonth = mStr;
        const badgeCls = stat.pending > 0 ? "pending" : stat.total > 0 ? "done" : "zero";
        const badgeTxt =
          stat.pending > 0 ? `대기 ${stat.pending}` : stat.total > 0 ? `✓ ${stat.done}` : "—";
        return `<button type="button" class="${cls}" data-cv-date="${escapeHtml(iso)}" title="${escapeHtml(formatKoreanDateLabel(iso))}">
          <span class="date-pill-top">${isToday ? '<span class="date-pill-today-dot"></span>오늘' : escapeHtml(wdLabel)}</span>
          <span class="date-pill-day">${showMonth ? `<span class="date-pill-month">${mNum}/</span>` : ""}${dNum}</span>
          <span class="date-pill-badge ${badgeCls}">${badgeTxt}</span>
        </button>`;
      })
      .join("");

    const todayBadgeHtml = hideEmptyToday
      ? `<span class="chip muted" title="오늘(${escapeHtml(todayIso)})은 아직 마감 전(0건)이라 날짜 목록에서 자동 숨김 처리되었습니다." style="font-size:11px;padding:3px 8px;">오늘 ${Number(todayIso.slice(5, 7))}/${Number(todayIso.slice(8, 10))} · 마감 전</span>`
      : "";

    return `
      <section id="cvDateStripCard" class="date-strip-card" aria-label="날짜 및 요일별 통합 필터">
        <div class="date-strip-head">
          <div class="date-strip-summary">${escapeHtml(summaryText)}</div>
          <div class="date-strip-actions">
            ${todayBadgeHtml}
            ${
              state.selectedDate || state.customDate
                ? `<button type="button" class="btn" id="cvDateResetBtn" title="전체보기" aria-label="전체보기" style="padding:3px 8px;font-size:11px;min-height:26px;">✕</button>`
                : ""
            }
            <label class="date-picker-label" title="원하는 날짜 직접 선택">
              <span>📆 날짜 지정</span>
              <input id="cvCustomDateInput" type="date" value="${escapeHtml(state.customDate || state.selectedDate || todayIso)}" max="${escapeHtml(todayIso)}" />
            </label>
          </div>
        </div>
        <div class="date-strip-track" role="tablist" aria-label="날짜 선택">
          ${allPillHtml}
          ${dayPillsHtml}
        </div>
      </section>
    `;
  }

  function renderModal() {
    const host = ensureModalHost();
    if (!state.openBuyer) {
      host.innerHTML = "";
      return;
    }

    const groups = buildBuyerGroupsFromItems(dateFilteredItems());
    const group = groups.find((g) => g.buyer_nickname === state.openBuyer);
    if (!group) {
      state.openBuyer = null;
      host.innerHTML = "";
      return;
    }

    const cardsHtml = group.items
      .map((it) => {
        const stage = String(it.display_stage || "ready");
        const sid = String(it.source_store || "damine");
        const key = String(it.item_key || "");
        const busy = state.busyKeys.has(`${sid}:${key}`);
        const thumb = photoThumbUrl(it, client);
        const storeCls = sid === "damine" ? "damine" : "ninety_nine";
        const storeText = sid === "damine" ? "다미네" : "나인티";
        const stageCls = stage === "waiting_nn" ? "waiting" : stage;

        const ribbonHtml =
          stage === "waiting_nn"
            ? `<div class="cv-waiting-ribbon">⏳ 나인티 픽업 대기중</div>`
            : stage === "ready" && sid === "ninety_nine"
              ? `<div class="cv-unlocked-ribbon">✓ 나인티 완료 · 픽업 가능</div>`
              : "";

        const cancelled = Boolean(
          it.cancelled ||
            it.is_cancelled ||
            it.sale_cancelled ||
            String(it.status || "").toUpperCase() === "CANCELLED" ||
            stage === "cancelled",
        );
        const actionBtn = cancelled
          ? `<button type="button" class="cv-btn" disabled aria-disabled="true" style="background:rgba(244,63,94,0.14);color:#fb7185;border:1px solid rgba(244,63,94,0.35);cursor:default;">✕ 판매취소됨${it.cancel_reason ? ` (${escapeHtml(it.cancel_reason)})` : ""}</button>`
          : stage === "waiting_nn"
            ? `<button type="button" class="cv-btn locked" disabled aria-disabled="true">🔒 나인티 대기중</button>`
            : stage === "done"
              ? `<button type="button" class="cv-btn done" data-cv-toggle="1" data-store="${escapeHtml(sid)}" data-key="${escapeHtml(key)}" data-next="0" ${busy ? "disabled" : ""}>${busy ? "처리 중..." : "↩ 완료 취소"}</button>`
              : `<button type="button" class="cv-btn ready" data-cv-toggle="1" data-store="${escapeHtml(sid)}" data-key="${escapeHtml(key)}" data-next="1" ${busy ? "disabled" : ""}>${busy ? "처리 중..." : "✓ 픽업완료"}</button>`;

        return `
          <article class="cv-photo-card stage-${escapeHtml(stageCls)}">
            <div class="cv-photo-box" data-cv-photo="1" data-store="${escapeHtml(sid)}" data-key="${escapeHtml(key)}">
              ${
                thumb
                  ? `<img src="${escapeHtml(thumb)}" alt="" loading="lazy" decoding="async" />`
                  : `<div class="cv-photo-empty">사진 없음</div>`
              }
              <div class="cv-photo-overlay-top">
                <span class="cv-badge-glass ${storeCls}">${storeText}</span>
                <span class="cv-badge-glass price">${formatKrw(it.sold_price_krw)}</span>
              </div>
              ${cancelled ? `<div class="cv-done-stamp" style="background:rgba(244,63,94,0.92);color:#fff;">✕ 판매취소</div>` : stage === "done" ? `<div class="cv-done-stamp">✓ 픽업완료</div>` : ribbonHtml}
            </div>
            <div class="cv-photo-foot">
              <div class="cv-mini-title" title="${escapeHtml(it.title || "")}">${escapeHtml(it.title || "(상품명 없음)")}</div>
              <div style="display:flex;gap:4px;flex-wrap:wrap;margin:2px 0 4px;font-size:10px;">
                ${it.sku_code ? `<span style="padding:1px 5px;border-radius:999px;background:rgba(148,163,184,0.14);color:#cbd5e1;">🔗 ${escapeHtml(it.sku_code)}</span>` : `<span style="padding:1px 5px;border-radius:999px;background:rgba(245,158,11,0.16);color:#fbbf24;">⚠ 1:1 미매칭</span>`}
                ${it.bunjang_pid ? `<span style="padding:1px 5px;border-radius:999px;background:${it.bunjang_hidden ? "rgba(52,211,153,0.14);color:#34d399" : "rgba(245,158,11,0.16);color:#fbbf24"};">${it.bunjang_hidden ? "🙈 숨김완료" : "⚡ 번장노출중"}</span>` : ""}
              </div>
              ${actionBtn}
            </div>
          </article>
        `;
      })
      .join("");

    host.innerHTML = `
      <div class="cv-modal-backdrop" id="cvModalBackdrop" role="dialog" aria-modal="true" aria-label="${escapeHtml(group.buyer_nickname)} 통합 상품 목록">
        <div class="cv-modal-dialog">
          <header class="cv-modal-head">
            <div class="cv-modal-title-wrap">
              <div class="cv-modal-title">
                <span>👤 ${escapeHtml(group.buyer_nickname)}</span>
                <span class="cv-count-badge ${group.all_done ? "done" : ""}">
                  ${group.all_done ? `✓ ${group.done_count}/${group.active_count}벌 완료` : `완료 ${group.done_count} / 총 ${group.active_count}벌`}
                </span>
              </div>
              <div class="cv-modal-sub">
                ${group.damine_count ? `<span class="cv-store-tag damine">다미네 ${group.damine_count}벌</span>` : ""}
                ${group.nn_count ? `<span class="cv-store-tag ninety_nine">나인티 ${group.nn_count}벌</span>` : ""}
                ${group.waiting_nn_count ? `<span class="cv-stage-pill waiting">⏳ 대기 ${group.waiting_nn_count}벌</span>` : ""}
                ${group.cancelled_count ? `<span class="cv-stage-pill" style="background:rgba(244,63,94,0.16);color:#fb7185;border:1px solid rgba(244,63,94,0.35);">⚠ 판매취소 ${group.cancelled_count}건</span>` : ""}
                <strong>${formatKrw(group.subtotal_krw)}</strong>
              </div>
            </div>
            <button type="button" class="cv-modal-close" id="cvModalCloseBtn" aria-label="모달 닫기">✕ 닫기</button>
          </header>
          <div class="cv-modal-body">
            <div class="cv-photo-grid">${cardsHtml}</div>
          </div>
        </div>
      </div>
    `;

    host.querySelector("#cvModalCloseBtn")?.addEventListener("click", closeBuyerModal);
    host.querySelector("#cvModalBackdrop")?.addEventListener("click", (e) => {
      if (e.target && e.target.id === "cvModalBackdrop") {
        closeBuyerModal();
      }
    });
    host.querySelectorAll("[data-cv-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        handleToggle(btn.dataset.store || "", btn.dataset.key || "", btn.dataset.next === "1");
      });
    });
    host.querySelectorAll("[data-cv-photo]").forEach((box) => {
      box.addEventListener("click", () => {
        if (!lightbox) return;
        const item = findItem(box.dataset.store || "", box.dataset.key || "");
        if (!item) return;
        const urls = photoOrigUrls(item, client);
        if (urls.length) {
          lightbox.open(urls, item.title || "상품 사진", 0);
        }
      });
    });
  }

  function render() {
    if (!container) return;
    const scopeItems = dateFilteredItems();
    const activeScopeItems = scopeItems.filter(
      (x) =>
        !(
          x.cancelled ||
          x.is_cancelled ||
          x.sale_cancelled ||
          String(x.status || "").toUpperCase() === "CANCELLED" ||
          String(x.display_stage || "").toLowerCase() === "cancelled"
        ),
    );
    const total = activeScopeItems.length;
    const done = activeScopeItems.filter((x) => x.display_stage === "done").length;
    const ready = activeScopeItems.filter((x) => x.display_stage === "ready").length;
    const waiting = activeScopeItems.filter((x) => x.display_stage === "waiting_nn").length;
    const pct = total > 0 ? Math.round((done / total) * 100) : 0;
    const doneKrw = activeScopeItems
      .filter((x) => x.display_stage === "done")
      .reduce((acc, x) => acc + Number(x.sold_price_krw || 0), 0);
    const pendingKrw = activeScopeItems
      .filter((x) => x.display_stage !== "done")
      .reduce((acc, x) => acc + Number(x.sold_price_krw || 0), 0);

    const groups = buildBuyerGroupsFromItems(scopeItems);

    const visibleGroups =
      state.statusFilter === "pending" ? groups.filter((g) => !g.all_done) : groups;
    const listHtml = state.loading && !state.data
      ? `<div class="cv-empty">구매자별 통합 데이터를 불러오는 중...</div>`
      : !visibleGroups.length
        ? `<div class="cv-empty">${state.statusFilter === "pending" ? "미완료 구매자가 없습니다. 모두 픽업 완료!" : "조건에 맞는 구매자별 통합 픽업 상품이 없습니다."}</div>`
        : `<div class="cv-buyer-list">${visibleGroups
            .map((g) => {
              const previewThumbs = g.items
                .slice(0, 3)
                .map((it) => {
                  const u = photoThumbUrl(it, client);
                  if (!u) return "";
                  return `<img class="cv-mini-thumb ${it.display_stage === "done" ? "done" : ""}" src="${escapeHtml(u)}" alt="" loading="lazy" decoding="async" />`;
                })
                .filter(Boolean)
                .join("");

              return `
                <button type="button" class="cv-buyer-row ${g.all_done ? "all-done" : ""}" data-cv-open-buyer="${escapeHtml(g.buyer_nickname)}">
                  <div class="cv-buyer-left">
                    <div class="cv-buyer-top">
                      <span class="cv-buyer-name">👤 ${escapeHtml(g.buyer_nickname)}</span>
                      <span class="cv-count-badge ${g.all_done ? "done" : ""}">
                        ${g.all_done ? `✓ ${g.done_count}/${g.active_count}벌 완료` : `완료 ${g.done_count} / 총 ${g.active_count}벌`}
                      </span>
                      ${g.cancelled_count > 0 ? `<span class="cv-stage-pill" style="background:rgba(244,63,94,0.16);color:#fb7185;border:1px solid rgba(244,63,94,0.35);">⚠ 판매취소 ${g.cancelled_count}건</span>` : ""}
                    </div>
                    <div class="cv-buyer-sub">
                      ${g.damine_count ? `<span class="cv-store-tag damine">다미네 ${g.damine_count}</span>` : ""}
                      ${g.nn_count ? `<span class="cv-store-tag ninety_nine">나인티 ${g.nn_count}</span>` : ""}
                      ${g.waiting_nn_count ? `<span class="cv-stage-pill waiting">⏳ 나인티 대기 ${g.waiting_nn_count}</span>` : ""}
                      <strong>${formatKrw(g.subtotal_krw)}</strong>
                    </div>
                  </div>
                  <div class="cv-buyer-right">
                    ${previewThumbs ? `<div class="cv-mini-thumbs">${previewThumbs}</div>` : ""}
                    <span class="cv-open-caret" aria-hidden="true">▸</span>
                  </div>
                </button>
              `;
            })
            .join("")}</div>`;

    container.innerHTML = `
      <div class="cv-wrap">
        <div class="cv-toolbar">
          <div class="store-tabs" aria-label="완료 필터">
            <button type="button" class="store-tab ${state.statusFilter === "all" ? "active" : ""}" data-cv-status="all">전체 (${groups.length})</button>
            <button type="button" class="store-tab ${state.statusFilter === "pending" ? "active" : ""}" data-cv-status="pending">미완료 (${groups.filter((g) => !g.all_done).length})</button>
          </div>
          <select id="cvPeriodSelect" class="select" style="width:auto;min-width:96px;">
            <option value="today" ${state.period === "today" ? "selected" : ""}>오늘</option>
            <option value="3d" ${state.period === "3d" ? "selected" : ""}>최근 3일</option>
            <option value="7d" ${state.period === "7d" ? "selected" : ""}>최근 7일</option>
            <option value="30d" ${state.period === "30d" ? "selected" : ""}>최근 30일</option>
          </select>
          <input id="cvSearchInput" class="input" style="flex:1;min-width:160px;" placeholder="구매자 · 상품명 · 브랜드 검색..." value="${escapeHtml(state.search)}" />
        </div>

        ${renderDateStripHtml()}

        <div class="grid-kpi">
          <div class="kpi-tile"><div class="kpi-label">전체 판매완료</div><div class="kpi-val">${total}</div></div>
          <div class="kpi-tile"><div class="kpi-label">픽업 가능</div><div class="kpi-val" style="color:var(--accent-emerald);">${ready}</div></div>
          <div class="kpi-tile"><div class="kpi-label">나인티 대기</div><div class="kpi-val" style="color:var(--accent-amber);">${waiting}</div></div>
          <div class="kpi-tile"><div class="kpi-label">픽업 완료</div><div class="kpi-val">${done}</div></div>
        </div>

        <div class="pickup-progress-wrap">
          <div class="pickup-progress-meta">
            <span>진행률 ${pct}% (완료 ${done} / 총 ${total}벌 · 구매자 ${groups.length}명)</span>
            <span class="pickup-amount-meta">대기 ${formatKrw(pendingKrw)} · 완료 ${formatKrw(doneKrw)}</span>
          </div>
          <div class="pickup-progress-track">
            <div class="pickup-progress-fill animated-stripe" style="width:${pct}%;"></div>
          </div>
        </div>

        ${listHtml}
      </div>
    `;

    bindEvents();
    renderModal();
  }

  function findItem(sourceStore, itemKey) {
    return allItems().find(
      (it) => String(it.source_store || "") === sourceStore && String(it.item_key || "") === itemKey,
    );
  }

  async function handleToggle(sourceStore, itemKey, nextPicked) {
    const busyId = `${sourceStore}:${itemKey}`;
    if (state.busyKeys.has(busyId)) return;
    state.busyKeys.add(busyId);
    renderModal();
    try {
      await client.apiFetch("/api/consolidated/toggle", {
        method: "POST",
        body: JSON.stringify({
          source_store: sourceStore,
          item_key: itemKey,
          picked_up: Boolean(nextPicked),
        }),
      });
      client.invalidateCache("/api/consolidated/");
      if (sourceStore === "damine") {
        client.invalidateCache("/api/stores/damine/pickup");
      } else {
        client.invalidateCache("/api/stores/ninety_nine/pickup");
      }
      await load({ force: true });
      if (typeof showToast === "function") {
        showToast(nextPicked ? "픽업 완료 처리되었습니다." : "픽업 완료가 취소되었습니다.");
      }
    } catch (err) {
      if (typeof showToast === "function") {
        showToast(err?.message || "픽업 처리에 실패했습니다.", "error");
      }
      await load({ force: true });
    } finally {
      state.busyKeys.delete(busyId);
      render();
    }
  }

  function bindEvents() {
    container.querySelectorAll("[data-cv-status]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.statusFilter = btn.dataset.cvStatus === "pending" ? "pending" : "all";
        render();
      });
    });

    const periodEl = container.querySelector("#cvPeriodSelect");
    if (periodEl) {
      periodEl.addEventListener("change", () => {
        state.period = periodEl.value || "7d";
        state.selectedDate = "";
        state.customDate = "";
        state.openBuyer = null;
        void load({ force: true });
      });
    }

    const searchEl = container.querySelector("#cvSearchInput");
    if (searchEl) {
      searchEl.addEventListener("input", () => {
        state.search = searchEl.value || "";
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => {
          const pos = searchEl.selectionStart;
          render();
          const nextInput = container.querySelector("#cvSearchInput");
          if (nextInput) {
            nextInput.focus();
            if (typeof pos === "number") {
              try {
                nextInput.setSelectionRange(pos, pos);
              } catch (_) {}
            }
          }
        }, 120);
      });
    }

    container.querySelectorAll("[data-cv-date]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const picked = btn.dataset.cvDate || "";
        if (state.customDate) {
          if (!picked) {
            state.customDate = "";
            state.selectedDate = "";
            void load({ force: true });
          }
          return;
        }
        state.selectedDate = state.selectedDate === picked ? "" : picked;
        render();
      });
    });

    container.querySelector("#cvDateResetBtn")?.addEventListener("click", () => {
      const hadCustom = Boolean(state.customDate);
      state.selectedDate = "";
      state.customDate = "";
      if (hadCustom) void load({ force: true });
      else render();
    });

    container.querySelector("#cvCustomDateInput")?.addEventListener("change", (e) => {
      const val = String(e.target.value || "").trim();
      if (!val) return;
      state.customDate = val;
      state.selectedDate = val;
      void load({ force: true });
    });

    container.querySelectorAll("[data-cv-open-buyer]").forEach((row) => {
      row.addEventListener("click", () => {
        const buyer = row.dataset.cvOpenBuyer || "";
        if (!buyer) return;
        state.openBuyer = buyer;
        renderModal();
      });
    });
  }

  async function load({ force = false, signal = null } = {}) {
    if (state.abortCtrl) {
      try {
        state.abortCtrl.abort();
      } catch (_) {}
    }
    const ctrl = new AbortController();
    state.abortCtrl = ctrl;
    const activeSignal = signal || ctrl.signal;

    const params = new URLSearchParams({ period: state.period });
    if (state.customDate) params.set("date", state.customDate);
    const url = `/api/consolidated/buyer-view?${params.toString()}`;
    state.loading = true;
    if (!state.data) render();

    try {
      const data = force
        ? await client.apiFetch(url, { signal: activeSignal })
        : await client.apiFetchCached(url, { signal: activeSignal, ttlMs: 4000 });
      if (activeSignal.aborted) return;
      state.data = data;
      state.loading = false;
      render();
    } catch (err) {
      if (err?.name === "AbortError" || activeSignal.aborted) return;
      state.loading = false;
      if (typeof showToast === "function") {
        showToast(err?.message || "통합보기를 불러오지 못했습니다.", "error");
      }
      render();
    }
  }

  return {
    load,
    render,
    closeModal: closeBuyerModal,
    refresh: () => load({ force: true }),
    getState: () => ({ ...state }),
  };
}
