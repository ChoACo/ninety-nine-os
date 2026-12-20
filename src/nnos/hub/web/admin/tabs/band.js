/**
 * Admin Command Center v3 — Naver Band management tab.
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js?v=341";
import { showToast } from "/shared/hud.js";
import { client, hud, lightbox, sheet, state, storeLabel, toastHost } from "../core/context.js?v=341";
import { renderJobCardHtml, updateLiveBandJob, updateMobileNavIndicators } from "../core/live_ops.js?v=341";

let bandLastStore = "";
let bandDisplayLimit = 60;

export function openBandDetailSheet(p, { onResolved } = {}) {
  if (!p) return;
  const urls = photoOrigUrls(p, client);
  const galleryHtml = urls.length
    ? `<div class="pickup-gallery-strip">${urls
        .map(
          (u, i) => `<button type="button" class="sheet-gallery-thumb" data-gidx="${i}">
            <img src="${escapeHtml(u)}" alt="" referrerpolicy="no-referrer" loading="lazy" />
          </button>`,
        )
        .join("")}</div>`
    : `<div style="padding:18px;text-align:center;color:rgb(var(--theme-muted));background:rgb(var(--theme-surface));border-radius:12px;">등록된 사진이 없습니다.</div>`;
  const priceVal = p.sold_price_krw ?? p.listed_price_krw ?? p.list_price_krw;
  const buyer = String(p.buyer_nickname || p.buyer_name || "").trim();
  const postUrl = String(p.post_url || p.remote_url || "").trim();
  const isUnconfirmed = String(p.post_status || "").toUpperCase() === "BID_CANDIDATE";
  const bodyHtml = `
    <div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">가격</span><div style="font-weight:800;margin-top:2px;">${formatKrw(priceVal)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">상태</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(isUnconfirmed ? "낙찰 미확인 (@멘션 없음)" : p.post_status || p.rotation_status || state.bandSubTab)}</div></div>
        ${buyer ? `<div><span style="color:rgb(var(--theme-muted));">${isUnconfirmed ? "추출 닉네임" : "구매자"}</span><div style="font-weight:800;margin-top:2px;">${isUnconfirmed ? escapeHtml(buyer) : `@${escapeHtml(buyer)}`}</div></div>` : ""}
        ${p.account_id ? `<div><span style="color:rgb(var(--theme-muted));">계정</span><div style="font-weight:700;margin-top:2px;">${p.account_id === "slot2" ? "계정 2" : "계정 1"}</div></div>` : ""}
        ${p.sku_code ? `<div><span style="color:rgb(var(--theme-muted));">1:1 연결 SKU</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(p.sku_code)}</div></div>` : `<div><span style="color:rgb(var(--theme-muted));">원장 1:1 대조</span><div style="font-weight:700;margin-top:2px;color:var(--accent-amber);">⚠ 미매칭 확인필요</div></div>`}
        ${p.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.brand)}</div></div>` : ""}
        ${p.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.size)}</div></div>` : ""}
      </div>
      ${p.comments_summary ? `<div class="kpi-tile" style="font-size:12px;"><div style="color:rgb(var(--theme-muted));margin-bottom:4px;">댓글 요약</div><div>${escapeHtml(p.comments_summary)}</div></div>` : ""}
      ${
        isUnconfirmed
          ? `<div class="kpi-tile" style="display:flex;flex-direction:column;gap:8px;font-size:12px;border:1px solid rgba(var(--theme-warn,245,158,11),0.4);">
              <div style="font-weight:700;color:rgb(var(--theme-warn,245,158,11));">⚠ @멘션 없는 과거 댓글 — 밴드에 댓글을 달지 않고 원장으로만 이관합니다</div>
              <label style="display:flex;flex-direction:column;gap:4px;">
                <span style="color:rgb(var(--theme-muted));">구매자 닉네임 (분류용 필수)</span>
                <input id="bandUnconfirmedNick" class="input" value="${escapeHtml(buyer)}" placeholder="댓글 작성자 닉네임 입력" />
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;">
                <span style="color:rgb(var(--theme-muted));">낙찰가 (원)</span>
                <input id="bandUnconfirmedPrice" class="input" type="number" min="0" step="1000" value="${Number(priceVal || 0)}" />
              </label>
            </div>`
          : ""
      }
    </div>
  `;
  const footerHtml = isUnconfirmed
    ? `
      <button type="button" id="bandUnconfirmedConfirmBtn" class="btn btn-primary" style="flex:1;">✓ 낙찰 원장확정 (댓글X)</button>
      <button type="button" id="bandUnconfirmedCancelBtn" class="btn btn-danger">✕ 취소(미판매)</button>
      ${postUrl ? `<a class="btn" href="${escapeHtml(postUrl)}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;">원글 ↗</a>` : ""}
    `
    : `
      ${urls.length ? `<button type="button" id="bandSheetZoomBtn" class="btn btn-primary" style="flex:1;">🔍 사진 확대 (${urls.length})</button>` : ""}
      ${postUrl ? `<a class="btn" href="${escapeHtml(postUrl)}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;">밴드 원글 ↗</a>` : ""}
    `;
  sheet.open({
    title: p.title || p.band_pid || "밴드 게시물",
    subtitle: `${storeLabel(state.activeStore)} · ${p.sku_code ? `SKU ${p.sku_code}` : "밴드 게시물"}`,
    html: bodyHtml,
    footerHtml,
    onMount: ({ bodyEl, footerEl }) => {
      bodyEl.querySelectorAll(".sheet-gallery-thumb").forEach((b) => {
        b.addEventListener("click", () => lightbox.open(urls, p.title || "밴드 사진", Number(b.dataset.gidx || 0)));
      });
      footerEl.querySelector("#bandSheetZoomBtn")?.addEventListener("click", () => {
        lightbox.open(urls, p.title || "밴드 사진", 0);
      });
      const submitResolve = async (action) => {
        const sid = encodeURIComponent(state.activeStore);
        const pid = encodeURIComponent(String(p.band_pid || ""));
        const nick = String(bodyEl.querySelector("#bandUnconfirmedNick")?.value || "").trim();
        const priceNum = Number(bodyEl.querySelector("#bandUnconfirmedPrice")?.value || 0);
        if (action === "confirm" && !nick) {
          showToast(toastHost, "구매자 닉네임을 입력해 주세요.", "error");
          return;
        }
        try {
          await client.apiFetch(`/api/stores/${sid}/band/unconfirmed/${pid}/resolve`, {
            method: "POST",
            body: JSON.stringify({
              action,
              buyer_nickname: nick,
              sold_price_krw: priceNum > 0 ? priceNum : null,
            }),
          });
          sheet.close();
          showToast(
            toastHost,
            action === "confirm"
              ? `✓ ${nick}님 낙찰 원장 이관 완료 (밴드 댓글 미작성)`
              : "미판매 취소 처리했습니다.",
          );
          if (typeof onResolved === "function") await onResolved();
        } catch (err) {
          showToast(toastHost, `처리 실패: ${err?.message || err}`, "error");
        }
      };
      footerEl.querySelector("#bandUnconfirmedConfirmBtn")?.addEventListener("click", () => void submitResolve("confirm"));
      footerEl.querySelector("#bandUnconfirmedCancelBtn")?.addEventListener("click", () => void submitResolve("cancel"));
    },
  });
}

function getFilteredList(data) {
  const rawList =
    state.bandSubTab === "scheduled"
      ? data.scheduled_queue || []
      : state.bandSubTab === "unconfirmed"
        ? data.unconfirmed_posts || []
        : state.bandSubTab === "sold"
          ? data.sold_posts || []
          : data.active_posts || [];
  const q = state.bandQuery.trim().toLowerCase();
  return q
    ? rawList.filter((p) =>
        `${p.title || ""} ${p.brand || ""} ${p.buyer_nickname || p.buyer_name || ""} ${p.sku_code || ""}`
          .toLowerCase()
          .includes(q),
      )
    : rawList;
}

function buildBandListHtml(list) {
  const visible = list.slice(0, bandDisplayLimit);
  const remaining = Math.max(0, list.length - visible.length);
  const cardsHtml =
    visible
      .map((p, idx) => {
        const thumb = photoThumbUrl(p, client);
        const priceVal =
          state.bandSubTab === "sold" || state.bandSubTab === "unconfirmed"
            ? (p.sold_price_krw ?? p.list_price_krw)
            : state.bandSubTab === "scheduled"
              ? p.listed_price_krw
              : p.list_price_krw;
        const tsRaw =
          state.bandSubTab === "sold"
            ? p.sold_at
            : state.bandSubTab === "scheduled"
              ? p.scheduled_at
              : p.posted_at;
        const buyer = String(p.buyer_nickname || p.buyer_name || "").trim();
        const unconfirmedActions =
          state.bandSubTab === "unconfirmed"
            ? `<div style="display:flex;gap:6px;margin-top:6px;">
                <button type="button" class="btn btn-primary band-unconf-confirm" data-idx="${idx}" style="padding:3px 8px;font-size:11px;">✓ 낙찰</button>
                <button type="button" class="btn btn-danger band-unconf-cancel" data-idx="${idx}" style="padding:3px 8px;font-size:11px;">✕ 취소</button>
              </div>`
            : "";
        return `<div class="admin-item-card band-detail-card" data-idx="${idx}" style="cursor:pointer;">
          <button type="button" class="band-photo-btn" data-idx="${idx}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;">
            ${thumb ? `<img class="admin-item-thumb" src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" />` : `<div class="admin-item-thumb-empty">📢</div>`}
          </button>
          <div class="admin-item-body">
            <div class="admin-item-title">${escapeHtml(p.title || p.band_pid || "")}</div>
            <div class="admin-item-meta">${formatKrw(priceVal)}${buyer ? ` · ${state.bandSubTab === "unconfirmed" ? `닉네임 ${escapeHtml(buyer)}` : `@${escapeHtml(buyer)}`}` : state.bandSubTab === "unconfirmed" ? " · 닉네임 확인필요" : ""}${tsRaw ? ` · ${escapeHtml(String(tsRaw).replace("T", " ").slice(5, 16))}` : ""} ${p.sku_code ? `· <span class="chip sky" style="padding:1px 6px;font-size:10px;">SKU ${escapeHtml(p.sku_code)}</span>` : `· <span class="chip warn" style="padding:1px 6px;font-size:10px;">⚠ 1:1 대조필요</span>`}</div>
            ${unconfirmedActions}
          </div>
        </div>`;
      })
      .join("") || `<div style="color:rgb(var(--theme-muted));">표시할 밴드 게시물이 없습니다.</div>`;

  const moreBtnHtml =
    remaining > 0
      ? `<div style="display:flex;justify-content:center;margin-top:12px;">
          <button type="button" class="btn" id="bandLoadMoreBtn">더보기 (${visible.length}/${list.length}건 · +${Math.min(60, remaining)}건)</button>
        </div>`
      : "";
  return `<div class="admin-item-grid">${cardsHtml}</div>${moreBtnHtml}`;
}

function bindBandListEvents(listHost, list, sid, refreshBandView) {
  listHost.querySelectorAll(".band-photo-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const p = list[Number(btn.dataset.idx)];
      const urls = photoOrigUrls(p, client);
      if (urls.length) lightbox.open(urls, p?.title || "밴드 사진");
    });
  });
  listHost.querySelectorAll(".band-detail-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      openBandDetailSheet(list[Number(card.dataset.idx)], { onResolved: refreshBandView });
    });
  });
  listHost.querySelectorAll(".band-unconf-confirm").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const p = list[Number(btn.dataset.idx)];
      if (!p) return;
      const nick = String(p.buyer_nickname || p.buyer_name || "").trim();
      if (!nick) {
        openBandDetailSheet(p, { onResolved: refreshBandView });
        return;
      }
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${sid}/band/unconfirmed/${encodeURIComponent(String(p.band_pid || ""))}/resolve`, {
          method: "POST",
          body: JSON.stringify({
            action: "confirm",
            buyer_nickname: nick,
            sold_price_krw: p.sold_price_krw ?? p.list_price_krw ?? null,
          }),
        });
        showToast(toastHost, `✓ ${nick}님 낙찰 원장 이관 완료 (댓글 미작성)`);
        await refreshBandView();
      } catch (err) {
        showToast(toastHost, `낙찰 확정 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });
  listHost.querySelectorAll(".band-unconf-cancel").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const p = list[Number(btn.dataset.idx)];
      if (!p) return;
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${sid}/band/unconfirmed/${encodeURIComponent(String(p.band_pid || ""))}/resolve`, {
          method: "POST",
          body: JSON.stringify({ action: "cancel" }),
        });
        showToast(toastHost, "미판매 취소 처리했습니다.");
        await refreshBandView();
      } catch (err) {
        showToast(toastHost, `취소 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });
  listHost.querySelector("#bandLoadMoreBtn")?.addEventListener("click", () => {
    bandDisplayLimit += 60;
    listHost.innerHTML = buildBandListHtml(list);
    bindBandListEvents(listHost, list, sid, refreshBandView);
  });
}

export async function renderBandView(signal) {
  const host = document.getElementById("view-band");
  const curStore = state.activeStore;
  if (bandLastStore && bandLastStore !== curStore) {
    state.bandQuery = "";
    bandDisplayLimit = 60;
  }
  bandLastStore = curStore;
  const sid = encodeURIComponent(curStore);
  const url = `/api/stores/${sid}/band/overview`;
  const [data, reviewQueue] = await Promise.all([
    client.apiFetchCached(url, signal ? { signal } : {}),
    curStore === "damine"
      ? client.apiFetchCached(`/api/stores/${sid}/band/winner-mention/review-queue`, signal ? { signal } : {}).catch(() => null)
      : Promise.resolve(null),
  ]);

  if (String(data?.status || "").toLowerCase() === "warming") {
    client.invalidateCache?.(url);
    if (host && !host.dataset.bandReadyOnce) {
      host.innerHTML = `<div class="card"><div class="card-title"><span>네이버밴드 현황</span></div><div style="padding:18px;font-size:12px;color:rgb(var(--theme-muted));">밴드 데이터를 예열 중입니다. 잠시 후 자동 갱신됩니다...</div></div>`;
    }
    if (state.bandWarmTimer) window.clearTimeout(state.bandWarmTimer);
    state.bandWarmTimer = window.setTimeout(() => {
      state.bandWarmTimer = null;
      if (state.activeTab === "band" && !document.hidden) void renderBandView();
    }, 1200);
    return;
  }
  if (state.bandWarmTimer) {
    window.clearTimeout(state.bandWarmTimer);
    state.bandWarmTimer = null;
  }
  if (host) host.dataset.bandReadyOnce = "1";

  const accts = data.accounts || [];
  const dm = data.damine_closing || {};
  const counts = data.counts || {};
  if (data.scan_job) state.bandScanJob = data.scan_job;
  updateMobileNavIndicators({
    bandScanRunning: String(state.bandScanJob?.status || "").toUpperCase() === "RUNNING",
  });

  const list = getFilteredList(data);
  const statusKo =
    { IDLE: "대기 중", RUNNING: "실행 중", SUCCEEDED: "정상 완료", FAILED: "오류", SKIPPED: "건너뜀" }[
      String(dm.last_status || "").toUpperCase()
    ] || (dm.last_status || "대기 중");
  const dmLast = dm.last_succeeded_at
    ? `최근 완료: ${String(dm.last_succeeded_at).replace("T", " ").slice(5, 16)} (${statusKo})`
    : `상태: ${statusKo}`;

  const cp2105 = Array.isArray(dm.checkpoints)
    ? dm.checkpoints.find((c) => c.task_key === "damine_winner_mention_2105")
    : null;
  const cp2105Detail = cp2105?.detail || {};
  const mentionSummaryHtml =
    dm.is_damine && cp2105?.planned_date
      ? `<div style="font-size:11px;color:rgb(var(--theme-muted));margin-top:4px;">21:05 멘션(${escapeHtml(cp2105.planned_date)}): 스캔 ${Number(cp2105Detail.scanned_today_posts || 0)} · 멘션 ${Number(cp2105Detail.posted || 0)} · 검수 ${Number(cp2105Detail.queued_review || 0)} · 실패 ${Number(cp2105Detail.failed || 0)}${Number(cp2105Detail.tie_count || 0) > 0 ? ` · 동가 선착순 ${Number(cp2105Detail.tie_count)}건` : ""}</div>`
      : "";

  const damineControlsHtml = dm.is_damine
    ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;">
        <button type="button" class="btn btn-sm" id="bandPermCloseBtn">🔒 댓글 닫기</button>
        <button type="button" class="btn btn-sm" id="bandPermOpenBtn">🔓 댓글 열기</button>
        <button type="button" class="btn btn-sm btn-primary" id="bandRun2105Btn">📣 21:05 멘션 실행</button>
      </div>`
    : "";

  const pendingReviews = Array.isArray(reviewQueue?.items) ? reviewQueue.items : [];
  const reviewQueueHtml =
    dm.is_damine && pendingReviews.length > 0
      ? `<div class="kpi-tile" style="margin-bottom:10px;border:1px solid rgba(var(--theme-warn,245,158,11),0.45);">
          <div style="font-weight:800;font-size:12px;margin-bottom:6px;">⚠ 21:05 수동 낙찰 검수함 (${pendingReviews.length}건)</div>
          <div style="display:flex;flex-direction:column;gap:6px;">
            ${pendingReviews
              .slice(0, 8)
              .map(
                (rv) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;border-top:1px solid rgb(var(--theme-line));padding-top:6px;">
                  <div>
                    <div style="font-weight:700;">${escapeHtml(rv.title || rv.post_url || rv.review_id)}</div>
                    <div style="font-size:11px;color:rgb(var(--theme-muted));">${escapeHtml(rv.review_reason || "")} · 추천 @${escapeHtml(rv.suggested_buyer || "-")} (${formatKrw(rv.suggested_price_krw || 0)})</div>
                  </div>
                  <div style="display:flex;gap:4px;">
                    ${rv.suggested_buyer ? `<button type="button" class="btn btn-sm btn-primary band-rv-post" data-id="${escapeHtml(rv.review_id)}" data-buyer="${escapeHtml(rv.suggested_buyer)}" data-price="${Number(rv.suggested_price_krw || 0)}">✓ @멘션 확정</button>` : ""}
                    <button type="button" class="btn btn-sm btn-danger band-rv-dismiss" data-id="${escapeHtml(rv.review_id)}">무시</button>
                  </div>
                </div>`,
              )
              .join("")}
          </div>
        </div>`
      : "";

  host.innerHTML = `
    <div class="card">
      <div class="card-title">
        <span>네이버밴드 현황</span>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn btn-primary" id="bandScanQuickBtn">🔍 3일 증분 스캔</button>
          <button type="button" class="btn" id="bandScanFullBtn">📋 30일 전체 스캔</button>
        </div>
      </div>
      <div id="bandJobHost">${renderJobCardHtml(state.bandScanJob, "🔍 밴드 동기화 작업")}</div>
      <div class="damine-closing-card ${dm.lockout_active ? "lockout" : ""}">
        <div style="flex:1;">
          <div style="font-weight:800;font-size:12px;">${escapeHtml(dm.window_label || (curStore === "damine" ? "다미네 21:00 마감 / 자동 재오픈 (22:00 비상 열기)" : "상시 운영 (나인티나인)"))}</div>
          <div class="kpi-meta">${escapeHtml(dmLast)}</div>
          ${mentionSummaryHtml}
          ${damineControlsHtml}
        </div>
        <span class="chip ${dm.lockout_active ? "rose" : "emerald"}">${dm.lockout_active ? "🔒 락아웃 보호 중" : dm.is_damine ? "✓ 정상 대기" : "✓ 정상 가동"}</span>
      </div>
      ${reviewQueueHtml}
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;align-items:center;">
        ${accts
          .map(
            (a) => `<span class="chip ${a.connected ? "emerald" : "rose"}">${escapeHtml(a.label)}: ${escapeHtml(a.status)}</span>`,
          )
          .join("")}
        <span class="chip sky">v3 규칙: @멘션 절대 낙찰 · 동가 선착순 · 다미네 외 전원 고객</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px;">
        <div class="store-tabs">
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "active" ? "active" : ""}" data-sub="active">게시중 (${counts.active || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "unconfirmed" ? "active" : ""}" data-sub="unconfirmed">낙찰 미확인 (${counts.unconfirmed || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "scheduled" ? "active" : ""}" data-sub="scheduled">예약 대기 (${counts.scheduled || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "sold" ? "active" : ""}" data-sub="sold">판매확정 (${counts.sold_14d || 0})</button>
        </div>
        <input id="bandSearchInput" class="input" style="flex:1;min-width:140px;" placeholder="게시물 · 브랜드 · 구매자 검색..." value="${escapeHtml(state.bandQuery)}" />
      </div>
      ${
        state.bandSubTab === "unconfirmed"
          ? `<div class="kpi-tile" style="font-size:12px;margin-bottom:10px;border:1px solid rgba(var(--theme-warn,245,158,11),0.35);">오늘 이전 게시물 중 <strong>@멘션 없이 마지막 댓글</strong>이 있는 항목입니다. <strong>낙찰</strong> 시 밴드 댓글을 달지 않고 서버 원장으로만 이관되며, 추출된 닉네임 기준으로 분류됩니다.</div>`
          : ""
      }
      <div id="bandListHost">${buildBandListHtml(list)}</div>
    </div>
  `;

  const listHost = document.getElementById("bandListHost");
  const refreshBandView = async () => {
    client.invalidateCache?.(`/api/stores/${sid}/band/overview`);
    client.invalidateCache?.(`/api/stores/${sid}/band/winner-mention/review-queue`);
    await renderBandView();
  };
  if (listHost) bindBandListEvents(listHost, list, sid, refreshBandView);

  host.querySelectorAll(".band-sub-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.bandSubTab = btn.dataset.sub;
      bandDisplayLimit = 60;
      void renderBandView();
    });
  });

  const bandSearchEl = document.getElementById("bandSearchInput");
  if (bandSearchEl) {
    let bandSearchTimer = null;
    const applySearch = () => {
      bandDisplayLimit = 60;
      const filtered = getFilteredList(data);
      if (listHost) {
        listHost.innerHTML = buildBandListHtml(filtered);
        bindBandListEvents(listHost, filtered, sid, refreshBandView);
      }
    };
    bandSearchEl.addEventListener("input", (e) => {
      state.bandQuery = e.target.value;
      clearTimeout(bandSearchTimer);
      bandSearchTimer = setTimeout(applySearch, 180);
    });
    bandSearchEl.addEventListener("change", (e) => {
      state.bandQuery = e.target.value;
      applySearch();
    });
  }

  const setPermission = async (targetLabel, btn) => {
    if (!window.confirm(`다미네 밴드 댓글 권한을 '${targetLabel}'(으)로 변경할까요?`)) return;
    if (btn) btn.disabled = true;
    try {
      await client.apiFetch(`/api/stores/${sid}/band/permission`, {
        method: "POST",
        body: JSON.stringify({ target_label: targetLabel }),
      });
      showToast(toastHost, `댓글 권한을 '${targetLabel}'(으)로 변경했습니다.`, "success");
      await refreshBandView();
    } catch (err) {
      showToast(toastHost, `권한 변경 실패: ${err?.message || err}`, "error");
      if (btn) btn.disabled = false;
    }
  };
  document.getElementById("bandPermCloseBtn")?.addEventListener("click", (e) => void setPermission("리더와 공동리더", e.currentTarget));
  document.getElementById("bandPermOpenBtn")?.addEventListener("click", (e) => void setPermission("모든 멤버", e.currentTarget));
  document.getElementById("bandRun2105Btn")?.addEventListener("click", async (e) => {
    if (!window.confirm("다미네 21:05 낙찰 멘션 스캔을 지금 실행할까요?")) return;
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/band/winner-mention/auto-close`, {
        method: "POST",
        body: JSON.stringify({ dry_run: false }),
      });
      showToast(toastHost, `멘션 완료: 등록 ${res?.posted || 0}건 · 검수 ${res?.queued_review || 0}건 · 실패 ${res?.failed || 0}건`, "success");
      await refreshBandView();
    } catch (err) {
      showToast(toastHost, `멘션 실행 실패: ${err?.message || err}`, "error");
      btn.disabled = false;
    }
  });

  host.querySelectorAll(".band-rv-post").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${sid}/band/winner-mention/review-queue/${encodeURIComponent(btn.dataset.id)}/resolve`, {
          method: "POST",
          body: JSON.stringify({
            action: "post",
            buyer_nickname: btn.dataset.buyer,
            winning_price_krw: Number(btn.dataset.price || 0),
          }),
        });
        showToast(toastHost, `@${btn.dataset.buyer} 멘션 확정 완료`, "success");
        await refreshBandView();
      } catch (err) {
        showToast(toastHost, `확정 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });
  host.querySelectorAll(".band-rv-dismiss").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${sid}/band/winner-mention/review-queue/${encodeURIComponent(btn.dataset.id)}/resolve`, {
          method: "POST",
          body: JSON.stringify({ action: "dismiss" }),
        });
        showToast(toastHost, "검수 항목을 무시 처리했습니다.");
        await refreshBandView();
      } catch (err) {
        showToast(toastHost, `무시 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });

  const triggerScan = async (mode, days, btn) => {
    if (btn) btn.disabled = true;
    try {
      client.invalidateCache?.(`/api/stores/${sid}/band/overview`);
      const res = await client.apiFetch(`/api/stores/${sid}/band/scan/start`, {
        method: "POST",
        body: JSON.stringify({ mode, days }),
      });
      updateLiveBandJob(res?.job || res || { status: "RUNNING", progress_pct: 5, message: `밴드 ${days}일 스캔 시작...` });
      hud.setJob(`밴드 ${days}일 스캔 진행 중...`);
      showToast(toastHost, `밴드 ${days}일 스캔을 시작했습니다.`);
    } catch (err) {
      showToast(toastHost, `밴드 스캔 시작 실패: ${err?.message || err}`, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  };
  document.getElementById("bandScanQuickBtn")?.addEventListener("click", (e) => void triggerScan("incremental", 3, e.currentTarget));
  document.getElementById("bandScanFullBtn")?.addEventListener("click", (e) => void triggerScan("full", 30, e.currentTarget));
}
