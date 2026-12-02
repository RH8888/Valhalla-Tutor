/* Minimal root-scoped Valhalla Tutor PWA Service Worker */
self.addEventListener('install', function () {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', function () {
  /* Keep authenticated portal requests network-backed without caching CSRF or sensitive pages. */
});
