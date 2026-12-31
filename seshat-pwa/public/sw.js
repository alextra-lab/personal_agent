/**
 * Seshat PWA Service Worker
 *
 * Strategy:
 *   - Precache the app shell ('/', manifest) for offline boot.
 *   - Network-first for HTML and Next.js build outputs (so deploys reach the
 *     installed PWA without manual cache eviction). Falls back to cache offline.
 *   - Network-only for the API (/chat, /api/*). It never keeps text of a conversation: the copy of
 *     conversations lives in IndexedDB of the page (FRE-2025). The page only asks this worker to keep
 *     the page shell of a conversation (`/c/<id>`) so that it opens with no connection, and to drop
 *     those shells when the copy is deleted.
 *
 * Bump CACHE_NAME on every PWA deploy that changes the shell so the
 * activate handler evicts the previous version.
 */

const CACHE_NAME = 'seshat-v99-fre-2034-stop-and-composer';

const PRECACHE_URLS = [
  '/',
  '/manifest.json',
];

// Install — pre-cache shell
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)),
  );
  self.skipWaiting();
});

// Activate — clear old caches
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key !== CACHE_NAME)
          .map((key) => caches.delete(key)),
      ),
    ),
  );
  self.clients.claim();
});

// FRE-2025: the page asks to keep the shell of a conversation, or to drop them all. Only a path of
// the form /c/<id> of this origin is kept. The page of a conversation holds the id and no text.
self.addEventListener('message', (event) => {
  const data = event.data;
  if (!data || typeof data.type !== 'string') return;
  if (data.type === 'seshat-warm' && Array.isArray(data.urls)) {
    event.waitUntil(
      (async () => {
        const cache = await caches.open(CACHE_NAME);
        for (const path of data.urls) {
          if (typeof path !== 'string' || !/^\/c\/[A-Za-z0-9%-]{1,80}$/.test(path)) continue;
          try {
            const response = await fetch(path);
            if (response && response.ok && response.type === 'basic') await cache.put(path, response);
          } catch (err) {
            // Offline: the shell is kept at the next copy.
          }
        }
      })(),
    );
  } else if (data.type === 'seshat-forget') {
    event.waitUntil(
      (async () => {
        const cache = await caches.open(CACHE_NAME);
        // The page that asks stays: it is open, and it holds the id and no text.
        const own = event.source && event.source.url ? new URL(event.source.url).pathname : '';
        for (const request of await cache.keys()) {
          const path = new URL(request.url).pathname;
          if (path.startsWith('/c/') && path !== own) await cache.delete(request);
        }
      })(),
    );
  }
});

// Fetch strategy:
//   - /chat, /api/* → bypass the SW entirely (network-only)
//   - everything else → network-first, fall back to cache on failure.
//     Successful network responses are stored in the cache so the PWA still
//     boots offline. This avoids the iOS-PWA bug where a cache-first shell
//     keeps serving the old bundle forever after a deploy.
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);

  if (
    url.pathname.startsWith('/chat') ||
    url.pathname.startsWith('/api/')
  ) {
    return;
  }

  if (event.request.method !== 'GET') {
    return;
  }

  event.respondWith(
    (async () => {
      try {
        const response = await fetch(event.request);
        if (response && response.ok && response.type === 'basic') {
          const cache = await caches.open(CACHE_NAME);
          cache.put(event.request, response.clone());
        }
        return response;
      } catch (err) {
        const cached = await caches.match(event.request);
        if (cached) return cached;
        throw err;
      }
    })(),
  );
});
