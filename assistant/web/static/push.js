// Push settings (Alpine component used on Ajustes).
document.addEventListener("alpine:init", () => {
  const b64ToBytes = (b64) => {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  };
  const deviceName = () => {
    const ua = navigator.userAgent;
    const m = /Android [\d.]+; ([^;)]+)/.exec(ua);
    if (m) return m[1].trim();
    if (/Windows/.test(ua)) return "Windows";
    if (/Mac OS/.test(ua)) return "Mac";
    if (/Linux/.test(ua)) return "Linux";
    return "Navegador";
  };
  const post = (url, body) =>
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body || {}),
    });

  Alpine.data("pushSettings", () => ({
    supported: "serviceWorker" in navigator && "PushManager" in window && "Notification" in window,
    permission: "Notification" in window ? Notification.permission : "denied",
    subscribed: false,
    busy: false,
    message: "",
    async init() {
      if (!this.supported) return;
      const reg = await navigator.serviceWorker.register("/sw.js");
      const sub = await reg.pushManager.getSubscription();
      this.subscribed = !!sub;
    },
    async enable() {
      this.busy = true;
      this.message = "";
      try {
        this.permission = await Notification.requestPermission();
        if (this.permission !== "granted") {
          this.message = "Permissão negada.";
          return;
        }
        const { key } = await (await fetch("/api/push/key", { credentials: "same-origin" })).json();
        const reg = await navigator.serviceWorker.ready;
        const sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: b64ToBytes(key),
        });
        const res = await post("/api/push/subscribe", { ...sub.toJSON(), device: deviceName() });
        if (!res.ok) throw new Error("falha ao registrar");
        this.subscribed = true;
        this.message = "Pronto! Toque em “Enviar notificação de teste”.";
      } catch (e) {
        this.message = "Não foi possível ativar: " + e.message;
      } finally {
        this.busy = false;
      }
    },
    async disable() {
      this.busy = true;
      try {
        const reg = await navigator.serviceWorker.ready;
        const sub = await reg.pushManager.getSubscription();
        if (sub) {
          await post("/api/push/unsubscribe", { endpoint: sub.endpoint });
          await sub.unsubscribe();
        }
        this.subscribed = false;
        this.message = "Notificações desativadas neste aparelho.";
      } finally {
        this.busy = false;
      }
    },
    async test() {
      this.busy = true;
      try {
        const res = await post("/api/push/test");
        const data = await res.json();
        this.message = data.message || (res.ok ? "Enviada." : "Falhou.");
      } catch (_) {
        this.message = "Sem conexão.";
      } finally {
        this.busy = false;
      }
    },
  }));
});
