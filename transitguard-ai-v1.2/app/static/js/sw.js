/* Service worker.
   - Pages and API calls always go to the network (never stale incident data or stale login state).
   - Static files: network first, cache only as a fallback, so app updates show up immediately.
   - If the server can't be reached, the offline page is shown; it checks every few seconds and
     reloads the page you wanted as soon as the server is back. */
const CACHE = 'transitguard-v3';
const SHELL = ['/offline', '/static/css/app.css', '/static/js/app.js', '/static/js/theme.js', '/static/icons/icon.svg', '/manifest.webmanifest'];
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(fetch(req).then((res) => {
      if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(req, copy)); }
      return res;
    }).catch(() => caches.match(req)));
    return;
  }
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() => caches.match('/offline').then((r) => r || new Response(
      '<h1>Offline</h1><p>Server unreachable. For emergencies call 999.</p>', { headers: { 'Content-Type': 'text/html' } }))));
  }
});
