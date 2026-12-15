import { popOverlay, pushOverlay } from "/shared/backnav.js";

/**
 * Reusable Native Bottom Sheet (Mobile) / Centered Dialog (Tablet/Fold/Desktop) (PR-127 + PR-192)
 * Includes reference-counted body scroll lock and 180ms exit transition from ninety-nine-vintage.
 */

let _activeBodyScrollLocks = 0;
let _initialBodyOverflow = "";

export function lockBodyScroll() {
  if (typeof document === "undefined") return () => undefined;
  if (_activeBodyScrollLocks === 0) {
    _initialBodyOverflow = document.body.style.overflow;
  }
  _activeBodyScrollLocks += 1;
  document.body.style.overflow = "hidden";
  let released = false;
  return () => {
    if (released) return;
    released = true;
    _activeBodyScrollLocks = Math.max(0, _activeBodyScrollLocks - 1);
    if (_activeBodyScrollLocks === 0) {
      document.body.style.overflow = _initialBodyOverflow;
      _initialBodyOverflow = "";
    }
  };
}

const SHEET_EXIT_MS = 180;

export function createBottomSheet() {
  let backdrop = document.getElementById("nnosSheetBackdrop");
  if (!backdrop) {
    backdrop = document.createElement("div");
    backdrop.id = "nnosSheetBackdrop";
    backdrop.className = "sheet-backdrop";
    backdrop.setAttribute("aria-hidden", "true");
    backdrop.innerHTML = `
      <div class="sheet-panel" role="dialog" aria-modal="true" aria-labelledby="nnosSheetTitle">
        <div class="sheet-handle" aria-hidden="true"></div>
        <div class="sheet-header">
          <div>
            <div id="nnosSheetTitle" class="sheet-title"></div>
            <div id="nnosSheetSub" class="sheet-sub"></div>
          </div>
          <button type="button" id="nnosSheetClose" class="btn" aria-label="닫기">✕</button>
        </div>
        <div id="nnosSheetBody" class="sheet-body"></div>
        <div id="nnosSheetFooter" class="sheet-footer" style="display:none;"></div>
      </div>
    `;
    document.body.appendChild(backdrop);
  }

  const titleEl = backdrop.querySelector("#nnosSheetTitle");
  const subEl = backdrop.querySelector("#nnosSheetSub");
  const bodyEl = backdrop.querySelector("#nnosSheetBody");
  const footerEl = backdrop.querySelector("#nnosSheetFooter");
  const closeBtn = backdrop.querySelector("#nnosSheetClose");

  let releaseScroll = null;
  let exitTimer = null;

  const close = (fromPop = false) => {
    if (!backdrop.classList.contains("open") || backdrop.classList.contains("closing")) return;
    backdrop.classList.add("closing");
    backdrop.setAttribute("data-state", "closed");
    if (exitTimer) window.clearTimeout(exitTimer);
    exitTimer = window.setTimeout(() => {
      exitTimer = null;
      backdrop.classList.remove("open", "closing");
      backdrop.setAttribute("aria-hidden", "true");
      if (releaseScroll) {
        releaseScroll();
        releaseScroll = null;
      }
    }, SHEET_EXIT_MS);
    if (!fromPop) popOverlay("sheet");
  };

  closeBtn?.addEventListener("click", () => close(false));
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) close(false);
  });
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !backdrop.classList.contains("open")) return;
    // Nested overlay guard: let open lightbox handle Escape first
    if (document.querySelector(".lb-backdrop.open")) return;
    close(false);
  });

  function open({ title = "", subtitle = "", html = "", footerHtml = "", onMount = null } = {}) {
    if (exitTimer) {
      window.clearTimeout(exitTimer);
      exitTimer = null;
    }
    backdrop.classList.remove("closing");
    if (titleEl) titleEl.textContent = title;
    if (subEl) {
      subEl.textContent = subtitle;
      subEl.style.display = subtitle ? "" : "none";
    }
    if (bodyEl) bodyEl.innerHTML = html;
    if (footerEl) {
      footerEl.innerHTML = footerHtml;
      footerEl.style.display = footerHtml ? "flex" : "none";
    }
    backdrop.classList.add("open");
    backdrop.setAttribute("data-state", "open");
    backdrop.setAttribute("aria-hidden", "false");
    if (!releaseScroll) releaseScroll = lockBodyScroll();
    pushOverlay("sheet", () => close(true));
    if (typeof onMount === "function") {
      onMount({ bodyEl, footerEl, close });
    }
  }

  return { open, close };
}
