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
