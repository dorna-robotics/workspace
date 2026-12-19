// The projects page — image cards over the orchestrator registry.
//
// A card opens the project's HMI (the pendant) — the card or its Open
// button; launching and running happen there. The name renames on double-click; the ⋯ button and
// a right-click open the card menu: Make a copy, Rename, Delete. GitHub is the card's own button.
// Logged in (/account/api/status — gui/account) adds New project, Import
// and the Developer button; logged out is the offline mode: run the
// projects that are here.
import { apiFetch, stateVariant, stateLabel, isRunning, isLaunched, isWaiting, fmtUptime, esc,
         connectStatusWS, getToken } from "/orchestrator/api.js";
import { toast } from "/vendor/messages.js";
import { openGithub } from "/orchestrator/github.js";

const $ = (id) => document.getElementById(id);
const grid = $("grid");
const pendantUrl = (n) => `/orchestrator/workspace.html?name=${encodeURIComponent(n)}&pendant=1`;
// Developer mode (gui/devmode) where this Workspace has it; else the project's full page
let hasDev = true;
fetch("/dev/dev.js", { method: "HEAD", cache: "no-store" }).then((r) => { hasDev = r.status !== 404; if (!hasDev) render(); }).catch(() => {});
const devUrl = (n) => hasDev ? `/dev/?project=${encodeURIComponent(n)}#scene` : `/orchestrator/workspace.html?name=${encodeURIComponent(n)}`;
const enc = encodeURIComponent;
window.__toast = (m, k) => toast(m, k);
window.__aiContext = { page: "home" };

let projects = [];          // [{name, label, path_to_file, port, node_url, dir, thumb, chassis, git, st}]
let loggedIn = false;
let editing = null;         // the name being renamed inline — its card is not re-rendered
const cardHtml = new Map();
const CHASSIS = { core_500: "Core 500", core_1000: "Core 1000" };

// ---- the page's own API (gui/home/handlers.py) ----
async function home(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  const tok = getToken();
  if (tok) headers["X-Orch-Token"] = tok;
  if (opts.body && !(opts.body instanceof FormData)) headers["Content-Type"] = "application/json";
  const res = await fetch((path.startsWith("/orchestrator/") ? "" : "/home/api") + path, { ...opts, headers });
  const text = await res.text();
  let j = {};
  try { j = text ? JSON.parse(text) : {}; } catch { j = { error: text }; }
  if (!res.ok) throw new Error(j.error || `${res.status} ${res.statusText}`);
  return j;
}

// ---- account: logged in or the offline mode ----
async function refreshAccount() {
  let next = false;
  try {
    const r = await fetch("/account/api/status", { cache: "no-store" });
    if (r.ok) next = !!(await r.json()).logged_in;
  } catch { /* no account module, or offline: logged out */ }
  if (next === loggedIn && document.body.dataset.account) return;
  loggedIn = next;
  document.body.dataset.account = loggedIn ? "in" : "out";
  // Offline: run existing projects only — no new, import, copy, rename, delete.
  $("btnNew").hidden = !loggedIn;
  $("btnImport").hidden = !loggedIn;
  cardHtml.clear();
  render();
  loadGhSummary();
}
window.addEventListener("account:change", refreshAccount);
setInterval(refreshAccount, 30000);

// ---- data ----
// One listing in flight at a time: the status push that lands before the
// first listing (no cards yet → "the project set changed") joins it.
let projectsLoading = null, listed = false;
function loadProjects() {
  return projectsLoading || (projectsLoading = (async () => {
    try {
      const j = await home("/projects");
      const prev = new Map(projects.map((p) => [p.name, p]));
      projects = (j.projects || []).map((p) => ({ ...p, st: prev.get(p.name)?.st || { state: "unknown" } }));
    } finally { projectsLoading = null; }
  })());
}

async function refreshStatuses() {
  try {
    const j = await apiFetch("/workspaces/status");
    applyStatuses(j.statuses || {});
  } catch (e) {
    projects.forEach((p) => { p.st = { state: "OFFLINE", last_error: String(e) }; });
    render();
  }
}

let reloading = false;
async function applyStatuses(statuses) {
  const have = projects.map((p) => p.name).sort().join("\n");
  const want = Object.keys(statuses).sort().join("\n");
  if (have !== want && !reloading) {
    reloading = true;
    try { await loadProjects(); } catch {} finally { reloading = false; }
  }
  projects.forEach((p) => { p.st = statuses[p.name] || { state: "OFFLINE" }; });
  render();
}

// ---- icons ----
const I = {
  // GitHub's own mark, as in Settings
  git: `<svg width="18" height="18" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>`,
  dev: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>`,
  more: `<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>`,
  copy: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/></svg>`,
  rename: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4z"/></svg>`,
  trash: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 01-2 2H8a2 2 0 01-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 011-1h4a1 1 0 011 1v2"/></svg>`,
  // The bench, for a project with no picture yet: rail, arm, plates.
  bench: `<svg viewBox="0 0 160 100" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="78" width="144" height="10" rx="3"/><rect x="20" y="70" width="120" height="8" rx="2"/><rect x="62" y="60" width="22" height="10" rx="2"/><path d="M73 60V42l22-14 18 10"/><circle cx="73" cy="42" r="4"/><circle cx="95" cy="28" r="4"/><path d="M113 38v8"/><path d="M108 46h10"/><rect x="18" y="52" width="26" height="18" rx="2"/><rect x="118" y="56" width="22" height="14" rx="2"/></svg>`,
};

function thumbHtml(p) {
  const st = p.st || {};
  const state = st.state || "unknown";
  const v = stateVariant(state);
  const pill = `<span class="pill ${v}"><span class="dot ${v}${isWaiting(state) ? " pulse" : ""}"></span>${esc(stateLabel(state))}</span>`;
  const ph = `<div class="pc-ph">${I.bench}${p.chassis ? `<span class="pc-ph-chip">${esc(CHASSIS[p.chassis] || p.chassis)}</span>` : ""}</div>`;
  const img = p.thumb
    ? `<img src="/home/api/projects/${enc(p.name)}/thumb?v=${p.thumb}" alt="" loading="lazy" data-ph="1">` : ph;
  return `<div class="pc-thumb">${img}${pill}</div>`;
}

// One button: Open — the project's HMI, where it is launched, run and parked.
function footHtml(p) {
  if (p.node_url) return "";
  return `<button class="btn btn-primary open-btn">Open</button>`;
}

function cardInner(p) {
  const st = p.st || {};
  const uptime = fmtUptime(st.uptime_s);
  const steps = st.step?.steps || [];
  const last = steps.length ? steps[steps.length - 1] : null;
  const stepLbl = last ? (typeof last === "string" ? last : last.label || "") : "";
  const prog = st.step?.progress;
  const sub = [p.label, p.chassis && !p.label ? CHASSIS[p.chassis] : ""].filter(Boolean).join(" · ");
  return `${thumbHtml(p)}
    <div class="pc-body">
      <div class="pc-text">
        <div class="pc-name" title="${esc(p.title || p.name)}. Double-click to rename">${esc(p.title || p.name)}</div>
        <div class="pc-sub" title="${esc(p.path_to_file)}">${esc(sub || p.dir || p.node_url || "")}</div>
      </div>
      <div class="pc-tools">
        ${ghButton(p)}
        <a class="ic-btn ic-txt" data-act="dev" href="${devUrl(p.name)}" title="Edit in Developer mode" aria-label="Edit in Developer mode"${loggedIn ? "" : " hidden"}>${I.dev}<span>Edit</span></a>
        <button class="ic-btn" data-act="more" title="More" aria-label="More" aria-haspopup="menu"${loggedIn ? "" : " hidden"}>${I.more}</button>
      </div>
    </div>
    <div class="pc-meta">${uptime ? `<span>Up ${esc(uptime)}</span>` : ""}${st.last_error
      ? `<span class="pc-err" title="${esc(st.last_error)}"><span class="msg-mark sm" data-level="bad" aria-hidden="true">!</span>${esc(st.last_error.slice(0, 60))}</span>` : ""}</div>
    ${stepLbl ? `<div class="pc-step" title="${esc(stepLbl)}">${esc(stepLbl)}</div>` : ""}
    ${prog != null && prog >= 0 ? `<div class="pc-progress"><div class="progress-bar"><div class="progress-bar-fill${prog >= 100 ? " done" : ""}" style="width:${Math.min(100, prog)}%"></div></div><span>${Math.min(100, Math.round(prog))}%</span></div>` : ""}
    <div class="pc-foot">${footHtml(p)}</div>`;
}

// ---- render ----
function render() {
  $("projCount").textContent = projects.length ? String(projects.length) : "";
  if (!projects.length) {
    if (!listed) return;                 // not "No projects yet" before the first listing is in
    grid.innerHTML = loggedIn
      ? `<div class="home-empty"><h3>No projects yet</h3>
      <p>Start one for a Core 500 or Core 1000, or bring one in from GitHub, a zip or a folder with Import (top right).</p>
      <button class="btn btn-primary" id="emptyNew">New project</button></div>`
      : `<div class="home-empty"><h3>No projects yet</h3>
      <p>Log in (top right) to create or import a project. Without logging in, this system runs the projects it already has.</p></div>`;
    $("emptyNew")?.addEventListener("click", openNew);
    cardHtml.clear();
    return;
  }
  grid.querySelector(".home-empty")?.remove();
  projects.forEach((p, i) => {
    let el = grid.querySelector(`.proj-card[data-name="${CSS.escape(p.name)}"]`);
    if (!el) {
      el = document.createElement("div");
      el.dataset.name = p.name;
      el.tabIndex = 0;
      wireCard(el);
      cardHtml.delete(p.name);
    }
    if (grid.children[i] !== el) grid.insertBefore(el, grid.children[i] || null);
    if (editing === p.name) return;
    const v = stateVariant(p.st?.state || "");
    el.className = `proj-card${isRunning(p.st?.state) ? " is-running" : v === "bad" ? " is-error" : ""}`;
    const html = cardInner(p);
    if (cardHtml.get(p.name) === html) return;
    el.innerHTML = html;
    cardHtml.set(p.name, html);
    wireCardContent(el, p);
  });
  grid.querySelectorAll(".proj-card").forEach((el) => {
    if (!projects.find((p) => p.name === el.dataset.name)) { cardHtml.delete(el.dataset.name); el.remove(); }
  });
}

const proj = (el) => projects.find((p) => p.name === el.dataset.name);

function wireCard(el) {
  let nameClick = null;
  el.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0) return;
    if (e.target.closest("a, button, input, select, textarea, label, .pc-foot")) return;
    if (String(window.getSelection ? window.getSelection() : "")) return;
    const go = () => { const p = proj(el); if (!p) return;
      if (e.ctrlKey || e.metaKey) window.open(pendantUrl(p.name), "_blank"); else location.href = pendantUrl(p.name); };
    // A click on the name waits a beat: a double-click there renames.
    if (e.target.closest(".pc-name")) { clearTimeout(nameClick); nameClick = setTimeout(go, 280); return; }
    go();
  });
  el.addEventListener("dblclick", (e) => {
    if (!e.target.closest(".pc-name")) return;
    clearTimeout(nameClick);
    e.preventDefault();
    startRename(el);
  });
  el.addEventListener("contextmenu", (e) => {
    if (e.target.closest("input, textarea")) return;
    e.preventDefault();
    openMenu(el, { x: e.clientX, y: e.clientY });
  });
  el.addEventListener("keydown", (e) => {
    if (e.target !== el) return;
    if (e.key === "Enter") { const p = proj(el); if (p) location.href = pendantUrl(p.name); }
    if (e.key === "F2") startRename(el);
  });
}

function wireCardContent(el, p) {
  const img = el.querySelector("img[data-ph]");
  if (img) img.addEventListener("error", () => { p.thumb = 0; cardHtml.delete(p.name); render(); }, { once: true });
  el.querySelector('[data-act="github"]').addEventListener("click", () => openVersion(p.name));
  el.querySelector('[data-act="more"]').addEventListener("click", (e) => {
    const r = e.currentTarget.getBoundingClientRect();
    openMenu(el, { x: r.right, y: r.bottom + 4, alignRight: true });
  });
  el.querySelector(".open-btn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    if (e.ctrlKey || e.metaKey) window.open(pendantUrl(p.name), "_blank"); else location.href = pendantUrl(p.name);
  });
}

// ---- card menu ----
const menu = $("cardMenu");
function closeMenu() { menu.hidden = true; menu.innerHTML = ""; }
function openMenu(el, at) {
  const p = proj(el);
  if (!p) return;
  const launched = isLaunched(p.st?.state);
  const items = loggedIn ? [
    ["copy", I.copy, "Make a copy", () => copyProject(p.name), !!p.node_url],
    ["rename", I.rename, "Rename", () => startRename(el), !!p.node_url],
    "hr",
    ["delete", I.trash, "Delete…", () => openDelete(p.name), false],
  ] : [];
  if (!items.length) return;     // GitHub is the card's own button, not the menu
  menu.innerHTML = "";
  for (const it of items) {
    if (it === "hr") { menu.appendChild(document.createElement("hr")); continue; }
    const [key, icon, label, fn, off] = it;
    const b = document.createElement("button");
    b.setAttribute("role", "menuitem");
    if (key === "delete") b.className = "danger";
    b.innerHTML = `${icon}<span>${esc(label)}</span>`;
    b.disabled = off;
    if ((key === "rename" || key === "delete") && launched) b.title = "Kill the project first";
    b.addEventListener("click", () => { closeMenu(); fn(); });
    menu.appendChild(b);
  }
  menu.hidden = false;
  const w = menu.offsetWidth, h = menu.offsetHeight;
  let x = at.alignRight ? at.x - w : at.x, y = at.y;
  x = Math.max(8, Math.min(x, innerWidth - w - 8));
  y = Math.max(8, Math.min(y, innerHeight - h - 8));
  menu.style.left = `${x}px`; menu.style.top = `${y}px`;
  menu.querySelector("button:not(:disabled)")?.focus();
}
document.addEventListener("click", (e) => { if (!menu.hidden && !menu.contains(e.target) && !e.target.closest('[data-act="more"]')) closeMenu(); }, true);
window.addEventListener("resize", closeMenu);
window.addEventListener("scroll", closeMenu, true);

// ---- rename: a dialog, so only the person's Rename renames (a stray tap never does) ----
let renFrom = "", renWas = "";
function startRename(el) {
  const p = proj(el);
  if (!p || p.node_url || !loggedIn) return;
  if (isLaunched(p.st?.state)) { toast(`Kill ${p.name} before you rename it.`, "warn"); return; }
  renFrom = p.name;
  renWas = p.title || p.name;
  $("renTitle").textContent = `Rename ${renWas}`;
  $("renName").value = renWas;
  showErr("renErr", "");
  showModal("renModal");
  setTimeout(() => { $("renName").focus(); $("renName").select(); }, 50);
}
$("renName").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("renGo").click(); } });
$("renGo").addEventListener("click", () => busy($("renGo"), "Renaming…", async () => {
  const next = $("renName").value.trim();
  if (!next || next === renWas) { hideModal("renModal"); return; }
  showErr("renErr", "");
  try {
    const r = await home(`/projects/${enc(renFrom)}/rename`, { method: "POST", body: JSON.stringify({ name: next }) });
    hideModal("renModal");
    cardHtml.delete(renFrom);
    if (r.folder_kept_why) toast(`Renamed. The folder keeps its name: ${r.folder_kept_why}.`, "info");
    if (r.github_kept_why) toast(`Renamed here. GitHub keeps the old name: ${r.github_kept_why}.`, "warn");
    await loadProjects();
    await refreshStatuses();
  } catch (e) { showErr("renErr", String(e.message || e)); }
}));

// ---- copy ----
async function copyProject(name) {
  try {
    const r = await home(`/projects/${enc(name)}/copy`, { method: "POST", body: "{}" });
    toast(`Copied to ${r.added[0].name}.` + (loggedIn ? " Its first version is being saved to GitHub." : ""), "ok");
    await loadProjects(); await refreshStatuses();
  } catch (e) { toast(String(e.message || e), "bad"); }
}

// ---- modals ----
function showModal(id) { $(id).classList.add("show"); }
function hideModal(id) { $(id).classList.remove("show"); }
document.querySelectorAll(".modal-overlay").forEach((m) => {
  m.addEventListener("click", (e) => {
    if (e.target !== m && !e.target.closest("[data-close]")) return;
    m.classList.remove("show");
  });
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!menu.hidden) { closeMenu(); return; }
  // a question over a dialog (confirm.js) answers Escape first; the GitHub dialog closes itself (github.js)
  if (document.querySelector(".confirm-overlay.show")) return;
  const open = [...document.querySelectorAll(".modal-overlay.show")].filter((m) => m.id !== "ghModalOverlay").pop();
  if (open) open.classList.remove("show");
});
function showErr(id, msg) { const el = $(id); el.textContent = msg || ""; el.hidden = !msg; }
async function busy(btn, label, fn) {
  const was = btn.textContent;
  btn.disabled = true; btn.textContent = label;
  try { return await fn(); } finally { btn.disabled = false; btn.textContent = was; }
}

// Import: the person's project is somewhere (this system, a zip, GitHub); it
// comes onto this page. "On this system": a dropdown of the projects in the
// projects folder not on the page yet (/home/api/found), and Browse… for a
// folder anywhere else, in a window laid out like the Files window.
let importKind = "path";
let imFoundLoaded = false;
let imFound = [];           // the projects folder's projects not on the page
let imOther = null;         // a folder chosen with Browse…: {name, path}
function imSync() {
  $("imGhRow").hidden = !loggedIn;
}
function setImportKind(k) {
  importKind = k;
  document.querySelectorAll("#importKinds > button").forEach((b) => {
    const on = b.dataset.kind === k;
    b.classList.toggle("active", on); b.setAttribute("aria-selected", on ? "true" : "false");
  });
  document.querySelectorAll("#importModal [data-pane]").forEach((el) => { el.hidden = el.dataset.pane !== k; });
  showErr("imErr", "");
  if (k === "path" && !imFoundLoaded) loadFound();
  imSync();
}
$("importKinds").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setImportKind(b.dataset.kind); });
function openImport() {
  imFoundLoaded = false;                      // the folder may have changed since
  setImportKind(importKind);
  showModal("importModal");
  setTimeout(() => { const f = importKind === "git" ? $("imUrl") : importKind === "zip" ? $("imZipBtn") : $("imDdBtn"); if (f) f.focus(); }, 50);
}

// the dropdown: the same one as the version history's
const IM_TICK = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;
function imPick(path) {
  $("imPath").value = path || "";
  const p = imOther && imOther.path === path ? imOther : imFound.find((x) => x.path === path);
  if (p) {
    $("imDdT").textContent = p.name;
    $("imDdM").textContent = p === imOther ? p.path : p.where;
    $("imName").placeholder = p.name;
  } else {
    $("imDdT").textContent = imFound.some((x) => x.ok) ? "Choose a project" : "No new projects in the projects folder";
    $("imDdM").textContent = imFound.some((x) => x.ok) ? "" : "Press Browse… to choose a folder elsewhere";
    $("imName").placeholder = "The folder's name";
  }
  imMenu();
}
function imMenu() {
  const cur = $("imPath").value;
  const rows = (imOther ? [{ ...imOther, ok: true, where: imOther.path, other: true }] : []).concat(imFound);
  $("imDdMenu").innerHTML = rows.length ? rows.map((p) => `<li role="option" class="vh-item${p.path === cur ? " on" : ""}${p.ok ? "" : " dis"}" data-path="${esc(p.path)}"
      aria-selected="${p.path === cur}" aria-disabled="${!p.ok}" tabindex="-1">
      <span class="vh-tick">${p.path === cur ? IM_TICK : ""}</span>
      <span class="vh-txt"><span class="vh-t">${esc(p.name)}</span><span class="vh-m">${esc(p.ok ? p.where : p.why)}</span></span>
      ${p.other ? `<span class="pill info">Browsed</span>` : p.ok ? "" : `<span class="pill warn">Can't import</span>`}</li>`).join("")
    : `<li class="vh-item dis" aria-disabled="true"><span class="vh-txt"><span class="vh-m">No other projects in the projects folder.</span></span></li>`;
}
{
  const dd = $("imDd"), btn = $("imDdBtn"), menu = $("imDdMenu");
  const items = () => [...menu.querySelectorAll(".vh-item:not(.dis)")];
  const outside = (e) => { if (!dd.contains(e.target)) shut(); };
  function shut(focus) {
    menu.hidden = true; btn.setAttribute("aria-expanded", "false"); dd.classList.remove("open");
    document.removeEventListener("pointerdown", outside, true);
    if (focus) btn.focus();
  }
  function open() {
    menu.hidden = false; btn.setAttribute("aria-expanded", "true"); dd.classList.add("open");
    document.addEventListener("pointerdown", outside, true);
    const on = menu.querySelector(".on") || items()[0];
    if (on) { on.scrollIntoView({ block: "nearest" }); on.focus(); }
  }
  btn.addEventListener("click", () => (menu.hidden ? open() : shut()));
  btn.addEventListener("keydown", (e) => { if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(); } });
  menu.addEventListener("click", (e) => {
    const li = e.target.closest(".vh-item");
    if (!li || li.classList.contains("dis")) return;
    shut(true); showErr("imErr", ""); imPick(li.dataset.path);
  });
  menu.addEventListener("keydown", (e) => {
    const it = items(), i = it.indexOf(document.activeElement);
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); shut(true); }
    else if (e.key === "ArrowDown") { e.preventDefault(); it[Math.min(it.length - 1, i + 1)]?.focus(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); it[Math.max(0, i - 1)]?.focus(); }
    else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); document.activeElement?.click(); }
  });
}
async function loadFound() {
  imFoundLoaded = true;
  $("imDdBtn").disabled = true;
  $("imDdT").textContent = "Looking in the projects folder…"; $("imDdM").textContent = "";
  try {
    imFound = (await home("/found")).projects || [];
  } catch (e) {
    imFoundLoaded = false; imFound = [];
    showErr("imErr", `Couldn't look in the projects folder. ${String(e.message || e)}`);
  } finally { $("imDdBtn").disabled = false; }
  const keep = $("imPath").value;
  imPick(imFound.some((x) => x.ok && x.path === keep) || (imOther && imOther.path === keep) ? keep : "");
}

// Browse…: any folder on this system (/home/api/browse), laid out like the Files window
const PICK_FOLDER = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2z"/></svg>`;
let pickHere = null, pickSel = null;
async function pickOpen(path) {
  let r;
  try { r = await home(`/browse?path=${enc(path || "")}`); } catch (e) { toast(String(e.message || e), "bad"); return; }
  pickHere = r; pickSel = r.project ? { name: r.path.split("/").pop(), path: r.path } : null;
  $("pickUp").disabled = !r.parent;
  const crumbs = $("pickCrumbs"), parts = r.path.split("/").filter(Boolean);
  crumbs.innerHTML = "";
  parts.forEach((part, i) => {
    const last = i === parts.length - 1, target = "/" + parts.slice(0, i + 1).join("/");
    const b = document.createElement("button");
    b.type = "button"; b.className = "fb-crumb" + (last ? " is-last" : ""); b.textContent = part;
    if (!last) b.onclick = () => pickOpen(target);
    crumbs.appendChild(b);
    if (!last) crumbs.insertAdjacentHTML("beforeend", '<span class="fb-sep">/</span>');
  });
  const list = $("pickList");
  list.innerHTML = r.dirs.length ? "" : `<div class="fb-empty">No folders here.</div>`;
  for (const d of r.dirs) {
    const row = document.createElement("div");
    row.className = "fb-row im-fb-row"; row.setAttribute("role", "option"); row.dataset.path = d.path;
    row.innerHTML = `<span class="fb-ic is-dir">${PICK_FOLDER}</span><span class="fb-name">${esc(d.name)}</span>`
      + (d.project ? `<span class="pill ok">Project</span>` : `<span class="fb-go" aria-hidden="true">›</span>`);
    row.onclick = () => {
      if (!d.project) { pickOpen(d.path); return; }
      pickSel = { name: d.name, path: d.path }; pickSync();
    };
    row.ondblclick = () => { if (d.project) { pickSel = { name: d.name, path: d.path }; pickUse(); } };
    list.appendChild(row);
  }
  pickSync();
}
function pickSync() {
  document.querySelectorAll("#pickList .fb-row").forEach((x) => x.classList.toggle("is-selected", !!pickSel && x.dataset.path === pickSel.path));
  $("pickUse").disabled = !pickSel;
  $("pickUse").textContent = pickSel ? `Choose ${pickSel.name}` : "Choose this folder";
  $("pickWhere").innerHTML = `<span class="fb-path">${esc(pickSel ? pickSel.path : pickHere?.path || "")}</span>`;
}
function pickUse() {
  if (!pickSel) return;
  imOther = imFound.some((x) => x.path === pickSel.path) ? null : { ...pickSel };
  hideModal("pickModal"); showErr("imErr", "");
  imPick(pickSel.path);
}
$("pickUp").onclick = () => pickHere?.parent && pickOpen(pickHere.parent);
$("pickUse").onclick = pickUse;
$("imBrowseBtn").onclick = () => { showModal("pickModal"); pickOpen(imOther?.path ? imOther.path.replace(/\/[^/]+$/, "") : ""); };

// Zip: one file picker; the whole area also takes a dropped zip
function imSetZip(f) {
  $("imZip")._file = f || null;
  $("imZipName").textContent = f ? f.name : "No file chosen";
  $("imZipBtn").querySelector("span").textContent = f ? "Choose another zip" : "Choose zip file";
}
$("imZipBtn").onclick = () => $("imZip").click();
$("imZip").onchange = () => { imSetZip($("imZip").files[0]); showErr("imErr", ""); };
const imDrop = $("imDrop");
["dragenter", "dragover"].forEach((t) => imDrop.addEventListener(t, (e) => { e.preventDefault(); imDrop.classList.add("over"); }));
["dragleave", "drop"].forEach((t) => imDrop.addEventListener(t, (e) => { e.preventDefault(); if (t === "drop" || !imDrop.contains(e.relatedTarget)) imDrop.classList.remove("over"); }));
imDrop.addEventListener("drop", (e) => {
  const f = [...(e.dataTransfer?.files || [])][0];
  if (!f) return;
  if (!/\.zip$/i.test(f.name)) { showErr("imErr", `${f.name} isn't a zip file. Drop the zipped project folder.`); return; }
  showErr("imErr", ""); imSetZip(f);
});

// A link to a repository in Dorna's organization: the project keeps it, unless
// "Create a new repository for it instead" is ticked (gui/orchestrator/github.py org_repo)
const ORG_URL_RE = /^(?:https:\/\/(?:[^@/]+@)?github\.com\/|ssh:\/\/git@github\.com\/|git@github\.com:)dorna-robotics\/[\w.-]+?(?:\.git)?\/?$/i;
function imOrgLink() { return ORG_URL_RE.test($("imUrl").value.trim()); }
function imSyncOrg() {
  const org = imOrgLink(), fresh = org && $("imNewRepo").checked;
  $("imNewRepoRow").hidden = !org;
  $("imNoteOrg").hidden = !org || fresh;
  $("imNoteNew").hidden = org && !fresh;
}
$("imUrl").addEventListener("input", imSyncOrg);
$("imNewRepo").addEventListener("change", imSyncOrg);

// Also save it to GitHub: only ticked does the project's first version go to GitHub
function imGhWanted() { return loggedIn && $("imGh").checked; }
async function imImport(send) {
  showErr("imErr", "");
  const gh = imGhWanted();
  try {
    const r = await send();
    hideModal("importModal");
    ["imUrl", "imPath", "imName"].forEach((id) => { $(id).value = ""; });
    $("imZip").value = ""; imSetZip(null);
    imOther = null; imFoundLoaded = false;
    const names = (r.added || []).map((a) => a.name).join(", ");
    $("imNewRepo").checked = false; imSyncOrg();
    toast(`Imported ${names}. ` + (r.repo ? `It keeps using ${r.repo} on GitHub.`
      : gh ? "Its first version is being saved to GitHub."
      : loggedIn ? "It is not on GitHub until you press Save to GitHub." : ""), "ok");
    await loadProjects(); await refreshStatuses();
  } catch (e) { showErr("imErr", String(e.message || e)); }
}
$("btnImport").addEventListener("click", openImport);
$("imGo").addEventListener("click", () => busy($("imGo"), "Importing…", async () => {
  const name = $("imName").value.trim();
  const save_to_github = imGhWanted();
  if (importKind === "zip") {
    const f = $("imZip")._file;
    if (!f) { showErr("imErr", "Choose the project's zip file first."); return; }
    const fd = new FormData();
    fd.append("file", f);
    if (name) fd.append("name", name);
    fd.append("save_to_github", save_to_github ? "1" : "0");
    return imImport(() => home("/import/zip", { method: "POST", body: fd }));
  }
  if (importKind === "git") {
    const url = $("imUrl").value.trim();
    if (!url) { showErr("imErr", "Paste the project's GitHub link first."); return; }
    const new_repo = imOrgLink() && $("imNewRepo").checked;
    return imImport(() => home("/import/git", { method: "POST", body: JSON.stringify({ url, name, save_to_github, new_repo }) }));
  }
  const path = $("imPath").value.trim();
  if (!path) { showErr("imErr", "Choose a project from the list, or press Browse… to find its folder."); return; }
  return imImport(() => home("/import/path", { method: "POST", body: JSON.stringify({ path, name, save_to_github }) }));
}));

// New project: Core 500 / Core 1000
let chassis = "core_500";
$("chassisPick").addEventListener("click", (e) => {
  const b = e.target.closest(".chassis-opt");
  if (!b) return;
  chassis = b.dataset.chassis;
  document.querySelectorAll(".chassis-opt").forEach((o) => o.classList.toggle("active", o === b));
  $("newName").placeholder = chassis.replace("_", "");
});
function openNew() { showErr("newErr", ""); $("newGhRow").hidden = !loggedIn; showModal("newModal"); }
$("btnNew").addEventListener("click", openNew);
$("newGo").addEventListener("click", () => busy($("newGo"), "Creating…", async () => {
  showErr("newErr", "");
  try {
    const gh = loggedIn && $("newGh").checked;
    const r = await home("/new", { method: "POST", body: JSON.stringify({ chassis, name: $("newName").value.trim(), save_to_github: gh }) });
    hideModal("newModal");
    $("newName").value = "";
    // a new project starts at its scene
    if (hasDev) { location.href = `/dev/?project=${encodeURIComponent(r.added[0].name)}#scene`; return; }
    toast(`Created ${r.added[0].name}. ` + (gh ? "Its first version is being saved to GitHub." : loggedIn ? "It is not on GitHub until you press Save to GitHub." : ""), "ok");
    await loadProjects(); await refreshStatuses();
  } catch (e) { showErr("newErr", String(e.message || e)); }
}));

// Delete: type the name, like GitHub
let delName = "";
function openDelete(name) {
  const p = projects.find((x) => x.name === name);
  if (!p) return;
  if (isLaunched(p.st?.state)) { toast(`Kill ${name} before you delete it.`, "warn"); return; }
  delName = name;
  $("delTitle").textContent = `Delete ${name}?`;
  $("delText").innerHTML = p.node_url
    ? `This removes the project from this page. Nothing is deleted on its node.`
    : `The project leaves this page and its folder moves to the trash on this system (<span class="mono">~/.workspace/trash</span>).`;
  $("delLabel").innerHTML = `Type <span class="del-name">${esc(name)}</span> to confirm`;
  $("delName").value = "";
  $("delGo").disabled = true;
  showErr("delErr", "");
  showModal("delModal");
  setTimeout(() => $("delName").focus(), 50);
}
$("delName").addEventListener("input", () => { $("delGo").disabled = $("delName").value.trim() !== delName; });
$("delName").addEventListener("keydown", (e) => { if (e.key === "Enter" && !$("delGo").disabled) $("delGo").click(); });
$("delGo").addEventListener("click", () => busy($("delGo"), "Deleting…", async () => {
  try {
    const r = await home(`/projects/${enc(delName)}/delete`, { method: "POST", body: JSON.stringify({ confirm: $("delName").value.trim() }) });
    hideModal("delModal");
    toast(r.trashed_to ? `Deleted ${delName}. The folder is in the trash.` : `Removed ${delName}. The folder stays: ${r.folder_kept_why}.`, "ok");
    await loadProjects(); render();
  } catch (e) { showErr("delErr", String(e.message || e)); }
}));

// ---- GitHub: the project's repository (the one GitHub dialog, orchestrator github.js) ----
// The card's GitHub button: a dot while the project has changes not saved to
// GitHub (/orchestrator/api/github_summary: each project's own git, no network).
let ghSummary = {};
async function loadGhSummary() {
  if (!loggedIn) { ghSummary = {}; return; }
  try { ghSummary = (await home("/orchestrator/api/github_summary")) || {}; } catch { return; }
  render();
}
function ghButton(p) {
  const s = ghSummary[p.name];
  const what = !s?.unsaved ? "" : s.linked ? "changes not saved to GitHub" : "not on GitHub yet";
  return `<button class="ic-btn gh-btn${what ? " gh-unsaved" : ""}" data-act="github" title="GitHub${what ? `, ${what}` : ""}" aria-label="GitHub${what ? ` (${what})` : ""}">${I.git}</button>`;
}
setInterval(loadGhSummary, 30000);
// the dialog says when it closes (github.js): the dots look again
window.addEventListener("github-changed", loadGhSummary);
const openVersion = (name) => openGithub(name, { loggedIn });

// ---- live status ----
let wsLive = false, pollTimer = null;
function schedulePoll() {
  clearTimeout(pollTimer);
  if (wsLive) return;
  const active = projects.some((p) => isLaunched(p.st?.state));
  pollTimer = setTimeout(async () => { await refreshStatuses(); schedulePoll(); }, active ? 2000 : 6000);
}
// The websocket pushes statuses; polling runs whenever no push came lately
// (the socket dropped, or is reconnecting).
let wsSeen = 0;
try {
  connectStatusWS((statuses) => { wsLive = true; wsSeen = Date.now(); clearTimeout(pollTimer); applyStatuses(statuses); });
} catch { /* polling covers it */ }
setInterval(() => {
  if (wsLive && Date.now() - wsSeen > 8000) { wsLive = false; schedulePoll(); }
}, 4000);

(async () => {
  // The account answers from the account server (up to seconds when it is
  // slow or unreachable): the cards don't wait for it — they show in the
  // offline mode and gain the logged-in buttons when it answers.
  refreshAccount();
  try { await loadProjects(); } catch (e) { toast(String(e.message || e), "bad"); }
  listed = true;
  render();
  await refreshStatuses();
  schedulePoll();
  loadGhSummary();
})();
