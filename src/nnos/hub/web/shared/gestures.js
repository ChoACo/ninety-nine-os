/**
 * Touch Pull-to-Refresh & Skeleton Loader Helpers (PR-127 Phase A / PR-166 / PR-167)
 * - Deep, deliberate pull-to-refresh across ALL tabs & sessions (56px dead-zone, 220px threshold)
 * - Strict vertical-only angle guard (dy >= |dx| * 3) + dynamic horizontal-scroller & modal exclusion
 */

const PTR_IGNORE_SELECTOR =
  ".date-strip-track, .cv-modal-backdrop, .sheet-backdrop, .lightbox-overlay, .auth-overlay, input, select, textarea";

function isInsideHorizontalScroller(el, stopAt) {
  let cur = el;
  while (cur && cur !== stopAt && cur !== document.body && cur !== document.documentElement) {
    if (cur.scrollWidth > cur.clientWidth + 4) {
      try {
        const ox = window.getComputedStyle(cur).overflowX;
        if (ox === "auto" || ox === "scroll") return true;
      } catch {
        // Ignore style lookup errors.
      }
    }
    cur = cur.parentElement;
  }
  return false;
}

export function attachPullToRefresh(scrollHost, onRefresh) {
  if (!scrollHost || typeof onRefresh !== "function") return () => {};

  let indicator = document.getElementById("nnosPtrIndicator");
  if (!indicator) {
    indicator = document.createElement("div");
    indicator.id = "nnosPtrIndicator";
    indicator.className = "ptr-indicator";
    indicator.textContent = "↓ 깊게 당겨서 새로고침";
    scrollHost.parentElement?.insertBefore(indicator, scrollHost);
  }

  let startX = 0;
  let startY = 0;
  let pulling = false;
  let lockedVertical = false;
  let ready = false;
  let busy = false;
  const DEAD_ZONE = 56;
  const THRESHOLD = 220;

  const reset = () => {
    pulling = false;
    lockedVertical = false;
    ready = false;
    indicator.style.height = "0px";
    indicator.classList.remove("ready", "loading");
  };

  const onStart = (e) => {
    if (busy || !e.touches || e.touches.length !== 1) return;
    if (window.scrollY > 1 || scrollHost.scrollTop > 1) return;
    const target = e.target;
    if (target && typeof target.closest === "function") {
      if (target.closest(PTR_IGNORE_SELECTOR)) return;
      if (isInsideHorizontalScroller(target, scrollHost)) return;
    }
    startX = e.touches[0].clientX;
    startY = e.touches[0].clientY;
    pulling = true;
    lockedVertical = false;
    ready = false;
  };

  const onMove = (e) => {
    if (!pulling || busy || !e.touches || e.touches.length !== 1) return;
    if (window.scrollY > 1 || scrollHost.scrollTop > 1) {
      reset();
      return;
    }
    const dx = e.touches[0].clientX - startX;
    const dy = e.touches[0].clientY - startY;

    if (dy <= DEAD_ZONE) {
      if (Math.abs(dx) > 12 && Math.abs(dx) >= dy * 0.7) {
        reset();
      } else {
        indicator.style.height = "0px";
      }
      return;
    }

    if (!lockedVertical) {
      if (Math.abs(dx) > 12 && dy < Math.abs(dx) * 3.0) {
        reset();
        return;
      }
      lockedVertical = true;
    }

    const effectiveDy = dy - DEAD_ZONE;
    const h = Math.min(54, Math.round(effectiveDy * 0.28));
    indicator.style.height = `${h}px`;
    const isReady = dy >= THRESHOLD;
    if (isReady !== ready) {
      ready = isReady;
      indicator.classList.toggle("ready", ready);
      indicator.textContent = ready ? "↻ 놓으면 새로고침" : "↓ 더 깊게 당겨서 새로고침";
      if (ready) {
        try {
          navigator.vibrate?.(12);
        } catch {
          // Ignore unsupported vibration.
        }
      }
    }
  };

  const onEnd = async () => {
    if (!pulling) return;
    const shouldRun = ready && !busy;
    pulling = false;
    lockedVertical = false;
    ready = false;
    if (!shouldRun) {
      reset();
      return;
    }
    busy = true;
    indicator.style.height = "38px";
    indicator.classList.add("loading");
    indicator.textContent = "동기화 중...";
    try {
      await onRefresh();
    } finally {
      busy = false;
      window.setTimeout(reset, 260);
    }
  };

  scrollHost.addEventListener("touchstart", onStart, { passive: true });
  scrollHost.addEventListener("touchmove", onMove, { passive: true });
  scrollHost.addEventListener("touchend", onEnd, { passive: true });
  scrollHost.addEventListener("touchcancel", reset, { passive: true });

  return () => {
    scrollHost.removeEventListener("touchstart", onStart);
    scrollHost.removeEventListener("touchmove", onMove);
    scrollHost.removeEventListener("touchend", onEnd);
    scrollHost.removeEventListener("touchcancel", reset);
  };
}

export function renderSkeletonCards(count = 6) {
  return `<div class="grid-cards">${Array.from({ length: count })
    .map(
      () => `<div class="kpi-tile skeleton-card" aria-hidden="true">
        <div class="skeleton skeleton-thumb"></div>
        <div style="flex:1;display:flex;flex-direction:column;gap:8px;">
          <div class="skeleton" style="height:14px;width:72%;"></div>
          <div class="skeleton" style="height:11px;width:44%;"></div>
        </div>
      </div>`,
    )
    .join("")}</div>`;
}
