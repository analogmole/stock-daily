// 인터넷이 되면 늘 새 자료를, 안 되면 마지막으로 본 화면을 보여 준다
const C = 'daily-1', KEEP = ['./', 'index.html', 'data.json', 'manifest.webmanifest', 'icon-192.png'];
self.addEventListener('install', e => e.waitUntil(caches.open(C).then(c => c.addAll(KEEP)).then(() => self.skipWaiting())));
self.addEventListener('activate', e => e.waitUntil(caches.keys().then(k => Promise.all(k.filter(x => x !== C).map(x => caches.delete(x)))).then(() => self.clients.claim())));
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin) return;
  const key = u.origin + u.pathname;                       // data.json?숫자 를 한 칸에 저장
  e.respondWith(fetch(e.request, {cache: 'no-cache'}).then(r => {
    if (r.ok) { const c = r.clone(); e.waitUntil(caches.open(C).then(s => s.put(key, c))); }
    return r;
  }).catch(() => caches.match(key).then(r => r || Response.error())));
});
