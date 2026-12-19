// Progressive enhancement only; every action works without JavaScript.
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.matches && el.matches("select[data-autosubmit]")) el.form.submit();
});
document.addEventListener("click", async (e) => {
  const btn = e.target.closest && e.target.closest("[data-copy-target]");
  if (!btn) return;
  const src = document.querySelector(btn.getAttribute("data-copy-target"));
  if (!src) return;
  try {
    await navigator.clipboard.writeText(src.textContent);
    const old = btn.textContent;
    btn.textContent = "Copied";
    document.getElementById("flash-region").textContent = "Copied to clipboard.";
    setTimeout(() => { btn.textContent = old; }, 1500);
  } catch (_) { /* clipboard unavailable: text stays selectable */ }
});
