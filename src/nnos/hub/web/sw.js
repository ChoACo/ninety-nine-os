/**
 * Ninety-Nine OS v3 Notification Service Worker
 * - Browser Web Push delivery / lock-screen notifications / click-to-focus routing
 * - Intentionally NO fetch/asset caching (network-first app freshness; avoids stale assets)
 * - Native APK uses FCM and removes service workers separately.
 */

const CACHE_PREFIX = "nnos-";

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      try {
        if (typeof caches !== "undefined") {
          const keys = await caches.keys();
          await Promise.all(
            keys.filter((key) => key.startsWith(CACHE_PREFIX)).map((key) => caches.delete(key)),
          );
        }
      } catch {
        // Ignore cache cleanup errors.
      }
      await self.clients.claim();
    })(),
  );
});

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch {
    try {
      payload = { body: event.data ? event.data.text() : "" };
    } catch {
      payload = {};
    }
  }
  const title = payload.title || "Ninety-Nine OS";
  const body = payload.body || "새로운 운영 알림이 도착했습니다.";
  const icon = payload.icon || "/icons/admin-192.png";
  const badge = payload.badge || "/icons/badge-96.png";
  const targetUrl = payload.url || "/admin";
  const uniqueTag = payload.tag || `nnos-${Date.now()}`;
  event.waitUntil(
    Promise.all([
      self.registration.showNotification(title, {
        body,
        icon,
        badge,
        tag: uniqueTag,
        renotify: true,
        silent: false,
        requireInteraction: true,
        vibrate: [220, 100, 220, 100, 280],
        actions: [{ action: "open", title: "바로 확인" }],
        lang: "ko",
        timestamp: Date.now(),
        data: { url: targetUrl },
      }),
      self.clients
        .matchAll({ type: "window", includeUncontrolled: true })
        .then((clients) => {
          for (const client of clients) {
            client.postMessage({ type: "nnos_push_history_sync" });
          }
        })
        .catch(() => {}),
    ]),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = new URL(event.notification.data?.url || "/admin", self.location.origin).href;
  event.waitUntil(
    (async () => {
      const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const targetPath = new URL(targetUrl).pathname;
      for (const client of clients) {
        const cur = new URL(client.url);
        if (cur.origin === self.location.origin) {
          if (cur.pathname !== targetPath && "navigate" in client) {
            await client.navigate(targetUrl);
          } else {
            client.postMessage({ type: "nnos_push_focus", url: targetUrl });
          }
          return client.focus();
        }
      }
      return self.clients.openWindow(targetUrl);
    })(),
  );
});
