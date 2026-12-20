/**
 * Store Pickup Floor App v4.1 — Summary bar, list rendering, pickup toggles, and data loading.
 */
import { escapeHtml, formatKrw, photoOrigUrls } from "/shared/api.js?v=341";
import { renderSkeletonCards } from "/shared/gestures.js?v=341";
import { showToast } from "/shared/hud.js";
import {
  buyerLabel,
  channelMeta,
  client,
  haptic,
  hooks,
  lightbox,
  openAuth,
  pickupListEl,
  state,
  toastHost,
} from "../core/context.js?v=341";
import { enqueueOfflineToggle, flushOfflineQueue, readOfflineQueue, syncOfflineQueueBadge } from "./offline_queue.js?v=341";
import { getDateScopedItems, renderDateStrip } from "./date_strip.js?v=341";
import {
  bindPhotoCarousels,
  buildItemCardHtml,
  bumpComboStreak,
  openItemDetailSheet,
  triggerProgressCelebration,
} from "./cards.js?v=341";

export function updateSummaryBar({ celebrate = false } = {}) {
  const scopedItems = getDateScopedItems().filter(
    (i) => !(i.cancelled || i.is_cancelled || i.sale_cancelled || String(i.status || "").toUpperCase() === "CANCELLED"),
  );
  const total = scopedItems.length;
  const doneItems = scopedItems.filter((i) => Boolean(i.picked_up));
  const pendingItems = scopedItems.filter((i) => !i.picked_up);
  const doneCount = doneItems.length;
  const pendingCount = pendingItems.length;
  const pct = total > 0 ? Math.round((doneCount / total) * 100) : 0;

  const pendingSum = pendingItems.reduce((acc, i) => acc + Number(i.sold_price_krw || 0), 0);
  const doneSum = doneItems.reduce((acc, i) => acc + Number(i.sold_price_krw || 0), 0);

  document.getElementById("kpiTotal").textContent = String(total);
  document.getElementById("kpiPending").textContent = String(pendingCount);
  document.getElementById("kpiDone").textContent = String(doneCount);

  const wrapEl = document.getElementById("pickupProgressWrap");
  const labelEl = document.getElementById("pickupProgressLabel");
  const amtEl = document.getElementById("pickupAmountSummary");
  const fillEl = document.getElementById("pickupProgressFill");

  if (wrapEl) wrapEl.classList.toggle("all-clear", total > 0 && pct === 100);
  if (labelEl) {
    labelEl.textContent =
      total > 0 && pct === 100
        ? `🎉 올클리어 100% (${doneCount} / ${total})`
        : `진행률 ${pct}% (${doneCount} / ${total})`;
  }
  if (amtEl) amtEl.textContent = `대기 ${formatKrw(pendingSum)} · 완료 ${formatKrw(doneSum)}`;
  if (fillEl) fillEl.style.width = `${pct}%`;

  if (celebrate && total > 0) {
    const prev = state.lastPct;
    const hitMilestone =
      (prev < 25 && pct >= 25) ||
      (prev < 50 && pct >= 50) ||
      (prev < 75 && pct >= 75) ||
      (prev < 100 && pct === 100);
    triggerProgressCelebration(pct, hitMilestone);
    if (prev < 100 && pct === 100) {
      haptic([35, 45, 35, 45, 80]);
      showToast(toastHost, "🎉 오늘 픽업 100% 올클리어! 수고하셨습니다!", { durationMs: 4200 });
    } else if (prev < 75 && pct >= 75) {
      showToast(toastHost, "⚡ 75% 돌파! 거의 다 끝났어요!", { durationMs: 2600 });
    } else if (prev < 50 && pct >= 50) {
      showToast(toastHost, "🔥 절반 돌파! 페이스 좋아요!", { durationMs: 2600 });
    } else if (prev < 25 && pct >= 25) {
      showToast(toastHost, "✨ 25% 달성! 순조롭게 출발!", { durationMs: 2400 });
    }
  }
  state.lastPct = pct;
}

export function renderList({ celebrate = false } = {}) {
  renderDateStrip();
  updateSummaryBar({ celebrate });
  syncOfflineQueueBadge();

  const q = state.query.trim().toLowerCase();
  const visible = getDateScopedItems().filter((it) => {
    const cancelled = Boolean(it.cancelled || it.is_cancelled || it.sale_cancelled);
    if (state.statusFilter === "pending" && (it.picked_up || cancelled)) return false;
    if (state.statusFilter === "done" && (!it.picked_up || cancelled)) return false;
    if (!q) return true;
    const hay = `${it.title || ""} ${it.brand || ""} ${buyerLabel(it)} ${it.sku_code || ""}`.toLowerCase();
    return hay.includes(q);
  });

  const batchBtn = document.getElementById("batchCompleteBtn");
  const visiblePending = visible.filter((it) => !it.picked_up && !(it.cancelled || it.is_cancelled || it.sale_cancelled));
  if (batchBtn) {
    if (state.statusFilter === "pending" && visiblePending.length >= 2) {
      batchBtn.style.display = "inline-flex";
      batchBtn.textContent = `✓ ${visiblePending.length}건 일괄 완료`;
      batchBtn.onclick = () => {
        if (!window.confirm(`현재 화면의 미픽업 ${visiblePending.length}건을 모두 픽업 완료 처리할까요?`)) {
          return;
        }
        void batchTogglePickup(visiblePending, true);
      };
    } else {
      batchBtn.style.display = "none";
      batchBtn.onclick = null;
    }
  }

  if (!visible.length) {
    const cm = channelMeta(state.channel);
    pickupListEl.innerHTML = `<div class="card" style="grid-column:1/-1;text-align:center;color:rgb(var(--theme-muted));padding:28px;">선택한 조건(${escapeHtml(cm.full)})에 맞는 상품이 없습니다.</div>`;
    return;
  }

  pickupListEl.innerHTML = visible.map((it, idx) => buildItemCardHtml(it, idx)).join("");

  pickupListEl.querySelectorAll(".photo-open-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const item = visible[Number(btn.dataset.idx)];
      if (!item) return;
      const urls = photoOrigUrls(item, client);
      if (urls.length) {
        lightbox.open(urls, `${item.title || ""} · @${buyerLabel(item)}`, 0);
      }
    });
  });

  pickupListEl.querySelectorAll(".detail-open-hit").forEach((el) => {
    el.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      const item = visible[Number(el.dataset.idx)];
      openItemDetailSheet(item);
    });
  });

  pickupListEl.querySelectorAll(".toggle-btn").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        await togglePickup(btn.dataset.ch, btn.dataset.key, btn.dataset.next === "1");
      } finally {
        btn.disabled = false;
      }
    });
  });

  bindPhotoCarousels(visible);
}

export async function batchTogglePickup(itemsList, picked_up) {
  haptic([30, 35, 50]);
  const storeId = state.activeStore;
  let queued = 0;
  let failed = 0;
  for (const it of itemsList) {
    it.picked_up = picked_up;
  }
  if (picked_up) bumpComboStreak(itemsList.length);
  renderList({ celebrate: picked_up });

  for (const it of itemsList) {
    const ch = it.channel_code || state.channel;
    try {
      await client.apiFetch(`/api/stores/${encodeURIComponent(storeId)}/pickup/toggle`, {
        method: "POST",
        body: JSON.stringify({ channel_code: ch, item_key: it.item_key, picked_up }),
      });
    } catch (err) {
      if (err?.status === 401 || err?.status === 403) {
        state.sse?.close();
        state.sse = null;
        openAuth("토큰이 만료되었습니다. 새 토큰을 입력하세요.");
        return;
      }
      if (err?.status && err.status >= 400 && err.status < 500) {
        it.picked_up = !picked_up;
        failed += 1;
      } else {
        enqueueOfflineToggle({ store_id: storeId, channel_code: ch, item_key: it.item_key, picked_up });
        queued += 1;
      }
    }
  }
  if (failed > 0) renderList();
  client.invalidateCache(`/api/stores/${encodeURIComponent(storeId)}`);
  client.invalidateCache("/api/consolidated/");
  showToast(
    toastHost,
    failed > 0
      ? `${itemsList.length}건 중 ${failed}건 처리 실패${queued > 0 ? `, ${queued}건 오프라인 저장` : ""}`
      : queued > 0
        ? `${itemsList.length}건 중 ${queued}건은 오프라인 대기열에 저장되었습니다.`
        : `${itemsList.length}건을 일괄 픽업 완료했습니다.`,
    { kind: failed > 0 ? "error" : queued > 0 ? "warning" : "success" },
  );
}

export async function togglePickup(channel_code, item_key, picked_up) {
  const storeId = state.activeStore;
  const target = state.items.find((x) => x.item_key === item_key);
  if (target) target.picked_up = picked_up;
  haptic(picked_up ? [24, 30, 42] : 18);
  if (picked_up) bumpComboStreak(1);
  renderList({ celebrate: picked_up });

  const cardEl = pickupListEl.querySelector(`[data-card-key="${CSS.escape(item_key)}"]`);
  if (cardEl && picked_up) {
    cardEl.classList.add("just-completed");
    const mediaWrap = cardEl.querySelector(".pickup-carousel-wrap");
    if (mediaWrap) {
      const pop = document.createElement("span");
      pop.className = "card-check-pop";
      pop.textContent = "✓";
      mediaWrap.appendChild(pop);
      window.setTimeout(() => pop.remove(), 540);
    }
  }

  try {
    await client.apiFetch(`/api/stores/${encodeURIComponent(storeId)}/pickup/toggle`, {
      method: "POST",
      body: JSON.stringify({ channel_code, item_key, picked_up }),
    });
    client.invalidateCache(`/api/stores/${encodeURIComponent(storeId)}`);
    client.invalidateCache("/api/consolidated/");
    showToast(toastHost, picked_up ? "픽업 완료! (+1)" : "픽업 대기로 되돌렸습니다.", {
      kind: picked_up ? "success" : "info",
      durationMs: 3500,
      actionLabel: "되돌리기",
      onAction: () => {
        void togglePickup(channel_code, item_key, !picked_up);
      },
    });
  } catch (err) {
    if (err?.status === 401) {
      state.sse?.close();
      state.sse = null;
      openAuth("토큰이 만료되었습니다. 새 토큰을 입력하세요.");
      return;
    }
    if (err?.status && err.status < 500) {
      if (target) target.picked_up = !picked_up;
      renderList();
      showToast(toastHost, `픽업 처리 오류: ${err?.message || err}`, { kind: "error" });
      return;
    }
    enqueueOfflineToggle({ store_id: storeId, channel_code, item_key, picked_up });
    showToast(toastHost, "통신 지연으로 기기에 임시 저장했습니다. 연결 시 자동 반영됩니다.", {
      kind: "warning",
      durationMs: 4200,
    });
  }
}

let pickupLoadAbort = null;
let pickupLoadSeq = 0;
let pickupSseTimer = null;
let pickupSearchTimer = null;

export function schedulePickupReload(delayMs = 450) {
  if (state.activeStore) {
    client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
  }
  if (pickupSseTimer) clearTimeout(pickupSseTimer);
  pickupSseTimer = window.setTimeout(() => {
    pickupSseTimer = null;
    if (!document.hidden) void loadPickup();
  }, delayMs);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && client.getToken() && state.activeStore) {
    client.invalidateCache(`/api/stores/${encodeURIComponent(state.activeStore)}`);
    client.invalidateCache("/api/consolidated/");
    if (typeof hooks.refreshActiveSessionOrPickup === "function") {
      hooks.refreshActiveSessionOrPickup();
    } else {
      void loadPickup();
    }
  }
});

client.startBuildVersionWatch((newBuild) => {
  showToast(toastHost, `새 버전(${newBuild})이 반영되었습니다.`, {
    kind: "info",
    durationMs: 0,
    actionLabel: "새로고침",
    onAction: () => window.location.reload(),
  });
});

export async function loadPickup() {
  if (!state.activeStore) return;
  if (pickupLoadAbort) {
    try {
      pickupLoadAbort.abort();
    } catch {
      // Ignore abort errors.
    }
  }
  const ac = new AbortController();
  pickupLoadAbort = ac;
  const seq = ++pickupLoadSeq;
  const sid = encodeURIComponent(state.activeStore);
  const dateParam = state.customDate ? `&date=${encodeURIComponent(state.customDate)}` : "";
  const reqPath = `/api/stores/${sid}/pickup/sold?channel=${encodeURIComponent(state.channel)}&period=${encodeURIComponent(state.period)}${dateParam}`;
  const cachedRes = client.getCached(reqPath, 30000);
  if (cachedRes && Array.isArray(cachedRes.items)) {
    const pendingMap = new Map(
      readOfflineQueue()
        .filter((q) => q.store_id === state.activeStore)
        .map((q) => [q.item_key, q.picked_up]),
    );
    state.items = cachedRes.items.map((it) =>
      pendingMap.has(it.item_key) ? { ...it, picked_up: pendingMap.get(it.item_key) } : it,
    );
    renderList();
  } else if (!state.items.length) {
    pickupListEl.innerHTML = renderSkeletonCards(6);
  }
  await flushOfflineQueue();
  if (ac.signal.aborted || seq !== pickupLoadSeq) return;
  try {
    const res = await client.apiFetchCached(reqPath, { signal: ac.signal });
    if (ac.signal.aborted || seq !== pickupLoadSeq) return;
    const pendingMap = new Map(
      readOfflineQueue()
        .filter((q) => q.store_id === state.activeStore)
        .map((q) => [q.item_key, q.picked_up]),
    );
    state.items = (res.items || []).map((it) =>
      pendingMap.has(it.item_key) ? { ...it, picked_up: pendingMap.get(it.item_key) } : it,
    );
    renderList();
  } catch (err) {
    if (err?.name === "AbortError" || ac.signal.aborted || seq !== pickupLoadSeq) {
      return;
    }
    if (err?.status === 401) {
      state.sse?.close();
      state.sse = null;
      openAuth("토큰이 만료되었거나 폐기되었습니다. 새 토큰을 입력하세요.");
      return;
    }
    showToast(toastHost, `픽업 목록 불러오기 실패: ${err?.message || "네트워크 오류"}`, {
      durationMs: 4000,
      actionLabel: "다시 시도",
      onAction: () => void loadPickup(),
    });
  } finally {
    if (pickupLoadAbort === ac) pickupLoadAbort = null;
  }
}

export async function cancelSale(channel_code, item_key, sku_id = "", reason = "판매불가") {
  const sid = state.activeStore;
  try {
    await client.apiFetch(`/api/stores/${encodeURIComponent(sid)}/pickup/cancel-sale`, {
      method: "POST",
      body: JSON.stringify({ channel_code, item_key, sku_id, reason }),
    });
    haptic(30);
    const target = state.items.find((x) => x.item_key === item_key);
    if (target) {
      target.cancelled = true;
      target.cancel_reason = reason;
    }
    client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`);
    client.invalidateCache("/api/consolidated/");
    showToast(toastHost, `판매취소 처리 완료 (${reason})`, { kind: "warning" });
    await loadPickup();
  } catch (err) {
    showToast(toastHost, `판매취소 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
  }
}

