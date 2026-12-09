// Cloudyfami /home service worker (2026-12-10): only shows the platform's reminders and opens /home when one is
// tapped. It caches nothing and handles no requests, so the page updates as before. A reminder's text is one of
// the platform's fixed sentences (push.py TEXTS); the fallback below is used when one comes without text.
const FALLBACK = { title: 'Cloudyfami', body: '您有新的提醒，請打開 Cloudyfami 看看。', url: '/home' };

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (_) { data = {}; }
  const title = typeof data.title === 'string' && data.title ? data.title : FALLBACK.title;
  const body = typeof data.body === 'string' && data.body ? data.body : FALLBACK.body;
  // A browser that shows nothing for a push may stop delivering them, so one is always shown.
  event.waitUntil(self.registration.showNotification(title, { body, tag: 'cloudyfami', renotify: true,
    data: { url: FALLBACK.url } }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = new URL(FALLBACK.url, self.location.origin).href;
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const page = open.find((client) => new URL(client.url).pathname === FALLBACK.url);
    if (page) return page.focus();
    return self.clients.openWindow(url);
  })());
});
