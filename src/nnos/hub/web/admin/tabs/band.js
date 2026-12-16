/**
 * Admin Command Center v3 — Naver Band management tab.
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js";
import { showToast } from "/shared/hud.js";
import { client, hud, lightbox, sheet, state, storeLabel, toastHost } from "../core/context.js?v=304";
import { renderJobCardHtml, updateLiveBandJob, updateMobileNavIndicators } from "../core/live_ops.js?v=304";

export function openBandDetailSheet(p) {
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
  const bodyHtml = `
    <div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">가격</span><div style="font-weight:800;margin-top:2px;">${formatKrw(priceVal)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">상태</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.post_status || p.rotation_status || state.bandSubTab)}</div></div>
        ${buyer ? `<div><span style="color:rgb(var(--theme-muted));">구매자</span><div style="font-weight:800;margin-top:2px;">@${escapeHtml(buyer)}</div></div>` : ""}
        ${p.account_id ? `<div><span style="color:rgb(var(--theme-muted));">계정</span><div style="font-weight:700;margin-top:2px;">${p.account_id === "slot2" ? "계정 2" : "계정 1"}</div></div>` : ""}
        ${p.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.brand)}</div></div>` : ""}
        ${p.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(p.size)}</div></div>` : ""}
      </div>
      ${p.comments_summary ? `<div class="kpi-tile" style="font-size:12px;"><div style="color:rgb(var(--theme-muted));margin-bottom:4px;">댓글 요약</div><div>${escapeHtml(p.comments_summary)}</div></div>` : ""}
    </div>
  `;
  const footerHtml = `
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
    },
  });
}

export async function renderBandView(signal) {
  const host = document.getElementById("view-band");
  const sid = encodeURIComponent(state.activeStore);
  const url = `/api/stores/${sid}/band/overview`;
  const data = await client.apiFetchCached(url, signal ? { signal } : {});
  const accts = data.accounts || [];
  const dm = data.damine_closing || {};
  const counts = data.counts || {};
  if (data.scan_job) state.bandScanJob = data.scan_job;
  updateMobileNavIndicators({
    bandScanRunning: String(state.bandScanJob?.status || "").toUpperCase() === "RUNNING",
  });

  const rawList =
    state.bandSubTab === "scheduled"
      ? data.scheduled_queue || []
      : state.bandSubTab === "sold"
        ? data.sold_posts || []
        : data.active_posts || [];
  const q = state.bandQuery.trim().toLowerCase();
  const list = q
    ? rawList.filter((p) =>
        `${p.title || ""} ${p.brand || ""} ${p.buyer_nickname || p.buyer_name || ""} ${p.sku_code || ""}`
          .toLowerCase()
          .includes(q),
      )
    : rawList;

  const dmLast = dm.last_succeeded_at
    ? `최근 완료: ${String(dm.last_succeeded_at).replace("T", " ").slice(5, 16)} (${dm.last_status || "OK"})`
    : `상태: ${dm.last_status || "대기"}`;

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
        <div>
          <div style="font-weight:800;font-size:12px;">${escapeHtml(dm.window_label || (state.activeStore === "damine" ? "다미네 21:00 마감 / 21:30 열기" : "상시 운영 (나인티나인)"))}</div>
          <div class="kpi-meta">${escapeHtml(dmLast)}</div>
        </div>
        <span class="chip ${dm.lockout_active ? "rose" : "emerald"}">${dm.lockout_active ? "🔒 락아웃 보호 중" : dm.is_damine ? "✓ 정상 대기" : "상시 운영"}</span>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;align-items:center;">
        ${accts
          .map(
            (a) => `<span class="chip ${a.connected ? "emerald" : "rose"}">${escapeHtml(a.label)}: ${escapeHtml(a.status)}</span>`,
          )
          .join("")}
        <span class="chip sky">v3 규칙: @멘션 댓글 절대 낙찰 · 다미네 외 전원 고객</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px;">
        <div class="store-tabs">
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "active" ? "active" : ""}" data-sub="active">게시중 (${counts.active || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "scheduled" ? "active" : ""}" data-sub="scheduled">예약 대기 (${counts.scheduled || 0})</button>
          <button type="button" class="store-tab band-sub-tab ${state.bandSubTab === "sold" ? "active" : ""}" data-sub="sold">판매확정 (${counts.sold_14d || 0})</button>
        </div>
        <input id="bandSearchInput" class="input" style="flex:1;min-width:140px;" placeholder="게시물 · 브랜드 · 구매자 검색..." value="${escapeHtml(state.bandQuery)}" />
      </div>
      <div class="admin-item-grid">
        ${
          list
            .slice(0, 80)
            .map((p, idx) => {
              const thumb = photoThumbUrl(p, client);
              const priceVal =
                state.bandSubTab === "sold"
                  ? p.sold_price_krw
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
              return `<div class="admin-item-card band-detail-card" data-idx="${idx}" style="cursor:pointer;">
                <button type="button" class="band-photo-btn" data-idx="${idx}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;">
                  ${thumb ? `<img class="admin-item-thumb" src="${escapeHtml(thumb)}" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" />` : `<div class="admin-item-thumb-empty">📢</div>`}
                </button>
                <div class="admin-item-body">
                  <div class="admin-item-title">${escapeHtml(p.title || p.band_pid || "")}</div>
                  <div class="admin-item-meta">${formatKrw(priceVal)}${buyer ? ` · @${escapeHtml(buyer)}` : ""}${tsRaw ? ` · ${escapeHtml(String(tsRaw).replace("T", " ").slice(5, 16))}` : ""}</div>
                </div>
              </div>`;
            })
            .join("") || `<div style="color:rgb(var(--theme-muted));">표시할 밴드 게시물이 없습니다.</div>`
        }
      </div>
    </div>
  `;
  host.querySelectorAll(".band-sub-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.bandSubTab = btn.dataset.sub;
      void renderBandView();
    });
  });
  const bandSearchEl = document.getElementById("bandSearchInput");
  if (bandSearchEl) {
    let bandSearchTimer = null;
    bandSearchEl.addEventListener("input", (e) => {
      state.bandQuery = e.target.value;
      clearTimeout(bandSearchTimer);
      bandSearchTimer = setTimeout(() => void renderBandView(), 220);
    });
    bandSearchEl.addEventListener("change", (e) => {
      state.bandQuery = e.target.value;
      void renderBandView();
    });
  }
  host.querySelectorAll(".band-photo-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const p = list[Number(btn.dataset.idx)];
      const urls = photoOrigUrls(p, client);
      if (urls.length) lightbox.open(urls, p?.title || "밴드 사진");
    });
  });
  host.querySelectorAll(".band-detail-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      openBandDetailSheet(list[Number(card.dataset.idx)]);
    });
  });
  const triggerScan = async (mode, days) => {
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/band/scan/start`, {
        method: "POST",
        body: JSON.stringify({ mode, days }),
      });
      updateLiveBandJob(res?.job || res || { status: "RUNNING", progress_pct: 5, message: `밴드 ${days}일 스캔 시작...` });
      hud.setJob(`밴드 ${days}일 스캔 진행 중...`);
      showToast(toastHost, `밴드 ${days}일 스캔을 시작했습니다.`);
    } catch (err) {
      showToast(toastHost, `밴드 스캔 시작 실패: ${err?.message || err}`, "error");
    }
  };
  document.getElementById("bandScanQuickBtn")?.addEventListener("click", () => void triggerScan("incremental", 3));
  document.getElementById("bandScanFullBtn")?.addEventListener("click", () => void triggerScan("full", 30));
}
