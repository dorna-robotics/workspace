// system.js — the System page: this unit, and its `upgrade`.
//
// NOTHING HERE NAMES A PART. The parts, their labels, folders and
// branches come from the upgrade's own record (system.py RECORD, written
// by each part of the upgrade repo); the progress steps come from the
// `==> <part>` lines the upgrade prints. A part added to the upgrade shows
// here on its own.
//
// Four views, each opened by one head row (its mark, what is so, what to do):
// the UNIT (what is installed, how each part compares with what the upgrade
// installs), the CONFIRM (every risk a
// warning, the exact command), the PROGRESS (the steps, the live log —
// followed through the orchestrator's restart and the reboot), and the
// RESULT (the record of the run: finished or stopped, each part's commit
// before and now). Nothing is greyed out for the bench's state; the
// server refuses only "not installed" and "already running".

import { apiFetch, esc, toast } from "./api.js";

const $ = id => document.getElementById(id);
// Where it draws: the System page's #sys, or Settings' Updates tab (mount()).
let host = $("sys");
// inside the panel only: the System page and the Updates tab can both be open
const q = id => host && host.querySelector("#" + id);
// This browser started an upgrade: {started_at, before: {part: {ref, hash}}} —
// kept across the restart and the reboot, cleared at the result.
const KEY = "system_upgrade";

let S = null;            // the last /system state
let run = null;          // the upgrade being followed
let pollTimer = null;

const warn = (html, bad = false) =>
  `<div class="ver-warn${bad ? " bad" : ""}"><span class="bang">!</span><div>${html}</div></div>`;
const short = h => (h || "").slice(0, 7);          // one length everywhere
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
// times and durations: vendor/time.js (one format on every page)
const fmtWhen = DornaTime.clock;   // a time: "14:05" today, "Dec 3, 14:05"
const fmtDur = DornaTime.timer;    // a running clock: "1:05"
const fmtTook = DornaTime.took;    // a duration in words: "took 1 min 9 s"
const load = () => { try { return JSON.parse(localStorage.getItem(KEY) || "null"); } catch { return null; } };
const save = v => { try { v ? localStorage.setItem(KEY, JSON.stringify(v)) : localStorage.removeItem(KEY); } catch {} };

// Settings' grammar (vendor/account.css): a section = a label over ONE
// grouped card. A view starts with its head: a mark, a title and one line,
// and its buttons on the right; what belongs to it sits in a panel below.
const section = (title, inner) => `<section class="set-sec"><div class="set-sec-l"><span>${esc(title)}</span></div>
    <div class="set-group">${inner}</div></section>`;
const MARKS = { ok: "✓", up: "↑", warn: "!", bad: "!", off: "–", busy: "" };
const head = (mark, title, line, buttons = "") => `<div class="set-row set-cl"><span class="set-cl-mark sys-mark ${mark}" aria-hidden="true">${MARKS[mark]}</span>
    <div class="set-row-main"><div class="set-row-t">${title}</div>${line ? `<div class="set-row-d">${line}</div>` : ""}</div>
    ${buttons ? `<div class="set-cl-acts">${buttons}</div>` : ""}</div>`;
const panel = (inner) => `<div class="set-cl-steps sys-panel">${inner}</div>`;
const logBox = (text) => section("Log", `<pre class="sys-log" id="sysLog">${esc(text)}</pre>`);
function show(html) { if (host) host.innerHTML = html; }
function onFoot(handlers) {
  for (const [id, fn] of Object.entries(handlers)) q(id)?.addEventListener("click", fn);
}

// ── a part, as its row and its warnings ─────────────────────────────────
// the normal case stays quiet; a pill is for what differs
const UP_TO_DATE = `<span class="sys-ok">✓ Up to date</span>`;
const refOf = p => p.tag || p.branch;              // a part pinned to a release names its tag
function partNow(p) {
  const n = p.now;
  if (!p.dir) return { runs: "", pill: `<span class="sys-ok">Re-applied with every upgrade</span>` };
  if (!n || !n.exists) return { runs: "Not installed", pill: `<span class="pill off">New install</span>` };
  if (!n.git) return { runs: "Not a git folder", pill: `<span class="pill bad">Replaced</span>` };
  // pinned to a release: it names its tag (gui/orchestrator/project_git.py: pinned_state)
  if (p.tag) return {
    runs: `${n.at_pin ? p.tag : "off " + p.tag} ${short(n.head && n.head.hash)}`,
    pill: n.at_pin ? UP_TO_DATE : `<span class="pill warn">Off its tag</span>` };
  const runs = `${n.branch} ${short(n.head && n.head.hash)}` + (n.switches ? ` → ${n.target_branch}` : "");
  let pill;
  if (n.reachable === false) pill = `<span class="pill off">Can't check</span>`;
  else if (n.switches) pill = `<span class="pill warn">Branch changes</span>`;
  else if (n.behind) pill = `<span class="pill warn">Update available</span>`;
  else pill = UP_TO_DATE;
  if ((n.changes || []).length || (n.untracked || []).length) pill += ` <span class="pill warn">Local changes</span>`;
  return { runs, pill };
}

function partWarnings(p) {
  const n = p.now, name = `<b>${esc(p.label || p.name)}</b> (<code>${esc(p.dir)}</code>)`;
  const out = [];
  if (!p.dir || !n || !n.exists) return out;
  if (!n.git) { out.push(warn(`${name} is not a git folder — the upgrade deletes it and clones it fresh.`, true)); return out; }
  if (p.tag) {
    if (!n.at_pin) out.push(warn(`${name} is not at its pinned tag <code>${esc(p.tag)}</code> (it is at <code>${esc(short(n.head && n.head.hash))}</code>) — the upgrade rebuilds this folder only when the pin changes.`));
    return out;
  }
  if (n.reachable === false) out.push(warn(`${name} can't be updated right now — no connection to its source.<div class="ver-sub">${esc(n.fetch_error)}</div>`, true));
  if (n.switches) out.push(warn(`${name} is on branch <code>${esc(n.branch)}</code> — the upgrade runs <code>${esc(n.target_branch)}</code> from now on (<code>${esc(n.branch)}</code> stays as a branch, not run).`));
  const c = n.changes || [], u = n.untracked || [];
  if (c.length) out.push(warn(`${name}: ${plural(c.length, "uncommitted change")} DISCARDED (<code>git reset --hard</code>).`
    + `<div class="ver-sub">${esc(c.slice(0, 6).join(", "))}${c.length > 6 ? ` … +${c.length - 6}` : ""}</div>`, true));
  if (u.length) out.push(warn(`${name}: ${plural(u.length, "untracked file")} DELETED (<code>git clean -fd</code>) — ignored files are kept.`
    + `<div class="ver-sub">${esc(u.slice(0, 6).join(", "))}${u.length > 6 ? ` … +${u.length - 6}` : ""}</div>`, true));
  if ((n.lost_commits || []).length) out.push(warn(`${name}: ${plural(n.lost_commits.length, "local commit")} on <code>${esc(n.branch)}</code> that were never pushed — the upgrade leaves them behind.`
    + `<div class="ver-sub">${n.lost_commits.slice(0, 4).map(x => esc(`${x.hash} ${x.subject}`)).join("<br>")}</div>`, true));
  return out;
}

// the system's state in one mark and one title
function unitState(s) {
  if (!s.helper) return ["bad", "Upgrades unavailable"];
  if (s.running) return ["busy", "Upgrading"];
  if (!s.record) return ["off", "Never upgraded from here"];
  // s.to_update: the server's rule (system.py needs_update) — the nav's
  // badge counts the same list.
  if (s.to_update.length) return ["up", `${plural(s.to_update.length, "part")} to update`];
  if (s.parts.some(p => p.dir && p.now && p.now.reachable === false)) return ["off", "Can't check for updates"];
  return ["ok", "Up to date"];
}
function lastUpgrade(s) {
  const r = s.record;
  if (!s.helper) return "Install the upgrade tool once from a terminal (see the upgrade repo's README).";
  if (!r) return "The software is listed here after the first upgrade.";
  if (r.error) return esc(r.error);
  return r.result === "finished"
    ? `Last upgrade ${esc(fmtWhen(r.finished))}, took ${esc(fmtTook((new Date(r.finished) - new Date(r.started)) / 1000))}`
    : `The last upgrade stopped ${esc(fmtWhen(r.finished))}: ${esc(r.reason || "no reason recorded")}`;
}
// a part's row: its name, its version, how it stands
const partRow = (p, version, state) => `<div class="set-row sys-part"><div class="set-row-t">${esc(p.label || p.name)}</div><div class="sys-ver">${version}</div><div class="sys-state">${state}</div></div>`;
const failedPill = (p, word) => p.exit ? `<span class="pill bad" title="exit ${esc(p.exit)}">${word}</span> ` : "";

// ── the UNIT ────────────────────────────────────────────────────────────
function viewUnit() {
  const s = S, [mark, title] = unitState(s);
  const go = s.running ? `<button class="btn btn-primary" id="btnSysFollow">Show progress</button>`
    : s.helper ? `<button class="btn${s.to_update.length ? " btn-primary" : ""}" id="btnSysUpgrade">Upgrade…</button>` : "";
  show(section("This system", head(mark, title, lastUpgrade(s), `<button class="btn" id="btnSysCheck">Check again</button>${go}`))
    + (s.parts.length ? section("Software", s.parts.map(p => {
        const x = partNow(p);
        return partRow(p, esc(x.runs), failedPill(p, "Failed last time") + (p.exit && x.pill === UP_TO_DATE ? "" : x.pill));
      }).join("")) : ""));
  onFoot({ btnSysCheck: () => refresh(true), btnSysUpgrade: viewConfirm,
           btnSysFollow: () => follow(load() || { started_at: S.now - 3 * 3600, before: {} }) });
}

// ── the CONFIRM ─────────────────────────────────────────────────────────
function viewConfirm() {
  const s = S;
  let html = "";
  const runs = s.launched || [];
  if (runs.length) {
    const active = runs.filter(r => r.run_active);
    html += warn(`<b>${plural(runs.length, "project")} launched</b> — ${runs.map(r => esc(r.name) + (r.run_active ? " (running)" : "")).join(", ")}. `
      + `The upgrade stops the orchestrator: ${active.length ? "every run ends, " : ""}every project stops and its devices are released.`, active.length > 0);
  }
  html += warn(`<b>The system reboots</b> at the end — the pendant, the kiosk and every open page lose the connection for about a minute.`);
  if (!s.record) html += warn(`This unit has not been upgraded from here before, so the changes to each part can't be listed yet. They will be next time.`);
  for (const p of s.parts) html += partWarnings(p).join("");
  html += warn(`If something fails to start, the system is <b>not restarted</b>.`);
  const how = `<div>If this page can't reconnect, check the log over SSH: <code>journalctl -u ${esc(s.unit)}</code>.</div>`;
  show(section("Confirm upgrade", head("warn", "Upgrade this system?", "Installs the latest version of every part, then restarts. It takes several minutes; keep this page open.")
    + panel(html + `<details class="sys-how"><summary>Technical details</summary>${how}<ul class="ver-cmds sh"><li>systemd-run --unit=${esc(s.unit)} --collect ${esc(s.helper_path)}</li></ul></details>`)
    + `<div class="sys-foot"><button class="btn" id="btnSysCancel">Cancel</button><button class="btn btn-warn" id="btnSysGo">Upgrade and restart</button></div>`));
  onFoot({ btnSysCancel: viewUnit, btnSysGo: start });
}

async function start() {
  const go = q("btnSysGo");
  if (go) { go.disabled = true; go.textContent = "Starting…"; }
  const before = {};
  for (const p of S.parts) if (p.now && p.now.head) before[p.name] = { ref: p.now.tag || p.now.branch, hash: p.now.head.hash };
  try {
    const r = await apiFetch("/system", { method: "POST", body: JSON.stringify({ confirmed: true }) });
    const v = { started_at: r.started_at, before };
    save(v);
    follow(v);
  } catch (e) {
    toast(String(e.message || e), "bad");
    if (go) { go.disabled = false; go.textContent = "Upgrade and restart"; }
  }
}

// ── the PROGRESS — the journal, through the restart and the reboot ──────
function follow(v) {
  clearTimeout(pollTimer);
  run = { ...v, lines: [], cursor: "", marks: [], down: null, lastOk: Date.now() };
  poll();
}

function steps() {
  // The order the record knows (last upgrade's parts), then any part the
  // log announced that the record did not (a new one), then the finale.
  const names = (S && S.parts || []).map(p => p.name);
  for (const m of run.marks) if (!names.includes(m.name) && !["services", "reboot"].includes(m.name)) names.push(m.name);
  names.push("services", "reboot");
  const label = n => n === "services" ? "Restart services" : n === "reboot" ? "Reboot"
    : ((S && S.parts || []).find(p => p.name === n) || {}).label || n;
  const at = Object.fromEntries(run.marks.map((m, i) => [m.name, i]));
  const cur = run.marks.length ? run.marks[run.marks.length - 1].name : null;
  const now = Date.now() / 1000;
  return `<ul class="sys-steps">${names.map(n => {
    const i = at[n];
    if (i === undefined) return `<li><span class="ic"></span>${esc(label(n))}<span class="t"></span></li>`;
    const t0 = run.marks[i].t, t1 = i + 1 < run.marks.length ? run.marks[i + 1].t : now;
    const done = n !== cur;
    return `<li class="${done ? "done" : "now"}"><span class="ic">${done ? "✓" : ""}</span>${esc(label(n))}<span class="t">${fmtDur(t1 - t0)}</span></li>`;
  }).join("")}</ul>`;
}

function viewProgress() {
  const el = Date.now() / 1000 - run.started_at;
  const meta = `Started ${fmtWhen(run.started_at)}, running ${fmtDur(el)}.`;
  const last = run.marks.length ? run.marks[run.marks.length - 1].name : "";
  if (run.down) {
    // Why the page lost the unit — said only when the step explains it.
    const off = fmtDur((Date.now() - run.down) / 1000);
    const [h, sub] = last === "reboot"
      ? ["The system is restarting", "Everything is installed."]
      : last === "services"
      ? ["Restarting the services", "The connection drops while the new version starts."]
      : ["Connection lost", "The upgrade keeps running on the system."];
    show(section("Upgrade", head("busy", `${h} · ${off}`, `${sub} This page reconnects on its own.`) + panel(steps())));
    return;
  }
  if (!host) return;
  const keep = host.querySelector(".sys-log");
  const stick = !keep || keep.scrollTop + keep.clientHeight >= keep.scrollHeight - 8;
  show(section("Upgrade", head("busy", "Upgrading", `${meta} Keep this page open; it reconnects on its own when the system restarts.`) + panel(steps()))
    + logBox(run.lines.slice(-400).map(l => l.text).join("\n") || "Waiting for the first line…"));
  const log = q("sysLog");
  if (log && stick) log.scrollTop = log.scrollHeight;
}

async function poll() {
  const me = run;                                  // a newer follow() replaces this loop
  try {
    const r = await apiFetch(`/system/log?since=${encodeURIComponent(run.started_at)}&cursor=${encodeURIComponent(run.cursor)}`);
    run.down = null; run.lastOk = Date.now();
    run.cursor = r.cursor || run.cursor;
    for (const l of r.lines) {
      run.lines.push(l);
      const m = /^==> (\S+)/.exec(l.text);
      if (m) run.marks.push({ name: m[1], t: l.t });
    }
    if (run.lines.length > 4000) run.lines.splice(0, run.lines.length - 4000);
    // Over: the job has stopped and said something — or never said
    // anything in 20 s (it failed before its first line).
    if (!host || run !== me) return;               // the Updates tab closed, or a newer loop
    if (!r.running && (run.lines.length || Date.now() / 1000 - run.started_at > 20)) {
      // The job is over: the record says how (or it ended before writing one).
      S = await apiFetch("/system?fetch=0");
      if (!S.running) return viewResult();
    }
  } catch (e) {
    run.down = run.down || Date.now();
  }
  if (!host || run !== me) return;
  viewProgress();
  pollTimer = setTimeout(poll, run.down ? 2500 : 1500);
}

// ── the RESULT — the record of this run ─────────────────────────────────
function viewResult() {
  const r = S.record;
  const ours = r && !r.error && new Date(r.finished).getTime() / 1000 >= run.started_at - 5;
  const tail = run.lines.slice(-30).map(l => l.text).join("\n");
  const again = `<button class="btn" id="btnSysCheck">Check again</button><button class="btn btn-primary" id="btnSysAgain">Upgrade again…</button>`;
  const full = `<button class="btn" id="btnSysLog">Full log</button>`;
  if (!ours) {
    show(section("Upgrade", head("bad", "The upgrade did not finish",
        "It stopped early, most often because there was no network. Nothing was installed after that point; the log says why.", again))
      + logBox(tail || "(no output)"));
  } else {
    const ok = r.result === "finished";
    // S.parts: the record's parts (the server sends them beside the record).
    const failed = S.parts.filter(p => p.exit != null && p.exit !== 0);
    const rows = S.parts.filter(p => p.dir).map(p => {
      const b = (run.before || {})[p.name];        // {ref, hash}: what ran before
      const now = p.commit ? `${refOf(p)} ${short(p.commit)}` : "—";
      // git's %h may be shorter than 7 or longer: same = one is the other's prefix
      const same = b && p.commit && b.ref === refOf(p) && p.commit.startsWith(b.hash);
      return partRow(p, same ? esc(now) : `${b ? esc(`${b.ref} ${short(b.hash)}`) : "not installed"} → <b>${esc(now)}</b>`,
        p.exit ? failedPill(p, "Failed") : same ? `<span class="sys-ok">Unchanged</span>` : `<span class="pill ok">Updated</span>`);
    }).join("");
    const took = `Took ${esc(fmtDur((new Date(r.finished) - new Date(r.started)) / 1000))}.`;
    show(section("Upgrade", ok
        ? head(failed.length ? "warn" : "ok", failed.length ? `Upgraded, ${plural(failed.length, "part")} failed` : "Upgraded",
            `${took} The system restarted${failed.length ? "; the full log says what failed" : ""}. Launch your projects again.`,
            full + `<button class="btn btn-primary" id="btnSysDone">Done</button>`)
        : head("bad", "Stopped before the restart",
            `${esc(r.reason || "No reason recorded")}. The parts before it are installed; the system was not restarted.`, full + again))
      + (rows ? section("Software", rows) : "")
      + (ok ? "" : logBox(tail)));
  }
  save(null);
  onFoot({
    btnSysDone: () => refresh(true), btnSysCheck: () => refresh(true),
    btnSysAgain: async () => { await refresh(true); viewConfirm(); },
    btnSysLog: () => {
      if (!q("sysLog")) host.insertAdjacentHTML("beforeend", logBox(""));
      const pre = q("sysLog");
      pre.textContent = run.lines.map(l => l.text).join("\n");
      pre.style.maxHeight = "60vh";
      pre.scrollIntoView({ block: "nearest" });
    },
  });
}

// ── load ────────────────────────────────────────────────────────────────
async function refresh(fetchRemote) {
  const btn = q("btnSysCheck");                    // a repeat check keeps the page; the first has none to keep
  if (btn) { btn.disabled = true; btn.textContent = "Checking…"; }
  else show(section("This system", head("busy", fetchRemote ? "Checking for updates" : "Loading", "This takes a few seconds.")));
  try {
    S = await apiFetch(`/system?fetch=${fetchRemote ? 1 : 0}`);
    // A fresh check is the Settings button's count too (vendor/account.js).
    if (fetchRemote) window.__navSystemRefresh();
  } catch (e) {
    show(section("This system", head("bad", "Couldn't check for updates", esc(String(e.message || e)), `<button class="btn btn-primary" id="btnSysCheck">Check again</button>`)));
    onFoot({ btnSysCheck: () => refresh(true) });
    return;
  }
  viewUnit();
}

async function boot() {
  // An upgrade this browser started — still running, or over while the
  // page was away (the restart, the reboot): follow it to its result.
  const mine = load();
  if (mine) {
    try { S = await apiFetch("/system?fetch=0"); } catch {}
    follow(mine);
    return;
  }
  await refresh(true);
}

// Settings' Updates tab (vendor/account.js) draws the same views in its own
// panel; unmount() when the tab closes stops the polling.
export function mount(el) { clearTimeout(pollTimer); host = el; boot(); }
export function unmount() {
  clearTimeout(pollTimer); pollTimer = null;
  host = $("sys");                                 // on the System page itself: back to it
  if (host) boot();
}

if (host) boot();
