// Developer mode — /dev/?project=<name>
// One project, a rail on the left (Scene · Run · Calibration · Sandbox).
// Scene is the embedded builder with its Settings windows (a camera's is
// camwin.js: connection, live picture, ROI, exposure).
// Run is the operator's screens (Main, Parameters, Devices with their
// simulation switches), the workflow's description, and the builder's
// Recipes and Replay, with the run controls on the bar.
// Calibration is its own page; Sandbox holds the project's tests.
import { apiFetch, esc, stateVariant, stateLabel, isLaunched, isBooting, isRunning, isStarted, canStart, deviceFaultGate, wireCommand, toast, notify, unnotify } from "/orchestrator/api.js";
import { renderKwargsForm, readKwargsForm, validateKwargsForm } from "/orchestrator/kwargs.js";
import { openCameraWindow } from "/dev/camwin.js";
import { openFileBrowser } from "/orchestrator/files.js";
import { openGithub } from "/orchestrator/github.js";

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const params = new URLSearchParams(location.search);
const PROJECT = (params.get("project") || "").trim();
const API = `/dev/api/projects/${encodeURIComponent(PROJECT)}`;
const TABS = ["scene", "run", "calibration", "sandbox"];

let info = null;          // /info
let status = {};          // orchestrator status
let tab = null;
let sceneSnap = null;     // the scene as last loaded or saved (the Launch question, Save's dot)

function banner(html, bad = false) {
  const b = $("#dvBanner");
  if (!html) { b.hidden = true; return; }
  b.className = "dv-banner" + (bad ? " bad" : "");
  b.innerHTML = html;
  b.hidden = false;
}

async function api(path, opts = {}) {
  const r = await fetch(API + path, {
    ...opts,
    headers: opts.body ? { "Content-Type": "application/json" } : undefined,
    cache: "no-store",
  });
  if (r.status === 401) { location.href = "/dev/"; throw new Error("login required"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.ok === false) throw new Error(j.error || r.statusText);
  return j;
}
const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body) });

function setAiContext() {
  const t = tab === "sandbox" && typeof sbxTest === "function" ? sbxTest() : null;
  window.__aiContext = { page: "developer", project: PROJECT, tab, ...(t ? { sandbox_test: `sandbox/${t.slug}/` } : {}) };
}

// ── the rail ─────────────────────────────────────────────────────────
function showTab(t) {
  if (!TABS.includes(t)) t = "scene";
  if (t !== "scene") { try { $("#sbFrame")?.contentWindow?.__sbCloseOverlays?.(); } catch (_) {} }
  tab = t;
  $$("#dvRail button").forEach(b => { b.classList.toggle("on", b.dataset.tab === t); b.setAttribute("aria-selected", b.dataset.tab === t); });
  $("#dvMain").dataset.tab = t;
  try { localStorage.setItem("dv_tab", t); } catch (_) {}
  history.replaceState(null, "", `?project=${encodeURIComponent(PROJECT)}#${t}`);
  setAiContext();
  // the run controls sit in the open tab's tools (Run: the project; Sandbox: the test picked)
  $(`.dv-tools[data-for="${t}"] .dv-run-slot`)?.appendChild($("#dvRun"));
  if (t === "run" || t === "sandbox") { runKey = ""; status = {}; pollStatus(); }
  ({ scene: openScene, run: openRun, calibration: openCalibration, sandbox: openSandbox })[t]();
  setCv();
  syncFrame();
  showWfMsg();
}
$$("#dvRail button").forEach(b => b.onclick = () => showTab(b.dataset.tab));

// ── floating windows ────────────────────────────────────────────────
function makeWin(id, title, cls = "") {
  let w = document.getElementById(id);
  if (w) { w.querySelector("h3").textContent = title; return w; }
  w = document.createElement("div");
  w.id = id;
  w.className = "dv-win " + cls;
  w.innerHTML = `<div class="dv-win-head"><h3></h3>
      <button class="btn btn-ghost btn-sm btn-icon" data-close title="Close"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button></div>
    <div class="dv-win-body"></div><div class="dv-win-foot" hidden></div>`;
  w.querySelector("h3").textContent = title;
  // a simulated device can't be switched to real until it has an address
  const wb = w.querySelector(".dv-win-body");
  new MutationObserver(() => simGate(w)).observe(wb, { childList: true, subtree: true });
  wb.addEventListener("input", () => simGate(w));
  wb.addEventListener("change", () => simGate(w));
  const n = $("#dvWins").children.length;
  w.style.right = `calc(var(--aiw-on, 0px) + ${16 + n * 24}px)`;
  w.style.top = `${120 + n * 24}px`;
  $("#dvWins").appendChild(w);
  w.querySelector("[data-close]").onclick = () => { w.remove(); w.dispatchEvent(new Event("closed")); };
  // drag by the head
  const head = w.querySelector(".dv-win-head");
  head.addEventListener("pointerdown", e => {
    if (e.target.closest("button")) return;
    const r = w.getBoundingClientRect(), dx = e.clientX - r.left, dy = e.clientY - r.top;
    head.setPointerCapture(e.pointerId);
    const mv = ev => {
      w.style.right = "auto";
      w.style.left = `${Math.max(0, Math.min(pageRight() - 80, ev.clientX - dx))}px`;
      w.style.top = `${Math.max(0, Math.min(innerHeight - 60, ev.clientY - dy))}px`;
    };
    const up = () => { head.removeEventListener("pointermove", mv); head.removeEventListener("pointerup", up); };
    head.addEventListener("pointermove", mv);
    head.addEventListener("pointerup", up);
  });
  return w;
}

// The page's right edge: the assistant's panel, while it is open, is
// beyond it. A dragged window the panel would cover moves back in.
const pageRight = () => document.body.getBoundingClientRect().right;
addEventListener("resize", () => {
  for (const w of $("#dvWins").children) {
    if (w.style.right !== "auto") continue;
    const r = w.getBoundingClientRect(), over = r.right - (pageRight() - 8);
    if (over > 0) w.style.left = `${Math.max(0, r.left - over)}px`;
  }
});

// ── 1 · Scene ───────────────────────────────────────────────────────
// The builder is the 3D view of Scene, of Run's Recipes and Replay, and of
// Show 3D: loaded once, for whichever opens first. On Scene it shows its
// panel (Objects, controls); on Run its Recipes / Replay panel (side), or
// the 3D view alone (.sb-viewonly) beside a page.
let sbReady = false, sbSel = null, thumbDone = false;
let baseSig = "";         // the scene files as the builder loaded them (Save refuses on a mismatch)
let side = null;          // "replay": Run's view in the builder
let scv = "scene";        // Scene's view: the builder's Objects or Recipes panel

// Scene's switch: the builder's Objects panel or its Recipes panel
function setScv(v) {
  scv = v === "recipes" ? "recipes" : "scene";
  $$("#sceneSeg button").forEach(b => b.classList.toggle("on", b.dataset.scv === scv));
  syncFrame();
}
$$("#sceneSeg button").forEach(b => b.onclick = () => setScv(b.dataset.scv));

async function openScene() {
  if (sbReady || !info) return;
  sbReady = true;
  if (info.components.some(c => c.settings?.fields.some(f => f.kind === "serial"))) loadPorts();
  await loadScene();
}

let frameLoaded = false;   // the builder page has fired load (and syncFrame has set its view)
function syncFrame() {
  const frame = $("#sbFrame"), w = frame.contentWindow;
  const doc = w && w.document;
  const ready = frameLoaded && doc && doc.getElementById("sbTabs");
  // off Scene the builder shows its 3D view alone (or a side panel): until it has been
  // told so, its own Scene sidebar would show squeezed over the page, so it stays hidden
  frame.style.visibility = ready || tab === "scene" ? "" : "hidden";
  if (!ready) return;                                     // not loaded yet: its load handler calls again
  const sd = tab === "run" ? side : tab === "scene" && scv === "recipes" ? "recipes" : null;
  const want = sd || "scene";
  if (doc.documentElement.getAttribute("data-sbtab") !== want) doc.querySelector(`#sbTabs button[data-tab="${want}"]`)?.click();
  doc.documentElement.classList.toggle("sb-viewonly", tab !== "scene" && !sd);
  w.dispatchEvent(new Event("resize"));
}

// The builder holds ONE project server-side and keeps its own copy in
// the browser. Developer mode always starts it from the project's
// files: the AI and the Parameters window write those files too, and a
// stale builder copy saved back would undo them.
async function loadScene() {
  const frame = $("#sbFrame");
  sceneSnap = null;                    // a fresh load: its scene is the saved one
  try {
    await fetch("/scene-builder/api/reset", { method: "POST" });
    await loadInfo();
    baseSig = info.scene_sig;
    // Only this project's remembered builder state (file slots, tags):
    // other projects' unsaved work in the standalone builder stays.
    try {
      const dir = String(info.dir || "").replace(/\/+$/, "");
      for (const k of [`sb_persist::${dir}`, `sb_persist::${dir}/`]) localStorage.removeItem(k);
      localStorage.setItem("sb_tab", "scene");
    } catch (_) {}
    const r = await fetch("/scene-builder/api/set_project", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: info.dir }),
    }).then(r => r.json());
    if (!r.ok) throw new Error(r.error || "the builder refused the project");
  } catch (e) {
    banner(`Scene builder: ${esc(e.message)}`, true);
  }
  onSelect({});
  setSaveReady(false);
  frameLoaded = false;
  syncFrame();
  frame.src = `/scene-builder/index.html?devmode=1&project=${encodeURIComponent(PROJECT)}&t=${Date.now()}`;
  frame.addEventListener("load", () => {
    frameLoaded = true;
    const w = frame.contentWindow;
    w.addEventListener("sb-select", e => onSelect(e.detail || {}));
    w.addEventListener("sb-menu", e => e.detail?.name && openParams(e.detail.name));
    w.document.getElementById("sbDevClose")?.addEventListener("click", () => setView("project"));
    relayBuilder(w);
    pushMenus();
    syncFrame();
    // The project's picture for the Projects page, once the scene is in.
    waitForScene(w).then(ok => {
      syncFrame();                                // the import put the builder back on Scene
      setSaveReady(ok);
      if (!ok) return banner("The scene did not finish loading in the builder. Reload the page to try again.", true);
      meshesSettled(w).then((ok) => { if (ok && !thumbDone) saveThumb(); });
    });
  }, { once: true });
}

// Loaded = the builder imported the project's files completely. Until
// then Save stays off: a half-imported scene saved back would cut every
// component not imported yet.
function waitForScene(w, ms = 120000) {
  const t0 = Date.now();
  return new Promise(res => {
    const tick = () => {
      if (w.closed || $("#sbFrame").contentWindow !== w) return res(false);
      if (w.__three && w.__projectBundle && w.__importBusy === false) return res(true);
      if (Date.now() - t0 > ms) return res(false);
      setTimeout(tick, 400);
    };
    tick();
  });
}

// Loaded = the builder holds the whole scene: only then are its edits saved
// (a half-imported scene saved back would cut every part not imported yet).
let sceneReady = false;
function setSaveReady(ok) { sceneReady = !!ok; }

// Which parts have a settings menu (pins, ports, simulation, a rack's
// collision box…): the builder's list shows them a settings button;
// plain parts (fixture plates) have none and open no window.
const hasMenu = (name) => !!info?.components.find(c => c.name === name)?.menu;
function pushMenus() {
  const w = $("#sbFrame").contentWindow;
  if (!w || !info) return;
  try {
    w.__sbMenus = new Set(info.components.filter(c => c.menu).map(c => c.name));
    w.__sbOwnTypes = new Set(info.own_types || []);    // this project's own parts (Build component)
    w.updateObjectList?.();
  } catch (_) {}
}

function onSelect({ name, type }) {
  sbSel = name ? { name, type } : null;
  // selecting (in the 3D view or the list) only selects: a part's settings open from
  // its settings button in the side list (sb-menu), never by themselves
}

// (no New button: the builder's own Component library pull-down opens it)
if ($("#sbNew")) $("#sbNew").onclick = () => {
  const w = $("#sbFrame").contentWindow;
  if (w && w.__sbOpenInsert) w.__sbOpenInsert();
};
// the catalog's "Build a component" (the builder's New component window)
window.__dvBuildComponent = () => buildComponent(null);

// The scene saves itself: a moment after an edit the builder's scene is
// written into the project's scene files (no Save button). True when the
// files hold the builder's scene afterwards.
let saving = false, saveBlocked = false, skipShown = "", lastThumb = 0;
async function saveScene(quiet = false) {
  const w = $("#sbFrame").contentWindow;
  if (!w || !w.__sbConfigByFile) return false;
  if (!w.__projectBundle || w.__importBusy !== false) return false;
  saving = true;
  try {
    const files = w.__sbConfigByFile();
    const r = await post("/scene/save", { files, base_sig: baseSig });
    baseSig = r.scene_sig;
    const parts = [];
    if (r.added.length) parts.push(`added ${r.added.length}`);
    if (r.changed.length) parts.push(`changed ${r.changed.length}`);
    if (r.removed.length) parts.push(`removed ${r.removed.length}`);
    // a part a template places (a loop in layout.j2) can't be written back: said once per set
    const skip = r.skipped.join(", ");
    if (skip && skip !== skipShown) {
      skipShown = skip;
      // a short note in the top bar, not a banner: a plate of tubes is hundreds of names
      const n = r.skipped.length, few = r.skipped.slice(0, 2).join(", ");
      notify({ id: "sceneskip", level: "warn", label: "Scene",
        text: `${n === 1 ? `${few} wasn't` : `${n} parts weren't`} saved${n > 2 ? ` (${few} and ${n - 2} more)` : n === 2 ? ` (${few})` : ""}: the scene file places ${n > 1 ? "them" : "it"} with a template. Change the file, or ask Dorna AI.` });
    } else if (!quiet && parts.length) banner(esc(`Saved to ${r.files.join(", ")}: ${parts.join(", ")}.`));
    // a launched project runs the scene it was launched with: said once, where it matters
    if (r.relaunch && parts.length) notify({ id: "relaunch", level: "info", label: "Scene",
      text: "Saved. The launched project keeps the scene it started with until it is relaunched." });
    sceneMark();
    if (Date.now() - lastThumb > 60000) { lastThumb = Date.now(); saveThumb(); }
    loadInfo();
    return true;
  } catch (e) {
    saveBlocked = true;                           // no retry loop: the person decides
    banner(`The scene could not be saved: ${esc(e.message)} <button class="btn btn-sm" id="sbReload">Load the files again</button>`, true);
    $("#sbReload")?.addEventListener("click", () => { banner(""); saveBlocked = false; loadScene(); });
    return false;
  } finally {
    saving = false;
  }
}

// Autosave: a moment after the builder's scene differs from the files, and
// never mid-way through a placement (the part is not mounted yet).
function builderIdle() {
  try {
    const w = $("#sbFrame").contentWindow;
    return !w.__sbPlacing && (!w.builderState || (w.builderState.mode || "IDLE") === "IDLE");
  } catch (_) { return false; }
}
setInterval(() => {
  if (saving || saveBlocked || !sceneReady || !builderIdle()) return;
  if (sceneUnsaved()) saveScene(true);
}, 1500);

// The files changed under the Scene tab (Dorna AI, a file edit, another
// window): the builder loads them again, so what is shown is what is there.
let sigBusy = false, hmiSig = null, wfSig = null;
setInterval(async () => {
  if (sigBusy || saving || !sceneReady || document.hidden) return;
  sigBusy = true;
  try {
    const r = await api("/scene/sig");
    // the project's screens changed (hmi/): the Run tab shows the new files
    if (hmiSig !== null && r.hmi_sig !== hmiSig && $("#hmiFrame").getAttribute("src")) reloadHmi();
    hmiSig = r.hmi_sig ?? "";
    // the workflow's description changed (Dorna AI wrote it), or the workflow did
    if (wfSig !== null && r.wf_sig !== wfSig) loadAbout();
    wfSig = r.wf_sig ?? "";
    if (r.scene_sig && baseSig && r.scene_sig !== baseSig && !saving) {
      if (sceneUnsaved()) return;                // the next save meets the change and asks
      baseSig = r.scene_sig;
      toast("The scene files changed: the Scene tab shows them now.");
      loadScene();
    }
  } catch (_) { /* next time */ }
  finally { sigBusy = false; }
}, 1500);

// The component builder (compbuilder.js, loaded on first use — it brings
// three.js): a dialog over the Scene tab. A saved part is registered with
// the builder at once (set_project re-scans components/) and its catalog
// opens on it; a deleted one leaves the catalog.
async function buildComponent(type) {
  const { openComponentBuilder } = await import("/dev/compbuilder.js");
  openComponentBuilder({ api: API, type, onSaved: async (r) => {
    try {
      await fetch("/scene-builder/api/set_project", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: info.dir }),
      });
      await loadInfo();
    } catch (_) {}
    onSelect(sbSel || {});
    if (r.deleted) return banner(`Deleted the component ${esc(r.deleted)} (components/${esc(r.deleted)}/).`);
    banner(`Saved ${esc(r.type)} to components/${esc(r.type)}/. It is in New component now.`
      + (type ? " Parts already placed show the change when the Scene builder reloads." : ""));
    $("#sbFrame").contentWindow?.__sbOpenInsert?.();
  }, inUse: (t) => Object.entries($("#sbFrame").contentWindow?.builderState?.components || {})   // saved or not
    .filter(([, m]) => m && m.type === t).map(([n]) => n) });
}

// The project's picture, the AI builder's standard view (scene builder
// __sbSnapshot): the same angle, framing and backdrop on every card.
function snapshot() {
  const w = $("#sbFrame").contentWindow;
  try { return w && w.__sbSnapshot ? w.__sbSnapshot(640, 400) : null; }
  catch (_) { return null; }                        // the 3D view is not on screen (another tab)
}

// models stream in after the import: wait until the mesh count is still
async function meshesSettled(w, ms = 180000, still = 3) {
  const t0 = Date.now();
  let last = -1, quiet = 0;
  while (Date.now() - t0 < ms) {
    const n = w.__sbMeshCount ? w.__sbMeshCount() : 0;
    quiet = n === last && n > 0 ? quiet + 1 : 0;
    last = n;
    if (quiet >= still) return true;
    await new Promise((r) => setTimeout(r, 700));
  }
  return false;
}

// the project's picture on the Projects page: the 3D view, saved by itself
// once its meshes settle
async function saveThumb() {
  const png = snapshot();
  if (!png) return;
  try {
    const r = await fetch(`/home/api/projects/${encodeURIComponent(PROJECT)}/thumb`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ image: png }),
    });
    if (r.ok) thumbDone = true;
  } catch (_) { /* no picture this time; the next load tries again */ }
}

// Settings window. /info carries every part's window (its schema), so
// a click opens it at once — no round trip while the 3D view is busy
// with the selection; a reselect of the part already shown leaves the
// window, and any typing in it, alone. Serial ports are asked for once.
let ports = [];
const schemas = new Map();                     // name → /params schema (from /info)
const camKinds = new Map();                    // name → true: a camera part not in /info, its window is camwin.js
function loadPorts() {
  fetch("/dev/api/ports").then(r => r.json()).then(j => { ports = j.ports || []; }).catch(() => {});
}

// The top of a part's settings window: what it is and what it is mounted on.
function partInfoHtml(name, type) {
  let bs = null;
  try { bs = document.getElementById("sbFrame")?.contentWindow?.builderState; } catch (_) {}
  const m = bs?.components?.[name] || {};
  const t = type || m.type || "";
  const at = m.attach;
  const row = (k, v) => `<div class="dv-info-row"><span>${k}</span><b>${v}</b></div>`;
  return `<div class="dv-info">${row("Name", esc(name))}${t ? row("Type", esc(t)) : ""}${
    at?.parent_name ? row("Mounted on", `${esc(at.parent_name)} · ${esc(at.parent_anchor || "")}`) : row("Mounted on", "nothing (free)")}${
    at?.parent_name ? row("By its", esc(at.child_anchor || "")) : ""}</div>
    <details class="dv-mount"><summary>Change mounting by hand</summary>
      <label class="dv-kw"><span>Parent</span><select class="input" data-m="parent"></select></label>
      <label class="dv-kw"><span>Parent's anchor</span><select class="input" data-m="pa"></select></label>
      <label class="dv-kw"><span>This part's anchor</span><select class="input" data-m="ca"></select></label>
      <div class="dv-mount-foot"><button class="btn btn-primary" type="button" data-m="go">Mount</button><span class="dv-msg" data-m="msg"></span></div>
    </details>`;
}
// The by-hand mounting under a part's info: any parent, any of its anchors,
// any anchor of the part (the builder snaps it: __sbMountTo).
function wireMount(body, name) {
  const box = body.querySelector(".dv-mount");
  const w = document.getElementById("sbFrame")?.contentWindow;
  if (!box || !w?.__sbMountTo) { box?.remove(); return; }
  const sel = (k) => box.querySelector(`[data-m="${k}"]`);
  const at = w.builderState?.components?.[name]?.attach || {};
  const opts = (el, items, cur) => { el.innerHTML = items.map(([v, l]) => `<option value="${esc(v)}"${v === cur ? " selected" : ""}>${esc(l)}</option>`).join(""); };
  const anchors = (n) => Object.entries(w.__sbAnchorsOf(n) || {}).flatMap(([solid, as]) => as.map(a => [`${solid}|${a}`, Object.keys(w.__sbAnchorsOf(n)).length > 1 ? `${a} (${solid})` : a]));
  const fill = () => {
    const names = Object.keys(w.builderState?.components || {}).filter(n => n !== name).sort();
    opts(sel("parent"), names.map(n => [n, n]), sel("parent").value || at.parent_name);
    const p = sel("parent").value;
    const pa = anchors(p);
    opts(sel("pa"), pa, pa.find(([v]) => v.endsWith("|" + at.parent_anchor) && p === at.parent_name)?.[0]);
    const ca = anchors(name);
    opts(sel("ca"), ca, sel("ca").value || ca.find(([v]) => v.endsWith("|" + at.child_anchor))?.[0]);
  };
  box.addEventListener("toggle", () => { if (box.open) fill(); }, { once: true });
  sel("parent").onchange = () => { const p = sel("parent").value; const pa = anchors(p); opts(sel("pa"), pa, pa[0]?.[0]); };
  sel("go").onclick = () => {
    const [ps, pa] = (sel("pa").value || "").split("|"), [cs, ca] = (sel("ca").value || "").split("|");
    const msg = sel("msg");
    if (!sel("parent").value || !pa || !ca) { msg.className = "dv-msg bad"; msg.textContent = "Choose a parent and both anchors."; return; }
    const err = w.__sbMountTo(name, sel("parent").value, ps, pa, cs, ca);
    msg.className = "dv-msg" + (err ? " bad" : " ok");
    msg.textContent = err || `Mounted on ${sel("parent").value} · ${pa}.`;
    if (!err) { const i = body.querySelector(".dv-info"); if (i) i.outerHTML = partInfoHtml(name).split("<details")[0]; }
  };
}
async function openParams(name, force = false) {
  const open = document.getElementById("dvParams");
  if (open && open.dataset.comp === name && !force) return;
  endColEdit();
  const w = makeWin("dvParams", name);
  w.dataset.comp = name;
  w._stop?.();                                    // a camera window's picture stops
  w._stop = null;
  w.classList.remove("dv-camwin");
  const body = w.querySelector(".dv-win-body"), foot = w.querySelector(".dv-win-foot");
  let s = schemas.get(name);
  if (s?.kind === "camera" || camKinds.get(name)) {                     // cameras + vision servers: their own window
    body.innerHTML = `<div class="muted">Loading…</div>`;
    return openCameraWindow(w, name, { api, post, API, fieldHtml: (f) => fieldHtml(f, ports), saved: paramsSaved });
  }
  if (!s) {                                       // not in /info (yet): ask
    body.innerHTML = `<div class="muted">Loading…</div>`;
    foot.hidden = true;
    try { s = await api(`/params?component=${encodeURIComponent(name)}`); }
    catch (e) { body.innerHTML = `<div class="dv-msg bad">${esc(e.message)}</div>`; return; }
    if (w.dataset.comp !== name) return;          // another click won
    if (s.kind === "camera") { camKinds.set(name, true); return openParams(name, true); }
  }
  if (!s.fields.length) {
    body.innerHTML = partInfoHtml(name, s.type) + `<div class="muted">No settings: it is placed, not connected.</div>`;
    wireMount(body, name);
    foot.hidden = true;
    return;
  }
  const io = s.fields.filter(f => f.group === "io"), rest = s.fields.filter(f => f.group !== "io");
  const nc = info?.components.find(c => c.name === name)?.no_connection;
  body.innerHTML = partInfoHtml(name, s.type)
    + (nc ? `<div class="dv-msg bad" role="alert">${esc(nc.text)}</div>` : "") + rest.map(f => fieldHtml(f, ports)).join("")
    + (io.length ? `<div class="dv-grp">I/O wiring</div>` + io.map(f => fieldHtml(f, ports)).join("") : "");
  wireMount(body, name);
  foot.hidden = false;
  foot.innerHTML = `<button class="btn btn-primary" data-save>Save</button><span class="dv-msg" data-msg></span>`;
  const msg = foot.querySelector("[data-msg]");
  const cb = body.querySelector(".dv-colbox");
  if (cb) wireColbox(cb, name, s.fields.find(f => f.kind === "colbox"), w);
  foot.querySelector("[data-save]").onclick = async () => {
    const values = {};
    for (const f of s.fields) {
      const el = body.querySelector(`[data-key="${f.key}"]`);
      values[f.key] = f.kind === "bool" ? el.checked : f.kind === "io" ? ioValue(el)
        : f.kind === "colbox" ? (el._dirty ? el._boxes : f.value) : el.value;
    }
    msg.className = "dv-msg"; msg.textContent = "Saving…";
    try {
      const r = await post("/params", { component: name, values });
      if (r.changed.includes("collision_box")) {
        // the builder takes the saved boxes now: no reload for this key
        try { $("#sbFrame").contentWindow.__sbColBoxCommit?.(name, values.collision_box); } catch (_) {}
        r.builder_keys = (r.builder_keys || []).filter(k => k !== "collision_box");
        const f = s.fields.find(x => x.kind === "colbox");
        f.value = values.collision_box;
        cb._dirty = false;
      }
      paramsSaved(r);
      msg.className = "dv-msg ok";
      msg.textContent = !r.changed.length ? "No changes." :
        `Saved to ${Object.keys(r.files).map(f => f.split("/").pop()).join(", ")}.` + (r.relaunch ? " Relaunch to apply." : "");
    } catch (e) {
      msg.className = "dv-msg bad"; msg.textContent = e.message;
    }
  };
}

// A rack's or a cap holder's collision box: the switch shows it in the
// 3D view with a handle on each face (the builder's __sbColBoxEdit);
// dragging and the size / center fields edit the same boxes.
let colEditEnd = null;
function endColEdit() { const f = colEditEnd; colEditEnd = null; f?.(); }
function colboxHtml(f, id) {
  return `<div class="dv-colbox" id="${id}" data-key="${esc(f.key)}">
    <label class="switch"><input type="checkbox" data-colbox-on/><span>Off</span></label>
    <div class="dv-colbox-edit" data-colbox-boxes hidden></div></div>`;
}
function wireColbox(el, name, f, win) {
  const sb = () => $("#sbFrame").contentWindow;
  const on = el.querySelector("[data-colbox-on]"), list = el.querySelector("[data-colbox-boxes]");
  let boxes = f.value || f.default;
  if (!boxes || !Object.keys(boxes).length) {
    const m = sb()?.__sbModelBox?.(name);              // a class with no box: one around its model
    boxes = m ? { [m.solid]: [m.box] } : { body: [{ pose: [0, 0, 25, 0, 0, 0], scale: [100, 100, 50], padding_enabled: true }] };
    el._dirty = !f.value;
  }
  el._boxes = JSON.parse(JSON.stringify(boxes));
  const AX = ["X", "Y", "Z"];
  const row = (label, key, sol, bi) => `<div class="dv-colbox-row"><span class="muted dv-small">${label}</span>${AX.map((a, k) =>
    `<label class="dv-colbox-num"><span class="dv-small">${a}</span><input class="input" inputmode="decimal" data-cb="${key}" data-solid="${esc(sol)}" data-i="${bi}" data-k="${k}" aria-label="${label} ${a}"/></label>`).join("")}</div>`;
  const multi = Object.values(el._boxes).flat().length > 1;
  list.innerHTML = Object.entries(el._boxes).map(([sol, bs]) => bs.map((_, i) =>
    (multi ? `<div class="section-label">${esc(sol)} · box ${i + 1}</div>` : "")
    + row("Size (mm)", "scale", sol, i) + row("Center (mm)", "pose", sol, i)).join("")).join("")
    + `<button class="btn" data-colbox-reset>Use the ${f.default && Object.keys(f.default).length ? "library's" : "model's"} box</button>`;
  const fill = () => {
    for (const inp of list.querySelectorAll("input[data-cb]")) {
      if (inp === document.activeElement) continue;
      const v = el._boxes[inp.dataset.solid]?.[+inp.dataset.i]?.[inp.dataset.cb]?.[+inp.dataset.k];
      inp.value = v == null ? "" : +(+v).toFixed(2);
    }
  };
  const changed = (b) => { el._boxes = b; el._dirty = true; fill(); };
  const show = (frame) => {
    // framed in the 3D view's part this window leaves free
    const fr = $("#sbFrame").getBoundingClientRect(), wr = win.getBoundingClientRect();
    sb()?.__sbColBoxEdit?.(name, on.checked ? el._boxes : null, changed, frame ? { from: wr.right - fr.left, to: fr.width } : null);
  };
  on.onchange = () => {
    on.nextElementSibling.textContent = on.checked ? "Shown in the 3D view, drag a face" : "Off";
    list.hidden = !on.checked;
    if (on.checked) {
      colEditEnd = () => sb()?.__sbColBoxEdit?.(null);
      fill();
      // over the builder's list, not the 3D view the box is dragged in
      // (a window the user placed stays where it is)
      if (win.style.right !== "auto") {
        win.style.right = "auto";
        win.style.left = `${Math.round($("#dvMain").getBoundingClientRect().left) + 8}px`;
      }
    }
    show(on.checked);
  };
  list.addEventListener("input", e => {
    const inp = e.target.closest("input[data-cb]");
    const v = parseFloat(inp?.value);
    if (!inp || !isFinite(v) || (inp.dataset.cb === "scale" && v <= 0)) return;
    el._boxes[inp.dataset.solid][+inp.dataset.i][inp.dataset.cb][+inp.dataset.k] = v;
    el._dirty = true;
    show();
  });
  list.addEventListener("click", e => {
    if (!e.target.closest("[data-colbox-reset]")) return;
    const m = !(f.default && Object.keys(f.default).length) && sb()?.__sbModelBox?.(name);
    changed(JSON.parse(JSON.stringify(m ? { [m.solid]: [m.box] } : f.default)));
    show();
  });
  win.addEventListener("closed", endColEdit, { once: true });
}

// After a Settings save. Connection + I/O keys: the builder never writes
// them, so its copy is still current. Rail / critical: the builder writes
// those too and would save its old values back — it must reload first
// (baseSig stays old, so a Save before that is refused with a 409).
function paramsSaved(r) {
  if (!(r.builder_keys || []).length) baseSig = r.scene_sig;
  else {
    banner(`Saved ${esc(r.builder_keys.join(", "))}. The Scene builder still shows the old value. Reload it before you move anything (its unsaved changes are dropped). <button class="btn btn-sm" id="sbReload">Reload the Scene builder</button>`);
    $("#sbReload")?.addEventListener("click", () => { banner(""); loadScene(); });
  }
  if (r.changed.length) loadInfo();
}

// I/O wiring: [[pin, value, wait], …] as rows of pin · 0/1 · wait (s).
const PINS = 16;
function ioRow([pin, val, wait] = [null, 1, 0.25]) {
  const pinOpts = `<option value="" ${pin == null ? "selected" : ""}>None</option>` +
    Array.from({ length: PINS }, (_, i) => `<option value="${i}" ${pin === i ? "selected" : ""}>Out ${i}</option>`).join("");
  const valOpts = ["", 0, 1].map(v => `<option value="${v}" ${(val ?? "") === v ? "selected" : ""}>${v === "" ? "None" : v ? "1 · on" : "0 · off"}</option>`).join("");
  return `<div class="dv-io-row">
    <select class="input" data-io="pin" aria-label="Output pin">${pinOpts}</select>
    <select class="input" data-io="val" aria-label="Value">${valOpts}</select>
    <input class="input" data-io="wait" inputmode="decimal" value="${esc(wait ?? 0)}" aria-label="Wait (s)"/><span class="muted dv-small">s</span>
    <button class="btn btn-icon" data-io-del title="Remove this step" aria-label="Remove this step"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
  </div>`;
}
function ioValue(el) {
  return [...el.querySelectorAll(".dv-io-row")].map(r => [
    r.querySelector('[data-io="pin"]').value, r.querySelector('[data-io="val"]').value, r.querySelector('[data-io="wait"]').value]);
}
document.addEventListener("click", e => {
  const del = e.target.closest("[data-io-del]");
  if (del) { const box = del.closest(".dv-io"); if (box.querySelectorAll(".dv-io-row").length > 1) del.closest(".dv-io-row").remove(); return; }
  const add = e.target.closest("[data-io-add]");
  if (add) add.insertAdjacentHTML("beforebegin", ioRow());
});

// The Settings windows' simulation switches: while the device's address
// field (as the server's params.missing_connection reads it — ip, else a
// USB port, else a serial number; a camera's vision server and serial or
// PoE ip) is empty in the window, a simulated device stays simulated. The
// server refuses it too; this says so before Save.
function simGate(w) {
  const val = (q) => (w.querySelector(q)?.value || "").trim();
  const gate = (box, why) => {
    if (!box) return;
    const lock = box.checked && !!why, label = box.closest("label");
    if (box.disabled !== lock) box.disabled = lock;
    const tip = lock ? `Can't switch to real: ${why}` : "";
    if (label && label.title !== tip) label.title = tip;
    let hint = label?.parentElement.querySelector(":scope > [data-simgate]");
    if (lock && !hint && label) {
      hint = document.createElement("div");
      hint.className = "hint"; hint.dataset.simgate = "";
      label.after(hint);
    }
    if (hint && !lock) hint.remove();
    else if (hint && hint.textContent !== `${why} before switching to real.`) hint.textContent = `${why} before switching to real.`;
  };
  const box = w.querySelector('.dv-win-body input[type="checkbox"][data-key="simulation"]');
  if (w.querySelector('[data-key="camera_cfg.server"]')) {
    const ipEl = w.querySelector('[data-key="camera_cfg.ip"]');
    const ipOk = ipEl && !ipEl.closest("[hidden]") && ipEl.value.trim();
    gate(box, !val('[data-key="camera_cfg.server"]') ? "Pick the vision server this camera is plugged into"
      : !val('[data-key="camera_cfg.serial_number"]') && !ipOk ? `Enter its serial number${ipEl ? " or IP address" : ""}` : "");
    gate(w.querySelector('input[type="checkbox"][data-key="srv.simulation"]'), w.querySelector("#cwSrvIp") && !val("#cwSrvIp") ? "Enter the vision server's IP address" : "");
    return;
  }
  const ip = w.querySelector('[data-key="ip"]'), port = w.querySelector('input[data-key="port"][list]'), sn = w.querySelector('[data-key="serial_number"]');
  gate(box, ip ? (ip.value.trim() ? "" : "Enter its IP address") : port ? (port.value.trim() ? "" : "Choose its USB port")
    : sn ? (sn.value.trim() ? "" : "Enter its serial number") : "");
}

function fieldHtml(f, portList = []) {
  const id = `f_${f.key.replace(/\W/g, "_")}`;
  const v = f.value ?? (f.group === "io" ? f.default ?? "" : "");
  let input;
  if (f.kind === "colbox") {
    input = colboxHtml(f, id);
  } else if (f.kind === "io") {
    const rows = Array.isArray(v) && v.length ? v : [[null, 1, 0.25]];
    input = `<div class="dv-io" id="${id}" data-key="${esc(f.key)}">
      <div class="dv-io-head muted dv-small"><span>Pin</span><span>Value</span><span>Wait</span></div>
      ${rows.map(ioRow).join("")}<button class="btn" data-io-add>+ Add a step</button></div>`;
  } else if (f.kind === "bool") {
    input = `<label class="switch"><input type="checkbox" id="${id}" data-key="${esc(f.key)}" ${f.value ? "checked" : ""}/>
      <span>${f.key === "simulation" ? (f.value ? "Simulated" : "Real device") : (f.value ? "On" : "Off")}</span></label>`;
  } else if (f.kind === "enum") {
    const opts = (f.options || []).slice();
    if (!opts.includes(v)) opts.unshift(v);          // unset ("") or a value the list does not know
    input = `<select class="input" id="${id}" data-key="${esc(f.key)}">${opts.map(o => `<option value="${esc(o)}" ${o === v ? "selected" : ""}>${esc(o || "None")}</option>`).join("")}</select>`;
  } else if (f.kind === "serial") {
    input = `<input class="input mono" id="${id}" data-key="${esc(f.key)}" list="${id}_l" value="${esc(v)}" placeholder="/dev/serial/by-id/…" spellcheck="false"/>
      <datalist id="${id}_l">${portList.map(p => `<option value="${esc(p.port)}">${esc(p.description)}</option>`).join("")}</datalist>`;
  } else {
    const num = f.kind === "int" || f.kind === "float";
    input = `<input class="input${num ? "" : " mono"}" id="${id}" data-key="${esc(f.key)}" value="${esc(v)}" ${num ? `inputmode="decimal"` : ""} spellcheck="false"/>`;
  }
  return `<div class="dv-field"><label for="${id}">${esc(f.label)}</label>${input}${f.hint ? `<div class="hint">${esc(f.hint)}</div>` : ""}</div>`;
}
document.addEventListener("change", e => {
  const el = e.target;
  if (el.matches?.(".switch input[data-key]")) {
    el.nextElementSibling.textContent = /(^|\.)simulation$/.test(el.dataset.key) ? (el.checked ? "Simulated" : "Real device") : (el.checked ? "On" : "Off");
  }
});

// ── 2 · Run ─────────────────────────────────────────────────────────
// The operator's screens (the project page's pendant view, ?hosted=1:
// what Open on the Projects page shows, before launch and while the
// project runs): Main, Parameters and Devices, its own tabs pressed from
// the bar's switch. Workflow: what the run does, in a few lines Dorna AI
// keeps (workflow.md). Recipes and Replay: the builder's panels.
const RUN_VIEWS = ["params", "project", "replay"];
const PTABS = ["params", "project"];                  // the pendant's own tabs
let rv = "params";
try { if (RUN_VIEWS.includes(localStorage.getItem("dv_rv"))) rv = localStorage.getItem("dv_rv"); } catch (_) {}
const pageUrl = () => `/orchestrator/workspace.html?name=${encodeURIComponent(PROJECT)}`;
const hmiUrl = () => `${pageUrl()}&pendant=1&hosted=1`;
const hmiDoc = () => { try { return $("#hmiFrame").contentDocument; } catch (_) { return null; } };

function loadHmi() {
  const f = $("#hmiFrame");
  if (!f.getAttribute("src")) f.src = hmiUrl();
}
function openRun() {
  loadHmi();
  loadAbout();
  setView(rv, true);
}
function setView(v, force = false) {
  if (!RUN_VIEWS.includes(v)) v = "project";
  if (v === rv && !force) return;
  rv = v;
  try { localStorage.setItem("dv_rv", v); } catch (_) {}
  $("#dvMain").dataset.rv = v;
  side = v === "replay" ? v : null;
  if (side) openScene();
  $$("#runSeg button").forEach(b => b.classList.toggle("on", b.dataset.rv === v));
  $("#runSel").value = v;
  if (PTABS.includes(v)) hmiDoc()?.querySelector(`.pendant-tab[data-ptab="${v}"]`)?.click();
  setCv();
  showWfMsg();
}
$$("#runSeg button").forEach(b => b.onclick = () => setView(b.dataset.rv));
// a portrait tablet: the same views as a dropdown (the switch doesn't fit)
$("#runSel").onchange = (e) => { setView(e.target.value); e.target.value = rv; };

// the screens show the project's screen files as they are: they reload by
// themselves when those change (the file check above), so no Reload button
function reloadHmi() { $("#hmiFrame").src = hmiUrl(); }
// The pendant changes its tab itself too (Parameters before launch, Main
// once launched): the switch follows it. Its View tab is Show 3D here.
function hmiSync() {
  const d = hmiDoc(), on = d?.querySelector(".pendant-tab.active")?.dataset.ptab;
  if (!on) return;
  if (!PTABS.includes(on)) { d.querySelector('.pendant-tab[data-ptab="project"]')?.click(); return; }
  if (!PTABS.includes(rv) || on === rv) return;
  if (tab === "run") return setView(on);
  rv = on;
  $$("#runSeg button").forEach(b => b.classList.toggle("on", b.dataset.rv === on));
  $("#runSel").value = on;
}
$("#hmiFrame").addEventListener("load", () => {
  const d = hmiDoc();
  const rail = d?.getElementById("pendantRail");
  if (rail) new MutationObserver(hmiSync).observe(rail, { subtree: true, attributes: true, attributeFilter: ["class"] });
  if (PTABS.includes(rv)) d?.querySelector(`.pendant-tab[data-ptab="${rv}"]`)?.click();
  // hosted, the HMI's messages go to its head row's line, hidden here: they show on this page's top bar
  watchLine(d?.getElementById("pendantHeadMsg"), (m) => { wfMsg = m; showWfMsg(); });
});

// Run ▸ Workflow: workflow.md, written by Dorna AI in the same turn as each
// change it makes to the workflow; out of date when the workflow's files
// changed after it (a change by hand). Update asks Dorna AI to write it again.
async function loadAbout() {
  const el = $("#runAbout");
  let d;
  try { d = await api("/workflow"); } catch (e) { d = { text: "", error: e.message }; }
  const stale = !!d.stale && !!d.text;
  const when = d.written ? window.DornaTime?.ago(d.written * 1000) || "" : "";
  el.innerHTML = `<div class="dv-sbx-head"><div class="section-label">Workflow</div><div class="spacer"></div>
      ${stale ? `<span class="pill warn" title="The workflow's files changed after this was written">Out of date</span>` : ""}
      <button class="btn" data-about-ask title="Dorna AI reads the workflow and writes this again">${d.text ? "Update" : "Write it"}</button></div>
    <div class="dv-about">
      ${d.error ? `<div class="dv-msg bad">${esc(d.error)}</div>`
        : d.text ? `<div class="dv-about-text">${mdHtml(d.text)}</div>
          <div class="dv-about-foot">Written by Dorna AI${when ? ` ${esc(when)}` : ""}. It writes this again each time it changes the workflow.</div>`
        : `<div class="dv-about-foot">No description yet. Dorna AI writes one (workflow.md) when it builds or changes the workflow.</div>`}
    </div>`;
  el.querySelector("[data-about-ask]").onclick = askAbout;
}
function askAbout() {
  const ai = window.aiChat;
  if (!ai) return toast("Dorna AI isn't available here", "warn");
  if (ai.busy) return toast("Dorna AI is busy. Ask again when it has finished.", "warn");
  ai.open();
  ai.send("Write workflow.md for this project again: what the run does, in a few short lines, from its actions (and phases).");
}
// workflow.md, plainly: headings, lists, paragraphs, **bold**, `code`
function mdHtml(md) {
  const inline = (t) => esc(t).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>");
  let html = "", list = null, para = [];
  const endPara = () => { if (para.length) { html += `<p>${inline(para.join(" "))}</p>`; para = []; } };
  const endList = () => { if (list) { html += `</${list}>`; list = null; } };
  for (const line of md.split("\n")) {
    const t = line.trim();
    let m;
    if (!t) { endPara(); endList(); continue; }
    if ((m = /^#{1,6}\s+(.*)/.exec(t))) { endPara(); endList(); html += `<h3>${inline(m[1])}</h3>`; continue; }
    if ((m = /^(?:[-*]|(\d+)[.)])\s+(.*)/.exec(t))) {
      endPara();
      const kind = m[1] ? "ol" : "ul";
      if (list !== kind) { endList(); html += kind === "ol" && m[1] !== "1" ? `<ol start="${m[1]}">` : `<${kind}>`; list = kind; }
      html += `<li>${inline(m[2])}</li>`;
      continue;
    }
    endList();
    para.push(t);
  }
  endPara(); endList();
  return html;
}

// The theme toggle is the host's: the embedded pages follow it.
addEventListener("storage", e => {
  if (e.key !== "orch_theme") return;
  for (const f of $$("iframe")) {
    try { f.contentDocument?.documentElement.setAttribute("data-theme", e.newValue || "light"); } catch (_) {}
  }
});

// ── Show 3D (Run, Calibration, Sandbox) ─────────────────────────────
// The page on the left, the 3D view on the right, until pressed again;
// remembered per tab. Calibration's is the builder's view following the
// real system; Run's and Sandbox's are the launched runtime's live view
// (the builder's view until it is launched).
const cvOn = {};
const CV_BTN = { run: "#runView", calibration: "#calView", sandbox: "#sbxView" };
const CV_TIP = {
  run: ["The bench in 3D beside the screen: the running project's live view once launched", "Close the 3D view; the screen takes the full width again"],
  calibration: ["The bench in 3D beside the calibration page, following the real system", "Close the 3D view; the calibration page takes the full width again"],
  sandbox: ["The bench in 3D beside the test's screen: the running test's live view once launched", "Close the 3D view; the test's screen takes the full width again"],
};
let liveSrc = "";
function setCv() {
  const main = $("#dvMain");
  const on = !!cvOn[tab] && !(tab === "run" && side);
  if (on) main.dataset.cv = "3d"; else delete main.dataset.cv;
  for (const [t, sel] of Object.entries(CV_BTN)) {
    const b = $(sel);
    if (!b) continue;
    const p = !!cvOn[t];
    b.setAttribute("aria-pressed", p);
    b.classList.toggle("btn-primary", p);
    b.querySelector("span").textContent = p ? "Hide 3D" : "Show 3D";
    b.title = CV_TIP[t][p ? 1 : 0];
  }
  const live = on && tab !== "calibration" ? liveUrl() : "";
  if (live) {
    main.dataset.live = "";
    if (liveSrc !== live) { liveSrc = live; $("#liveFrame").src = `${live}/?theme=${document.documentElement.getAttribute("data-theme") || "light"}`; }
  } else delete main.dataset.live;
  if (on && !live) openScene();
  syncFrame();
  liveTick();
}
for (const [t, sel] of Object.entries(CV_BTN)) {
  const b = $(sel);
  if (b) b.onclick = () => { cvOn[t] = !cvOn[t]; setCv(); };
}
// the launched runtime's viewer (Run: the project's; Sandbox: the running test's)
function liveUrl() {
  const port = tab === "sandbox" ? sbxPort() : isLaunched(status.state) && status._orch?.port;
  return port ? `http://${location.hostname}:${port}` : "";
}

// ── 4 · Calibration ─────────────────────────────────────────────────
function openCalibration() {
  const f = $("#calFrame");
  if (!f.src) f.src = `/dev/calibration.html?project=${encodeURIComponent(PROJECT)}`;
  else try { f.contentWindow.__calCheck?.(); } catch (_) {}   // the plan follows the files
}

// While Show 3D is on, the robot in it is the REAL robot: its joints read
// from the robot (the builder's IK worker, /scene-builder/api/robot_live)
// and posed in the builder ~4× a second. Off, or another tab: no polling.
let liveTimer = null, liveSeen = null;
function liveMsg(kind, text) {          // kind: "ok" | "warn" | "off" (the shared .pill)
  const el = $("#calLive");
  el.hidden = false;
  el.className = `pill ${kind}`;
  el.innerHTML = `<span class="dot"></span><span>${esc(text)}</span>`;
}
async function liveTick() {
  clearTimeout(liveTimer);
  if (tab !== "calibration" || !$("#dvMain").dataset.cv) {
    $("#calLive").hidden = true; liveSeen = null;
    builderWin()?.__sbOverlay?.("cal", null);          // the probe and block belong to the calibration's view only
    builderWin()?.__sbHide?.("cal", null);             // and so do its take-offs
    return;
  }
  const w = builderWin();
  if (w?.__setSolidPosesWorld && w.__projectBundle && w.__importBusy === false) {
    try {
      // A simulated calibration run open: its robot, not the (idle) real one.
      const run = await api("/calibration/run?after=999999999").catch(() => null);
      const simJ = run?.alive && run.sim && run.status?.joints;
      // the step's probe on the changer, its block on the point (calibration.html __calNow)
      const now = $("#calFrame").contentWindow?.__calNow?.() || {};
      const r = await fetch("/scene-builder/api/robot_live", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ joints: simJ || undefined, probe: now.probe || undefined, jig: now.jig || undefined }),
      }).then(x => x.json());
      if (r.ok) {
        w.__setSolidPosesWorld(r.core, r.solids);
        for (const [name, solids] of Object.entries(r.riders || {})) w.__setSolidPosesWorld(name, solids);   // the camera on the arm moves with it
        w.__sbOverlay?.("cal", r.overlay || null);
        w.__sbHide?.("cal", now.clear || null);          // the run's stations as calibrated: tools, racks, tubes off
        w.__sbJointsChip?.(r.joints);
        w.__markDirty?.();
        const src = simJ ? "sim" : "real";
        if (liveSeen !== src) liveMsg(simJ ? "sim" : "ok", simJ ? "Live: the simulated calibration run" : "Live: the real system");
        liveSeen = src;
      } else {
        liveMsg("warn", `Not live: ${r.error || "no answer"}`);
        liveSeen = false;
      }
    } catch (e) {
      liveMsg("warn", `Not live: ${e.message}`); liveSeen = false;
    }
  } else if (liveSeen === null) {
    liveMsg("off", "Loading the 3D view…");
  }
  liveTimer = setTimeout(liveTick, liveSeen === false ? 2000 : 250);
}

// The calibration page wrote the scene (the robot's simulation switch):
// the builder never writes that key, so its copy is still current.
window.__dvSceneWritten = (sig) => { if (sig) baseSig = sig; loadInfo(); };

// The calibration page's bench map: the builder's straight-down renders
// over the box it asks for — the bench (robot hidden) and the bare plates.
// Taken once the builder has imported the scene and its models stopped
// arriving — however long a big project takes on this unit (no time limit:
// a slow import is no reason for a map without its items). The page asks
// again when the count moves on (__dvMeshCount): models that came late.
const builderWin = () => $("#sbFrame").contentWindow;
window.__dvMeshCount = () => builderWin()?.__sbMeshCount?.() || 0;
window.__dvTopShot = async (b) => {
  openScene();
  for (;;) {
    const w = builderWin();
    if (w?.__sbTopShot && w.__projectBundle && w.__importBusy === false && await meshesSettled(w, 60000, 7)) {
      return { prod: w.__sbTopShot(b.x0, b.y0, b.x1, b.y1, "prod"), cal: w.__sbTopShot(b.x0, b.y0, b.x1, b.y1, "cal"),
               // the bench as calibrated: every station's take-offs off (a rack's tool, a hotel's rack and tubes)
               clear: w.__sbTopShot(b.x0, b.y0, b.x1, b.y1, "prod", b.clear || []),
               meshes: w.__sbMeshCount() };
    }
    await new Promise(r => setTimeout(r, 1500));
  }
};

// A part's Settings window on the Scene tab (the calibration page's rail offset).
window.__dvOpenSettings = (name) => { showTab("scene"); openParams(name, true); };

// ── the embedded pages' messages and run controls ───────────────────
// The project page (Workflow) and the builder (Scene) post their messages
// into their own top bars, hidden in here: the host's line carries them.
// What the project page asks or reports (a pause's question, an alarm,
// a device down) shows on every tab, with the way to it; the run
// controls of its sidebar are in the top bar wherever it isn't on screen.
function watchLine(line, onChange) {
  if (!line) return;
  const read = () => onChange(line.hidden ? null : {
    level: line.dataset.level || "info", urgent: line.classList.contains("urgent"),
    text: line.querySelector(".msg-first")?.textContent || "",
  });
  new MutationObserver(read).observe(line, { attributes: true, childList: true, subtree: true, characterData: true });
  read();
}

// The builder's messages: each card its stack makes (vendor/messages.js;
// stack and line are hidden in here) is posted here, then dropped there —
// an error there would otherwise stay on top of its line for good.
function relayBuilder(w) {
  const doc = w.document;
  const take = (card) => {
    const text = [card.querySelector(".msg-title")?.textContent, card.querySelector(".msg-text")?.textContent].filter(Boolean).join(". ");
    if (text) toast(text, card.dataset.level || "info");
    card.querySelector(".msg-x")?.click();
  };
  const watch = (stack) => {
    [...stack.children].forEach(take);
    new MutationObserver((ms) => ms.forEach(m => m.addedNodes.forEach(n => n.classList?.contains("msg-card") && take(n))))
      .observe(stack, { childList: true });
  };
  const stack = doc.getElementById("msgStack");
  if (stack) watch(stack);
  else {
    const mo = new MutationObserver(() => {
      const st = doc.getElementById("msgStack");
      if (st) { mo.disconnect(); watch(st); }
    });
    mo.observe(doc.body, { childList: true });
  }
  const ls = w.document.getElementById("sbLoadStatus");       // "Importing scene n/N"
  if (ls) new MutationObserver(() => {
    const t = ls.hidden || ls.style.display === "none" ? "" : ls.textContent.trim();
    // the builder shows it over its own 3D view (never in the top bar); done: back to Scene
    if (!t) { syncFrame(); setTimeout(sceneMark, 300); }       // a finished load puts the builder back on Scene: Recipes / Replay stay
  }).observe(ls, { attributes: true, attributeFilter: ["hidden", "style"], childList: true, subtree: true, characterData: true });
}

let wfMsg = null, wfKey = "";
// on the operator's screens: where the HMI's messages are said
const onRunScreen = () => tab === "run" && PTABS.includes(rv);
function goRunScreen() {
  if (tab !== "run") showTab("run");
  if (!PTABS.includes(rv)) setView("project");
}
// ── the bar's right end: Files, GitHub, the same on every tab ─
// The project page's own windows, opened here, over whichever tab is up.
$("#dvFiles").onclick = () => openFileBrowser({ wsName: PROJECT, mode: "browse", toast, title: `Files of ${PROJECT}` });
$("#dvGithub").onclick = () => openGithub(PROJECT);       // logged out: the dialog's 401 says so
// GitHub's dot while the project has changes not saved to GitHub (as on its card)
async function ghDot() {
  let s = null;
  try { s = (await apiFetch("/github_summary"))?.[PROJECT]; } catch (_) {}
  const b = $("#dvGithub"), what = !s?.unsaved ? "" : s.linked ? "changes not saved to GitHub" : "not on GitHub yet";
  b.classList.toggle("gh-unsaved", !!what);
  b.title = `GitHub: save versions, push, pull, restore${what ? `. Now: ${what}.` : ""}`;
}
window.addEventListener("github-changed", ghDot);

// ── Running the project: the bar's left end, on every tab ────────────
// Launch (the run's parameters first, when the project has any), then the
// run controls, as on the project page (workspace.js renderControls), on
// the Run tab's bar beside every view of it (the screens, Recipes, Replay).
// Park and Kill are hold-to-activate (wireCommand).
const cmdApi = () => `/workspace/${encodeURIComponent(runName())}/cmd`;
const sendCmd = (cmd, kwargs) => apiFetch(cmdApi(), { method: "POST", body: JSON.stringify(kwargs ? { cmd, kwargs } : { cmd }) });
let runKey = "";
function setLaunch(s) {
  const st = String(s || "").toUpperCase(), booting = isBooting(st) || status._orch?.boot?.phase === "starting";
  const up = isLaunched(st), parking = st === "PARKING", active = isRunning(st) || parking;
  const key = `${runName()}|${st}|${booting}|${!!status.replan}|${status.speed_ok ? Number(status.speed) || 1 : ""}`;
  if (key === runKey) return;
  runKey = key;
  const box = $("#dvRun");
  box.innerHTML = "";
  const add = (label, cmd, cls, opts = {}) => {
    const b = document.createElement("button");
    b.className = `btn ${cls || ""}`.trim();
    b.innerHTML = `<span class="dv-blbl">${esc(label)}</span>`;
    b.setAttribute("aria-label", label);
    if (opts.title) b.title = opts.title;
    if (opts.disabled) b.disabled = true;
    wireCommand(b, cmd, opts.run || (async () => { await sendCmd(cmd); await pollStatus(); }));
    box.appendChild(b);
    return b;
  };
  if (st === "UNKNOWN" || !runName()) return;
  if (booting) {
    box.innerHTML = `<span class="dv-run-note">Starting…</span>`;
    return;
  }
  if (!up) {
    const b = document.createElement("button");
    b.className = "btn btn-primary";
    b.innerHTML = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="5 3 19 12 5 21 5 3"/></svg><span class="dv-blbl">Launch</span>`;
    b.title = tab === "sandbox" ? "Launch the test: set its parameters, then it is ready to Start" : "Launch the project: set its run parameters, then it is ready to Start";
    b.setAttribute("aria-label", "Launch");
    b.onclick = launchFlow;
    box.appendChild(b);
    return;
  }
  add(isStarted(st) ? "Resume" : "Start", "start", "btn-primary", { disabled: !canStart(st), run: async () => {
    if (!await deviceFaultGate(runName(), isStarted(st) ? "Resume" : "Start")) return false;
    let kw;
    try { kw = (await apiFetch(`/workspace/${encodeURIComponent(runName())}/launch_config`)).kwargs_values; } catch (_) {}
    await sendCmd("start", kw && Object.keys(kw).length ? kw : undefined);
    await pollStatus();
  } });
  add("Pause", "pause", "", { disabled: !active });
  add("Park", "park", "btn-warn", { disabled: !active || parking });
  add("Replan", "replan", "", { disabled: !active, title: "Take items out of the run and plan again (its choice opens on the Main screen)", run: async () => {
    // the Replan choice is the HMI's: on its Main screen, press its own Replan
    goRunScreen();
    const rb = hmiDoc()?.getElementById("pendantReplan");
    rb && !rb.disabled ? rb.click() : toast("Replan isn't available right now", "warn");
    return false;
  } });
  // Sim speed: how fast a simulation run's time passes (motion, device timing,
  // waits). Only while everything is in sim; real hardware always runs at 1x.
  if (status.speed_ok) {
    const cur = Number(status.speed) || 1, sel = document.createElement("select");
    sel.className = "dv-speed";
    sel.title = "Simulation speed: how fast the run's time passes (not the arm's speed)";
    sel.setAttribute("aria-label", "Simulation speed");
    sel.innerHTML = SIM_SPEEDS.map((v) => `<option value="${v}"${v === cur ? " selected" : ""}>${v}x</option>`).join("");
    sel.onchange = async () => {
      sel.disabled = true;
      try { await apiFetch(cmdApi(), { method: "POST", body: JSON.stringify({ cmd: "speed", speed: Number(sel.value) }) }); }
      catch (e) { toast(`Speed: ${e.message || e}`, "bad"); }
      runKey = "";
      await pollStatus();
    };
    box.appendChild(sel);
  }
  add("Kill", "kill", "btn-danger", { title: "Stop the run and close the project's program (hold)" });
}
const SIM_SPEEDS = [0.25, 0.5, 1, 2, 4, 8, 16];

// Launch: the scene saved first if it has edits, then the run's parameters (the
// project's own setup screen or the form from launch.yaml) over the page, then
// launch. A project with no parameters launches straight away.
let launchOv = null;
async function launchFlow() {
  if (sceneUnsaved() && !(await saveScene(true))) return;   // the scene saves itself; Launch makes sure
  const who = runName();
  let cfg;
  try { cfg = await apiFetch(`/workspace/${encodeURIComponent(who)}/launch_config`); }
  catch (e) { toast(`Couldn't read the run's parameters: ${e.message || e}`, "bad"); return; }
  const schema = cfg.kwargs_schema || {};
  const hasParams = !!schema._setup || Object.keys(schema).some((k) => !k.startsWith("_"));
  const devs = who === PROJECT ? (info?.components || []).filter(c => c.device) : [];
  if (!hasParams && !devs.length) return doLaunch(null, who);
  if (!launchOv) {
    launchOv = document.createElement("div");
    launchOv.className = "modal-overlay";
    launchOv.innerHTML = `<div class="modal dv-launch" role="dialog" aria-modal="true" aria-labelledby="dvLaunchTitle">
        <div class="modal-head"><h3 id="dvLaunchTitle"></h3>
          <button class="btn btn-ghost btn-icon" data-close title="Close" aria-label="Close"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button></div>
        <div class="modal-body"><div class="hint" id="dvLaunchHint"></div>
          <div class="kwargs-form" id="dvLaunchForm"></div>
          <div class="dv-launch-devs" id="dvLaunchDevs"></div></div>
        <div class="modal-foot"><button class="btn" data-close>Cancel</button><div class="spacer"></div>
          <button class="btn" id="dvLaunchReset">Reset all</button><button class="btn btn-primary" id="dvLaunchGo">Set &amp; Launch</button></div></div>`;
    document.body.appendChild(launchOv);
    const shut = () => launchOv.classList.remove("show");
    launchOv.addEventListener("click", (e) => { if (e.target === launchOv || e.target.closest("[data-close]")) shut(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && launchOv.classList.contains("show")) shut(); });
  }
  const form = $("#dvLaunchForm");
  $("#dvLaunchTitle").textContent = `Launch ${who === PROJECT ? info?.title || PROJECT : sbxTest()?.title || who}`;
  form._kwargsSig = null;
  form.hidden = !hasParams;
  $("#dvLaunchReset").hidden = !hasParams;
  $("#dvLaunchHint").textContent = hasParams
    ? "Set the run's parameters and pick which devices are simulated. Set & Launch saves them and launches; then Start begins the run."
    : "Pick which devices are simulated. Launch saves it and launches; then Start begins the run.";
  if (hasParams) renderKwargsForm(form, schema, cfg.kwargs_values || {}, false, who);
  renderLaunchDevs(devs);
  $("#dvLaunchReset").onclick = () => { form._kwargsSig = null; renderKwargsForm(form, schema, {}, false, who); };
  const go = $("#dvLaunchGo");
  go.onclick = async () => {
    const errs = hasParams ? validateKwargsForm(form, schema) : [];
    if (errs.length) { toast(errs[0].key ? `${errs[0].message} (${errs[0].key})` : errs[0].message, "bad"); return; }
    const vals = hasParams ? readKwargsForm(form) : null;
    go.disabled = true; go.textContent = "Launching…"; form.inert = true;
    try {
      if (await doLaunch(vals, who)) launchOv.classList.remove("show");
    } finally { go.disabled = false; go.textContent = hasParams ? "Set & Launch" : "Launch"; form.inert = false; }
  };
  go.textContent = hasParams ? "Set & Launch" : "Launch";
  launchOv.classList.add("show");
}
// the Launch window's devices: each simulated or real, saved to the project's scene
function renderLaunchDevs(devs) {
  const box = $("#dvLaunchDevs");
  box.hidden = !devs.length;
  box.innerHTML = devs.length ? `<div class="section-label">Devices</div>` + devs.map(c => {
    const why = c.simulation && c.no_connection?.text;
    return `<div class="dv-launch-dev"><span class="sb">${esc(c.name)}</span>
      ${why ? `<button class="btn" data-launch-conn="${esc(c.name)}" title="${esc(why)}">Set connection</button>` : ""}
      <label class="switch" title="${esc(why ? `Can't switch to real: ${why}` : "Simulation, saved to the project's scene")}"><span>${c.simulation ? "Sim" : "Real"}</span>
        <input type="checkbox" data-launch-sim="${esc(c.name)}" ${c.simulation ? "checked" : ""} ${why ? "disabled" : ""} aria-label="Simulate ${esc(c.name)}"/></label></div>`;
  }).join("") : "";
  box.querySelectorAll("[data-launch-sim]").forEach(inp => inp.onchange = async () => {
    const id = inp.dataset.launchSim, on = inp.checked;
    inp.disabled = true;
    try {
      const r = await post("/simulation", { components: [id], on });
      if (r && r.ok === false) throw new Error(r.error || Object.values(r.errors || {}).join("; "));
      const c = info.components.find(x => x.name === id);
      if (c) c.simulation = on;
      inp.previousElementSibling.textContent = on ? "Sim" : "Real";
    } catch (e) { inp.checked = !on; toast(`${id}: ${e.message || e}`, "bad"); }
    inp.disabled = false;
  });
  box.querySelectorAll("[data-launch-conn]").forEach(b => b.onclick = () => {
    launchOv.classList.remove("show");
    window.__dvOpenSettings?.(b.dataset.launchConn);
  });
}
// the HMI's Launch (hosted): the scene saved first, then launched with the
// parameters its Parameters screen set
window.__dvLaunch = async () => {
  if (sceneUnsaved() && !(await saveScene(true))) return false;
  return doLaunch(null, PROJECT);
};
async function doLaunch(vals, who = runName()) {
  try {
    if (vals) await apiFetch(`/workspace/${encodeURIComponent(who)}/kwargs`, { method: "POST", body: JSON.stringify({ kwargs_values: vals }) });
    await apiFetch(`/workspace/${encodeURIComponent(who)}/cmd`, { method: "POST", body: JSON.stringify({ cmd: "launch" }) });
    await pollStatus();
    return true;
  } catch (e) { toast(`Not launched: ${e.message || e}`, "bad"); return false; }
}

// The scene as last loaded or saved: Launch asks first when the builder holds edits not saved.
// (sceneSnap is declared at the top: loadScene clears it)
function sceneNow() {
  try {
    const w = $("#sbFrame").contentWindow;
    if (!w?.__sbConfigByFile || !w.__projectBundle || w.__importBusy !== false) return null;
    return JSON.stringify(w.__sbConfigByFile());
  } catch (_) { return null; }
}
const sceneMark = () => { sceneSnap = sceneNow(); sceneDot(); };
function sceneUnsaved() { const n = sceneNow(); return n != null && sceneSnap != null && n !== sceneSnap; }
function sceneDot() {
  if (sceneSnap == null) sceneSnap = sceneNow();      // loaded since: that is the saved scene
}
setInterval(() => { if (tab === "scene" && !document.hidden) sceneDot(); }, 2000);

function showWfMsg() {
  const here = onRunScreen();
  const m = wfMsg && (here || wfMsg.urgent || wfMsg.level === "warn") ? wfMsg : null;
  $('#dvRail [data-tab="run"]').classList.toggle("attn", !!m && !here);
  const k = m ? `${here}|${m.level}|${m.text}` : "";
  if (k === wfKey) return;
  wfKey = k;
  if (!k) return unnotify("wf");
  notify({ id: "wf", level: m.level, label: "Run", text: m.text,
           actions: here ? [] : [{ label: "Open Run", primary: true, wire: (b) => { b.onclick = () => { unnotify("wf"); goRunScreen(); }; } }] });
}

// Tools: the bench's other programs, as the old start page linked them —
// Jupyter here; Dorna Lab at the robot's address (the scene's, else the
// bench subnet's .10); the vision server a camera names (else .40).
function setTools() {
  const h = location.hostname, net = /^(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}$/.exec(h)?.[1];
  const field = (c, k) => c?.settings?.fields.find(f => f.key === k)?.value;
  const robot = info?.components.find(c => c.kind === "robot");
  // the vision Pi a camera names (its server's address), else the bench's .40
  const servers = (info?.components || []).filter(c => c.type === "vision_server" && field(c, "ip"));
  const used = info?.components.find(c => c.camera && servers.some(v => v.name === field(c, "camera_cfg.server")));
  const srv = used ? servers.find(v => v.name === field(used, "camera_cfg.server")) : servers[0];
  const link = (id, url, why) => {
    const a = $(id);
    if (url) { a.href = url; a.removeAttribute("aria-disabled"); a.title = url; }
    else { a.removeAttribute("href"); a.setAttribute("aria-disabled", "true"); a.title = why; }
  };
  link("#toolJupyter", `http://${h}:8888/doc/workspaces/auto`);
  const lab = field(robot, "ip") || (net && `${net}.10`);
  link("#toolLab", lab && `http://${lab}/`, "Set the system's IP address in its Settings (Scene)");
  link("#toolVision", srv ? `http://${field(srv, "ip")}:${field(srv, "port") || 80}/playground` : net && `http://${net}.40/`,
       "No vision server: add a vision_server component and set its IP address (Scene)");
}
document.addEventListener("click", (e) => { if (!e.target.closest("#sbTools")) $("#sbTools").open = false; });

// ── project + status ────────────────────────────────────────────────
async function loadInfo() {
  info = await api("/info");
  $("#dvProject").textContent = info.title || info.name;
  document.title = `${info.name} · Developer mode`;
  if (info.scene_error) banner(`The scene does not load: ${esc(info.scene_error)}`, true);
  schemas.clear();
  for (const c of info.components) if (c.settings) schemas.set(c.name, c.settings);
  pushMenus();
  setTools();
  noConnection();
}

window.__dvInfoChanged = () => loadInfo();

// Real devices (simulation off) with nothing to reach them by: one card
// on the top bar, naming them, with the first one's Settings a click away.
function noConnection() {
  try { $("#hmiFrame").contentWindow.__wfSimReload?.(); } catch (_) {}
  const bad = info.components.filter(c => c.no_connection);
  if (!bad.length) return unnotify("noconn");
  const one = bad[0];
  notify({ id: "noconn", level: "bad", label: "Devices",
           title: bad.length === 1 ? `${one.name} has no connection set` : `${bad.length} devices have no connection set`,
           text: bad.map(c => `${c.name}: ${c.no_connection.text}`).join(" "),
           actions: [{ label: `Open ${one.name}'s Settings`, primary: true,
                       wire: (b) => { b.onclick = () => window.__dvOpenSettings(one.name); } }] });
}

async function pollStatus() {
  const who = runName();
  if (!who) { status = {}; setLaunch("UNKNOWN"); return; }
  let st;
  try { st = await apiFetch(`/workspace/${encodeURIComponent(who)}/status`); }
  catch (_) { st = { state: "UNKNOWN" }; }
  if (who !== runName()) return;                 // another tab or test was picked meanwhile
  status = st;
  const s = status.state || "NOT_LAUNCHED";
  const pill = $("#dvState");
  pill.hidden = !isLaunched(s);                // "Not launched" says nothing worth a place on the bar
  pill.className = `pill ${stateVariant(s)}`;
  pill.title = stateLabel(s);                 // a narrow bar shows the dot only
  pill.innerHTML = `<span class="dot ${stateVariant(s)}"></span><span>${esc(stateLabel(s))}</span>`;
  setLaunch(s);
  // launched or not: Run's Show 3D is the live view or the builder's
  const lk = `${isLaunched(s)}:${status._orch?.port || ""}`;
  if (lk !== liveKey) { liveKey = lk; if (cvOn[tab]) setCv(); if (tab === "sandbox") renderTests(); }
}
let liveKey = "";

async function boot() {
  if (!PROJECT) {
    banner(`No project named. <a href="/">Pick one on the Projects page</a>.`, true);
    return;
  }
  try {
    await loadInfo();
  } catch (e) {
    banner(`${esc(e.message)}. <a href="/">back to projects</a>`, true);
    return;
  }
  await pollStatus();
  setInterval(pollStatus, 2000);
  ghDot();
  setInterval(ghDot, 30000);
  loadHmi();
  if (!goHash()) {
    let t = null;
    try { t = localStorage.getItem("dv_tab"); } catch (_) {}
    showTab(t);
  }
}
// #scene / #run / #calibration / #sandbox, and #run-<view> (a view of Run:
// run-params, run-project, run-replay; scene-recipes): also when the
// address changes on an open page (Dorna AI's open_page while the person is here)
function goHash() {
  const [t, v] = location.hash.slice(1).split("-");
  if (!TABS.includes(t)) return false;
  if (t === "run" && v) { rv = RUN_VIEWS.includes(v) ? v : rv; }
  if (t === "scene") { scv = v === "recipes" ? "recipes" : "scene"; $$("#sceneSeg button").forEach(b => b.classList.toggle("on", b.dataset.scv === scv)); }
  showTab(t);
  return true;
}
addEventListener("hashchange", goHash);
boot();

// ── the bar fits by measuring, not by a fixed width ──────────────────
// Each step (dev.css data-fit) gives a little room: the long words, the state
// pill's word, the words of Tools/Files/GitHub, of Launch/Reload/Open,
// the tabs' padding. Only the steps needed are taken; the project's name
// shortens only when the bar is full even then.
const FIT_STEPS = 7;
let fitQueued = false;
function fitBar() {
  fitQueued = false;
  const bar = $("#dvBar");
  if (!bar || !bar.clientWidth) return;
  bar.classList.add("dv-measure");
  const pr = parseFloat(getComputedStyle(bar).paddingRight) || 0;
  const need = () => {                 // the content's own width (fractions too), the spacer closed
    const b = bar.getBoundingClientRect(), last = [...bar.children].filter((c) => c.offsetParent).pop();
    return last ? last.getBoundingClientRect().right + pr - b.left <= b.width : true;
  };
  let lv = 0;
  for (; lv <= FIT_STEPS; lv++) {
    bar.dataset.fit = Array.from({ length: lv }, (_, i) => String(i + 1)).join(" ");
    if (need()) break;
  }
  bar.classList.remove("dv-measure");
}
function queueFit() { if (!fitQueued) { fitQueued = true; requestAnimationFrame(fitBar); } }
{
  const bar = $("#dvBar");
  new ResizeObserver(queueFit).observe(bar);
  new MutationObserver((ms) => { if (ms.some((m) => m.target !== bar)) queueFit(); })
    .observe(bar, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["hidden", "class"] });
  new MutationObserver(queueFit).observe($("#dvMain"), { attributes: true, attributeFilter: ["data-tab", "data-rv"] });
  document.fonts?.ready?.then(queueFit);
}

// ── 4 · Sandbox ─────────────────────────────────────────────────────
// The project's tests (sandbox/<slug>/, devmode/sandbox.py): each a small
// workflow of its own on the project's scene, recipes and calibration,
// with its own screen. The list on the left (newest change first), the
// test picked on the right, its screen as Run shows the project's; the
// bar's run controls run the test picked. One of the project and its
// tests runs at a time (the orchestrator refuses a second launch).
let sbxTests = [], sbxSel = null;
try { sbxSel = localStorage.getItem(`dv_sbx::${PROJECT}`) || null; } catch (_) {}
const sbxTest = () => sbxTests.find(t => t.slug === sbxSel) || null;
const sbxDoc = () => { try { return $("#sbxFrame").contentDocument; } catch (_) { return null; } };
// the workspace the bar's run controls drive: the test picked on Sandbox, else the project
const runName = () => tab === "sandbox" ? sbxTest()?.name || "" : PROJECT;
function sbxPort() {
  const t = sbxTest();
  return t && isLaunched(status.state) && status._orch?.port;
}

async function loadTests() {
  try { sbxTests = (await api("/sandboxes")).tests || []; }
  catch (e) { sbxTests = []; banner(`Sandbox: ${esc(e.message)}`, true); }
  if (sbxSel && !sbxTest()) sbxSel = null;
  if (!sbxSel && sbxTests.length) sbxSel = sbxTests[0].slug;
  renderTests();
}
function renderTests() {
  const ago = (t) => t ? window.DornaTime?.ago(t * 1000) || "" : "";
  $("#sbxList").innerHTML = sbxTests.map(t => {
    const on = t.slug === sbxSel, live = t.name === runName() && isLaunched(status.state) || t.launched;
    return `<div class="dv-item${on ? " sel" : ""}" role="tab" tabindex="0" aria-selected="${on}" data-sbx="${esc(t.slug)}">
      <span class="dot${live ? " ok" : ""}" title="${live ? "Launched" : "Not launched"}"></span>
      <div class="dv-it"><div class="nm">${esc(t.title)}</div><div class="sb" title="${esc(t.line)}">${esc(t.line || "no description")}</div>
        <div class="sb">${esc(ago(t.updated) ? `changed ${ago(t.updated)}` : "")}</div></div></div>`;
  }).join("") || `<div class="dv-empty">No tests yet.</div>`;
  const t = sbxTest();
  $("#sbxEmpty").hidden = !!t;
  $("#sbxFrame").hidden = !t;
  $("#sbxEmpty").innerHTML = t ? "" : `<h3>${sbxTests.length ? "Pick a test" : "No tests yet"}</h3>
    <p>A test is a small workflow of its own on this project's scene and recipes, with its own screen: a pH reading by hand or with the system, a dispense, the decapper's turns. New test says what it should do; Dorna AI writes it.</p>`;
  const sim = $("#sbxSim");
  sim.disabled = !t;
  sim.checked = !!t?.simulation;
  $("#sbxSimSw span").textContent = t ? (t.simulation ? "Simulation" : "Real devices") : "Simulation";
  const src = t ? `${pageUrl().replace(/name=[^&]*/, `name=${encodeURIComponent(t.name)}`)}&pendant=1&hosted=1` : "";
  if (t && $("#sbxFrame").dataset.ws !== t.name) { $("#sbxFrame").dataset.ws = t.name; $("#sbxFrame").src = src; }
  setAiContext();
}
function openSandbox() {
  loadTests();
}
$("#sbxList").addEventListener("click", (e) => {
  const it = e.target.closest("[data-sbx]");
  if (!it || it.dataset.sbx === sbxSel) return;
  sbxSel = it.dataset.sbx;
  try { localStorage.setItem(`dv_sbx::${PROJECT}`, sbxSel); } catch (_) {}
  runKey = ""; status = {};
  renderTests();
  pollStatus();
});
$("#sbxList").addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.target.closest("[data-sbx]")?.click(); } });

// the test's Simulation switch: launch.yaml's simulation: all (every device simulated)
$("#sbxSim").onchange = async (e) => {
  const t = sbxTest(), on = e.target.checked;
  if (!t) return;
  e.target.disabled = true;
  try {
    const r = await post(`/sandboxes/${encodeURIComponent(t.slug)}/simulation`, { on });
    t.simulation = on;
    if (r.relaunch) toast("Saved. The launched test keeps the old setting until it is relaunched.", "info");
  } catch (err) { toast(`Simulation: ${err.message}`, "bad"); }
  renderTests();
};

// The test's screen: its Main screen only (its settings are set in the Launch window).
function sbxSync() {
  const d = sbxDoc(), on = d?.querySelector(".pendant-tab.active")?.dataset.ptab;
  if (!on) return;
  if (on !== "project") d.querySelector('.pendant-tab[data-ptab="project"]')?.click();
}
$("#sbxFrame").addEventListener("load", () => {
  const d = sbxDoc();
  const rail = d?.getElementById("pendantRail");
  if (rail) new MutationObserver(sbxSync).observe(rail, { subtree: true, attributes: true, attributeFilter: ["class"] });
  sbxSync();
  watchLine(d?.getElementById("pendantHeadMsg"), (m) => {
    if (!m || tab !== "sandbox") return unnotify("sbx");
    notify({ id: "sbx", level: m.level, label: sbxTest()?.title || "Test", text: m.text });
  });
});

// New test: what it should do, then Dorna AI writes it into a new test's folder.
let newOv = null;
$("#sbxNew").onclick = () => {
  if (!newOv) {
    newOv = document.createElement("div");
    newOv.className = "modal-overlay";
    newOv.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-labelledby="sbxNewTitle">
        <div class="modal-head"><h3 id="sbxNewTitle">New test</h3>
          <button class="btn btn-ghost btn-icon" data-close title="Close" aria-label="Close"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button></div>
        <div class="modal-body">
          <div class="dv-field"><label for="sbxNewName">Name</label><input class="input" id="sbxNewName" placeholder="Decapper turns" spellcheck="false"/></div>
          <div class="dv-field"><label for="sbxNewWhat">What should it do?</label><textarea class="input" id="sbxNewWhat" rows="4" placeholder="Decap and recap one tube with a turns setting on its screen, so I can try different turns"></textarea>
            <div class="hint">Dorna AI writes the test from this: its steps and its screen.</div></div>
        </div>
        <div class="modal-foot"><button class="btn" data-close>Cancel</button><div class="spacer"></div>
          <button class="btn btn-primary" id="sbxNewGo">Make the test</button></div></div>`;
    document.body.appendChild(newOv);
    const shut = () => newOv.classList.remove("show");
    newOv.addEventListener("click", (e) => { if (e.target === newOv || e.target.closest("[data-close]")) shut(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && newOv.classList.contains("show")) shut(); });
    $("#sbxNewGo").onclick = async () => {
      const title = $("#sbxNewName").value.trim(), what = $("#sbxNewWhat").value.trim();
      if (!title) { toast("Name the test", "bad"); $("#sbxNewName").focus(); return; }
      const go = $("#sbxNewGo");
      go.disabled = true;
      try {
        const r = await post("/sandboxes", { title, line: what.split(/[.\n]/)[0].slice(0, 120) });
        sbxTests = r.tests || [];
        sbxSel = r.slug;
        try { localStorage.setItem(`dv_sbx::${PROJECT}`, sbxSel); } catch (_) {}
        renderTests();
        shut();
        $("#sbxNewName").value = ""; $("#sbxNewWhat").value = "";
        const ai = window.aiChat;
        if (what && ai && !ai.busy) {
          ai.open();
          ai.send(`Write the sandbox test sandbox/${r.slug}/ in this project (the template templates/sandbox.md): ${what}`);
        } else if (what) toast("The test's folder is made. Ask Dorna AI to write its steps when it is free.", "info");
      } catch (e) { toast(`Not made: ${e.message}`, "bad"); }
      finally { go.disabled = false; }
    };
  }
  newOv.classList.add("show");
  setTimeout(() => $("#sbxNewName").focus(), 50);
};
