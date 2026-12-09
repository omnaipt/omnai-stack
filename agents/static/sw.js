// Service worker do cockpit OMNAI.
// v8 (31-07-2026): passou a rede primeiro para as paginas.
//
// A v7 servia da cache primeiro para tudo o que nao fosse /api/. Resultado: uma
// pagina actualizada no servidor nunca chegava ao telemovel, ficava para sempre
// a versao da primeira visita. Foi o que escondeu o botao "Ver PDF" no ecra
// Faturas depois de ele ja estar publicado.
//
// Agora: paginas e scripts vao buscar a rede primeiro e so caem na cache se
// estiverem offline. Icones e manifesto, que nao mudam, ficam cache primeiro.
const CACHE_NAME = "omnai-cockpit-v16";
const SHELL = [
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/apple-touch-icon.png",
  "/static/favicon-32.png",
  "/static/favicon-16.png",
  "/static/icon-maskable-192.png",
  "/static/icon-maskable-512.png",
  "/manifest.json"
];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(SHELL)).catch(() => {}));
  self.skipWaiting();
});

self.addEventListener("activate", e => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

const ESTATICO = /\.(png|ico|svg|webmanifest)$/i;

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);

  // API e acções: sempre rede, nunca cache.
  if (url.pathname.startsWith("/api/") ||
      url.pathname.startsWith("/actions/") ||
      url.pathname.startsWith("/tasks/")) {
    return;
  }

  // Imagens e manifesto: cache primeiro, que não mudam.
  if (ESTATICO.test(url.pathname) || url.pathname === "/manifest.json") {
    e.respondWith(
      caches.match(e.request).then(r => r || fetch(e.request).then(resp => {
        if (resp.ok) {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then(c => c.put(e.request, clone));
        }
        return resp;
      }))
    );
    return;
  }

  // Páginas: rede primeiro. A cache só existe para o caso de estares sem rede.
  // 07-08-2026: sem isto o fetch e servido da cache HTTP do browser e a
  // estrategia "rede primeiro" nunca chega a rede.
  let pedido = e.request;
  try { pedido = new Request(e.request, { cache: "reload" }); } catch (err) {}

  e.respondWith(
    fetch(pedido).then(resp => {
      if (resp.ok && resp.status === 200) {
        const clone = resp.clone();
        caches.open(CACHE_NAME).then(c => c.put(e.request, clone));
      }
      return resp;
    }).catch(() => caches.match(e.request).then(r => r || caches.match("/hoje")))
  );
});
