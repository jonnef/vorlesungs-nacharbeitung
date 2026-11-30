// Service Worker der Web-App: offline lesen und lernen.
// __BASE__ und __VERSION__ setzt der Server beim Ausliefern ein (siehe main.service_worker).
const BASE = "__BASE__";
const VERSION = "__VERSION__";
const STATIC = "statisch-" + VERSION;   // mitgelieferte Dateien (KaTeX, Icons, app.js …)
const PAGES = "seiten";                 // zuletzt angesehene Seiten, für offline
const IMAGES = "folien";                // Folienbilder zu Seitenangaben
const OFFLINE_PAGE = BASE + "/lernen/offline";
const MAX_PAGES = 80, MAX_IMAGES = 150, NETWORK_TIMEOUT_MS = 5000;

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(STATIC);
    await cache.addAll([
      BASE + "/static/app.js?v=" + VERSION,
      BASE + "/static/vendor/katex/katex.min.js",
      BASE + "/static/vendor/katex/katex.min.css",
      BASE + "/static/icons/icon-192.png",
    ]);
    // Die Offline-Lernseite gleich mitnehmen, damit sie auch ohne vorherigen Besuch da ist.
    const pages = await caches.open(PAGES);
    try {
      const res = await fetch(OFFLINE_PAGE, { credentials: "include" });
      if (res.ok) await pages.put(OFFLINE_PAGE, res);
    } catch (e) { /* gerade offline – wird beim nächsten Mal nachgeholt */ }
    self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith("statisch-") && key !== STATIC) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

async function trim(cacheName, max) {
  const cache = await caches.open(cacheName);
  const keys = await cache.keys();
  for (let i = 0; i < keys.length - max; i++) await cache.delete(keys[i]);
}

// Seiten: zuerst das Netz (frische Daten), gespeicherte Fassung bei Funkloch oder nach 5 s Warten.
// „Lernen“ ohne Netz ist immer die Offline-Lernseite – die gespeicherte Online-Fassung könnte nicht bewerten.
async function page(request, learn) {
  const cache = await caches.open(PAGES);
  const network = fetch(request).then(async (res) => {
    if (res.ok && res.type === "basic") {
      await cache.delete(request);
      await cache.put(request, res.clone());
      trim(PAGES, MAX_PAGES);
    }
    return res;
  });
  network.catch(() => {});  // scheitert das Netz erst nach dem Timeout, ist das kein Fehler
  const cached = learn ? await cache.match(OFFLINE_PAGE) : await cache.match(request);
  const timeout = new Promise((resolve) => setTimeout(() => resolve(null), NETWORK_TIMEOUT_MS));
  try {
    const res = cached ? await Promise.race([network, timeout]) : await network;
    if (res) return res;
  } catch (e) { /* offline */ }
  if (cached) return cached;
  const fallback = await cache.match(OFFLINE_PAGE);
  return fallback || new Response("Offline – diese Seite ist nicht gespeichert.", {
    status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" } });
}

// Mitgelieferte Dateien ändern sich nur mit einem Update (neue VERSION): aus dem Speicher.
async function staticFile(request) {
  const cache = await caches.open(STATIC);
  const hit = await cache.match(request);
  if (hit) return hit;
  const res = await fetch(request);
  if (res.ok) cache.put(request, res.clone());
  return res;
}

// Folienbilder: gespeicherte zuerst (sie ändern sich nicht), sonst holen und merken.
async function image(request) {
  const cache = await caches.open(IMAGES);
  const hit = await cache.match(request);
  if (hit) return hit;
  const res = await fetch(request);
  if (res.ok) { cache.put(request, res.clone()); trim(IMAGES, MAX_IMAGES); }
  return res;
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || !url.pathname.startsWith(BASE + "/")) return;
  const path = url.pathname.slice(BASE.length);
  if (path.startsWith("/static/")) { event.respondWith(staticFile(request)); return; }
  if (path.includes("/folie/") && path.endsWith(".png")) { event.respondWith(image(request)); return; }
  if (request.mode === "navigate") { event.respondWith(page(request, path === "/lernen")); return; }
});

// ---------- Mitteilungen ----------
self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = { titel: event.data && event.data.text() }; }
  event.waitUntil(self.registration.showNotification(data.titel || "Vorlesungen", {
    body: data.text || "",
    icon: BASE + "/static/icons/icon-192.png",
    badge: BASE + "/static/icons/icon-192.png",
    tag: data.tag || undefined,
    renotify: !!data.tag,
    data: { url: BASE + (data.url || "/") },
  }));
});

// Antippen: offenes Fenster der App nach vorn holen und dorthin wechseln, sonst neu öffnen.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || BASE + "/";
  event.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of wins) {
      if (new URL(w.url).pathname.startsWith(BASE + "/")) {
        await w.focus();
        if ("navigate" in w) return w.navigate(url);
        return;
      }
    }
    return self.clients.openWindow(url);
  })());
});
