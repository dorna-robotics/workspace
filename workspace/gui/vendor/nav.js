// The top bar's left side, the same on every page: Dorna's mark (home) and
// where you are — Projects / bna / Developer mode. The right side is
// theme.js (reload, fullscreen), account.js (Settings) and ai_chat.js.
//
// A page says which it is: <nav class="crumbs" data-page="…"></nav>
//   home | project | operator | developer | builder
// The project's name comes from the page's address (?name= / ?project=).
// On the project page and in Developer mode it opens the list of projects,
// each with its state, to jump to another one on the same page; the operator
// screen only names its project, so a run is not left by a stray tap.
(() => {
  const params = new URLSearchParams(location.search);
  const project = (params.get("name") || params.get("project") || "").trim();
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const CHEV = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>`;
  const SEP = `<span class="crumb-sep" aria-hidden="true">/</span>`;
  const up = `<a class="crumb crumb-up" href="/">Projects</a><span class="crumb-sep crumb-up" aria-hidden="true">/</span>`;
  const here = (t, cls = "") => `<h1 class="crumb here ${cls}">${esc(t)}</h1>`;
  const pick = `<button type="button" class="crumb here crumb-pick" aria-haspopup="menu" aria-expanded="false" title="Switch to another project"><span>${esc(project)}</span>${CHEV}</button>`;
  const operatorUrl = (n) => `/orchestrator/workspace.html?name=${encodeURIComponent(n)}&pendant=1`;
  const PAGES = {
    home: { html: here("Workspace") },
    operator: { html: up + here(project) },
    project: { html: up + pick, url: (n) => `/orchestrator/workspace.html?name=${encodeURIComponent(n)}` },
    developer: { html: up + pick + `<span class="crumb-sep crumb-tail" aria-hidden="true">/</span>` + here("Developer mode", "crumb-tail"),
      url: (n) => `/dev/?project=${encodeURIComponent(n)}${location.hash}` },
    builder: { html: up + here("Scene builder") },
  };

  let menu = null, button = null;
  function close() {
    if (!menu) return;
    menu.remove(); menu = null;
    button.setAttribute("aria-expanded", "false");
  }
  async function open(btn, url) {
    button = btn;
    menu = document.createElement("div");
    menu.className = "crumb-menu"; menu.setAttribute("role", "menu"); menu.setAttribute("aria-label", "Projects");
    const r = btn.getBoundingClientRect();
    menu.style.left = `${Math.round(Math.max(8, Math.min(r.left, innerWidth - 288)))}px`;
    menu.style.top = `${Math.round(r.bottom + 4)}px`;
    menu.innerHTML = `<div class="crumb-note">Loading…</div>`;
    document.body.appendChild(menu);
    btn.setAttribute("aria-expanded", "true");
    const mine = menu;
    let html;
    try {
      const [{ stateVariant, stateLabel }, res] = await Promise.all([import("/orchestrator/api.js"),
        fetch("/orchestrator/api/workspaces/status", { cache: "no-store" })]);
      const { statuses } = await res.json();
      html = Object.keys(statuses).sort((a, b) => a.localeCompare(b)).map((n) => {
        const st = statuses[n].state;
        return `<a role="menuitem" class="crumb-item${n === project ? " on" : ""}" href="${esc(url(n))}"${n === project ? ' aria-current="page"' : ""}>
          <span class="crumb-name">${esc(n)}</span><span class="pill ${stateVariant(st)}">${esc(stateLabel(st))}</span></a>`;
      }).join("");
    } catch (_) {
      html = `<div class="crumb-note">The projects didn't load. Open the list again.</div>`;
    }
    if (menu !== mine) return;                       // closed meanwhile
    menu.innerHTML = html + `<a role="menuitem" class="crumb-item crumb-op" href="${esc(operatorUrl(project))}">Operator screen of ${esc(project)}</a>`;
    menu.querySelector(".crumb-item.on")?.focus({ preventScroll: true });
  }

  document.querySelectorAll(".crumbs").forEach((nav) => {
    const page = PAGES[nav.dataset.page];
    nav.setAttribute("aria-label", "Where you are");
    nav.innerHTML = `<a class="crumb-home" href="/" title="All projects" aria-label="All projects"><span class="ws-brand-mark"></span></a>${page.html}`;
    const btn = nav.querySelector(".crumb-pick");
    if (btn) btn.addEventListener("click", (e) => { e.stopPropagation(); if (menu) close(); else open(btn, page.url); });
  });
  document.addEventListener("click", (e) => { if (menu && !menu.contains(e.target)) close(); });
  window.addEventListener("resize", close);
  window.addEventListener("blur", close);            // a click into a page's frame (the 3D view)
  document.addEventListener("keydown", (e) => {
    if (!menu) return;
    if (e.key === "Escape") { close(); button.focus(); return; }
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    const it = [...menu.querySelectorAll(".crumb-item")], i = it.indexOf(document.activeElement);
    it[(i + (e.key === "ArrowDown" ? 1 : it.length - 1)) % it.length]?.focus();
  });
})();
