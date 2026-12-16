/**
 * Admin Command Center v3 — Server-First Unified Inventory tab.
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js";
import { showToast } from "/shared/hud.js";
import { client, hooks, lightbox, state, storeLabel, toastHost } from "../core/context.js?v=304";

// ─── Server-First Unified Inventory View (PR-202) ─────────────────────────
let invSearchQuery = "";
let invStateFilter = "ACTIVE";

export async function renderInventoryView(signal) {
  const host = document.getElementById("view-inventory");
  if (!host) return;
  const sid = state.activeStore;
  const qs = new URLSearchParams({
    q: invSearchQuery,
    state: invStateFilter,
    limit: "120",
  });
  const data = await client.apiFetch(
    `/api/stores/${encodeURIComponent(sid)}/inventory?${qs.toString()}`,
    { signal }
  );
  const counts = data.counts || {};
  const items = Array.isArray(data.items) ? data.items : [];

  const cardsHtml = items.length
    ? items
        .map((it) => {
          const isSold = String(it.state || "").toUpperCase() === "SOLD";
          const chBadge = isSold
            ? it.sold_channel === "karrot"
              ? "🥕 당근 판매완료"
              : it.sold_channel === "bunjang"
                ? "⚡ 번장 판매완료"
                : it.sold_channel === "band"
                  ? "📢 밴드 판매완료"
                  : "✅ 판매완료"
            : it.bunjang_active
              ? "⚡ 번장 판매중"
              : "📦 보관중";
          const priceLabel = formatKrw(isSold && it.sold_price_krw > 0 ? it.sold_price_krw : it.price_krw);
          const thumbUrl = it.thumbnail_url ? client.authedUrl(it.thumbnail_url) : "";
          const thumb = thumbUrl
            ? `<button type="button" class="inv-photo-btn" data-url="${escapeHtml(thumbUrl)}" data-title="${escapeHtml(it.title || "")}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;"><img src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" style="width:60px;height:60px;object-fit:cover;border-radius:10px;background:rgb(var(--theme-surface));" /></button>`
            : `<div style="width:60px;height:60px;border-radius:10px;background:rgb(var(--theme-surface));display:flex;align-items:center;justify-content:center;font-size:20px;flex-shrink:0;">👕</div>`;
          const actionsHtml = isSold
            ? `<span class="chip ok">${escapeHtml(chBadge)}</span>`
            : `<div style="display:flex;gap:6px;flex-wrap:wrap;">
                <button type="button" class="btn btn-sm btn-primary inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="karrot" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🥕 당근</button>
                <button type="button" class="btn btn-sm inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="offline" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🏪 매장</button>
                <button type="button" class="btn btn-sm inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="direct" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🤝 직거래</button>
              </div>`;
          return `
            <div class="card" style="padding:12px;display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap;">
              <div style="display:flex;gap:12px;align-items:center;min-width:220px;flex:1;">
                ${thumb}
                <div style="min-width:0;">
                  <div style="font-weight:700;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(it.title)}</div>
                  <div style="font-size:12px;color:rgb(var(--theme-muted));margin-top:2px;">
                    ${escapeHtml(it.sku_code || it.sku_id)} · ${escapeHtml(it.brand || "-")} · ${escapeHtml(it.size || "Free")} · <strong>${priceLabel}</strong>
                  </div>
                  <div style="font-size:11px;color:rgb(var(--theme-muted));margin-top:2px;">${escapeHtml(chBadge)}</div>
                </div>
              </div>
              <div>${actionsHtml}</div>
            </div>`;
        })
        .join("")
    : `<div class="card" style="padding:24px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 재고 상품이 없습니다.</div>`;

  host.innerHTML = `
    <div class="grid-kpi" style="margin-bottom:12px;">
      <div class="kpi-tile"><div class="kpi-label">v3 서버 통합재고</div><div class="kpi-val">${counts.total || 0}</div><div class="kpi-meta">서버 PC 단일 원본 (SSOT)</div></div>
      <div class="kpi-tile"><div class="kpi-label">판매중 / 보관</div><div class="kpi-val" style="color:var(--accent-blue);">${counts.active || 0}</div><div class="kpi-meta">당근 · 매장 · 직거래 즉시 확정</div></div>
      <div class="kpi-tile"><div class="kpi-label">판매완료</div><div class="kpi-val" style="color:var(--accent-emerald);">${counts.sold || 0}</div><div class="kpi-meta">당근 ${counts.karrot_sold || 0}건 포함</div></div>
    </div>
    <div class="card" style="padding:12px;margin-bottom:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <input id="invSearchInput" class="input" type="search" value="${escapeHtml(invSearchQuery)}" placeholder="상품명 · 브랜드 · SKU코드 검색..." style="flex:1;min-width:180px;" />
      <div style="display:flex;gap:6px;">
        <button type="button" class="btn btn-sm ${invStateFilter === "ACTIVE" ? "btn-primary" : ""} inv-filter-btn" data-st="ACTIVE">판매중</button>
        <button type="button" class="btn btn-sm ${invStateFilter === "SOLD" ? "btn-primary" : ""} inv-filter-btn" data-st="SOLD">판매완료</button>
        <button type="button" class="btn btn-sm ${invStateFilter === "ALL" ? "btn-primary" : ""} inv-filter-btn" data-st="ALL">전체</button>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:8px;">${cardsHtml}</div>
  `;

  const searchInput = host.querySelector("#invSearchInput");
  if (searchInput) {
    let timer = null;
    searchInput.addEventListener("input", () => {
      invSearchQuery = searchInput.value.trim();
      clearTimeout(timer);
      timer = setTimeout(() => void hooks.refreshActiveTab({ force: true }), 260);
    });
  }
  host.querySelectorAll(".inv-photo-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const u = btn.dataset.url || "";
      if (u) lightbox.open([u], btn.dataset.title || "재고 사진", 0);
    });
  });
  host.querySelectorAll(".inv-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      invStateFilter = btn.dataset.st || "ACTIVE";
      void hooks.refreshActiveTab({ force: true });
    });
  });
  host.querySelectorAll(".inv-sell-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const skuId = btn.dataset.sku || "";
      const ch = btn.dataset.ch || "karrot";
      const defPrice = Number(btn.dataset.price || 0);
      const title = btn.dataset.title || skuId;
      const chName = ch === "karrot" ? "🥕 당근마켓" : ch === "offline" ? "🏪 매장 판매" : "🤝 직거래";
      const rawPrice = window.prompt(
        `[${title}]\n${chName} 판매완료 금액(원)을 입력하세요 (번장 자동 숨김):`,
        String(defPrice > 0 ? defPrice : "")
      );
      if (rawPrice === null) return;
      const parsed = Number(String(rawPrice).replace(/[^0-9]/g, ""));
      if (!Number.isFinite(parsed) || parsed <= 0) {
        showToast(toastHost, "올바른 판매 금액을 입력하세요.", "error");
        return;
      }
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/sales/confirm`, {
          method: "POST",
          body: JSON.stringify({
            sku_id: skuId,
            sold_price_krw: Math.round(parsed),
            channel_code: ch,
            hide_bunjang: true,
          }),
        });
        showToast(toastHost, `${chName} 판매완료 반영됨 (${formatKrw(parsed)})`, "success");
        client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
        void hooks.refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `판매완료 실패: ${err.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });
}
