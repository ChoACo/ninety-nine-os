/**
 * Scoped Hub API Client & SSE Stream Manager (PR-123 Step 2)
 */

const LEGACY_TOKEN_KEY = "nnos_mobile_api_token";

export function createHubClient(surface = "admin") {
  const tokenKey = `nnos_token_${surface}`;

  function getToken() {
    try {
      return (
        localStorage.getItem(tokenKey) ||
        (surface === "admin" ? localStorage.getItem(LEGACY_TOKEN_KEY) : "") ||
        ""
      ).trim();
    } catch {
      return "";
    }
  }

  function setToken(token) {
    const cleaned = String(token || "").trim();
    try {
      if (cleaned) {
        localStorage.setItem(tokenKey, cleaned);
        if (surface === "admin") {
          localStorage.setItem(LEGACY_TOKEN_KEY, cleaned);
        }
      } else {
        localStorage.removeItem(tokenKey);
      }
    } catch {
      // Ignore storage errors.
    }
  }

  function captureUrlToken() {
    try {
      const url = new URL(window.location.href);
      const tok = (url.searchParams.get("token") || "").trim();
      if (tok) {
        setToken(tok);
        url.searchParams.delete("token");
        window.history.replaceState({}, "", url.pathname + url.search + url.hash);
      }
    } catch {
      // Ignore invalid URL contexts.
    }
    return getToken();
  }

  function withTokenUrl(path) {
    const tok = getToken();
    if (!tok) return path;
    const sep = path.includes("?") ? "&" : "?";
    return `${path}${sep}token=${encodeURIComponent(tok)}`;
  }

  async function apiFetch(path, options = {}) {
    const tok = getToken();
    const headers = {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(tok ? { Authorization: `Bearer ${tok}` } : {}),
      ...(options.headers || {}),
    };
    const resp = await fetch(path, {
      ...options,
      headers,
      cache: "no-store",
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { raw: text };
    }
    if (!resp.ok) {
      const err = new Error(data.error || `HTTP ${resp.status}`);
      err.status = resp.status;
      err.payload = data;
      throw err;
    }
    return data;
  }

  function connectSse({ onStatus, onEvent } = {}) {
    let es = null;
    let retryTimer = null;
    let retryMs = 1500;
    let closed = false;

    const cleanup = () => {
      if (retryTimer) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (es) {
        es.close();
        es = null;
      }
    };

    const open = () => {
      if (closed) return;
      cleanup();
      const tok = getToken();
      if (!tok) {
        onStatus?.("err", "미인증");
        return;
      }
      onStatus?.("warn", "연결 중");
      es = new EventSource(withTokenUrl("/api/events"));
      es.onopen = () => {
        retryMs = 1500;
        onStatus?.("live", "실시간");
      };
      es.onerror = () => {
        onStatus?.("warn", "재연결");
        cleanup();
        if (!closed) {
          retryTimer = setTimeout(open, retryMs);
          retryMs = Math.min(15000, Math.round(retryMs * 1.6));
        }
      };
      const eventTypes = [
        "update",
        "pickup_updated",
        "sale_confirmed",
        "band_sold_detected",
        "bunjang_sold_detected",
        "band_scan_progress",
        "band_scan_finished",
        "rotation_publish_progress",
        "rotation_publish_finished",
        "band_session_alert",
        "hub_backup_completed",
        "hub_token_created",
        "hub_token_rotated",
        "hub_token_revoked",
        "token_rotated",
      ];
      for (const evt of eventTypes) {
        es.addEventListener(evt, (e) => {
          try {
            const parsed = JSON.parse(e.data || "{}");
            onEvent?.(evt, parsed);
          } catch {
            onEvent?.(evt, {});
          }
        });
      }
    };

    const onVis = () => {
      if (document.visibilityState === "visible" && !closed) {
        open();
      }
    };
    document.addEventListener("visibilitychange", onVis);
    open();

    return {
      reconnect: open,
      close: () => {
        closed = true;
        document.removeEventListener("visibilitychange", onVis);
        cleanup();
      },
    };
  }

  return {
    getToken,
    setToken,
    captureUrlToken,
    withTokenUrl,
    apiFetch,
    connectSse,
    whoami: () => apiFetch("/api/auth/whoami"),
  };
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function formatKrw(value) {
  const n = Number(value || 0);
  return Number.isFinite(n) ? `${n.toLocaleString("ko-KR")}원` : "0원";
}
