// Service worker: push notifications with actions, and an offline shell for Hoje and Check-in.
// The server replaces __VERSION__ with a hash of the static files, so a deploy
// that changes any of them installs a new worker and drops the old cache.
const CACHE = "assistente-__VERSION__";
const SHELL = [
  "/static/app.css",
  "/static/app.js",
  "/static/checkin.js",
  "/static/finance.js",
  "/static/vendor/alpine.min.js",
  "/static/vendor/htmx.min.js",
  "/static/icons/icon-192.png",
  "/static/icons/badge-96.png",
  "/static/icons/ui.svg",
];
const PAGES = ["/", "/checkin"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Pages: network first; keep a copy of Hoje and Check-in for offline use.
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res.ok && PAGES.includes(url.pathname) && !res.redirected) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put(url.pathname, copy));
          }
          return res;
        })
        .catch(() => caches.match(url.pathname).then((r) => r || caches.match("/")))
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
      icon: "/static/icons/icon-192.png",
      badge: "/static/icons/badge-96.png",
      data: { url: data.url || "/", taskId: data.taskId },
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
  const { url, taskId } = event.notification.data || {};
  event.notification.close();
  if (event.action && taskId) {
    event.waitUntil(
      fetch(`/api/tasks/${taskId}/action`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ action: event.action }),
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
