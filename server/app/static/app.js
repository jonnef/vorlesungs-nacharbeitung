// Gemeinsames Skript aller Seiten: Service Worker anmelden, Offline-Hinweis, Lernpaket für
// unterwegs speichern und offline gesammelte Bewertungen abgleichen.
(function () {
  var script = document.currentScript;
  var BASE = script.dataset.base || "", DEMO = script.dataset.demo === "1";
  var PACKAGE = "vl-offline-paket", QUEUE = "vl-offline-bewertungen", PACKAGE_MAX_AGE_MS = 10 * 60 * 1000;

  function read(key, fallback) {
    try { var v = localStorage.getItem(key); return v ? JSON.parse(v) : fallback; } catch (e) { return fallback; }
  }
  function write(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch (e) { return false; }
  }
  function localDate(d) {
    d = d || new Date();
    return d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2) + "-" + ("0" + d.getDate()).slice(-2);
  }
  function uid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  // Bewertungen, die noch nicht beim Pi angekommen sind.
  function queue() { return read(QUEUE, []); }
  function enqueue(cardId, grade) {
    var q = queue();
    q.push({ id: uid(), karte: cardId, note: grade, tag: localDate() });
    return write(QUEUE, q);
  }

  var syncing = null;
  function sync() {
    if (DEMO || syncing || !navigator.onLine) return syncing || Promise.resolve(null);
    var pending = queue();
    if (!pending.length) return Promise.resolve(null);
    syncing = fetch(BASE + "/lernen/sync", {
      method: "POST", headers: { "Content-Type": "application/json" }, credentials: "include",
      body: JSON.stringify({ bewertungen: pending })
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (res) {
      if (res) {
        var sent = {};
        pending.forEach(function (p) { sent[p.id] = true; });
        write(QUEUE, queue().filter(function (p) { return !sent[p.id]; }));
        document.dispatchEvent(new CustomEvent("vl-sync", { detail: res }));
      }
      return res;
    }).catch(function () { return null; }).then(function (res) { syncing = null; return res; });
    return syncing;
  }

  // Lernpaket: auf „Heute“ und „Lernen“ im Hintergrund aktualisieren (höchstens alle 10 Minuten).
  function refreshPackage(force) {
    if (DEMO || !navigator.onLine) return Promise.resolve(null);
    var pkg = read(PACKAGE, null);
    if (!force && pkg && pkg.geholt && Date.now() - pkg.geholt < PACKAGE_MAX_AGE_MS) return Promise.resolve(pkg);
    return fetch(BASE + "/lernen/offline.json", { credentials: "include" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return null;
        data.geholt = Date.now();
        write(PACKAGE, data);
        return data;
      }).catch(function () { return null; });
  }

  window.VL = { base: BASE, demo: DEMO, read: read, write: write, queue: queue, enqueue: enqueue, sync: sync,
                refreshPackage: refreshPackage, localDate: localDate, PACKAGE: PACKAGE, QUEUE: QUEUE };

  // Offline-Hinweis oben auf jeder Seite
  function banner() {
    var el = document.getElementById("offline-banner");
    if (el) el.hidden = navigator.onLine;
  }
  window.addEventListener("online", function () { banner(); sync(); });
  window.addEventListener("offline", banner);

  document.addEventListener("DOMContentLoaded", function () {
    banner();
    var path = location.pathname.slice(BASE.length) || "/";
    var onLearn = path === "/lernen";
    sync().then(function (res) {
      // Auf „Lernen“ nach dem Abgleich neu laden, damit schon offline Gelerntes nicht noch einmal kommt.
      if (res && res.uebernommen && onLearn) location.reload();
      else if (path === "/" || onLearn) refreshPackage(!!res);
    });
  });

  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register(BASE + "/sw.js", { scope: BASE + "/" }).catch(function () {});
    // Offline-Lernseite einmal am Tag frisch speichern (falls das beim Installieren nicht ging).
    var day = localDate();
    if (!DEMO && navigator.onLine && window.caches && read("vl-offline-seite", "") !== day) {
      caches.open("seiten").then(function (c) { return c.add(BASE + "/lernen/offline"); })
        .then(function () { write("vl-offline-seite", day); }).catch(function () {});
    }
  }
})();
