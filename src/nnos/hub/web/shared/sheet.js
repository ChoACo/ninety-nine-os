import { popOverlay, pushOverlay } from "/shared/backnav.js";

/**
 * Reusable Native Bottom Sheet (Mobile) / Centered Dialog (Tablet/Fold/Desktop) (PR-127 Phase A)
 */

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

  const close = (fromPop = false) => {
    if (!backdrop.classList.contains("open")) return;
    backdrop.classList.remove("open");
    backdrop.setAttribute("aria-hidden", "true");
    if (!fromPop) popOverlay("sheet");
  };

  closeBtn?.addEventListener("click", () => close(false));
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) close(false);
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && backdrop.classList.contains("open")) close(false);
  });

  function open({ title = "", subtitle = "", html = "", footerHtml = "", onMount = null } = {}) {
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
    backdrop.setAttribute("aria-hidden", "false");
    pushOverlay("sheet", () => close(true));
    if (typeof onMount === "function") {
      onMount({ bodyEl, footerEl, close });
    }
  }

  return { open, close };
}
