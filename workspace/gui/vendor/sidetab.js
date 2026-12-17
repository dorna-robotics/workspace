// A side menu that folds away: a small pull-tab on the edge between the
// side menu (.sidebar) and the 3D view (.viewer-area), in the middle of
// that edge. Press it to fold the side menu away and again to bring it
// back. Remembered per page. Pages opt in with data-sidetab on <html>.
(function () {
  if (!document.documentElement.hasAttribute("data-sidetab")) return;
  // one setting for every side menu: folded in Scene, folded in Workflow too
  var KEY = "side_collapsed";
  var css = document.createElement("style");
  css.textContent =
    "html.side-collapsed .sidebar{display:none!important}" +
    ".side-tab{position:absolute;left:0;top:50%;transform:translateY(-50%);z-index:20;width:22px;height:64px;padding:0;" +
    "display:flex;align-items:center;justify-content:center;border:1px solid var(--border2);border-left:none;" +
    "border-radius:0 var(--radius-sm,8px) var(--radius-sm,8px) 0;background:var(--surface);color:var(--text);cursor:pointer;" +
    "box-shadow:0 2px 6px rgba(0,0,0,.1)}" +
    ".side-tab:hover{background:var(--surface2)}" +
    ".side-tab svg{transition:transform .15s}" +
    "html.side-collapsed .side-tab svg{transform:rotate(180deg)}" +
    "@media (pointer:coarse){.side-tab{width:28px;height:72px}}";
  document.head.appendChild(css);
  function set(on, quiet) {
    document.documentElement.classList.toggle("side-collapsed", on);
    var b = document.querySelector(".side-tab");
    if (b) {
      b.title = on ? "Show the side menu" : "Hide the side menu";
      b.setAttribute("aria-label", b.title);
      b.setAttribute("aria-expanded", on ? "false" : "true");
    }
    if (!quiet) try { localStorage.setItem(KEY, on ? "1" : ""); } catch (e) {}
    // the 3D view takes the room: let it resize
    setTimeout(function () { window.dispatchEvent(new Event("resize")); }, 0);
  }
  // for a host page that draws its own tab over this one (Developer mode)
  window.__sideTab = {
    toggle: function () { set(!document.documentElement.classList.contains("side-collapsed")); },
    collapsed: function () { return document.documentElement.classList.contains("side-collapsed"); }
  };
  function mount() {
    var area = document.querySelector(".viewer-area");
    if (!area || area.querySelector(".side-tab")) return;
    var b = document.createElement("button");
    b.type = "button";
    b.className = "side-tab";
    b.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 18 9 12 15 6"/></svg>';
    b.addEventListener("click", function () { set(!document.documentElement.classList.contains("side-collapsed")); });
    area.appendChild(b);
    var on = false;
    try { on = localStorage.getItem(KEY) === "1"; } catch (e) {}
    set(on);
  }
  // the other side menu (another frame of the same page) folded or opened
  window.addEventListener("storage", function (e) {
    if (e.key === KEY && document.querySelector(".side-tab")) set(e.newValue === "1", true);
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount);
  else mount();
})();
