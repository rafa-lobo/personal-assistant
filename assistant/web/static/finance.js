// A searchable category picker on top of <select data-picker>, which still works without it.
(() => {
  const dialog = document.getElementById("picker");
  if (!dialog?.showModal) return;
  const search = dialog.querySelector("#picker-search");
  const choices = [...dialog.querySelectorAll("[data-value]")];
  const fold = (text) => text.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase();
  let current = null; // {select, button}

  const draw = ({ select, button }) => {
    const choice = select.value && choices.find((c) => c.dataset.value === select.value);
    button.replaceChildren();
    if (choice) button.append(...[...choice.childNodes].map((n) => n.cloneNode(true)));
    else button.textContent = select.selectedOptions[0]?.textContent || "Categoria…";
    button.setAttribute("aria-label", `${select.getAttribute("aria-label")}: ${button.textContent.trim()}`);
  };
  const filter = () => {
    const wanted = fold(search.value.trim());
    for (const choice of choices) {
      const empty = "empty" in choice.dataset;
      choice.hidden = empty
        ? Boolean(wanted) || current.select.required
        : !fold(choice.dataset.search).includes(wanted);
    }
    for (const group of dialog.querySelectorAll("section")) {
      group.hidden = !group.querySelector("button:not([hidden])");
    }
  };
  const open = (field) => {
    current = field;
    search.value = "";
    filter();
    dialog.showModal();
  };

  for (const select of document.querySelectorAll("select[data-picker]")) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "pick-category";
    button.setAttribute("aria-haspopup", "dialog");
    const field = { select, button };
    button.addEventListener("click", () => open(field));
    // A hidden select can't show the browser's "required" message: open the picker instead.
    select.addEventListener("invalid", (event) => {
      event.preventDefault();
      if (!dialog.open) open(field);
    });
    select.classList.add("sr-only");
    select.tabIndex = -1;
    select.after(button);
    draw(field);
  }
  search.addEventListener("input", filter);
  search.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    const shown = choices.filter((c) => !c.hidden);
    if (shown.length === 1) shown[0].click();
  });
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog || event.target.closest("[data-close]")) return dialog.close();
    const choice = event.target.closest("[data-value]");
    if (!choice || !current) return;
    current.select.value = choice.dataset.value;
    current.select.dispatchEvent(new Event("change", { bubbles: true }));
    draw(current);
    dialog.close();
    current.button.focus();
  });
})();

// Revisar: the approve button says how many are checked, and a decision keeps the scroll.
(() => {
  const button = document.querySelector("[data-approve]");
  if (button) {
    const count = () => {
      const n = document.querySelectorAll('input[name="item"][form="aprovar"]:checked').length;
      button.disabled = !n;
      button.textContent = n === 1 ? "Aprovar a marcada" : `Aprovar as ${n} marcadas`;
    };
    document.addEventListener("change", (e) => e.target.form?.id === "aprovar" && count());
    window.addEventListener("pageshow", count);
  }
  const KEY = "revisar-scroll";
  try {
    const saved = sessionStorage.getItem(KEY);
    sessionStorage.removeItem(KEY);
    if (saved && !document.querySelector('.flash[role="alert"]')) scrollTo(0, Number(saved));
    for (const form of document.querySelectorAll("form[data-keep-place]")) {
      form.addEventListener("submit", () => sessionStorage.setItem(KEY, String(scrollY)));
    }
  } catch (_) {
    // No storage: the page just opens at the top.
  }
})();
