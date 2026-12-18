/**
 * Store Pickup Floor App v4.1 — KST date helpers, date-chip strip, and date-scoped filtering.
 */
import { escapeHtml } from "/shared/api.js?v=340";
import { hooks, state } from "../core/context.js?v=340";

const KO_WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];

export function getKstTodayIso() {
  const now = new Date();
  const kstMs = now.getTime() + 9 * 60 * 60 * 1000;
  return new Date(kstMs).toISOString().slice(0, 10);
}

export function shiftIsoDate(iso, deltaDays) {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return dt.toISOString().slice(0, 10);
}

export function getWeekdayIndex(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay();
}

export function formatKoreanDateLabel(iso) {
  if (!iso || iso.length < 10) return "";
  const [, m, d] = iso.split("-").map(Number);
  const wd = KO_WEEKDAYS[getWeekdayIndex(iso)] || "";
  return `${m}월 ${d}일 (${wd})`;
}

export function getDateScopedItems() {
  if (!state.selectedDate) return state.items;
  return state.items.filter((it) => String(it.sold_at || "").slice(0, 10) === state.selectedDate);
}

function isCancelledItem(it) {
  return Boolean(
    it &&
      (it.cancelled ||
        it.is_cancelled ||
        it.sale_cancelled ||
        String(it.status || "").toUpperCase() === "CANCELLED" ||
        String(it.display_stage || "").toLowerCase() === "cancelled"),
  );
}

export function renderDateStrip() {
  const host = document.getElementById("dateStripCard");
  if (!host) return;
  const todayIso = getKstTodayIso();
  const countsByDate = new Map();
  for (const it of state.items) {
    const d = String(it.sold_at || "").slice(0, 10);
    if (!d || d.length !== 10) continue;
    const entry = countsByDate.get(d) || { total: 0, pending: 0, done: 0, cancelled: 0 };
    if (isCancelledItem(it)) {
      entry.cancelled += 1;
    } else {
      entry.total += 1;
      if (it.picked_up) entry.done += 1;
      else entry.pending += 1;
    }
    countsByDate.set(d, entry);
  }

  const todayStat = countsByDate.get(todayIso) || { total: 0, pending: 0, done: 0, cancelled: 0 };
  const hideEmptyToday = !state.customDate && todayStat.total === 0 && todayStat.cancelled === 0;
  if (hideEmptyToday && state.selectedDate === todayIso) {
    state.selectedDate = "";
  }

  const stripDays = state.period === "30d" ? 14 : state.period === "today" ? 7 : state.period === "3d" ? 7 : 7;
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

  const activeAll = state.items.filter((i) => !isCancelledItem(i));
  const totalAll = activeAll.length;
  const pendingAll = activeAll.filter((i) => !i.picked_up).length;
  const cancelledAll = state.items.length - totalAll;
  const periodNames = { today: "오늘", "3d": "최근 3일", "7d": "최근 7일", "30d": "최근 30일" };

  const selStat = state.selectedDate
    ? countsByDate.get(state.selectedDate) || { total: 0, pending: 0, done: 0, cancelled: 0 }
    : null;
  let summaryText = state.customDate
    ? `📅 ${formatKoreanDateLabel(state.customDate)} 지정 보기 · ${totalAll}건${cancelledAll > 0 ? ` · 취소 ${cancelledAll}건` : ""}`
    : state.selectedDate && selStat
      ? `📅 ${formatKoreanDateLabel(state.selectedDate)} · 대기 ${selStat.pending}건 / 전체 ${selStat.total}건${selStat.cancelled > 0 ? ` · 취소 ${selStat.cancelled}건` : ""}`
      : `📅 ${periodNames[state.period] || "전체"} 날짜별 보기 · 대기 ${pendingAll}건${cancelledAll > 0 ? ` · 취소 ${cancelledAll}건` : ""}`;

  const allPillHtml = state.customDate
    ? ""
    : `<button type="button" class="date-pill ${!state.selectedDate ? "active" : ""}" data-date="">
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
        stat.pending > 0
          ? `대기 ${stat.pending}`
          : stat.total > 0
            ? `✓ ${stat.done}`
            : "—";
      return `<button type="button" class="${cls}" data-date="${escapeHtml(iso)}" title="${escapeHtml(formatKoreanDateLabel(iso))}">
        <span class="date-pill-top">${isToday ? '<span class="date-pill-today-dot"></span>오늘' : escapeHtml(wdLabel)}</span>
        <span class="date-pill-day">${showMonth ? `<span class="date-pill-month">${mNum}/</span>` : ""}${dNum}</span>
        <span class="date-pill-badge ${badgeCls}">${badgeTxt}</span>
      </button>`;
    })
    .join("");

  const todayBadgeHtml = hideEmptyToday
    ? `<span class="chip muted" title="오늘(${escapeHtml(todayIso)})은 아직 마감 전(0건)이라 날짜 목록에서 자동 숨김 처리되었습니다." style="font-size:11px;padding:3px 8px;">오늘 ${Number(todayIso.slice(5, 7))}/${Number(todayIso.slice(8, 10))} · 마감 전</span>`
    : "";

  host.innerHTML = `
    <div class="date-strip-head">
      <div class="date-strip-summary">${escapeHtml(summaryText)}</div>
      <div class="date-strip-actions">
        ${todayBadgeHtml}
        ${
          state.selectedDate || state.customDate
            ? `<button type="button" class="btn" id="dateResetBtn" title="전체보기" aria-label="전체보기" style="padding:3px 8px;font-size:11px;min-height:26px;">✕</button>`
            : ""
        }
        <label class="date-picker-label" title="원하는 날짜 직접 선택">
          <span>📆 날짜 지정</span>
          <input id="customDateInput" type="date" value="${escapeHtml(state.customDate || state.selectedDate || todayIso)}" max="${escapeHtml(todayIso)}" />
        </label>
      </div>
    </div>
    <div class="date-strip-track" role="tablist" aria-label="날짜 선택">
      ${allPillHtml}
      ${dayPillsHtml}
    </div>
  `;

  host.querySelectorAll(".date-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const picked = btn.dataset.date || "";
      if (state.customDate) {
        if (!picked) {
          state.customDate = "";
          state.selectedDate = "";
          void hooks.loadPickup();
        }
        return;
      }
      state.selectedDate = state.selectedDate === picked ? "" : picked;
      hooks.renderList();
    });
  });

  host.querySelector("#dateResetBtn")?.addEventListener("click", () => {
    const hadCustom = Boolean(state.customDate);
    state.selectedDate = "";
    state.customDate = "";
    if (hadCustom) void hooks.loadPickup();
    else hooks.renderList();
  });

  host.querySelector("#customDateInput")?.addEventListener("change", (e) => {
    const val = String(e.target.value || "").trim();
    if (!val) return;
    state.customDate = val;
    state.selectedDate = val;
    void hooks.loadPickup();
  });
}

