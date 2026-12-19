/**
 * Store Pickup Floor App v4.1 — Card templates (compact & large), photo carousels, detail sheet, and celebration FX.
 */
import { escapeHtml, formatKrw, photoOrigUrls, photoThumbUrl } from "/shared/api.js?v=341";
import {
  buyerLabel,
  channelMeta,
  client,
  getCardPhotoUrls,
  haptic,
  hooks,
  lightbox,
  pickupListEl,
  sheet,
  state,
  storeLabel,
} from "../core/context.js?v=341";

export function triggerProgressCelebration(pct, isMilestone = false) {
  const wrap = document.getElementById("pickupProgressWrap");
  const burstHost = document.getElementById("progressBurstHost");
  if (wrap) {
    wrap.classList.remove("milestone-glow");
    void wrap.offsetWidth;
    wrap.classList.add("milestone-glow");
    window.setTimeout(() => wrap.classList.remove("milestone-glow"), 900);
  }
  if (!burstHost) return;
  const colors = ["#10b981", "#34d399", "#f59e0b", "#38bdf8", "#f43f5e", "#a855f7"];
  const count = isMilestone ? 18 : 10;
  const originX = Math.max(8, Math.min(92, pct));
  for (let i = 0; i < count; i += 1) {
    const dot = document.createElement("span");
    dot.className = "confetti-dot";
    dot.style.left = `${originX}%`;
    dot.style.top = "60%";
    dot.style.background = colors[i % colors.length];
    const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.4;
    const dist = (isMilestone ? 48 : 28) + Math.random() * 28;
    dot.style.setProperty("--dx", `${Math.round(Math.cos(angle) * dist)}px`);
    dot.style.setProperty("--dy", `${Math.round(Math.sin(angle) * dist - 14)}px`);
    burstHost.appendChild(dot);
    window.setTimeout(() => dot.remove(), 760);
  }
}

export function bumpComboStreak(addedCount = 1) {
  const now = Date.now();
  if (now - state.lastComboAt > 45000) {
    state.comboCount = 0;
  }
  state.comboCount += addedCount;
  state.lastComboAt = now;
  const badge = document.getElementById("comboBadge");
  if (badge) {
    if (state.comboCount >= 2) {
      const icon = state.comboCount >= 10 ? "👑" : state.comboCount >= 5 ? "⚡" : "🔥";
      badge.textContent = `${icon} ${state.comboCount}연속!`;
      badge.style.display = "inline-flex";
      badge.style.animation = "none";
      void badge.offsetWidth;
      badge.style.animation = "";
    } else {
      badge.style.display = "none";
    }
  }
}

export function openItemDetailSheet(item) {
  if (!item) return;
  const origUrls = photoOrigUrls(item, client);
  const picked = Boolean(item.picked_up);
  const buyer = buyerLabel(item);
  const chCode = item.channel_code || state.channel;
  const chInfo = channelMeta(chCode);
  const chLabel = `${chInfo.icon} ${chInfo.full}`;
  const galleryHtml = origUrls.length
    ? `<div class="pickup-gallery-strip">${origUrls
        .map(
          (url, i) => `<button type="button" class="sheet-gallery-thumb" data-gidx="${i}">
            <img src="${escapeHtml(url)}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" />
          </button>`,
        )
        .join("")}</div>`
    : `<div style="padding:20px;text-align:center;color:rgb(var(--theme-muted));background:rgb(var(--theme-surface));border-radius:12px;">등록된 사진이 없습니다.</div>`;

  const bodyHtml = `
    <div style="display:flex;flex-direction:column;gap:12px;">
      ${galleryHtml}
      <div class="kpi-tile" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12px;">
        <div><span style="color:rgb(var(--theme-muted));">구매자</span><div style="font-weight:800;margin-top:2px;">@${escapeHtml(buyer)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매가</span><div style="font-weight:800;margin-top:2px;font-variant-numeric:tabular-nums;">${formatKrw(item.sold_price_krw)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매 채널</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(chLabel)}</div></div>
        <div><span style="color:rgb(var(--theme-muted));">판매 일시</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(String(item.sold_at || "-").replace("T", " ").slice(0, 16))}</div></div>
        ${item.sku_code ? `<div><span style="color:rgb(var(--theme-muted));">1:1 연결 SKU</span><div style="font-weight:700;margin-top:2px;font-family:var(--font-mono);">${escapeHtml(item.sku_code)}</div></div>` : `<div><span style="color:rgb(var(--theme-muted));">원장 1:1 대조</span><div style="font-weight:700;margin-top:2px;color:var(--accent-amber);">⚠ 미매칭 확인필요</div></div>`}
        ${item.bunjang_pid ? `<div><span style="color:rgb(var(--theme-muted));">번개장터 상태</span><div style="font-weight:700;margin-top:2px;">${item.bunjang_hidden ? "🙈 숨김완료" : "⚡ 노출중"} (${escapeHtml(item.bunjang_pid)})</div></div>` : ""}
        ${item.brand ? `<div><span style="color:rgb(var(--theme-muted));">브랜드</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(item.brand)}</div></div>` : ""}
        ${item.size ? `<div><span style="color:rgb(var(--theme-muted));">사이즈</span><div style="font-weight:700;margin-top:2px;">${escapeHtml(item.size)}</div></div>` : ""}
      </div>
    </div>
  `;

  const isCancelled = Boolean(
    item.cancelled || item.is_cancelled || item.sale_cancelled || String(item.status || "").toUpperCase() === "CANCELLED",
  );
  const footerHtml = isCancelled
    ? `<span class="chip err" style="flex:1;justify-content:center;height:44px;font-size:13px;">✕ 판매취소 처리된 상품</span>
       ${origUrls.length ? `<button type="button" id="sheetZoomAllBtn" class="btn" style="height:44px;">🔍 사진 확대 (${origUrls.length})</button>` : ""}`
    : `
    <button type="button" id="sheetTogglePickupBtn" class="btn ${picked ? "" : "btn-emerald"}" style="flex:1;height:44px;font-size:14px;">
      ${picked ? "↩ 픽업 대기로 되돌리기" : "✓ 픽업 완료 처리"}
    </button>
    ${origUrls.length ? `<button type="button" id="sheetZoomAllBtn" class="btn" style="height:44px;">🔍 사진 확대 (${origUrls.length})</button>` : ""}
    <button type="button" id="sheetCancelSaleBtn" class="btn btn-danger" style="height:44px;">✕ 판매취소</button>
  `;

  sheet.open({
    title: item.title || item.item_key,
    subtitle: `${storeLabel(state.activeStore)} · ${picked ? "픽업 완료" : "픽업 대기"}`,
    html: bodyHtml,
    footerHtml,
    onMount: ({ bodyEl, footerEl, close }) => {
      bodyEl.querySelectorAll(".sheet-gallery-thumb").forEach((btn) => {
        btn.addEventListener("click", () => {
          lightbox.open(origUrls, `${item.title || ""} · @${buyer}`, Number(btn.dataset.gidx || 0));
        });
      });
      footerEl.querySelector("#sheetZoomAllBtn")?.addEventListener("click", () => {
        lightbox.open(origUrls, `${item.title || ""} · @${buyer}`, 0);
      });
      footerEl.querySelector("#sheetTogglePickupBtn")?.addEventListener("click", async () => {
        close(false);
        await hooks.togglePickup(item.channel_code || state.channel, item.item_key, !picked);
      });
      footerEl.querySelector("#sheetCancelSaleBtn")?.addEventListener("click", async () => {
        const title = item.title || item.item_key;
        if (
          !window.confirm(
            `[${title}]\n피치 못하게 판매 불가능한 상품으로 '판매취소' 처리할까요?\n(원장 판매 상태 복구 및 구매자 통합 목록에 취소 표시됩니다.)`,
          )
        ) {
          return;
        }
        const reasonPrompt = window.prompt(
          "판매취소 사유를 입력하세요 (예: 노쇼, 분실/파손, 단순변심):",
          "판매불가/노쇼",
        );
        if (reasonPrompt === null) return;
        close(false);
        if (typeof hooks.cancelSale === "function") {
          await hooks.cancelSale(
            item.channel_code || state.channel,
            item.item_key,
            item.sku_id || "",
            reasonPrompt.trim() || "판매불가",
          );
        }
      });
    },
  });
}

export function buildCompactCardHtml(it, idx) {
  const photos = getCardPhotoUrls(it);
  const thumbUrl = photos[0] || "";
  const picked = Boolean(it.picked_up);
  const cancelled = Boolean(it.cancelled || it.is_cancelled || it.sale_cancelled);
  const buyer = buyerLabel(it);
  const photoCountBadge =
    photos.length > 1 ? `<span class="photo-count-pill">+${photos.length - 1}</span>` : "";
  return `<article class="card" style="display:flex;gap:12px;align-items:center;margin:0;${picked || cancelled ? "opacity:0.74;" : ""}">
    <button type="button" class="photo-open-btn" data-idx="${idx}" style="position:relative;padding:0;border:none;background:none;cursor:pointer;flex-shrink:0;" aria-label="사진 확대 보기">
      ${
        thumbUrl
          ? `<img class="pickup-thumb" src="${escapeHtml(thumbUrl)}" alt="" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" style="width:76px;height:76px;object-fit:cover;border-radius:10px;border:1px solid rgb(var(--theme-line));display:block;" />${photoCountBadge}`
          : `<div style="width:76px;height:76px;border-radius:10px;background:rgb(var(--theme-surface));display:grid;place-items:center;font-size:22px;">🧥</div>`
      }
    </button>
    <div class="detail-open-hit" data-idx="${idx}" style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;cursor:pointer;">
      <div style="font-weight:800;font-size:13px;line-height:1.3;">${escapeHtml(it.title || it.item_key)}</div>
      <div style="font-size:12px;color:rgb(var(--theme-muted));">@${escapeHtml(buyer)} · <strong style="color:rgb(var(--theme-ink));font-variant-numeric:tabular-nums;">${formatKrw(it.sold_price_krw)}</strong></div>
      <div style="display:flex;align-items:center;gap:6px;margin-top:4px;flex-wrap:wrap;">
        ${
          cancelled
            ? `<span class="chip err">✕ 판매취소${it.cancel_reason ? ` (${escapeHtml(it.cancel_reason)})` : ""}</span>`
            : `<button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn"
          data-ch="${escapeHtml(it.channel_code || state.channel)}"
          data-key="${escapeHtml(it.item_key)}"
          data-next="${picked ? "0" : "1"}">
          ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
        </button>`
        }
        ${(() => {
          const cm = channelMeta(it.channel_code || state.channel);
          return `<span class="chip ${cm.cls}">${cm.icon} ${escapeHtml(cm.label)}</span>`;
        })()}
        ${it.sku_code ? `<span class="chip sky" style="font-family:var(--font-mono);">${escapeHtml(it.sku_code)}</span>` : `<span class="chip warn">⚠ 1:1 미매칭</span>`}
        ${it.bunjang_pid ? `<span class="chip ${it.bunjang_hidden ? "emerald" : "warn"}">${it.bunjang_hidden ? "번장 숨김" : "번장 노출중"}</span>` : ""}
      </div>
    </div>
  </article>`;
}

export function buildLargeCardHtml(it, idx) {
  const photos = getCardPhotoUrls(it);
  const total = photos.length;
  const curIdx = total ? ((state.carouselIndexMap.get(it.item_key) || 0) % total + total) % total : 0;
  const prevIdx = total ? (curIdx - 1 + total) % total : 0;
  const nextIdx = total ? (curIdx + 1) % total : 0;
  const currentUrl = photos[curIdx] || "";
  const picked = Boolean(it.picked_up);
  const cancelled = Boolean(it.cancelled || it.is_cancelled || it.sale_cancelled);
  const buyer = buyerLabel(it);
  const multi = total > 1;
  const dotsHtml = multi
    ? `<div class="carousel-dots">${photos
        .slice(0, 8)
        .map((_, d) => `<span class="carousel-dot ${d === curIdx % 8 ? "active" : ""}"></span>`)
        .join("")}</div>`
    : "";

  const mediaHtml = multi
    ? `<div class="carousel-track">
        <div class="carousel-slide"><img src="${escapeHtml(photos[prevIdx])}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" class="pickup-large-img carousel-img-prev" draggable="false" /></div>
        <div class="carousel-slide"><img src="${escapeHtml(currentUrl)}" alt="" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" class="pickup-large-img pickup-thumb carousel-img-cur" draggable="false" /></div>
        <div class="carousel-slide"><img src="${escapeHtml(photos[nextIdx])}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" class="pickup-large-img carousel-img-next" draggable="false" /></div>
      </div>`
    : currentUrl
      ? `<img src="${escapeHtml(currentUrl)}" alt="" referrerpolicy="no-referrer" ${idx < 6 ? 'fetchpriority="high"' : 'loading="lazy"'} decoding="async" class="pickup-large-img pickup-thumb carousel-img-cur" draggable="false" />`
      : `<div class="pickup-large-empty">🧥</div>`;

  return `<article class="card pickup-card-large ${picked ? "is-picked" : ""}" data-card-key="${escapeHtml(it.item_key)}" ${cancelled ? 'style="opacity:0.78;"' : ""}>
    <div class="pickup-carousel-wrap" data-idx="${idx}" data-key="${escapeHtml(it.item_key)}" data-total="${total}">
      ${mediaHtml}
      ${multi ? `<button type="button" class="carousel-arrow prev" data-dir="-1" aria-label="이전 사진">‹</button><button type="button" class="carousel-arrow next" data-dir="1" aria-label="다음 사진">›</button>` : ""}
      ${multi ? `<span class="photo-count-pill carousel-counter">${curIdx + 1} / ${total}</span>` : ""}
      ${dotsHtml}
      <span class="pickup-status-pill ${cancelled ? "cancelled" : picked ? "done" : "pending"}" ${cancelled ? 'style="background:rgba(244,63,94,0.92);color:#fff;"' : ""}>${cancelled ? "취소" : picked ? "완료" : "대기"}</span>
    </div>
    <div class="detail-open-hit pickup-large-body" data-idx="${idx}">
      <div class="pickup-large-title">${escapeHtml(it.title || it.item_key)}</div>
      <div class="pickup-large-meta">
        <span>👤 @${escapeHtml(buyer)}</span>
        <strong style="font-variant-numeric:tabular-nums;">${formatKrw(it.sold_price_krw)}</strong>
      </div>
      <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;">
        ${(() => {
          const cm = channelMeta(it.channel_code || state.channel);
          return `<span class="chip ${cm.cls}">${cm.icon} ${escapeHtml(cm.label)}</span>`;
        })()}
        ${it.brand ? `<span class="chip">${escapeHtml(it.brand)}</span>` : ""}
        ${it.size ? `<span class="chip">${escapeHtml(it.size)}</span>` : ""}
        ${it.sku_code ? `<span class="chip sky" style="font-family:var(--font-mono);">${escapeHtml(it.sku_code)}</span>` : `<span class="chip warn">⚠ 1:1 미매칭</span>`}
        ${it.bunjang_pid ? `<span class="chip ${it.bunjang_hidden ? "emerald" : "warn"}">${it.bunjang_hidden ? "번장 숨김" : "번장 노출중"}</span>` : ""}
        ${it.sold_at ? `<span style="font-size:11px;color:rgb(var(--theme-muted));font-family:var(--font-mono);margin-left:auto;">${escapeHtml(String(it.sold_at).replace("T", " ").slice(5, 16))}</span>` : ""}
      </div>
    </div>
    ${
      cancelled
        ? `<div class="pickup-large-cta chip err" style="justify-content:center;padding:10px;">✕ 판매취소됨${it.cancel_reason ? ` (${escapeHtml(it.cancel_reason)})` : ""}</div>`
        : `<button type="button" class="btn ${picked ? "" : "btn-emerald"} toggle-btn pickup-large-cta"
      data-ch="${escapeHtml(it.channel_code || state.channel)}"
      data-key="${escapeHtml(it.item_key)}"
      data-next="${picked ? "0" : "1"}">
      ${picked ? "↩ 픽업 취소" : "✓ 픽업 완료"}
    </button>`
    }
  </article>`;
}

export function buildItemCardHtml(it, idx) {
  return state.viewMode === "compact" ? buildCompactCardHtml(it, idx) : buildLargeCardHtml(it, idx);
}

export function bindPhotoCarousels(visibleItems) {
  pickupListEl.querySelectorAll(".pickup-carousel-wrap").forEach((wrap) => {
    const idx = Number(wrap.dataset.idx);
    const item = visibleItems[idx];
    if (!item) return;
    const photos = getCardPhotoUrls(item);
    const total = photos.length;
    const track = wrap.querySelector(".carousel-track");
    const prevImg = wrap.querySelector(".carousel-img-prev");
    const curImg = wrap.querySelector(".carousel-img-cur");
    const nextImg = wrap.querySelector(".carousel-img-next");
    const counterEl = wrap.querySelector(".carousel-counter");
    const dots = Array.from(wrap.querySelectorAll(".carousel-dot"));

    let animating = false;
    let snapTimer = 0;

    const syncSlots = (cur) => {
      const prevIdx = (cur - 1 + total) % total;
      const nextIdx = (cur + 1) % total;
      if (prevImg) prevImg.src = photos[prevIdx];
      if (curImg) curImg.src = photos[cur];
      if (nextImg) nextImg.src = photos[nextIdx];
      if (counterEl) counterEl.textContent = `${cur + 1} / ${total}`;
      dots.forEach((d, i) => d.classList.toggle("active", i === cur % 8));
    };

    const slideTo = (delta) => {
      if (total <= 1 || !track || animating) return;
      animating = true;
      haptic(18);
      const cur = state.carouselIndexMap.get(item.item_key) || 0;
      const next = ((cur + delta) % total + total) % total;
      state.carouselIndexMap.set(item.item_key, next);
      track.classList.add("is-animating");
      track.style.transform = delta > 0 ? "translate3d(-66.666667%, 0, 0)" : "translate3d(0%, 0, 0)";

      const finish = () => {
        window.clearTimeout(snapTimer);
        track.removeEventListener("transitionend", finish);
        track.classList.remove("is-animating");
        syncSlots(next);
        track.style.transform = "translate3d(-33.333333%, 0, 0)";
        animating = false;
      };
      track.addEventListener("transitionend", finish, { once: true });
      snapTimer = window.setTimeout(finish, 290);
    };

    const snapBack = () => {
      if (!track) return;
      track.classList.add("is-animating");
      track.style.transform = "translate3d(-33.333333%, 0, 0)";
      const done = () => {
        track.classList.remove("is-animating");
      };
      track.addEventListener("transitionend", done, { once: true });
      window.setTimeout(done, 270);
    };

    wrap.querySelectorAll(".carousel-arrow").forEach((arrow) => {
      arrow.addEventListener("click", (e) => {
        e.stopPropagation();
        slideTo(Number(arrow.dataset.dir || 1));
      });
    });

    let sx = 0;
    let sy = 0;
    let startAt = 0;
    let lastDx = 0;
    let lockAxis = "";
    let swiped = false;

    wrap.addEventListener(
      "touchstart",
      (e) => {
        if (!e.touches || e.touches.length !== 1 || total <= 1 || animating) return;
        sx = e.touches[0].clientX;
        sy = e.touches[0].clientY;
        startAt = Date.now();
        lastDx = 0;
        lockAxis = "";
        swiped = false;
        track?.classList.remove("is-animating");
      },
      { passive: true },
    );

    wrap.addEventListener(
      "touchmove",
      (e) => {
        if (!e.touches || e.touches.length !== 1 || total <= 1 || !track || animating) return;
        const dx = e.touches[0].clientX - sx;
        const dy = e.touches[0].clientY - sy;
        if (!lockAxis) {
          if (Math.abs(dx) > 6 && Math.abs(dx) > Math.abs(dy)) lockAxis = "x";
          else if (Math.abs(dy) > 8) lockAxis = "y";
        }
        if (lockAxis === "x") {
          e.preventDefault();
          swiped = true;
          const maxDrag = wrap.clientWidth || 320;
          lastDx = Math.max(-maxDrag, Math.min(maxDrag, dx));
          track.style.transform = `translate3d(calc(-33.333333% + ${lastDx}px), 0, 0)`;
        }
      },
      { passive: false },
    );

    const onTouchFinish = () => {
      if (total <= 1 || !track || lockAxis !== "x") {
        lockAxis = "";
        return;
      }
      const width = wrap.clientWidth || 300;
      const dt = Math.max(1, Date.now() - startAt);
      const velocity = Math.abs(lastDx) / dt;
      if (Math.abs(lastDx) > width * 0.16 || (velocity > 0.32 && Math.abs(lastDx) > 20)) {
        slideTo(lastDx < 0 ? 1 : -1);
      } else {
        snapBack();
      }
      lockAxis = "";
      lastDx = 0;
    };

    wrap.addEventListener("touchend", onTouchFinish, { passive: true });
    wrap.addEventListener("touchcancel", onTouchFinish, { passive: true });

    wrap.addEventListener("click", (e) => {
      if (swiped || e.target.closest(".carousel-arrow")) {
        swiped = false;
        return;
      }
      const origUrls = photoOrigUrls(item, client);
      const cur = state.carouselIndexMap.get(item.item_key) || 0;
      if (origUrls.length) {
        lightbox.open(origUrls, `${item.title || ""} · @${buyerLabel(item)}`, cur);
      }
    });
  });
}
