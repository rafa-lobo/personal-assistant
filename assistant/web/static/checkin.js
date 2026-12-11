// Check-in form (Alpine component). Field rules mirror assistant/checkin/form.py.
document.addEventListener("alpine:init", () => {
  Alpine.data("checkinForm", () => {
    const cfg = JSON.parse(document.getElementById("checkin-config").textContent);
    const draftKey = `checkin:${cfg.date}:${cfg.kind}`;
    const byName = Object.fromEntries(cfg.fields.map((f) => [f.name, f]));
    const anchors = {};
    document.querySelectorAll("script[data-anchors]").forEach((el) => {
      anchors[el.dataset.anchors] = JSON.parse(el.textContent);
    });

    let answers = { ...cfg.answers };
    let draftRestored = false;
    try {
      const draft = JSON.parse(localStorage.getItem(draftKey) || "null");
      if (draft) {
        answers = { ...answers, ...draft };
        draftRestored = true;
      }
    } catch (_) {}

    return {
      answers,
      errors: {},
      message: "",
      sending: false,
      draftRestored,

      context() {
        const ctx = { ...this.answers };
        if (!(cfg.modeKey in byName) && cfg.dayMode != null) ctx[cfg.modeKey] = cfg.dayMode;
        return ctx;
      },
      visibleIn(name, ctx) {
        const f = byName[name];
        if (!f || !f.condition) return true;
        const dep = f.condition.campo;
        if (dep in byName && !this.visibleIn(dep, ctx)) return false;
        const v = ctx[dep];
        return v != null && f.condition.em.map(String).includes(String(v));
      },
      visible(name) {
        return this.visibleIn(name, this.context());
      },
      isRest() {
        return this.context()[cfg.modeKey] === "descanso";
      },
      is(name, value) {
        return this.answers[name] === value;
      },
      toggle(name, value) {
        this.answers[name] = this.answers[name] === value ? null : value;
        delete this.errors[name];
        this.save();
      },
      anchor(name) {
        const v = this.answers[name];
        return v != null && anchors[name] ? anchors[name][String(v)] || "" : "";
      },
      drops(name) {
        const m = /^(\d+)gts$/.exec(this.answers[name] || "");
        return m ? parseInt(m[1], 10) : null;
      },
      dropsLabel(name) {
        const n = this.drops(name);
        if (n != null) return `${n} gotas`;
        return this.answers[name] === "não" ? "não tomou" : "—";
      },
      step(name, delta) {
        const [lo, hi] = byName[name].dropRange;
        const n = this.drops(name);
        const next = Math.min(hi, Math.max(lo, (n == null ? (delta > 0 ? lo - 1 : lo + 1) : n) + delta));
        this.answers[name] = `${next}gts`;
        this.save();
      },
      save() {
        try {
          localStorage.setItem(draftKey, JSON.stringify(this.answers));
        } catch (_) {}
      },
      payload() {
        const ctx = this.context();
        const out = {};
        for (const f of cfg.fields) {
          let v = this.answers[f.name];
          if (typeof v === "string" && f.type === "texto") v = v.trim();
          out[f.name] = v === "" || v === undefined ? null : v;
          if (!this.visibleIn(f.name, ctx)) out[f.name] = null;
        }
        return out;
      },
      async submit() {
        this.message = "";
        this.errors = {};
        const ctx = this.context();
        const missing = cfg.fields.filter(
          (f) => this.visibleIn(f.name, ctx) && !f.skippable && (this.answers[f.name] == null || this.answers[f.name] === "")
        );
        if (missing.length && !confirm(`${missing.length} pergunta(s) sem resposta. Enviar assim mesmo?`)) {
          document.getElementById(`q-${missing[0].name}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
          return;
        }
        this.sending = true;
        try {
          const res = await fetch("/api/checkin", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            credentials: "same-origin",
            body: JSON.stringify({ date: cfg.date, kind: cfg.kind, answers: this.payload() }),
          });
          const data = await res.json().catch(() => ({}));
          if (res.ok && data.ok) {
            localStorage.removeItem(draftKey);
            window.location.href = "/?salvo=" + encodeURIComponent(cfg.kind);
            return;
          }
          if (res.status === 401) {
            this.message = "Sua sessão expirou. Entre de novo; as respostas ficam guardadas neste aparelho.";
          } else if (data.errors) {
            this.errors = data.errors;
            this.message = "Algumas respostas não são válidas.";
          } else {
            this.message = data.error || "Não foi possível salvar. Tente de novo.";
          }
        } catch (_) {
          this.message = "Sem conexão. As respostas ficaram guardadas neste aparelho; tente enviar de novo.";
        } finally {
          this.sending = false;
          this.save();
        }
      },
    };
  });
});
