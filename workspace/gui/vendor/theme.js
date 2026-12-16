// Theme + Fullscreen — shared across all pages
// Include via: <script src="/vendor/theme.js"></script>
//
// Selectors are class-based (`.js-theme-toggle`, `.js-fullscreen-toggle`)
// so a page can have multiple synchronised toggles — e.g. the main
// top-bar plus a duplicate inside the pendant overlay nav. Every match
// gets its title/icon updated when state changes.

const KEY = "orch_theme";

const SUN = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><line x1="12" y1="2" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="22"/><line x1="2" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="22" y2="12"/><line x1="4.22" y1="4.22" x2="6.34" y2="6.34"/><line x1="17.66" y1="17.66" x2="19.78" y2="19.78"/><line x1="4.22" y1="19.78" x2="6.34" y2="17.66"/><line x1="17.66" y1="6.34" x2="19.78" y2="4.22"/></svg>';
const MOON = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';

function setTheme(theme) {
  localStorage.setItem(KEY, theme);

  // SUPPRESS TRANSITIONS FOR THE SWITCH ITSELF. Surfaces animate their
  // colours on purpose — a schedule pill cross-fades pending -> running
  // -> done, cards ease their hover. A theme change rewrites every
  // token at once, so without this EVERY one of those elements animates
  // from its old-theme colour to its new-theme colour simultaneously:
  // a half-second of pills flickering through wrong colours that reads
  // as a glitch. The switch should be instant; only state changes
  // animate.
  //
  // Class on first, attribute second, then one forced style recalc so
  // the new colours are committed while transitions are still off.
  // Cleared on the next frame, which restores normal animation before
  // anything the operator does can need it.
  var root = document.documentElement;
  root.classList.add("theme-switching");
  root.setAttribute("data-theme", theme);
  void root.offsetWidth;                    // force the recalc, do not remove
  requestAnimationFrame(function () {
    requestAnimationFrame(function () { root.classList.remove("theme-switching"); });
  });

  // Notify embedded 3D viewer iframe (orchestrator workspace page)
  var viewer = document.getElementById("ws3dFrame");
  if (viewer && viewer.contentWindow) {
    viewer.contentWindow.postMessage({ type: "theme", value: theme }, "*");
  }

  // Notify other listeners
  window.dispatchEvent(new StorageEvent("storage", { key: KEY, newValue: theme }));

  var btns = document.querySelectorAll(".js-theme-toggle");
  btns.forEach(function(btn) {
    btn.title     = theme === "dark" ? "Switch to light mode" : "Switch to dark mode";
    btn.innerHTML = theme === "dark" ? SUN : MOON;
  });
}

// Apply on load. Default is light — Android Chrome occasionally
// clears site data under memory pressure, and we'd rather fall
// back to the friendlier (and more conservative) light theme than
// surprise the operator with a dark page after their localStorage
// got dropped.
setTheme(localStorage.getItem(KEY) || "light");

// ── Fullscreen ──────────────────────────────────────────────────────────

var FS_EXPAND = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';
var FS_SHRINK = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';

function updateFsButtons() {
  var btns = document.querySelectorAll(".js-fullscreen-toggle");
  var isFs = !!document.fullscreenElement;
  btns.forEach(function(btn) {
    btn.title     = isFs ? "Exit fullscreen" : "Fullscreen";
    btn.innerHTML = isFs ? FS_SHRINK : FS_EXPAND;
  });
}

document.addEventListener("fullscreenchange", updateFsButtons);

// ── Wire up buttons ─────────────────────────────────────────────────────

document.addEventListener("DOMContentLoaded", function() {
  document.querySelectorAll(".js-theme-toggle").forEach(function(btn) {
    btn.addEventListener("click", function() {
      var current = document.documentElement.getAttribute("data-theme") || "light";
      setTheme(current === "dark" ? "light" : "dark");
    });
  });

  // Reload the page: left of fullscreen in every top bar (reload, fullscreen,
  // theme, then the AI chat)
  document.querySelectorAll(".js-fullscreen-toggle").forEach(function(btn) {
    var prev = btn.previousElementSibling;
    if (prev && prev.classList.contains("js-reload")) return;
    var r = document.createElement("button");
    r.type = "button";
    r.className = btn.className.replace("js-fullscreen-toggle", "js-reload");
    r.removeAttribute("id");
    r.title = "Reload the page";
    r.setAttribute("aria-label", "Reload the page");
    r.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>';
    r.addEventListener("click", function() { location.reload(); });
    btn.parentNode.insertBefore(r, btn);
  });

  document.querySelectorAll(".js-fullscreen-toggle").forEach(function(btn) {
    btn.addEventListener("click", function() {
      if (document.fullscreenElement) document.exitFullscreen();
      else document.documentElement.requestFullscreen();
    });
  });
  updateFsButtons();
});
