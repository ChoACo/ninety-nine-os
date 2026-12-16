/**
 * Dual Light/Dark Theme Controller (PR-123 Step 2)
 * Stores preference per surface ("admin" defaults dark, "pickup" defaults light).
 */

export function initTheme(surface = "admin", defaultTheme = "dark") {
  const storageKey = `nnos_theme_${surface}`;
  const saved = (() => {
    try {
      return localStorage.getItem(storageKey);
    } catch {
      return null;
    }
  })();
  const initial = saved === "light" || saved === "dark" ? saved : defaultTheme;
  applyTheme(initial, storageKey);
  return {
    get: () => document.documentElement.dataset.theme || initial,
    set: (next) => applyTheme(next, storageKey),
    toggle: () => {
      const cur = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
      const next = cur === "dark" ? "light" : "dark";
      applyTheme(next, storageKey);
      return next;
    },
  };
}

function applyTheme(theme, storageKey) {
  const resolved = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = resolved;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) {
    meta.setAttribute("content", resolved === "dark" ? "#15181c" : "#fbfaf7");
  }
  try {
    localStorage.setItem(storageKey, resolved);
  } catch {
    // Ignore storage quota / private mode failures.
  }
}
