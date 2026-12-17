// Shared tooltip for chart marks ([data-tip]) with a crosshair on line charts.
(() => {
  let tip;
  const hide = () => {
    if (tip) tip.hidden = true;
    document.querySelectorAll("svg.line").forEach((svg) => {
      svg.querySelector(".crosshair")?.setAttribute("visibility", "hidden");
      svg.querySelector(".hover-dot")?.setAttribute("visibility", "hidden");
    });
  };
  const show = (el, x, y) => {
    tip = tip || document.getElementById("tip");
    if (!tip) return;
    tip.textContent = el.dataset.tip;
    tip.hidden = false;
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
    const svg = el.closest("svg.line");
    if (svg) {
      const ch = svg.querySelector(".crosshair");
      ch.setAttribute("x1", el.dataset.cx);
      ch.setAttribute("x2", el.dataset.cx);
      ch.setAttribute("visibility", "visible");
      const dot = svg.querySelector(".hover-dot");
      if (el.dataset.cy) {
        dot.setAttribute("cx", el.dataset.cx);
        dot.setAttribute("cy", el.dataset.cy);
        dot.setAttribute("visibility", "visible");
      } else {
        dot.setAttribute("visibility", "hidden");
      }
    }
  };
  document.addEventListener("pointerover", (e) => {
    const el = e.target.closest?.("[data-tip]");
    if (!el) return hide();
    const r = el.getBoundingClientRect();
    const svg = el.closest("svg");
    const top = svg && svg.classList.contains("line") ? svg.getBoundingClientRect().top : r.top;
    show(el, r.left + r.width / 2, top);
  });
  document.addEventListener("pointerleave", hide, true);
  document.addEventListener("scroll", hide, { passive: true });
})();

// The login page means no session: drop the pages kept for offline use. The worker does
// it too, but it doesn't see every way that page is shown.
if (document.querySelector("[data-clear-pages]") && "caches" in window) {
  caches
    .keys()
    .then((keys) => keys.filter((k) => k.startsWith("assistente-paginas-")).map((k) => caches.delete(k)))
    .catch(() => {});
}

// Register the service worker on every page (installable PWA, offline shell).
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js").catch(() => {}));
}
