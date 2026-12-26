// 结构选股台 service worker —— 只缓存外壳，行情与接口永远走网络
const CACHE = 'scan-shell-v1';
const SHELL = ['/', '/manifest.webmanifest', '/icon.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(k => k !== CACHE).map(k => caches.delete(k))
    )).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  const isApi = url.pathname.startsWith('/api/');
  if (e.request.method !== 'GET' || isApi) return;        // 接口不缓存

  if (url.pathname === '/' || url.pathname === '/index.html') {
    // 外壳：先网络，失败回落缓存（离线也能打开看上次列表）
    e.respondWith(
      fetch(e.request).then(resp => {
        const copy = resp.clone();
        caches.open(CACHE).then(c => c.put('/', copy));
        return resp;
      }).catch(() => caches.match('/'))
    );
    return;
  }

  e.respondWith(
    caches.match(e.request).then(hit => hit || fetch(e.request))
  );
});
