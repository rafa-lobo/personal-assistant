// The task screens. Every action is a plain form that works without this file: here it
// only keeps the page, the list's position and what was being typed.
// Text from the server or the vault is only ever set with textContent.
(() => {
  const HEADERS = { "X-Task-Request": "1" };
  const OFFLINE = "Sem conexão: nada foi salvo.";
  const sheet = document.getElementById("task-sheet");
  const toastBox = document.getElementById("task-toast");
  const pagePanel = document.getElementById("task-page-panel");
  let boardRound = 0;
  let panelRound = 0;
  let newest = null; // the task just created
  let sheetUrl = null;
  let opener = null;
  let toastTimer = 0;
  let addQueue = Promise.resolve();

  // ---- talking to the server ------------------------------------------------

  async function post(url, body) {
    let res;
    try {
      res = await fetch(url, { method: "POST", headers: HEADERS, body, credentials: "same-origin" });
    } catch (_) {
      return { ok: false, message: OFFLINE };
    }
    if (res.redirected && new URL(res.url).pathname === "/login") {
      return { ok: false, message: "Sessão expirada: nada foi salvo. Entre de novo." };
    }
    try {
      return await res.json();
    } catch (_) {
      return { ok: false, message: "Não foi possível salvar. Tente de novo." };
    }
  }

  async function getPage(url) {
    try {
      const res = await fetch(url, { credentials: "same-origin", cache: "no-store" });
      if (!res.ok || (res.redirected && new URL(res.url).pathname === "/login")) return null;
      return await res.text();
    } catch (_) {
      return null;
    }
  }

  // ---- saying what happened -------------------------------------------------

  function say(text, { error = false, button = null } = {}) {
    const inSheet = sheet?.open;
    const said = inSheet ? sheet.querySelector("[data-said]") : null;
    if (said) {
      said.textContent = text;
      said.classList.toggle("error", error);
      return;
    }
    if (!toastBox) return;
    clearTimeout(toastTimer);
    const span = document.createElement("span");
    span.textContent = text;
    const parts = [span];
    if (button) {
      const el = document.createElement("button");
      el.type = "button";
      el.className = "toast-action";
      el.textContent = button.label;
      el.addEventListener("click", () => {
        toastBox.hidden = true;
        button.run();
      });
      parts.push(el);
    }
    toastBox.classList.toggle("error", error);
    toastBox.replaceChildren(...parts);
    toastBox.hidden = false;
    const hide = () => {
      if (toastBox.matches(":focus-within")) toastTimer = setTimeout(hide, 3000);
      else toastBox.hidden = true;
    };
    toastTimer = setTimeout(hide, button || error ? 8000 : 4000);
  }

  // ---- the list ---------------------------------------------------------------

  function markNewest() {
    if (!newest) return;
    document.querySelector(`.task-row[data-row="${CSS.escape(newest)}"]`)?.classList.add("is-new");
  }

  async function refreshBoard() {
    if (!document.getElementById("task-board")) return;
    const round = ++boardRound;
    const html = await getPage(location.pathname + location.search);
    if (!html || round !== boardRound) return;
    const doc = new DOMParser().parseFromString(html, "text/html");
    const board = document.getElementById("task-board");
    const fresh = doc.getElementById("task-board");
    if (!board || !fresh) return;

    // Keep the keyboard's place: the same row, else the one that took its place.
    const held = board.contains(document.activeElement) ? document.activeElement : null;
    const row = held?.closest(".task-row");
    const position = row ? [...board.querySelectorAll(".task-row")].indexOf(row) : -1;
    const part = held?.matches("[data-circle]") ? "[data-circle]" : ".task-main";

    board.replaceWith(fresh);
    markNewest();
    const heading = document.querySelector("[data-today-label]");
    const freshHeading = doc.querySelector("[data-today-label]");
    if (heading && freshHeading) heading.textContent = freshHeading.textContent;
    if (held) {
      const rows = [...fresh.querySelectorAll(".task-row")];
      const target = rows.find((r) => row && r.dataset.row === row.dataset.row) || rows[Math.min(position, rows.length - 1)];
      target?.querySelector(part)?.focus({ preventScroll: true });
    }
  }

  // ---- a task's details -------------------------------------------------------

  const panelHolder = () => (sheet?.open ? sheet.querySelector("[data-sheet-body]") : pagePanel);

  function changed(field) {
    if (field.type === "hidden" || field.type === "submit") return false;
    if (field.type === "radio" || field.type === "checkbox") return field.checked !== field.defaultChecked;
    return field.value !== field.defaultValue;
  }

  function unsaved(holder, except = null) {
    return [...(holder?.querySelectorAll("form[data-key] input, form[data-key] textarea") || [])].filter(
      (field) => field.form !== except && changed(field)
    );
  }

  async function refreshPanel(sent = null) {
    const holder = panelHolder();
    const panel = holder?.querySelector("[data-panel]");
    if (!panel) return;
    const round = ++panelRound;
    const html = await getPage(`/t/${encodeURIComponent(panel.dataset.panel)}/painel`);
    if (!html || round !== panelRound || !holder.isConnected) return;

    // What was typed in other sections, the open sections, the focus and the scroll survive.
    const drafts = unsaved(holder, sent).map((f) => ({
      key: f.form.dataset.key,
      name: f.name,
      choice: f.type === "radio" || f.type === "checkbox" ? f.value : null,
      value: f.value,
      checked: f.checked,
    }));
    const open = new Map([...holder.querySelectorAll("details[data-key]")].map((d) => [d.dataset.key, d.open]));
    const sentIn = sent?.closest("details[data-key]");
    if (sentIn && ["plan", "move", "cancel_plan"].includes(sent.elements.namedItem("action").value)) {
      open.set(sentIn.dataset.key, false);
    }
    const active = holder.contains(document.activeElement) ? document.activeElement : null;
    const focus = active && { key: active.form?.dataset.key, name: active.name, value: active.value };
    const top = holder.scrollTop;

    holder.innerHTML = html; // our own template, escaped by the server
    for (const d of holder.querySelectorAll("details[data-key]")) {
      if (open.has(d.dataset.key)) d.open = open.get(d.dataset.key);
    }
    for (const draft of drafts) {
      for (const f of holder.querySelectorAll("form[data-key] input, form[data-key] textarea")) {
        if (f.form.dataset.key !== draft.key || f.name !== draft.name) continue;
        if (draft.choice === null) f.value = draft.value;
        else if (f.value === draft.choice) f.checked = draft.checked;
      }
    }
    holder.scrollTop = top;
    if (active) {
      const controls = [...holder.querySelectorAll("button:not([disabled]), input:not([type=hidden]), textarea")];
      const same = controls.find(
        (c) => c.form?.dataset.key === focus.key && c.name === focus.name && c.value === focus.value
      );
      const target = same?.getClientRects().length ? same : holder.querySelector(".main-actions button, textarea");
      target?.focus({ preventScroll: true });
    }
  }

  async function loadSheet(url, section = null) {
    sheetUrl = url;
    const body = sheet.querySelector("[data-sheet-body]");
    const said = sheet.querySelector("[data-said]");
    said.textContent = "";
    said.classList.remove("error");
    body.replaceChildren();
    if (!sheet.open) sheet.showModal();
    const round = ++panelRound;
    const html = await getPage(`${url}/painel`);
    if (round !== panelRound || !sheet.open) return;
    if (!html) {
      say("Não foi possível abrir a tarefa. Confira a conexão.", { error: true });
      return;
    }
    body.innerHTML = html; // our own template, escaped by the server
    body.scrollTop = 0;
    const details = section && body.querySelector(`details[data-key="${CSS.escape(section)}"]`);
    if (details) {
      details.open = true;
      details.scrollIntoView({ block: "nearest" });
      details.querySelector(".option:not([disabled])")?.focus();
    } else {
      sheet.querySelector("[data-sheet-close]").focus();
    }
  }

  function openSheet(link) {
    const url = new URL(link.href, location.href).pathname;
    opener = link.closest(".task-row")?.dataset.row || null;
    history.pushState({ taskSheet: url }, "");
    loadSheet(url, link.dataset.focus || null);
  }

  function shutSheet() {
    if (!sheet?.open) return;
    panelRound += 1;
    sheet.close();
    sheet.querySelector("[data-sheet-body]").replaceChildren();
    sheetUrl = null;
    if (opener) document.querySelector(`.task-row[data-row="${CSS.escape(opener)}"] .task-main`)?.focus({ preventScroll: true });
  }

  function closeSheet({ saved = false } = {}) {
    if (!sheet?.open) return false;
    if (!saved && unsaved(sheet).length && !confirm("Descartar o que não foi salvo?")) return false;
    const pushed = history.state?.taskSheet;
    shutSheet();
    if (pushed) history.back(); // so the phone's back button and this agree
    return true;
  }

  addEventListener("popstate", (event) => {
    if (!sheet) return;
    if (sheet.open) {
      if (unsaved(sheet).length && !confirm("Descartar o que não foi salvo?")) {
        history.pushState({ taskSheet: sheetUrl }, "");
        return;
      }
      shutSheet();
    } else if (event.state?.taskSheet) {
      loadSheet(event.state.taskSheet);
    }
  });
  if (history.state?.taskSheet) history.replaceState(null, "");

  if (sheet) {
    sheet.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeSheet();
    });
    sheet.addEventListener("click", (event) => {
      if (event.target.closest("[data-sheet-close]")) closeSheet();
      if (event.target !== sheet) return;
      const box = sheet.getBoundingClientRect();
      const inside = event.clientX >= box.left && event.clientX <= box.right && event.clientY >= box.top && event.clientY <= box.bottom;
      if (!inside) closeSheet();
    });
  }

  // ---- actions ----------------------------------------------------------------

  async function undo(info) {
    const body = new FormData();
    body.set("action", "undo");
    body.set("ocorrencia", info.ocorrencia);
    const out = await post(info.url, body);
    say(out.message, { error: !out.ok });
    await Promise.all([refreshBoard(), refreshPanel()]);
  }

  async function send(form, submitter) {
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const body = new FormData(form);
    if (submitter?.name) body.set(submitter.name, submitter.value);
    const out = await post(form.getAttribute("action"), body);
    delete form.dataset.busy;
    if (!out.ok) {
      say(out.message, { error: true });
      if (out.message !== OFFLINE) refreshBoard(); // it may have changed elsewhere
      return;
    }
    let closed = false;
    if (sheet?.open && form.hasAttribute("data-close")) {
      // Only ask if another section has something typed.
      closed = unsaved(sheet, form).length ? false : closeSheet({ saved: true });
    }
    say(out.message, { button: out.undo ? { label: "Desfazer", run: () => undo(out.undo) } : null });
    await Promise.all([refreshBoard(), closed ? null : refreshPanel(form)]);
  }

  // ---- quick add ----------------------------------------------------------------

  function addFailed(title, message) {
    const list = document.querySelector("[data-add-failed]");
    if (!list) return say(message, { error: true });
    const item = document.createElement("li");
    const text = document.createElement("span");
    text.textContent = `Não salvou “${title}”: ${message}`;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn small";
    retry.textContent = "Tentar de novo";
    retry.addEventListener("click", () => {
      item.remove();
      add(title);
    });
    const drop = document.createElement("button");
    drop.type = "button";
    drop.className = "btn small";
    drop.textContent = "Descartar";
    drop.addEventListener("click", () => item.remove());
    item.append(text, retry, drop);
    list.append(item);
  }

  function add(title) {
    // One after the other, so several typed in a row keep their order.
    addQueue = addQueue
      .then(async () => {
        const body = new FormData();
        body.set("titulo", title);
        const out = await post("/tarefas/nova", body);
        if (!out.ok) return addFailed(title, out.message);
        newest = out.id;
        await refreshBoard();
        say(out.message, {
          button: {
            label: "Opções",
            run: () => document.querySelector(`.task-row[data-row="${CSS.escape(out.id)}"] a.task-main`)?.click(),
          },
        });
      })
      .catch(() => addFailed(title, "Tente de novo."));
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.matches("[data-quick-add]")) {
      event.preventDefault();
      const input = form.elements.namedItem("titulo");
      const title = input.value.trim();
      input.value = "";
      input.focus();
      if (title) add(title);
    } else if (form.matches("form[data-task]")) {
      event.preventDefault();
      send(form, event.submitter);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || !event.target.matches("[data-one-line]")) return;
    event.preventDefault();
    event.target.form.requestSubmit();
  });

  document.addEventListener("click", (event) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest("a[data-open]");
    if (link && sheet) {
      event.preventDefault();
      openSheet(link);
      return;
    }
    const plus = event.target.closest("a[data-add]");
    const input = plus && document.querySelector("[data-quick-add] input[name=titulo]");
    if (input) {
      event.preventDefault();
      input.scrollIntoView({ block: "center" });
      input.focus({ preventScroll: true });
    }
  });

  // A page left open goes on to the next day by itself, in the vault's time zone.
  function dayTurned() {
    const page = document.querySelector("#task-board, [data-panel]");
    if (!page?.dataset.tz) return false;
    try {
      return new Intl.DateTimeFormat("en-CA", { timeZone: page.dataset.tz }).format(new Date()) !== page.dataset.today;
    } catch (_) {
      return false;
    }
  }
  setInterval(() => {
    if (!document.hidden && dayTurned()) Promise.all([refreshBoard(), refreshPanel()]);
  }, 30000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    refreshBoard();
    if (dayTurned()) refreshPanel();
  });
  addEventListener("pageshow", (event) => event.persisted && refreshBoard());

  // Reached with #replanejar and no sheet: the task's own page.
  if (pagePanel && location.hash === "#replanejar") {
    const details = document.getElementById("replanejar");
    if (details) details.open = true;
  }
})();
