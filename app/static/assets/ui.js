/* What both pages use. */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

const icon = (path) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${path}</svg>`;
const MORE = icon('<path d="M5 12h.01M12 12h.01M19 12h.01" stroke-width="3.2"/>');
const BACK = icon('<path d="M19 12H5M11 6l-6 6 6 6"/>');

/* A picture that cannot be loaded is taken away, and what lies under it shows. */
function pictures(root) {
  root.querySelectorAll("img").forEach(img => {
    const gone = () => { const box = img.closest("[data-gone]"); if (box) { box.parentElement.classList.add("plain"); box.remove(); } else img.remove(); };
    if (img.complete && !img.naturalWidth) gone(); else img.addEventListener("error", gone);
  });
}

/* One "more" menu open at a time; a click elsewhere or Escape closes it. */
const closeMenus = (but) => document.querySelectorAll(".menu[open]").forEach(m => { if (m !== but) m.open = false; });
document.addEventListener("click", e => closeMenus(e.target.closest(".menu > div > button") ? null : e.target.closest(".menu")));
document.addEventListener("keydown", e => {
  if (e.key !== "Escape") return;
  const open = document.querySelector(".menu[open]");
  if (open) { open.open = false; open.querySelector("summary").focus(); }
});
