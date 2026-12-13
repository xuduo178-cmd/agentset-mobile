const PREFIX = 'agentset-phone-';
const VERSION = PREFIX + '__SHELL_DIGEST__';
const RELEASE = '/_phone/__SHELL_DIGEST__';
const INDEX = RELEASE + '/index.html';
const SHELL = ['index.html', 'style.css', 'app.js', 'outbox.js', 'migration.js', 'voice.js']
  .map(asset => RELEASE + '/' + asset);

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(VERSION);
    await cache.addAll(SHELL.map(url => new Request(url, {cache: 'reload', credentials: 'omit'})));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name.startsWith(PREFIX) && name !== VERSION) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin ||
      url.search) return;
  const path = event.request.mode === 'navigate' && url.pathname === '/' ? INDEX : url.pathname;
  if (!SHELL.includes(path)) return;
  event.respondWith(caches.open(VERSION).then(async cache =>
    (await cache.match(path)) || fetch(event.request)
  ));
});
