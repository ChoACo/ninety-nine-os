/**
 * Always-On Live HUD Ticker Bar & Toast Controller (PR-123 Step 2)
 */

export function initHudBar({
  dotEl,
  statusEl,
  roleEl,
  jobEl,
  clockEl,
  countdownEl,
  themeBtn,
  themeCtrl,
  offlineBannerEl,
}) {
  const setStatus = (level, text) => {
    if (dotEl) {
      dotEl.className = `hud-dot ${level}`;
    }
    if (statusEl) {
      statusEl.textContent = text;
    }
  };

  const setRoleBadge = (label, role) => {
    if (!roleEl) return;
    roleEl.textContent = label;
    roleEl.className = `hud-pill ${role === "pickup" ? "pickup" : "admin"}`;
  };

  const setJob = (text) => {
    if (jobEl) {
      jobEl.textContent = text || "";
    }
  };

  const syncThemeBtn = () => {
    if (!themeBtn || !themeCtrl) return;
    const isDark = themeCtrl.get() === "dark";
    themeBtn.innerHTML = isDark
      ? `<span aria-hidden="true">☀</span><span class="hud-btn-label">라이트</span>`
      : `<span aria-hidden="true">🌙</span><span class="hud-btn-label">다크</span>`;
    themeBtn.setAttribute("aria-label", isDark ? "라이트 테마로 전환" : "다크 테마로 전환");
  };

  if (themeBtn && themeCtrl) {
    syncThemeBtn();
    themeBtn.addEventListener("click", () => {
      themeCtrl.toggle();
      syncThemeBtn();
    });
  }

  const updateOffline = () => {
    if (!offlineBannerEl) return;
    offlineBannerEl.classList.toggle("show", !navigator.onLine);
  };
  window.addEventListener("online", updateOffline);
  window.addEventListener("offline", updateOffline);
  updateOffline();

  const tick = () => {
    const now = new Date();
    const kstMs = now.getTime() + 9 * 3600 * 1000;
    const kst = new Date(kstMs);
    const hh = String(kst.getUTCHours()).padStart(2, "0");
    const mm = String(kst.getUTCMinutes()).padStart(2, "0");
    const ss = String(kst.getUTCSeconds()).padStart(2, "0");
    const narrow = window.innerWidth < 520;
    if (clockEl) {
      clockEl.textContent = narrow ? `${hh}:${mm}` : `KST ${hh}:${mm}:${ss}`;
    }
    if (countdownEl) {
      const secNow = kst.getUTCHours() * 3600 + kst.getUTCMinutes() * 60 + kst.getUTCSeconds();
      const target21 = 21 * 3600;
      const target2105 = 21 * 3600 + 5 * 60;
      const target2200 = 22 * 3600;
      let label = "";
      let cls = "hud-countdown";
      if (secNow < target21) {
        const diff = target21 - secNow;
        const dh = Math.floor(diff / 3600);
        const dm = Math.floor((diff % 3600) / 60);
        const ds = diff % 60;
        label = narrow
          ? `마감 -${String(dh).padStart(2, "0")}:${String(dm).padStart(2, "0")}`
          : `21시 마감 -${String(dh).padStart(2, "0")}:${String(dm).padStart(2, "0")}:${String(ds).padStart(2, "0")}`;
        if (diff <= 300) cls = "hud-countdown urgent";
        else if (diff <= 900) cls = "hud-countdown soon";
      } else if (secNow < target2105) {
        const diff = target2105 - secNow;
        const dm = Math.floor(diff / 60);
        const ds = diff % 60;
        label = `21:05 멘션 -${String(dm).padStart(2, "0")}:${String(ds).padStart(2, "0")}`;
        cls = "hud-countdown urgent";
      } else if (secNow < target2200) {
        const diff = target2200 - secNow;
        const dm = Math.floor(diff / 60);
        const ds = diff % 60;
        label = narrow
          ? `비상열기 -${String(dm).padStart(2, "0")}:${String(ds).padStart(2, "0")}`
          : `22:00 비상 열기 -${String(dm).padStart(2, "0")}:${String(ds).padStart(2, "0")}`;
        cls = "hud-countdown soon";
      } else {
        label = "금일 마감 완료";
      }
      countdownEl.textContent = label;
      countdownEl.className = cls;
    }
  };
  tick();
  const timerId = window.setInterval(tick, 1000);

  return {
    setStatus,
    setRoleBadge,
    setJob,
    stop: () => window.clearInterval(timerId),
  };
}

export function showToast(
  hostEl,
  message,
  { durationMs = 3200, actionLabel = "", onAction = null, kind = "info" } = {},
) {
  if (!hostEl) return;
  while (hostEl.children.length >= 4) {
    hostEl.firstElementChild?.remove();
  }
  const item = document.createElement("div");
  const normKind = ["success", "error", "warning", "info"].includes(kind) ? kind : "info";
  item.className = `toast-item toast-${normKind}`;
  item.setAttribute("role", normKind === "error" ? "alert" : "status");

  const iconSpan = document.createElement("span");
  iconSpan.className = "toast-icon";
  iconSpan.setAttribute("aria-hidden", "true");
  iconSpan.textContent =
    normKind === "error" ? "✕" : normKind === "warning" ? "!" : normKind === "success" ? "✓" : "•";
  item.appendChild(iconSpan);

  const textSpan = document.createElement("span");
  textSpan.className = "toast-msg";
  textSpan.textContent = message;
  item.appendChild(textSpan);

  if (actionLabel && typeof onAction === "function") {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "toast-action-btn";
    btn.textContent = actionLabel;
    btn.addEventListener("click", () => {
      onAction();
      item.remove();
    });
    item.appendChild(btn);
  }

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close-btn";
  closeBtn.setAttribute("aria-label", "알림 닫기");
  closeBtn.textContent = "×";
  closeBtn.addEventListener("click", () => item.remove());
  item.appendChild(closeBtn);

  hostEl.appendChild(item);
  if (durationMs > 0) {
    window.setTimeout(() => item.remove(), durationMs);
  }
}
