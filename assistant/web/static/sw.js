// Service worker: push notifications with actions, and an offline shell for Hoje and Check-in.
// The server replaces __VERSION__ with a hash of the static files, so a deploy
// that changes any of them installs a new worker and drops the old cache. Every address
// of a static file carries that hash, so no cache can hand a page an older file.
const CACHE = "assistente-__VERSION__";
// Pages have personal content, so they live apart from the shell: logout drops only them.
// app.js knows this prefix too.
const PAGE_CACHE = "assistente-paginas-__VERSION__";
const SHELL = [
  "/static/app.css?v=__VERSION__",
  "/static/app.js?v=__VERSION__",
  "/static/checkin.js?v=__VERSION__",
  "/static/finance.js?v=__VERSION__",
  "/static/tasks.js?v=__VERSION__",
  "/static/vendor/alpine.min.js?v=__VERSION__",
  "/static/vendor/htmx.min.js?v=__VERSION__",
  "/static/icons/icon-192.png?v=__VERSION__",
  "/static/icons/badge-96.png?v=__VERSION__",
  "/static/icons/ui.svg?v=__VERSION__",
];
const PAGES = ["/", "/checkin"];
const OFFLINE = `<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sem conexão · Assistente</title><link rel="stylesheet" href="/static/app.css?v=__VERSION__"></head>
<body><main class="page"><h1>Sem conexão</h1>
<p>Esta página não está guardada neste aparelho.</p>
<p class="row-actions"><a class="btn primary" href="">Tentar de novo</a><a class="btn" href="/">Ir para Hoje</a></p>
</main></body></html>`;

// A page that was loading when the pages were cleared must not be kept.
let clears = 0;
function clearPages() {
  clears += 1;
  return caches.delete(PAGE_CACHE);
}

// Hoje is one page. A check-in is one page per day and kind.
const pageKey = (url) => (url.pathname === "/" ? "/" : url.pathname + url.search);

async function keepPage(url, res, since) {
  const cache = await caches.open(PAGE_CACHE);
  if (since === clears) await cache.put(pageKey(url), res);
}

async function offline(url) {
  if (PAGES.includes(url.pathname)) {
    const kept = await (await caches.open(PAGE_CACHE)).match(pageKey(url));
    if (kept) return kept;
  }
  // Never another page under this address.
  const headers = { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" };
  return new Response(OFFLINE, { status: 503, headers });
}

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL.map((url) => new Request(url, { cache: "reload" })))).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE && k !== PAGE_CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // Leaving, or a session that expired. The push subscription stays.
  if (url.pathname === "/logout" || (req.mode === "navigate" && url.pathname === "/login")) {
    event.waitUntil(clearPages());
  }
  if (req.method !== "GET") return;

  // Pages: network first; keep a copy of Hoje and Check-in for offline use. Anything a
  // page fetches (like the finance preview) is left to the network and never kept.
  if (req.mode === "navigate") {
    const since = clears;
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res.ok && PAGES.includes(url.pathname) && !res.redirected) {
            event.waitUntil(keepPage(url, res.clone(), since));
          }
          return res;
        })
        .catch(() => offline(url))
    );
    return;
  }
  // Static files: cache first, refresh in the background.
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(
      caches.match(req).then((cached) => {
        const network = fetch(req)
          .then((res) => {
            if (res.ok) {
              const copy = res.clone();
              caches.open(CACHE).then((c) => c.put(req, copy));
            }
            return res;
          })
          .catch(() => cached);
        return cached || network;
      })
    );
  }
});

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (_) {
    data = { title: "Assistente", body: event.data && event.data.text() };
  }
  const title = data.title || "Assistente";
  event.waitUntil(
    self.registration.showNotification(title, {
      body: data.body || "",
      tag: data.tag,
      renotify: !!data.renotify,
      actions: data.actions || [],
      icon: "/static/icons/icon-192.png?v=__VERSION__",
      badge: "/static/icons/badge-96.png?v=__VERSION__",
      data: { url: data.url || "/", taskId: data.taskId, occurrence: data.occurrence },
    })
  );
});

async function openUrl(url) {
  const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  for (const client of all) {
    if ("focus" in client) {
      await client.focus();
      if ("navigate" in client) return client.navigate(url);
      return client;
    }
  }
  return self.clients.openWindow(url);
}

self.addEventListener("notificationclick", (event) => {
  const { url, taskId, occurrence } = event.notification.data || {};
  event.notification.close();
  if (event.action && taskId) {
    event.waitUntil(
      fetch(`/api/tasks/${taskId}/action`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ action: event.action, occurrence }),
      })
        .then((res) => {
          if (!res.ok) return openUrl(url || "/");
        })
        .catch(() => openUrl(url || "/"))
    );
    return;
  }
  event.waitUntil(openUrl(url || "/"));
});
