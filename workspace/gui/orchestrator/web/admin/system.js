// system.js — the System page: this unit, and its `upgrade`.
//
// NOTHING HERE NAMES A PART. The parts, their labels, folders and
// branches come from the upgrade's own record (system.py RECORD, written
// by each part of the upgrade repo); the progress steps come from the
// `==> <part>` lines the upgrade prints. A part added to the upgrade shows
// here on its own.
//
// Four views in one card: the UNIT (what is installed, how each part
// compares with what the upgrade installs), the CONFIRM (every risk a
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
// This browser started an upgrade: {started_at, before: {part: commit}} —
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
const fmtUp = s => {
  if (s == null) return "—";
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return d ? `${plural(d, "day")} ${h} h` : h ? `${h} h ${m} min` : `${m} min`;
};
const load = () => { try { return JSON.parse(localStorage.getItem(KEY) || "null"); } catch { return null; } };
const save = v => { try { v ? localStorage.setItem(KEY, JSON.stringify(v)) : localStorage.removeItem(KEY); } catch {} };

// Settings' grammar (vendor/account.css): a section = a label (and its meta
// on the right) over ONE grouped card; the view's buttons close the card.
// flush: the body is rows / a table that run edge to edge.
function section(title, meta, body, foot = "", flush = false) {
  return `<section class="set-sec"><div class="set-sec-l"><span>${esc(title)}</span>${meta ? `<span class="r">${esc(meta)}</span>` : ""}</div>
    <div class="set-group sys-card"><div class="sys-body${flush ? " flush" : ""}">${body}</div>${foot ? `<div class="sys-foot">${foot}</div>` : ""}</div></section>`;
}
function card(title, meta, body, foot = "") {
  if (host) host.innerHTML = section(title, meta, body, foot);
}
// a row: a name on the left, its value (and a note under it) on the right
const row = (t, v, sub = "") => `<div class="set-row"><div class="set-row-main"><div class="set-row-t">${t}</div></div>`
  + `<div class="set-row-v">${v}${sub ? `<small>${sub}</small>` : ""}</div></div>`;
function onFoot(handlers) {
  for (const [id, fn] of Object.entries(handlers)) q(id)?.addEventListener("click", fn);
}

// ── a part, as its row and its warnings ─────────────────────────────────
function partNow(p) {
  const n = p.now;
  if (!p.dir) return { runs: "—", installs: "re-applied every upgrade", pill: "" };
  const ref = p.tag || p.branch;   // a part pinned to a release names its tag (gui/orchestrator/project_git.py: pinned_state)
  if (!n || !n.exists) return { runs: "not installed", installs: ref, pill: `<span class="pill off">New install</span>` };
  if (!n.git) return { runs: "not a git folder", installs: ref, pill: `<span class="pill bad">Replaced</span>` };
  if (p.tag) return {
    runs: `${n.at_pin ? p.tag : "off " + p.tag} ${short(n.head && n.head.hash)}`, installs: `${p.tag} (pinned)`,
    pill: n.at_pin ? `<span class="pill ok">Up to date</span>` : `<span class="pill warn">Off its tag</span>` };
  const runs = `${n.branch} ${short(n.head && n.head.hash)}`;
  let pill;
  if (n.reachable === false) pill = `<span class="pill off">Can't check</span>`;
  else if (n.switches) pill = `<span class="pill warn">Branch changes</span>`;
  else if (n.behind) pill = `<span class="pill warn">${plural(n.behind, "update")}</span>`;
  else pill = `<span class="pill ok">Up to date</span>`;
  if ((n.changes || []).length || (n.untracked || []).length) pill += ` <span class="pill warn">Local changes</span>`;
  return { runs, installs: n.target_branch || p.branch, pill };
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

function statusPill(s) {
  if (!s.helper) return `<span class="pill bad">Upgrades unavailable</span>`;
  if (s.running) return `<span class="pill warn">Upgrading</span>`;
  if (!s.record) return `<span class="pill off">Never upgraded from here</span>`;
  // s.to_update: the server's rule (system.py needs_update) — the nav's
  // badge counts the same list.
  if (s.to_update.length) return `<span class="pill warn">${plural(s.to_update.length, "part")} to update</span>`;
  if (s.parts.some(p => p.dir && p.now && p.now.reachable === false)) return `<span class="pill off">Can't check for updates</span>`;
  return `<span class="pill ok">Up to date</span>`;
}

// ── the UNIT ────────────────────────────────────────────────────────────
function viewUnit() {
  const s = S, r = s.record;
  let rows = row("Status", statusPill(s))
    + row("Upgrade tool", s.helper ? "Installed" : "Not installed",
          s.helper ? (r && r.upgrade && r.upgrade.branch ? `channel ${esc(r.upgrade.branch)}` : "")
                   : "Install it once from a terminal (see the upgrade repo's README).");
  if (r && r.error) rows += `<div class="set-row">${warn(esc(r.error), true)}</div>`;
  else if (r) rows += row("Last upgrade", esc(fmtWhen(r.finished)),
    `${r.result === "finished" ? "finished" : `stopped — ${esc(r.reason || "")}`} · took ${esc(fmtTook((new Date(r.finished) - new Date(r.started)) / 1000))}`);
  rows += row("Uptime", esc(fmtUp(s.uptime_s)));

  let table;
  if (s.parts.length) {
    table = `<table class="sys-t"><tr><th>Part</th><th>Folder</th><th>Installed</th><th>Upgrade to</th></tr>`
      + s.parts.map(p => {
        const x = partNow(p);
        const failed = p.exit != null && p.exit !== 0;
        return `<tr><td class="what">${esc(p.label || p.name)}`
          + `${failed ? `<div class="sub bad"><span class="msg-mark sm" data-level="bad" aria-hidden="true">!</span>failed last time (exit ${esc(p.exit)})</div>` : ""}</td>`
          + `<td class="h">${p.dir ? esc(p.dir.split("/").pop()) : `<span class="sub">—</span>`}</td>`
          + `<td class="h">${esc(x.runs)}</td>`
          + `<td>${p.dir ? `<span class="h">${esc(x.installs)}</span> · ` : ""}${x.pill || esc(x.installs)}</td></tr>`;
      }).join("") + `</table>`;
  } else {
    // (Each part records itself — the upgrade repo's lib/record.sh.)
    table = `<div class="set-row"><div class="set-row-d">The software parts are listed here after the first upgrade from this page.</div></div>`;
  }
  if (!host) return;
  host.innerHTML = section("This system", "", rows, "", true)
    + section("Software", "", table,
      `<div class="spacer"></div><button class="btn" id="btnSysCheck">Check again</button>`
      + (s.running ? `<button class="btn btn-primary" id="btnSysFollow">Show progress</button>`
         : s.helper ? `<button class="btn btn-primary" id="btnSysUpgrade">Upgrade…</button>` : ""), true);
  onFoot({ btnSysCheck: () => refresh(true), btnSysUpgrade: viewConfirm,
           btnSysFollow: () => follow(load() || { started_at: S.now - 3 * 3600, before: {} }) });
}

// ── the CONFIRM ─────────────────────────────────────────────────────────
function viewConfirm() {
  const s = S;
  let html = `<div class="ver-sub">Installs the latest version of every part below, then restarts the system. Takes several minutes — keep this page open.</div>`;
  const runs = s.launched || [];
  if (runs.length) {
    const active = runs.filter(r => r.run_active);
    html += warn(`<b>${plural(runs.length, "project")} launched</b> — ${runs.map(r => esc(r.name) + (r.run_active ? " (running)" : "")).join(", ")}. `
      + `The upgrade stops the orchestrator: ${active.length ? "every run ends, " : ""}every project stops and its devices are released.`, active.length > 0);
  }
  html += warn(`<b>The system reboots</b> at the end — the pendant, the kiosk and every open page lose the connection for about a minute.`);
  if (!s.record) html += warn(`This unit has not been upgraded from here before, so the changes to each part can't be listed yet. They will be next time.`);
  for (const p of s.parts) html += partWarnings(p).join("");
  html += warn(`If something fails to start, the system is <b>not restarted</b>. If this page can't reconnect, check the log over SSH: <code>journalctl -u ${esc(s.unit)}</code>.`);
  html += `<div class="ver-label">Will run</div><ul class="ver-cmds sh"><li>systemd-run --unit=${esc(s.unit)} --collect ${esc(s.helper_path)}</li></ul>`;
  card("Confirm upgrade", "", html,
    `<div class="spacer"></div><button class="btn" id="btnSysCancel">Cancel</button><button class="btn btn-warn" id="btnSysGo">Upgrade and reboot</button>`);
  onFoot({ btnSysCancel: viewUnit, btnSysGo: start });
}

async function start() {
  const go = q("btnSysGo");
  if (go) { go.disabled = true; go.textContent = "Starting…"; }
  const before = {};
  for (const p of S.parts) if (p.now && p.now.head) before[p.name] = { branch: p.now.branch, hash: p.now.head.hash };
  try {
    const r = await apiFetch("/system", { method: "POST", body: JSON.stringify({ confirmed: true }) });
    const v = { started_at: r.started_at, before };
    save(v);
    follow(v);
  } catch (e) {
    toast(String(e.message || e), "bad");
    if (go) { go.disabled = false; go.textContent = "Upgrade and reboot"; }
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
  const meta = `started ${fmtWhen(run.started_at)} · ${fmtDur(el)}`;
  const last = run.marks.length ? run.marks[run.marks.length - 1].name : "";
  if (run.down) {
    // Why the page lost the unit — said only when the step explains it.
    const off = fmtDur((Date.now() - run.down) / 1000);
    const [k, h, sub] = last === "reboot"
      ? ["Rebooting", "The system is restarting", "Everything is installed."]
      : last === "services"
      ? ["Reconnecting", "Restarting the services", "The connection drops while the new version starts."]
      : ["Reconnecting", "Connection lost", "The upgrade keeps running on the system."];
    card("Upgrading", meta, `<div class="sys-big"><div class="ring"></div>
        <div class="sys-k">${k} · ${off}</div>
        <h2>${h}</h2>
        <div class="ver-sub">${sub} This page reconnects on its own.</div></div>${steps()}`);
    return;
  }
  if (!host) return;
  const keep = host.querySelector(".sys-log");
  const stick = !keep || keep.scrollTop + keep.clientHeight >= keep.scrollHeight - 8;
  card("Upgrading", meta, `${steps()}<div class="ver-label">Live log — journalctl -u ${esc(S ? S.unit : "dorna-upgrade")}</div>
    <pre class="sys-log" id="sysLog">${esc(run.lines.slice(-400).map(l => l.text).join("\n")) || "Waiting for the first line…"}</pre>`,
    `<span class="ver-sub">Keep this page open — it reconnects on its own when the system restarts.</span>`);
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
  const actions = `<button class="btn" id="btnSysLog">Full log</button><div class="spacer"></div>`;
  if (!ours) {
    card("Upgrade stopped", "", `<div class="sys-big"><div class="bang">!</div><h2>The upgrade did not finish</h2>
      <div class="ver-sub">It stopped early — most often no network, so the download failed. Nothing was installed after that point; the last lines below say why.</div></div>
      <div class="ver-label">Its last lines</div><pre class="sys-log">${esc(tail) || "(no output)"}</pre>`,
      actions + `<button class="btn" id="btnSysCheck">Check again</button><button class="btn btn-primary" id="btnSysAgain">Upgrade again…</button>`);
  } else {
    const ok = r.result === "finished";
    // S.parts: the record's parts (the server sends them beside the record).
    const failed = S.parts.filter(p => p.exit != null && p.exit !== 0);
    const rows = S.parts.filter(p => p.dir).map(p => {
      const b = (run.before || {})[p.name];        // {branch, hash}: what ran before
      const now = p.commit ? `${p.branch} ${short(p.commit)}` : "—";
      // git's %h may be shorter than 7 or longer: same = one is the other's prefix
      const same = b && p.commit && b.branch === p.branch && p.commit.startsWith(b.hash);
      return `<tr><td class="what">${esc(p.label || p.name)}${p.exit ? `<div class="sub bad"><span class="msg-mark sm" data-level="bad" aria-hidden="true">!</span>failed (exit ${esc(p.exit)})</div>` : ""}</td>`
        + `<td class="h">${b ? esc(`${b.branch} ${short(b.hash)}`) : `<span class="sub">not installed</span>`}</td>`
        + `<td class="h">${esc(now)}${same ? ` <span class="sub">same</span>` : ""}</td></tr>`;
    }).join("");
    const head = ok
      ? `<div class="sys-big"><div class="tick">✓</div><h2>${failed.length ? "Upgraded, with failures" : "Upgraded"}</h2>
         <div class="ver-sub">The system rebooted and the orchestrator is back.${failed.length ? ` ${plural(failed.length, "part")} failed — see below and the full log.` : ""} Launch your projects again.</div></div>`
      : `<div class="sys-big"><div class="bang">!</div><h2>Stopped before the reboot</h2>
         <div class="ver-sub">${esc(r.reason || "")}. The parts before it are installed; the system was NOT rebooted.</div></div>`;
    card(ok ? "Upgrade finished" : "Upgrade stopped",
      `${fmtWhen(r.started)} → ${fmtWhen(r.finished)} · ${fmtDur((new Date(r.finished) - new Date(r.started)) / 1000)}`,
      head + (rows ? `<table class="sys-t"><tr><th>Part</th><th>Before</th><th>Now</th></tr>${rows}</table>` : "")
        + (ok ? "" : `<div class="ver-label">Its last lines</div><pre class="sys-log">${esc(tail)}</pre>`),
      actions + (ok ? `<button class="btn btn-primary" id="btnSysDone">Done</button>`
                    : `<button class="btn" id="btnSysCheck">Check again</button><button class="btn btn-primary" id="btnSysAgain">Upgrade again…</button>`));
  }
  save(null);
  onFoot({
    btnSysDone: () => refresh(true), btnSysCheck: () => refresh(true),
    btnSysAgain: async () => { await refresh(true); viewConfirm(); },
    btnSysLog: () => {
      const pre = host.querySelector(".sys-log") || (() => {
        host.querySelector(".sys-body").insertAdjacentHTML("beforeend", `<pre class="sys-log"></pre>`);
        return host.querySelector(".sys-log");
      })();
      pre.textContent = run.lines.map(l => l.text).join("\n");
      pre.style.maxHeight = "60vh";
    },
  });
}

// ── load ────────────────────────────────────────────────────────────────
async function refresh(fetchRemote) {
  card("This system", "", `<div class="ver-busy">${fetchRemote ? "Checking for updates…" : "Loading…"}</div>`);
  try {
    S = await apiFetch(`/system?fetch=${fetchRemote ? 1 : 0}`);
    // A fresh check is the nav badge's news too (vendor/nav.js).
    if (fetchRemote && window.__navSystemRefresh) window.__navSystemRefresh();
  } catch (e) {
    card("This system", "", warn(esc(String(e.message || e)), true),
      `<div class="spacer"></div><button class="btn btn-primary" id="btnSysCheck">Check again</button>`);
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
