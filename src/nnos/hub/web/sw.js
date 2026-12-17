/**
 * Ninety-Nine OS v3 Service Worker (PR-125 Step 4)
 * - App-shell static asset caching (stale-while-revalidate)
 * - LRU thumbnail image cache (max 180 entries)
 * - Lock-screen Web Push notifications & click-to-focus routing
 */

const SHELL_CACHE = "nnos-shell-v4-zq";
const MEDIA_CACHE = "nnos-media-v4-zo";
const MAX_MEDIA_ENTRIES = 180;

const SHELL_ASSETS = [
  "/shared/tokens.css",
  "/shared/layout.css",
  "/shared/theme.js",
  "/shared/api.js?v=208",
  "/shared/hud.js",
  "/shared/lightbox.js",
  "/shared/pwa.js",
  "/shared/sheet.js",
  "/shared/gestures.js",
  "/shared/backnav.js",
  "/shared/qr_scanner.js",
  "/shared/access_gate.js",
  "/shared/consolidated_view.js",
  "/admin/app.js",
  "/admin/admin.css",
  "/pickup/app.js",
  "/icons/admin-192.png",
  "/icons/pickup-192.png",
  "/icons/badge-96.png",
];

function normalizedMediaCacheKey(reqUrl) {
  const clean = new URL(reqUrl.href);
  clean.searchParams.delete("token");
  return clean.href;
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) =>
        Promise.allSettled(
          SHELL_ASSETS.map((asset) => cache.add(asset)),
        ),
      )
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((names) =>
        Promise.all(
          names
            .filter((n) => n.startsWith("nnos-") && n !== SHELL_CACHE && n !== MEDIA_CACHE)
            .map((n) => caches.delete(n)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

async function trimCache(cache, maxEntries) {
  const keys = await cache.keys();
  const overflow = keys.length - maxEntries;
  if (overflow <= 0) return;
  await Promise.all(keys.slice(0, overflow).map((req) => cache.delete(req)));
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Static app-shell assets: stale-while-revalidate
  if (
    url.pathname.startsWith("/shared/") ||
    url.pathname.startsWith("/icons/") ||
    url.pathname.endsWith("/app.js")
  ) {
    event.respondWith(
      caches.open(SHELL_CACHE).then(async (cache) => {
        const cached = await cache.match(req);
        const net = fetch(req)
          .then((res) => {
            if (res.ok) cache.put(req, res.clone());
            return res;
          })
          .catch(() => null);
        return cached || (await net) || Response.error();
      }),
    );
    return;
  }

  // Thumbnail media cache (LRU, normalized key without ?token= so token rotation keeps cache warm)
  if (url.pathname.includes("/media/") && !url.searchParams.get("size")?.includes("full")) {
    const cacheKey = normalizedMediaCacheKey(url);
    event.respondWith(
      caches.open(MEDIA_CACHE).then(async (cache) => {
        const cached = await cache.match(cacheKey);
        if (cached) return cached;
        try {
          const res = await fetch(req);
          if (res.ok) {
            await cache.put(cacheKey, res.clone());
            await trimCache(cache, MAX_MEDIA_ENTRIES);
          }
          return res;
        } catch {
          return Response.error();
        }
      }),
    );
  }
});

self.addEventListener("push", (event) => {
  const payload = (() => {
    try {
      return event.data?.json() || {};
    } catch {
      return { body: event.data?.text() || "" };
    }
  })();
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
            client.postMessage({
              type: "nnos_push_history_sync",
            });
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
