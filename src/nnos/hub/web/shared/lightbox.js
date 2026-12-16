import { popOverlay, pushOverlay } from "/shared/backnav.js";
import { lockBodyScroll } from "/shared/sheet.js";

/**
 * Pinch-Zoom, Double-Tap & Smooth-Swipe Multi-Photo Lightbox (PR-124 / PR-129.1)
 * Inspired by ninety-nine-vintage panZoomMath for garment label inspection.
 */

export function createLightbox() {
  let root = document.getElementById("nnosLightbox");
  if (!root) {
    root = document.createElement("div");
    root.id = "nnosLightbox";
    root.className = "lb-overlay theme-invariant-dark";
    root.setAttribute("role", "dialog");
    root.setAttribute("aria-modal", "true");
    root.innerHTML = `
      <div class="lb-top">
        <span id="lbCounter" class="lb-counter">1 / 1</span>
        <span id="lbCaption" class="lb-caption"></span>
        <div style="display:flex;gap:6px;">
          <button type="button" id="lbResetBtn" class="hud-icon-btn">100%</button>
          <button type="button" id="lbCloseBtn" class="hud-icon-btn">✕ 닫기</button>
        </div>
      </div>
      <div id="lbStage" class="lb-stage">
        <img id="lbImg" class="lb-img" alt="" referrerpolicy="no-referrer" draggable="false" />
        <button type="button" id="lbPrevBtn" class="lb-nav lb-prev" aria-label="이전 사진">‹</button>
        <button type="button" id="lbNextBtn" class="lb-nav lb-next" aria-label="다음 사진">›</button>
      </div>
      <div class="lb-hint">좌우 스와이프로 사진 넘김 · 더블탭 또는 두 손가락으로 확대</div>
    `;
    document.body.appendChild(root);
  }

  const stage = root.querySelector("#lbStage");
  const img = root.querySelector("#lbImg");
  const counterEl = root.querySelector("#lbCounter");
  const captionEl = root.querySelector("#lbCaption");
  const prevBtn = root.querySelector("#lbPrevBtn");
  const nextBtn = root.querySelector("#lbNextBtn");
  const resetBtn = root.querySelector("#lbResetBtn");
  const closeBtn = root.querySelector("#lbCloseBtn");

  let photos = [];
  let index = 0;
  let scale = 1;
  let tx = 0;
  let ty = 0;
  let lastTapAt = 0;
  let dragStart = null;
  let swipeDx = 0;
  let isSwiping = false;
  let isAnimating = false;
  let pinchStartDist = 0;
  let pinchStartScale = 1;

  function applyTransform() {
    scale = Math.max(1, Math.min(4, scale));
    if (scale <= 1.01) {
      scale = 1;
      tx = 0;
      ty = 0;
    }
    img.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${scale})`;
    resetBtn.textContent = `${Math.round(scale * 100)}%`;
  }

  function renderSlide() {
    if (!photos.length) return;
    index = ((index % photos.length) + photos.length) % photos.length;
    scale = 1;
    tx = 0;
    ty = 0;
    img.classList.remove("lb-sliding");
    img.style.opacity = "1";
    applyTransform();
    img.src = photos[index];
    counterEl.textContent = `${index + 1} / ${photos.length}`;
    const multi = photos.length > 1;
    prevBtn.style.display = multi ? "" : "none";
    nextBtn.style.display = multi ? "" : "none";
  }

  function animateStep(delta) {
    if (photos.length <= 1 || isAnimating) return;
    isAnimating = true;
    try {
      navigator.vibrate?.(16);
    } catch {
      // Ignore vibration errors.
    }
    const outX = delta > 0 ? -Math.min(window.innerWidth * 0.45, 220) : Math.min(window.innerWidth * 0.45, 220);
    const inX = -outX * 0.6;
    img.classList.add("lb-sliding");
    img.style.transform = `translate3d(${outX}px, 0, 0) scale(0.96)`;
    img.style.opacity = "0.2";
    window.setTimeout(() => {
      index = ((index + delta) % photos.length + photos.length) % photos.length;
      scale = 1;
      tx = 0;
      ty = 0;
      img.classList.remove("lb-sliding");
      img.src = photos[index];
      counterEl.textContent = `${index + 1} / ${photos.length}`;
      img.style.transform = `translate3d(${inX}px, 0, 0) scale(0.98)`;
      img.style.opacity = "0.25";
      void img.offsetWidth;
      img.classList.add("lb-sliding");
      img.style.transform = "translate3d(0, 0, 0) scale(1)";
      img.style.opacity = "1";
      resetBtn.textContent = "100%";
      window.setTimeout(() => {
        img.classList.remove("lb-sliding");
        isAnimating = false;
      }, 220);
    }, 150);
  }

  let releaseScroll = null;

  function close(fromPop = false) {
    if (!root.classList.contains("open")) return;
    root.classList.remove("open");
    if (releaseScroll) {
      releaseScroll();
      releaseScroll = null;
    }
    if (!fromPop) popOverlay("lightbox");
  }

  function open(urlList, caption = "", startIndex = 0) {
    photos = (Array.isArray(urlList) ? urlList : []).filter(Boolean);
    if (!photos.length) return;
    index = startIndex;
    captionEl.textContent = caption || "";
    root.classList.add("open");
    if (!releaseScroll) releaseScroll = lockBodyScroll();
    pushOverlay("lightbox", () => close(true));
    renderSlide();
  }

  prevBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    animateStep(-1);
  });
  nextBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    animateStep(1);
  });
  resetBtn.addEventListener("click", () => {
    scale = 1;
    tx = 0;
    ty = 0;
    applyTransform();
  });
  closeBtn.addEventListener("click", () => close(false));

  img.addEventListener("dblclick", () => {
    scale = scale > 1.2 ? 1 : 2.5;
    tx = 0;
    ty = 0;
    applyTransform();
  });

  stage.addEventListener(
    "wheel",
    (e) => {
      if (!root.classList.contains("open")) return;
      e.preventDefault();
      scale += e.deltaY < 0 ? 0.35 : -0.35;
      applyTransform();
    },
    { passive: false },
  );

  stage.addEventListener(
    "touchstart",
    (e) => {
      if (isAnimating) return;
      if (e.touches.length === 2) {
        const dx = e.touches[0].clientX - e.touches[1].clientX;
        const dy = e.touches[0].clientY - e.touches[1].clientY;
        pinchStartDist = Math.hypot(dx, dy) || 1;
        pinchStartScale = scale;
        dragStart = null;
        isSwiping = false;
      } else if (e.touches.length === 1) {
        const now = Date.now();
        if (now - lastTapAt < 280) {
          scale = scale > 1.2 ? 1 : 2.5;
          tx = 0;
          ty = 0;
          applyTransform();
          lastTapAt = 0;
          return;
        }
        lastTapAt = now;
        dragStart = {
          x: e.touches[0].clientX,
          y: e.touches[0].clientY,
          tx,
          ty,
          at: now,
        };
        swipeDx = 0;
        isSwiping = false;
        img.classList.remove("lb-sliding");
      }
    },
    { passive: true },
  );

  stage.addEventListener(
    "touchmove",
    (e) => {
      if (isAnimating) return;
      if (e.touches.length === 2 && pinchStartDist > 0) {
        e.preventDefault();
        const dx = e.touches[0].clientX - e.touches[1].clientX;
        const dy = e.touches[0].clientY - e.touches[1].clientY;
        const dist = Math.hypot(dx, dy);
        scale = pinchStartScale * (dist / pinchStartDist);
        applyTransform();
      } else if (e.touches.length === 1 && dragStart && scale > 1.05) {
        e.preventDefault();
        tx = dragStart.tx + (e.touches[0].clientX - dragStart.x);
        ty = dragStart.ty + (e.touches[0].clientY - dragStart.y);
        applyTransform();
      } else if (e.touches.length === 1 && dragStart && scale <= 1.05 && photos.length > 1) {
        const dx = e.touches[0].clientX - dragStart.x;
        const dy = e.touches[0].clientY - dragStart.y;
        if (!isSwiping && Math.abs(dx) > 8 && Math.abs(dx) > Math.abs(dy)) {
          isSwiping = true;
        }
        if (isSwiping) {
          e.preventDefault();
          swipeDx = dx;
          const opacity = Math.max(0.45, 1 - Math.abs(dx) / (window.innerWidth * 0.9));
          img.style.transform = `translate3d(${dx}px, 0, 0) scale(1)`;
          img.style.opacity = String(opacity);
        }
      }
    },
    { passive: false },
  );

  stage.addEventListener("touchend", (e) => {
    if (e.touches.length === 0 && dragStart && scale <= 1.05 && photos.length > 1 && isSwiping) {
      const dt = Math.max(1, Date.now() - dragStart.at);
      const velocity = Math.abs(swipeDx) / dt;
      if (Math.abs(swipeDx) > 48 || (velocity > 0.35 && Math.abs(swipeDx) > 20)) {
        animateStep(swipeDx < 0 ? 1 : -1);
      } else {
        img.classList.add("lb-sliding");
        img.style.transform = "translate3d(0, 0, 0) scale(1)";
        img.style.opacity = "1";
        window.setTimeout(() => img.classList.remove("lb-sliding"), 220);
      }
    }
    if (e.touches.length < 2) pinchStartDist = 0;
    if (e.touches.length === 0) {
      dragStart = null;
      isSwiping = false;
      swipeDx = 0;
    }
  });

  window.addEventListener("keydown", (e) => {
    if (!root.classList.contains("open")) return;
    if (e.key === "Escape") close();
    else if (e.key === "ArrowLeft" && photos.length > 1) {
      animateStep(-1);
    } else if (e.key === "ArrowRight" && photos.length > 1) {
      animateStep(1);
    }
  });

  return { open, close };
}
