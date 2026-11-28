// Service worker do app dos barbeiros: guarda só arquivos estáticos (nunca páginas com dados pessoais)
const V = "barber-app-v1";
const ASSETS = ["/static/app.css", "/static/app.js", "/static/icons/icon-192.png", "/app/offline"];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(V).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== V).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const r = e.request; if (r.method !== "GET") return;
  const u = new URL(r.url);
  if (u.pathname.startsWith("/static/")) {
    e.respondWith(caches.match(r).then(hit => {
      const rede = fetch(r).then(res => { const cp = res.clone(); caches.open(V).then(c => c.put(r, cp)); return res; }).catch(() => hit);
      return hit || rede;
    }));
    return;
  }
  if (r.mode === "navigate" && u.pathname.startsWith("/app")) {
    e.respondWith(fetch(r).catch(() => caches.match("/app/offline")));
  }
});
