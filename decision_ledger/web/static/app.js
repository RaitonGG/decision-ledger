// Progressive enhancement only; every action works without JavaScript.
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.matches && el.matches("select[data-autosubmit]")) el.form.submit();
});
document.addEventListener("click", async (e) => {
  const btn = e.target.closest && e.target.closest("[data-copy-target], [data-copy-prev]");
  if (!btn) return;
  // data-copy-prev copies the command shown just before the button; data-copy-target names an element.
  const src = btn.hasAttribute("data-copy-prev") ? btn.previousElementSibling
    : document.querySelector(btn.getAttribute("data-copy-target"));
  if (!src) return;
  try {
    await navigator.clipboard.writeText(src.textContent);
    const old = btn.textContent;
    btn.textContent = "Copied";
    document.getElementById("flash-region").textContent = "Copied to clipboard.";
    setTimeout(() => { btn.textContent = old; }, 1500);
  } catch (_) { /* clipboard unavailable: text stays selectable */ }
});

// Bulk review: "Select all", a live count, and a confirmation for "Reject all shown".
function updateBulkCount(formId) {
  const boxes = document.querySelectorAll(`input[name="ids"][form="${formId}"]`);
  const n = [...boxes].filter((b) => b.checked).length;
  const out = document.querySelector("[data-selected-count]");
  if (out) out.textContent = n ? `${n} selected` : "";
  const all = document.querySelector(`[data-select-all="${formId}"]`);
  if (all) { all.checked = n > 0 && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; }
}
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.matches && el.matches("[data-select-all]")) {
    const id = el.getAttribute("data-select-all");
    document.querySelectorAll(`input[name="ids"][form="${id}"]`).forEach((b) => { b.checked = el.checked; });
    updateBulkCount(id);
  } else if (el.matches && el.matches('input[name="ids"][form]')) {
    updateBulkCount(el.getAttribute("form"));
  }
});
document.addEventListener("click", (e) => {
  const btn = e.target.closest && e.target.closest("[data-confirm]");
  if (btn && !window.confirm(btn.getAttribute("data-confirm"))) e.preventDefault();
});
