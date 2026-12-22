// Minimal service worker: it exists so the browser offers "Install app". It caches nothing:
// every request goes to the network, so the API, the sync status and the user's data are never stale.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (event) => event.respondWith(fetch(event.request)));
