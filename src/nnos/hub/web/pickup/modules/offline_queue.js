/**
 * Store Pickup Floor App v4.1 — Offline toggle queue & auto-flush on reconnect.
 */
import { showToast } from "/shared/hud.js";
import {
  OFFLINE_QUEUE_KEY,
  client,
  hooks,
  offlineQueueBadge,
  openAuth,
  state,
  toastHost,
} from "../core/context.js?v=341";

let flushInFlight = false;

export function readOfflineQueue() {
  try {
    const raw = JSON.parse(localStorage.getItem(OFFLINE_QUEUE_KEY) || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch {
    return [];
  }
}

export function writeOfflineQueue(entries) {
  try {
    localStorage.setItem(OFFLINE_QUEUE_KEY, JSON.stringify(entries));
  } catch {
    // Ignore storage quota errors.
  }
  syncOfflineQueueBadge();
}

export function syncOfflineQueueBadge() {
  if (!offlineQueueBadge) return;
  const count = readOfflineQueue().length;
  offlineQueueBadge.style.display = count > 0 ? "" : "none";
  offlineQueueBadge.textContent = `미전송 ${count}건`;
}

export function enqueueOfflineToggle(entry) {
  const queue = readOfflineQueue().filter(
    (q) => !(q.store_id === entry.store_id && q.item_key === entry.item_key),
  );
  queue.push({ ...entry, queued_at: Date.now() });
  writeOfflineQueue(queue);
}

export async function flushOfflineQueue() {
  if (flushInFlight) return;
  const queue = readOfflineQueue();
  if (!queue.length || !navigator.onLine) return;
  flushInFlight = true;
  const remaining = [];
  const flushedStores = new Set();
  let flushed = 0;
  let dropped = 0;
  let authExpired = false;
  try {
    for (let i = 0; i < queue.length; i += 1) {
      const job = queue[i];
      if (authExpired) {
        remaining.push(job);
        continue;
      }
      try {
        await client.apiFetch(`/api/stores/${encodeURIComponent(job.store_id)}/pickup/toggle`, {
          method: "POST",
          body: JSON.stringify({
            channel_code: job.channel_code,
            item_key: job.item_key,
            picked_up: job.picked_up,
          }),
        });
        flushed += 1;
        if (job.store_id) flushedStores.add(job.store_id);
      } catch (err) {
        if (err?.status === 401 || err?.status === 403) {
          authExpired = true;
          remaining.push(job);
          if (state.sse) {
            try {
              state.sse.close();
            } catch {
              // Ignore close errors.
            }
            state.sse = null;
          }
          openAuth("토큰이 만료되었거나 권한이 없습니다. 새 토큰을 입력하세요.");
        } else if (err?.status && err.status >= 400 && err.status < 500) {
          dropped += 1;
        } else {
          remaining.push(job);
        }
      }
    }
    writeOfflineQueue(remaining);
    if (flushed > 0) {
      flushedStores.forEach((sid) => client.invalidateCache(`/api/stores/${encodeURIComponent(sid)}`));
      client.invalidateCache("/api/consolidated/");
      showToast(toastHost, `오프라인 대기 픽업 ${flushed}건을 서버에 자동 반영했습니다.`, { kind: "success" });
    }
    if (dropped > 0) {
      showToast(toastHost, `처리 불가한 오프라인 대기 항목 ${dropped}건을 자동 정리했습니다.`, { kind: "warning" });
    }
  } finally {
    flushInFlight = false;
  }
}

export function bindOfflineQueueListeners() {
  window.addEventListener("online", () => {
    void flushOfflineQueue().then(() => hooks.loadPickup());
  });
}
