// Keyboard shortcuts: an element with data-key="j" (or a two-key sequence like "g b") is clicked, or focused if a field.
let pending = "";
document.addEventListener("keydown", (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey || e.target.closest("input, textarea, select, [contenteditable]")) return;
  const seq = pending ? `${pending} ${e.key}` : e.key;
  pending = "";
  const hit = document.querySelector(`[data-key="${CSS.escape(seq)}"]`);
  if (hit) {
    e.preventDefault();
    if (hit.matches("input, textarea")) hit.focus();
    else hit.click();
  } else if (e.key === "g") {
    pending = "g";
  }
});

// A link to a folded form (#edit-page) opens it, from a click or a loaded URL.
function reveal(hash) {
  const target = hash.length > 1 && document.getElementById(decodeURIComponent(hash.slice(1)));
  if (!target || target.tagName !== "DETAILS") return;
  target.open = true;
  target.scrollIntoView({block: "center"});
  target.querySelector("input:not([type=hidden]), select, textarea")?.focus({preventScroll: true});
}
addEventListener("DOMContentLoaded", () => reveal(location.hash));

document.addEventListener("click", (e) => {
  const link = e.target.closest('a[href^="#"]');
  if (link) reveal(link.getAttribute("href"));
  const copy = e.target.closest("[data-copy]");
  if (copy) {
    navigator.clipboard.writeText(copy.dataset.copy);
    copy.textContent = `Copied ${copy.dataset.copy}`;
  }
  if (!e.target.closest("[data-theme]")) return;
  const root = document.documentElement;
  const dark = root.classList.contains("dark") ||
    (!root.classList.contains("light") && matchMedia("(prefers-color-scheme: dark)").matches);
  root.className = dark ? "light" : "dark";
  localStorage.setItem("cairn-theme", root.className);
});
