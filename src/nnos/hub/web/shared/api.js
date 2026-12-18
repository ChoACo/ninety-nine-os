/**
 * Scoped Hub API Client & SSE Stream Manager (PR-123 Step 2)
 */

import { maybeSwitchToCloudFromLan } from "/shared/access_gate.js?v=211";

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
    const cleaned = normalizeTokenInput(token);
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
    let raw = "";
    if (typeof path === "string") {
      raw = path.trim();
    } else if (path && typeof path === "object") {
      raw = String(path.orig_url || path.thumb_url || path.url || "").trim();
    }
    if (!raw) return "";
    const tok = getToken();
    if (!tok || /^https?:\/\//i.test(raw)) return raw;
    const sep = raw.includes("?") ? "&" : "?";
    return `${raw}${sep}token=${encodeURIComponent(tok)}`;
  }

  async function apiFetch(path, options = {}) {
    const tok = getToken();
    const method = String(options.method || "GET").toUpperCase();
    const maxRetries = method === "GET" ? 2 : 0;
    const headers = {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(tok ? { Authorization: `Bearer ${tok}` } : {}),
      ...(options.headers || {}),
    };
    let lastErr = null;
    for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
      try {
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
          if (
            attempt < maxRetries &&
            (resp.status === 502 || resp.status === 503 || resp.status === 504)
          ) {
            await new Promise((r) => setTimeout(r, attempt === 0 ? 350 : 900));
            continue;
          }
          const err = new Error(data.error || data.detail || `HTTP ${resp.status}`);
          err.status = resp.status;
          err.payload = data;
          throw err;
        }
        return data;
      } catch (err) {
        if (err?.name === "AbortError" || options.signal?.aborted) {
          throw err;
        }
        lastErr = err;
        if (attempt >= maxRetries && !err?.status && window.location.hostname === "192.168.219.105") {
          try {
            const hc = new AbortController();
            const ht = setTimeout(() => hc.abort(), 1500);
            const hRes = await fetch("/api/v3/health", { cache: "no-store", signal: hc.signal });
            clearTimeout(ht);
            if (!hRes.ok) maybeSwitchToCloudFromLan();
          } catch {
            maybeSwitchToCloudFromLan();
          }
        }
        if (attempt < maxRetries && !err?.status) {
          await new Promise((r) => setTimeout(r, attempt === 0 ? 350 : 900));
          continue;
        }
        throw err;
      }
    }
    throw lastErr || new Error("요청에 실패했습니다.");
  }

  function connectSse({ onStatus, onEvent } = {}) {
    let es = null;
    let retryTimer = null;
    const retryDelaysMs = [2000, 5000, 15000, 30000];
    let retryIndex = 0;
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
      if (closed || document.visibilityState !== "visible") return;
      cleanup();
      const tok = getToken();
      if (!tok) {
        onStatus?.("err", "미인증");
        return;
      }
      onStatus?.("warn", "연결 중");
      es = new EventSource(withTokenUrl("/api/events"));
      es.onopen = () => {
        retryIndex = 0;
        onStatus?.("live", "실시간");
      };
      es.onerror = () => {
        onStatus?.("warn", "재연결");
        if (es) {
          es.close();
          es = null;
        }
        if (!closed && document.visibilityState === "visible" && !retryTimer) {
          const delay = retryDelaysMs[Math.min(retryIndex, retryDelaysMs.length - 1)];
          retryIndex = Math.min(retryIndex + 1, retryDelaysMs.length - 1);
          retryTimer = setTimeout(() => {
            retryTimer = null;
            open();
          }, delay);
        }
      };
      const eventTypes = [
        "update",
        "ledger_changed",
        "pickup_updated",
        "sale_confirmed",
        "band_sold_detected",
        "bunjang_sold_detected",
        "band_posts_synced",
        "band_updated",
        "band_scan_progress",
        "band_scan_finished",
        "rotation_publish_progress",
        "rotation_publish_finished",
        "band_rotation_progress",
        "band_rotation_finished",
        "bunjang_sync_progress",
        "bunjang_sync_finished",
        "bunjang_publish_progress",
        "bunjang_publish_finished",
        "clockwork_finished",
        "clockwork_state_changed",
        "exception_resolved",
        "sku_synced",
        "sku_ingested",
        "media_synced",
        "pickup_updated",
        "sale_confirmed",
        "band_sold_detected",
        "bunjang_sold_detected",
        "band_posts_synced",
        "band_scan_progress",
        "band_scan_finished",
        "rotation_publish_progress",
        "rotation_publish_finished",
        "band_rotation_progress",
        "band_rotation_finished",
        "bunjang_sync_progress",
        "bunjang_sync_finished",
        "sku_synced",
        "media_synced",
        "damine_unconfirmed_winner_alert",
        "damine_winner_mention_finished",
        "damine_comment_permission",
        "closing_result",
        "band_session_alert",
        "hub_backup_completed",
        "hub_token_created",
        "hub_token_rotated",
        "hub_token_revoked",
        "token_rotated",
        "custom_alert",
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
      if (document.visibilityState !== "visible") {
        cleanup();
      } else if (!closed) {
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

  const responseCache = new Map();
  const inflightGets = new Map();

  function getCached(path, maxAgeMs = 15000) {
    const hit = responseCache.get(path);
    if (!hit) return null;
    if (maxAgeMs > 0 && Date.now() - hit.ts > maxAgeMs) return null;
    return hit.data;
  }

  function setCached(path, data) {
    if (responseCache.size > 80) {
      const oldestKey = responseCache.keys().next().value;
      if (oldestKey) responseCache.delete(oldestKey);
    }
    responseCache.set(path, { ts: Date.now(), data });
  }

  function invalidateCache(prefix = "") {
    if (!prefix) {
      responseCache.clear();
      return;
    }
    for (const k of Array.from(responseCache.keys())) {
      if (k.includes(prefix)) responseCache.delete(k);
    }
  }

  function wrapWithSignal(promise, signal) {
    if (!signal) return promise;
    if (signal.aborted) {
      return Promise.reject(new DOMException("Aborted", "AbortError"));
    }
    return new Promise((resolve, reject) => {
      const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
      signal.addEventListener("abort", onAbort, { once: true });
      promise.then(
        (val) => {
          signal.removeEventListener("abort", onAbort);
          resolve(val);
        },
        (err) => {
          signal.removeEventListener("abort", onAbort);
          reject(err);
        },
      );
    });
  }

  async function apiFetchCached(path, options = {}) {
    const method = String(options.method || "GET").toUpperCase();
    if (method !== "GET") {
      return apiFetch(path, options);
    }
    const { signal, ttlMs = 15000, staleMs = 180000, force = false, swr = true, ...restOptions } = options;

    const launchNetwork = () => {
      let shared = inflightGets.get(path);
      if (!shared || force) {
        shared = apiFetch(path, restOptions).then((data) => {
          setCached(path, data);
          return data;
        });
        inflightGets.set(path, shared);
        shared.finally(() => {
          if (inflightGets.get(path) === shared) {
            inflightGets.delete(path);
          }
        });
      }
      return shared;
    };

    if (!force) {
      const freshHit = getCached(path, ttlMs);
      if (freshHit !== null) {
        return wrapWithSignal(Promise.resolve(freshHit), signal);
      }
      if (swr && staleMs > ttlMs) {
        const staleHit = getCached(path, staleMs);
        if (staleHit !== null) {
          void launchNetwork().catch(() => {});
          return wrapWithSignal(Promise.resolve(staleHit), signal);
        }
      }
    }

    return wrapWithSignal(launchNetwork(), signal);
  }

  function prefetch(path) {
    if (getCached(path, 8000) || inflightGets.has(path)) return;
    void apiFetchCached(path).catch(() => {});
  }

  function startBuildVersionWatch(onUpdateDetected) {
    let initialBuildId = "";
    let lastCheckedAt = 0;
    let notified = false;
    const check = async () => {
      if (notified || !getToken()) return;
      const now = Date.now();
      if (lastCheckedAt && now - lastCheckedAt < 60000) return;
      lastCheckedAt = now;
      try {
        const data = await apiFetch("/api/hub/build-id");
        const bid = String(data?.build_id || "").trim();
        if (!bid) return;
        if (!initialBuildId) {
          initialBuildId = bid;
        } else if (bid !== initialBuildId) {
          notified = true;
          onUpdateDetected?.(bid, initialBuildId);
        }
      } catch {
        // Ignore transient version check errors.
      }
    };
    void check();
    const onVis = () => {
      if (!document.hidden) void check();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }

  return {
    getToken,
    setToken,
    captureUrlToken,
    withTokenUrl,
    apiFetch,
    apiFetchCached,
    getCached,
    setCached,
    invalidateCache,
    prefetch,
    connectSse,
    startBuildVersionWatch,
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

export function photoThumbUrl(item, client) {
  if (!item) return "";
  if (typeof item.thumbnail_url === "string" && item.thumbnail_url.trim()) {
    return client.withTokenUrl(item.thumbnail_url);
  }
  const photos = Array.isArray(item.photos) ? item.photos : [];
  if (!photos.length) return "";
  const first = photos[0];
  if (typeof first === "string") return client.withTokenUrl(first);
  if (first && typeof first === "object") {
    return client.withTokenUrl(first.thumb_url || first.orig_url || first.url || "");
  }
  return "";
}

export function photoOrigUrls(item, client) {
  if (!item) return [];
  const photos = Array.isArray(item.photos) ? item.photos : [];
  const urls = photos
    .map((entry) => {
      if (typeof entry === "string") return client.withTokenUrl(entry);
      if (entry && typeof entry === "object") {
        return client.withTokenUrl(entry.orig_url || entry.thumb_url || entry.url || "");
      }
      return "";
    })
    .filter(Boolean);
  if (!urls.length && typeof item.thumbnail_url === "string" && item.thumbnail_url.trim()) {
    urls.push(client.withTokenUrl(item.thumbnail_url));
  }
  return urls;
}

export function normalizeTokenInput(raw) {
  let s = String(raw || "").trim();
  if (!s) return "";
  if (/^https?:\/\//i.test(s) || s.includes("token=")) {
    try {
      const url = new URL(s.startsWith("http") ? s : `https://local${s.startsWith("/") ? s : "/" + s}`);
      const q = (url.searchParams.get("token") || "").trim();
      if (q) return q;
    } catch {
      const m = s.match(/[?&]token=([^&#\s]+)/i);
      if (m && m[1]) return decodeURIComponent(m[1]).trim();
    }
  }
  return s.replace(/^Bearer\s+/i, "").trim();
}
