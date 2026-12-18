/**
 * Store Pickup Floor App v4.1 — Offline toggle queue & auto-flush on reconnect.
 */
import { showToast } from "/shared/hud.js";
import {
  OFFLINE_QUEUE_KEY,
  client,
  hooks,
  offlineQueueBadge,
  toastHost,
} from "../core/context.js?v=340";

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
  const queue = readOfflineQueue();
  if (!queue.length || !navigator.onLine) return;
  const remaining = [];
  let flushed = 0;
  for (const job of queue) {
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
    } catch {
      remaining.push(job);
    }
  }
  writeOfflineQueue(remaining);
  if (flushed > 0) {
    showToast(toastHost, `오프라인 대기 픽업 ${flushed}건을 서버에 자동 반영했습니다.`);
  }
}

export function bindOfflineQueueListeners() {
  window.addEventListener("online", () => {
    void flushOfflineQueue().then(() => hooks.loadPickup());
  });
}
