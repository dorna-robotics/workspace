// A project's GitHub, from its card (dashboard.js): its private repository in
// Dorna's organization (<account>_<project>), reached with a key the account
// server hands out per push (gui/orchestrator/github.py, /orchestrator/api/workspace/<n>/github).
//
//   versions   the first goes to GitHub by itself; after that Save to GitHub
//              (a version and its push) when the person chooses; Pull;
//              Check looks for changes made elsewhere
//   history    the saved versions, one picked from a dropdown: Restore (versions.js)
//
// Who has the projects on github.com: Settings → Account → GitHub (the account's linked
// GitHub accounts, each can edit or can view); Dorna's team through the organization.
//
// Logged out: the dialog says to log in (the account button, top right).
import { esc, getToken, toast } from "./api.js";
import { versionHistory } from "./versions.js";

const X = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;
export const GIT_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="8" r="2.5"/><line x1="6" y1="8.5" x2="6" y2="15.5"/><path d="M18 10.5c0 4-6 3-11 5.5"/></svg>`;

let overlay, titleEl, body, foot;
let name = "", gh = null, busy = "", conflicts = null;

function build() {
  if (overlay) return;
  overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.id = "ghModalOverlay";
  overlay.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-labelledby="ghModalTitle">
      <div class="modal-head"><h3 id="ghModalTitle">GitHub</h3><div class="spacer"></div>
        <button class="btn btn-ghost btn-sm btn-icon" id="ghModalClose" title="Close" aria-label="Close">${X}</button></div>
      <div class="modal-body gh-body" id="ghModalBody"></div>
      <div class="modal-foot" id="ghModalFoot"></div></div>`;
  document.body.appendChild(overlay);
  titleEl = overlay.querySelector("#ghModalTitle");
  body = overlay.querySelector("#ghModalBody");
  foot = overlay.querySelector("#ghModalFoot");
  overlay.querySelector("#ghModalClose").addEventListener("click", close);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) close(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && overlay.classList.contains("show")) close(); });
}
// the cards' GitHub dots (dashboard.js) look again whenever the dialog closes
const close = () => { overlay.classList.remove("show"); window.dispatchEvent(new Event("github-changed")); };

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
function loggedOut() {
  titleEl.textContent = `GitHub — ${name}`;
  body.innerHTML = `<div class="ver-sub">Log in to use GitHub. Each project gets a private repository in your Dorna account: you save versions there when you choose.</div>`;
  buttons([["Close", "", close], ...(window.dornaAccount ? [["Log in", "btn-primary", () => { close(); window.dornaAccount.login(); }]] : [])]);
}
function failed(e, retry) {
  if (e.login) { loggedOut(); return; }
  body.innerHTML = warn(esc(String(e.message || e)), true);
  buttons([["Close", "", close], ["Try again", "btn-primary", retry]]);
}

function render() {
  const g = gh, n = (g.changes || []).length;
  titleEl.textContent = `GitHub — ${name}`;
  const link = g.url ? `<a href="${esc(g.url)}" target="_blank" rel="noopener" class="ext-link"><span>${esc(g.url.replace("https://github.com/", ""))}</span><svg class="ext-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg></a>` : "—";
  let line, act = "";
  if (g.github_error) line = `GitHub can't be reached: ${g.github_error}`;
  else if (!g.git) line = "Not on GitHub yet — its first version goes there by itself in a minute or so.";
  else if (g.behind) {
    line = `GitHub has ${plural(g.behind, "newer change")}, made outside this system. Nothing changes here until you pull.`;
    act = g.run_active
      ? `<button class="btn" disabled title="A run is in progress — pull after it finishes">Pull</button>`
      : `<button class="btn" data-gh="pull">${busy === "pull" ? "Pulling…" : "Pull"}</button>`;
    if (g.ahead || n) line += " This system has changes too — Dorna AI can combine both and push.";
  } else if (g.ahead || (!g.on_github && g.head)) {
    line = g.ahead ? `${plural(g.ahead, "version")} saved here, not on GitHub yet.` : "The last version isn't on GitHub yet.";
    act = `<button class="btn" data-gh="push">${busy === "push" ? "Pushing…" : "Push"}</button>`;
  } else line = g.head ? "GitHub has every saved version." : "Nothing saved yet.";
  const files = (fs) => fs.map((f) => `<span class="mono">${esc(f)}</span>`).join(", ");
  body.innerHTML = `
    <div class="gh-row"><span>${link}</span><button class="btn btn-ghost" data-gh="check" title="Look on GitHub for changes made outside this system">${busy === "check" ? "Checking…" : "Check"}</button></div>
    <div class="gh-row"><span>${n ? `${plural(n, "change")} not saved to GitHub.` : g.git ? "No changes since the last save." : "Nothing saved to GitHub yet."}</span>
      <button class="btn" data-gh="save"${n || !g.git ? "" : " disabled"}>Save to GitHub</button></div>
    <div class="gh-row"><span>${esc(line)}</span>${act}</div>
    ${(g.behind && (g.ahead || n)) || conflicts ? `<div class="gh-row gh-ask"><span>Changes made on different systems? Dorna AI brings GitHub's in, combines any edits that overlap (asking you where they truly disagree) and pushes — after you approve.</span><button class="btn" data-gh="ask">Ask Dorna AI</button></div>` : ""}
    ${g.behind && g.launched ? warn("The project is launched — after a pull it keeps the old files until you relaunch it.") : ""}
    ${conflicts ? warn(conflicts.unsaved
      ? `GitHub changed ${files(conflicts.files)}, which also ${conflicts.files.length === 1 ? "has" : "have"} unsaved changes here — nothing was changed. Save to GitHub, then pull again — or ask Dorna AI.`
      : `GitHub and this project changed the same lines in ${files(conflicts.files)} — nothing was changed. Ask Dorna AI to combine them, or edit one side so they agree and pull again.`, true) : ""}
    <div class="vh-hist" id="ghHist"></div>`;
  versionHistory(body.querySelector("#ghHist"), g.versions || [], { url: g.url, busy: busy.startsWith("restore:") ? busy.slice(8) : busy,
    blocked: g.run_active ? "A run is in progress — restore after it finishes." : "",
    changes: n, onRestore: (v) => act_("restore:" + v.rev, () => restore(v)) });
  const acts = { check: () => act_("check", () => load(true)), save, push: () => act_("push", push), pull: () => act_("pull", pull), ask };
  body.querySelectorAll("[data-gh]").forEach((b) => b.addEventListener("click", acts[b.dataset.gh]));
  buttons([["Close", "", close]]);
}
async function act_(what, fn) {
  if (busy) return;
  busy = what; render();
  try { await fn(); } catch (e) { toast(String(e.message || e), "bad"); } finally { busy = ""; await load(false); }
}
async function push() { await post({ cmd: "push" }); toast("Pushed to GitHub", "ok"); }
async function restore(v) {
  const r = await post({ cmd: "restore", rev: v.rev });
  conflicts = null;
  toast(r.push_error ? `Restored here as ${r.short}, but not on GitHub yet: ${r.push_error}`
    : `Restored ${r.restored}${r.launched ? " — relaunch the project to use it" : ""}`, r.push_error ? "bad" : "ok");
}
// hand it to the assistant (vendor/ai_chat.js takes "ask-ai"): it reconciles with
// project_conflicts + pull_project (resolved), each pull behind an Approve card
function ask() {
  const g = gh;
  const what = conflicts ? `the same lines were changed on both sides in ${conflicts.files.join(", ")}`
    : `GitHub has ${plural(g.behind, "newer change")} and this system has ${g.ahead ? plural(g.ahead, "saved version") + " not on GitHub" : ""}${g.ahead && (g.changes || []).length ? " and " : ""}${(g.changes || []).length ? plural(g.changes.length, "change") + " not saved to GitHub" : ""}`;
  window.dispatchEvent(new CustomEvent("ask-ai", { detail: { level: "warn", label: "GitHub",
    title: `${name} was changed on different systems`,
    text: `${what}. Bring GitHub's changes in, combine them with this system's (ask me where they truly disagree), then save and push.` } }));
}

async function pull() {
  const r = await post({ cmd: "pull" });
  conflicts = (r.conflicts || []).length ? { files: r.conflicts, unsaved: !!r.unsaved } : null;
  if (conflicts) { toast(r.unsaved ? "Not pulled: save your changes first" : "Not pulled: GitHub and this project changed the same lines", "bad"); return; }
  toast(r.pulled ? (r.merged ? "Pulled and merged — push the result" : "Pulled the changes from GitHub") : "Already up to date", "ok");
  if (r.bench?.length) toast("This system's own settings file was made (scene/bench.j2, simulation on) — put this system's addresses in it", "warn");
}
async function load(fetchIt) {
  if (fetchIt) waiting("Checking with GitHub…");
  try { gh = await api({}, `?fetch=${fetchIt ? 1 : 0}`); render(); }
  catch (e) { failed(e, () => load(true)); }
}
async function save() {
  let msg = "";
  try { msg = (await post({ cmd: "draft" })).message; } catch (e) { toast(String(e.message || e), "bad"); return; }
  if (!msg) { toast("Nothing changed since the last version", ""); return; }
  titleEl.textContent = `Save to GitHub — ${name}`;
  body.innerHTML = `<label class="ver-sub" for="ghMsg">What changed — written from the project's files; edit it as you like. The first line is its title.</label>
    <textarea class="input gh-msg" id="ghMsg" rows="8" spellcheck="true">${esc(msg)}</textarea>`;
  const submit = async () => {
    foot.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      const r = await post({ cmd: "save", message: body.querySelector("#ghMsg").value });
      toast(r.push_error ? `Saved here as ${r.short}, but not on GitHub yet: ${r.push_error}` : `Saved to GitHub (${r.short})`, r.push_error ? "bad" : "ok");
      conflicts = null;
      await load(!!r.push_error);
    } catch (e) { toast(String(e.message || e), "bad"); foot.querySelectorAll("button").forEach((b) => { b.disabled = false; }); }
  };
  buttons([["Cancel", "", render], ["Save to GitHub", "btn-primary", submit]]);
  setTimeout(() => body.querySelector("#ghMsg")?.focus(), 50);
}

export function openGitHub(project) {
  build();
  name = project; gh = null; conflicts = null; busy = "";
  titleEl.textContent = `GitHub — ${name}`;
  overlay.classList.add("show");
  if (window.dornaAccount && !window.dornaAccount.loggedIn) loggedOut();
  else load(true);
}
