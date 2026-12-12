// Minimal service worker: makes the site installable and shows a friendly page when
// the phone is off the home network. Financial pages are never cached.
const SHELL = "household-shell-v46";
const OFFLINE = "/static/offline.html";

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(SHELL).then((cache) =>
    cache.addAll([OFFLINE, "/static/style.css", "/static/icon-192.png"])));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) =>
    Promise.all(keys.filter((key) => key !== SHELL).map((key) => caches.delete(key)))));
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  // Only page loads. Form posts go straight to the server: re-sending them from here can drop the
  // body (Safari on iPhone loses an attached photo), which the server sees as an expired form.
  if (event.request.mode !== "navigate" || event.request.method !== "GET") return;
  event.respondWith(fetch(event.request).catch(() => caches.match(OFFLINE)));
});
