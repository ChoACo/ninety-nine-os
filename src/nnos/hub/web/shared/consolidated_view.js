/**
 * PR-162: Dedicated Consolidated Buyer View (구매자별 통합보기) module.
 * - Mounted ONLY for admin and damine tokens (never loaded or rendered for ninety_nine-only tokens).
 * - Merges Naver Band sold items across damine + ninety_nine grouped by buyer nickname.
 * - Enforces 2-stage handoff:
 *   - damine items: synced 1:1 with damine pickup marks.
 *   - ninety_nine items: locked ("⏳ 나인티 픽업 대기중") until picked up at ninety_nine,
 *     then unlocked for independent 2nd-stage completion ("✓ 픽업완료") with blur overlay.
 */

import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js";

function ensureConsolidatedStyles() {
  if (document.getElementById("nnos-consolidated-css")) return;
  const style = document.createElement("style");
  style.id = "nnos-consolidated-css";
  style.textContent = `
    .cv-wrap { display: flex; flex-direction: column; gap: 12px; }
    .cv-toolbar {
      display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
      padding: 12px; border-radius: 12px;
      background: rgb(var(--theme-surface)); border: 1px solid rgb(var(--theme-border));
    }
    .cv-kpis {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px;
    }
    @media (max-width: 720px) {
      .cv-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .cv-kpi {
      padding: 12px 14px; border-radius: 12px;
      background: rgb(var(--theme-surface)); border: 1px solid rgb(var(--theme-border));
    }
    .cv-kpi-label { font-size: 11px; font-weight: 700; color: rgb(var(--theme-muted)); }
    .cv-kpi-val { font-size: 22px; font-weight: 800; margin-top: 2px; letter-spacing: -0.02em; }
    .cv-kpi-sub { font-size: 11px; color: rgb(var(--theme-muted)); margin-top: 2px; }
    .cv-groups { display: flex; flex-direction: column; gap: 12px; }
    .cv-group {
      border-radius: 14px; overflow: hidden;
      background: rgb(var(--theme-surface)); border: 1px solid rgb(var(--theme-border));
      content-visibility: auto; contain-intrinsic-size: 220px;
    }
    .cv-group.all-done { opacity: 0.78; }
    .cv-group-head {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
      padding: 11px 14px; border-bottom: 1px solid rgb(var(--theme-border));
      background: rgba(var(--theme-fg), 0.03);
    }
    .cv-buyer-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-weight: 800; font-size: 15px; }
    .cv-buyer-meta { display: flex; align-items: center; gap: 8px; font-size: 12px; color: rgb(var(--theme-muted)); font-weight: 700; }
    .cv-store-tag {
      display: inline-flex; align-items: center; padding: 2px 7px; border-radius: 999px;
      font-size: 11px; font-weight: 800; line-height: 1.3;
    }
    .cv-store-tag.damine { background: rgba(16, 185, 129, 0.16); color: #10b981; }
    .cv-store-tag.ninety_nine { background: rgba(59, 130, 246, 0.16); color: #3b82f6; }
    .cv-stage-pill {
      display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px;
      font-size: 11px; font-weight: 800;
    }
    .cv-stage-pill.waiting { background: rgba(245, 158, 11, 0.18); color: #d97706; }
    [data-theme="dark"] .cv-stage-pill.waiting { color: #fbbf24; }
    .cv-stage-pill.unlocked { background: rgba(16, 185, 129, 0.14); color: #059669; }
    [data-theme="dark"] .cv-stage-pill.unlocked { color: #34d399; }
    .cv-stage-pill.done { background: rgba(100, 116, 139, 0.18); color: rgb(var(--theme-muted)); }
    .cv-items { display: flex; flex-direction: column; }
    .cv-item {
      display: grid; grid-template-columns: 76px minmax(0, 1fr) auto; gap: 12px; align-items: center;
      padding: 11px 14px; border-bottom: 1px solid rgba(var(--theme-border), 0.6);
      transition: background 0.15s ease, opacity 0.15s ease;
    }
    .cv-item:last-child { border-bottom: none; }
    .cv-item.stage-waiting { background: rgba(245, 158, 11, 0.04); }
    .cv-item.stage-done { background: rgba(var(--theme-fg), 0.02); }
    .cv-item.stage-done .cv-item-body { opacity: 0.56; }
    .cv-thumb-box {
      position: relative; width: 76px; height: 76px; border-radius: 10px; overflow: hidden;
      background: rgba(var(--theme-fg), 0.06); cursor: zoom-in; flex-shrink: 0;
      border: 1px solid rgb(var(--theme-border));
    }
    .cv-thumb-box img {
      width: 100%; height: 100%; object-fit: cover; display: block;
      transition: filter 0.2s ease, opacity 0.2s ease;
    }
    .cv-item.stage-done .cv-thumb-box img {
      filter: blur(2.6px) grayscale(0.35);
      opacity: 0.62;
    }
    .cv-done-stamp {
      position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
      background: rgba(15, 23, 42, 0.42); color: #fff; font-size: 11px; font-weight: 900;
      letter-spacing: -0.02em; text-shadow: 0 1px 3px rgba(0,0,0,0.6); pointer-events: none;
    }
    .cv-thumb-empty {
      width: 100%; height: 100%; display: flex; align-items: center; justify-content: center;
      font-size: 11px; color: rgb(var(--theme-muted));
    }
    .cv-item-body { min-width: 0; display: flex; flex-direction: column; gap: 4px; }
    .cv-item-badges { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
    .cv-item-title {
      font-size: 14px; font-weight: 700; line-height: 1.35;
      overflow: hidden; text-overflow: ellipsis; display: -webkit-box;
      -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    }
    .cv-item-meta { font-size: 12px; color: rgb(var(--theme-muted)); display: flex; flex-wrap: wrap; gap: 8px; }
    .cv-item-actions { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; }
    .cv-btn {
      min-height: 38px; padding: 0 13px; border-radius: 10px; font-size: 12px; font-weight: 800;
      border: 1px solid rgb(var(--theme-border)); cursor: pointer; touch-action: manipulation;
      white-space: nowrap; transition: transform 0.08s ease, opacity 0.15s ease;
    }
    .cv-btn:active:not(:disabled) { transform: scale(0.97); }
    .cv-btn.ready {
      background: #10b981; border-color: #10b981; color: #fff;
    }
    .cv-btn.done {
      background: transparent; color: rgb(var(--theme-muted));
    }
    .cv-btn.locked {
      background: rgba(245, 158, 11, 0.12); border-color: rgba(245, 158, 11, 0.35);
      color: #d97706; cursor: not-allowed; opacity: 0.85;
    }
    [data-theme="dark"] .cv-btn.locked { color: #fbbf24; }
    @media (max-width: 600px) {
      .cv-item { grid-template-columns: 68px minmax(0, 1fr); }
      .cv-thumb-box { width: 68px; height: 68px; }
      .cv-item-actions { grid-column: 1 / -1; flex-direction: row; justify-content: flex-end; }
      .cv-btn { width: 100%; }
    }
    .cv-empty {
      padding: 36px 16px; text-align: center; border-radius: 14px;
      background: rgb(var(--theme-surface)); border: 1px dashed rgb(var(--theme-border));
      color: rgb(var(--theme-muted)); font-size: 13px;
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
    status: "pending", // pending | ready | waiting_nn | all | done
    search: "",
    data: null,
    loading: false,
    busyKeys: new Set(),
    abortCtrl: null,
  };

  let searchTimer = null;

  function filteredGroups() {
    const groups = Array.isArray(state.data?.buyer_groups) ? state.data.buyer_groups : [];
    const q = state.search.trim().toLowerCase();
    const out = [];

    for (const g of groups) {
      const buyerLower = String(g.buyer_nickname || "").toLowerCase();
      const buyerMatches = q && buyerLower.includes(q);
      const items = (g.items || []).filter((it) => {
        const stage = String(it.display_stage || "ready");
        if (state.status === "pending" && stage === "done") return false;
        if (state.status === "ready" && stage !== "ready") return false;
        if (state.status === "waiting_nn" && stage !== "waiting_nn") return false;
        if (state.status === "done" && stage !== "done") return false;
        if (q && !buyerMatches) {
          const hay = [
            it.title,
            it.brand,
            it.sku_code,
            it.buyer_nickname,
            it.store_label,
          ]
            .map((v) => String(v || "").toLowerCase())
            .join(" ");
          if (!hay.includes(q)) return false;
        }
        return true;
      });
      if (items.length) {
        out.push({ ...g, visible_items: items });
      }
    }
    return out;
  }

  function render() {
    if (!container) return;
    const d = state.data || {};
    const total = Number(d.total_count || 0);
    const ready = Number(d.ready_count || 0);
    const waiting = Number(d.waiting_nn_count || 0);
    const done = Number(d.done_count || 0);
    const buyers = Number(d.buyer_count || 0);

    const groups = filteredGroups();
    const statusTabs = [
      ["pending", `미완료 (${ready + waiting})`],
      ["ready", `픽업 가능 (${ready})`],
      ["waiting_nn", `나인티 대기 (${waiting})`],
      ["done", `완료 (${done})`],
      ["all", `전체 (${total})`],
    ];

    const groupsHtml = state.loading && !state.data
      ? `<div class="cv-empty">구매자별 통합 데이터를 불러오는 중...</div>`
      : !groups.length
        ? `<div class="cv-empty">표시할 밴드 판매 상품이 없습니다.</div>`
        : groups
            .map((g) => {
              const itemsHtml = g.visible_items
                .map((it) => {
                  const stage = String(it.display_stage || "ready");
                  const sid = String(it.source_store || "damine");
                  const key = String(it.item_key || "");
                  const busy = state.busyKeys.has(`${sid}:${key}`);
                  const thumb = photoThumbUrl(it, client);
                  const storeCls = sid === "damine" ? "damine" : "ninety_nine";
                  const storeText = sid === "damine" ? "다미네" : "나인티나인";
                  const stagePill =
                    stage === "waiting_nn"
                      ? `<span class="cv-stage-pill waiting">⏳ 나인티 픽업 대기중</span>`
                      : stage === "done"
                        ? `<span class="cv-stage-pill done">✓ 픽업완료</span>`
                        : sid === "ninety_nine"
                          ? `<span class="cv-stage-pill unlocked">✓ 나인티 픽업됨 · 통합 대기</span>`
                          : "";
                  const actionBtn =
                    stage === "waiting_nn"
                      ? `<button type="button" class="cv-btn locked" disabled aria-disabled="true" title="나인티나인 매장에서 먼저 픽업 완료해야 처리할 수 있습니다.">🔒 나인티 대기중</button>`
                      : stage === "done"
                        ? `<button type="button" class="cv-btn done" data-cv-toggle="1" data-store="${escapeHtml(sid)}" data-key="${escapeHtml(key)}" data-next="0" ${busy ? "disabled" : ""}>${busy ? "처리 중..." : "↩ 완료 취소"}</button>`
                        : `<button type="button" class="cv-btn ready" data-cv-toggle="1" data-store="${escapeHtml(sid)}" data-key="${escapeHtml(key)}" data-next="1" ${busy ? "disabled" : ""}>${busy ? "처리 중..." : "✓ 픽업완료"}</button>`;

                  const soldAtShort = String(it.sold_at || "").slice(5, 16).replace("T", " ");
                  return `
                    <div class="cv-item stage-${escapeHtml(stage === "waiting_nn" ? "waiting" : stage)}">
                      <div class="cv-thumb-box" data-cv-photo="1" data-store="${escapeHtml(sid)}" data-key="${escapeHtml(key)}">
                        ${
                          thumb
                            ? `<img src="${escapeHtml(thumb)}" alt="" loading="lazy" decoding="async" />`
                            : `<div class="cv-thumb-empty">사진 없음</div>`
                        }
                        ${stage === "done" ? `<div class="cv-done-stamp">픽업완료</div>` : ""}
                      </div>
                      <div class="cv-item-body">
                        <div class="cv-item-badges">
                          <span class="cv-store-tag ${storeCls}">${storeText}</span>
                          ${stagePill}
                        </div>
                        <div class="cv-item-title">${escapeHtml(it.title || "(제목 없음)")}</div>
                        <div class="cv-item-meta">
                          <strong>${formatKrw(it.sold_price_krw)}</strong>
                          ${it.brand ? `<span>${escapeHtml(it.brand)}</span>` : ""}
                          ${it.size ? `<span>사이즈 ${escapeHtml(it.size)}</span>` : ""}
                          ${soldAtShort ? `<span>${escapeHtml(soldAtShort)}</span>` : ""}
                        </div>
                      </div>
                      <div class="cv-item-actions">${actionBtn}</div>
                    </div>
                  `;
                })
                .join("");

              return `
                <article class="cv-group ${g.all_done ? "all-done" : ""}">
                  <header class="cv-group-head">
                    <div class="cv-buyer-title">
                      <span>👤 ${escapeHtml(g.buyer_nickname)}</span>
                      ${g.damine_count ? `<span class="cv-store-tag damine">다미네 ${g.damine_count}</span>` : ""}
                      ${g.nn_count ? `<span class="cv-store-tag ninety_nine">나인티 ${g.nn_count}</span>` : ""}
                      ${g.waiting_nn_count ? `<span class="cv-stage-pill waiting">⏳ 대기 ${g.waiting_nn_count}</span>` : ""}
                    </div>
                    <div class="cv-buyer-meta">
                      <span>완료 ${g.done_count}/${g.item_count}</span>
                      <span>·</span>
                      <strong>${formatKrw(g.subtotal_krw)}</strong>
                    </div>
                  </header>
                  <div class="cv-items">${itemsHtml}</div>
                </article>
              `;
            })
            .join("");

    container.innerHTML = `
      <div class="cv-wrap">
        <div class="cv-toolbar">
          <div class="store-tabs" role="tablist" aria-label="통합 픽업 상태">
            ${statusTabs
              .map(
                ([k, label]) =>
                  `<button type="button" class="store-tab ${state.status === k ? "active" : ""}" data-cv-status="${k}">${escapeHtml(label)}</button>`,
              )
              .join("")}
          </div>
          <select id="cvPeriodSelect" class="select" style="width:auto;min-width:96px;">
            <option value="today" ${state.period === "today" ? "selected" : ""}>오늘</option>
            <option value="3d" ${state.period === "3d" ? "selected" : ""}>최근 3일</option>
            <option value="7d" ${state.period === "7d" ? "selected" : ""}>최근 7일</option>
            <option value="30d" ${state.period === "30d" ? "selected" : ""}>최근 30일</option>
          </select>
          <input id="cvSearchInput" class="input" style="flex:1;min-width:160px;" placeholder="구매자 · 상품명 · 브랜드 검색..." value="${escapeHtml(state.search)}" />
        </div>

        <div class="cv-kpis">
          <div class="cv-kpi">
            <div class="cv-kpi-label">밴드 통합 상품</div>
            <div class="cv-kpi-val">${total}</div>
            <div class="cv-kpi-sub">구매자 ${buyers}명</div>
          </div>
          <div class="cv-kpi">
            <div class="cv-kpi-label">지금 픽업 가능</div>
            <div class="cv-kpi-val" style="color:var(--accent-emerald,#10b981);">${ready}</div>
            <div class="cv-kpi-sub">다미네 + 나인티 완료분</div>
          </div>
          <div class="cv-kpi">
            <div class="cv-kpi-label">나인티 픽업 대기</div>
            <div class="cv-kpi-val" style="color:var(--accent-amber,#f59e0b);">${waiting}</div>
            <div class="cv-kpi-sub">나인티 픽업 후 해제</div>
          </div>
          <div class="cv-kpi">
            <div class="cv-kpi-label">통합 픽업 완료</div>
            <div class="cv-kpi-val">${done}</div>
            <div class="cv-kpi-sub">${formatKrw(d.total_revenue_krw || 0)}</div>
          </div>
        </div>

        <div class="cv-groups">${groupsHtml}</div>
      </div>
    `;

    bindEvents();
  }

  function findItem(sourceStore, itemKey) {
    const items = Array.isArray(state.data?.items) ? state.data.items : [];
    return items.find(
      (it) => String(it.source_store || "") === sourceStore && String(it.item_key || "") === itemKey,
    );
  }

  async function handleToggle(sourceStore, itemKey, nextPicked) {
    const busyId = `${sourceStore}:${itemKey}`;
    if (state.busyKeys.has(busyId)) return;
    state.busyKeys.add(busyId);
    render();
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
        state.status = btn.dataset.cvStatus || "pending";
        render();
      });
    });

    const periodEl = container.querySelector("#cvPeriodSelect");
    if (periodEl) {
      periodEl.addEventListener("change", () => {
        state.period = periodEl.value || "7d";
        load({ force: true });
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

    container.querySelectorAll("[data-cv-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = btn.dataset.store || "";
        const key = btn.dataset.key || "";
        const nextPicked = btn.dataset.next === "1";
        handleToggle(sid, key, nextPicked);
      });
    });

    container.querySelectorAll("[data-cv-photo]").forEach((box) => {
      box.addEventListener("click", () => {
        if (!lightbox) return;
        const sid = box.dataset.store || "";
        const key = box.dataset.key || "";
        const item = findItem(sid, key);
        if (!item) return;
        const urls = photoOrigUrls(item, client);
        if (urls.length) {
          lightbox.open(urls, item.title || "상품 사진", 0);
        }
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

    const url = `/api/consolidated/buyer-view?period=${encodeURIComponent(state.period)}`;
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
    refresh: () => load({ force: true }),
    getState: () => ({ ...state }),
  };
}
