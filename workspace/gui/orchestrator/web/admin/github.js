// A project's GitHub: ONE dialog, opened from the project card (home.js) and
// Developer mode's bar (dev.js).
//
// Its private repository is in Dorna's organization (<account>_<project>), reached
// with a key the account server hands out per push (gui/orchestrator/github.py,
// /orchestrator/api/workspace/<n>/github).
//
//   rows       Repository + Check, Saved on this system + Save to GitHub,
//              On GitHub + Pull (Save to GitHub also uploads what is left), Imported from + Get latest (the project's
//              own origin: project_git.py via /workspace/<n>/version)
//   history    the saved versions, one picked from a dropdown: Restore (versions.js)
//
// Only the first version goes to GitHub by itself; everything after is a person
// pressing a button. Who has the projects on github.com: Settings > Account > GitHub.
// Logged out: the dialog says to log in; Imported from + Get latest still works.
import { esc, getToken, toast, apiFetch } from "./api.js";
import { versionHistory } from "./versions.js";

const X = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;
export const GIT_ICON = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="8" r="2.5"/><line x1="6" y1="8.5" x2="6" y2="15.5"/><path d="M18 10.5c0 4-6 3-11 5.5"/></svg>`;
const EXT = `<svg class="ext-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>`;

let overlay, titleEl, body, foot;
let name = "", gh = null, busy = "", conflicts = null, onClose = null;

// the rows (account.css .set-row) and the version history (style.css .vh-*, system.css .ver-*)
function css(href) {
  if ([...document.styleSheets].some((s) => (s.href || "").endsWith(href))
      || document.querySelector(`link[href="${href}"]`)) return;
  const l = document.createElement("link");
  l.rel = "stylesheet"; l.href = href;
  document.head.appendChild(l);
}

function build() {
  if (overlay) return;
  css("/vendor/account.css");
  css("/orchestrator/system.css");
  overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.id = "ghModalOverlay";
  overlay.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-labelledby="ghModalTitle">
      <div class="modal-head"><h3 id="ghModalTitle">GitHub</h3>
        <button class="btn btn-ghost btn-icon" data-close title="Close" aria-label="Close">${X}</button></div>
      <div class="modal-body gh-body" id="ghModalBody"></div>
      <div class="modal-foot" id="ghModalFoot"></div></div>`;
  document.body.appendChild(overlay);
  titleEl = overlay.querySelector("#ghModalTitle");
  body = overlay.querySelector("#ghModalBody");
  foot = overlay.querySelector("#ghModalFoot");
  overlay.querySelector("[data-close]").addEventListener("click", close);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) close(); });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !overlay.classList.contains("show")) return;
    // a Restore question on top, or the version list open: those close first
    if (document.querySelector(".confirm-overlay.show") || overlay.querySelector(".vh-dd.open")) return;
    e.stopImmediatePropagation();
    close();
  }, true);
}
// whoever shows a GitHub dot (the cards' buttons) looks again when the dialog closes
function close() {
  overlay.classList.remove("show");
  window.dispatchEvent(new Event("github-changed"));
  const f = onClose; onClose = null;
  f?.();
}

async function api(opts = {}, query = "") {
  const headers = {};
  const tok = getToken();
  if (tok) headers["X-Orch-Token"] = tok;
  if (opts.body) headers["Content-Type"] = "application/json";
  const res = await fetch(`/orchestrator/api/workspace/${encodeURIComponent(name)}/github${query}`, { ...opts, headers });
  const text = await res.text();
  let j = {};
  try { j = text ? JSON.parse(text) : {}; } catch { j = { error: text }; }
  if (res.status === 401) { const e = new Error("login required"); e.login = true; throw e; }
  if (!res.ok) throw new Error(j.error || `${res.status} ${res.statusText}`);
  return j;
}
const post = (b) => api({ method: "POST", body: JSON.stringify(b) });

const warn = (html, bad = false) => `<div class="ver-warn${bad ? " bad" : ""}"><span class="bang">!</span><div>${html}</div></div>`;
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
const msg = (e) => String(e?.message || e);
function buttons(list) {
  foot.innerHTML = "";
  for (const [label, cls, fn] of list) {
    const b = document.createElement("button");
    b.className = `btn ${cls}`.trim(); b.textContent = label;
    b.addEventListener("click", fn);
    foot.appendChild(b);
  }
}
function waiting(text) {
  body.innerHTML = `<div class="ver-busy">${esc(text)}</div>`;
  foot.querySelectorAll("button").forEach((b) => { b.disabled = true; });
}
const heading = () => { titleEl.textContent = `${name} on GitHub`; };
function loggedOut() {
  heading();
  body.innerHTML = `<div class="ver-sub">Log in to use GitHub. Each project gets a private repository in your Dorna account. Save versions, push them, and pull the changes made on the website or another system.</div>
    <div id="ghOrigin"></div>`;
  buttons(window.dornaAccount ? [["Log in", "btn-primary", () => { close(); window.dornaAccount.login(); }]] : []);
  // Without a login (an offline system), the repository it was imported from still works
  const at = name;
  apiFetch(`${verApi()}?fetch=0`).then((v) => {
    const box = body.querySelector("#ghOrigin");
    if (!box || at !== name || gh || !v?.git || !v.url || v.platform) return;
    box.innerHTML = `<div class="set-group">${row("Imported from", extLink(v.url), btn("latest", "Get latest", ` title="Bring in the newest version from the repository it was imported from"`))}</div>`;
    box.querySelector('[data-gh="latest"]').addEventListener("click", originLatest);
  }).catch(() => {});
}
// back from Get latest: the rows, or the log-in note when logged out
const back = () => (gh ? render() : loggedOut());
function failed(e, retry) {
  if (e.login) { loggedOut(); return; }
  body.innerHTML = warn(esc(msg(e)), true);
  buttons([["Check again", "btn-primary", retry]]);
}

// a repository as a link: owner/name and the open-outside icon (git@ and .git forms too)
export function extLink(u) {
  if (!u) return "None";
  const m = String(u).match(/github\.com[:/]([^/]+\/[^/]+?)(?:\.git)?\/?$/);
  const href = m ? `https://github.com/${m[1]}` : u, text = m ? m[1] : u;
  if (!/^https?:\/\//.test(href)) return `<span class="mono">${esc(text)}</span>`;
  return `<a href="${esc(href)}" target="_blank" rel="noopener" class="ext-link"><span>${esc(text)}</span>${EXT}</a>`;
}

// the same rows as Settings (account.css): a title, a line, its one button. The
// next thing to do is blue (Pull, else Save to GitHub); a button with nothing to
// do is off. Save to GitHub also uploads versions saved here but not on GitHub
// (a failed upload, a restore, a merge, Dorna AI's): with no new edits it only
// uploads them
const row = (t, d, b = "", cls = "") => `<div class="set-row${cls ? " " + cls : ""}"><div class="set-row-main"><div class="set-row-t">${t}</div><div class="set-row-d">${d}</div></div>${b}</div>`;
const btn = (act, label, extra = "", primary = false) => `<button class="btn${primary ? " btn-primary" : ""}" data-gh="${act}"${extra}>${esc(label)}</button>`;

function render() {
  const g = gh, n = (g.changes || []).length;
  heading();
  let line, act = "";
  if (g.github_error) line = `GitHub can't be reached: ${g.github_error}`;
  else if (!g.git) line = g.held ? "Not on GitHub yet. It goes there when you press Save to GitHub."
    : "Not on GitHub yet. Its first version goes there by itself in a minute or so.";
  else if (g.behind) {
    line = `GitHub has ${plural(g.behind, "newer change")}, made outside this system. Nothing changes here until you pull.`;
    act = g.run_active ? btn("pull", "Pull", ` disabled title="A run is in progress. Pull after it finishes."`)
      : btn("pull", busy === "pull" ? "Pulling…" : "Pull", "", true);
  } else if (unpushed()) {
    line = g.ahead ? `${plural(g.ahead, "version")} saved here, not on GitHub yet.` : "The last version isn't on GitHub yet.";
  } else line = g.head ? "GitHub has every saved version." : "Nothing saved yet.";
  const canSave = !!(n || !g.git || unpushed());
  const next = !act && canSave;             // nothing to pull: saving is the next step
  if (!act) act = btn("pull", "Pull", ` disabled title="Up to date"`);
  const saved = n ? `${plural(n, "change")} not saved to GitHub.` : g.git ? "No changes since the last save." : "Nothing saved to GitHub yet.";
  const files = (fs) => fs.map((f) => `<span class="mono">${esc(f)}</span>`).join(", ");
  const both = g.behind && (g.ahead || n);
  body.innerHTML = `
    <div class="set-group">
      ${row("Repository", extLink(g.url), btn("check", busy === "check" ? "Checking…" : "Check", ` title="Look on GitHub for changes made outside this system"`))}
      ${row("Saved on this system", esc(saved), btn("save", busy === "save" ? "Saving…" : "Save to GitHub", canSave ? "" : " disabled", next))}
      ${row("On GitHub", esc(line), act)}
      ${g.origin ? row("Imported from", extLink(g.origin), btn("latest", "Get latest", ` title="Bring in the newest version from the repository it was imported from"`)) : ""}
      ${both || conflicts ? row("Changed on two systems", "Dorna AI brings GitHub's changes in, combines the edits that overlap (asking you where they truly disagree) and pushes, after you approve.", btn("ask", "Ask Dorna AI"), "gh-ask") : ""}
    </div>
    ${both && !conflicts ? `<div class="ver-sub">Pull merges them with this project's own versions. Then Save to GitHub sends the result.</div>` : ""}
    ${g.behind && g.launched ? warn("The project is launched. After a pull it keeps the old files until you relaunch it.") : ""}
    ${conflicts ? warn(conflicts.unsaved
      ? `GitHub changed ${files(conflicts.files)}, which also ${conflicts.files.length === 1 ? "has" : "have"} unsaved changes here. Nothing was changed. Save to GitHub, then pull again, or ask Dorna AI.`
      : `GitHub and this project changed the same lines in ${files(conflicts.files)}. Nothing was changed. Ask Dorna AI to combine them, or edit one side so they agree and pull again.`, true) : ""}
    <div class="vh-hist" id="ghHist"></div>`;
  versionHistory(body.querySelector("#ghHist"), g.versions || [], { url: g.url,
    busy: busy.startsWith("restore:") ? busy.slice(8) : busy,
    blocked: g.run_active ? "A run is in progress. Restore after it finishes." : "",
    changes: n, onRestore: (v) => act_("restore:" + v.rev, () => restore(v)) });
  const acts = { check: () => act_("check", () => load(true)), save,
                 pull: () => act_("pull", pull), latest: originLatest, ask };
  body.querySelectorAll("[data-gh]").forEach((b) => b.addEventListener("click", acts[b.dataset.gh]));
  buttons([]);
}
async function act_(what, fn) {
  if (busy) return;
  busy = what; render();
  try { await fn(); } catch (e) { toast(msg(e), "bad"); } finally { busy = ""; await load(false); }
}
// versions saved on this system that GitHub doesn't have yet
const unpushed = () => !!(gh && gh.git && !gh.behind && (gh.ahead || (!gh.on_github && gh.head)));
async function push() { await post({ cmd: "push" }); toast("Saved to GitHub", "ok"); }
async function restore(v) {
  const r = await post({ cmd: "restore", rev: v.rev });
  conflicts = null;
  toast(r.push_error ? `Restored here as ${r.short}, but not on GitHub yet: ${r.push_error}`
    : `Restored ${r.restored}${r.launched ? ". Relaunch the project to use it." : ""}`, r.push_error ? "bad" : "ok");
}
async function pull() {
  const r = await post({ cmd: "pull" });
  conflicts = (r.conflicts || []).length ? { files: r.conflicts, unsaved: !!r.unsaved } : null;
  if (conflicts) { toast(r.unsaved ? "Not pulled: save your changes first" : "Not pulled: GitHub and this project changed the same lines", "bad"); return; }
  toast(r.pulled ? (r.merged ? "Pulled and merged with this project's versions. Save to GitHub to send the result." : "Pulled the changes from GitHub") : "Already up to date", "ok");
  if (r.bench?.length) toast("This system's own settings file was made (scene/bench.j2, simulation on). Put this system's addresses in it.", "warn");
}
// hand it to the assistant (vendor/ai_chat.js takes "ask-ai"): it reconciles with
// project_conflicts + pull_project (resolved), each pull behind an Approve card
function ask() {
  const g = gh, n = (g.changes || []).length;
  const what = conflicts ? `the same lines were changed on both sides in ${conflicts.files.join(", ")}`
    : `GitHub has ${plural(g.behind, "newer change")} and this system has ${[g.ahead && plural(g.ahead, "saved version") + " not on GitHub", n && plural(n, "change") + " not saved to GitHub"].filter(Boolean).join(" and ")}`;
  close();
  window.dispatchEvent(new CustomEvent("ask-ai", { detail: { level: "warn", label: "GitHub",
    title: `${name} was changed on different systems`,
    text: `${what}. Bring GitHub's changes in, combine them with this system's (ask me where they truly disagree), then save and push.` } }));
}
async function load(fetchIt) {
  if (fetchIt) waiting("Checking with GitHub…");
  try { gh = await api({}, `?fetch=${fetchIt ? 1 : 0}`); render(); }
  catch (e) { failed(e, () => load(true)); }
}
async function save() {
  // no new edits, only versions left behind: just upload them
  if (!(gh.changes || []).length && gh.git && unpushed()) return act_("save", push);
  let text = "";
  try { text = (await post({ cmd: "draft" })).message; } catch (e) { toast(msg(e), "bad"); return; }
  if (!text) { toast("Nothing changed since the last version", ""); return; }
  titleEl.textContent = `Save ${name} to GitHub`;
  body.innerHTML = `<label class="ver-sub" for="ghMsg">What changed, written from the project's files. Edit it as you like. The first line is its title.</label>
    <textarea class="input gh-msg" id="ghMsg" rows="8" spellcheck="true">${esc(text)}</textarea>`;
  const submit = async () => {
    foot.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      const r = await post({ cmd: "save", message: body.querySelector("#ghMsg").value });
      toast(r.push_error ? `Saved here as ${r.short}, but not on GitHub yet: ${r.push_error}` : `Saved to GitHub (${r.short})`, r.push_error ? "bad" : "ok");
      conflicts = null;
      await load(!!r.push_error);
    } catch (e) { toast(msg(e), "bad"); foot.querySelectorAll("button").forEach((b) => { b.disabled = false; }); }
  };
  buttons([["Cancel", "", render], ["Save to GitHub", "btn-primary", submit]]);
  setTimeout(() => body.querySelector("#ghMsg")?.focus(), 50);
}

// Get latest from the project's own origin (project_git.py via /workspace/<n>/version)
const verApi = () => `/workspace/${encodeURIComponent(name)}/version`;
const commit = (c) => c ? `<span class="ver-hash">${esc(c.hash)}</span> ${esc(c.subject)}` : "?";
async function originLatest() {
  waiting("Checking the repository it was imported from…");
  try {
    const v = await apiFetch(`${verApi()}?fetch=1`);
    if (v.reachable === false) {
      body.innerHTML = warn("This system cannot reach that repository. No read key, or no network.", true) + `<div class="ver-err">${esc(v.fetch_error)}</div>`;
      buttons([["Back", "", back]]);
      return;
    }
    confirmLatest(v);
  } catch (e) { body.innerHTML = warn(esc(msg(e)), true); buttons([["Back", "", back]]); }
}
function confirmLatest(v) {
  titleEl.textContent = `Get latest for ${name}`;
  const n = (v.changes || []).length;
  let html = `<div class="ver-sub">Branch <b>${esc(v.branch)}</b>: ${commit(v.head)} to ${commit(v.remote)}</div>`;
  if (!v.behind && !v.plan_error) html += `<div class="ver-sub">Already the latest from ${esc(v.url)}.</div>`;
  if (v.platform) html += warn("This project lives inside the Workspace installation's own repository. Get latest resets the whole installation.", true);
  if (v.run_active) html += warn("A run is active. Updating the code under it can crash the run.", true);
  else if (v.launched) html += warn("The project is launched. It keeps the old code until you relaunch it.");
  if (n) html += warn(`${plural(n, "change")} not saved yet. They are set aside first (git stash).`);
  if (v.ahead) html += warn(`${plural(v.ahead, "local version")} not in that repository. They are kept on the branch <span class="mono">backup/${esc(v.stamp)}</span>.`);
  if (v.plan_error) html += warn(`Cannot update: ${esc(v.plan_error)}`, true);
  else html += `<div class="ver-label">Will run, in this order</div><ul class="ver-cmds sh">${v.plan.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>`;
  body.innerHTML = html;
  const risky = v.platform || v.run_active || v.launched || n || v.ahead;
  buttons([["Cancel", "", back], ...(v.plan_error ? [] : [["Get latest", risky ? "btn-warn" : "btn-primary", () => runLatest(v)]])]);
}
async function runLatest(v) {
  waiting("Getting the latest…");
  try {
    const r = await apiFetch(verApi(), { method: "POST", body: JSON.stringify({ confirmed: v.plan, stamp: v.stamp }) });
    let html = `<div class="ver-ok"><span class="tick">✓</span><div>Updated ${commit(r.from)} to ${commit(r.to)}</div></div>`;
    if (r.launched) html += warn("Relaunch the project to use the new code.");
    body.innerHTML = html;
  } catch (e) {
    body.innerHTML = warn("Get latest failed. Nothing after the failing step ran.", true) + `<div class="ver-err">${esc(msg(e))}</div>`;
  }
  buttons([["Back", "btn-primary", () => load(true)]]);
}

// opts: {loggedIn (false: straight to the log-in note), onClose()}
export function openGithub(project, opts = {}) {
  build();
  name = project; gh = null; conflicts = null; busy = ""; onClose = opts.onClose || null;
  heading();
  buttons([]);
  overlay.classList.add("show");
  if (opts.loggedIn === false) loggedOut();
  else load(true);
  setTimeout(() => overlay.querySelector("[data-close]")?.focus(), 50);
}
