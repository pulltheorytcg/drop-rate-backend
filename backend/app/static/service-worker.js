/* Plan 24-H part 3: keeps the app's own static files (scripts, styles, logo)
   on the device so a return visit does not download them again. Registered
   only after the person has agreed to on-device storage (device-store.js),
   and removed when they switch it off.

   It answers ONLY same-origin GET requests under /assets/ that carry the
   12-character content fingerprint (?v=...) and that the server marked
   "immutable". Pages, every /api/ request and anything else are not touched
   and go to the network as if this worker did not exist. A deploy changes
   the fingerprints, so new pages ask for new addresses and never get an old
   file; the older copies are dropped as the new ones arrive. */
const SHELL_CACHE = "drop-rate-shell-v1";

function shellRequest(request) {
  if (request.method !== "GET" || request.headers.has("range")) return false;
  const url = new URL(request.url);
  return url.origin === self.location.origin
    && url.pathname.startsWith("/assets/")
    && /^[0-9a-f]{12}$/.test(url.searchParams.get("v") || "");
}

async function fromShell(request) {
  const cache = await caches.open(SHELL_CACHE);
  const kept = await cache.match(request);
  if (kept) return kept;
  const response = await fetch(request);
  if (response.status === 200 && /\bimmutable\b/.test(response.headers.get("Cache-Control") || "")) {
    try {
      await cache.put(request, response.clone());
      const {pathname, search} = new URL(request.url);
      for (const old of await cache.keys()) {
        const other = new URL(old.url);
        if (other.pathname === pathname && other.search !== search) await cache.delete(old);
      }
    } catch (_error) { /* device full: serve from the network as before */ }
  }
  return response;
}

self.addEventListener("install", () => { self.skipWaiting(); });
self.addEventListener("activate", event => { event.waitUntil(self.clients.claim()); });
self.addEventListener("fetch", event => {
  if (!shellRequest(event.request)) return;
  event.respondWith(fromShell(event.request).catch(() => fetch(event.request)));
});
