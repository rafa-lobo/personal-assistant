// Runs sw.js on stubs. Prints what each scenario in test_service_worker.py asks about.
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(process.argv[2], "utf8");
const ORIGIN = "https://app.test";

function worker() {
  const handlers = {};
  const stores = new Map();
  const key = (k) => {
    const url = new URL(typeof k === "string" ? k : k.url, ORIGIN);
    return url.pathname + url.search;
  };
  const open = async (name) => {
    if (!stores.has(name)) stores.set(name, new Map());
    const store = stores.get(name);
    return {
      addAll: async (list) => list.forEach((p) => store.set(key(p), new Response(`static ${key(p)}`))),
      put: async (k, res) => store.set(key(k), new Response(await res.text())),
      match: async (k) => store.get(key(k))?.clone(),
    };
  };
  const caches = {
    open,
    keys: async () => [...stores.keys()],
    delete: async (name) => stores.delete(name),
    match: async (k) => {
      for (const store of stores.values()) if (store.has(key(k))) return store.get(key(k)).clone();
    },
  };
  const net = { online: true, calls: [] };
  const fetchStub = async (req, options) => {
    const url = typeof req === "string" ? req : req.url;
    net.calls.push(url);
    if (options?.body) net.sent = JSON.parse(options.body);
    if (!net.online) throw new TypeError("Failed to fetch");
    if (net.gate) await net.gate;
    return net.reply?.() ?? new Response(`page ${key(url)}`);
  };
  const shown = [];
  const opened = [];
  let unregistered = false;
  const self = {
    location: new URL(`${ORIGIN}/sw.js`),
    addEventListener: (type, fn) => (handlers[type] = fn),
    skipWaiting: async () => {},
    clients: { claim: async () => {}, matchAll: async () => [], openWindow: async (u) => opened.push(u) },
    registration: {
      showNotification: async (title, options) => shown.push([title, options]),
      unregister: async () => (unregistered = true),
    },
  };
  class Request {
    constructor(url, options = {}) {
      this.url = new URL(url, ORIGIN).href;
      this.cache = options.cache;
    }
  }
  vm.runInNewContext(source, { self, caches, fetch: fetchStub, URL, Request, Response, Promise, console });

  async function fire(type, fields = {}) {
    const waits = [];
    let response;
    handlers[type]({ ...fields, waitUntil: (p) => waits.push(p), respondWith: (p) => (response = p) });
    const res = response && (await response);
    // A handler may add work while it runs.
    for (let n = -1; n !== waits.length; ) {
      n = waits.length;
      await Promise.all(waits);
    }
    await new Promise((done) => setTimeout(done));
    if (!res) return null;
    return { status: res.status, body: res.type === "opaqueredirect" ? "" : await res.text() };
  }
  const request = (path, mode, method = "GET") =>
    fire("fetch", { request: { url: new URL(path, ORIGIN).href, mode, method } });
  return {
    net,
    stores,
    fire,
    shown,
    opened,
    visit: (path) => request(path, "navigate"),
    post: (path) => request(path, "navigate", "POST"),
    xhr: (path) => request(path, "cors"),
    unregistered: () => unregistered,
    cached: () => [...stores.values()].flatMap((s) => [...s.keys()]).filter((k) => !k.startsWith("/static/")),
  };
}

const out = {};
let w = worker();
await w.fire("install");
await w.fire("activate");
await w.visit("/?salvo=noturno");
await w.visit("/checkin?d=2026-12-19&t=noturno");
await w.visit("/financas");
await w.visit("/financas/resumo");
out.cached = w.cached().sort();
const calls = w.net.calls.length;
out.fragment = await w.xhr("/financas/resumo");
out.fragmentFetched = w.net.calls.length - calls;
w.net.online = false;
out.offlineHome = await w.visit("/");
out.offlineCheckin = await w.visit("/checkin?d=2026-12-19&t=noturno");
out.offlineOtherDay = await w.visit("/checkin?d=2026-12-18&t=noturno");
out.offlineFinance = await w.visit("/financas");
out.offlineTasks = await w.visit("/tarefas");
out.offlineStatic = await w.xhr("/static/app.css?v=__VERSION__");

// Logout, then offline.
w = worker();
await w.fire("install");
await w.visit("/");
out.logoutAnswered = await w.post("/logout");
out.afterLogout = w.cached();
out.shellKept = [...w.stores.values()].some((s) => s.has("/static/app.css?v=__VERSION__"));
w.net.online = false;
out.offlineAfterLogout = await w.visit("/");

// Logout without a connection still clears.
w = worker();
await w.visit("/");
w.net.online = false;
await w.post("/logout");
out.afterOfflineLogout = w.cached();

// An expired session: Hoje redirects, then the login page is shown.
w = worker();
await w.visit("/");
w.net.reply = () => ({ type: "opaqueredirect", status: 0, ok: false, redirected: false });
await w.visit("/");
w.net.reply = null;
await w.visit("/login");
out.afterLogin = w.cached();
w.net.online = false;
out.offlineAfterExpiry = await w.visit("/");

// A page still loading at logout must not come back to the cache.
w = worker();
let release;
w.net.gate = new Promise((done) => (release = done));
const loading = w.visit("/");
await new Promise((done) => setTimeout(done));
await w.post("/logout");
release();
await loading;
out.afterRace = w.cached();

// A deploy drops what older workers kept, including pages in their only cache.
w = worker();
w.stores.set("assistente-old", new Map([["/", new Response("old")]]));
await w.fire("activate");
out.afterUpdate = w.cached();

// Push still works after a logout.
w = worker();
await w.post("/logout");
await w.fire("push", { data: { json: () => ({ title: "Lembrete", url: "/tarefas" }) } });
await w.fire("notificationclick", {
  notification: { data: { url: "/tarefas" }, close() {} },
});
out.push = { title: w.shown[0][0], opened: w.opened, unregistered: w.unregistered() };

// A notification's button says which occurrence it was about.
w = worker();
const about = { title: "T", taskId: "curso123", occurrence: "2027-01-05 09:00", url: "/t/curso123" };
await w.fire("push", { data: { json: () => about } });
await w.fire("notificationclick", {
  action: "done",
  notification: { data: w.shown[0][1].data, close() {} },
});
out.action = { url: w.net.calls.at(-1), sent: w.net.sent };

console.log(JSON.stringify(out));
