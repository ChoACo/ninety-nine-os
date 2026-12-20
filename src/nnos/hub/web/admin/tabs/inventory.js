/**
 * Admin Command Center v3 — Unified Multi-Channel Inventory Matrix (Main PC OS parity).
 */
import { escapeHtml, formatKrw } from "/shared/api.js?v=341";
import { showToast } from "/shared/hud.js";
import { client, hooks, lightbox, sheet, state, toastHost } from "../core/context.js?v=341";

let invLastStore = "";
let invSearchQuery = "";
let invStateFilter = "ACTIVE";
let invChannelFilter = "ALL";
let invIssueFilter = "ALL";

function deriveChannelStatus(it) {
  const isSold = String(it.state || "").toUpperCase() === "SOLD";
  const hasBunjang = Boolean(it.bunjang_active || it.bunjang_pid);
  const hasBand = Boolean(it.band_active);
  if (isSold) {
    const ch = String(it.sold_channel || "");
    return {
      key: "SOLD",
      bunjangBadge: it.bunjang_hidden ? "숨김됨" : hasBunjang ? "판매완료" : "-",
      bandBadge: ch === "band" ? "밴드 판매" : hasBand ? "게시이력" : "-",
      syncChip: `<span class="chip ok">판매완료 (${escapeHtml(ch || "기타")})</span>`,
    };
  }
  if (hasBunjang && hasBand) {
    return {
      key: "BOTH",
      bunjangBadge: it.bunjang_hidden ? "숨김" : "노출중",
      bandBadge: "연결됨",
      syncChip: `<span class="chip ok">번장+밴드 동시</span>`,
    };
  }
  if (hasBunjang) {
    return {
      key: "BUNJANG_ONLY",
      bunjangBadge: it.bunjang_hidden ? "숨김" : "노출중",
      bandBadge: "미등록",
      syncChip: `<span class="chip sky">번장 단독</span>`,
    };
  }
  if (hasBand) {
    return {
      key: "BOTH",
      bunjangBadge: hasBunjang ? (it.bunjang_hidden ? "숨김" : "노출중") : "대조필요",
      bandBadge: "연결됨",
      syncChip: hasBunjang
        ? `<span class="chip ok">번장+밴드 동시</span>`
        : `<span class="chip warn">1:1 대조 필요</span>`,
    };
  }
  return {
    key: "UNLISTED",
    bunjangBadge: "미등록",
    bandBadge: "미등록",
    syncChip: `<span class="chip">대기(미발행)</span>`,
  };
}

function buildActionHtml(it, isSold, { isMobile = false } = {}) {
  const bjCtrlHtml = isSold
    ? ""
    : it.bunjang_pid
      ? `<button type="button" class="btn btn-sm inv-bj-hide-btn" data-sku="${escapeHtml(it.sku_id)}" data-hidden="${it.bunjang_hidden ? "1" : "0"}">${it.bunjang_hidden ? "👁 재노출" : "🙈 숨김"}</button>`
      : `<button type="button" class="btn btn-sm inv-bj-pub-btn" data-sku="${escapeHtml(it.sku_id)}">⚡ 발행</button>`;
  const archiveBtnHtml =
    !isSold &&
    (it.bunjang_remote_absent ||
      ["SOURCED", "PHOTOGRAPHED", "ANALYZED", "DRAFT"].includes(
        String(it.state || "").toUpperCase(),
      ))
      ? `<button type="button" class="btn btn-sm btn-danger inv-archive-btn" data-sku="${escapeHtml(it.sku_id)}" data-title="${escapeHtml(it.title || "")}">🗑️ 보관</button>`
      : "";
  const editBtnHtml = `<button type="button" class="btn btn-sm inv-edit-btn" data-sku="${escapeHtml(it.sku_id)}" data-title="${escapeHtml(it.title || "")}" data-brand="${escapeHtml(it.brand || "")}" data-size="${escapeHtml(it.size || "Free")}" data-price="${Number(it.price_krw || 0)}" data-cost="${Number(it.sourcing_cost_krw || 0)}">✏️ 편집</button>`;
  if (isSold) {
    return `<div style="display:flex;gap:4px;align-items:center;flex-wrap:wrap;"><span class="chip ok">${escapeHtml(it.sold_channel || "판매완료")}</span>${editBtnHtml}</div>`;
  }
  const sellBtns = `
    <button type="button" class="btn btn-sm btn-primary inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="karrot" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🥕 당근</button>
    <button type="button" class="btn btn-sm inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="offline" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🏪 매장</button>
    <button type="button" class="btn btn-sm inv-sell-btn" data-sku="${escapeHtml(it.sku_id)}" data-ch="direct" data-price="${Number(it.price_krw || 0)}" data-title="${escapeHtml(it.title)}">🤝 직거래</button>
  `;
  return isMobile
    ? `${sellBtns}${bjCtrlHtml}${archiveBtnHtml}${editBtnHtml}`
    : `<div style="display:flex;gap:4px;flex-wrap:wrap;">${sellBtns}${bjCtrlHtml}${archiveBtnHtml}${editBtnHtml}</div>`;
}

function buildResultsHtml(data) {
  const counts = data.counts || {};
  const rawItems = Array.isArray(data.items) ? data.items : [];
  const enriched = rawItems.map((it) => ({ ...it, _ch: deriveChannelStatus(it) }));
  const items = enriched.filter((it) => {
    if (invChannelFilter !== "ALL" && invStateFilter !== "SOLD" && it._ch.key !== invChannelFilter) {
      return false;
    }
    const stUpper = String(it.state || "").toUpperCase();
    if (invIssueFilter === "ABSENT") return Boolean(it.bunjang_remote_absent);
    if (invIssueFilter === "DRIFT") return Boolean(it.bunjang_drift);
    if (invIssueFilter === "DIRTY") return Boolean(it.bunjang_sync_dirty) && stUpper !== "SOLD";
    if (invIssueFilter === "PENDING") {
      return ["SOURCED", "PHOTOGRAPHED", "ANALYZED", "DRAFT"].includes(stUpper);
    }
    return true;
  });

  const rowsHtml = items.length
    ? items
        .map((it) => {
          const isSold = String(it.state || "").toUpperCase() === "SOLD";
          const priceLabel = formatKrw(
            isSold && it.sold_price_krw > 0 ? it.sold_price_krw : it.price_krw,
          );
          const thumbUrl = it.thumbnail_url ? client.withTokenUrl(it.thumbnail_url) : "";
          const photoCount = Math.max(thumbUrl ? 1 : 0, Number(it.photo_count || 0));
          const thumbHtml = thumbUrl
            ? `<button type="button" class="inv-photo-btn" data-sku="${escapeHtml(it.sku_id)}" data-cnt="${photoCount}" data-url="${escapeHtml(thumbUrl)}" data-title="${escapeHtml(it.title || "")}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;"><img src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" style="width:48px;height:48px;object-fit:cover;border-radius:8px;background:rgb(var(--theme-surface));" /></button>`
            : `<div style="width:48px;height:48px;border-radius:8px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:18px;flex-shrink:0;">🧥</div>`;
          const dirtyChip = it.bunjang_sync_dirty
            ? ` <span class="chip warn" style="font-size:10px;">⚡ 수정반영 대기</span>`
            : "";
          const absentChip = it.bunjang_remote_absent
            ? ` <span class="chip err" style="font-size:10px;">👻 번장 미존재</span>`
            : "";
          const driftChip = it.bunjang_drift
            ? ` <span class="chip warn" style="font-size:10px;">⚠️ 번장 불일치</span>`
            : "";
          const driftLine = it.bunjang_drift
            ? `<div style="font-size:11px;color:#fbbf24;margin-top:2px;">번장 실제: ${escapeHtml(it.bunjang_remote_title || "-")} · ${formatKrw(it.bunjang_remote_price_krw || 0)}</div>`
            : "";

          return `<tr style="border-bottom:1px solid rgb(var(--theme-line));">
            <td style="padding:8px;">${thumbHtml}</td>
            <td style="padding:8px;min-width:160px;">
              <div style="font-weight:700;font-size:13px;">${escapeHtml(it.title || it.sku_id)}${dirtyChip}${absentChip}${driftChip}</div>
              <div style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);">${escapeHtml(it.sku_code || it.sku_id)} · ${escapeHtml(it.brand || "-")} · ${escapeHtml(it.size || "Free")}</div>
              ${driftLine}
            </td>
            <td style="padding:8px;font-weight:800;font-family:var(--font-mono);white-space:nowrap;">${priceLabel}</td>
            <td style="padding:8px;white-space:nowrap;">${it._ch.syncChip}</td>
            <td style="padding:8px;font-size:11.5px;white-space:nowrap;">⚡ ${escapeHtml(it._ch.bunjangBadge)}</td>
            <td style="padding:8px;font-size:11.5px;white-space:nowrap;">📢 ${escapeHtml(it._ch.bandBadge)}</td>
            <td style="padding:8px;">${buildActionHtml(it, isSold, { isMobile: false })}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="7" style="padding:28px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 원장 상품이 없습니다.</td></tr>`;

  const mobileCardsHtml = items.length
    ? items
        .map((it) => {
          const isSold = String(it.state || "").toUpperCase() === "SOLD";
          const priceLabel = formatKrw(
            isSold && it.sold_price_krw > 0 ? it.sold_price_krw : it.price_krw,
          );
          const thumbUrl = it.thumbnail_url ? client.withTokenUrl(it.thumbnail_url) : "";
          const photoCount = Math.max(thumbUrl ? 1 : 0, Number(it.photo_count || 0));
          const thumbHtml = thumbUrl
            ? `<button type="button" class="inv-photo-btn" data-sku="${escapeHtml(it.sku_id)}" data-cnt="${photoCount}" data-url="${escapeHtml(thumbUrl)}" data-title="${escapeHtml(it.title || "")}" style="border:none;padding:0;background:none;cursor:pointer;flex-shrink:0;"><img src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" style="width:52px;height:52px;object-fit:cover;border-radius:10px;background:rgb(var(--theme-surface));" /></button>`
            : `<div style="width:52px;height:52px;border-radius:10px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:20px;flex-shrink:0;">🧥</div>`;
          const dirtyChip = it.bunjang_sync_dirty
            ? `<span class="chip warn" style="font-size:10px;">⚡ 수정반영 대기</span>`
            : "";
          const absentChip = it.bunjang_remote_absent
            ? `<span class="chip err" style="font-size:10px;">👻 번장 미존재</span>`
            : "";
          const driftChip = it.bunjang_drift
            ? `<span class="chip warn" style="font-size:10px;">⚠️ 불일치</span>`
            : "";
          const driftLine = it.bunjang_drift
            ? `<div style="font-size:11px;color:#fbbf24;">번장 실제: ${escapeHtml(it.bunjang_remote_title || "-")} · ${formatKrw(it.bunjang_remote_price_krw || 0)}</div>`
            : "";

          return `<div class="admin-item-card">
            <div class="rot-card-top">
              ${thumbHtml}
              <div class="rot-card-titlebox">
                <div class="rot-card-title">${escapeHtml(it.title || it.sku_id)}</div>
                <div class="rot-card-sku">${escapeHtml(it.sku_code || it.sku_id)} · ${escapeHtml(it.brand || "-")} · ${escapeHtml(it.size || "Free")}</div>
                ${driftLine}
              </div>
              <div style="text-align:right;flex-shrink:0;">
                <div style="font-weight:800;font-family:var(--font-mono);font-size:13px;">${priceLabel}</div>
                <div style="margin-top:2px;">${it._ch.syncChip}${dirtyChip}${absentChip}${driftChip}</div>
              </div>
            </div>
            <div class="rot-card-mid">
              <span>⚡ ${escapeHtml(it._ch.bunjangBadge)}</span>
              <span>📢 ${escapeHtml(it._ch.bandBadge)}</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">${buildActionHtml(it, isSold, { isMobile: true })}</div>
          </div>`;
        })
        .join("")
    : `<div style="padding:28px;text-align:center;color:rgb(var(--theme-muted));">조건에 맞는 원장 상품이 없습니다.</div>`;

  return {
    counts,
    enriched,
    html: `
      <div class="inv-mobile-list">${mobileCardsHtml}</div>
      <div class="card inv-desktop-table-wrap" style="padding:0;overflow-x:auto;">
        <table style="width:100%;border-collapse:collapse;font-size:12.5px;">
          <thead>
            <tr style="border-bottom:1px solid rgb(var(--theme-line));text-align:left;color:rgb(var(--theme-muted));font-size:11px;">
              <th style="padding:10px 8px;">사진</th>
              <th style="padding:10px 8px;">상품 / SKU / 브랜드</th>
              <th style="padding:10px 8px;">가격</th>
              <th style="padding:10px 8px;">채널 연동</th>
              <th style="padding:10px 8px;">번개장터</th>
              <th style="padding:10px 8px;">네이버밴드</th>
              <th style="padding:10px 8px;">판매 확정 / 액션</th>
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    `,
  };
}

function bindResultActions(resultsHost, sid) {
  resultsHost.querySelectorAll(".inv-photo-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const skuId = btn.dataset.sku || "";
      const cnt = Math.max(1, Number(btn.dataset.cnt || 1));
      const fallbackUrl = btn.dataset.url || "";
      const urls = skuId
        ? Array.from({ length: cnt }, (_, idx) =>
            client.withTokenUrl(`/api/stores/${encodeURIComponent(sid)}/media/sku/${encodeURIComponent(skuId)}/${idx}?size=orig`),
          )
        : fallbackUrl
          ? [fallbackUrl]
          : [];
      if (urls.length) lightbox.open(urls, btn.dataset.title || "재고 사진", 0);
    });
  });

  resultsHost.querySelectorAll(".inv-bj-hide-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const skuId = btn.dataset.sku || "";
      const nextHidden = btn.dataset.hidden !== "1";
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/bunjang/action`, {
          method: "POST",
          body: JSON.stringify({
            action: "set_hidden_batch",
            payload: { sku_ids: [skuId], hidden: nextHidden },
          }),
        });
        showToast(toastHost, nextHidden ? "번개장터 숨김 처리했습니다." : "번개장터 재노출 처리했습니다.", "success");
        client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
        void hooks.refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `번장 상태 변경 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });

  resultsHost.querySelectorAll(".inv-bj-pub-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const skuId = btn.dataset.sku || "";
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/bunjang/publish`, {
          method: "POST",
          body: JSON.stringify({ sku_ids: [skuId], mode: "instant", submit: true }),
        });
        showToast(toastHost, "번개장터 즉시 발행을 요청했습니다.", "success");
        client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
        void hooks.refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `번장 발행 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });

  resultsHost.querySelectorAll(".inv-edit-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const skuId = btn.dataset.sku || "";
      sheet.open({
        title: "원장 SKU 편집",
        subtitle: skuId,
        html: `
          <form id="invEditSkuForm" style="display:grid;gap:10px;">
            <label style="font-size:12px;">제목<input id="invEditTitle" class="input" value="${escapeHtml(btn.dataset.title || "")}" required /></label>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
              <label style="font-size:12px;">브랜드<input id="invEditBrand" class="input" value="${escapeHtml(btn.dataset.brand || "")}" /></label>
              <label style="font-size:12px;">사이즈<input id="invEditSize" class="input" value="${escapeHtml(btn.dataset.size || "Free")}" /></label>
            </div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
              <label style="font-size:12px;">판매가(원)<input id="invEditPrice" class="input" type="number" min="0" value="${Number(btn.dataset.price || 0)}" /></label>
              <label style="font-size:12px;">사입가(원)<input id="invEditCost" class="input" type="number" min="0" value="${Number(btn.dataset.cost || 0)}" /></label>
            </div>
            <button type="submit" class="btn btn-primary" id="invEditSaveBtn">저장</button>
          </form>
        `,
        onMount: (root) => {
          root.querySelector("#invEditSkuForm")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const saveBtn = root.querySelector("#invEditSaveBtn");
            if (saveBtn) saveBtn.disabled = true;
            try {
              await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/skus/${encodeURIComponent(skuId)}`, {
                method: "PATCH",
                body: JSON.stringify({
                  title: root.querySelector("#invEditTitle")?.value?.trim(),
                  brand: root.querySelector("#invEditBrand")?.value?.trim() || "",
                  size: root.querySelector("#invEditSize")?.value?.trim() || "Free",
                  base_list_price_krw: Number(root.querySelector("#invEditPrice")?.value || 0),
                  sourcing_cost_krw: Number(root.querySelector("#invEditCost")?.value || 0),
                }),
              });
              sheet.close(true);
              showToast(toastHost, "원장 상품 정보를 수정했습니다.", "success");
              client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
              void hooks.refreshActiveTab({ force: true });
            } catch (err) {
              showToast(toastHost, `수정 실패: ${err?.message || err}`, "error");
              if (saveBtn) saveBtn.disabled = false;
            }
          });
        },
      });
    });
  });

  resultsHost.querySelectorAll(".inv-sell-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const skuId = btn.dataset.sku || "";
      const ch = btn.dataset.ch || "karrot";
      const defPrice = Number(btn.dataset.price || 0);
      const title = btn.dataset.title || skuId;
      const chName = ch === "karrot" ? "🥕 당근마켓" : ch === "offline" ? "🏪 매장 판매" : "🤝 직거래";
      sheet.open({
        title: `${chName} 판매완료 확정`,
        subtitle: title,
        html: `
          <form id="invSellForm" style="display:grid;gap:12px;">
            <label style="font-size:12px;">판매완료 금액(원)
              <input id="invSellPrice" class="input" type="number" min="100" step="100" value="${defPrice > 0 ? defPrice : ""}" required />
            </label>
            <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;">
              <input id="invSellHideBj" type="checkbox" checked />
              <span>연결된 번개장터 상품 자동 숨김</span>
            </label>
            <button type="submit" class="btn btn-primary" id="invSellSubmitBtn">✓ 판매완료 확정</button>
          </form>
        `,
        onMount: (root) => {
          const priceInput = root.querySelector("#invSellPrice");
          priceInput?.focus();
          root.querySelector("#invSellForm")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const parsed = Number(priceInput?.value || 0);
            if (!Number.isFinite(parsed) || parsed <= 0) {
              showToast(toastHost, "올바른 판매 금액을 입력해주세요.", "error");
              return;
            }
            const hideBj = Boolean(root.querySelector("#invSellHideBj")?.checked);
            const submitBtn = root.querySelector("#invSellSubmitBtn");
            if (submitBtn) submitBtn.disabled = true;
            try {
              const res = await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/sales/confirm`, {
                method: "POST",
                body: JSON.stringify({
                  sku_id: skuId,
                  sold_price_krw: Math.round(parsed),
                  channel_code: ch,
                  hide_bunjang: hideBj,
                }),
              });
              sheet.close(true);
              if (res?.bunjang_hide_failed || res?.bunjang_hide?.error) {
                showToast(
                  toastHost,
                  `${chName} 판매완료 (${formatKrw(parsed)}) · 단 번개장터 숨김 실패: ${res?.bunjang_hide?.error || "확인 필요"}`,
                  "warning",
                );
              } else {
                showToast(toastHost, `${chName} 판매완료 반영 (${formatKrw(parsed)})`, "success");
              }
              client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
              void hooks.refreshActiveTab({ force: true });
            } catch (err) {
              showToast(toastHost, `판매완료 처리 실패: ${err?.message || err}`, "error");
              if (submitBtn) submitBtn.disabled = false;
            }
          });
        },
      });
    });
  });

  resultsHost.querySelectorAll(".inv-archive-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const skuId = btn.dataset.sku || "";
      const title = btn.dataset.title || skuId;
      if (!skuId || !window.confirm(`"${title}" 상품을 보관(원장 제외) 처리할까요?`)) return;
      btn.disabled = true;
      try {
        const res = await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/bunjang/archive-absent`, {
          method: "POST",
          body: JSON.stringify({ sku_ids: [skuId], include_pending: true }),
        });
        showToast(toastHost, `보관 처리 완료 (${Number(res?.archived_count || 0)}건)`, "success");
        client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
        void hooks.refreshActiveTab({ force: true });
      } catch (err) {
        showToast(toastHost, `보관 처리 실패: ${err?.message || err}`, "error");
        btn.disabled = false;
      }
    });
  });
}

export async function renderInventoryView(signal) {
  const host = document.getElementById("view-inventory");
  if (!host) return;
  const sid = state.activeStore;
  if (invLastStore && invLastStore !== sid) {
    invSearchQuery = "";
    invChannelFilter = "ALL";
    invIssueFilter = "ALL";
  }
  invLastStore = sid;

  const qs = new URLSearchParams({
    q: invSearchQuery,
    state: invStateFilter,
    channel: invChannelFilter,
    limit: "1000",
    include_photos: "0",
  });
  const path = `/api/stores/${encodeURIComponent(sid)}/inventory?${qs.toString()}`;
  const data = await client.apiFetchCached(path, { signal, ttlMs: 8000 });
  const { counts, enriched, html: resultsHtml } = buildResultsHtml(data);

  const channelAllCount = counts.channel_all ?? enriched.length;
  const bothCount = counts.both ?? enriched.filter((i) => i._ch.key === "BOTH").length;
  const bunjangOnlyCount = counts.bunjang_only ?? enriched.filter((i) => i._ch.key === "BUNJANG_ONLY").length;
  const unlinkedBandCount = counts.unlinked_band_posts ?? 0;
  const unlistedCount = counts.unlisted ?? enriched.filter((i) => i._ch.key === "UNLISTED").length;
  const absentCount = Number(counts.remote_absent ?? enriched.filter((i) => i.bunjang_remote_absent).length);
  const driftCount = Number(counts.bunjang_drift ?? enriched.filter((i) => i.bunjang_drift).length);
  const dirtyCount = Number(
    counts.bunjang_dirty ??
      enriched.filter((i) => i.bunjang_sync_dirty && String(i.state || "").toUpperCase() !== "SOLD").length,
  );
  const pendingCount = Number(
    counts.pending_analyzed ??
      enriched.filter((i) => ["SOURCED", "PHOTOGRAPHED", "ANALYZED", "DRAFT"].includes(String(i.state || "").toUpperCase())).length,
  );
  const otherActiveCount = Math.max(0, Number(counts.active || 0) - Number(bothCount) - Number(bunjangOnlyCount));

  host.innerHTML = `
    <div class="grid-kpi" style="margin-bottom:12px;">
      <div class="kpi-tile"><div class="kpi-label">v3 원장 전체 SKU</div><div class="kpi-val">${counts.total || 0}</div><div class="kpi-meta">서버 PC 단일 원장 (SSOT)</div></div>
      <div class="kpi-tile"><div class="kpi-label">판매중 (ACTIVE)</div><div class="kpi-val" style="color:var(--accent-blue);">${counts.active || 0}</div><div class="kpi-meta">동시 ${bothCount} · 번장단독 ${bunjangOnlyCount}${otherActiveCount > 0 ? ` · 기타 ${otherActiveCount}` : ""}</div></div>
      <div class="kpi-tile"><div class="kpi-label">판매완료 (SOLD)</div><div class="kpi-val" style="color:var(--accent-emerald);">${counts.sold || 0}</div><div class="kpi-meta">당근 ${counts.karrot_sold || 0}건 포함</div></div>
      <div class="kpi-tile"><div class="kpi-label">번장 대사 이슈</div><div class="kpi-val" style="color:${absentCount + driftCount + dirtyCount > 0 ? "var(--accent-amber)" : "var(--accent-emerald)"};">${absentCount + driftCount + dirtyCount}</div><div class="kpi-meta">미존재 ${absentCount} · 불일치 ${driftCount} · 미반영 ${dirtyCount} · 밴드미매칭 ${unlinkedBandCount}</div></div>
    </div>

    <div class="card" style="padding:12px;margin-bottom:12px;display:flex;flex-direction:column;gap:8px;">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <input id="invSearchInput" class="input" type="search" value="${escapeHtml(invSearchQuery)}" placeholder="상품명 · 브랜드 · SKU 코드 검색..." style="flex:1;min-width:180px;" />
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn btn-sm ${invStateFilter === "ACTIVE" ? "btn-primary" : ""} inv-filter-btn" data-st="ACTIVE">판매중</button>
          <button type="button" class="btn btn-sm ${invStateFilter === "SOLD" ? "btn-primary" : ""} inv-filter-btn" data-st="SOLD">판매완료</button>
          <button type="button" class="btn btn-sm ${invStateFilter === "ALL" ? "btn-primary" : ""} inv-filter-btn" data-st="ALL">전체</button>
          <button type="button" class="btn btn-sm btn-primary" id="invBunjangSyncBtn">🔄 번장 전체 대사(30일)</button>
          ${dirtyCount > 0 ? `<button type="button" class="btn btn-sm" id="invPushDirtyBtn" style="border-color:rgba(245,158,11,0.6);">⬆️ 수정 미반영 반영 (${dirtyCount})</button>` : ""}
          ${driftCount > 0 ? `<button type="button" class="btn btn-sm" id="invReconcileDriftBtn" style="border-color:rgba(56,189,248,0.6);">✨ 번장 제목·가격 맞추기 (${driftCount})</button>` : ""}
          ${absentCount > 0 ? `<button type="button" class="btn btn-sm btn-danger" id="invArchiveAbsentBtn">🧹 유령 상품 보관 (${absentCount})</button>` : ""}
        </div>
      </div>
      <div class="filter-chips-row">
        <button type="button" class="filter-chip-btn ${invChannelFilter === "ALL" ? "active" : ""}" data-chfilter="ALL">전체 채널 (${channelAllCount})</button>
        <button type="button" class="filter-chip-btn ${invChannelFilter === "BOTH" ? "active" : ""}" data-chfilter="BOTH">번장+밴드 동시 (${bothCount})</button>
        <button type="button" class="filter-chip-btn ${invChannelFilter === "BUNJANG_ONLY" ? "active" : ""}" data-chfilter="BUNJANG_ONLY">번장 단독 (${bunjangOnlyCount})</button>
        <button type="button" class="filter-chip-btn ${invChannelFilter === "UNLISTED" ? "active" : ""}" data-chfilter="UNLISTED">대기(미발행) (${unlistedCount})</button>
      </div>
      <div class="filter-chips-row">
        <button type="button" class="filter-chip-btn ${invIssueFilter === "ALL" ? "active" : ""}" data-issuefilter="ALL">전체 상태</button>
        <button type="button" class="filter-chip-btn ${invIssueFilter === "ABSENT" ? "active" : ""}" data-issuefilter="ABSENT">👻 번장 미존재 (${absentCount})</button>
        <button type="button" class="filter-chip-btn ${invIssueFilter === "DRIFT" ? "active" : ""}" data-issuefilter="DRIFT">⚠️ 제목/가격 불일치 (${driftCount})</button>
        <button type="button" class="filter-chip-btn ${invIssueFilter === "DIRTY" ? "active" : ""}" data-issuefilter="DIRTY">📝 수정 미반영 (${dirtyCount})</button>
        <button type="button" class="filter-chip-btn ${invIssueFilter === "PENDING" ? "active" : ""}" data-issuefilter="PENDING">⏳ 대기/미발행 (${pendingCount})</button>
      </div>
    </div>

    <div id="invResultsHost">${resultsHtml}</div>
  `;

  const resultsHost = host.querySelector("#invResultsHost");
  if (resultsHost) bindResultActions(resultsHost, sid);

  const searchInput = host.querySelector("#invSearchInput");
  if (searchInput) {
    let timer = null;
    let searchAbort = null;
    searchInput.addEventListener("input", () => {
      invSearchQuery = searchInput.value.trim();
      clearTimeout(timer);
      timer = setTimeout(async () => {
        if (searchAbort) {
          try {
            searchAbort.abort();
          } catch {
            // Ignore abort
          }
        }
        searchAbort = new AbortController();
        try {
          const nextQs = new URLSearchParams({
            q: invSearchQuery,
            state: invStateFilter,
            channel: invChannelFilter,
            limit: "1000",
            include_photos: "0",
          });
          const nextData = await client.apiFetchCached(
            `/api/stores/${encodeURIComponent(sid)}/inventory?${nextQs.toString()}`,
            { signal: searchAbort.signal, ttlMs: 8000 },
          );
          const next = buildResultsHtml(nextData);
          if (resultsHost) {
            resultsHost.innerHTML = next.html;
            bindResultActions(resultsHost, sid);
          }
        } catch (err) {
          if (err?.name !== "AbortError") {
            showToast(toastHost, `검색 실패: ${err?.message || err}`, "error");
          }
        }
      }, 240);
    });
  }

  host.querySelectorAll(".inv-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      invStateFilter = btn.dataset.st || "ACTIVE";
      void hooks.refreshActiveTab({ force: true });
    });
  });

  host.querySelectorAll("[data-chfilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      invChannelFilter = btn.dataset.chfilter || "ALL";
      void hooks.refreshActiveTab({ force: true });
    });
  });

  host.querySelectorAll("[data-issuefilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      invIssueFilter = btn.dataset.issuefilter || "ALL";
      void hooks.refreshActiveTab({ force: true });
    });
  });

  host.querySelector("#invBunjangSyncBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await client.apiFetch(
        `/api/stores/${encodeURIComponent(sid)}/bunjang/sync/start?mode=full&days=30`,
        { method: "POST" },
      );
      showToast(toastHost, res?.message || "번개장터 30일 전체 대사 스캔을 시작했습니다.", "success");
      client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
      void hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `번장 동기화 시작 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  host.querySelector("#invPushDirtyBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await client.apiFetch(
        `/api/stores/${encodeURIComponent(sid)}/bunjang/sync/start?mode=push_dirty`,
        { method: "POST" },
      );
      showToast(toastHost, res?.message || "수정 미반영 상품을 번개장터에 반영하기 시작했습니다.", "success");
      client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
      void hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `수정 미반영 반영 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  host.querySelector("#invReconcileDriftBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    if (!window.confirm(`불일치 상품 ${driftCount}건의 제목·가격을 실제 번개장터 기준으로 일괄 맞출까요?`)) {
      return;
    }
    btn.disabled = true;
    try {
      const res = await client.apiFetch(
        `/api/stores/${encodeURIComponent(sid)}/bunjang/reconcile-from-remote`,
        { method: "POST", body: JSON.stringify({}) },
      );
      showToast(toastHost, `번장 기준으로 ${Number(res?.updated_count || 0)}건 원장 동기화 완료`, "success");
      client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
      void hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `원장 맞추기 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  host.querySelector("#invArchiveAbsentBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    if (!window.confirm(`번개장터에 존재하지 않는 유령 상품 ${absentCount}건을 일괄 보관(원장 제외)할까요?`)) {
      return;
    }
    btn.disabled = true;
    try {
      const res = await client.apiFetch(
        `/api/stores/${encodeURIComponent(sid)}/bunjang/archive-absent`,
        { method: "POST", body: JSON.stringify({ include_pending: false }) },
      );
      showToast(toastHost, `유령 상품 ${Number(res?.archived_count || 0)}건 보관 완료`, "success");
      client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
      void hooks.refreshActiveTab({ force: true });
    } catch (err) {
      showToast(toastHost, `유령 상품 보관 실패: ${err?.message || err}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
}
