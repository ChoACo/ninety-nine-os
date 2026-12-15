/**
 * Native Android/PWA Back-Button Stack & Double-Back-to-Exit Guard (PR-129)
 * - Pressing Back while a Lightbox, Bottom Sheet, or Modal is open closes ONLY that overlay.
 * - Pressing Back on the main screen requires 2 consecutive presses within 2.2s to exit.
 */

import { showToast } from "/shared/hud.js";

const stack = [];
let initialized = false;
let suppressCount = 0;
let lastMainBackAt = 0;
let activeToastHost = null;

function armGuard() {
  try {
    window.history.pushState({ nnosGuard: true }, "");
  } catch {
    // Ignore history API restrictions.
  }
}

export function initBackNav({ toastHost } = {}) {
  activeToastHost = toastHost || activeToastHost;
  if (initialized) return;
  initialized = true;

  try {
    if (!window.history.state || !window.history.state.nnosGuard) {
      window.history.replaceState({ nnosRoot: true }, "");
      window.history.pushState({ nnosGuard: true }, "");
    }
  } catch {
    // Ignore history API restrictions.
  }

  window.addEventListener("popstate", () => {
    if (suppressCount > 0) {
      suppressCount -= 1;
      return;
    }

    if (stack.length > 0) {
      const top = stack.pop();
      try {
        top.closeFn(true);
      } catch {
        // Ignore close errors.
      }
      return;
    }

    const now = Date.now();
    if (now - lastMainBackAt < 2200) {
      lastMainBackAt = 0;
      try {
        window.history.back();
      } catch {
        // Ignore exit errors.
      }
      return;
    }

    lastMainBackAt = now;
    armGuard();
    if (activeToastHost) {
      showToast(activeToastHost, "한 번 더 뒤로가기하면 앱이 종료됩니다.", {
        durationMs: 2200,
      });
    }
  });
}

export function pushOverlay(id, closeFn) {
  if (!initialized) initBackNav();
  const idx = stack.findIndex((item) => item.id === id);
  if (idx >= 0) {
    stack[idx].closeFn = closeFn;
    return;
  }
  stack.push({ id, closeFn });
  try {
    window.history.pushState({ nnosOverlay: id }, "");
  } catch {
    // Ignore history errors.
  }
}

export function popOverlay(id) {
  const idx = stack.findIndex((item) => item.id === id);
  if (idx < 0) return;
  stack.splice(idx, 1);
  suppressCount += 1;
  try {
    window.history.back();
  } catch {
    suppressCount = Math.max(0, suppressCount - 1);
  }
}
