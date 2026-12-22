// Minimal service worker: it exists so the browser offers "Install app". It has no fetch
// handler, so every request (API, login redirects, sync status) goes straight to the network
// and nothing is cached. Chrome no longer needs a fetch handler to offer install.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
