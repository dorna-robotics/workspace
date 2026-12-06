// A project's GitHub, from its card (dashboard.js): its private repository in
// Dorna's organization (<account>_<project>), reached with a key the account
// server hands out per push (gui/orchestrator/github.py, /orchestrator/api/workspace/<n>/github).
//
//   versions   the first goes to GitHub by itself; after that Save to GitHub
//              (a version and its push) when the person chooses; Pull;
//              Check looks for changes made elsewhere
//   people     GitHub users invited to the repository (can view / can edit);
//              Dorna's team has every project through the organization
//
// Logged out: the dialog says to log in (the account button, top right).
import { esc, getToken, toast } from "./api.js";

const X = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;
export const GIT_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="8" r="2.5"/><line x1="6" y1="8.5" x2="6" y2="15.5"/><path d="M18 10.5c0 4-6 3-11 5.5"/></svg>`;

let overlay, titleEl, body, foot;
let name = "", gh = null, busy = "", conflicts = null, people = null;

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
const ago = (t) => {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
};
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
  body.innerHTML = `<div class="ver-sub">Log in to use GitHub. Each project gets a private repository in your Dorna account: you save versions there when you choose, and you can invite people to it.</div>`;
  buttons([["Close", "", close], ...(window.dornaAccount ? [["Log in", "btn-primary", () => { close(); window.dornaAccount.login(); }]] : [])]);
}
function failed(e, retry) {
  if (e.login) { loggedOut(); return; }
  body.innerHTML = warn(esc(String(e.message || e)), true);
  buttons([["Close", "", close], ["Try again", "btn-primary", retry]]);
}

// the versions saved by themselves read as what happened, not as their commit messages
// (github.py AUTO_TITLES; the old builder website's commits are by "AI Builder")
function verText(v) {
  const web = v.author === "AI Builder";
  const title = { "This robot's copy": "Saved automatically from this robot",
                  "First version": "First version, saved automatically",
                  "Version history starts": "Started on the Dorna website" }[v.title] || v.title;
  return { title, by: web ? "Dorna website" : v.author };
}

function render() {
  const g = gh, n = (g.changes || []).length;
  titleEl.textContent = `GitHub — ${name}`;
  const link = g.url ? `<a href="${esc(g.url)}" target="_blank" rel="noopener">${esc(g.url.replace("https://github.com/", ""))} ↗</a>` : "—";
  let line, act = "";
  if (g.github_error) line = `GitHub can't be reached: ${g.github_error}`;
  else if (!g.git) line = "Not on GitHub yet — its first version goes there by itself in a minute or so.";
  else if (g.behind) {
    line = `GitHub has ${plural(g.behind, "newer change")}, made outside this robot. Nothing changes here until you pull.`;
    act = g.run_active
      ? `<button class="btn btn-primary" disabled title="A run is in progress — pull after it finishes">Pull</button>`
      : `<button class="btn btn-primary" data-gh="pull">${busy === "pull" ? "Pulling…" : "Pull"}</button>`;
    if (g.ahead || n) line += " This robot has changes too — Dorna AI can combine both and push.";
  } else if (g.ahead || (!g.on_github && g.head)) {
    line = g.ahead ? `${plural(g.ahead, "version")} saved here, not on GitHub yet.` : "The last version isn't on GitHub yet.";
    act = `<button class="btn btn-primary" data-gh="push">${busy === "push" ? "Pushing…" : "Push"}</button>`;
  } else line = g.head ? "GitHub has every saved version." : "Nothing saved yet.";
  const vers = (g.versions || []).map((v, i) => { const t = verText(v); return `<li><b>${esc(t.title)}</b>${i === 0 ? ` <span class="pill">Latest</span>` : ""}<span class="ver-sub">${esc(t.by)} · ${ago(v.at)} · <span class="ver-hash">${esc(v.short)}</span></span></li>`; }).join("");
  const files = (fs) => fs.map((f) => `<span class="mono">${esc(f)}</span>`).join(", ");
  body.innerHTML = `
    <div class="gh-row"><span>${link}</span><button class="btn btn-ghost" data-gh="check" title="Look on GitHub for changes made outside this robot">${busy === "check" ? "Checking…" : "Check"}</button></div>
    <div class="gh-row"><span>${n ? `${plural(n, "change")} not saved to GitHub.` : g.git ? "No changes since the last save." : "Nothing saved to GitHub yet."}</span>
      <button class="btn${act ? "" : " btn-primary"}" data-gh="save"${n || !g.git ? "" : " disabled"}>Save to GitHub</button></div>
    <div class="gh-row"><span>${esc(line)}</span>${act}</div>
    ${(g.behind && (g.ahead || n)) || conflicts ? `<div class="gh-row gh-ask"><span>Changes made on different systems? Dorna AI brings GitHub's in, combines any edits that overlap (asking you where they truly disagree) and pushes — after you approve.</span><button class="btn" data-gh="ask">Ask Dorna AI</button></div>` : ""}
    ${g.behind && g.launched ? warn("The project is launched — after a pull it keeps the old files until you relaunch it.") : ""}
    ${conflicts ? warn(conflicts.unsaved
      ? `GitHub changed ${files(conflicts.files)}, which also ${conflicts.files.length === 1 ? "has" : "have"} unsaved changes here — nothing was changed. Save to GitHub, then pull again — or ask Dorna AI.`
      : `GitHub and this project changed the same lines in ${files(conflicts.files)} — nothing was changed. Ask Dorna AI to combine them, or edit one side so they agree and pull again.`, true) : ""}
    <div class="gh-row"><span>People you invite can open it on github.com.</span><button class="btn btn-ghost" data-gh="people">People…</button></div>
    ${vers ? `<div class="ver-label">Version history</div><ul class="gh-vers">${vers}</ul>` : ""}`;
  const acts = { check: () => act_("check", () => load(true)), save, push: () => act_("push", push), pull: () => act_("pull", pull), people: () => showPeople(true), ask };
  body.querySelectorAll("[data-gh]").forEach((b) => b.addEventListener("click", acts[b.dataset.gh]));
  buttons([["Close", "", close]]);
}
async function act_(what, fn) {
  if (busy) return;
  busy = what; render();
  try { await fn(); } catch (e) { toast(String(e.message || e), "bad"); } finally { busy = ""; await load(false); }
}
async function push() { await post({ cmd: "push" }); toast("Pushed to GitHub", "ok"); }
// hand it to the assistant (vendor/ai_chat.js takes "ask-ai"): it reconciles with
// project_conflicts + pull_project (resolved), each pull behind an Approve card
function ask() {
  const g = gh;
  const what = conflicts ? `the same lines were changed on both sides in ${conflicts.files.join(", ")}`
    : `GitHub has ${plural(g.behind, "newer change")} and this robot has ${g.ahead ? plural(g.ahead, "saved version") + " not on GitHub" : ""}${g.ahead && (g.changes || []).length ? " and " : ""}${(g.changes || []).length ? plural(g.changes.length, "change") + " not saved to GitHub" : ""}`;
  window.dispatchEvent(new CustomEvent("ask-ai", { detail: { level: "warn", label: "GitHub",
    title: `${name} was changed on different systems`,
    text: `${what}. Bring GitHub's changes in, combine them with this robot's (ask me where they truly disagree), then save and push.` } }));
}

async function pull() {
  const r = await post({ cmd: "pull" });
  conflicts = (r.conflicts || []).length ? { files: r.conflicts, unsaved: !!r.unsaved } : null;
  if (conflicts) { toast(r.unsaved ? "Not pulled: save your changes first" : "Not pulled: GitHub and this project changed the same lines", "bad"); return; }
  toast(r.pulled ? (r.merged ? "Pulled and merged — push the result" : "Pulled the changes from GitHub") : "Already up to date", "ok");
  if (r.bench?.length) toast("This robot's own settings file was made (scene/bench.j2, simulation on) — put this robot's addresses in it", "warn");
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

// People: GitHub users invited to this project's repository (the account
// server invites them with Dorna's GitHub App).
async function showPeople(reload) {
  titleEl.textContent = `GitHub access — ${name}`;
  if (reload || !people) {
    waiting("Asking GitHub who has it…");
    try { people = (await post({ cmd: "access" })).people || []; }
    catch (e) { failed(e, () => showPeople(true)); return; }
  }
  const rows = people.map((p) => `<li class="gh-person"><div><b>${esc(p.user)}</b>
        <div class="ver-sub">${p.can_edit ? "Can edit" : "Can view"}${p.invited ? " · invited, hasn't accepted yet" : ""}</div></div>
      <button class="btn btn-sm btn-ghost" data-rm="${esc(p.user)}">Remove</button></li>`).join("");
  body.innerHTML = `
    <div class="ver-sub">Invite someone by their GitHub username. GitHub emails them an invitation to this project's private repository; Dorna's team can always open it.</div>
    <form class="gh-invite" autocomplete="off">
      <div class="field"><label for="ghUser">GitHub username</label>
        <input class="input" id="ghUser" placeholder="e.g. octocat" spellcheck="false" autocapitalize="off"></div>
      <div class="field"><label for="ghPerm">Access</label>
        <select class="input" id="ghPerm"><option value="0">Can view</option><option value="1">Can edit</option></select></div>
      <button class="btn btn-primary" id="ghInvite" type="submit">Invite</button>
    </form>
    <div class="ver-label">People with access</div>
    ${rows ? `<ul class="gh-people">${rows}</ul>` : `<div class="ver-sub">No one outside Dorna's team yet.</div>`}`;
  const user = body.querySelector("#ghUser"), inv = body.querySelector("#ghInvite");
  const invite = async () => {
    const u = user.value.trim();
    if (!u) { user.focus(); return; }
    inv.disabled = true; inv.textContent = "Inviting…";
    try {
      people = (await post({ cmd: "grant", user: u, can_edit: body.querySelector("#ghPerm").value === "1" })).people || [];
      toast(`Invited ${u} — GitHub emails them`, "ok");
      showPeople(false);
    } catch (e) { toast(String(e.message || e), "bad"); inv.disabled = false; inv.textContent = "Invite"; }
  };
  body.querySelector(".gh-invite").addEventListener("submit", (e) => { e.preventDefault(); invite(); });
  body.querySelectorAll("[data-rm]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true; b.textContent = "Removing…";
    try {
      people = (await post({ cmd: "revoke", user: b.dataset.rm })).people || [];
      toast(`Removed ${b.dataset.rm}`, "ok");
      showPeople(false);
    } catch (e) { toast(String(e.message || e), "bad"); b.disabled = false; b.textContent = "Remove"; }
  }));
  buttons([["Back", "", () => (gh ? render() : load(false))]]);
  setTimeout(() => user.focus(), 50);
}

export function openGitHub(project) {
  build();
  name = project; gh = null; conflicts = null; people = null; busy = "";
  titleEl.textContent = `GitHub — ${name}`;
  overlay.classList.add("show");
  if (window.dornaAccount && !window.dornaAccount.loggedIn) loggedOut();
  else load(true);
}
