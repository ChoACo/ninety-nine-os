/**
 * Touch Pull-to-Refresh & Skeleton Loader Helpers (PR-127 Phase A)
 */

export function attachPullToRefresh(scrollHost, onRefresh) {
  if (!scrollHost || typeof onRefresh !== "function") return () => {};

  let indicator = document.getElementById("nnosPtrIndicator");
  if (!indicator) {
    indicator = document.createElement("div");
    indicator.id = "nnosPtrIndicator";
    indicator.className = "ptr-indicator";
    indicator.textContent = "↓ 당겨서 새로고침";
    scrollHost.parentElement?.insertBefore(indicator, scrollHost);
  }

  let startY = 0;
  let pulling = false;
  let ready = false;
  let busy = false;
  const THRESHOLD = 68;

  const reset = () => {
    pulling = false;
    ready = false;
    indicator.style.height = "0px";
    indicator.classList.remove("ready", "loading");
  };

  const onStart = (e) => {
    if (busy || !e.touches || e.touches.length !== 1) return;
    if (window.scrollY > 2 || scrollHost.scrollTop > 2) return;
    startY = e.touches[0].clientY;
    pulling = true;
    ready = false;
  };

  const onMove = (e) => {
    if (!pulling || busy || !e.touches || e.touches.length !== 1) return;
    const dy = e.touches[0].clientY - startY;
    if (dy <= 4) {
      indicator.style.height = "0px";
      return;
    }
    const h = Math.min(54, Math.round(dy * 0.45));
    indicator.style.height = `${h}px`;
    const isReady = dy >= THRESHOLD;
    if (isReady !== ready) {
      ready = isReady;
      indicator.classList.toggle("ready", ready);
      indicator.textContent = ready ? "↻ 놓으면 새로고침" : "↓ 당겨서 새로고침";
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
