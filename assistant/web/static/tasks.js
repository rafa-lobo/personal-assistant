// The task screens. Every action is a plain form that works without this file: here it
// only keeps the page, the list's position and what was being typed.
// Text from the server or the vault is only ever set with textContent.
(() => {
  const HEADERS = { "X-Task-Request": "1" };
  const SAVE_THEMSELVES = ["titulo", "waiting_for", "descricao", "edit_item", "check_item", "add_item"];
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
  let pressingDragCard = false;
  let dragged = null; // a task of Semana, while it is dragged
  let dropsLeft = 0;
  let refreshAfterDrag = false;

  // A double click must not reach what moved under the pointer: the next row, or what is
  // behind a sheet that just opened or closed. The same goes for a double Enter on a circle,
  // as the focus moves to the next one.
  const TOO_SOON = 600; // ms
  const JUST_CHANGED = 400; // ms
  const SAME_SPOT = 24; // px
  let lastClick = null;
  let lastKeyed = -TOO_SOON;
  let changedAt = -TOO_SOON;
  const screenChanged = () => (changedAt = performance.now());

  function repeated(event) {
    const at = event.target;
    const now = performance.now();
    if (event.detail === 0) {
      if (!at.closest("[data-circle]")) return false;
      const again = now - lastKeyed < TOO_SOON;
      lastKeyed = now;
      return again;
    }
    if (at.closest("input, textarea, select, [data-quick-add]")) return false;
    const before = lastClick;
    lastClick = { x: event.clientX, y: event.clientY, at: now };
    if (!before || Math.hypot(lastClick.x - before.x, lastClick.y - before.y) > SAME_SPOT) return false;
    // The second part is for slow storage: the screen moved just before the second click.
    return now - before.at < TOO_SOON || (changedAt > before.at && now - changedAt < JUST_CHANGED);
  }

  // Esc, the back button or scrolling in between: the next click is a new intention.
  const newIntention = () => (lastClick = null);
  document.addEventListener("wheel", newIntention, { passive: true });
  document.addEventListener("keydown", (event) => event.key === "Escape" && newIntention());

  document.addEventListener(
    "click",
    (event) => {
      if (!repeated(event)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
    },
    true
  );

  // ---- talking to the server ------------------------------------------------

  async function post(url, body) {
    let res;
    try {
      // keepalive: what is being saved as the page is left still arrives (up to 64 KB)
      const keepalive = SAVE_THEMSELVES.includes(body.get("action")) && (body.get("descricao") || "").length < 20000;
      res = await fetch(url, { method: "POST", headers: HEADERS, body, credentials: "same-origin", keepalive });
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
    const said = sheet?.open ? sheet.querySelector("[data-said]") : null;
    if (!said && !toastBox) return;
    const span = document.createElement("span");
    span.textContent = text;
    const parts = [span];
    if (button) {
      const el = document.createElement("button");
      el.type = "button";
      el.className = "toast-action";
      el.textContent = button.label;
      el.addEventListener("click", () => {
        if (said) said.replaceChildren();
        else toastBox.hidden = true;
        button.run();
      });
      parts.push(el);
    }
    if (said) {
      said.classList.toggle("error", error);
      said.replaceChildren(...parts);
      return;
    }
    clearTimeout(toastTimer);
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
    if (pressingDragCard || dragged || dropsLeft) return void (refreshAfterDrag = true);

    // Keep the keyboard's place: the same row, else the one that took its place.
    const held = board.contains(document.activeElement) ? document.activeElement : null;
    const row = held?.closest(".task-row");
    const same = (r) => row && r.dataset.row === row.dataset.row && r.dataset.plan === row.dataset.plan;
    const position = row ? [...board.querySelectorAll(".task-row")].indexOf(row) : -1;
    const part = held?.matches("[data-circle]") ? "[data-circle]" : ".task-main";
    for (const more of board.querySelectorAll("details[data-key]")) {
      const next = fresh.querySelector(`details[data-key="${more.dataset.key}"]`);
      if (next) next.open = more.open;
    }
    const scroll = board.querySelector(".to-plan")?.scrollTop || 0;
    const adding = board.querySelector("[data-adding]"); // what is being typed stays
    if (adding) fresh.querySelector("[data-adding]")?.replaceWith(adding);

    board.replaceWith(fresh);
    if (scroll) fresh.querySelector(".to-plan").scrollTop = scroll;
    screenChanged();
    markNewest();
    const heading = document.querySelector("[data-today-label]");
    const freshHeading = doc.querySelector("[data-today-label]");
    if (heading && freshHeading) heading.textContent = freshHeading.textContent;
    const day = document.querySelector("[data-quick-add] [name=dia]"); // "amanhã" moves on at midnight
    const freshDay = doc.querySelector("[data-quick-add] [name=dia]");
    if (day && freshDay) day.value = freshDay.value;
    if (held && adding?.contains(held)) held.focus({ preventScroll: true });
    else if (held) {
      const rows = [...fresh.querySelectorAll(".task-row")];
      const target = rows.find(same) || rows.find((r) => row && r.dataset.row === row.dataset.row) || rows[Math.min(position, rows.length - 1)];
      target?.querySelector(part)?.focus({ preventScroll: true });
    }
  }

  // ---- the title and what a task waits for save themselves ---------------------

  // On leaving the field, Enter and closing. Not as it is typed: each save is a history line.
  // Nothing is said on success: a message would move what is about to be clicked.
  function selfSaver(name, failed) {
    let saves = Promise.resolve(true);
    let refused = null; // not tried again until it changes, so the panel can still close
    const find = () => panelHolder()?.querySelector(`textarea[data-one-line][name="${name}"]`);
    const changed = (box = find()) => !!box && box.value !== box.defaultValue && box.value !== refused;

    function save() {
      const box = find();
      if (!changed(box)) return saves;
      const typed = box.value;
      const before = box.defaultValue;
      const url = box.form.getAttribute("action");
      const body = new FormData(box.form);
      box.defaultValue = typed; // on its way: not unsaved, and not sent twice
      box.value = typed;
      saves = saves.then(async () => {
        const out = await post(url, body);
        if (out.ok) {
          refused = null;
          refreshBoard();
          return true;
        }
        refused = typed;
        if (box.isConnected) {
          const now = box.value;
          box.defaultValue = before;
          box.value = now;
        }
        say(`${failed(typed)}: ${out.message}`, { error: true });
        return false;
      });
      return saves;
    }
    return { changed, save };
  }

  const oneLiners = [
    selfSaver("titulo", (typed) => `Título “${typed}” não salvo`),
    selfSaver("por", (typed) => `“${typed}” não salvo`),
  ];
  const saveLines = () => Promise.all(oneLiners.map((field) => field.save())).then((all) => all.every(Boolean));
  const linesChanged = () => oneLiners.some((field) => field.changed());

  document.addEventListener("change", (event) => event.target.matches("[data-one-line]") && saveLines());

  // ---- so do the notes ---------------------------------------------------------

  const NOTES_PAUSE = 1200; // ms without typing
  let notesSaves = Promise.resolve(true);
  let notesSending = 0;
  let notesRefused = null;
  let notesTimer = 0;
  let savesStarted = 0; // a panel read while something was being saved is already old

  const notesBox = () => panelHolder()?.querySelector("form[data-notes] textarea");
  const notesChanged = (box = notesBox()) => !!box && box.value !== box.defaultValue && box.value !== notesRefused;

  function notesState(text) {
    const state = panelHolder()?.querySelector("[data-notes-state]");
    if (state) state.textContent = text;
  }

  function saveNotes() {
    clearTimeout(notesTimer);
    const box = notesBox();
    if (!notesChanged(box)) return notesSaves;
    const form = box.form;
    const typed = box.value;
    const before = box.defaultValue;
    box.defaultValue = typed; // on its way: not unsaved, and not sent twice
    notesSending += 1;
    savesStarted += 1;
    notesState("Salvando…");
    notesSaves = notesSaves.then(async () => {
      const body = new FormData(form);
      body.set("descricao", typed);
      const out = await post(form.getAttribute("action"), body);
      notesSending -= 1;
      if (out.ok) {
        notesRefused = null;
        form.elements.namedItem("visto").value = out.visto;
        if (!notesSending) notesState("Salvo");
        return true;
      }
      notesRefused = typed;
      if (box.isConnected) box.defaultValue = before;
      notesState("Não salvo");
      say(`Notas não salvas: ${out.message}`, { error: true });
      return false;
    });
    return notesSaves;
  }

  document.addEventListener("input", (event) => {
    if (!event.target.closest("form[data-notes]")) return;
    notesState("");
    clearTimeout(notesTimer);
    notesTimer = setTimeout(saveNotes, NOTES_PAUSE);
  });
  document.addEventListener("change", (event) => event.target.closest("form[data-notes]") && saveNotes());
  addEventListener("online", () => {
    notesRefused = null;
    saveNotes();
  });

  // ---- the checklist -------------------------------------------------------------

  // Each tap shows at once and is sent in order. The list is read again only after the last
  // one, so it never goes back while more are on their way.
  let checkQueue = Promise.resolve();
  let checksLeft = 0;

  const itemEdits = () =>
    [...(panelHolder()?.querySelectorAll("form[data-autosave] textarea[name=novo]") || [])].filter(
      (box) => box.value !== box.defaultValue
    );

  function queueCheck(form, { failed = () => {}, done = () => {} } = {}) {
    const url = form.getAttribute("action");
    const body = new FormData(form);
    const list = form.closest("[data-checklist]").querySelector("[data-check-list]");
    const item = form.closest("[data-number]");
    checksLeft += 1;
    savesStarted += 1;
    const result = checkQueue.then(async () => {
      body.set("visto_checklist", list.dataset.version);
      if (item) body.set("numero", item.dataset.number);
      const out = await post(url, body);
      checksLeft -= 1;
      if (out.ok) {
        list.dataset.version = out.visto_checklist;
        done(out);
      } else failed(out);
      if (!checksLeft) {
        refreshBoard();
        await refreshChecklist();
      }
      return out.ok;
    });
    checkQueue = result.catch(() => {});
    return result;
  }

  async function refreshChecklist() {
    const panel = panelHolder()?.querySelector("[data-panel]");
    if (!panel?.querySelector("[data-check-list]")) return;
    const html = await getPage(`/t/${encodeURIComponent(panel.dataset.panel)}/painel`);
    if (!html || checksLeft || !panel.isConnected) return;
    const fresh = new DOMParser().parseFromString(html, "text/html");
    const list = panel.querySelector("[data-check-list]");
    const active = list.contains(document.activeElement) ? document.activeElement : null;
    if (!itemEdits().length) {
      const place = active && {
        number: active.closest("[data-number]")?.dataset.number,
        part: active.matches("textarea") ? "textarea" : active.matches(".check-btn") ? ".check-btn" : ".check-remove",
        at: active.selectionStart,
      };
      const next = fresh.querySelector("[data-check-list]");
      list.replaceWith(next);
      screenChanged();
      if (place) {
        const target =
          next.querySelector(`[data-number="${place.number}"] ${place.part}`) ||
          next.querySelector(`li:last-child ${place.part}`) ||
          panel.querySelector(".check-add input[name=texto]");
        target.focus({ preventScroll: true });
        if (place.part === "textarea" && target.matches("textarea")) target.setSelectionRange(place.at, place.at);
      }
    }
    for (const part of [".panel-title .task-labels", 'details[data-key="historico"] .history']) {
      const now = panel.querySelector(part);
      const next = fresh.querySelector(part);
      if (now && next) now.replaceWith(next);
    }
  }

  function toggleItem(form) {
    const item = form.closest(".check-item");
    const next = form.elements.namedItem("feito");
    const button = form.querySelector(".check-btn");
    const show = (done) => {
      item.classList.toggle("done", done);
      button.setAttribute("aria-checked", String(done));
      next.value = done ? "0" : "1";
      item.querySelector('input[value="remove_item"]').form.elements.namedItem("feito").value = done ? "1" : "0";
    };
    const done = next.value === "1";
    queueCheck(form, {
      failed: (out) => {
        show(!done);
        say(out.message, { error: true });
      },
    });
    show(done);
  }

  function editItem(form) {
    const box = form.elements.namedItem("novo");
    const typed = box.value.split(/\s+/).filter(Boolean).join(" ");
    const before = box.defaultValue;
    if (!typed || typed === before) {
      box.value = before; // to remove it there is a button
      return Promise.resolve(true);
    }
    const seen = [...form.closest(".check-item").querySelectorAll("input[name=texto]")];
    const sent = queueCheck(form, {
      failed: (out) => {
        box.defaultValue = before;
        box.value = before;
        for (const field of seen) field.value = before;
        say(`“${typed}” não salvo: ${out.message}`, { error: true });
      },
    });
    box.defaultValue = typed;
    box.value = typed;
    for (const field of seen) field.value = typed; // what the next tap on it is about
    return sent;
  }

  function addItem(form) {
    const input = form.elements.namedItem("texto");
    const text = input.value.trim();
    if (!text) return;
    const waiting = document.createElement("li");
    waiting.className = "check-item pending";
    waiting.textContent = text;
    queueCheck(form, {
      failed: (out) => {
        waiting.remove();
        if (!input.value) input.value = text;
        say(`“${text}” não salvo: ${out.message}`, { error: true });
      },
    });
    form.closest("[data-checklist]").querySelector("[data-check-list]").append(waiting);
    input.value = "";
    input.focus();
  }

  function removeItem(form) {
    const item = form.closest(".check-item");
    queueCheck(form, {
      failed: (out) => {
        item.hidden = false;
        say(out.message, { error: true });
      },
      done: (out) => {
        const removed = Number(item.dataset.number);
        for (const following of item.parentElement.querySelectorAll("[data-number]")) {
          if (Number(following.dataset.number) > removed) following.dataset.number -= 1;
        }
        item.remove();
        say(out.message, { button: { label: "Desfazer", run: () => undo(out.undo) } });
      },
    });
    const next = item.nextElementSibling || item.previousElementSibling;
    (next?.querySelector(".check-remove") || item.closest("[data-checklist]").querySelector(".check-add input[name=texto]")).focus({ preventScroll: true });
    item.hidden = true;
  }

  function submitCheck(form) {
    const action = form.elements.namedItem("action").value;
    if (action === "check_item") toggleItem(form);
    else if (action === "edit_item") form.elements.namedItem("novo").blur(); // leaving it saves
    else if (action === "add_item") addItem(form);
    else removeItem(form);
  }

  document.addEventListener("change", (event) => event.target.matches("textarea[name=novo]") && editItem(event.target.form));

  // Everything that saves itself, now. False: something was refused and is still on screen.
  async function saveAll() {
    const sent = [saveLines(), saveNotes(), ...itemEdits().map((box) => editItem(box.form))];
    return (await Promise.all(sent)).every(Boolean);
  }
  const selfSaving = () => notesChanged() || notesSending > 0 || itemEdits().length > 0;

  document.addEventListener("visibilitychange", () => document.hidden && saveAll());
  addEventListener("pagehide", () => saveAll());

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
    let html = null;
    let started;
    do {
      started = savesStarted;
      await Promise.all([notesSaves, checkQueue]);
      html = await getPage(panel.dataset.source || `/t/${encodeURIComponent(panel.dataset.panel)}/painel`);
      if (!html || round !== panelRound || !holder.isConnected) return;
    } while (started !== savesStarted);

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
    if (sentIn && ["plan", "move", "cancel_plan", "work_log"].includes(sent.elements.namedItem("action").value)) {
      open.set(sentIn.dataset.key, false);
    }
    const active = holder.contains(document.activeElement) ? document.activeElement : null;
    const focus = active && { key: active.form?.dataset.key, name: active.name, value: active.value, at: active.matches("textarea") ? active.selectionStart : null };
    const top = holder.scrollTop;

    holder.innerHTML = html; // our own template, escaped by the server
    screenChanged();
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
      if (target && target === same && focus.at !== null) target.setSelectionRange(focus.at, focus.at);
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
    screenChanged();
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

  function openSheet(url, rowId, section = null) {
    if (!sheet) {
      location.assign(url);
      return;
    }
    opener = rowId;
    history.pushState({ taskSheet: url }, "");
    loadSheet(url, section);
  }

  function shutSheet() {
    if (!sheet?.open) return;
    panelRound += 1;
    sheet.close();
    screenChanged();
    sheet.querySelector("[data-sheet-body]").replaceChildren();
    sheetUrl = null;
    if (opener) {
      const rowLink = document.querySelector(`.task-row[data-row="${CSS.escape(opener)}"] .task-main`);
      (rowLink || document.querySelector("[data-quick-add] input[name=titulo]"))?.focus({ preventScroll: true });
    }
  }

  function closeSheet({ saved = false } = {}) {
    if (!sheet?.open) return false;
    if (linesChanged() || selfSaving()) {
      saveAll().then((ok) => ok && closeSheet({ saved }));
      return false;
    }
    if (!saved && unsaved(sheet).length && !confirm("Descartar o que não foi salvo?")) return false;
    const pushed = history.state?.taskSheet;
    shutSheet();
    if (pushed) history.back(); // so the phone's back button and this agree
    return true;
  }

  addEventListener("popstate", (event) => {
    if (!sheet) return;
    if (sheet.open) {
      newIntention(); // only the back button gets here with the sheet open
      if (selfSaving()) {
        history.pushState({ taskSheet: sheetUrl }, ""); // it closes once they are saved
        closeSheet();
        return;
      }
      saveLines();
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
    const onBackdrop = (event) => {
      if (event.target !== sheet) return false;
      const box = sheet.getBoundingClientRect();
      return event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom;
    };
    let pressedBackdrop = false;
    sheet.addEventListener("pointerdown", (event) => (pressedBackdrop = onBackdrop(event)));
    sheet.addEventListener("click", (event) => {
      if (event.target.closest("[data-sheet-close]")) closeSheet();
      // Selecting text may end outside: only a click that also began there closes.
      else if (pressedBackdrop && onBackdrop(event)) closeSheet();
    });
    sheet.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeSheet();
    });
    // The browser lets a repeated Esc through `cancel`, so the key is taken before it.
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !sheet.open) return;
      event.preventDefault();
      if (!event.repeat) closeSheet();
    });
    sheet.addEventListener("close", () => {
      if (sheet.open || !sheetUrl) return; // closed by this script
      sheet.showModal(); // closed by the browser alone: put it back and close it properly
      closeSheet();
    });
  }

  // ---- actions ----------------------------------------------------------------

  async function undo(info) {
    const body = new FormData();
    for (const [name, value] of Object.entries(info)) if (name !== "url") body.set(name, value);
    const out = await post(info.url, body);
    say(out.message, { error: !out.ok });
    await Promise.all([refreshBoard(), refreshPanel()]);
  }

  async function send(form, submitter) {
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    await saveAll(); // first, so the refreshed panel has what was typed
    const body = new FormData(form);
    if (submitter?.name) body.set(submitter.name, submitter.value);
    const out = await post(form.getAttribute("action"), body);
    delete form.dataset.busy;
    if (!out.ok) {
      say(out.message, { error: true });
      if (out.message !== OFFLINE) refreshBoard(); // it may have changed elsewhere
      return;
    }
    if (!sheet?.open && form.closest("[data-source]")) { // the page with only this form
      location.href = `${form.elements.namedItem("volta").value}?msg=${encodeURIComponent(out.message)}`;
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

  // ---- Semana: dragging a task to a day -------------------------------------------

  // Only with a mouse: on a touch screen the same gesture scrolls, and the calendar icon does
  // all of this. Each drop shows at once and is sent in order, like the checklist.
  let dropQueue = Promise.resolve();

  const dayBox = (day) => document.querySelector(`.week-day[data-day="${CSS.escape(day)}"]`);
  const copying = (event) => event.ctrlKey || event.altKey; // Option on a Mac

  // What a drop there would do, or null.
  function dropAction(card, target, copy) {
    const { from, plan, planDay } = card.dataset;
    if (target.hasAttribute("data-none")) return from === "day" && !copy ? { action: "cancel_plan", plano: plan } : null;
    const dia = target.dataset.day;
    if (card.closest("[data-day]")?.dataset.day === dia) return null;
    if (copy || from === "none") return { action: "plan", dia };
    const action = from === "late" ? "replan" : "move";
    return plan ? { action, plano: plan, dia_origem: planDay, dia } : { action, dia };
  }

  function clearDrop() {
    for (const el of document.querySelectorAll(".drop-here")) el.classList.remove("drop-here");
  }

  document.addEventListener("pointerdown", (event) => {
    const card = event.target.closest?.(".week-card");
    if (!card) return;
    card.draggable = event.pointerType === "mouse" && !!card.dataset.row && card.hasAttribute("data-can-move") && !card.matches(".sending");
    pressingDragCard = card.draggable && event.button === 0;
  });

  function resumeBoardRefresh() {
    if (refreshAfterDrag && !pressingDragCard && !dragged && !dropsLeft) {
      refreshAfterDrag = false;
      refreshBoard();
    }
  }

  function releaseDragCard() {
    if (!pressingDragCard) return;
    pressingDragCard = false;
    resumeBoardRefresh();
  }

  document.addEventListener("pointerup", releaseDragCard);
  document.addEventListener("pointercancel", releaseDragCard);

  document.addEventListener("dragstart", (event) => {
    const card = event.target.closest?.(".week-card");
    if (!card?.draggable) return;
    dragged = card;
    pressingDragCard = false;
    event.dataTransfer.effectAllowed = "copyMove";
    event.dataTransfer.setData("text/plain", card.querySelector(".week-title").textContent);
    // After the browser took the picture it drags.
    setTimeout(() => {
      card.classList.add("dragging");
      const board = document.getElementById("task-board");
      board.classList.add("is-dragging");
      board.classList.toggle("from-day", card.dataset.from === "day");
    });
  });

  document.addEventListener("dragover", (event) => {
    if (!dragged) return;
    const target = event.target.closest?.("[data-drop]");
    const copy = copying(event);
    const possible = target && dropAction(dragged, target, copy);
    clearDrop();
    if (!possible) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = copy ? "copy" : "move";
    target.classList.add("drop-here");
  });

  document.addEventListener("drop", (event) => {
    const card = dragged;
    const target = card && event.target.closest?.("[data-drop]");
    const what = target && dropAction(card, target, copying(event));
    if (!what) return;
    event.preventDefault();
    sendDrop(card, target, what);
  });

  document.addEventListener("dragend", () => {
    dragged?.classList.remove("dragging");
    dragged = null;
    clearDrop();
    document.getElementById("task-board")?.classList.remove("is-dragging", "from-day");
    resumeBoardRefresh();
  });

  function sendDrop(card, target, what) {
    const url = `/t/${encodeURIComponent(card.dataset.row)}/acao`;
    const body = new FormData();
    for (const [name, value] of Object.entries(what)) body.set(name, value);
    const home = { list: card.parentElement, next: card.nextElementSibling };
    const shown = what.action === "plan" && card.dataset.from !== "none" ? card.cloneNode(true) : card;
    shown.classList.remove("dragging");
    shown.classList.add("sending");
    const box = what.dia ? dayBox(what.dia) : target.querySelector('[data-group="sem-dia"]'); // the strip has no list
    const list = box.querySelector(".task-list");
    list.append(shown);
    dropsLeft += 1;
    dropQueue = dropQueue.then(async () => {
      const out = await post(url, body);
      dropsLeft -= 1;
      if (out.ok) {
        say(out.message, { button: out.undo ? { label: "Desfazer", run: () => undo(out.undo) } : null });
      } else {
        if (shown === card) home.list.insertBefore(card, home.next?.parentElement === home.list ? home.next : null);
        else shown.remove();
        shown.classList.remove("sending");
        say(out.message, { error: true });
      }
      if (dropsLeft) return;
      refreshAfterDrag = false;
      await refreshBoard();
    });
  }

  // ---- quick add ----------------------------------------------------------------

  function addFailed(title, message, day, unscheduled) {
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
      add(title, day, unscheduled);
    });
    const drop = document.createElement("button");
    drop.type = "button";
    drop.className = "btn small";
    drop.textContent = "Descartar";
    drop.addEventListener("click", () => item.remove());
    item.append(text, retry, drop);
    list.append(item);
  }

  function add(title, day, unscheduled) {
    // One after the other, so several typed in a row keep their order.
    addQueue = addQueue
      .then(async () => {
        const body = new FormData();
        body.set("titulo", title);
        if (day) body.set("dia", day);
        if (unscheduled) body.set("sem_dia", "1");
        const out = await post("/tarefas/nova", body);
        if (!out.ok) return addFailed(title, out.message, day, unscheduled);
        newest = out.id;
        await refreshBoard();
        say(out.message, {
          button: {
            label: "Opções",
            run: () => openSheet(`/t/${encodeURIComponent(out.id)}`, out.id),
          },
        });
      })
      .catch(() => addFailed(title, "Tente de novo.", day, unscheduled));
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.matches("[data-quick-add]")) {
      event.preventDefault();
      const input = form.elements.namedItem("titulo");
      const title = input.value.trim();
      input.value = "";
      input.focus();
      if (title) add(title, form.elements.namedItem("dia")?.value, event.submitter?.name === "sem_dia");
    } else if (form.querySelector("[data-one-line]")) {
      event.preventDefault();
      saveLines();
    } else if (form.matches("form[data-check]")) {
      event.preventDefault();
      submitCheck(form);
    } else if (form.matches("form[data-notes]")) {
      event.preventDefault();
      saveNotes();
    } else if (form.matches("form[data-task]")) {
      event.preventDefault();
      send(form, event.submitter);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || !event.target.matches("[data-one-line], textarea[name=novo]")) return;
    event.preventDefault();
    event.target.form.requestSubmit();
  });

  document.addEventListener("click", (event) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest("a[data-open]");
    if (link && sheet) {
      event.preventDefault();
      const url = new URL(link.href, location.href).pathname;
      openSheet(url, link.closest(".task-row")?.dataset.row, link.dataset.focus);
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

  // ---- the menu of sections and the look of Semana ---------------------------------

  const menu = document.querySelector("[data-menu]");
  if (menu) {
    document.addEventListener("click", (event) => menu.contains(event.target) || (menu.open = false));
    menu.addEventListener("focusout", (event) => event.relatedTarget && !menu.contains(event.relatedTarget) && (menu.open = false));
    menu.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !menu.open) return;
      menu.open = false;
      menu.querySelector("summary").focus();
    });
    addEventListener("pageshow", () => (menu.open = false)); // coming back with the back button
  }

  document.querySelector(".layout-toggle")?.addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const chosen = event.submitter.value;
    const page = form.closest(".week-page");
    for (const button of form.elements) {
      button.setAttribute("aria-pressed", String(button.value === chosen));
      page.classList.toggle(`view-${button.value}`, button.value === chosen);
    }
    const body = new FormData();
    body.set("vista", chosen);
    // Only what the next visit opens with: nothing to say if it fails.
    fetch(form.getAttribute("action"), { method: "POST", body, credentials: "same-origin", redirect: "manual", keepalive: true }).catch(() => {});
  });

  // The strip of days: no address for each jump, so the back button leaves the page.
  document.addEventListener("click", (event) => {
    const link = event.target.closest(".week-strip a");
    if (!link) return;
    event.preventDefault();
    const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
    dayBox(link.dataset.day)?.scrollIntoView({ block: "start", behavior: calm ? "auto" : "smooth" });
  });

  // Reached with a section (#replanejar) and no sheet: the task's own page.
  if (pagePanel && location.hash) {
    const details = document.getElementById(location.hash.slice(1));
    if (details?.matches("details")) details.open = true;
  }
})();
