// Revisar confirms in place: no reload, no jump, and nothing the owner chose is lost.
//
// Each purchase is an <li data-key> with the ids and versions that were shown. A tap takes
// what was shown at that moment and waits its turn: requests go one after the other, as
// each decision changes other rows' suggestions and versions. The answer brings those rows.
(() => {
  const form = document.getElementById("revisar");
  if (!form) return;
  const URL_POST = "/financas/revisar";
  const STORE = "revisar-escolhas"; // app.js drops it on logout and on the login page
  const WAIT_MS = 45000;
  const OPEN = ["suggested", "alone", "pending", "member"];
  const picker = window.financePicker;

  // ---- reading the screen

  const waitingNew = new Map(); // key: how a row that is being saved is now at the server
  const lines = () => [...form.querySelectorAll("li[data-key]")];
  const line = (key) => form.querySelector(`li[data-key="${CSS.escape(key)}"]`);
  const rowsOf = (li) =>
    li.dataset.rows
      .split(" ")
      .filter(Boolean)
      .map((entry) => {
        const [id, version, facts, rule] = entry.split("|");
        return { id, version, facts, rule: rule === "1" };
      });
  const latest = (li) => rowsOf(waitingNew.get(li.dataset.key) || li);
  const boxOf = (li) => li.querySelector(".pick input");
  const selectOf = (li) =>
    li.dataset.in ? li.closest("[data-group]").querySelector(".group-choice select") : li.querySelector("select");
  const isOpen = (li) => OPEN.includes(li.dataset.kind);
  const pickOf = (li) => (isOpen(li) && selectOf(li)?.value) || "";
  const categoryOf = (li) => pickOf(li) || li.dataset.category || "";
  const selected = (li) => !li.inert && isOpen(li) && Boolean(boxOf(li)?.checked && categoryOf(li));
  const affected = (select) => {
    const group = select.closest(".group-choice")?.closest("[data-group]");
    if (group) return [...group.querySelectorAll('li[data-kind="member"]')];
    const li = select.closest("li[data-key]");
    return li ? [li] : [];
  };

  // ---- what survives a reload: ids, their versions and category ids, never text or amounts

  let kept = {};
  try {
    kept = JSON.parse(sessionStorage.getItem(STORE)) || {};
  } catch (_) {
    // No storage: choices last while the page is open.
  }
  const keep = () => {
    try {
      sessionStorage.setItem(STORE, JSON.stringify(kept));
    } catch (_) {
      // Same as above.
    }
  };
  // off: left unchecked. category: picked, for the row as it was with that version and facts.
  const remember = (li) => {
    if (!isOpen(li)) return;
    const pick = pickOf(li);
    const box = boxOf(li);
    for (const { id, version, facts } of rowsOf(li)) {
      // An empty hidden box says nothing, so what was said before stands.
      const off = box && (pick || li.dataset.category) ? !box.checked : Boolean(kept[id]?.off);
      const entry = pick ? { category: pick, version, facts } : {};
      if (off) entry.off = true;
      if (pick || off) kept[id] = entry;
      else delete kept[id];
    }
    keep();
  };
  const setPick = (select, category) => {
    if (![...select.options].some((o) => o.value === category)) return false;
    select.value = category;
    picker?.draw(select);
    return true;
  };
  const restore = () => {
    const picks = new Map();
    for (const li of lines().filter(isOpen)) {
      const rows = rowsOf(li);
      const first = kept[rows[0]?.id];
      // A choice holds only for the row as it was shown, or changed by a rule alone.
      const same = rows.every(({ id, version, facts, rule }) => {
        const entry = kept[id];
        if (!entry?.category || entry.category !== first?.category) return false;
        return entry.version === version || (rule && entry.facts === facts);
      });
      const box = boxOf(li);
      if (box) box.checked = !rows.some(({ id }) => kept[id]?.off);
      if (!same) continue;
      const select = selectOf(li);
      if (!select) continue;
      if (!picks.has(select) && !setPick(select, first.category)) continue;
      picks.set(select, [...(picks.get(select) || []), li]);
      const details = select.closest("details");
      if (details) details.open = true;
    }
    // In a merchant's group the pick stands only for the rows it was made for.
    for (const [select, mine] of picks) {
      for (const li of affected(select)) {
        if (!mine.includes(li) || kept[rowsOf(li)[0].id].category !== select.value) {
          const box = boxOf(li);
          if (box) box.checked = false;
        }
        remember(li);
      }
    }
  };

  // ---- what follows the screen

  const money = (cents) => {
    const units = String(Math.trunc(Math.abs(cents) / 100)).replace(/\B(?=(\d{3})+$)/g, ".");
    const sign = cents < 0 ? "−" : cents > 0 ? "+" : "";
    return `${sign}${units},${String(Math.abs(cents) % 100).padStart(2, "0")}`;
  };
  const label = (select) => select.selectedOptions[0]?.textContent.trim() || "";
  const update = () => {
    const n = lines().filter(selected).length;
    const bar = form.querySelector("[data-confirm]");
    if (bar) {
      const saving = !n && form.querySelector("li.busy");
      bar.disabled = !n;
      bar.textContent = saving ? "Salvando…" : n ? `Confirmar ${n}` : "Confirmar";
    }
    for (const summary of form.querySelectorAll(".other > summary")) {
      const select = summary.parentElement.querySelector("select");
      summary.dataset.label ??= summary.textContent.trim();
      const text = select?.value ? `${summary.dataset.label}: ${label(select)}` : summary.dataset.label;
      if (summary.textContent !== text) summary.textContent = text;
    }
    for (const group of form.querySelectorAll("[data-group]")) {
      const members = [...group.querySelectorAll('li[data-kind="member"]')];
      const choice = group.querySelector(".group-choice");
      choice.hidden = !members.length;
      const button = choice.querySelector("button[name=so]");
      button.disabled = Boolean(choice.querySelector("select").value) && !members.some(selected);
    }
    for (const section of form.querySelectorAll("section")) {
      const small = section.querySelector("[data-left]");
      if (!small) continue;
      small.dataset.first ??= small.textContent.trim();
      const all = [...section.querySelectorAll("li[data-key]")];
      const left = all.filter((li) => isOpen(li) || li.dataset.kind === "flag");
      const category = section.dataset.suggested;
      const choice = section.querySelector(".group-choice:not([hidden]) select");
      if (!left.length) {
        small.textContent = all[0]?.dataset.key.startsWith("c:") ? "tudo conferido" : "tudo confirmado";
      } else if (category) {
        const still = left.filter((li) => li.dataset.category === category);
        if (!still.length) {
          small.textContent = `${left.length} para revisar`;
          continue;
        }
        const total = document.createElement("span");
        total.className = "amount";
        total.textContent = money(still.reduce((sum, li) => sum + Number(li.dataset.cents), 0));
        small.replaceChildren(`${still.length} ${still.length === 1 ? "sugestão" : "sugestões"} · `, total);
      } else if (choice?.value) {
        small.textContent = label(choice);
      } else {
        small.textContent = small.dataset.first;
      }
    }
  };
  const countWaiting = (waiting) => {
    for (const [name, n] of Object.entries(waiting)) {
      const tab = document.querySelector(`[data-waiting="${name}"]`);
      if (tab) tab.textContent = n;
    }
    for (const link of document.querySelectorAll('.sections a[href="/financas/revisar"], .side-sub a[href="/financas/revisar"]')) {
      let badge = link.querySelector(".badge");
      if (!waiting.recentes) {
        badge?.remove();
        continue;
      }
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "badge info";
        (link.querySelector(".ico") || link).append(badge);
      }
      badge.textContent = waiting.recentes;
    }
  };
  const say = (text) => {
    const said = document.querySelector("[data-said]");
    if (said) said.textContent = text;
  };

  // What is on screen stays where it is, whatever grows or shrinks above it.
  const keepPlace = (change) => {
    const marks = [...document.querySelectorAll("li[data-key], li[data-recent-id], .group-head")];
    const anchor = marks.find((e) => e.getClientRects().length && e.getBoundingClientRect().top >= 0);
    const top = anchor?.getBoundingClientRect().top;
    change();
    if (!anchor || top >= innerHeight) return;
    const now = anchor.isConnected ? anchor : anchor.dataset.key && line(anchor.dataset.key);
    if (!now) return;
    const moved = now.getBoundingClientRect().top - top;
    if (moved) scrollBy({ top: moved, behavior: "instant" });
  };

  // ---- notes on a row

  const note = (li, text, retry, signIn = false) => {
    const p = li.querySelector(".row-note");
    if (!p) return;
    p.hidden = !text;
    p.replaceChildren();
    if (!text) return;
    p.append(text);
    if (signIn) {
      // In another tab, so what is chosen here stays.
      const link = document.createElement("a");
      Object.assign(link, { href: "/login", target: "_blank", rel: "noopener", textContent: "Entrar" });
      link.className = "link-btn";
      p.append(" ", link);
    }
    if (retry) {
      const button = document.createElement("button");
      Object.assign(button, { type: "button", className: "link-btn", textContent: "Tentar de novo" });
      button.addEventListener("click", retry);
      p.append(" ", button);
    }
  };
  const working = (li, on) => {
    li.classList.toggle("busy", on);
    li.inert = on;
  };

  // ---- changing rows

  const put = (li, fresh, { pick = "", checked = false } = {}) => {
    li.replaceWith(fresh);
    picker?.enhance(fresh);
    const select = isOpen(fresh) ? fresh.querySelector("select") : null;
    if (pick && select && setPick(select, pick)) {
      const details = select.closest("details");
      if (details) details.open = true;
    }
    const box = boxOf(fresh);
    if (box) box.checked = checked;
    remember(fresh);
    return fresh;
  };
  // Only a rule's suggestion changed. What the owner picked stays, and else it waits unchecked.
  const adopt = (li, fresh) => {
    const pick = pickOf(li);
    if (pick && ["member", "pending"].includes(li.dataset.kind)) {
      li.dataset.rows = fresh.dataset.rows;
      remember(li);
      return li;
    }
    return put(li, fresh, { pick, checked: Boolean(pick && boxOf(li)?.checked) });
  };
  const release = (li) => {
    working(li, false);
    const fresh = waitingNew.get(li.dataset.key);
    waitingNew.delete(li.dataset.key);
    return fresh ? adopt(li, fresh) : li;
  };
  const keepRecent = (fresh) => {
    const old = document.querySelector("[data-recent]");
    if (!old || !fresh || old.querySelector(".busy, .row-note:not([hidden])")) return;
    const was = old.querySelector("details");
    const now = fresh.querySelector("details");
    if (was && now) {
      now.open = was.open;
      for (const box of was.querySelectorAll("input:checked")) {
        const same = [...now.querySelectorAll("input[name=desfazer]")].find((i) => i.value === box.value);
        if (same) same.checked = true;
      }
    }
    old.replaceWith(fresh);
  };

  // ---- one request at a time

  const requests = [];
  let running = false;
  const targets = (op) => op.rows.map((row) => row.find()).filter(Boolean);

  // ---- links: their own forms, above the queue

  const links = document.querySelector("[data-links]");
  const sidesOf = (linkForm) =>
    [...linkForm.querySelectorAll("input[name=vinculo]")].map((i) => i.value.split("|"));
  const linkName = (linkForm) =>
    [linkForm.querySelector("input[name=acao]").value, ...sidesOf(linkForm).map((p) => `${p[1]}>${p[5]}`)].join(" ");
  const linkForm = (name) => [...(links?.querySelectorAll("form") || [])].find((f) => linkName(f) === name);
  // New cards for what the server says now. A category picked in another card stays picked.
  const swapLinks = (html, message) => {
    if (!links) return;
    const picked = new Map();
    for (const each of links.querySelectorAll("form")) {
      const select = each.querySelector("select");
      if (select) picked.set(linkName(each), select.value);
    }
    const busy = requests.filter((o) => o.kind === "link").map((o) => o.name);
    links.innerHTML = html;
    for (const [name, value] of picked) {
      const select = linkForm(name)?.querySelector("select");
      if (select && value && [...select.options].some((o) => o.value === value)) select.value = value;
    }
    for (const name of busy) {
      const li = linkForm(name)?.closest("li");
      if (li) working(li, true);
    }
    if (message) {
      const p = document.createElement("p");
      Object.assign(p, { className: "row-state confirmed", textContent: message });
      p.setAttribute("role", "status");
      links.prepend(p);
    }
  };
  const start = (op) => {
    if (!op.rows.length || targets(op).some((li) => li.inert)) return;
    keepPlace(() => {
      for (const li of targets(op)) {
        note(li, "");
        working(li, true);
      }
      update();
    });
    requests.push(op);
    run();
  };
  const run = async () => {
    if (running) return;
    running = true;
    while (requests.length) {
      const op = requests.shift();
      let answer = null;
      let problem = null;
      try {
        answer = await send(op);
      } catch (error) {
        problem = error;
      }
      try {
        keepPlace(() => (answer ? settle(op, answer) : failed(op, problem)));
      } catch (_) {
        // The next one still has its turn, and this one doesn't claim either way.
        const text = "Pode ter salvado, mas a tela não mudou: recarregue a página.";
        for (const li of targets(op)) note(li, text);
      } finally {
        for (const li of targets(op)) if (!requests.some((o) => targets(o).includes(li))) working(li, false);
        update();
      }
    }
    running = false;
  };

  const body = (op) => {
    const data = new URLSearchParams(op.fields);
    for (const name of ["vista", "depois"]) data.set(name, form.querySelector(`input[name=${name}]`).value);
    for (const li of lines()) data.append("tela", `${li.dataset.key} ${(waitingNew.get(li.dataset.key) || li).dataset.rows}`);
    for (const row of op.kind === "link" ? [] : op.rows) {
      if (op.kind !== "confirm") {
        data.append(op.kind, row.value);
        continue;
      }
      const li = row.find();
      if (!li) continue;
      // A rule may have changed the suggestion after the tap: what was shown is the decision.
      const picked = row.picked || waitingNew.has(row.key);
      const category = picked ? "" : row.category;
      const value = latest(li).map(({ id, version }) => `${id}|${version}|${category}`);
      data.append(`item.${row.key}`, value.join(" "));
      if (picked) data.append(`categoria.${row.key}`, row.category);
      if (row.alone) data.append("so", row.key);
    }
    return data;
  };
  const failure = (text, signIn = false) => Object.assign(new Error(text), { shown: text, signIn });
  const send = async (op) => {
    const stop = new AbortController();
    const timer = setTimeout(() => stop.abort(), WAIT_MS);
    try {
      const response = await fetch(op.url || URL_POST, {
        method: "POST",
        headers: { Accept: "application/json" },
        body: body(op),
        redirect: "manual",
        cache: "no-store",
        signal: stop.signal,
      });
      if (response.status === 401 || response.type === "opaqueredirect") {
        throw failure("Sessão expirada: nada foi salvo.", true);
      }
      if (response.status >= 500) throw failure("O servidor falhou: pode não ter salvado.");
      const answer = await response.json().catch(() => {
        if (stop.signal.aborted) return null;
        throw failure("A resposta não chegou inteira: pode não ter salvado.");
      });
      if (!answer) throw failure("O servidor não respondeu: pode ou não ter salvado.");
      if (!response.ok) throw failure(`Não salvou: ${answer.erro || "o pedido foi recusado"}.`);
      return answer;
    } catch (error) {
      if (error.shown) throw error;
      if (stop.signal.aborted) throw failure("O servidor não respondeu: pode ou não ter salvado.");
      throw failure("Sem conexão: pode não ter salvado.");
    } finally {
      clearTimeout(timer);
    }
  };

  // A retry repeats what was shown: never a category that isn't on the row any more.
  const again = (op, row, li) => {
    if (op.kind === "link") return () => linkForm(op.name) && start(op);
    if (op.kind === "confirm") {
      if (!isOpen(li)) return null;
      if (row.option) {
        const button = [...li.querySelectorAll("button[name=opcao]")].some((b) => b.value === `${row.category} ${row.key}`);
        if (!button) return null;
      } else if (categoryOf(li) !== row.category) {
        return null;
      }
    }
    return () => start({ kind: op.kind, rows: [row] });
  };
  const failed = (op, error) => {
    const text = error?.shown || "Não deu para salvar.";
    for (const row of op.rows) {
      const found = row.find();
      if (!found) continue;
      const li = found.dataset.key ? release(found) : found;
      working(li, false);
      note(li, text, again(op, row, li), error?.signIn);
    }
    say(text);
  };

  const settle = (op, answer) => {
    const template = document.createElement("template");
    template.innerHTML = answer.html;
    const changed = new Map();
    for (const li of template.content.querySelectorAll("[data-changed] > li")) changed.set(li.dataset.key, li);
    const done = new Set(answer.feitos);
    const refused = new Map(Object.entries(answer.recusados));
    const hadFocus = document.activeElement;
    const focusAfter = op.rows.length === 1 && (hadFocus === document.body || hadFocus?.closest("li.busy"));

    for (let li of lines()) {
      const key = li.dataset.key;
      const fresh = changed.get(key);
      const ids = rowsOf(li).map((r) => r.id);
      const named = ids.filter((id) => done.has(id) || refused.has(id));
      if (!named.length) {
        if (!fresh) continue;
        if (li.inert) waitingNew.set(key, fresh);
        else adopt(li, fresh);
        continue;
      }
      const row = op.rows.find((r) => r.key === key);
      const before = waitingNew.get(key) || li;
      waitingNew.delete(key);
      working(li, false);
      const no = named.find((id) => refused.has(id));
      if (!no) {
        for (const id of ids) {
          if (op.kind === "desfazer") kept[id] = { off: true };
          else delete kept[id];
        }
        keep();
        if (!fresh) continue;
        li = put(li, fresh);
        if (focusAfter && row) li.focus({ preventScroll: true });
      } else if (!fresh || fresh.dataset.rows === before.dataset.rows) {
        // It didn't change: the selection stays as it was.
        if (before !== li) li = adopt(li, before);
        note(li, `Não salvou: ${refused.get(no)}.`, row && again(op, row, li));
      } else {
        // It changed: the screen shows it as it is, and nothing of it is left selected.
        const now = put(li, fresh, { pick: pickOf(li) });
        const retry = isOpen(now) && categoryOf(now) && shownRow(now, { alone: true });
        note(now, `Não salvou: ${refused.get(no)}.`, retry ? again({ kind: "confirm" }, retry, now) : null);
      }
    }
    for (const row of op.rows.filter((r) => r.recent)) {
      const item = row.find();
      if (!item) continue;
      working(item, false);
      if (refused.has(row.recent)) {
        note(item, `Não salvou: ${refused.get(row.recent)}.`);
      } else if (done.has(row.recent)) {
        note(item, "Voltou para a fila.");
        const box = boxOf(item);
        box.checked = false;
        box.disabled = true;
      }
    }
    swapLinks(answer.vinculos, answer.mensagem);
    if (op.kind === "link") {
      for (const reason of new Set(refused.values())) {
        const li = linkForm(op.name)?.closest("li");
        if (li) note(li, `Não salvou: ${reason}.`);
        else say(`Não salvou: ${reason}.`);
      }
    }
    countWaiting(answer.contagens);
    if (op.kind !== "desfazer") keepRecent(template.content.querySelector("[data-recent]"));
    const total = op.rows.filter((row) => {
      const ids = row.ids;
      return ids.length && ids.every((id) => done.has(id));
    }).length;
    const verb = { confirm: "confirmado", desfazer: "de volta para a fila", conferir: "conferido" }[op.kind];
    if (op.kind === "link") {
      if (!refused.size) say(answer.mensagem);
      return;
    }
    say(`${total} ${verb}${op.kind === "confirm" && total !== 1 ? "s" : ""}${refused.size ? ", com recusas" : ""}`);
  };

  // ---- buttons

  const shownRow = (li, extra = {}) => ({
    key: li.dataset.key,
    ids: rowsOf(li).map((r) => r.id),
    category: categoryOf(li),
    picked: Boolean(pickOf(li)),
    find: () => line(li.dataset.key),
    ...extra,
  });
  const askCategory = (select) => {
    const details = select?.closest("details");
    if (details) details.open = true;
    if (picker) picker.open(select);
    else select?.focus();
  };
  const press = (button) => {
    const li = button.closest("li[data-key]");
    if (button.hasAttribute("data-confirm")) {
      start({ kind: "confirm", rows: lines().filter(selected).map((each) => shownRow(each)) });
    } else if (button.name === "opcao" && li) {
      const category = button.value.slice(0, button.value.indexOf(" "));
      start({ kind: "confirm", rows: [shownRow(li, { category, picked: true, alone: true, option: true })] });
    } else if (button.name === "so") {
      const select = button.closest(".choose").querySelector("select");
      if (!select.value) return askCategory(select);
      const rows = li
        ? [shownRow(li, { alone: true })]
        : affected(select).filter(selected).map((each) => shownRow(each));
      start({ kind: "confirm", rows });
    } else if ((button.name === "desfazer" || button.name === "conferir") && li) {
      start({ kind: button.name, rows: [shownRow(li, { value: button.value })] });
    }
  };
  const pressLink = (sent, submitter) => {
    const name = linkName(sent);
    const [first] = sidesOf(sent);
    const row = { key: `v:${first[1]}`, ids: [], find: () => linkForm(name)?.closest("li") };
    start({ kind: "link", rows: [row], name, url: sent.getAttribute("action"), fields: [...new FormData(sent, submitter)] });
  };
  document.addEventListener("submit", (event) => {
    if (links?.contains(event.target)) {
      event.preventDefault();
      if (event.submitter && !event.submitter.closest("[inert]")) pressLink(event.target, event.submitter);
    } else if (event.target === form) {
      event.preventDefault();
      if (event.submitter && !event.submitter.closest("[inert]")) press(event.submitter);
    } else if (event.target.id === "recentes") {
      event.preventDefault();
      const boxes = [...event.target.querySelectorAll("input[name=desfazer]:checked")].filter((b) => !b.disabled && !b.closest("[inert]"));
      const rows = boxes.map((box) => {
        const id = box.closest("[data-recent-id]").dataset.recentId;
        const find = () => document.querySelector(`[data-recent-id="${CSS.escape(id)}"]`);
        return { key: `r:${id}`, recent: id, ids: [id], value: box.value, find };
      });
      start({ kind: "desfazer", rows });
    }
  });
  form.addEventListener("change", (event) => {
    const { target } = event;
    let touched = [];
    if (target.matches("select")) {
      touched = affected(target).filter((li) => !li.inert);
      const li = target.closest("li[data-key]");
      const box = li && boxOf(li);
      // A pick selects its row. Taking the pick away doesn't approve the suggestion instead.
      if (box) box.checked = target.value ? true : li.dataset.kind !== "suggested";
    } else if (target.matches(".pick input")) {
      const li = target.closest("li[data-key]");
      if (li) touched = [li];
    }
    keepPlace(() => {
      for (const li of touched) {
        remember(li);
        note(li, "");
      }
      update();
    });
  });

  document.documentElement.style.overflowAnchor = "none"; // keepPlace does it, in every browser
  restore();
  update();
  addEventListener("pageshow", update);
  // Restoring may have opened rows above the one a detail's back link names.
  if (location.hash && performance.getEntriesByType("navigation")[0]?.type === "navigate") {
    let id = location.hash.slice(1);
    try {
      id = decodeURIComponent(id);
    } catch (_) {
      // Used as it is.
    }
    document.getElementById(id)?.scrollIntoView({ block: "start" });
  }
})();
