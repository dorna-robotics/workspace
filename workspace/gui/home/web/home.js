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
import { versionHistory } from "/orchestrator/versions.js";

const $ = (id) => document.getElementById(id);
const grid = $("grid");
const pendantUrl = (n) => `/orchestrator/workspace.html?name=${encodeURIComponent(n)}&pendant=1`;
// Developer mode (gui/devmode) where this Workspace has it; else the project's full page
let hasDev = true;
fetch("/dev/", { method: "HEAD", cache: "no-store" }).then((r) => { hasDev = r.status !== 404; if (!hasDev) render(); }).catch(() => {});
const devUrl = (n) => hasDev ? `/dev/?project=${encodeURIComponent(n)}` : `/orchestrator/workspace.html?name=${encodeURIComponent(n)}`;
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
  git: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="8" r="2.5"/><line x1="6" y1="8.5" x2="6" y2="15.5"/><path d="M18 10.5c0 4-6 3-11 5.5"/></svg>`,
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
        <div class="pc-name" title="${esc(p.name)} — double-click to rename">${esc(p.name)}</div>
        <div class="pc-sub" title="${esc(p.path_to_file)}">${esc(sub || p.dir || p.node_url || "")}</div>
      </div>
      <div class="pc-tools">
        ${ghButton(p)}
        <a class="ic-btn" data-act="dev" href="${devUrl(p.name)}" title="Developer" aria-label="Developer"${loggedIn ? "" : " hidden"}>${I.dev}</a>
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

// ---- rename (inline) ----
function startRename(el) {
  const p = proj(el);
  if (!p || p.node_url || !loggedIn) return;
  if (isLaunched(p.st?.state)) { toast(`Kill ${p.name} before you rename it.`, "warn"); return; }
  const nameEl = el.querySelector(".pc-name");
  if (!nameEl || editing) return;
  editing = p.name;
  const input = document.createElement("input");
  input.className = "input pc-rename";
  input.value = p.name;
  input.setAttribute("aria-label", "Project name");
  nameEl.replaceWith(input);
  input.focus(); input.select();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const next = input.value.trim();
    if (save && next && next !== p.name) {
      try {
        const r = await home(`/projects/${enc(p.name)}/rename`, { method: "POST", body: JSON.stringify({ name: next }) });
        el.dataset.name = r.name;
        cardHtml.delete(p.name);
        if (r.folder_kept_why) toast(`Renamed — the folder keeps its name: ${r.folder_kept_why}.`, "info");
        if (r.github_kept_why) toast(`Renamed here. GitHub keeps the old name: ${r.github_kept_why}.`, "warn");
        editing = null;
        await loadProjects();
        await refreshStatuses();
        return;
      } catch (e) { toast(String(e.message || e), "bad"); }
    }
    editing = null;
    cardHtml.delete(p.name);
    render();
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
  input.addEventListener("click", (e) => e.stopPropagation());
}

// ---- copy ----
async function copyProject(name) {
  try {
    const r = await home(`/projects/${enc(name)}/copy`, { method: "POST", body: "{}" });
    toast(`Copied to ${r.added[0].name}`, "ok");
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
    if (m.id === "verModal") loadGhSummary();       // the card's unsaved dot
  });
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!menu.hidden) { closeMenu(); return; }
  const open = [...document.querySelectorAll(".modal-overlay.show")].pop();
  if (open) open.classList.remove("show");
});
function showErr(id, msg) { const el = $(id); el.textContent = msg || ""; el.hidden = !msg; }
async function busy(btn, label, fn) {
  const was = btn.textContent;
  btn.disabled = true; btn.textContent = label;
  try { return await fn(); } finally { btn.disabled = false; btn.textContent = was; }
}

// Import: GitHub link / zip / a folder on the Pi
let importKind = "git";
function setImportKind(k) {
  importKind = k;
  document.querySelectorAll("#importKinds > button").forEach((b) => b.classList.toggle("active", b.dataset.kind === k));
  document.querySelectorAll("#importModal [data-pane]").forEach((el) => { el.hidden = el.dataset.pane !== k; });
  showErr("imErr", "");
}
$("importKinds").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setImportKind(b.dataset.kind); });
function openImport() { setImportKind(importKind); showModal("importModal"); setTimeout(() => $(importKind === "git" ? "imUrl" : importKind === "path" ? "imPath" : "imZipBtn").focus(), 50); }
// the folder: Browse lists this system's folders (/home/api/browse); a project
// folder is picked with a tap, any other opens
async function browse(path) {
  let r;
  try { r = await home(`/browse?path=${enc(path || "")}`); } catch (e) { toast(String(e.message || e), "bad"); return; }
  $("imBrowse").hidden = false;
  $("imHere").textContent = r.path;
  $("imUp").disabled = !r.parent;
  $("imUp").onclick = () => browse(r.parent);
  const box = $("imDirs");
  box.innerHTML = r.dirs.length ? "" : `<div class="fold-empty">No folders here.</div>`;
  if (r.project) box.insertAdjacentHTML("afterbegin", `<button type="button" class="fold-row" data-pick="${esc(r.path)}"><span>This folder</span><span class="pill ok">Project</span></button>`);
  for (const d of r.dirs) box.insertAdjacentHTML("beforeend",
    `<button type="button" class="fold-row" ${d.project ? `data-pick="${esc(d.path)}"` : `data-open="${esc(d.path)}"`}><span>${esc(d.name)}</span>${d.project ? `<span class="pill ok">Project</span>` : `<span class="fold-go">›</span>`}</button>`);
  box.querySelectorAll("[data-open]").forEach((b) => b.onclick = () => browse(b.dataset.open));
  box.querySelectorAll("[data-pick]").forEach((b) => b.onclick = () => { $("imPath").value = b.dataset.pick; $("imBrowse").hidden = true; });
}
$("imPathBtn").onclick = () => $("imBrowse").hidden ? browse($("imPath").value.trim()) : ($("imBrowse").hidden = true);
// the zip: the same Upload button as every other upload, the file named beside it
$("imZipBtn").onclick = () => $("imZip").click();
$("imZip").onchange = () => { const f = $("imZip").files[0]; $("imZipName").textContent = f ? f.name : "No file chosen"; $("imZipBtn").lastChild.textContent = f ? "Replace" : "Upload zip"; };
$("btnImport").addEventListener("click", openImport);
$("imGo").addEventListener("click", () => busy($("imGo"), "Importing…", async () => {
  showErr("imErr", "");
  const name = $("imName").value.trim();
  try {
    let r;
    if (importKind === "zip") {
      const f = $("imZip").files[0];
      if (!f) throw new Error("Upload the project's zip first.");
      const fd = new FormData();
      fd.append("file", f);
      if (name) fd.append("name", name);
      r = await home("/import/zip", { method: "POST", body: fd });
    } else if (importKind === "git") {
      r = await home("/import/git", { method: "POST", body: JSON.stringify({ url: $("imUrl").value.trim(), name }) });
    } else {
      r = await home("/import/path", { method: "POST", body: JSON.stringify({ path: $("imPath").value.trim(), name }) });
    }
    hideModal("importModal");
    ["imUrl", "imPath", "imName", "imZip"].forEach((id) => { $(id).value = ""; }); $("imZip").onchange(); $("imBrowse").hidden = true;
    toast(`Imported ${r.added.map((a) => a.name).join(", ")}${loggedIn ? ". Its GitHub repository is being made." : ""}`, "ok");
    await loadProjects(); await refreshStatuses();
  } catch (e) { showErr("imErr", String(e.message || e)); }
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
function openNew() { showErr("newErr", ""); showModal("newModal"); }
$("btnNew").addEventListener("click", openNew);
$("newGo").addEventListener("click", () => busy($("newGo"), "Creating…", async () => {
  showErr("newErr", "");
  try {
    const r = await home("/new", { method: "POST", body: JSON.stringify({ chassis, name: $("newName").value.trim() }) });
    hideModal("newModal");
    $("newName").value = "";
    toast(`Created ${r.added[0].name}`, "ok");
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
    toast(r.trashed_to ? `Deleted ${delName} — the folder is in the trash.` : `Removed ${delName} — the folder stays: ${r.folder_kept_why}.`, "ok");
    await loadProjects(); render();
  } catch (e) { showErr("delErr", String(e.message || e)); }
}));

// ---- GitHub: the project's repository, as on the website (gui/orchestrator/github.py) ----
// One private repository per project in Dorna's organization (<account>_<project>),
// reached with a token the account server hands out for it. Its first version goes
// there by itself; after that Save to GitHub (a version and its push) when the
// person chooses — the card's GitHub button has a dot while changes aren't saved
// to GitHub. Check looks for changes made elsewhere (the
// website, another system); Pull merges them in — or, when both changed the same
// lines, changes nothing and names the files. A project's own origin (where it was
// imported from) keeps its Get latest.
let verName = "", gh = null, ghBusy = "", ghConflicts = null;
const ghApi = () => `/orchestrator/api/workspace/${enc(verName)}/github`;   // gui/orchestrator/github.py
const vWarn = (html, bad = false) => `<div class="ver-warn${bad ? " bad" : ""}"><span class="bang">!</span><div>${html}</div></div>`;
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
const ago = (t) => {
  const sec = Math.max(0, Date.now() / 1000 - t);
  if (sec < 60) return "just now";
  if (sec < 3600) return `${Math.round(sec / 60)} min ago`;
  if (sec < 86400) return `${Math.round(sec / 3600)} h ago`;
  return new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
};
function vFoot(btns) {
  const f = $("verFoot");
  f.innerHTML = "";
  for (const [label, cls, fn] of btns) {
    const b = document.createElement("button");
    b.className = `btn ${cls}`.trim(); b.textContent = label;
    b.addEventListener("click", fn);
    f.appendChild(b);
  }
}
function vBusy(text) { $("verBody").innerHTML = `<div class="ver-busy">${esc(text)}</div>`; $("verFoot").querySelectorAll("button").forEach((b) => { b.disabled = true; }); }
const vClose = () => { hideModal("verModal"); loadGhSummary(); };

// The card's GitHub button: a dot while the project has changes not saved to
// GitHub (/orchestrator/api/github_summary — each project's own git, no network).
let ghSummary = {};
async function loadGhSummary() {
  if (!loggedIn) { ghSummary = {}; return; }
  try { ghSummary = (await home("/orchestrator/api/github_summary")) || {}; } catch { return; }
  render();
}
function ghButton(p) {
  const s = ghSummary[p.name];
  const what = !s?.unsaved ? "" : s.linked ? "changes not saved to GitHub" : "not on GitHub yet";
  return `<button class="ic-btn gh-btn${what ? " gh-unsaved" : ""}" data-act="github" title="GitHub${what ? ` — ${what}` : ""}" aria-label="GitHub${what ? ` (${what})` : ""}">${I.git}</button>`;
}
setInterval(loadGhSummary, 30000);

// a repository as a link: owner/name and the open-outside icon (git@ and .git forms too)
function extLink(u) {
  if (!u) return "—";
  const m = String(u).match(/github\.com[:/]([^/]+\/[^/]+?)(?:\.git)?\/?$/);
  const href = m ? `https://github.com/${m[1]}` : u, text = m ? m[1] : u;
  return `<a href="${esc(href)}" target="_blank" rel="noopener" class="ext-link"><span>${esc(text)}</span><svg class="ext-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg></a>`;
}
function ghRender() {
  const g = gh, n = (g.changes || []).length;
  $("verTitle").textContent = `${verName} on GitHub`;
  const link = extLink(g.url);
  let line, btn = "";
  if (g.github_error) line = `GitHub can't be reached: ${g.github_error}`;
  else if (!g.git) line = "Not on GitHub yet — its first version goes there by itself in a minute or so.";
  else if (g.behind) {
    line = `GitHub has ${plural(g.behind, "newer change")}, made outside this system.`;
    btn = `<button class="btn" data-gh="pull">${ghBusy === "pull" ? "Pulling…" : "Pull"}</button>`;
  } else if (g.ahead || (!g.on_github && g.head)) {
    line = g.ahead ? `${plural(g.ahead, "version")} saved here, not on GitHub yet.` : "The last version isn't on GitHub yet.";
    btn = `<button class="btn" data-gh="push">${ghBusy === "push" ? "Pushing…" : "Push"}</button>`;
  } else line = g.head ? "GitHub has every saved version." : "Nothing saved yet.";
  // every row: what, where it stands, its one button (the same plain button; disabled
  // when there's nothing to do) — no row looks more important than the others
  if (!btn) btn = `<button class="btn" data-gh="pull" disabled>Pull</button>`;
  // the same rows as Settings (account.css): a title, a line, its one button
  const row = (t, d, b = "") => `<div class="set-row"><div class="set-row-main"><div class="set-row-t">${t}</div><div class="set-row-d">${d}</div></div>${b}</div>`;
  const saved = n ? `${plural(n, "change")} not saved to GitHub.` : g.git ? "No changes since the last save." : "Nothing saved to GitHub yet.";
  $("verBody").innerHTML = `
    <div class="set-group">
      ${row("Repository", link, `<button class="btn" data-gh="check" title="Look on GitHub for changes made outside this system">${ghBusy === "check" ? "Checking…" : "Check"}</button>`)}
      ${row("Saved on this system", saved, `<button class="btn" data-gh="save"${n || !g.git ? "" : " disabled"}>Save to GitHub</button>`)}
      ${row("On GitHub", esc(line), btn)}
      ${g.origin ? row("Imported from", `${extLink(g.origin)}`, `<button class="btn" data-gh="latest">Get latest</button>`) : ""}
    </div>
    ${g.behind && g.ahead ? `<div class="ver-sub">Pull merges them with this project's own versions; then push the result.</div>` : ""}
    ${g.behind && g.launched ? vWarn("The project is launched. After a pull it keeps the old files until you relaunch it.") : ""}
    ${ghConflicts ? vWarn(ghConflicts.unsaved
      ? `GitHub changed ${ghConflicts.files.map((f) => `<span class="mono">${esc(f)}</span>`).join(", ")}, which also ${ghConflicts.files.length === 1 ? "has" : "have"} unsaved changes here. Nothing was changed. Save to GitHub, then pull again.`
      : `GitHub and this project changed the same lines in ${ghConflicts.files.map((f) => `<span class="mono">${esc(f)}</span>`).join(", ")}. Nothing was changed. Edit one side so they agree, then pull again.`, true) : ""}
    <div class="vh-hist" id="ghHist"></div>`;
  // the operator screen's own version history (orchestrator versions.js): pick one, Restore
  versionHistory($("ghHist"), g.versions || [], { url: g.url,
    busy: ghBusy.startsWith("restore:") ? ghBusy.slice(8) : ghBusy,
    blocked: g.run_active ? "A run is in progress. Restore after it finishes." : "",
    changes: n, onRestore: (v) => ghAct("restore:" + v.rev, () => ghRestore(v)) });
  const acts = { check: () => ghAct("check", () => ghLoad(true)), save: ghSave, push: () => ghAct("push", ghPush), pull: () => ghAct("pull", ghPull), latest: originLatest };
  $("verBody").querySelectorAll("[data-gh]").forEach((b) => b.addEventListener("click", acts[b.dataset.gh]));
  vFoot([]);
}
async function ghAct(what, fn) {
  if (ghBusy) return;
  ghBusy = what; ghRender();
  try { await fn(); } catch (e) { toast(String(e.message || e), "bad"); } finally { ghBusy = ""; await ghLoad(false); }
}
async function ghRestore(v) {
  const r = await home(ghApi(), { method: "POST", body: JSON.stringify({ cmd: "restore", rev: v.rev }) });
  ghConflicts = null;
  toast(r.push_error ? `Restored here as ${r.short}, but not on GitHub yet: ${r.push_error}`
    : `Restored ${r.restored}${r.launched ? ". Relaunch the project to use it" : ""}`, r.push_error ? "bad" : "ok");
}
async function ghPush() {
  await home(ghApi(), { method: "POST", body: JSON.stringify({ cmd: "push" }) });
  toast("Pushed to GitHub", "ok");
}
async function ghPull() {
  const r = await home(ghApi(), { method: "POST", body: JSON.stringify({ cmd: "pull" }) });
  ghConflicts = (r.conflicts || []).length ? { files: r.conflicts, unsaved: !!r.unsaved } : null;
  if (ghConflicts) { toast(r.unsaved ? "Not pulled: save your changes first" : "Not pulled: GitHub and this project changed the same lines", "bad"); return; }
  toast(r.pulled ? (r.merged ? "Pulled and merged with this project's versions — push the result" : "Pulled the changes from GitHub") : "Already up to date", "ok");
  if (r.bench?.length) toast("This system's own settings file was made (scene/bench.j2, simulation on) — put this system's addresses in it", "warn");
}
async function ghLoad(fetchIt) {
  if (fetchIt) vBusy("Checking with GitHub…");
  try { gh = await home(`${ghApi()}?fetch=${fetchIt ? 1 : 0}`); ghRender(); }
  catch (e) { $("verBody").innerHTML = vWarn(esc(String(e.message || e)), true); vFoot([["Check again", "btn-primary", () => ghLoad(true)]]); }
}
async function ghSave() {
  let msg = "";
  try { msg = (await home(ghApi(), { method: "POST", body: JSON.stringify({ cmd: "draft" }) })).message; }
  catch (e) { toast(String(e.message || e), "bad"); return; }
  if (!msg) { toast("Nothing changed since the last version", ""); return; }
  $("verTitle").textContent = `Save ${verName} to GitHub`;
  $("verBody").innerHTML = `<label class="ver-sub" for="ghMsg">What changed — written from the project's files; edit it as you like. The first line is its title.</label>
    <textarea class="input gh-msg" id="ghMsg" rows="8" spellcheck="true">${esc(msg)}</textarea>`;
  const submit = async () => {
    $("verFoot").querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      const r = await home(ghApi(), { method: "POST", body: JSON.stringify({ cmd: "save", message: $("ghMsg").value }) });
      toast(r.push_error ? `Saved here as ${r.short}, but not on GitHub yet: ${r.push_error}` : `Saved to GitHub (${r.short})`, r.push_error ? "bad" : "ok");
      ghConflicts = null;
      await ghLoad(false);
    } catch (e) { toast(String(e.message || e), "bad"); $("verFoot").querySelectorAll("button").forEach((b) => { b.disabled = false; }); }
  };
  vFoot([["Cancel", "", ghRender], ["Save to GitHub", "btn-primary", submit]]);
  setTimeout(() => $("ghMsg").focus(), 50);
}

function ghLoggedOut() {
  $("verTitle").textContent = `${verName} on GitHub`;
  $("verBody").innerHTML = `<div class="ver-sub">Log in to use GitHub. Each project gets a private repository in your Dorna account — save versions, push them, and pull the changes made on the website or another system.</div>`;
  vFoot([...(window.dornaAccount ? [["Log in", "btn-primary", () => { vClose(); window.dornaAccount.login(); }]] : [])]);
}

// Get latest from the project's own origin (project_git.py via /workspace/<n>/version)
const verApi = () => `/workspace/${enc(verName)}/version`;
const vCommit = (c) => c ? `<span class="ver-hash">${esc(c.hash)}</span> ${esc(c.subject)}` : "?";
async function originLatest() {
  vBusy("Checking the repository it was imported from…");
  try {
    const v = await apiFetch(`${verApi()}?fetch=1`);
    if (v.reachable === false) {
      $("verBody").innerHTML = vWarn("This system cannot reach that repository — no read key, or no network.", true) + `<div class="ver-err">${esc(v.fetch_error)}</div>`;
      vFoot([["Back", "", ghRender]]);
      return;
    }
    vConfirm(v);
  } catch (e) { $("verBody").innerHTML = vWarn(esc(String(e)), true); vFoot([["Back", "", ghRender]]); }
}
function vConfirm(v) {
  $("verTitle").textContent = "Get latest";
  const n = (v.changes || []).length;
  let html = `<div class="ver-sub">${esc(verName)}, branch <b>${esc(v.branch)}</b>: ${vCommit(v.head)} → ${vCommit(v.remote)}</div>`;
  if (!v.behind && !v.plan_error) html += `<div class="ver-sub">Already the latest from ${esc(v.url)}.</div>`;
  if (v.platform) html += vWarn("This project lives inside the Workspace installation's own repository — Get latest resets the whole installation.", true);
  if (v.run_active) html += vWarn("A run is active — updating the code under it can crash the run.", true);
  else if (v.launched) html += vWarn("The project is launched — it keeps the old code until you relaunch it.");
  if (n) html += vWarn(`${n} uncommitted change${n === 1 ? "" : "s"} — set aside with <code>git stash</code>.`);
  if (v.ahead) html += vWarn(`${v.ahead} local commit${v.ahead === 1 ? "" : "s"} — kept on branch <code>backup/${esc(v.stamp)}</code>.`);
  if (v.plan_error) html += vWarn(`Cannot update: ${esc(v.plan_error)}`, true);
  else html += `<div class="ver-label">Will run, in this order</div><ul class="ver-cmds sh">${v.plan.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>`;
  $("verBody").innerHTML = html;
  const risky = v.platform || v.run_active || v.launched || n || v.ahead;
  vFoot([["Cancel", "", ghRender], ...(v.plan_error ? [] : [["Get latest", risky ? "btn-warn" : "btn-primary", () => vRun(v)]])]);
}
async function vRun(v) {
  vBusy("Getting the latest…");
  try {
    const r = await apiFetch(verApi(), { method: "POST", body: JSON.stringify({ confirmed: v.plan, stamp: v.stamp }) });
    let html = `<div class="ver-ok"><span class="tick">✓</span><div>Updated ${vCommit(r.from)} → ${vCommit(r.to)}</div></div>`;
    if (r.launched) html += vWarn("Relaunch the project to use the new code.");
    $("verBody").innerHTML = html;
  } catch (e) {
    $("verBody").innerHTML = vWarn("Get latest failed — nothing after the failing step ran.", true) + `<div class="ver-err">${esc(String(e))}</div>`;
  }
  vFoot([["Back", "btn-primary", () => ghLoad(true)]]);
}

function openVersion(name) {
  verName = name; gh = null; ghConflicts = null;
  $("verTitle").textContent = `${name} on GitHub`;
  showModal("verModal");
  if (!loggedIn) ghLoggedOut();
  else ghLoad(true);
}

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
