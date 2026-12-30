// Note: this page opens these WebSocket connections:
//   1. /ws       — multiplexed (steps + status + devices + ops + schedule).
//                  Supports a client→server subscribe envelope for
//                  future thin clients that want only a subset of
//                  event types.
//   2. /ws/logs  — logs streaming on the orchestrator (high-volume,
//                  different owner, kept separate); the Logs panel
//                  reads its tail, and while the launch card shows, a
//                  second one reads that wait (?since=boot / run).
// Legacy endpoints (/ws/steps, /ws/status, /ws/devices,
// /ws/operator_actions, /ws/schedule) remain on the server for back-
// compat — the orchestrator subscriber + 3D viewer still use
// /ws/status. See docs/internal/ws-multiplexing-plan.md.
import { apiFetch, stateVariant, stateLabel, isRunning, isLaunched, isBooting, canStart, isStarted, isWaiting, fmtUptime, fmtTimestamp, esc, wsViewerUrl, connectStatusWS, confirmDialog, deviceFaultGate, wireCommand, feedback, downEdge, toast, notify, unnotify, notifyHost } from "./api.js";
import { renderKwargsForm, readKwargsForm, validateKwargsForm, loadKwargsFromFile, loadKwargsFromBench, mountScreen, frozenValues, recordChip, loadScene } from "./kwargs.js";
import { openFileBrowser } from "./files.js";
import { roiLayer } from "/vendor/roi.js";
import { resetSchedule, ingestScheduleEvent, attachSchedule, showSchedule, getScheduleCounts } from "./schedule.js";

const params  = new URLSearchParams(window.location.search);
const wsName  = (params.get("name") || "").trim();

if (!wsName) window.location.replace("/");
// The full project page on its own is only for a Workspace without Developer
// mode: where Developer mode is, this page's editing lives there (Workflow).
// The operator screen (?pendant=1) and the pages hosted in Developer mode stay.
if (wsName && !document.documentElement.classList.contains("hosted")
    && !["1", "true"].includes((params.get("pendant") || "").toLowerCase())) {
  fetch("/dev/dev.js", { method: "HEAD", cache: "no-store" })
    .then((r) => { if (r.status !== 404) window.location.replace(`/dev/?project=${encodeURIComponent(wsName)}#workflow`); })
    .catch(() => {});
}

let wsInfo      = null;
let lastLogs    = "";
let iframeReady = false;
let iframeUrl   = "";

// Adaptive poll: fast when active, slow when idle
let _pollTimer  = null;
let _lastState  = "";

// Live uptime: interpolate locally between polls
// Before the run (its setup) or in it: true / false, null until known. A
// failed check (OFFLINE, UNKNOWN) says neither, so it changes nothing: a
// run's screen and its controls stay put through a blink.
let _setup = null;
let _uptimeBase = null;   // uptime_s from last server response
let _uptimeAt   = null;   // performance.now() when received

// Log follow mode
let _logFollowing = true;

// Tab title status dot — a colored emoji prepended to ``document.title``
// so an operator with multiple workspaces open can spot which one needs
// attention from the tab strip alone. The favicon stays as the plain
// Dorna logo (set in HTML); only the title's leading glyph changes.
//
// Colour mapping mirrors the state pill + body wash:
//   green  = RUNNING / ACTIVE      (working, watch)
//   blue   = IDLE / READY          (primed, your move)
//   amber  = PAUSED / PARKING      (held)
//   red    = ERROR / OFFLINE       (problem)
//   gray   = NOT_LAUNCHED / unknown
const _TITLE_DOTS = {
  ok:      "\u{1F7E2}",  // 🟢 RUNNING / ACTIVE
  waiting: "\u{1F535}",  // 🔵 IDLE / READY (operator's move)
  warn:    "\u{1F7E1}",  // 🟡 PAUSED / PARKING / LAUNCHED_NOT_READY
  bad:     "\u{1F534}",  // 🔴 ERROR / OFFLINE
  off:     "⚫",          // ⚫ NOT_LAUNCHED / unknown
};
let _titleLastKey = null;

function _setFaviconForState(state, variant, isInRun) {
  // "ok + waiting" splits off as its own blue key so the tab strip
  // matches the in-app body wash + state pill colour.
  const key = (variant === "ok" && isWaiting(state)) ? "waiting" : variant;
  if (key === _titleLastKey) return;
  _titleLastKey = key;
  const dot = _TITLE_DOTS[key] || _TITLE_DOTS.off;
  document.title = `${dot} ${wsName} — Dorna Workspace`;
}

// ---- DOM refs ----
const $  = id => document.getElementById(id);
const wsNameEl    = $("wsName");
const wsLabelEl   = $("wsLabel");
const statePill   = $("statePill");
const controls    = $("controls");
const uptimeVal   = $("uptimeVal");
const startedVal  = $("startedVal");
const urlVal      = $("urlVal");
const pathVal     = $("pathVal");
const lastErrRow  = $("lastErrRow");
const lastErrVal  = $("lastErrVal");
const logPre      = $("logPre");
const frame       = $("ws3dFrame");
const placeholder = $("viewerPlaceholder");

// Initial title carries the gray "off" dot so there's no flash before
// the first status arrives. _setFaviconForState swaps it as state changes.
document.title = `${_TITLE_DOTS.off} ${wsName} — Dorna Workspace`;
wsNameEl.textContent = wsName;
// its typed title ("Falcon 50 ml test") where it has one
fetch("/home/api/projects", { cache: "no-store" }).then((r) => r.json()).then((j) => {
  const t = (j.projects || []).find((p) => p.name === wsName)?.title;
  if (!t || t === wsName) return;
  wsNameEl.textContent = t;
  document.querySelectorAll(".crumb-proj").forEach((el) => { el.textContent = t; });
}).catch(() => {});

// ---- Toast ----
// kwargs.js opens the browser from inside a field; give it this page's
// notifier rather than a second toast implementation.
window.__toast = (m, k) => toast(m, k);


// ---- Log colorizer ----
function colorizeLogs(text) {
  return text.split("\n").map(line => {
    const e = esc(line);
    if (/error|exception|traceback|critical/i.test(line)) return `<span class="log-err">${e}</span>`;
    if (/warning|warn/i.test(line))                       return `<span class="log-warn">${e}</span>`;
    if (/^---/.test(line.trim()))                         return `<span class="log-dim">${e}</span>`;
    if (/^\d{4}-\d{2}-\d{2}/.test(line.trim()))          return `<span class="log-ts">${e}</span>`;
    return e;
  }).join("\n");
}

// ---- Kwargs (parameters) ----
let _wsKwargsValues = {};  // last-saved kwargs for this workspace

// ---- Parameters Modal ----
const paramsModal = $("paramsModalOverlay");
const paramsTitle = $("paramsModalTitle");
const paramsForm  = $("paramsForm");
const paramsFoot  = $("paramsModalFoot");

$("btnParamsClose").addEventListener("click", () => paramsModal.classList.remove("show"));
$("btnParamsLoad").addEventListener("click", () => loadKwargsFromFile(paramsForm, toast));
// Open — the same load, but from the bench's own data/ folder rather
// than the operator's laptop. Uploaded once, picked every run after.
$("btnParamsBrowse").addEventListener("click", () => loadKwargsFromBench(paramsForm, wsName, toast));
// The same panel from the top bar, opened on results: browse runs
// newest-first, read a run's records.csv in place, download what you
// want. Nothing to pick, so it opens in browse mode.
// The pendant pane's two ways in, the same pair the desktop modal
// head carries: Upload from this machine, Open from the bench.
// No re-render afterwards: the load writes INTO the mounted form (or
// hands the file to the project screen, which re-renders itself), and
// rebuilding here would throw away exactly what was just loaded.
$("ppUpload").addEventListener("click", () => loadKwargsFromFile($("pendantParamsForm"), toast));
$("ppOpen").addEventListener("click", () => loadKwargsFromBench($("pendantParamsForm"), wsName, toast));

// The same file browser from the desktop top bar and the pendant's nav.
const _openFiles = () =>
  openFileBrowser({ wsName, mode: "browse", toast,     // opens on the project's first folder
                    title: `Files: ${wsName}` });
$("btnFiles").addEventListener("click", _openFiles);
$("pendantFiles").addEventListener("click", _openFiles);
// The parameters panel closes on its ✕ / Cancel only — never on the
// backdrop or Escape (design-system "Files", the same rule): parameters
// half-set are not lost to a click or a key that missed.

// Device detail modal — close on X button or backdrop click.
const _deviceModal = $("deviceModalOverlay");
$("btnDeviceModalClose").addEventListener("click", () => closeDeviceModal());
_deviceModal.addEventListener("click", (e) => { if (e.target === _deviceModal) closeDeviceModal(); });

// GitHub: the one dialog (github.js), the same as the project card's and
// Developer mode's.

$("pmToParams").addEventListener("click", () => {
  document.querySelector('.pendant-tab[data-ptab="params"]')?.click();
});

// One global ESC handler closes whichever modal is currently open.
// Cheaper and more consistent than per-modal keydown handlers (which
// previously only existed for the device modal — params + opActions
// modals had no ESC support at all). Closes the topmost visible modal
// only; if multiple stack up, ESC dismisses one at a time.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const _MODAL_IDS = [
    "deviceModalOverlay",
    "opActionsModalOverlay",
    "scheduleModalOverlay",
  ];
  for (const id of _MODAL_IDS) {
    const m = document.getElementById(id);
    if (m && m.classList.contains("show")) {
      if (id === "deviceModalOverlay") {
        closeDeviceModal();
      } else {
        m.classList.remove("show");
      }
      return; // close only the topmost
    }
  }
});

// Cached launch_config to dedupe fetches between openParamsModal +
// loadRunParams which run back-to-back on first launch. 2 min TTL is
// fine: the schema rarely changes mid-session and the operator's
// last-saved values are still echoed by the server on every fetch.
let _launchConfigCache = null;
const LAUNCH_CONFIG_TTL_MS = 120_000;

async function _getLaunchConfig() {
  const now = Date.now();
  if (_launchConfigCache && (now - _launchConfigCache.at < LAUNCH_CONFIG_TTL_MS)) {
    return _launchConfigCache.data;
  }
  const j = await apiFetch(`/workspace/${encodeURIComponent(wsName)}/launch_config`);
  _launchConfigCache = { data: j, at: now };
  return j;
}

function _invalidateLaunchConfig() {
  _launchConfigCache = null;
}

/**
 * Build the parameters form and its buttons into ANY host.
 *
 * Two surfaces want the identical thing: the desktop modal, and the
 * pendant's Main tab, where a kiosk tablet is the only screen there is.
 * One builder, so Set and Set & Launch cannot drift apart between them.
 *
 *   host.form / host.foot   the two elements to fill
 *   host.close              what "done" means here — the modal closes,
 *                           the pendant pane stays where it is
 *   host.cancel             whether a Cancel button makes sense
 */
function mountParams(host, schema, values, frozen, wsName) {
  const { form, foot } = host;
  const done = () => { if (typeof host.close === "function") host.close(); };
  const cancelBtn = host.cancel === false ? ""
    : `<button class="btn" id="${host.id}Cancel">Cancel</button>`;

  renderKwargsForm(form, schema, values, frozen, wsName);

  // The same buttons whether or not the project declares parameters:
  // with none, Set & Launch is how the run is launched (on the pendant,
  // the only way).
  // Frozen: nothing to set. The header's record pill says what this is;
  // the pendant pane has nowhere to close to, so its foot stays empty.
  if (frozen) {
    foot.innerHTML = host.cancel === false
      ? ""
      : `<button class="btn" id="${host.id}Cancel">Close</button>`;
    if (host.cancel !== false) $(`${host.id}Cancel`).addEventListener("click", done);
    return;
  }

  foot.innerHTML = `
    ${cancelBtn}
    <div class="spacer"></div>
    <button class="btn" id="${host.id}Reset">Reset all</button>
    <button class="btn" id="${host.id}Set">Set</button>
    <button class="btn btn-primary" id="${host.id}SetLaunch">Set &amp; Launch</button>`;
  if (host.cancel !== false) $(`${host.id}Cancel`).addEventListener("click", done);
  $(`${host.id}Reset`).addEventListener("click", () => {
    renderKwargsForm(form, schema, {}, false, wsName);
  });

  // Set = store the values. Set & Launch = store, then launch in one
  // action — the run-setup flow the operator actually wants, without a
  // second trip to the panel.
  const applyParams = async (btn, launch) => {
    const errs = validateKwargsForm(form, schema);
    if (errs.length) {
      const e = errs[0];
      toast(e.key ? `${e.message} (${e.key})` : e.message, "bad");
      return;
    }
    const vals = readKwargsForm(form);
    const label = btn.textContent;
    // While the values travel (and a launch can take a while), the form
    // is frozen: nothing in it, the project screen included, answers a
    // click, and no other footer button can fire a second request.
    const foot = btn.parentElement;
    const footBtns = [...foot.querySelectorAll("button")].filter(b => !b.disabled);
    footBtns.forEach(b => { b.disabled = true; });
    form.inert = true;
    form.classList.add("kw-busy");
    if (launch) { btn.textContent = "Launching…"; feedback.press(); }
    try {
      await apiFetch(`/workspace/${encodeURIComponent(wsName)}/kwargs`, {
        method: "POST", body: JSON.stringify({ kwargs_values: vals })
      });
      _wsKwargsValues = vals;
      _invalidateLaunchConfig();
      try { _launchGate?.(); } catch (_) {}
      if (launch) {
        // hosted in Developer mode: the builder's scene edits saved first
        const save = (() => { try { return window.parent !== window && window.parent.__dvSaveScene; } catch (_) { return null; } })();
        if (save && !(await save())) throw new Error("Not launched: the scene wasn't saved");
        await sendCmd("launch");
      }
      done();
      if (launch) { feedback.ok(); await refreshStatus(); loadRunParams(); }
    } catch (err) {
      if (launch) feedback.err();
      toast(String(err), "bad");
    } finally {
      form.inert = false;
      form.classList.remove("kw-busy");
      footBtns.forEach(b => { b.disabled = false; });
      btn.textContent = label;
    }
  };
  $(`${host.id}Set`).addEventListener("click", (e) => applyParams(e.currentTarget, false));
  $(`${host.id}SetLaunch`).addEventListener("click", (e) => applyParams(e.currentTarget, true));
}

async function openParamsModal(frozen) {
  let schema = {}, values = {}, record = "", fetchError = false;
  try {
    const j = await _getLaunchConfig();
    schema = j.kwargs_schema || {};
    _wsKwargsValues = j.kwargs_values || {};
    values = frozen ? frozenValues(j) : _wsKwargsValues;
    record = frozen ? recordChip(j) : "";
  } catch {
    fetchError = true;
  }

  paramsTitle.textContent = `Parameters — ${wsName}`;
  $("paramsRecord").innerHTML = record;
  $("btnParamsLoad").style.display = frozen ? "none" : "";
  $("btnParamsBrowse").style.display = frozen ? "none" : "";

  if (fetchError) {
    paramsForm.innerHTML = `<div class="kwargs-empty">Could not load parameters</div>`;
    paramsFoot.innerHTML = `<button class="btn" id="btnParamsDone">Close</button>`;
    $("btnParamsDone").addEventListener("click", () => paramsModal.classList.remove("show"));
  } else {
    mountParams({
      form: paramsForm, foot: paramsFoot, id: "btnParams",
      close: () => paramsModal.classList.remove("show"),
    }, schema, values, frozen, wsName);
  }

  paramsModal.classList.add("show");
}

// ---- API ----
async function sendCmd(cmd, kwargs, extra) {
  const payload = { cmd, ...(extra || {}) };
  if (kwargs) payload.kwargs = kwargs;
  return apiFetch(`/workspace/${encodeURIComponent(wsName)}/cmd`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

// Cached last HTTP /status response. Used to fill in fields (uptime,
// port, log path, etc.) when only WS-pushed updates arrive — the WS
// snapshot only carries state + last_error + counters, so we layer it
// on top of the most recent HTTP poll for a complete UI render.
let _lastHttpStatus = {};

async function refreshStatus() {
  try {
    const st = await apiFetch(`/workspace/${encodeURIComponent(wsName)}/status`);
    _lastHttpStatus = st || {};
    setBoot(st);
    updateStatusUI(st);
    return st;
  } catch (e) {
    updateStatusUI({ state: "OFFLINE", last_error: String(e) });
  }
}

function _updateFollowBtn() {
  const btn = $("btnFollowLogs");
  if (btn) btn.style.display = _logFollowing ? "none" : "";
}

async function refreshLogs() {
  // HTTP fallback path — used only if the WS isn't connected (reconnect
  // window or unsupported environment). When the WS is live, log lines
  // arrive via append events and this function is a no-op.
  if (_logsWs && _logsWs.readyState === WebSocket.OPEN) return;
  try {
    const j    = await apiFetch(`/workspace/${encodeURIComponent(wsName)}/logs?tail=400`);
    const text = typeof j === "string" ? j : (j?.text || "");
    if (text === lastLogs) return;
    // Skip update if user is selecting text inside the log
    const sel = window.getSelection();
    if (sel && sel.rangeCount && logPre.contains(sel.anchorNode) && !sel.isCollapsed) return;
    lastLogs = text;
    logPre.innerHTML = colorizeLogs(text);
    if (_logFollowing) logPre.scrollTop = logPre.scrollHeight;
  } catch { /* ignore */ }
}

// ---- Logs WebSocket — live-tail replacing the HTTP polling above ----
//
// Three guards keep this safe under heavy log volume on a customer
// machine (Pi-class browser, weak laptop, etc.):
//
// 1. ``lastLogs`` is capped at LOGS_BUFFER_BYTES — older bytes are
//    dropped on append. Otherwise an 8-hour run with verbose logging
//    would grow it into the megabytes and tank rendering.
//
// 2. DOM updates are coalesced via requestAnimationFrame. A burst of
//    appends within one frame (the stream pushes every line as it is
//    written) reflows the log panel ONCE, not per message. Without
//    this a burst × MB of innerHTML can freeze the tab.
//
// 3. innerHTML rewrites only run on actual content change AND skip
//    when the operator has text selected — clobbering a selection
//    mid-copy is annoying and breaks Ctrl-C.
let _logsWs = null;
let _logsWsClosed = false;
let _logsWsRetryMs = 1000;
let _logsWsRetryCount = 0;
let _logsWsToastShown = false;
let _logsRenderQueued = false;

const LOGS_BUFFER_BYTES = 256 * 1024;   // ~256 KB rolling buffer
const LOGS_WS_TOAST_AFTER_RETRIES = 3;  // notify operator after this many failures

function connectLogsWS() {
  // Path is on the orchestrator (the workspace itself doesn't own the
  // log file — orchestrator captures the subprocess's stdout into one).
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${window.location.host}/orchestrator/ws/logs/${encodeURIComponent(wsName)}`;
  if (_logsWs) {
    try { _logsWs.close(); } catch {}
  }
  _logsWsClosed = false;
  _tryLogsWS(url);
}

function _appendLogs(chunk) {
  if (!chunk) return;
  lastLogs += chunk;
  if (lastLogs.length > LOGS_BUFFER_BYTES) {
    // Drop oldest content, keeping the freshest LOGS_BUFFER_BYTES. Trim
    // to the next newline so we don't render a half line at the top.
    const cut = lastLogs.length - LOGS_BUFFER_BYTES;
    const nl = lastLogs.indexOf("\n", cut);
    lastLogs = lastLogs.slice(nl >= 0 ? nl + 1 : cut);
  }
}

function _renderLogsCoalesced() {
  if (_logsRenderQueued) return;
  _logsRenderQueued = true;
  requestAnimationFrame(() => {
    _logsRenderQueued = false;
    // Skip if the operator is mid-selection inside the log panel —
    // overwriting innerHTML would drop their selection mid-copy.
    const sel = window.getSelection();
    if (sel && sel.rangeCount && logPre.contains(sel.anchorNode) && !sel.isCollapsed) return;
    logPre.innerHTML = colorizeLogs(lastLogs);
    if (_logFollowing) logPre.scrollTop = logPre.scrollHeight;
  });
}

function _tryLogsWS(url) {
  if (_logsWsClosed) return;
  const ws = new WebSocket(url);
  _logsWs = ws;
  ws.onopen = () => {
    _logsWsRetryMs = 1000;
    // Reset the retry counter on successful (re)connect so a later
    // hiccup gets the same N-retry grace window before the toast fires
    // again. (No "restored" toast: the log pane itself shows it.)
    _logsWsRetryCount = 0;
    _logsWsToastShown = false;
  };
  ws.onmessage = (e) => {
    try {
      const msg = JSON.parse(e.data);
      // "reset": the file was cleared (Clear, here or in another tab) —
      // the panel starts over from the text, like a snapshot.
      if (msg.type === "snapshot" || msg.type === "reset") {
        lastLogs = msg.text || "";
        // Apply same buffer cap to a snapshot (in case a long-running
        // workspace produced more than 256 KB before we connected).
        if (lastLogs.length > LOGS_BUFFER_BYTES) {
          const cut = lastLogs.length - LOGS_BUFFER_BYTES;
          const nl = lastLogs.indexOf("\n", cut);
          lastLogs = lastLogs.slice(nl >= 0 ? nl + 1 : cut);
        }
      } else if (msg.type === "append") {
        _appendLogs(msg.text);
      } else {
        return;
      }
      _renderLogsCoalesced();
    } catch {}
  };
  ws.onclose = () => {
    if (_logsWsClosed) return;
    _logsWsRetryCount += 1;
    // Tell the operator once when we've crossed the retry threshold —
    // they'd otherwise think logs were live when really we've fallen
    // back to HTTP polling. One-shot via the toastShown latch.
    if (_logsWsRetryCount === LOGS_WS_TOAST_AFTER_RETRIES && !_logsWsToastShown) {
      _logsWsToastShown = true;
      toast("Live log streaming unstable — falling back to polling", "warn");
    }
    setTimeout(() => _tryLogsWS(url), _logsWsRetryMs);
    _logsWsRetryMs = Math.min(_logsWsRetryMs * 1.5, 8000);
  };
  ws.onerror = () => ws.close();
}

function disconnectLogsWS() {
  _logsWsClosed = true;
  if (_logsWs) { try { _logsWs.close(); } catch {} _logsWs = null; }
}

logPre.addEventListener("scroll", () => {
  const atBottom = logPre.scrollHeight - logPre.scrollTop - logPre.clientHeight <= 24;
  if (_logFollowing && !atBottom) { _logFollowing = false; _updateFollowBtn(); }
});

// ---- UI updates ----
function updateStatusUI(st) {
  const state   = st?.state || "unknown";
  const variant = stateVariant(state);
  const running = isRunning(state);
  const launched = isLaunched(state);

  // Pulse signals "operator action required" — fires when we're
  // launched-and-idle (waiting for Start). While actually RUNNING
  // the dot is solid: no pulse, no breath, the system is working
  // and doesn't need your attention. See ``isWaiting`` in api.js.
  const waiting = isWaiting(state);
  statePill.className = `pill ${variant}`;
  statePill.innerHTML = `<span class="dot ${variant}${waiting ? " pulse" : ""}"></span>${esc(stateLabel(state))}`;

  // Live uptime: store base so the 1s ticker can interpolate. Tick
  // only when the run is in flight — RUNNING (active motion), PAUSED
  // (operator paused mid-run, wall clock still counts), or PARKING
  // (graceful wrap-up). On IDLE the run has finished and the server's
  // uptime_s is the frozen final value, so leave _uptimeAt null and
  // the ticker simply leaves the display alone.
  const isInRun = ["RUNNING", "ACTIVE", "PAUSED", "PARKING"]
    .includes((state || "").toUpperCase());

  // Tab favicon mirrors the state pill so an operator with multiple
  // workspaces open in tabs can spot which one needs attention from
  // the tab strip alone (green = running, amber = paused/parking,
  // red = error/offline, gray = not launched).
  _setFaviconForState(state, variant, isInRun);
  if (st?.uptime_s != null) {
    _uptimeBase = Number(st.uptime_s);
    _uptimeAt   = isInRun ? performance.now() : null;
    uptimeVal.textContent = fmtUptime(_uptimeBase) || "Not started";
  } else {
    _uptimeBase = null;
    _uptimeAt = null;
    uptimeVal.textContent = "Not started";
  }
  // Track previous state so we can detect transitions (e.g. reload
  // run params when going NOT_LAUNCHED → IDLE after a fresh Launch).
  const prevUpper = (_lastState || "").toUpperCase();
  const curUpper  = state.toUpperCase();
  _lastState = state;
  const wasSetup = _setup;
  if (launched || curUpper === "NOT_LAUNCHED") _setup = !launched;
  // Main and Parameters: before the run the pendant opens on Parameters
  // (set up, launch), once it is up on Main (the project's screen). A
  // section the operator chose (View, Devices) stays put.
  const nowLaunched = isLaunched(state);
  if (!prevUpper || _setup !== wasSetup) {
    if (_pendantTab === "project" || _pendantTab === "params") _pendantTab = nowLaunched ? "project" : "params";
    if (curUpper === "NOT_LAUNCHED") mountMainPreview();
    _applyPendantTab();
  }
  // Crossing into or out of a launched run swaps the Parameters tab
  // between run setup (before) and what the run was started with.
  if (_pendantMode && _setup !== wasSetup) {
    renderPendantParams(true);
    _applyPendantTab();
  }
  startedVal.textContent = fmtTimestamp(st?.started_at) || "Not started";

  if (st?.last_error) {
    lastErrRow.style.display = "";
    lastErrVal.textContent   = st.last_error;
    lastErrVal.title         = st.last_error;
  } else {
    lastErrRow.style.display = "none";
  }

  // Accent the project's head row with the state colour
  $("deskHead")?.setAttribute("data-state", variant);

  // Steps panel is purely a live view — when the workspace dies, the
  // panel resets cleanly to "No steps yet". History lives in the
  // timestamped log file under <project_dir>/log/workspace.log; the
  // project card's "Last run" indicator and the LOGS panel here are
  // the durable surfaces. This avoids a stale half-rendered timeline
  // after a kill that no longer reflects what's running.
  renderStep(st?.step, running);
  updateProgress(st?.step?.progress, launched);
  _replanAvail = { ok: !!st?.replan_ok, why: st?.replan_why || "" };
  _clearOk = !!st?.clear_ok;
  _simSpeed = { ok: !!st?.speed_ok, v: Number(st?.speed) || 1 };
  setReplan(st?.replan || null);
  renderControls(state, launched, running);
  updateIframe(state, launched);
  if (typeof updatePendantUI === "function") updatePendantUI();
  if (typeof updateOperatorActionsGate === "function") updateOperatorActionsGate(state);
  renderLaunchCard();

  // Reload run params on state change (e.g. NOT_LAUNCHED → IDLE after launch)
  if (prevUpper !== curUpper) {
    // Invalidate the cached launch_config — a fresh Launch may have
    // pulled in an edited launch.yaml, so the schema could differ
    // from the prior session.
    _invalidateLaunchConfig();
    loadRunParams();
    // A Start writes a new record (run_kwargs / run_started): the
    // Parameters tab picks it up; same record, no rebuild.
    if (_pendantMode && isLaunched(state)) renderPendantParams();
  }
}

let _prevStepCount = 0;
// The timeline's tail as this tab knows it — Runtime.STEP_MAX entries at
// most, the same cap the runtime keeps — and the run's step total.
const STEP_TAIL_MAX = 1000;
let _stepsTail = [];
let _stepsTotal = 0;
let _prevStepRunning = false;
// Steps start collapsed — auto-expands when the first step arrives.
// Matches the empty-by-default behaviour for Devices below.
let _stepsExpanded = false;

// Open or close a .fold body (base.css): its height eases, the header's
// chevron turns with it. Every collapsible section and card goes
// through here — none snaps with display:none.
function setFold(fold, open, chev) {
  if (fold) fold.classList.toggle("shut", !open);
  if (chev) chev.classList.toggle("open", open);
}

// ── Multiplexed runtime WS ──────────────────────────────────────────
//
// Single connection to ``/ws`` on the workspace process that carries
// steps + status + devices + operator-actions as ``{type, payload}``
// envelopes. Replaces the four legacy connections (connectStepWS,
// connectRuntimeStatusWS, connectDevicesWS, connectOpActionsWS) at
// the admin page.
//
// Legacy endpoints stay live on the server for back-compat — the
// orchestrator's per-workspace subscriber + the 3D viewer still
// connect to ``/ws/status``, and external monitoring tools (if any)
// keep working unchanged. See docs/internal/ws-multiplexing-plan.md.

let _muxWs = null;
let _muxWsUrl = "";
let _muxWsClosed = true;
let _muxWsRetryMs = 1000;
// Tracks the mux WS's live health (true between onopen and onclose).
// The adaptive poll reads this alongside the orchestrator status WS's
// ``_wsConnected``: when both are alive, polling drops to logs-only;
// when either is down, the HTTP poll picks up the gap.
let _muxWsAlive = false;

function connectWs(runtimeUrl) {
  // Cache the base URL for the HTTP recover POST in recoverDevice().
  _devicesUrl = runtimeUrl;
  const wsUrl = runtimeUrl.replace(/^http/, "ws") + "/ws";
  if (_muxWs && _muxWsUrl === wsUrl) return;
  disconnectWs();
  _muxWsUrl = wsUrl;
  _muxWsClosed = false;
  _muxWsRetryMs = 1000;
  _devices.clear();
  _devicesSettled.clear();          // its outages are its own, not the last runtime's
  _devicesKnown = false;            // a new runtime: nothing reported yet
  _opActionsKnown = false;
  renderDevicesPanel();
  renderOperatorActionsPanel();
  _tryMuxWs();
  // HTTP seed for the devices map — defensive. The mux WS sends a
  // devices_snapshot envelope on open, but the seed lands faster when
  // the WS handshake takes a moment, so the operator never sees an
  // empty Devices panel after Launch.
  fetch(`/orchestrator/api/workspace/${encodeURIComponent(wsName)}/devices`)
    .then(r => r.ok ? r.json() : null)
    .then(payload => {
      if (!payload || !Array.isArray(payload.devices)) return;
      _devicesKnown = true;
      for (const d of payload.devices) { _devices.set(d.id, d); downEdge(_devicesSettled, d); }
      renderDevicesPanel();
    })
    .catch(() => {});
}

function _tryMuxWs() {
  if (_muxWsClosed || !_muxWsUrl) return;
  const ws = new WebSocket(_muxWsUrl);
  _muxWs = ws;
  ws.onopen = () => {
    _muxWsRetryMs = 1000;
    _muxWsAlive = true;
  };
  ws.onmessage = (e) => {
    try {
      const env = JSON.parse(e.data);
      _dispatchMuxMessage(env);
    } catch {}
  };
  ws.onclose = () => {
    _muxWsAlive = false;
    _dvConnectionLost();
    if (_muxWsClosed) return;
    setTimeout(_tryMuxWs, _muxWsRetryMs);
    _muxWsRetryMs = Math.min(_muxWsRetryMs * 1.5, 8000);
  };
  ws.onerror = () => ws.close();
}

function disconnectWs() {
  _muxWsClosed = true;
  _muxWsAlive = false;
  if (_muxWs) { try { _muxWs.close(); } catch {} _muxWs = null; }
  _muxWsUrl = "";
  _devicesKnown = false;            // no runtime: the lists say so, not "none"
  _opActionsKnown = false;
  setRunStatus(null);
  renderDevicesPanel();
  renderOperatorActionsPanel();
}


// ── HMI widgets (hmi.j2 → rt.op values) ─────────────────────────────
// The project DECLARES widgets; the platform renders them. One entry
// per widget in the registry below — adding a widget is one entry and
// one doc row, with no change to the loader, the transport, or any
// project (the operator_actions precedent).
//
// Values arrive on the ``op_state`` envelope: a snapshot on connect,
// then deltas. Widgets re-read from ``_opValues`` on every change.
const _opValues = {};
let _opRev = -1;
let _hmiSpec = null;
// Whether the runtime has told us what pendant this project has. Until
// it has, the frame's ACTIVE ROUTINE panel stays hidden: a project
// screen may be about to switch it off, and a panel that shows for one
// frame and then vanishes reads as a glitch.
let _hmiSpecKnown = false;

// THE rule for the frame's ACTIVE ROUTINE panel — every path that toggles
// it (status ticks, tab switches, the project screen loading) asks this
// and nothing else, so no path can show it on a guess and have another
// take it away a frame later. Wanted only once we KNOW: never before
// the pendant spec has arrived, and for a project screen never before
// its module has loaded and not said ``hero: false``.
function heroWanted() {
  if (!_hmiSpecKnown) return false;
  const projectScreen = !!(_hmiSpec && _hmiSpec.kind === "file");
  return projectScreen ? (!!_hmiHost && _hmiHost.hero === true) : true;
}
let _hmiBuilt = false;

const HMI_WIDGETS = {
  // Big headline — the one line an operator reads from across the room.
  state(w) {
    const el = document.createElement("div");
    el.className = "hmi-state";
    el.dataset.bind = w.bind || "state";
    return { el, update: v => { el.textContent = (v ?? "—"); } };
  },
  // Large number + label + unit.
  stat(w) {
    const el = document.createElement("div");
    el.className = "hmi-stat";
    const v = document.createElement("div");
    v.className = "hmi-stat-v";
    const l = document.createElement("div");
    l.className = "hmi-stat-l";
    l.textContent = w.label || w.bind || "";
    el.appendChild(v); el.appendChild(l);
    return {
      el,
      update: val => {
        v.textContent = "";
        const num = document.createTextNode(val === undefined || val === null ? "—" : String(val));
        v.appendChild(num);
        if (w.unit && val !== undefined && val !== null) {
          const u = document.createElement("small");
          u.textContent = w.unit;
          v.appendChild(u);
        }
      },
    };
  },
};

// Per-item audit table — every rt.record() row, live. Bound to the
// platform's RECORD store, not to an op key (the one catalog widget
// that is): ``columns:`` picks and orders the fields, default every
// field in first-seen order; ``label:`` names the card. Values are
// written as text nodes only — a record value is data, never markup.
HMI_WIDGETS.records = function (w) {
  const el = document.createElement("div");
  el.className = "hmi-records";
  const head = document.createElement("div");
  head.className = "hmi-records-head";
  const title = document.createElement("span");
  title.textContent = w.label || "Records";
  const link = document.createElement("a");
  link.textContent = "CSV";
  link.href = (_devicesUrl || "").replace(/\/$/, "") + "/records.csv";
  head.appendChild(title); head.appendChild(link);
  const scroll = document.createElement("div");
  scroll.className = "hmi-records-scroll";
  const table = document.createElement("table");
  scroll.appendChild(table);
  const empty = document.createElement("div");
  empty.className = "hmi-records-empty";
  empty.textContent = "No records yet";
  el.appendChild(head); el.appendChild(scroll); el.appendChild(empty);
  return {
    el,
    records: true,
    update(recs, cols) {
      const items = Object.keys(recs || {});
      const columns = (Array.isArray(w.columns) && w.columns.length) ? w.columns : (cols || []);
      table.textContent = "";
      empty.hidden = items.length > 0;
      scroll.hidden = items.length === 0;
      if (!items.length) return;
      const thead = table.createTHead();
      const hr = thead.insertRow();
      for (const c of ["item", ...columns]) {
        const th = document.createElement("th");
        th.textContent = c;
        hr.appendChild(th);
      }
      const tbody = table.createTBody();
      for (const item of items) {
        const rec = recs[item] || {};
        const tr = tbody.insertRow();
        tr.insertCell().textContent = item;
        for (const c of columns) {
          const v = rec[c];
          tr.insertCell().textContent =
            (v === undefined || v === null) ? "" : (typeof v === "object" ? JSON.stringify(v) : String(v));
        }
      }
    },
  };
};

let _hmiInstances = [];

function buildHmi(spec) {
  const host = $("pendantHmi");
  host.classList.remove("project");
  if (!host) return;
  _hmiInstances = [];
  host.innerHTML = "";
  // the Main screen shown before launch (mountMainPreview) goes too
  ++_hmiMountSeq;
  if (host.shadowRoot) host.shadowRoot.innerHTML = "<slot></slot>";   // the widgets are light DOM
  const widgets = (spec && spec.widgets) || [];
  if (!widgets.length) { _applyPendantTab(); return; }
  // Stats sit together in a row; everything else stacks in order.
  let statRow = null;
  for (const w of widgets) {
    const make = HMI_WIDGETS[w.widget];
    if (!make) continue;                    // server already warned
    const inst = make(w);
    inst.bind = w.bind || w.widget;
    if (w.widget === "stat") {
      if (!statRow) {
        statRow = document.createElement("div");
        statRow.className = "hmi-stat-row";
        host.appendChild(statRow);
      }
      statRow.appendChild(inst.el);
    } else {
      statRow = null;
      host.appendChild(inst.el);
    }
    inst.detailBind = w.detail || null;
    _hmiInstances.push(inst);
    if (inst.records) inst.update(_records, _recordColumns);
    else inst.update(inst.platform ? undefined : _opValues[inst.bind],
                     inst.detailBind ? _opValues[inst.detailBind] : undefined);
  }
  _hmiBuilt = true;
  // What the Main pane holds changed; whether it SHOWS is the tab's call.
  _applyPendantTab();
}


// ── The project's own screen ────────────────────────────────────────
// ``hmi: hmi/pendant.html`` (or .js) in launch.yaml means the PROJECT
// ships its UI and the platform just hosts it. Nothing about that
// screen lives in the platform — no widget for it, no CSS for it.
//
// What the host guarantees:
//   * a SHADOW ROOT — the project's CSS cannot leak out (it can never
//     restyle Kill or the rail) and platform CSS cannot surprise it;
//   * DESIGN TOKENS still reach in — CSS custom properties inherit
//     through the shadow boundary, so var(--accent) / var(--space-3)
//     work and the screen follows the light/dark toggle for free;
//   * live values — rt.op deltas are applied to the bindings below,
//     or handed to the module's update() for the JS shape.
//
// Declarative bindings for the HTML shape (no JS needed):
//   data-bind="key"                  → element text = value
//   data-bind="key" data-unit="g"    → value + unit
//   data-bind-map="key" data-slot="A1"
//                                    → data-state attribute = map[A1]
//                                      (style it in your own CSS)
//   data-bind-attr="key" data-attr="src"  → sets any attribute
let _hmiHost = null;      // {shadow, module|null, binds}
let _hmiMountSeq = 0;     // the latest mount wins (the preview vs the run's own)

// ``preview``: the files' base URL before launch — the orchestrator
// serves the declared screen's folder (as it does ``setup:``); the screen
// gets no live values and its invoke() answers that nothing is running.
async function mountProjectPendant(spec, preview) {
  const el = $("pendantHmi");
  if (!el || !spec || !spec.src) return;
  const seq = ++_hmiMountSeq;
  el.innerHTML = "";
  // Visibility is NOT set here. _applyPendantTab is the one place that
  // decides which pane shows, from the active tab and the run state;
  // revealing the host directly put the Main pane on screen under the
  // Devices tab the operator had switched to while the run came up
  // (bench, 2026-10-09). The mount changes what the pane holds and
  // asks the tab to re-apply below.
  // A project screen gets the pane as a blank: the host becomes a plain
  // block the width of the pane that fills its height and imposes no
  // layout — no width cap, no column, no gap, no centring. The screen
  // lays itself out (hmi-guide §4b). The fallback widgets keep the
  // host's own column layout.
  el.classList.add("project");
  const shadow = el.shadowRoot || el.attachShadow({ mode: "open" });
  shadow.innerHTML = "";
  // ``hero`` — the project screen's say over the frame's ACTIVE ROUTINE
  // panel (current step + progress bar, pinned under the tabs). A JS
  // screen that already tells the operator where the run is exports
  // ``hero: false`` and the panel stays hidden on its tab; default on.
  // null until the module has loaded: the panel is not shown on a guess
  // and then taken away.
  _hmiHost = { shadow, module: null, binds: [], hero: null };

  const base = (preview || _devicesUrl || "").replace(/\/$/, "");
  const url = p => (base ? base + p : p);

  try {
    if (spec.css) {
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = url(spec.css);
      shadow.appendChild(link);
    }
    if (spec.kind_hint === "js") {
      const mod = await import(/* webpackIgnore: true */ url(spec.src));
      if (seq !== _hmiMountSeq) return;
      const def = mod.default || mod;
      _hmiHost.module = def;
      _hmiHost.hero = def.hero !== false;
      if (def.css) {
        const st = document.createElement("style");
        st.textContent = def.css;
        shadow.appendChild(st);
      }
      const scene = await loadScene(wsName);
      const api = {
        scene,                  // the declared scene, read-only (kwargs.js loadScene)
        get values() { return { ..._opValues }; },
        // rt.record — the per-item audit rows. Read once at mount, then
        // subscribe: every delta hands the whole current table back.
        get records() { return _recordsCopy(); },
        onRecords(cb) { (_hmiHost.recordCbs ||= []).push(cb); },
        get theme() { return document.documentElement.getAttribute("data-theme") || "dark"; },
        onTheme(cb) { (_hmiHost.themeCbs ||= []).push(cb); },
        // The same operator-action path the platform buttons use — a
        // project screen can trigger declared actions, nothing more.
        invoke(component, method) {
          return preview ? Promise.resolve({ ok: false, msg: "The project is not launched" })
                         : runOperatorAction(component, method);
        },
        // A runtime path (an rt.asset's /op/asset/... from rt.op) as a URL
        // the screen can load — the runtime server's, not this page's.
        url(path) { return url(path); },
      };
      if (seq !== _hmiMountSeq) return;
      if (typeof def.mount === "function") await def.mount(shadow, api);
      if (typeof def.update === "function") def.update({ ..._opValues });
    } else {
      const res = await fetch(url(spec.src));
      const html = await res.text();
      if (seq !== _hmiMountSeq) return;
      const wrap = document.createElement("div");
      wrap.innerHTML = html;
      shadow.appendChild(wrap);
      _hmiHost.binds = [
        ...shadow.querySelectorAll("[data-bind],[data-bind-map],[data-bind-attr]"),
      ];
      _hmiHost.hero = true;          // the HTML shape has no say
      applyProjectHmiValues();
    }
  } catch (err) {
    if (_hmiHost) _hmiHost.hero = true;   // nothing of the project's to defer to
    console.error("project HMI failed to load:", err);
    const note = document.createElement("div");
    note.style.cssText = "padding:16px;color:var(--muted);font:14px system-ui";
    note.textContent = "This project's HMI failed to load — see the console. "
                     + "The run is unaffected.";
    shadow.appendChild(note);
  }
  // The screen's say over the frame is known now — apply it at once, not
  // on the next status tick — and the pane shows only if its tab is the
  // active one.
  updatePendantUI();
  _applyPendantTab();
}

// Main before launch: the project's own screen (launch.yaml ``pendant:``,
// a .js / .html file) from its files, with no live values; the running
// project mounts it live once launched. No such screen: the pane empties
// and Main shows its note (_applyPendantTab).
async function mountMainPreview() {
  let j;
  try { j = await _getLaunchConfig(); } catch (_) { return; }
  if (isLaunched(_lastState)) return;                 // the run came up meanwhile
  const spec = j && j.pendant_screen;
  if (spec) { mountProjectPendant(spec, `/orchestrator/api/workspace/${encodeURIComponent(wsName)}/pendant`); return; }
  ++_hmiMountSeq;
  const el = $("pendantHmi");
  if (el) { el.innerHTML = ""; el.classList.remove("project"); if (el.shadowRoot) el.shadowRoot.innerHTML = ""; }
  _hmiHost = null;
  _applyPendantTab();
}

function applyProjectHmiValues() {
  if (!_hmiHost) return;
  // JS shape: hand the module the values and let it decide.
  if (_hmiHost.module) {
    try {
      if (typeof _hmiHost.module.update === "function") {
        _hmiHost.module.update({ ..._opValues });
      }
    } catch (err) { console.error("HMI update() threw:", err); }
    return;
  }
  // HTML shape: the platform does the binding.
  for (const el of _hmiHost.binds) {
    try {
      const k = el.dataset.bind;
      if (k) {
        const v = _opValues[k];
        el.textContent = (v === undefined || v === null)
          ? "" : String(v) + (el.dataset.unit ? " " + el.dataset.unit : "");
      }
      const mk = el.dataset.bindMap;
      if (mk) {
        const m = _opValues[mk] || {};
        const slot = el.dataset.slot;
        el.setAttribute("data-state", (slot && m[slot]) ? String(m[slot]) : "empty");
      }
      const ak = el.dataset.bindAttr;
      if (ak && el.dataset.attr) {
        const v = _opValues[ak];
        if (v === undefined || v === null) el.removeAttribute(el.dataset.attr);
        else el.setAttribute(el.dataset.attr, String(v));
      }
    } catch (_) {}
  }
}

// Theme toggle reaches project modules that draw (canvas, images).
new MutationObserver(() => {
  const t = document.documentElement.getAttribute("data-theme") || "dark";
  for (const cb of (_hmiHost && _hmiHost.themeCbs) || []) {
    try { cb(t); } catch (_) {}
  }
}).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

function applyOpState(payload) {
  if (!payload) return;
  // A gap in ``rev`` means we missed a delta — ask for the full state
  // rather than leave a stale number on an operator's screen.
  if (payload.snapshot) {
    for (const k of Object.keys(_opValues)) delete _opValues[k];
  } else if (_opRev >= 0 && typeof payload.rev === "number" && payload.rev !== _opRev + 1) {
    _resyncOpState();
  }
  if (typeof payload.rev === "number") _opRev = payload.rev;
  for (const [k, v] of Object.entries(payload.set || {})) _opValues[k] = v;
  for (const k of payload.unset || []) delete _opValues[k];
  for (const inst of _hmiInstances) {
    if (!inst.platform && !inst.records) {
      inst.update(_opValues[inst.bind],
                  inst.detailBind ? _opValues[inst.detailBind] : undefined);
    }
  }
  // The Watch tab's two keys are the platform's own, and ``watchers``
  // changes with every picture: the project's screen is not redrawn for them.
  const changed = [...Object.keys(payload.set || {}), ...(payload.unset || [])];
  const watch = k => k === "watchers" || k === "run_events" || k === "recordings_n";
  if (payload.snapshot || !changed.every(watch)) applyProjectHmiValues();
  if (payload.snapshot || changed.some(watch)) renderWatch();
  if (payload.snapshot || "notice" in (payload.set || {}) || (payload.unset || []).includes("notice")) {
    renderNotice();
  }
}

// ── Watch tab (pendant) ─────────────────────────────────────────────
// The Devices tab's shape: a list on the left, the selected one on the
// right. In the list: LIVE — each camera the scene gives a live view
// (camera_cfg.live: the component snapshot's ``live``), the picture as it
// is, and under it each watcher of the run that looks through it (rt.op
// ``watchers``, workspace.bt.watcher), the same picture with its area and
// what it finds — and EVENTS, what happened in this run, newest first
// (GET /events, workspace.episode), and RECORDINGS, what a camera's Record
// button or the project kept of its live video (GET /recordings,
// workspace.recordings); rt.op ``run_events`` / ``recordings_n`` is a new
// number each time they change). A video is read only for the one camera
// on screen. Each part is drawn only when what it says changed, so a
// finger never loses its button and a video is not started again.
let _wtSel = null;          // "c:<camera>" | "w:<watcher>" | "e:<the event's time>" | "r:<the recording's file>"
let _wtEdit = null;         // {key, corners} while a watcher's area is drawn
let _wtEvents = [], _wtRecs = [];
const _wtN = {};                            // of each list: the number it was asked at; "asking"
const _wtFolded = new Set();                // "live" | "events" | "recordings"
const _wtSig = {};
const _wtPut = (id, html) => { if (_wtSig[id] !== html) { _wtSig[id] = html; $(id).innerHTML = html; } };
const _wtBase = () => (_devicesUrl || "").replace(/\/$/, "");
// THE LIVE PICTURE is the camera's video from its vision server
// (dorna_vision/server/live.py), in go2rtc's own player, served there
// too. It plays while it is on screen, once for each camera.
let _wtVideo = null;            // {at: its address, el: the player}
function _wtPlay(live) {
  const host = ["127.0.0.1", "localhost"].includes(live.ip) ? location.hostname : live.ip;
  const at = `${host}:${live.port}/live/ws?camera=${encodeURIComponent(live.camera)}`;
  if (_wtVideo?.at === at) return;
  _wtStopVideo();
  const mine = _wtVideo = { at, el: null };
  import(`http://${host}:${live.port}/live/player.js`).then(({ VideoRTC }) => {
    if (_wtVideo !== mine) return;
    if (!customElements.get("live-video")) customElements.define("live-video", class extends VideoRTC {});
    const el = mine.el = document.createElement("live-video");
    Object.assign(el, { mode: "webrtc,mse", media: "video", RECONNECT_TIMEOUT: 3000, pcConfig: { ...el.pcConfig, iceServers: [] } });
    $("wtLive").append(el);
    Object.assign(el.video, { controls: false, muted: true });
    el.video.addEventListener("loadeddata", renderWatch);
    el.src = `ws://${at}`;
  }).catch(() => setTimeout(() => { if (_wtVideo === mine) { _wtVideo = null; renderWatch(); } }, 3000));
}
function _wtStopVideo() {
  _wtVideo?.el?.remove();
  _wtVideo = null;
  _wtLinesOff();
}
// CAD LINES: the scene's edges over the picture, live, as this camera sees
// them: the 3D viewer's own page, see-through (index.html ``?camera=``). It
// asks where the camera really stands (GET /lens_view: a fit on the fixture
// plates) each time it opens. Drawn by the browser; closed, it costs nothing.
let _wtLinesOn = localStorage.getItem("wt_lines") === "on";
let _wtLines = null;            // {cam, el, why: null until it answered}
function _wtLinesOff() {
  _wtLines?.el.remove();
  _wtLines = null;
}
function _wtDrawLines(cam, pictured) {
  if (!_wtLinesOn || !pictured || _wtLines?.cam !== cam.name) _wtLinesOff();
  if (!_wtLinesOn || !pictured || _wtLines) return;
  const el = document.createElement("iframe");
  const color = getComputedStyle(document.documentElement).getPropertyValue("--cad-line").trim();
  el.src = `${_wtBase()}/?camera=${encodeURIComponent(cam.name)}&color=${encodeURIComponent(color)}`;
  el.title = "The scene's CAD lines over the picture";
  el.tabIndex = -1;
  _wtLines = { cam: cam.name, el, why: null };
  $("wtLines").append(el);
}
window.addEventListener("message", e => {
  if (e.data?.type !== "lines" || !_wtLines || e.source !== _wtLines.el.contentWindow) return;
  if (e.data.error) { _wtSetLines(false); toast(`No CAD: ${e.data.error}`, "warn"); }
  else { _wtLines.why = e.data.why; _wtLines.el.classList.add("found"); }
  renderWatch();
});
function _wtSetLines(on) {
  _wtLinesOn = on;
  localStorage.setItem("wt_lines", on ? "on" : "off");
}
// What lies on the picture itself: that it is live, its CAD lines, full screen.
function _wtBar(pictured) {
  if (!pictured || _wtEdit) return "";
  const icon = d => `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const full = !!document.fullscreenElement, wait = _wtLines && _wtLines.why === null;
  return `<span class="wt-now"><span class="dot ok"></span>LIVE</span>
    <button class="sq${wait ? " cmd-busy" : ""}" data-wt-pic="lines" aria-pressed="${_wtLinesOn}" title="${_wtLinesOn ? "Hide the CAD" : "Show the CAD"}" aria-label="CAD">${icon('<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="M3.27 6.96 12 12.01l8.73-5.05M12 22.08V12"/>')}</button>
    ${document.fullscreenEnabled ? `<button class="sq" data-wt-pic="full" title="${full ? "Leave full screen" : "Full screen"}" aria-label="${full ? "Leave full screen" : "Full screen"}">${icon(full
      ? '<path d="M9 3v6H3M15 3v6h6M9 21v-6H3M15 21v-6h6"/>' : '<path d="M3 9V3h6M21 9V3h-6M3 15v6h6M21 15v6h-6"/>')}</button>` : ""}`;
}
const _wtShown = () => _pendantMode && _pendantTab === "watch";
// LIVE's entries: {id, title, cam: {name, title, type, live}, w: the watcher or null}.
function _wtLives() {
  const watchers = _opValues.watchers || [];
  const names = new Set([..._opComponents.filter(c => c.live).map(c => c.name), ...watchers.map(w => w.camera)]);
  const cams = [...names].map(name => {
    const c = _opComponents.find(x => x.name === name);
    return { name, title: c?.label || name, type: c?.type, live: c?.live || null };
  }).sort((a, b) => a.title.localeCompare(b.title));
  return cams.flatMap(cam => [...(cam.live ? [{ id: `c:${cam.name}`, title: cam.title, cam, w: null }] : []),
    ...watchers.filter(w => w.camera === cam.name).map(w => ({ id: `w:${w.key}`, title: w.name, cam, w }))]);
}
const _wtLive = () => _wtLives().find(l => l.id === _wtSel) || null;
const _wtTitle = name => _opComponents.find(c => c.name === name)?.label || name;      // a camera's
const _wtRec = () => _wtRecs.find(x => `r:${x.file}` === _wtSel) || null;
const _wtRecording = name => _wtRecs.filter(x => x.camera === name && x.state === "recording");
const _wtEvent = () => _wtEvents.find(e => `e:${e.t}` === _wtSel) || null;
function _wtMarks(w) {
  if (w?.size) $("wtFound").setAttribute("viewBox", `0 0 ${w.size[0]} ${w.size[1]}`);
  _wtPut("wtFound", w?.size && !_wtEdit ? w.found.map(c => `<polygon points="${c.map(p => p.join(",")).join(" ")}"/>`).join("") : "");
}
const _wtLayer = roiLayer($("wtRoi"), {
  size: () => _wtLive()?.w?.size || null,
  regions: () => _wtEdit ? (_wtEdit.corners.length ? [_wtEdit.corners] : []) : _wtLive()?.w?.corners || [],
  editable: () => !!_wtEdit,
  change: (c) => { _wtEdit.corners = c; renderWatch(); },
  done: () => $("wtTop").querySelector('[data-wt-do="save"]').click(),
});
// a watcher's state -> its colour, its word, what the page says
const WT_STATE = {
  starting: ["off", "Starting", "Finding the area to watch."],
  watching: ["ok", "Watching", ""],
  stopped: ["warn", "Stopped the robot", ""],
  off: ["off", "Off", "It does not look. A new launch switches it on again."],
  down: ["bad", "Not watching", ""],
  sim: ["sim", "Simulation", "The camera is simulated: nothing is watched."],
};

// The run's events and the recordings, asked for when they changed and
// somebody looks.
async function _wtAsk(what, op, take) {
  const n = _opValues[op] ?? 0;                 // none yet: there may be earlier ones
  if (_wtN[what] === "asking" || n === _wtN[what]) return;
  _wtN[what] = "asking";
  try {
    const r = await (await fetch(`${_wtBase()}/${what}`)).json();
    take(r[what].reverse()); _wtN[what] = r.n;
  } catch { _wtN[what] = null; setTimeout(renderWatch, 1000); return; }
  renderWatch();
}

const _wtItem = (key, cls, name, sub) => `<div class="dv-item${key === _wtSel ? " sel" : ""}" role="tab" tabindex="0" aria-selected="${key === _wtSel}" data-wt="${escAttr(key)}">
    ${cls ? `<span class="dot ${cls}"></span>` : ""}<div class="dv-it"><div class="nm">${escHtml(name)}</div><div class="sb">${escHtml(sub)}</div></div></div>`;
// A foldable group of the list: its name, how many it holds, its items.
const _wtGroup = (key, name, items, none) => {
  const shut = _wtFolded.has(key);
  return `<section class="wt-g"><button class="dv-gh" data-wt-fold="${key}" aria-expanded="${!shut}">${_dvChev(!shut)}<span>${name}</span><span class="n">${items.length}</span></button>
    <div class="fold${shut ? " shut" : ""}"><div class="fold-in">${items.join("") || `<div class="dv-empty">${none}</div>`}</div></div></section>`;
};

const _wtLiveItem = ({ id, title, cam, w }) => w ? _wtItem(id, WT_STATE[w.state][0], title, `${WT_STATE[w.state][1]} · ${cam.title}`)
  : _wtItem(id, cam.live.simulation ? "sim" : "ok", title, cam.live.simulation ? "Simulation" : "Live view");
const _wtList = () => _wtGroup("live", "Live", _wtLives().map(_wtLiveItem), "No live camera")
    + _wtGroup("events", "Events", _wtEvents.map(x => _wtItem(`e:${x.t}`, "", x.title,
      `${DornaTime.clock(x.t, true)}${x.action ? ` · ${x.action}` : ""}`)), "No events in this run")
    + _wtGroup("recordings", "Recordings", _wtRecs.map(x => _wtItem(`r:${x.file}`, x.state === "recording" ? "bad" : "", x.title,
      `${DornaTime.clock(x.t, true)}${x.state === "saved" && x.seconds ? ` · ${DornaTime.took(x.seconds)}` : ""} · ${_wtTitle(x.camera)}`)), "No recordings");

function renderWatch() {
  if (!_wtShown()) return;
  _wtAsk("events", "run_events", l => { _wtEvents = l; });
  _wtAsk("recordings", "recordings_n", l => { _wtRecs = l; });
  if (!_wtLive() && !_wtEvent() && !_wtRec()) _wtSel = _wtLives()[0]?.id || (_wtEvents.length ? `e:${_wtEvents[0].t}` : null);
  const live = _wtLive(), ev = _wtEvent(), rec = _wtRec();
  if (_wtEdit && _wtEdit.key !== live?.w?.key) _wtEdit = null;
  _wtPut("wtItems", _wtList());
  $("wtStage").hidden = !live;
  if (!live) _wtStopVideo();
  $("wtClip").hidden = !ev && !rec;
  if (!ev && !rec) _wtPut("wtClip", "");                 // the video ends with its page
  if (live) _wtDrawLive(live);
  else if (ev) _wtDrawEvent(ev);
  else if (rec) _wtDrawRec(rec);
  else {
    _wtPut("wtTop", ""); _wtPut("wtFrom", "");
    _wtPut("wtWhy", "No camera has a live view, and nothing happened in this run. A camera gets its live view in the scene: camera_cfg, live: true.");
  }
}

// The camera's picture; a watcher's page adds what it does and its area.
function _wtDrawLive({ title, cam, w }) {
  const stage = $("wtStage"), live = cam.live;
  if (live && !live.simulation) _wtPlay(live); else _wtStopVideo();
  const video = _wtVideo?.el?.video, pictured = video?.readyState >= 2;
  stage.classList.toggle("empty", !pictured);
  $("wtNone").textContent = !live ? "This camera has no live view. The scene gives it one: camera_cfg, live: true."
    : live.simulation ? "The camera is simulated: there is no picture." : "Waiting for the first picture.";
  if (pictured && video.videoWidth) stage.style.setProperty("--wt-ratio", (video.videoWidth / video.videoHeight).toFixed(4));
  _wtMarks(w);
  _wtLayer.draw();
  _wtDrawLines(cam, pictured);
  _wtPut("wtBar", _wtBar(pictured));
  const id = [...(w ? [cam.title] : cam.title === cam.name ? [] : [cam.name]), cam.type].filter(Boolean).join(" · ");
  const [cls, word, says] = w ? WT_STATE[w.state] : [];
  _wtPut("wtTop", `<div class="dv-hd"><h2>${escHtml(title)}</h2>
      <div class="meta">${w ? `<span class="pill ${cls}"><span class="dot ${cls}"></span>${word}</span>` : _wtRecPills(cam)}<span class="id">${escHtml(id)}</span></div></div>
      ${w || !live.simulation ? `<div class="spacer"></div><div class="wt-acts">${w ? _wtButtons(w, pictured) : _wtRecordButton(cam)}</div>` : ""}`);
  const adrift = _wtLines?.why && `The CAD is drawn from where the scene puts this camera, not from where it was found: ${_wtLines.why}.`;
  const why = _wtEdit ? "Tap the picture to add a point. Drag a point to move it. Hold it to remove it." : [w?.why || says, adrift].filter(Boolean).join(" ");
  _wtPut("wtWhy", escHtml(why || "") || (w?.area === "whole" ? `<span class="msg-mark sm" data-level="warn">!</span>The fixture plates were not found: the whole picture is watched. Draw the polygon.` : ""));
  _wtPut("wtFrom", "");
  _wtTick();
}

function _wtButtons(w, pictured) {
  const n = _wtEdit?.corners.length;
  const icon = (d) => `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  return _wtEdit ? `<button class="btn" data-wt-do="cancel">Cancel</button>
      <button class="btn" data-wt-do="clear"${n ? "" : " disabled"}>Clear all</button>
      <button class="btn btn-primary" data-wt-do="save"${n >= 3 ? "" : " disabled"}>${icon('<polyline points="20 6 9 17 4 12"/>')}Save polygon</button>`
    : (w.state === "sim" ? "" : `${w.area === "own" ? `<button class="btn" data-wt-do="plates">Use the fixture plates</button>` : ""}
      <button class="btn" data-wt-do="edit"${pictured && w.size ? "" : " disabled"}>${icon('<path d="M12 20h9M16.5 3.5a2.121 2.121 0 013 3L7 19l-4 1 1-4 12.5-12.5z"/>')}Edit polygon</button>`)
      + `<label class="switch" title="Switch ${escAttr(w.name)} on or off"><input type="checkbox" data-wt-on aria-label="${escAttr(w.name)}"${w.on ? " checked" : ""}></label>`;
}

// What is being recorded of a camera, and the operator's own Record button.
// The clock ticks in place (_wtTick): a new second draws nothing again.
const WT_REC = "Recording";                 // Inspection.OPERATOR_RECORDING
const _wtRecPills = cam => _wtRecording(cam.name).map(x =>
  `<span class="pill bad"><span class="dot bad"></span>${escHtml(x.title)}</span>`).join("");
function _wtRecordButton(cam) {
  const mine = _wtRecording(cam.name).find(x => x.title === WT_REC);
  return mine ? `<button class="btn" data-wt-rec="off"><span class="wt-stop"></span>Stop · <span class="mono" data-wt-since="${mine.t}"></span></button>`
    : `<button class="btn" data-wt-rec="on"><span class="dot bad"></span>Record</button>`;
}
const _wtTick = () => document.querySelectorAll("#pendantWatchPane [data-wt-since]").forEach(el => {
  el.textContent = DornaTime.timer(Math.max(0, Date.now() / 1000 - el.dataset.wtSince));
});
setInterval(() => { if (_wtShown()) _wtTick(); }, 1000);

function _wtDrawRec(x) {
  const going = x.state === "recording";
  _wtPut("wtTop", `<div class="dv-hd"><h2>${escHtml(x.title)}</h2>
      <div class="meta"><span class="id">${escHtml([DornaTime.clock(x.t, true), !going && x.seconds && DornaTime.took(x.seconds), !going && x.mb && `${x.mb} MB`].filter(Boolean).join(" · "))}</span></div></div>
      ${going ? `<div class="spacer"></div><span class="pill bad"><span class="dot bad"></span><span class="mono" data-wt-since="${x.t}"></span></span>` : ""}`);
  _wtPut("wtWhy", x.why ? escHtml(`It ended by itself: ${x.why}`) : "");
  $("wtClip").classList.toggle("empty", x.state !== "saved");
  _wtPut("wtClip", x.state === "saved"
    ? `<div class="wt-pic"><video src="${escAttr(`${_wtBase()}/log/${x.file}`)}" controls preload="metadata" playsinline></video></div>`
    : `<div class="wt-none">${going ? "Recording. It plays here once it is stopped." : "Nothing was recorded."}</div>`);
  _wtPut("wtFrom", escHtml(_wtTitle(x.camera)));
  _wtTick();
}

// One video: the event's own camera's (a watcher's, the one it names),
// else the first one's that has one. What the others saw is in Files.
function _wtDrawEvent(e) {
  const cam = e.cameras.find(c => !c.error) || e.cameras[0];
  const waiting = e.stop && !e.resumed_at && _lastState === "PAUSED";
  _wtPut("wtTop", `<div class="dv-hd"><h2>${escHtml(e.title)}</h2>
      <div class="meta"><span class="id">${escHtml([DornaTime.clock(e.t, true), e.action,
        e.resumed_at && `paused ${DornaTime.took(e.resumed_at - e.t)}, then ${e.answer}`].filter(Boolean).join(" · "))}</span></div></div>
      <div class="spacer"></div><span class="pill ${e.stop ? "warn" : "off"}"><span class="dot ${e.stop ? "warn" : "off"}"></span>${waiting ? "Waiting for you" : e.stop ? "Stopped the robot" : "Noted"}</span>`);
  _wtPut("wtWhy", escHtml([e.text, cam?.error && `No video of this event: ${cam.error}`].filter(Boolean).join("\n")));
  if (cam?.size) $("wtClip").style.setProperty("--wt-ratio", (cam.size[0] / cam.size[1]).toFixed(4));
  $("wtClip").classList.toggle("empty", !cam?.video);
  _wtPut("wtClip", cam?.video
    ? `<div class="wt-pic"><video src="${escAttr(`${_wtBase()}/log/${e.folder}/${cam.video}`)}" controls preload="metadata" playsinline></video></div>`
    : `<div class="wt-none">${!cam ? "No video with this event." : cam.error ? "No picture." : "Saving the video…"}</div>`);
  const type = _opComponents.find(x => x.name === cam?.name)?.type;
  _wtPut("wtFrom", cam ? escHtml([cam.name, type].filter(Boolean).join(" · ")) : "");
}

async function _wtSend(key, body) {
  try { return await sendCmd("watcher", undefined, { key, ...body }); }
  catch (ex) { toast(ex.message, "warn"); return null; }
}
const _wtPick = e => {
  const fold = e.target.closest("[data-wt-fold]");
  if (fold) { _dvFlip(fold, _wtFolded, fold.dataset.wtFold, true); _wtSig.wtItems = _wtList(); return; }
  const b = e.target.closest("[data-wt]");
  if (b && b.dataset.wt !== _wtSel) { _wtSel = b.dataset.wt; renderWatch(); }
};
$("wtItems").addEventListener("click", _wtPick);
$("wtBar").addEventListener("click", e => {
  const act = e.target.closest("[data-wt-pic]")?.dataset.wtPic;
  if (act === "lines") { _wtSetLines(!_wtLinesOn); renderWatch(); }
  else if (act === "full") document.fullscreenElement ? document.exitFullscreen() : $("wtStage").requestFullscreen();
});
document.addEventListener("fullscreenchange", renderWatch);
$("wtItems").addEventListener("keydown", e => { if (e.target.matches("[data-wt]") && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); _wtPick(e); } });
$("wtTop").addEventListener("change", async e => {
  const w = _wtLive()?.w;
  if (!w || !e.target.matches("[data-wt-on]")) return;
  await _wtSend(w.key, { on: e.target.checked });
  delete _wtSig.wtTop; renderWatch();              // refused: back to what the run says
});
$("wtTop").addEventListener("click", async e => {
  const rec = e.target.closest("[data-wt-rec]"), cam = _wtLive()?.cam;
  if (rec && cam) {
    rec.disabled = true;                            // until the list says it (recordings_n)
    try { await sendCmd("record", undefined, { camera: cam.name, on: rec.dataset.wtRec === "on" }); }
    catch (ex) { toast(ex.message, "warn"); delete _wtSig.wtTop; renderWatch(); }
    return;
  }
  const b = e.target.closest("[data-wt-do]"), w = _wtLive()?.w;
  if (!b || !w) return;
  const act = b.dataset.wtDo;
  if (act === "edit") {
    const [W, H] = w.size, drawn = w.own?.corners;
    // the drawn polygon; else the rectangle around what is watched
    const pts = w.corners.length ? w.corners.flat() : [[W * .1, H * .1], [W * .9, H * .9]];
    const [x0, y0, x1, y1] = [0, 1].map(i => Math.min(...pts.map(p => p[i]))).concat([0, 1].map(i => Math.max(...pts.map(p => p[i]))));
    const now = typeof drawn?.[0]?.[0] === "number" ? drawn : [[x0, y0], [x1, y0], [x1, y1], [x0, y1]];
    _wtEdit = { key: w.key, corners: now.map(p => p.map(Math.round)) };
  } else if (act === "clear") _wtEdit.corners = [];
  else if (act === "cancel") _wtEdit = null;
  else {
    b.disabled = true;
    const r = await _wtSend(w.key, { corners: act === "save" ? _wtEdit.corners : [], size: w.size });
    if (r) {
      _wtEdit = null;
      if (!r.saved) toast("Used for this run only: this detection has no config file to keep it in.", "warn");
    }
    delete _wtSig.wtTop;
  }
  renderWatch();
});

// The section rail's Devices badge: how many of the Devices tab's dots
// are red (down), else amber (recovering) — the list's own states,
// counted where the list is drawn, so the two can never disagree.
let _devAttention = "";
function _setDevicesAttention(down, recovering) {
  const el = $("pendantDevBadge");
  const n = down || recovering;
  const key = n ? `${down ? "bad" : "warn"}:${n}` : "";
  if (!el || key === _devAttention) return;
  _devAttention = key;
  el.hidden = !n;
  el.textContent = n ? String(n) : "";
  el.classList.toggle("warn", !down && !!recovering);
  const tab = el.closest(".pendant-tab");
  if (tab) {
    const name = !n ? "Devices"
      : down ? `Devices — ${down} down` : `Devices — ${recovering} recovering`;
    tab.title = name;
    tab.setAttribute("aria-label", name);
  }
}

// The rail's Steps badge: the panel foot's own counts — faults (red),
// else warnings (amber) — so it says what the closed panel would.
let _stepsAttention = "";
function _setStepsAttention(warns, faults) {
  const el = $("pendantStepsBadge");
  const n = faults || warns;
  const key = n ? `${faults ? "bad" : "warn"}:${n}` : "";
  if (!el || key === _stepsAttention) return;
  _stepsAttention = key;
  el.hidden = !n;
  el.textContent = n ? String(n) : "";
  el.classList.toggle("warn", !faults && !!warns);
  const btn = el.closest(".pr-panel");
  if (btn) {
    const name = !n ? "Steps"
      : faults ? `Steps — ${faults} fault${faults === 1 ? "" : "s"}`
               : `Steps — ${warns} warning${warns === 1 ? "" : "s"}`;
    btn.title = name;
    btn.setAttribute("aria-label", name);
  }
}

// ── The operator notice (rt.notice) ─────────────────────────────────
// ``notice`` is the platform's rt.op key: {level, title, text, img,
// caption}. It is a QUESTION, drawn as a message (api.js notify, id
// "notice", ask): in the top bar's cards like every other message, on
// the desktop and the pendant alike, with its own Resume and Dismiss —
// nothing else closes it. The RUNTIME owns its lifetime: set during a
// pause, unset when the run leaves it — so this draws exactly what the
// key says, and runs only when the key changes (applyOpState), never on
// a status tick. ``clear`` (the robot stopped inside a station) adds
// Clear: it moves out. ``choices`` ([key, label] — a project's own
// question, Runtime.ask) are its buttons in the place of Resume; put
// away, it stays on the message line and the Start tile reads Answer
// (openAnswer). ``screen``: it is drawn by the project's own screen
// instead of the card (_mountRecover). Resume is the bar's own command (runPendantCmd, the
// device-fault gate included); Dismiss hides it until a different one.
const NOTICE_LEVELS = { warning: "Operator needed", error: "Run stopped", info: "Notice" };
const NOTICE_MSG_LEVEL = { warning: "warn", error: "bad", info: "info" };
const _noticeKey = n => JSON.stringify([n.level, n.title, n.text, n.img, n.caption, n.clear, n.choices, n.screen, n.info]);
let _noticeAck = null;       // the notice the operator dismissed (its key)
let _noticeShown = "";       // the notice on screen (its key)

// The launch card covers everything under the pendant's top bar: the
// sections, the Steps panel and the bottom bar wait with it, and its own
// Kill and Hide are what works. On the desktop it covers the page
// (.lc-page), unpositioned.
function _positionLaunchCard() {
  const el = $("launchCard");
  if (!el || el.style.display === "none") return;
  const r = _pendantMode ? document.querySelector(".pendant-region").getBoundingClientRect() : null;
  for (const k of ["top", "left", "width", "height"]) el.style[k] = r ? `${r[k]}px` : "";
}

function renderNotice() {
  const n = _opValues.notice;              // Runtime.notice's dict, or absent
  if (!n) _noticeAck = null;
  const key = n ? _noticeKey(n) : "";
  if (key !== _rvKey) _closeRecover();
  const asks = !!n?.choices?.length;
  const own = asks && !!n.screen && _rvNone !== key;   // on the project's own screen
  const away = asks && (own || key === _noticeAck);    // not a card: the line, and Answer
  const want = !n || (!asks && key === _noticeAck) ? "" : `${away}${key}`;
  if (want === _noticeShown) return;                   // nothing changed
  _noticeShown = want;
  if (_lastState) {                                    // the Start slot: Resume <-> Answer
    renderControls(_lastState, isLaunched(_lastState), isRunning(_lastState));
    updatePendantUI();
  }
  if (!want) { unnotify("notice"); return; }
  if (_isQuestionStep(_lastStepLabel)) unnotify("step");
  if (own) _mountRecover(n, key);
  const base = (_devicesUrl || "").replace(/\/$/, "");
  notify({
    id: "notice", ask: !away, open: away ? openAnswer : null,
    level: NOTICE_MSG_LEVEL[n.level], label: NOTICE_LEVELS[n.level],
    title: n.title, text: n.text, img: n.img ? base + n.img : "", caption: n.caption,
    actions: away ? [{ label: "Answer", primary: true, wire: (b) => b.addEventListener("click", openAnswer) }] : [
      ...(n.choices?.length
        ? n.choices.map(([key, label], i) => (
            { label, primary: i === 0, wire: (b) => wireCommand(b, "answer", () => runPendantCmd("answer", { answer: key }, label)) }))
        : [{ label: "Resume", primary: true, wire: (b) => wireCommand(b, "start", () => runPendantCmd("start")) }]),
      ...(n.clear ? [{ label: "Clear", wire: (b) => wireCommand(b, "clear", () => runPendantCmd("clear")) }] : []),
      { label: "Dismiss", wire: (b) => b.addEventListener("click", () => { _noticeAck = key; renderNotice(); }) },
    ],
  });
}

// A question is on the timeline too (Runtime.ask, ask_operator write its
// step first): the question itself is the message, not said twice.
const _isQuestionStep = label => !!_opValues.notice && label === `${_opValues.notice.title}: ${_opValues.notice.text}`;

// The run waits for one of the question's own buttons (Runtime.ask).
const questionOpen = () => !!_opValues.notice?.choices?.length;

// Bring the question back: the project's screen, or its card.
function openAnswer() {
  const n = _opValues.notice;
  if (!n) return;
  if (n.screen && _rvNone !== _noticeKey(n)) {
    _positionRecover();
    $("recoverOverlay").classList.add("show");
  } else { _noticeAck = null; renderNotice(); }
}

// ── the project's own screen for a question (launch.yaml ``recover:``) ──
// Runtime.ask(screen=, info=) is drawn by the project's file in a large
// window: it opens with the question and goes when it is answered. The
// platform keeps the window, its × (which answers nothing) and the way
// back (openAnswer); on the pendant the bar stays uncovered, so Park and
// Kill always work. No ``recover:``, or it fails to load → the card.
// Contract (bt-framework-guide, "The recovery screen"): export default
// {css, mount(root, api)}; api = {screen, info, title, text, choices, img,
// caption, answer(key), invoke(component, method)}.
let _rvKey = "";                 // the question the window is mounted for
let _rvNone = "";                // the question that has no screen: its card

function _closeRecover() {
  _rvKey = "";
  $("recoverOverlay").classList.remove("show");
  $("recoverBody").replaceChildren();
}

// It covers the pendant and leaves the bottom bar open (cut out of the
// cover): its buttons always work. ``--bar`` keeps its content above.
function _positionRecover() {
  const el = $("recoverOverlay"), bar = _pendantMode ? $("pendantBar").getBoundingClientRect() : null;
  el.style.setProperty("--bar", bar ? `${bar.height}px` : "0px");
  const x = bar && `${bar.left}px`, y = bar && `${bar.top}px`;
  el.style.clipPath = bar ? `polygon(0 0, 100% 0, 100% ${y}, ${x} ${y}, ${x} 100%, 0 100%)` : "";
}

async function _mountRecover(n, key) {
  if (_rvKey === key) return;
  _rvKey = key;
  const holder = document.createElement("div");
  $("recoverBody").replaceChildren(holder);
  let sending = false;
  const api = {
    screen: n.screen, info: n.info || {}, title: n.title, text: n.text,
    choices: n.choices.map(c => [...c]),
    img: n.img ? (_devicesUrl || "").replace(/\/$/, "") + n.img : "", caption: n.caption,
    async answer(k) {
      if (sending) return;
      sending = true;
      feedback.press();
      try {
        const label = n.choices.find(c => c[0] === k)?.[1];
        if (await runPendantCmd("answer", { answer: k }, label) !== false) feedback.ok();
      } catch (err) {
        feedback.err();
        toast(String(err?.message || err), "bad");
      } finally { sending = false; }
    },
    // the operator-action path the platform's buttons use
    invoke(component, method) { return runOperatorAction(component, method); },
  };
  let spec = null;
  try {
    spec = (await _getLaunchConfig())?.kwargs_schema?._recover;
    if (spec) await mountScreen(holder, spec, `/orchestrator/api/workspace/${encodeURIComponent(wsName)}/recover/`, api);
  } catch (err) {
    console.error("project recovery screen failed to load:", err);
    if (_rvKey === key) toast("This project's recovery screen failed to load. Showing the card", "warn");
    spec = null;
  }
  if (_rvKey !== key) return;                          // answered meanwhile
  if (spec) openAnswer();
  else { _rvNone = key; _closeRecover(); renderNotice(); }
}
$("btnRecoverClose").addEventListener("click", () => $("recoverOverlay").classList.remove("show"));
window.addEventListener("resize", _positionRecover);

// ── The launch card ─────────────────────────────────────────────────
// One card — the wait card (.pn-card) — for the two waits an operator
// otherwise watches in silence (docs/internal/launch_mockups/):
//   boot    Launch until the runtime answers      _orch.boot.phase "starting"
//   failed  the process ended while starting      _orch.boot.phase "failed"
//   run     Start until the robot's first motion  status.preparing (Runtime.prepared)
//   ready   the 2 s it stays green, after a boot THIS page watched end
// Each comes from the server's state, never a guess here, and each from ONE
// source: _boot from orchestrator statuses (setBoot — a runtime push carries
// no _orch); the run's fields from the runtime's own stream (setRunStatus —
// the orchestrator's relay of them can land late, and two sources would
// flip the card). Under the card, that wait's console from its own log
// WebSocket (?since=boot / run, LogStream): every line as written.
const LC_READY_MS = 2000;
const LC_TEXT_MAX = 256 * 1024;      // the console kept — LOGS_BUFFER_BYTES' rule
let _boot = null;                    // _orch.boot of the newest orchestrator status
let _runState = "";                  // the runtime's own state, preparing and run start
let _preparing = false;
let _runStartedAt = null;            // the run card's key
const _lc = {
  key: "", kind: "",                 // what the card shows now
  hidden: "",                        // the key the operator hid (Hide / Close)
  readyKey: "", readyTimer: null,    // the green "ready" moment
  since: "", ws: null,               // the console's WebSocket
  text: "", t0: 0, lastAt: 0,        // the console, its clock, its newest line
  tick: null, renderQueued: false,
  follow: true,                      // the console sticks to its newest line
  readyAt: null,                     // seconds the watched boot took
};
// The Start hint (style.css .start-hint) — set by updateStatusUI.
let _startHint = false;

// Called with every ORCHESTRATOR status (WS or HTTP) — the only source of _boot.
function setBoot(st) {
  _boot = st?._orch?.boot || null;
}

// Called with every RUNTIME status on its own stream (the mux's
// runtime_status), null when that stream is gone — the only source of the
// run card's fields and the Start hint (launched, idle, nothing run yet).
function setRunStatus(p) {
  _runState = (p?.state || "").toUpperCase();
  _preparing = !!p?.preparing;
  _runStartedAt = p?.run_started_at ?? null;
  _startHint = _runState === "IDLE" && p?.run_started_at == null;
}

function _lcPhase() {
  if (_boot?.phase === "starting") return { kind: "boot", key: `b${_boot.started_at}`, since: "boot" };
  if (_boot?.phase === "failed") return { kind: "failed", key: `b${_boot.started_at}`, since: "boot" };
  if (_preparing && _runState === "RUNNING") {
    return { kind: "run", key: `r${_runStartedAt}`, since: "run" };
  }
  if (_boot && _lc.readyKey === `b${_boot.started_at}`) return { kind: "ready", key: _lc.readyKey, since: "" };
  return null;
}

function renderLaunchCard() {
  const el = $("launchCard");
  if (!el) return;
  // A boot this page watched has just ended well: green, for LC_READY_MS.
  if (_lc.kind === "boot" && _boot?.phase === "ready" && _lc.key === `b${_boot.started_at}`
      && _lc.hidden !== _lc.key) {
    _lc.readyKey = _lc.key;
    clearTimeout(_lc.readyTimer);
    _lc.readyTimer = setTimeout(() => { _lc.readyKey = ""; renderLaunchCard(); }, LC_READY_MS);
  }
  const p = _lcPhase();
  const show = p && p.key !== _lc.hidden;
  _lcReopenable(!!p && !show);
  if (!show) {
    _lcConnect("");
    _lcStopTick();
    if (_lc.kind) { el.style.display = "none"; el.innerHTML = ""; _lc.kind = ""; _lc.key = ""; }
    return;
  }
  if (p.kind === "ready" && _lc.kind === "boot") _lc.readyAt = (performance.now() - _lc.t0) / 1000;
  if (p.key !== _lc.key || p.kind !== _lc.kind) {
    _lc.key = p.key;
    _lc.kind = p.kind;
    el.innerHTML = _lcHtml(p.kind);
    _lcWire(el, p.kind);
    el.style.display = "";
  }
  el.classList.toggle("lc-page", !_pendantMode);
  el.classList.toggle("lc-ready", p.kind === "ready");
  _positionLaunchCard();
  _lcConnect(p.since);
  if (p.kind === "boot" || p.kind === "run") _lcStartTick(); else _lcStopTick();
  _lcRenderText();
}

const _LC_SPIN = `<div class="lc-spin" aria-hidden="true"></div>`;
const _LC_CHECK = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;
const _LC_ALERT = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`;

function _lcHtml(kind) {
  const name = esc(wsName);
  const head = (level, ico, label, title, text) => `
    <div class="pn-card" data-level="${level}" role="dialog" aria-live="polite">
      <div class="pn-ico">${ico}</div>
      <span class="pn-level">${label}</span>
      <h2>${title}</h2>
      ${text ? `<p>${text}</p>` : ""}`;
  const now = `<div class="lc-now"><span class="lc-now-text"></span><span class="lc-now-age"></span></div>`;
  // the process's own log is for whoever needs it, behind Details (open when it failed)
  const log = `<details class="lc-details"${kind === "failed" ? " open" : ""}><summary>Details</summary><pre class="lc-log"></pre></details>`;
  const waitActions = `<div class="pn-actions">
      <button type="button" class="btn lc-hide">Hide</button>
      <button type="button" class="btn btn-danger lc-kill">Kill</button>
    </div></div>`;
  if (kind === "boot") {
    return head("info", _LC_SPIN, `Starting · <span class="lc-clock">0:00</span>`, `Starting ${name}`)
      + now + log + waitActions;
  }
  if (kind === "run") {
    return head("info", _LC_SPIN, `Starting the run · <span class="lc-clock">0:00</span>`, "Preparing the run")
      + now + log + waitActions;
  }
  if (kind === "failed") {
    const code = _boot?.exit_code;
    return head("error", _LC_ALERT, "Did not start", `${name} stopped while starting`,
      `The process exited${code != null ? ` with code ${esc(String(code))}` : ""}. The reason is at the bottom of its log.`)
      + log + `<div class="pn-actions"><button type="button" class="btn btn-primary lc-close">Close</button></div></div>`;
  }
  const took = _lc.readyAt != null ? ` · ${fmtUptime(_lc.readyAt)}` : "";
  return head("ok", _LC_CHECK, `Ready${took}`, `${name} is ready`, "Press Start when the bench is loaded.") + "</div>";
}

function _lcWire(el, kind) {
  const hide = () => { _lc.hidden = _lc.key; renderLaunchCard(); };
  el.querySelector(".lc-hide")?.addEventListener("click", hide);
  el.querySelector(".lc-close")?.addEventListener("click", hide);
  const kill = el.querySelector(".lc-kill");
  if (kill) wireCommand(kill, "kill", async () => { await sendCmd("kill"); await refreshStatus(); });
  const log = el.querySelector(".lc-log");
  if (log) log.addEventListener("scroll", () => {
    _lc.follow = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  });
  _lc.follow = true;
}

// Hidden with Hide: the state pill (desktop) and the state block
// (pendant) bring the card back while its wait lasts.
function _lcReopenable(on) {
  for (const id of ["statePill", "pendantStateBlock"]) {
    const t = $(id);
    if (!t) continue;
    t.classList.toggle("lc-reopen", on);
    t.title = on ? "Show the progress" : "";
  }
}
for (const id of ["statePill", "pendantStateBlock"]) {
  $(id)?.addEventListener("click", () => {
    if (!$(id).classList.contains("lc-reopen")) return;
    _lc.hidden = "";
    renderLaunchCard();
  });
}

// The console: one WebSocket per section (since=boot / run), opened while
// the card shows it. A snapshot first, then each line; "reset" when the
// section starts over (a new launch / run, or Clear).
function _lcConnect(since) {
  if (since === _lc.since) return;
  _lc.since = since;
  if (_lc.ws) { const old = _lc.ws; _lc.ws = null; old.close(); }
  _lc.text = "";
  if (!since) return;
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${window.location.host}/orchestrator/ws/logs/`
    + `${encodeURIComponent(wsName)}?since=${since}`);
  _lc.ws = ws;
  ws.onmessage = (e) => {
    if (_lc.ws !== ws) return;
    const m = JSON.parse(e.data);
    const now = performance.now();
    if (m.type === "snapshot") {
      _lc.text = m.text || "";
      _lc.t0 = now - (m.since_s ?? 0) * 1000;
      _lc.lastAt = m.last_s != null ? now - m.last_s * 1000 : now;
    } else if (m.type === "reset") {
      _lc.text = m.text || "";
      _lc.t0 = now;
      _lc.lastAt = now;
    } else if (m.type === "append") {
      _lc.text += m.text;
      _lc.lastAt = now;
    } else {
      return;
    }
    if (_lc.text.length > LC_TEXT_MAX) {
      const cut = _lc.text.indexOf("\n", _lc.text.length - LC_TEXT_MAX);
      _lc.text = _lc.text.slice(cut + 1);
    }
    _lcRenderText();
  };
  // The orchestrator restarted, or the network blinked: the same section
  // again, a fresh snapshot — while the card still wants it.
  ws.onclose = () => {
    if (_lc.ws !== ws) return;
    _lc.ws = null;
    setTimeout(() => {
      if (_lc.since !== since || _lc.ws) return;
      _lc.since = "";
      _lcConnect(since);
    }, 1000);
  };
}

// "[2026-11-02 09:20:56] text" → "09:20:56  text" (workspace_info._now_str)
const _lcLine = (line) => line.replace(/^\[\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d)\] /, "$1  ");

function _lcRenderText() {
  if (_lc.renderQueued) return;
  _lc.renderQueued = true;
  requestAnimationFrame(() => {
    _lc.renderQueued = false;
    const el = $("launchCard");
    const log = el?.querySelector(".lc-log");
    if (log) {
      log.innerHTML = colorizeLogs(_lc.text.split("\n").map(_lcLine).join("\n"));
      if (_lc.follow) log.scrollTop = log.scrollHeight;
    }
    const nowText = el?.querySelector(".lc-now-text");
    if (nowText) {
      // a plain step, not the raw log line (that is under Details)
      nowText.textContent = _lc.kind === "run" ? "Planning the run…" : "Loading the scene and connecting…";
    }
    _lcRenderClock();
  });
}

function _lcRenderClock() {
  const el = $("launchCard");
  const clock = el?.querySelector(".lc-clock");
  if (clock && _lc.ws) clock.textContent = fmtUptime((performance.now() - _lc.t0) / 1000) || "0:00";
  const age = el?.querySelector(".lc-now-age");
  if (age && _lc.text) age.textContent = `${Math.max(0, Math.round((performance.now() - _lc.lastAt) / 1000))} s ago`;
}

function _lcStartTick() {
  if (!_lc.tick) _lc.tick = setInterval(_lcRenderClock, 1000);
}

function _lcStopTick() {
  clearInterval(_lc.tick);
  _lc.tick = null;
}

// ── Per-item records (rt.record) ────────────────────────────────────
// Same wire discipline as op_state — a snapshot on connect, then deltas
// with a monotonic rev — but keyed item -> {field: value}, plus the
// column order the runtime saw the fields in.
const _records = {};
let _recordColumns = [];
let _recordRev = -1;

function _recordsCopy() {
  const out = {};
  for (const [k, v] of Object.entries(_records)) out[k] = { ...v };
  return out;
}

function applyRecordState(payload) {
  if (!payload) return;
  if (payload.snapshot) {
    for (const k of Object.keys(_records)) delete _records[k];
  } else if (_recordRev >= 0 && typeof payload.rev === "number" && payload.rev !== _recordRev + 1) {
    _resyncOpState();          // one reconnect re-delivers every snapshot
  }
  if (typeof payload.rev === "number") _recordRev = payload.rev;
  if (Array.isArray(payload.columns)) _recordColumns = payload.columns.slice();
  for (const [item, fields] of Object.entries(payload.set || {})) {
    const rec = _records[item] || (_records[item] = {});
    Object.assign(rec, fields || {});
  }
  for (const [item, fields] of Object.entries(payload.unset || {})) {
    const rec = _records[item];
    if (!rec) continue;
    for (const f of fields || []) delete rec[f];
  }
  for (const inst of _hmiInstances) {
    if (inst.records) inst.update(_records, _recordColumns);
  }
  for (const cb of (_hmiHost && _hmiHost.recordCbs) || []) {
    try { cb(_recordsCopy(), _recordColumns.slice()); } catch (err) { console.error("onRecords threw:", err); }
  }
}

function _resyncOpState() {
  // Reconnecting the mux WS re-delivers a snapshot; cheapest correct
  // resync without a new endpoint.
  try { if (_muxWs) _muxWs.close(); } catch (_) {}
}

function updateHmiProgress(pct) {
  for (const inst of _hmiInstances) {
    if (inst.platform === "progress") inst.update(pct);
  }
}

// Route envelope ``{type, payload}`` to the existing per-category
// handler. The handlers themselves (renderStep, updateStatusUI,
// renderDevicesPanel, renderOperatorActionsPanel) stay unchanged
// from the legacy paths; only the transport changes.
function _dispatchMuxMessage(env) {
  if (!env || typeof env !== "object") return;
  const payload = env.payload || {};
  switch (env.type) {
    case "step_state": {
      const running = isRunning(_lastState);
      // Two shapes (runtime_server._step_event): a SNAPSHOT — ``steps``,
      // the last Runtime.STEP_MAX entries, sent once when this tab
      // connected — and a DELTA — ``append``, the one new entry — on
      // every step. The tail lives here and is drawn incrementally; a
      // run of any length costs one card per step.
      if (Array.isArray(payload.steps)) {
        _stepsTail = payload.steps.slice(-STEP_TAIL_MAX);
        _stepsTotal = Number.isFinite(payload.total) ? payload.total : _stepsTail.length;
        if (_stepsTail.length) renderStep({ steps: _stepsTail, total: _stepsTotal }, running);
      } else if (payload.append) {
        _stepsTail.push(payload.append);
        if (_stepsTail.length > STEP_TAIL_MAX) _stepsTail.shift();
        _stepsTotal = Number.isFinite(payload.total) ? payload.total : _stepsTotal + 1;
        appendStep(payload.append, _stepsTotal, running);
      }
      // Apply the progress snapshot whenever the runtime emits one.
      // Same comment as the legacy /ws/steps handler.
      if (typeof payload.progress === "number" && payload.progress >= 0) {
        updateProgress(payload.progress, isLaunched(_lastState));
        updateHmiProgress(payload.progress);
      }
      break;
    }
    case "op_state": {
      applyOpState(payload);
      break;
    }
    case "record_state": {
      applyRecordState(payload);
      break;
    }
    case "pendant_spec": {
      _hmiSpec = payload;
      _hmiSpecKnown = true;
      if (payload && payload.kind === "file") mountProjectPendant(payload);
      else buildHmi(payload);
      break;
    }
    case "runtime_status": {
      setRunStatus(payload);
      // Merge cached HTTP fields under the fresh WS snapshot — same
      // pattern as the legacy /ws/status handler.
      updateStatusUI({ ..._lastHttpStatus, ...payload });
      break;
    }
    case "device_state": {
      const d = payload;
      if (!d || !d.id) break;
      _devices.set(d.id, d);
      if (_devicesPending.has(d.id) && d.state !== "recovering") {
        _devicesPending.delete(d.id);
      }
      // Critical-down operator paging on the edge into a NEW outage —
      // the bus's own rule (api.js downEdge), so the alarm rings once
      // per outage, not once per AutoRecover retry.
      if (downEdge(_devicesSettled, d)) {
        feedback.alarm();
        _alarmNotify(`${d.id}: ${(d.msg || "down").trim()}`);
      }
      renderDevicesPanel();
      break;
    }
    case "devices_snapshot": {
      const arr = Array.isArray(payload.devices) ? payload.devices : [];
      _devicesKnown = true;
      _devices.clear();
      for (const d of arr) {
        if (d && d.id) { _devices.set(d.id, d); downEdge(_devicesSettled, d); }
      }
      renderDevicesPanel();
      break;
    }
    case "operator_actions": {
      _opActions = Array.isArray(payload.actions) ? payload.actions : [];
      _opActionsKnown = true;
      renderOperatorActionsPanel();
      updateOperatorActionsGate(_lastState);
      dvRender();                             // hints + fields the sidebar does not draw
      break;
    }
    case "operator_components": {
      _opComponents = Array.isArray(payload.components) ? payload.components : [];
      renderWatch();
      _syncDeviceMessages();                  // a device message names the component
      dvRender();
      break;
    }
    case "facts": {
      _dvOnFacts(payload);
      break;
    }
    case "invoke_result": {
      if (_dvOnResult(payload)) break;        // shown in its row on the Devices tab
      const tag = `${payload.component}.${payload.method}`;
      if (payload.ok) toast(`${tag} ✓`, "ok");
      else            toast(`${tag}: ${payload.msg || "failed"}`, "bad");
      break;
    }
    case "schedule_event": {
      // Schedule events (schedule / action_start / action_end /
      // swap_start / swap_end) used to flow over the separate
      // /ws/schedule socket. Now they ride the mux; schedule.js's
      // module-level state ingests them the same way.
      ingestScheduleEvent(payload);
      break;
    }
  }
}

// ── Devices panel (project-scoped) ───────────────────────────────────
let _devicesUrl = "";   // base http URL, used for recover POST
const _devices = new Map();   // id → snapshot
// Has the runtime REPORTED its devices yet? false from connect until the
// first snapshot (WS or HTTP seed): the panel then shows a loading
// placeholder, not "none" — loading and empty are two states
// (design-system §8). Same flag for the operator controls below.
let _devicesKnown = false;
const _devicesSettled = new Map();   // id → last settled state (api.js downEdge)
// Devices we just clicked Recover on. Holds id → {note, until} so the
// row keeps showing "Recovering…" until the device reports a non-recovering
// state or the safety deadline passes (handles dropped MQTT replies).
const _devicesPending = new Map();
const RECOVER_FALLBACK_MS = 35_000;

// ── Devices tab (pendant) ───────────────────────────────────────────
// ONE page for every component an operator works with: the list on the
// left (status dot, the scene's label or a readable name, its address
// and mode; anything down pinned on top), the selected one on the right
// (state, facts, actions). Fed by three snapshots that already stream:
// devices (_devices), operator actions (_opActions) and the components
// behind them (_opComponents: label, type, device ids, facts). Each
// action is a row that opens to its DECLARED fields and its output —
// the method's return value as text. Drawn in parts (the list, the
// head, the facts, the actions), each only when its HTML changes; what
// the operator types is on screen already, so it never redraws a field
// (see keep in _wireDevicesTab). Drawn only while the tab is on screen.
let _opComponents = [];               // operator_components snapshot
let _dvSel = null;                    // selected component name
let _dvQuery = "";                    // search text
let _dvChip = "all";                  // "all" | "attention"
const _dvOpen = new Set();            // "comp.method" rows open
const _dvFolded = new Set();          // "comp|group" groups folded
const _dvArgs = new Map();            // "comp.method" → {field: value}
const _dvResult = new Map();          // "comp.method" → {ok, text, msg, at, seconds}
const _dvRunning = new Set();         // "comp.method" in flight from this tab — sent, no reply yet
const _dvFacts = new Map();           // comp → {facts, error, at}
let _dvTimer = null;                  // facts + ages, while the tab is up
let _dvShown = false;                 // the tab is on screen (pendant up, Devices tab)
const _dvSig = {};                    // last-drawn signature per part

const _dvKey = (c, m) => `${c}.${m}`;
const _dvHuman = s => { const t = String(s || "").replace(/_/g, " ").trim(); return t.charAt(0).toUpperCase() + t.slice(1); };
const _dvName = c => c.label || _dvHuman(c.name);
// times: vendor/time.js (one format on every page)
const _dvAge = ts => DornaTime.ago(ts);
const _dvClock = t => DornaTime.clock(t, true);

// A device's state as every device view draws it — "ok", "recovering"
// (a Recover click still settling) or the bus state — and whether it is
// simulated. One rule for the sidebar list, its detail and this tab.
function _deviceVisual(d) {
  const p = _devicesPending.get(d.id);
  return (p && p.until > Date.now()) ? "recovering" : (d.state || "down");
}
const _deviceIsSim = d => d.sim === true || d.claim === "sim";
// An OUTAGE: the bus last SETTLED this device as down (downEdge keeps it;
// "recovering" never settles), so AutoRecover's retries do not end it —
// only an ok does. One rule for the Devices tab's Recover bar and the
// device message (_syncDeviceMessages). ``why`` and ``online`` are what
// both say: the reason, and whether Recover can reach the publisher.
function _deviceOutage(d) {
  if (_devicesSettled.get(d.id) !== "down") return null;
  return { why: (d.msg || "").trim() || "not answering", online: d.online !== false };
}
const _outageAdvice = o => o.online ? "Check it, then Recover." : "Its publisher is offline — Recover cannot reach it.";
const _recoverPending = id => { const p = _devicesPending.get(id); return !!p && p.until > Date.now(); };
// The name an operator knows a device by: its component's.
function _deviceName(id) {
  const c = _opComponents.find(x => (x.devices || []).includes(id));
  return c ? _dvName(c) : _dvAddr(id);
}
// The part of a device id worth a glance: what follows "kind:", shortened.
function _dvAddr(id) {
  const rest = String(id || "").split(":").slice(1).join(":") || String(id || "");
  return rest.length > 26 ? `…${rest.slice(-24)}` : rest;
}

// A component's state from its devices: none (controls only), bad,
// recovering or ok — the worst of its devices wins.
function _dvState(c) {
  const ds = (c.devices || []).map(id => _devices.get(id)).filter(Boolean);
  if (!(c.devices || []).length) return { cls: "none", devs: [] };
  if (!ds.length) return { cls: "bad", devs: [], why: "not reported" };
  const v = ds.map(_deviceVisual);
  if (v.some(x => x !== "ok" && x !== "recovering")) return { cls: "bad", devs: ds };
  if (v.includes("recovering")) return { cls: "warn", devs: ds };
  return { cls: "ok", devs: ds };
}

// The fold chevron: one right-pointing glyph, .section-chevron turns it (base.css).
const _dvChev = open => `<svg class="section-chevron${open ? " open" : ""}" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>`;
const _dvActions = name => _opActions.filter(a => a.component === name);

// ── the list ──
function _dvMatches(c) {
  const q = _dvQuery.trim().toLowerCase();
  if (!q) return { ok: true, hits: [] };
  const own = [c.name, c.label, c.type, ...(c.devices || [])].some(x => x && String(x).toLowerCase().includes(q));
  const hits = _dvActions(c.name).filter(a => a.label.toLowerCase().includes(q) || (a.hint || "").toLowerCase().includes(q));
  return { ok: own || hits.length > 0, hits };
}

function _dvItemHtml(c, hits) {
  const st = _dvState(c);
  const d = st.devs[0];
  let sub = "controls only";
  if ((c.devices || []).length) {
    const mode = d && _deviceIsSim(d) ? `<span class="mode sim">sim</span>` : `<span class="mode live">live</span>`;
    sub = `${escHtml(_dvAddr(c.devices[0]))}${c.devices.length > 1 ? ` +${c.devices.length - 1}` : ""} · ${mode}`;
  }
  const hit = hits && hits.length ? `<div class="hit">→ ${hits.map(a => escHtml(a.label)).join(" · ")}</div>` : "";
  return `<div class="dv-item${c.name === _dvSel ? " sel" : ""}" role="tab" tabindex="0" aria-selected="${c.name === _dvSel}" data-dv-comp="${escAttr(c.name)}">
    <span class="dot ${st.cls === "warn" ? "warn pulse" : st.cls}"></span>
    <div class="dv-it"><div class="nm">${escHtml(_dvName(c))}</div><div class="sb">${sub}</div>${hit}</div></div>`;
}

function _dvRenderList() {
  const items = $("dvItems"), chips = $("dvChips"), up = $("dvUp");
  if (!items) return;
  const comps = _opComponents;
  const bad = comps.filter(c => ["bad", "warn"].includes(_dvState(c).cls));
  const withDev = comps.filter(c => (c.devices || []).length);
  const upN = withDev.filter(c => _dvState(c).cls === "ok").length;
  const chipHtml = `<button class="dv-chip${_dvChip === "all" ? " on" : ""}" data-dv-chip="all" role="tab" aria-selected="${_dvChip === "all"}">All <b>${comps.length}</b></button>`
    + `<button class="dv-chip${bad.length ? " att" : ""}${_dvChip === "attention" ? " on" : ""}" data-dv-chip="attention" role="tab" aria-selected="${_dvChip === "attention"}">${bad.length ? "● " : ""}Attention <b>${bad.length}</b></button>`;
  let html;
  if (!comps.length && _simDevs.size) {
    // Not running (Developer mode): the scene's devices, to pick sim or real
    // before the launch. Recover and the controls come with the launch.
    html = [..._simDevs.keys()].sort().map(id => `<div class="dv-item" data-sim-row="${escAttr(id)}">
    <span class="dot${_noConn.has(id) ? " bad" : ""}"></span>
    <div class="dv-it"><div class="nm">${escHtml(id)}</div><div class="sb">${escHtml(_noConn.get(id) || "not launched")}</div></div><span class="dv-sim">${_simSwitch(id)}</span></div>`).join("")
      + `<div class="dv-empty">Launch to connect, recover and control them.</div>`;
  } else if (!comps.length) {
    html = `<div class="dv-empty">${_opActionsKnown ? "No devices or controls in this project" : "Not running"}</div>`;
  } else if (_dvQuery.trim()) {
    const m = comps.map(c => [c, _dvMatches(c)]).filter(([, r]) => r.ok);
    html = m.length ? `<div class="dv-sec">${m.length} match${m.length === 1 ? "" : "es"}</div>` + m.map(([c, r]) => _dvItemHtml(c, r.hits)).join("")
                    : `<div class="dv-empty">Nothing matches “${escHtml(_dvQuery.trim())}”</div>`;
  } else if (_dvChip === "attention") {
    html = bad.length ? bad.map(c => _dvItemHtml(c)).join("") : `<div class="dv-empty">Nothing needs attention</div>`;
  } else {
    html = (bad.length ? `<div class="dv-sec att">Needs attention</div>` + bad.map(c => _dvItemHtml(c)).join("") + `<div class="dv-sec">Everything else</div>` : "")
      + comps.filter(c => !bad.includes(c)).map(c => _dvItemHtml(c)).join("");
  }
  const sig = chipHtml + html + upN + withDev.length;
  if (_dvSig.list === sig) return;
  _dvSig.list = sig;
  chips.innerHTML = chipHtml;
  items.innerHTML = html;
  if (up) up.textContent = withDev.length ? `${upN}/${withDev.length} up` : "";
}

// ── the detail ──
function _dvSelected() {
  let c = _opComponents.find(x => x.name === _dvSel);
  if (!c && _opComponents.length) {
    // First look: the first that needs attention, else the first.
    c = _opComponents.find(x => ["bad", "warn"].includes(_dvState(x).cls)) || _opComponents[0];
    _dvSel = c.name;
  }
  return c || null;
}

function _dvHeadHtml(c) {
  const st = _dvState(c);
  const d = st.devs[0];
  let pills;
  if (st.cls === "none") pills = `<span class="pill off">controls only</span>`;
  else {
    const txt = st.cls === "ok" ? "Connected" : st.cls === "warn" ? "Recovering" : "Down";
    const pc = st.cls === "ok" ? "ok" : st.cls === "warn" ? "warn" : "bad";
    pills = `<span class="pill ${pc}"><span class="dot ${pc}"></span>${txt}</span>`
      + `<span class="device-pill device-pill--${d && _deviceIsSim(d) ? "sim" : "live"}">${d && _deviceIsSim(d) ? "SIM" : "LIVE"}</span>`;
  }
  const ids = (c.devices || []).join(" · ");
  return `<div class="dv-hd"><h2>${escHtml(_dvName(c))}</h2>
    <div class="meta">${pills}<span class="id">${escHtml(ids ? `${ids} · ${c.name}` : c.name)}</span>${(c.devices || []).map(_simSwitch).join("")}</div></div>`;
}

// The Recover bar: shown for the whole outage (_deviceOutage) — through
// AutoRecover's retries too — or while a declared device has not
// reported at all.
function _dvAlertHtml(c) {
  const ids = c.devices || [];
  if (!ids.length) return "";
  const out = ids.map(id => _devices.get(id)).filter(Boolean).map(d => [d, _deviceOutage(d)]).find(([, o]) => o);
  const silent = !out && ids.find(id => !_devices.has(id));
  if (!out && !silent) return "";
  const id = out ? out[0].id : silent;
  const o = out ? out[1] : { why: "has not reported on the device bus", online: true };
  const busy = _recoverPending(id);
  return `<div class="dv-alert"><div class="t"><b>${escHtml(_dvAddr(id))}</b> — ${escHtml(o.why)}. ${_outageAdvice(o)}</div>`
    + (o.online ? `<button class="btn btn-primary" data-dv-recover="${escAttr(id)}"${busy ? " disabled" : ""}>${busy ? "Recovering…" : "Recover"}</button>` : "") + `</div>`;
}

function _dvFactsHtml(c) {
  const out = [];
  const f = _dvFacts.get(c.name);
  if (f && f.facts) for (const x of f.facts) out.push([x.label, x.value]);
  if (f && f.error) out.push(["Facts", f.error]);
  const st = _dvState(c);
  for (const d of st.devs) {
    const tag = st.devs.length > 1 ? ` · ${_dvAddr(d.id)}` : "";
    out.push([`Updated${tag}`, _dvAge(d.ts)]);
    if (d.msg && _deviceVisual(d) === "ok") out.push([`Message${tag}`, d.msg]);
  }
  if (!out.length) return "";
  return `<div class="dv-facts">${out.map(([k, v]) => `<div><div class="k">${escHtml(k)}</div><div class="v" title="${escAttr(v)}">${escHtml(v)}</div></div>`).join("")}</div>`;
}

// A field's value — what it shows AND what Run sends: the operator's
// entry, else the declared default, else the type's first state (a
// choice's first option, a bool off, an empty text or number).
function _dvFieldValue(key, p) {
  const v = (_dvArgs.get(key) || {})[p.name];
  if (v !== undefined) return v;
  if (p.default !== undefined) return p.default;
  return p.type === "choice" ? p.options[0] : p.type === "bool" ? false : "";
}
const _dvAction = key => {
  const i = key.lastIndexOf(".");
  return _opActions.find(x => x.component === key.slice(0, i) && x.method === key.slice(i + 1));
};

function _dvFieldHtml(key, p) {
  const v = _dvFieldValue(key, p);
  const lab = `${escHtml(p.label)}${p.unit ? ` (${escHtml(p.unit)})` : ""}`;
  const data = `data-dv-arg="${escAttr(key)}" data-dv-field="${escAttr(p.name)}"`;
  let input;
  if (p.type === "choice") {
    // an option is sent as declared (a number stays a number): the
    // select carries its index
    input = `<select class="input" ${data}>${p.options.map((o, i) => `<option value="${i}"${o === v ? " selected" : ""}>${escHtml(o)}</option>`).join("")}</select>`;
  } else if (p.type === "bool") {
    input = `<label class="dv-bool"><input type="checkbox" ${data}${v ? " checked" : ""}> ${v ? "on" : "off"}</label>`;
  } else {
    const num = p.type === "int" || p.type === "float";
    input = `<input class="input" ${data} ${num ? `type="number" inputmode="decimal" step="${p.type === "int" ? 1 : "any"}"` : `type="text"`}`
      + `${p.min !== undefined ? ` min="${escAttr(p.min)}"` : ""}${p.max !== undefined ? ` max="${escAttr(p.max)}"` : ""} value="${escAttr(v)}">`;
  }
  return `<div class="dv-f"><label>${lab}</label>${input}</div>`;
}

function _dvActionHtml(a) {
  const key = _dvKey(a.component, a.method);
  const open = _dvOpen.has(key), running = _dvRunning.has(key);
  const r = _dvResult.get(key);
  const gated = isRunning(_lastState);
  const last = running ? `<span class="dv-last">running…</span>`
    : r ? `<span class="dv-last">${r.ok ? `<span class="ok">✓</span>` : `<span class="bad">✕</span>`} ${_dvClock(r.at)}</span>` : "";
  const fields = (a.params || []).length ? `<div class="dv-params">${a.params.map(p => _dvFieldHtml(key, p)).join("")}</div>` : "";
  let out = "";
  if (r) {
    const head = `<div class="h">${r.ok ? `<span class="ok">✓ Done</span>` : `<span class="bad">✕ Failed</span>`} · ${_dvClock(r.at)}${r.seconds != null ? ` · ${r.seconds} s` : ""}</div>`;
    const body = r.ok ? (r.text != null ? `<pre>${escHtml(r.text)}</pre>` : `<div class="none">no output</div>`) : `<pre>${escHtml(r.msg || "failed")}</pre>`;
    out = `<div class="dv-out">${head}${body}</div>`;
  }
  const body = fields || out ? `<div class="dv-ab">${fields}${out}</div>` : "";
  return `<div class="dv-a" data-dv-act="${escAttr(key)}">
    <div class="dv-ar"${body ? ` data-dv-toggle="${escAttr(key)}" aria-expanded="${open}"` : ""}><div class="ai">${opIcon(a.icon, 18) || `<span class="ai-dot"></span>`}</div>
      <div class="dv-at"><div class="al">${escHtml(a.label)}</div>${a.hint ? `<div class="ad">${escHtml(a.hint)}</div>` : ""}</div>
      <div class="rt">${last}<button class="btn" data-dv-run="${escAttr(key)}"${running || gated ? " disabled" : ""}>${running ? "Running…" : "Run"}</button></div></div>
    ${body ? `<div class="fold${open ? "" : " shut"}"><div class="fold-in">${body}</div></div>` : ""}</div>`;
}

function _dvActionsHtml(c) {
  const acts = _dvActions(c.name);
  if (!acts.length) return "";
  const groups = new Map();
  for (const a of acts) {
    const g = a.group || "";
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(a);
  }
  const gate = isRunning(_lastState)
    ? `<div class="dv-gate">A run is in progress — actions are paused until it pauses or ends, so they cannot collide with it.</div>` : "";
  return gate + [...groups].map(([g, list]) => {
    const fk = `${c.name}|${g}`, folded = _dvFolded.has(fk);
    return `<section class="dv-g"><button class="dv-gh" data-dv-fold="${escAttr(fk)}" aria-expanded="${!folded}">${_dvChev(!folded)}<span>${escHtml(g || "Actions")}</span><span class="n">${list.length}</span></button>`
      + `<div class="fold${folded ? " shut" : ""}"><div class="fold-in">${list.map(_dvActionHtml).join("")}</div></div></section>`;
  }).join("");
}

function _dvRenderDetail(force) {
  const host = $("dvDetail");
  if (!host) return;
  const c = _dvSelected();
  if (!c) {
    if (_dvSig.detail !== "empty") { host.innerHTML = ""; _dvSig.detail = "empty"; }
    return;
  }
  if (force || _dvSig.detail !== c.name) {
    _dvSig.detail = c.name;
    host.innerHTML = `<div class="dv-top" id="dvTop"></div><div id="dvAlert"></div><div id="dvFactsBox"></div><div class="dv-acts" id="dvActs"></div>`;
    _dvSig.top = _dvSig.alert = _dvSig.facts = _dvSig.acts = null;
  }
  const parts = [["top", "dvTop", _dvHeadHtml(c)], ["alert", "dvAlert", _dvAlertHtml(c)],
                 ["facts", "dvFactsBox", _dvFactsHtml(c)], ["acts", "dvActs", _dvActionsHtml(c)]];
  for (const [k, id, html] of parts) {
    if (_dvSig[k] === html) continue;
    // The actions part holds fields the operator may be typing in: keep
    // the focused one focused across a redraw.
    const f = k === "acts" ? document.activeElement : null;
    const fk = f && f.dataset ? [f.dataset.dvArg, f.dataset.dvField] : null;
    _dvSig[k] = html;
    $(id).innerHTML = html;
    if (fk && fk[0]) {
      const again = $(id).querySelector(`[data-dv-arg="${CSS.escape(fk[0])}"][data-dv-field="${CSS.escape(fk[1])}"]`);
      if (again) again.focus();
    }
  }
}

// The whole tab, while it is on screen (dvVisible draws it on the way
// in). The selection is settled first, so the list marks it.
function dvRender() {
  if (!_dvShown) return;
  _dvSelected();
  _dvRenderList();
  _dvRenderDetail();
}

// Facts (operator_facts) and the ages under them: asked every 2 s while
// the Devices tab is on screen, never otherwise.
function _dvAskFacts() {
  const c = _dvSelected();
  if (c && c.facts && _muxWs && _muxWs.readyState === 1) {
    try { _muxWs.send(JSON.stringify({ type: "facts", payload: { component: c.name } })); } catch (_) {}
  }
}
function dvVisible(on) {
  clearInterval(_dvTimer);
  _dvTimer = null;
  if (!on) return;
  dvRender();
  _dvAskFacts();
  _dvTimer = setInterval(() => { _dvAskFacts(); _dvRenderDetail(); }, 2000);
}
function _dvOnFacts(p) {
  _dvFacts.set(p.component, { facts: p.facts || null, error: p.error || null, at: Date.now() });
  if (p.component === _dvSel) dvRender();
}

// A reply to an action this tab started: kept, its row opened to show it.
// Returns true when it was ours (the caller then skips the toast).
function _dvOnResult(p) {
  const key = _dvKey(p.component, p.method);
  if (!_dvRunning.has(key)) return false;
  _dvRunning.delete(key);
  _dvResult.set(key, { ok: !!p.ok, text: p.text != null ? p.text : null, msg: p.msg || "", seconds: p.seconds, at: Date.now() });
  if (!p.ok || p.text != null) _dvOpen.add(key);     // something to read: open the row
  dvRender();
  return true;
}

// The socket dropped with actions in flight: their replies will never
// come. Each such row says so — the action may have run.
function _dvConnectionLost() {
  if (!_dvRunning.size) return;
  for (const key of _dvRunning) {
    _dvResult.set(key, { ok: false, msg: "No reply — the connection to the runtime dropped. It may have run: check before running it again.", at: Date.now() });
    _dvOpen.add(key);
  }
  _dvRunning.clear();
  dvRender();
}

function _dvRun(key) {
  const a = _dvAction(key);
  if (!a || _dvRunning.has(key)) return;
  const args = (a.params || []).length
    ? Object.fromEntries(a.params.map(p => [p.name, _dvFieldValue(key, p)])) : undefined;
  if (!runOperatorAction(a.component, a.method, args)) return;
  _dvRunning.add(key);
  dvRender();
}

// Open / close a group card or an action row IN PLACE: the fold beside
// the header eases (setFold), and the actions part is marked drawn in
// the new state so no redraw replaces it mid-motion. ``set`` holds the
// folded groups (``inverted``) or the open rows.
function _dvFlip(head, set, key, inverted) {
  set.has(key) ? set.delete(key) : set.add(key);
  const open = inverted ? !set.has(key) : set.has(key);
  head.setAttribute("aria-expanded", String(open));
  setFold(head.nextElementSibling, open, head.querySelector(".section-chevron"));
  const c = _dvSelected();
  if (c) _dvSig.acts = _dvActionsHtml(c);
}

function _wireDevicesTab() {
  const pane = $("pendantDevicesPane");
  $("dvSearch")?.addEventListener("input", e => { _dvQuery = e.target.value; _dvRenderList(); });
  pane.addEventListener("click", async e => {
    const chip = e.target.closest("[data-dv-chip]");
    if (chip) { _dvChip = chip.dataset.dvChip; _dvRenderList(); return; }
    const item = e.target.closest("[data-dv-comp]");
    if (item) {
      _dvSel = item.dataset.dvComp;
      _dvRenderList(); _dvRenderDetail(true); _dvAskFacts();
      const d = $("dvDetail"); if (d) d.scrollTop = 0;
      return;
    }
    const rec = e.target.closest("[data-dv-recover]");
    if (rec) { const id = rec.dataset.dvRecover; if (await _confirmRecover(id)) recoverDevice(id); return; }
    const run = e.target.closest("[data-dv-run]");
    if (run) { e.stopPropagation(); if (!run.disabled) _dvRun(run.dataset.dvRun); return; }
    const fold = e.target.closest("[data-dv-fold]");
    if (fold) { _dvFlip(fold, _dvFolded, fold.dataset.dvFold, true); return; }
    if (e.target.closest(".dv-ab")) return;            // inside the open body: fields, output
    const tog = e.target.closest("[data-dv-toggle]");
    if (tog) _dvFlip(tog, _dvOpen, tog.dataset.dvToggle, false);
  });
  pane.addEventListener("keydown", e => {
    if ((e.key === "Enter" || e.key === " ") && e.target.matches("[data-dv-comp]")) { e.preventDefault(); e.target.click(); }
  });
  // An entry is kept as the field's value, and the actions part is
  // marked drawn with it: the screen shows it already, so no later
  // redraw (a device update, the 2-s facts) rewrites the field.
  const keep = e => {
    const el = e.target;
    if (!el.dataset || !el.dataset.dvArg) return;
    const key = el.dataset.dvArg;
    const p = (_dvAction(key)?.params || []).find(x => x.name === el.dataset.dvField);
    if (!p) return;
    const o = { ...(_dvArgs.get(key) || {}) };
    o[p.name] = p.type === "bool" ? el.checked : p.type === "choice" ? p.options[+el.value] : el.value;
    _dvArgs.set(key, o);
    if (p.type === "bool") el.closest("label").lastChild.textContent = el.checked ? " on" : " off";
    const c = _dvSelected();
    if (c) _dvSig.acts = _dvActionsHtml(c);
  };
  pane.addEventListener("input", keep);
  pane.addEventListener("change", keep);
}

// Confirm prompt before any device-side Recover (inline row OR modal
// footer). Recover re-initializes a real device on the bus — a
// fat-finger on a tablet shouldn't trigger it silently. Same dialog
// shape Park / Kill already use.
async function _confirmRecover(deviceId) {
  return await confirmDialog({
    title: `Recover ${_deviceName(deviceId)}?`,
    message: `Re-initialize ${deviceId}. The device will reconnect and the runtime may resume.`,
    confirm: "Recover",
    variant: "default",
  });
}

// Cache of last-rendered HTML for the devices list. WS device_state
// events fire often; if the visible output hasn't changed (e.g. a
// state event arrived but the fields we render are identical), skip
// the innerHTML write entirely. Saves a layout + paint per silent
// event when nothing visible actually changed.
let _devicesListLastHtml = null;

// What a list shows before its runtime has reported: nothing to wait
// for when no runtime is connected (a sentence), shimmer rows while one
// is — the file browser's placeholder, the same rhythm as the rows to
// come. Never an empty card.
function _pendingListHtml(what) {
  if (!_muxWsUrl) return `<div class="step-empty">Not running</div>`;
  return `<div class="skel-rows" role="status" aria-busy="true" aria-label="Loading ${escHtml(what)}">` +
         `<div class="skel-row"></div><div class="skel-row"></div><div class="skel-row"></div></div>`;
}

// ── Device outages in the message place ──
// Every outage (_deviceOutage) of a device in use — not simulated: its
// hardware is not driving anything — is ONE owned message, "dev:<id>":
// "<name> is down", why it went down, and Recover. An error for a
// critical device (it pauses the run), a warning otherwise. Posted on
// the edge into the outage and kept through AutoRecover's retries (the
// card is never rebuilt for a retry); re-posted only when what it says
// changes (name, critical, online). When the device is ok again the
// same message becomes "<name> is back" for a moment — in place, so a
// flapping device never stacks up messages; it says so for every outage
// it announced (× or not) while the device is in use. No runtime → gone.
// Its × dismisses that outage: nothing re-posts it until the next one.
const _devMsg = new Map();          // device id → {sig, why, announced, dismissed, btn}
function _syncDeviceMessages() {
  const want = new Map();
  if (_devicesKnown) {
    for (const d of _devices.values()) {
      const o = _deviceOutage(d);
      if (o && !_deviceIsSim(d)) want.set(d.id, { d, o, name: _deviceName(d.id) });
    }
  }
  // An entry lives as long as its OUTAGE, not its message: a device
  // switched to sim mid-outage loses the message, keeps the entry (its
  // × included), and gets the message back if it returns to real still
  // down.
  for (const [id, m] of [..._devMsg]) {
    if (want.has(id)) continue;
    const d = _devicesKnown ? _devices.get(id) : null;
    if (d && _deviceOutage(d)) {                 // still out — simulated now
      if (m.sig) { unnotify(`dev:${id}`); m.sig = null; m.btn = null; }
      continue;
    }
    _devMsg.delete(id);
    // back, told: the operator heard of this outage (× or not) and the device is in use
    if (d && _devicesSettled.get(id) === "ok" && m.announced && !_deviceIsSim(d)) {
      notify({ id: `dev:${id}`, level: "ok", text: `${_deviceName(id)} is back`, ttl: 2500 });
    } else {
      unnotify(`dev:${id}`);
    }
  }
  for (const [id, { d, o, name }] of want) {
    const m = _devMsg.get(id) || { why: o.why, dismissed: false };   // why it WENT down: the outage's cause
    _devMsg.set(id, m);
    const sig = JSON.stringify([name, d.critical !== false, o.online]);
    if (m.sig !== sig && !m.dismissed) {
      m.sig = sig;
      m.announced = true;
      m.btn = null;
      notify({
        id: `dev:${id}`, level: d.critical !== false ? "bad" : "warn",
        title: `${name} is down`, text: `Went down: ${m.why}. ${_outageAdvice(o)}`,
        actions: o.online ? [{ label: "Recover", primary: true, wire: b => {
          m.btn = b;
          b.addEventListener("click", async () => {
            if (!_recoverPending(id) && await _confirmRecover(id)) recoverDevice(id);
          });
        } }] : [],
        onDismiss: () => { m.dismissed = true; m.btn = null; },
      });
    }
    if (m.btn) {                    // the card's Recover says what the bar's says
      const busy = _recoverPending(id);
      m.btn.disabled = busy;
      m.btn.textContent = busy ? "Recovering…" : "Recover";
    }
  }
}

function renderDevicesPanel() {
  _syncDeviceMessages();
  const el = $("devicesList");
  const badge = $("devicesCountBadge");
  if (!el) return;
  const list = Array.from(_devices.values()).sort((a, b) => a.id.localeCompare(b.id));
  if (badge) badge.textContent = list.length ? `${list.length}` : "";
  if (!list.length) _setDevicesAttention(0, 0);
  if (!list.length && _simDevs.size) {
    // Not running (embedded): the scene's devices, to pick sim or real
    // before the launch. Recover / Connect come with the bus.
    if (badge) badge.textContent = `${_simDevs.size}`;
    const html = [..._simDevs.keys()].sort().map(id => _noConn.has(id) ? _noConnRow(id) : `
      <div class="device-row" data-device-id="${escAttr(id)}">
        <span class="dot"></span>
        <span class="device-id">${escHtml(id)}</span>
        ${_simSwitch(id)}
      </div>`).join("") + `<div class="step-empty">Launch to connect, recover and control them.</div>`;
    if (_devicesListLastHtml !== html) { el.innerHTML = html; _devicesListLastHtml = html; }
    if (!_devicesExpanded) { _devicesExpanded = true; setFold($("devicesFold"), true, $("devicesChevron")); }
    dvRender();
    return;
  }
  if (!list.length) {
    const emptyHtml = _devicesKnown ? `<div class="step-empty">No devices declared</div>`
                                    : _pendingListHtml("devices");
    if (_devicesListLastHtml !== emptyHtml) {
      el.innerHTML = emptyHtml;
      _devicesListLastHtml = emptyHtml;
    }
    dvRender();
    return;
  }
  // Auto-expand the first time devices appear — empty-default UX
  // (collapsed) shouldn't hide real content from the operator.
  if (!_devicesExpanded) {
    _devicesExpanded = true;
    setFold($("devicesFold"), true, $("devicesChevron"));
  }
  const now = Date.now();
  let nDown = 0, nRecovering = 0;
  // Real devices with no address never reach the bus: their row says why.
  const unreached = [..._noConn.keys()].filter(id => !_devices.has(id)).sort();
  const newHtml = unreached.map(_noConnRow).join("") + list.map(d => {
    const state = d.state || "down";
    const online = d.online !== false;
    const pending = _devicesPending.get(d.id);
    if (pending && pending.until <= now) _devicesPending.delete(d.id);

    // Visual state (_deviceVisual): a pending click overrides the server
    // state until the bus confirms or the safety deadline elapses.
    // Offline devices render distinctly and hide the recover button.
    const visualState = _deviceVisual(d);
    if (visualState === "recovering") nRecovering++;
    else if (visualState !== "ok") nDown++;
    const dotClass = visualState === "ok"
      ? "ok pulse"
      : visualState === "recovering"
        ? "warn pulse"
        : "bad";
    const rowClass = visualState === "ok"
      ? ""
      : (visualState === "recovering" ? "is-recovering" : "is-down");

    const msg = (pending?.note || d.msg || "").trim();
    // Two independent sim signals; pill appears if either is true:
    //   * d.sim — publisher self-flagged (e.g. workspace robot in sim)
    //   * d.claim === "sim" — this project uses the device in sim mode,
    //     even if a separate daemon publishes truth on the bus.
    // The pill conveys "this project is faking this device." The dot
    // colour still reflects the publisher's truth, so a sim-claimed
    // camera that's physically down shows red dot + SIM pill — operator
    // sees both layers, neither hides the other.
    const isPublisherSim = d.sim === true;
    const isSim = _deviceIsSim(d);
    const simTitle = isPublisherSim
      ? "Device publisher is in simulation mode"
      : "This project uses this device in simulation mode";
    // MODE pill — always present, SIM or LIVE. Stating the real case
    // explicitly beats leaving the operator to infer it from an absent
    // chip: "no SIM" and "not rendered yet" look identical otherwise.
    // Orthogonal to the dot (device-guide §16): LIVE + red dot = real
    // hardware, currently down.
    const modePill = isSim
      ? `<span class="device-pill device-pill--sim" title="${escAttr(simTitle)}">SIM</span>`
      : `<span class="device-pill device-pill--live" title="This project drives the real hardware for this device">LIVE</span>`;
    let control = "";
    if (visualState === "recovering") {
      // Amber chip matches the amber warn-pulse dot for visual
      // coherence — blue-primary disabled button would clash with
      // the dot's "in progress, not a fault" semantics.
      control = `<span class="device-pill device-pill--recovering">Recovering…</span>`;
    } else if (state !== "ok") {
      // Connect/recover is ORTHOGONAL to sim (device-guide §16). A device
      // that's down gets a Recover button regardless of sim — sim is the
      // operator's authored intent, recover acts on the real link. The
      // only thing that gates Recover is bus reachability: if the
      // publisher is online we can send it the recover cmd; if the
      // publisher itself is offline there's nothing to send it to, so we
      // show "offline" instead. (Used to also hide on publisher-sim,
      // which wrongly conflated "authored sim" with "no hardware to
      // recover" — e.g. a workspace scale with an ip set but
      // simulation:true.)
      const clear = _robotAlarmAction(d);
      if (clear) {
        // A robot ALARM is not a link fault: Recover reconnects and still
        // finds it. The fix is the Operator Controls action that clears
        // it — offered here, the same call and the same label.
        control = `<button class="btn btn-sm btn-primary" data-device-act="clear-alarm">${escHtml(clear.label)}</button>`;
      } else if (online) {
        control = `<button class="btn btn-sm btn-primary" data-device-act="recover">Recover</button>`;
      } else {
        control = `<span class="device-pill">offline</span>`;
      }
    }

    return `
      <div class="device-row ${rowClass}" data-device-id="${escAttr(d.id)}" title="Click for details">
        <span class="dot ${dotClass}"></span>
        <span class="device-id">${escHtml(d.id)}</span>
        ${msg ? `<span class="device-msg" title="${escAttr(msg)}">${escHtml(msg)}</span>` : ""}
        ${control}
        ${modePill}
        ${_simSwitch(d.id)}
      </div>`;
  }).join("");
  _setDevicesAttention(nDown + unreached.length, nRecovering);
  // Skip the DOM write when nothing visible changed. WS events stream
  // often during a run — this catches silent state events (e.g. only
  // ``ts`` or ``last_update`` changed) and avoids the layout + paint.
  if (newHtml !== _devicesListLastHtml) {
    el.innerHTML = newHtml;
    _devicesListLastHtml = newHtml;
  }
  // The pendant's Devices tab draws from the same map, in its own parts.
  dvRender();

  // Keep an open modal in sync as state events stream in.
  if (_openDeviceId && _devices.has(_openDeviceId)) {
    _renderDeviceModalBody(_devices.get(_openDeviceId));
  }
}

// Event delegation: one click listener on the parent handles every
// row + recover button, forever. The previous pattern re-attached a
// listener per row on every WS event — fine for 2 devices, leaky for
// many. Delegated handlers also survive innerHTML rewrites; nothing
// to re-wire.
function _wireDevicesPanelDelegation() {
  _wireDeviceListClicks($("devicesList"));
  _wireDevicesTab();
}

// A robot down because of an ALARM (RobotStation: "robot alarm (code N)…")
// and the Operator Controls action that clears it (core's alarm_disable,
// as the runtime declares it) — or null: not an alarm, or no such action.
function _robotAlarmAction(d) {
  if (!d || d.kind !== "dorna" || (d.state || "down") !== "down") return null;
  if (!/alarm/i.test(d.msg || "")) return null;
  return _opActions.find(a => a.method === "alarm_disable") || null;
}

function _wireDeviceListClicks(el) {
  if (!el || el.dataset.delegated === "1") return;
  el.dataset.delegated = "1";
  el.addEventListener("change", (ev) => {
    const sw = ev.target.closest("[data-sim]");
    if (sw) setSimulation(sw.dataset.sim, sw.checked);
  });
  el.addEventListener("click", async (ev) => {
    if (ev.target.closest(".sim-sw")) { ev.stopPropagation(); return; }
    // The robot's alarm button: the Operator Controls action itself.
    const clearBtn = ev.target.closest('[data-device-act="clear-alarm"]');
    if (clearBtn) {
      ev.stopPropagation();
      const d = _devices.get(clearBtn.closest(".device-row")?.getAttribute("data-device-id"));
      const a = d && _robotAlarmAction(d);
      if (a) runOperatorAction(a.component, a.method);
      return;
    }
    // Recover button takes priority + cancels row-click open-modal.
    const recoverBtn = ev.target.closest('[data-device-act="recover"]');
    if (recoverBtn) {
      ev.stopPropagation();
      const row = recoverBtn.closest(".device-row");
      const id = row?.getAttribute("data-device-id");
      if (id && await _confirmRecover(id)) recoverDevice(id);
      return;
    }
    const row = ev.target.closest(".device-row");
    if (row) {
      const id = row.getAttribute("data-device-id");
      if (id) openDeviceModal(id);
    }
  });
}

// ── Simulation switches (embedded in Developer mode) ────────────────
// Each scene device's `simulation`, from Developer mode's project info;
// a switch writes it to the scene (POST …/simulation). A running project
// keeps the old setting until a relaunch — the note offers one.
const _embedded = document.documentElement.classList.contains("embedded");
const _simDevs = new Map();          // scene device name → simulated?
const _noConn = new Map();           // real scene device with no ip / port set → what to fill (no bus row: nothing to reach)
const _missing = new Map();          // scene device with no ip / port set, sim or real → what to fill (no switch to real)
const _simBusy = new Set();
const DEV_API = `/dev/api/projects/${encodeURIComponent(wsName)}`;

function _simSwitch(id) {
  if (!_simDevs.has(id)) return "";
  const on = _simDevs.get(id);
  // simulated with no address to reach it: it can't go real until one is set
  const why = on && _missing.get(id);
  const tip = why ? `Can't switch to real: ${why}` : "Simulation, saved to the project's scene";
  return `${why && window.parent?.__dvOpenSettings ? `<button class="btn" data-noconn-set="${escAttr(id)}" title="${escAttr(why)}">Set connection</button>` : ""}<label class="switch sim-sw${why ? " locked" : ""}" title="${escAttr(tip)}"><span>${on ? "Sim" : "Real"}</span>
    <input type="checkbox" data-sim="${escAttr(id)}" ${on ? "checked" : ""} ${_simBusy.has(id) || why ? "disabled" : ""} aria-label="Simulate ${escAttr(id)}"/></label>`;
}

async function loadSimDevices() {
  // the project page embedded, or the HMI hosted in Developer mode; not a
  // sandbox test's (it runs on the project's scene: its Simulation switch is the Sandbox tab's)
  if (!_embedded && !document.documentElement.classList.contains("hosted")) return;
  if (wsName.includes(".sandbox.")) return;
  try {
    const r = await fetch(`${DEV_API}/info`, { cache: "no-store" });
    if (!r.ok) return;
    const j = await r.json();
    _simDevs.clear();
    _noConn.clear();
    _missing.clear();
    for (const c of j.components || []) {
      if (c.device) _simDevs.set(c.name, !!c.simulation);
      if (c.no_connection) _noConn.set(c.name, c.no_connection.text);
      if (c.missing_connection) _missing.set(c.name, c.missing_connection.text);
    }
  } catch (_) { return; }
  _devicesListLastHtml = "";
  renderDevicesPanel();
}

async function setSimulation(id, on) {
  _simBusy.add(id);
  _simDevs.set(id, on);
  _devicesListLastHtml = "";
  renderDevicesPanel();
  try {
    const r = await fetch(`${DEV_API}/simulation`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ components: [id], on }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) throw new Error(j.error || Object.values(j.errors || {}).join("; ") || r.statusText);
    if (j.relaunch && document.documentElement.classList.contains("hosted")) {
      toast("Saved. The launched project keeps the old setting until it is relaunched.", "info");
    } else if (j.relaunch) {
      const note = $("simNote");
      note.innerHTML = `<span>The running project still uses the old setting — relaunch to apply.</span><button class="btn btn-sm" data-relaunch>Relaunch now</button>`;
      note.hidden = false;
      note.querySelector("[data-relaunch]").onclick = async () => {
        note.hidden = true;
        try { await sendCmd("relaunch"); } catch (e) { toast(String(e.message || e), "bad"); }
      };
    }
  } catch (e) {
    toast(`Simulation: ${e.message}`, "bad");
  }
  _simBusy.delete(id);
  await loadSimDevices();
  window.parent?.__dvInfoChanged?.();     // Developer mode's no-connection card
}
// Developer mode: a Settings save changed a device's connection
window.__wfSimReload = loadSimDevices;
// the HMI's Devices screen (hosted): the same switches
document.addEventListener("change", (ev) => {
  const sw = ev.target.closest("#pendantDevicesPane [data-sim]");
  if (sw) setSimulation(sw.dataset.sim, sw.checked);
});

// A real device with no connection set: red, the reason, and its
// Settings (Developer mode's Scene tab) one click away.
function _noConnRow(id) {
  const why = _noConn.get(id);
  return `
      <div class="device-row is-down" data-device-id="${escAttr(id)}" data-noconn>
        <span class="dot bad"></span>
        <span class="device-id">${escHtml(id)}</span>
        <span class="device-msg" title="${escAttr(why)}">${escHtml(why)}</span>
        ${window.parent?.__dvOpenSettings ? `<button class="btn btn-sm btn-primary" data-noconn-set="${escAttr(id)}">Settings</button>` : ""}
        ${_simSwitch(id)}
      </div>`;
}
document.addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-noconn-set]");
  if (b) { ev.stopPropagation(); window.parent.__dvOpenSettings(b.dataset.noconnSet); }
}, true);

// ── Device detail modal ─────────────────────────────────────────────
let _openDeviceId = null;

function openDeviceModal(id) {
  const d = _devices.get(id);
  if (!d) return;
  _openDeviceId = id;
  const overlay = $("deviceModalOverlay");
  const titleEl = $("deviceModalTitle");
  titleEl.textContent = d.id;
  // Hover/tap-and-hold reveals the full id when the title is truncated
  // with ellipsis. The id also appears verbatim in the body's .dd-id
  // block, so this is purely a quick-reveal affordance.
  titleEl.title = d.id;
  _renderDeviceModalBody(d);
  overlay.classList.add("show");
}

function closeDeviceModal() {
  _openDeviceId = null;
  $("deviceModalOverlay").classList.remove("show");
}

function _renderDeviceModalBody(d) {
  const body = $("deviceModalBody");
  const foot = $("deviceModalFoot");
  if (!body || !foot) return;

  const state = d.state || "down";
  const online = d.online !== false;
  const isPublisherSim = d.sim === true;
  const isProjectSim = d.claim === "sim";
  const isSim = _deviceIsSim(d);

  // Pending-Recover overlay — the same rule as the panel (_deviceVisual)
  // so the modal mirrors the row's "Recovering…" state instead of
  // reverting to "DOWN + Recover".
  const pending = _devicesPending.get(d.id);
  if (pending && pending.until <= Date.now()) _devicesPending.delete(d.id);
  const visualState = _deviceVisual(d);
  const isPending = visualState === "recovering";

  const dotClass = visualState === "ok"
    ? "ok pulse"
    : visualState === "recovering" ? "warn pulse" : "bad";
  const ageStr = d.ts ? _agoStr(d.ts * 1000) : "—";
  const meta = (d.meta && Object.keys(d.meta).length)
    ? JSON.stringify(d.meta, null, 2)
    : "(none)";
  // Two sim sources reported separately so the operator can debug:
  // is this sim because the publisher said so, or because the project
  // claims it? Both surfaces are useful in different scenarios.
  const claimVal = d.claim || "real";
  const simTitle = isPublisherSim
    ? "Publisher self-flagged sim"
    : (isProjectSim ? "Project claims this device in sim mode" : "");
  const msg = (pending?.note || d.msg || "").trim();

  body.innerHTML = `
    <div class="dd-id">${escHtml(d.id)}</div>
    <div class="dd-state-row">
      <span class="dot ${dotClass}"></span>
      <span class="dd-state">${escHtml(visualState)}</span>
      ${isSim
        ? `<span class="device-pill device-pill--sim" title="${escAttr(simTitle)}">SIM</span>`
        : `<span class="device-pill device-pill--live" title="This project drives the real hardware for this device">LIVE</span>`}
      ${online ? "" : `<span class="device-pill">offline</span>`}
    </div>
    ${msg ? `<div class="dd-msg">${escHtml(msg)}</div>` : ""}
    <div class="dd-table">
      <div class="dd-key">kind</div>      <div class="dd-val">${escHtml(d.kind || "—")}</div>
      <div class="dd-key">critical</div>  <div class="dd-val">${d.critical === false ? "false" : "true"}</div>
      <div class="dd-key">publisher sim</div><div class="dd-val">${isPublisherSim ? "true" : "false"}</div>
      <div class="dd-key">project claim</div><div class="dd-val">${escHtml(claimVal)}</div>
      <div class="dd-key">online</div>    <div class="dd-val">${online ? "true" : "false"}</div>
      <div class="dd-key">last update</div><div class="dd-val">${escHtml(ageStr)}</div>
    </div>
    <div class="dd-key" style="font-size:11px;">meta</div>
    <pre class="dd-meta">${escHtml(meta)}</pre>
  `;

  // Action buttons in footer: mirror the inline row's logic exactly
  // — pending → disabled "Recovering…", down + online → Recover,
  // down + offline → offline pill, ok/sim → nothing.
  foot.innerHTML = "";
  if (isPending) {
    // Amber pill matches the inline row's recovering chip + the
    // amber warn-pulse dot. No bright blue "primary" button while
    // we're not actually offering a click.
    const pill = document.createElement("span");
    pill.className = "device-pill device-pill--recovering";
    pill.textContent = "Recovering…";
    foot.appendChild(pill);
  } else if (state !== "ok") {
    // Recover is orthogonal to sim — shown for any down device whose
    // publisher is online, regardless of sim. Mirrors the inline row —
    // a robot alarm offers the Operator Controls action that clears it.
    const clear = _robotAlarmAction(d);
    if (clear) {
      const btn = document.createElement("button");
      btn.className = "btn btn-primary";
      btn.textContent = clear.label;
      btn.addEventListener("click", () => runOperatorAction(clear.component, clear.method));
      foot.appendChild(btn);
    } else if (online) {
      const btn = document.createElement("button");
      btn.className = "btn btn-primary";
      btn.textContent = "Recover";
      btn.addEventListener("click", async () => {
        if (!await _confirmRecover(d.id)) return;
        recoverDevice(d.id);
        // Stay open — the modal re-renders via the WS-driven
        // ``renderDevicesPanel`` loop and immediately reflects the
        // pending "Recovering…" state so the operator sees the
        // click landed without losing context.
      });
      foot.appendChild(btn);
    } else {
      const pill = document.createElement("span");
      pill.className = "device-pill";
      pill.textContent = "service offline — start the service";
      foot.appendChild(pill);
    }
  }
}

function _agoStr(tsMs) {
  const dt = Math.max(0, Date.now() - tsMs);
  if (dt < 1000) return "just now";
  if (dt < 60000) return `${Math.floor(dt / 1000)}s ago`;
  if (dt < 3600000) return `${Math.floor(dt / 60000)}m ago`;
  return `${Math.floor(dt / 3600000)}h ago`;
}

async function recoverDevice(deviceId) {
  // Mark in-flight; UI flips to "Recovering…" immediately and stays there
  // until the device publishes a non-recovering state (or the deadline).
  _devicesPending.set(deviceId, {
    note: "recover requested",
    until: Date.now() + RECOVER_FALLBACK_MS,
  });
  renderDevicesPanel();
  // Schedule a refresh so the row clears itself after the deadline if
  // no state event arrives (defensive; normally WS clears it earlier).
  setTimeout(() => {
    if (_devicesPending.has(deviceId)) {
      const p = _devicesPending.get(deviceId);
      if (p.until <= Date.now()) _devicesPending.delete(deviceId);
      renderDevicesPanel();
    }
  }, RECOVER_FALLBACK_MS + 500);

  try {
    const r = await fetch(
      `/orchestrator/api/workspace/${encodeURIComponent(wsName)}/devices/${encodeURIComponent(deviceId)}/recover`,
      { method: "POST" },
    );
    const reply = await r.json().catch(() => ({}));
    // Fast-fail (offline service): drop the pending mark so the offline
    // pill renders and the operator sees the reason.
    if (reply && reply.offline === true) {
      _devicesPending.delete(deviceId);
      renderDevicesPanel();
      return;
    }
    if (reply && reply.ok === false) {
      // Toast immediately so the operator sees the failure without
      // having to wait for the 4 s pending mark to expire.
      toast(`Recover failed: ${reply.msg || "unknown error"}`, "bad");
      _devicesPending.set(deviceId, {
        note: reply.msg || "recover failed",
        until: Date.now() + 4000,
      });
      renderDevicesPanel();
    }
    // ok=true (queued): keep showing "Recovering…" — the WS state events
    // own the rest of the lifecycle and will clear the pending mark.
  } catch (e) {
    // Network-level failure (orchestrator unreachable, CORS, etc.).
    // Toast so the operator doesn't think the request landed.
    toast("Recover request failed — check connection", "bad");
    _devicesPending.set(deviceId, {
      note: "request failed",
      until: Date.now() + 4000,
    });
    renderDevicesPanel();
  }
}

// Light HTML/attribute escapers used by renderDevicesPanel.
function escHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// ───────────────────────────── Replan ─────────────────────────────────
// The operator's half of Replan (bt-framework-guide §8.6). Only while
// the run is PAUSED: pressing Replan asks the runtime to open one; it
// publishes status.replan {phase: "opening"} -> {phase: "choose",
// items: [...]} (every item still in the run) -> after the choice
// {phase: "applying", waiting?} -> null once applied, or back to
// "choose" with {error} when it was refused (nothing changed). The
// dialog opens on "choose"; the button (always "Replan") reopens it.
let _replan = null;
let _simSpeed = { ok: false, v: 1 };          // status.speed_ok / speed: the sim speed menu
let _clearOk = false;                        // status.clear_ok: the pause offers Clear
let _replanAvail = { ok: false, why: "" };   // status.replan_ok / replan_why
let _replanShownFor = null;     // the offer the dialog already opened for
const _rpSel = new Set();       // JSON keys of the selected items
let _rpStep = "";               // the current step's key: the view's, or "choose", or "confirm"
let _rpShown = null;            // the step the view was last told to draw
const _rpOpen = new Set();      // expanded phase groups

// Clear: the robot stopped inside a station (an alarm, it hit something)
// and can move out of it. Enabled exactly when the runtime offers it.
function clearControl() {
  return { disabled: !_clearOk, title: _clearOk ? "Move the robot out of the station, then ask again"
                                                : "Clear: only when the robot stopped inside a station" };
}

function replanControl() {
  // Enabled exactly when the runtime says a Replan can be opened
  // (status.replan_ok — its own rule, bt-framework-guide §8.6), so the
  // button is never clickable and then refused.
  // The label never changes; while a Replan is open the button just
  // reopens its dialog.
  if (_replan) return { label: "Replan", disabled: false, title: "Open the Replan dialog" };
  // Booting: nothing to replan yet — the runtime is not up (api.js
  // isBooting; the sidebar draws no Replan at all in this state).
  if (isBooting(_lastState)) return { label: "Replan", disabled: true, title: "Starting…" };
  return { label: "Replan", disabled: !_replanAvail.ok,
           title: _replanAvail.ok ? "Remove items from the run, then replan"
                                  : `Replan: ${_replanAvail.why || "not available"}` };
}

function setReplan(rp) {
  _replan = rp;
  const ov = $("replanModalOverlay");
  if (!rp) {
    ov.classList.remove("show");
    _replanShownFor = null;
    return;
  }
  if (rp.phase === "unavailable") {
    if (_replanShownFor !== "unavailable") { _replanShownFor = "unavailable"; openReplanModal(true); }
    return;
  }
  if (rp.phase === "choose" || rp.phase === "applying") {
    const key = JSON.stringify((rp.items || []).map(it => it.item));
    if (_replanShownFor !== key) { _replanShownFor = key; openReplanModal(true); }
    else if (ov.classList.contains("show")) renderReplanList();
  }
}

function _rpKey(it) { return JSON.stringify(it.item); }

function _rpGroups(items) {
  // One plain list of the items still in the run; finished items (a
  // removal changes only their record) in their own section below.
  // No phase names — they read as places, and confused operators.
  const open = items.filter(it => !it.done), done = items.filter(it => it.done);
  const out = [];
  if (open.length) out.push({ key: "__run", title: "Items", items: open });
  if (done.length) out.push({ key: "__done", title: "Finished — removing changes only the record", items: done });
  return out;
}

// ── the project's own view of the choice (launch.yaml ``replan:``) ──
// A VIEW only: it draws the choosing steps the project's way (bna: its
// racks, a sample's bottle and vials crossed; then a checklist to clear
// the bench) and reports the selection through ``value()`` — the offer's
// own ``item`` values. The platform keeps the stepper, its Confirm step
// (the reason), Cancel, Remove & replan, and the request to the runtime
// (``remove``), the same whichever view chose. No ``replan:`` → the list.
// Contract (bt-framework-guide §8.6): export default {css, mount(root,
// api), value(), steps?, ready(key)?, show(key)?, ownsConfirm?,
// reason()?, validate()?}; api = {items, schema, values, theme, onTheme,
// invoke, changed}.
let _rpView = null;              // the mounted module, or null (the list)
const _rpThemeCbs = [];
new MutationObserver(() => {
  const t = document.documentElement.getAttribute("data-theme") || "dark";
  for (const cb of _rpThemeCbs) { try { cb(t); } catch (_) {} }
}).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

function _rpShowView(on) {
  $("rpView").hidden = !on;
  $("rpSearch").hidden = on;
  $("rpList").hidden = on;
  document.querySelector("#replanModalOverlay .replan-modal").classList.toggle("rp-wide", on);
}

async function _mountReplanView() {
  _rpView = null;
  _rpShown = null;
  _rpThemeCbs.length = 0;
  let j = null;
  try { j = await _getLaunchConfig(); } catch (_) {}
  const schema = j?.kwargs_schema || {};
  const spec = schema._replan;
  if (!spec) { _rpShowView(false); return; }
  const base = `/orchestrator/api/workspace/${encodeURIComponent(wsName)}/replan/`;
  const offered = new Set((_replan?.items || []).map(_rpKey));
  const scene = await loadScene(wsName);
  const api = {
    scene,                      // the declared scene, read-only (kwargs.js loadScene)
    items: (_replan?.items || []).map(it => ({ ...it })),
    get schema() {
      const s = {};
      for (const [k, v] of Object.entries(schema)) if (!k.startsWith("_")) s[k] = v;
      return s;
    },
    // The run's parameters — what Start sent (the saved values).
    get values() {
      return { ...(Object.keys(_wsKwargsValues).length ? _wsKwargsValues : (j?.kwargs_values || {})) };
    },
    get theme() { return document.documentElement.getAttribute("data-theme") || "dark"; },
    onTheme(cb) { _rpThemeCbs.push(cb); },
    // The same operator-action path the platform buttons use (and the
    // pendant screen's invoke) — a view can press what a component
    // already declares (Disable tool, Disable Motors…), nothing more.
    invoke(component, method) { return runOperatorAction(component, method); },
    // The view's selection or its own steps changed: read the selection
    // (keep only what is on offer) and re-judge the steps.
    changed() {
      if (!_rpView || typeof _rpView.value !== "function") return;
      _rpSel.clear();
      for (const item of _rpView.value() || []) {
        const k = JSON.stringify(item);
        if (offered.has(k)) _rpSel.add(k);
      }
      renderReplanList();
    },
  };
  try {
    _rpView = await mountScreen($("rpView"), spec, base, api);
    _rpShowView(true);
  } catch (err) {
    console.error("project Replan view failed to load:", err);
    toast("This project's Replan view failed to load — showing the list", "warn");
    _rpView = null;
    _rpShowView(false);
  }
}

// A run that cannot take items out (the project declares no
// item_components — bt-framework-guide §8.6): the dialog says why, and
// Cancel is its only button.
function _rpUnavailable(why) {
  const none = why != null;
  for (const id of ["rpBar", "btnReplanGo"]) $(id).hidden = none;
  if (!none) return;
  _rpView = null;
  _rpShowView(false);
  $("rpSearch").hidden = true;
  $("rpStepChoose").hidden = false; $("rpStepChoose").inert = false;
  $("rpStepConfirm").hidden = true;
  $("rpList").innerHTML = `<div class="rp-none"><b>No replan available</b><span>${escHtml(why.charAt(0).toUpperCase() + why.slice(1))}.</span></div>`;
  $("rpState").textContent = "";
  $("btnReplanCancel").disabled = false;
}

async function openReplanModal(fresh) {
  if (_replan?.phase === "unavailable") {
    _rpUnavailable(_replan.why || "this run cannot take items out");
    $("replanModalOverlay").classList.add("show");
    return;
  }
  if (!["choose", "applying"].includes(_replan?.phase)) return;
  if (fresh) {
    _rpUnavailable(null);
    _rpSel.clear(); _rpOpen.clear();
    $("rpSearch").value = ""; $("rpReason").value = "";
    $("rpCleared").checked = false;
    _rpStep = "";               // the first step, whichever the view declares
    document.querySelector("#replanModalOverlay .modal-body").style.minHeight = "";
    // The items open; the Finished section collapsed, with its count.
    _rpOpen.add("__run");
    await _mountReplanView();
  }
  renderReplanList();
  $("replanModalOverlay").classList.add("show");
}

function renderReplanList() {
  const items = _replan?.items || [];
  const q = $("rpSearch").value.trim().toLowerCase();
  const hit = it => !q || it.label.toLowerCase().includes(q) || String(it.item).toLowerCase() === q;
  const list = $("rpList");
  if (_rpView) {
    // the project's view draws the choice; the platform keeps the rest
  } else if (!items.length) {
    list.innerHTML = `<div class="rp-empty">No items in this run — Replan rebuilds the plan only.</div>`;
  } else {
    list.innerHTML = _rpGroups(items).map(g => {
      const shown = g.items.filter(hit);
      if (!shown.length) return "";
      const open = q || _rpOpen.has(g.key);
      const nSel = g.items.filter(it => _rpSel.has(_rpKey(it))).length;
      const rows = open ? shown.map(it => {
        const k = _rpKey(it);
        const meta = ["",
                      it.with?.length ? `takes ${it.with.join(", ")}` : "",
                      it.holds?.length ? `holds ${it.holds.join(", ")}` : ""].filter(Boolean).join(" · ");
        return `<label class="rp-row${_rpSel.has(k) ? " selected" : ""}">
          <input type="checkbox" data-k="${escAttr(k)}" ${_rpSel.has(k) ? "checked" : ""}>
          <span class="rp-label">${escHtml(it.label)}</span>
          <span class="rp-meta">${escHtml(meta)}</span></label>`;
      }).join("") : "";
      return `<div class="rp-group">
        <button class="rp-group-head" data-g="${escAttr(g.key)}" aria-expanded="${open ? "true" : "false"}">
          <span class="rp-chev">${open ? "▾" : "▸"}</span><span>${escHtml(g.title)}</span>
          <span class="rp-count">${nSel ? `${nSel} / ` : ""}${g.items.length}</span></button>${rows}</div>`;
    }).join("") || `<div class="rp-empty">No item matches “${escHtml(q)}”.</div>`;
  }
  // Confirm: what leaves, what it takes with it, what is freed.
  const chosen = items.filter(it => _rpSel.has(_rpKey(it)));
  const takes = [...new Set(chosen.flatMap(it => it.with || []))].filter(l => !chosen.some(c => c.label === l));
  const frees = [...new Set(chosen.flatMap(it => it.holds || []))];
  const chips = labels => `<div class="rp-chips">${labels.map(l => `<span class="rp-chip">${escHtml(l)}</span>`).join("")}</div>`;
  $("rpPreview").innerHTML = chosen.length
    ? `<div class="rp-leaves-h">Leaves the run — ${chosen.length} item${chosen.length === 1 ? "" : "s"}</div>`
      + chips(chosen.map(c => c.label))
      + (takes.length ? `<div class="rp-also">Also leaves, with them: ${escHtml(takes.join(", "))}</div>` : "")
      + (frees.length ? `<div class="rp-also">Freed in the plan: ${escHtml(frees.join(", "))}</div>` : "")
    : `<div class="rp-muted">Nothing chosen — go back and choose the items.</div>`;
  $("rpClearedRow").classList.toggle("on", $("rpCleared").checked);
  renderReplanSteps(chosen.length);
  // Where the request stands: refused (nothing changed), or waiting
  // for every action in flight to stand still before it is applied.
  const applying = _replan?.phase === "applying";
  $("rpStepChoose").inert = applying;    // the choice is sent — read-only
  $("rpStepConfirm").inert = applying;
  const st = $("rpState");
  st.className = "rp-state" + (_replan?.error ? " err" : applying ? " busy" : "");
  st.innerHTML = _replan?.error ? `<span class="msg-mark sm" data-level="bad" aria-hidden="true">!</span><span>Not applied — ${escHtml(_replan.error)}. Nothing was changed.</span>`
    : escHtml(applying ? (_replan.waiting ? `Applying — ${_replan.waiting}…` : "Applying…") : "");
  const go = $("btnReplanGo");
  go.disabled = !chosen.length || applying || !_rpCanRemove;
  go.textContent = applying ? "Applying…" : chosen.length ? `Remove ${chosen.length} & replan` : "Remove & replan";
  $("btnReplanCancel").disabled = applying;
}

// The steps. A project view lists as many as it needs (``steps``:
// [{key, title}]) and says when each is done (``ready(key)``); without a
// view, or without ``steps``, there is one: Choose. Then Confirm — the
// platform's own (what leaves, the bench tick, the reason), or, when the
// view says ``ownsConfirm: true``, none: the view's LAST step is its
// confirmation, it answers ``reason()`` and ``validate()``, and Remove &
// replan is live there. Either way the platform keeps the frame, the
// stepper, Cancel / Remove & replan and the request. A step opens only
// when every step before it is done; Remove needs something chosen.
function _rpChoiceSteps() {
  const v = _rpView;
  let st = null;
  try { st = v && (typeof v.steps === "function" ? v.steps() : v.steps); } catch (_) {}
  return Array.isArray(st) && st.length
    ? st.map(x => ({ key: String(x.key), title: String(x.title || x.key) }))
    : [{ key: "choose", title: "Choose" }];
}

function _rpReady(key, nChosen) {
  const v = _rpView;
  if (v && typeof v.ready === "function") {
    try { return !!v.ready(key); } catch (_) { return false; }
  }
  return nChosen > 0;           // the list's one step: something chosen
}

const _rpOwnsConfirm = () => !!(_rpView && _rpView.ownsConfirm);
let _rpCanRemove = false;        // on the confirming step, and it is done

function renderReplanSteps(nChosen) {
  const icon = d => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"
    stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
  const TICK = icon('<polyline points="20 6 9 17 4 12"/>');
  const steps = _rpChoiceSteps().map(x => ({ ...x, ok: _rpReady(x.key, nChosen) }));
  if (!_rpOwnsConfirm()) {
    steps.push({ key: "confirm", title: "Confirm",
                 ok: $("rpCleared").checked && !!$("rpReason").value.trim() });
  }
  let open = true;
  for (const x of steps) {
    x.open = open && (x.key !== "confirm" || nChosen > 0);
    open = x.open && x.ok;
  }
  // The current step must be open; else fall back to the last open one.
  if (!steps.some(x => x.key === _rpStep && x.open)) {
    _rpStep = [...steps].reverse().find(x => x.open)?.key || steps[0].key;
  }
  const i = steps.findIndex(x => x.key === _rpStep);
  $("rpSteps").innerHTML = steps.map(x =>
    `<button class="rp-seg${x.key === _rpStep ? " cur" : ""}${x.ok ? " done" : ""}" data-rpstep="${x.key}"` +
    `${x.open ? "" : " disabled"}${x.key === _rpStep ? ' aria-current="step"' : ""}>${x.ok ? TICK : ""}${escHtml(x.title)}</button>`
  ).join("");
  const back = i > 0
    ? `<button class="btn" data-rpstep="${steps[i - 1].key}">${icon('<polyline points="15 18 9 12 15 6"/>')} Back</button>` : "";
  const next = i < steps.length - 1
    ? `<button class="btn btn-primary" data-rpstep="${steps[i + 1].key}"${steps[i + 1].open ? "" : " disabled"}>Next ${icon('<polyline points="9 18 15 12 9 6"/>')}</button>` : "";
  $("rpNav").innerHTML = back + next;
  // Remove & replan is live on the confirming step: the platform's, or
  // the view's last when it owns Confirm.
  _rpCanRemove = nChosen > 0 && i === steps.length - 1 && (!_rpOwnsConfirm() || steps[i].open);
  const confirm = _rpStep === "confirm" && !_rpOwnsConfirm();
  $("rpStepChoose").hidden = confirm;
  $("rpStepConfirm").hidden = !confirm;
  // The view draws the step it is on.
  if (!confirm && _rpView && typeof _rpView.show === "function" && _rpShown !== _rpStep) {
    _rpShown = _rpStep;
    try { _rpView.show(_rpStep); } catch (err) { console.error("replan view show() raised:", err); }
  }
}

async function sendReplanChoice(items, reason) {
  $("btnReplanGo").disabled = true;
  try {
    await sendCmd("remove", undefined, { items, reason: String(reason || "").trim() });
    // The dialog stays open until the engine reports: applied (status
    // replan -> null, the dialog closes) or refused (error shown here).
    await refreshStatus();
  } catch (err) {
    toast(String(err), "bad");
    renderReplanList();
  }
}

async function cancelReplan() {
  try {
    await sendCmd("replan_cancel");
    $("replanModalOverlay").classList.remove("show");
    await refreshStatus();
  } catch (err) {
    toast(String(err), "bad");
  }
}

$("rpSearch").addEventListener("input", renderReplanList);
$("rpList").addEventListener("click", e => {
  const head = e.target.closest(".rp-group-head");
  if (head) {
    e.preventDefault();
    const g = head.dataset.g;
    _rpOpen.has(g) ? _rpOpen.delete(g) : _rpOpen.add(g);
    renderReplanList();
  }
});
$("rpList").addEventListener("change", e => {
  const k = e.target?.dataset?.k;
  if (k == null) return;
  e.target.checked ? _rpSel.add(k) : _rpSel.delete(k);
  renderReplanList();
});
// Step changes: the stepper's segments and the Back / Next button.
for (const id of ["rpSteps", "rpNav"]) {
  $(id).addEventListener("click", e => {
    const b = e.target.closest("[data-rpstep]");
    if (!b || b.disabled) return;
    // Keep the dialog's height: Confirm is short, Choose draws a bench.
    const body = document.querySelector("#replanModalOverlay .modal-body");
    if (_rpStep !== "confirm") body.style.minHeight = `${body.offsetHeight}px`;
    _rpStep = b.dataset.rpstep;
    renderReplanList();
    if (_rpStep === "confirm") $("rpReason").focus();
  });
}
$("rpCleared").addEventListener("change", renderReplanList);
$("rpReason").addEventListener("input", () => renderReplanSteps(_rpSel.size));
// Remove & replan. The platform's Confirm: the bench ticked and a reason
// given — the browser's own required bubble points at whichever is
// missing. A view's own Confirm: its validate() answers (and shows its
// own bubble), its reason() is sent.
$("btnReplanGo").addEventListener("click", () => {
  const items = (_replan?.items || []).filter(it => _rpSel.has(_rpKey(it))).map(it => it.item);
  if (_rpOwnsConfirm()) {
    let msg = "";
    try { msg = typeof _rpView.validate === "function" ? (_rpView.validate() || "") : ""; }
    catch (err) { msg = String(err); }
    if (msg) return;
    let reason = "";
    try { reason = typeof _rpView.reason === "function" ? _rpView.reason() : ""; } catch (_) {}
    sendReplanChoice(items, reason);
    return;
  }
  for (const el of [$("rpCleared"), $("rpReason")]) {
    if (!el.checkValidity() || (el.type === "text" && !el.value.trim())) {
      if (el.type === "text") el.value = "";
      el.reportValidity();
      return;
    }
  }
  sendReplanChoice(items, $("rpReason").value);
});
$("btnReplanCancel").addEventListener("click", cancelReplan);
// Closing the window only hides it — the Replan stays open (the Replan
// button reopens it); Cancel closes the Replan itself.
$("btnReplanClose").addEventListener("click", () => $("replanModalOverlay").classList.remove("show"));

// ───────────────────────────── Operator Actions ─────────────────────────
// Single WebSocket to /ws/operator_actions on the workspace runtime
// handles both directions:
//   server → client: ``{type:"actions", actions:[...]}`` on connect
//                    (and any future refresh)
//   client → server: ``{type:"invoke", component, method, args?}`` per click,
//                    reply: ``{type:"invoke_result", ok, msg?, text?, seconds}``
// Connection lives for the workspace session — every button click is
// a single ws.send() with no HTTP handshake, so the round-trip is
// sub-millisecond on the LAN.
// Named icon set for operator buttons — components pick by name in
// their operator_actions() declaration ({icon: "power"}). Unknown or
// missing names render text-only; icons are enhancement, not contract.
// One visual system: every glyph is pure stroke (2 px, round caps,
// no fills), and every "-off" variant is its base glyph plus the SAME
// diagonal slash — no per-icon improvisation.
const OP_SLASH = '<line x1="4" y1="4" x2="20" y2="20"/>';
const OP_BASE = {
  "power":    '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
  "zap":      '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
  "link":     '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
  "eye":      '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>',
  "forward":  '<polyline points="13 17 18 12 13 7"/><polyline points="6 17 11 12 6 7"/>',
  "backward": '<polyline points="11 17 6 12 11 7"/><polyline points="18 17 13 12 18 7"/>',
  "rotate":   '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>',
  "activity": '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
  "bell":     '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>',
};
const OP_ICONS = {
  ...OP_BASE,
  "power-off": OP_BASE["power"] + OP_SLASH,
  "zap-off":   OP_BASE["zap"]   + OP_SLASH,
  "link-off":  OP_BASE["link"]  + OP_SLASH,
  "bell-off":  OP_BASE["bell"]  + OP_SLASH,
};
const opIcon = (name, size = 14) => (name && OP_ICONS[name])
  ? `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${OP_ICONS[name]}</svg>`
  : "";

let _opActions = [];              // [{component, label, method}, ...]
let _opActionsKnown = false;      // the runtime has sent operator_actions at least once
let _opActionsExpanded = false;   // sidebar section collapsed by default

function _opActionsHtml(disabled) {
  // Group entries by component so the buttons render as a series of
  // small per-component rows — matches the operator's mental model
  // ("I want to do something with the gripper").
  const groups = new Map();
  for (const a of _opActions) {
    if (!groups.has(a.component)) groups.set(a.component, []);
    groups.get(a.component).push(a);
  }
  if (!groups.size) {
    return _opActionsKnown ? `<div class="step-empty">No operator controls declared</div>`
                           : _pendingListHtml("operator controls");
  }
  const rows = [];
  for (const [component, actions] of groups) {
    // Partition into rows: consecutive actions sharing a declared
    // ``group`` sit on ONE row of equal-width buttons; ungrouped
    // actions each take a full-width row. Declaration order rules.
    const runs = [];
    for (const a of actions) {
      const last = runs[runs.length - 1];
      if (a.group && last && last.key === a.group) last.items.push(a);
      else runs.push({ key: a.group || null, items: [a] });
    }
    const btn = (a) => `
      <button class="btn btn-sm op-action-btn"
              data-component="${escHtml(component)}"
              data-method="${escHtml(a.method)}"
              ${disabled ? "disabled" : ""}>${opIcon(a.icon)}${escHtml(a.label)}</button>
    `;
    const body = runs.map(r =>
      `<div class="op-action-row">${r.items.map(btn).join("")}</div>`
    ).join("");
    rows.push(`
      <div class="op-action-group">
        <div class="op-action-component">${escHtml(component)}</div>
        <div class="op-action-rows">${body}</div>
      </div>
    `);
  }
  return rows.join("");
}

let _opActionsLastHtml = null;
function renderOperatorActionsPanel() {
  // Sidebar section is always visible — mirrors Devices, so the
  // operator can see the surface exists even when no actions are
  // declared yet. Empty state is rendered inline.
  const list = $("opActionsList");
  const disabled = isRunning(_lastState);
  const html = _opActionsHtml(disabled);
  if (html === _opActionsLastHtml) return;
  _opActionsLastHtml = html;
  if (list) list.innerHTML = html;

  // Pendant: only show the secondary-row button when there's
  // actually something to do. The pendant row is too constrained
  // to spend a tile on an empty surface.
  // Ghosted, not hidden (design-system §4): the rail must look the
  // same every time so muscle memory holds; an empty operator-action
  // set disables the button instead of removing it.
  const pendantBtn = $("pendantOpActions");
  if (pendantBtn) {
    pendantBtn.disabled = !_opActions.length;
    pendantBtn.title = _opActions.length ? "" : "No operator controls for this workspace";
  }
  const modalBody = $("opActionsModalBody");
  if (modalBody) modalBody.innerHTML = html;
  dvRender();
}

function updateOperatorActionsGate(state) {
  // Re-render so disabled state flips with workflow state. Cheap —
  // the list itself is short.
  if (_opActions.length) renderOperatorActionsPanel();
}

function runOperatorAction(component, method, args) {
  // Fire-and-forget over the open WS; returns whether it was sent. The
  // reply comes back as an ``invoke_result``: the Devices tab's row
  // shows it when the tab started it, a message otherwise.
  if (!_muxWs || _muxWs.readyState !== 1) {
    toast(`${component}.${method}: not connected`, "bad");
    return false;
  }
  try {
    _muxWs.send(JSON.stringify({
      type: "invoke",
      payload: args ? { component, method, args } : { component, method },
    }));
    return true;
  } catch (e) {
    toast(`${component}.${method}: ${e}`, "bad");
    return false;
  }
}

// Sidebar section toggle (chevron expand/collapse — matches the
// devices / steps sections).
function _wireOpActionsSection() {
  const header = $("btnToggleOpActions");
  if (!header) return;
  header.addEventListener("click", () => {
    _opActionsExpanded = !_opActionsExpanded;
    setFold($("opActionsFold"), _opActionsExpanded, $("opActionsChevron"));
  });
}

// Click delegation — fires both for the sidebar list and the pendant
// modal body. Single handler keeps everything in lockstep with the
// re-render.
function _wireOpActionsClicks() {
  const handler = (e) => {
    const btn = e.target.closest(".op-action-btn");
    if (!btn || btn.disabled) return;
    const c = btn.dataset.component;
    const m = btn.dataset.method;
    if (c && m) runOperatorAction(c, m);
  };
  $("opActionsList")?.addEventListener("click", handler);
  $("opActionsModalBody")?.addEventListener("click", handler);
}

// Pendant Controls button — opens the modal. Modal closes via the X
// or by clicking the backdrop.
function _wirePendantOpActionsModal() {
  $("pendantOpActions")?.addEventListener("click", () => {
    $("opActionsModalOverlay")?.classList.add("show");
  });
  $("btnOpActionsModalClose")?.addEventListener("click", () => {
    $("opActionsModalOverlay")?.classList.remove("show");
  });
  $("opActionsModalOverlay")?.addEventListener("click", (e) => {
    if (e.target.id === "opActionsModalOverlay") {
      e.currentTarget.classList.remove("show");
    }
  });
}

_wireOpActionsSection();
_wireOpActionsClicks();
_wirePendantOpActionsModal();
function escAttr(s) { return escHtml(s); }

function renderStep(step, running) {
  const section = $("stepSection");
  const el = $("stepTimeline");
  const badge = $("stepCountBadge");
  if (!section || !el) return;

  const steps = step?.steps;
  if (!steps || !steps.length) {
    _lastStepLabel = "";
    _lastStepLevel = "info";
    if (_prevStepCount > 0) {
      el.innerHTML = `<div class="step-empty">No steps yet</div>`;
      if (badge) badge.textContent = "";
      _prevStepCount = 0;
    }
    return;
  }

  // ``steps`` is the timeline's TAIL (the runtime keeps its last
  // Runtime.STEP_MAX); ``total`` counts every step of the run. The badge
  // and the "did anything change" check follow the total — a full tail
  // keeps its length while its contents move on.
  const total = Number.isFinite(step?.total) ? step.total : steps.length;
  // A snapshot (a connect, a status push) is the page's tail from here on;
  // the deltas that follow append to it.
  _stepsTail = steps.slice(-STEP_TAIL_MAX);
  _stepsTotal = total;
  if (badge) badge.textContent = `${total}`;

  // Only rebuild if the step count or the running state changed
  if (total === _prevStepCount && running === _prevStepRunning) return;
  _prevStepCount = total;
  _prevStepRunning = running;

  // Auto-expand when first step arrives
  if (steps.length === 1 && !_stepsExpanded) {
    _stepsExpanded = true;
    setFold($("stepFold"), true, $("stepChevron"));
  }

  el.innerHTML = steps.map((s, i) =>
    stepCardHtml(s, (i === steps.length - 1 && running) ? "active" : "done")).join("");

  // Auto-scroll to latest
  el.scrollTop = el.scrollHeight;
  noteLastStep(steps[steps.length - 1]);
}

// One timeline card. Supports both {label, level} objects and legacy plain strings.
function stepCardHtml(s, cls) {
  const label = typeof s === "string" ? s : (s.label || "");
  const level = (typeof s === "object" && s.level) ? s.level : "info";
  return `<div class="step-card ${cls}" data-level="${esc(level)}"><span class="step-dot-wrap"><span class="step-dot"></span></span><span class="step-text">${esc(label)}</span></div>`;
}

// Track the last step. A problem step (error / warning) is a message —
// the top bar's line and its cards, id "step": shown once (status ticks
// repeat the step), replaced by the next problem, cleared — and
// forgotten — by any other step, so the same error coming back later
// (an action raising again after Resume) shows again. An error also
// sounds and raises a browser notification.
let _problemStep = "";
function noteLastStep(lastStep) {
  const lastLevel = (typeof lastStep === "object" && lastStep.level) ? lastStep.level : "info";
  const lastLabel = typeof lastStep === "string" ? lastStep : (lastStep.label || "");
  _lastStepLabel = lastLabel;
  _lastStepLevel = lastLevel;
  if (lastLevel === "error" || lastLevel === "warning") {
    if (lastLabel !== _problemStep) {
      _problemStep = lastLabel;
      if (!_isQuestionStep(lastLabel)) notify({ id: "step", level: lastLevel === "warning" ? "warn" : "bad", text: lastLabel });
      if (lastLevel === "error") { feedback.alarm(); _alarmNotify(lastLabel); }
    }
  } else if (_problemStep) {
    _problemStep = "";
    unnotify("step");
  }
}

// A step DELTA: one card appended, the previous one settled, the oldest
// dropped past the tail — never a rebuild. A tab whose list is not drawn
// yet (first step, or the snapshot never came) draws the tail it holds.
function appendStep(entry, total, running) {
  const section = $("stepSection");
  const el = $("stepTimeline");
  const badge = $("stepCountBadge");
  if (!section || !el) return;
  if (!el.querySelector(".step-card")) {
    renderStep({ steps: _stepsTail, total }, running);
    return;
  }
  const prev = el.lastElementChild;
  if (prev && prev.classList.contains("active")) {
    prev.classList.remove("active"); prev.classList.add("done");
  }
  el.insertAdjacentHTML("beforeend", stepCardHtml(entry, running ? "active" : "done"));
  while (el.querySelectorAll(".step-card").length > STEP_TAIL_MAX) el.firstElementChild.remove();
  if (badge) badge.textContent = `${total}`;
  _prevStepCount = total;
  _prevStepRunning = running;
  el.scrollTop = el.scrollHeight;
  noteLastStep(entry);
}

let _lastStepLabel = "";
let _lastStepLevel = "info";

function _alarmNotify(msg) {
  if (!("Notification" in window)) return;
  if (Notification.permission === "granted") {
    new Notification("System alarm", { body: msg, icon: "favicon.png" });
  } else if (Notification.permission !== "denied") {
    Notification.requestPermission().then(p => {
      if (p === "granted") new Notification("System alarm", { body: msg, icon: "favicon.png" });
    });
  }
}

let _lastProgress = -1;
function updateProgress(progress, launched) {
  const section = $("progressSection");
  const fill = $("progressFill");
  const label = $("progressLabel");
  if (!section || !fill || !label) return;

  if (progress == null || progress < 0 || !launched) {
    if (_lastProgress >= 0) {
      section.style.display = "none";
      _lastProgress = -1;
    }
    return;
  }

  const p = Math.min(100, Math.max(0, progress));
  section.style.display = "";
  fill.style.width = p + "%";
  fill.classList.toggle("done", p >= 100);
  label.textContent = p + "%";
  _lastProgress = p;
}

let _lastControlsState = null;
// The run's parameters still to set: each required one (not "_…", not
// optional) with no value, or a number out of its range. A project with
// its own setup screen must have been set at least once.
let _launchGate = null;
function paramsMissing(schema, values) {
  const out = [];
  const keys = Object.keys(schema).filter((k) => !k.startsWith("_"));
  if (schema._setup && !Object.keys(values || {}).length) out.push("the setup screen");
  for (const k of keys) {
    const spec = schema[k];
    if (!spec || typeof spec !== "object") continue;
    const v = values?.[k] !== undefined ? values[k] : spec.default;
    const empty = v === undefined || v === null || v === "" || (Array.isArray(v) && !v.length);
    if (empty) { if (!spec.optional) out.push(spec.label || k); continue; }
    const t = String(spec.type || "").toLowerCase();
    if ((t === "int" || t === "float") && typeof v === "number" &&
        ((spec.min !== undefined && v < spec.min) || (spec.max !== undefined && v > spec.max))) out.push(spec.label || k);
  }
  return out;
}

const SIM_SPEEDS = [0.25, 0.5, 1, 2, 4, 8, 16];
function renderControls(state, launched, running) {
  // Sidebar controls only depend on ``state`` (launched / running /
  // parking / start-label all derive from it). When state hasn't
  // changed, neither has the button set — short-circuit before
  // tearing down the DOM and reattaching listeners.
  const s = (state || "").toUpperCase();
  const key = `${s}|${_replan?.phase || ""}|${_replanAvail.ok}|${_clearOk}|${questionOpen()}|${_simSpeed.ok ? _simSpeed.v : ""}`;
  if (key === _lastControlsState) return;
  _lastControlsState = key;
  controls.innerHTML = "";

  const addBtn = (label, cmd, opts = {}) => {
    const b = document.createElement("button");
    b.className = `btn btn-sm${opts.primary ? " btn-primary" : ""}${opts.danger ? " btn-danger" : ""}${opts.warn ? " btn-warn" : ""}`;
    b.textContent = label;
    if (opts.disabled) b.disabled = true;
    if (opts.title) b.title = opts.title;
    // api.js wireCommand: the tap answers at once (sound, vibration,
    // pressed); Park and Kill are hold-to-activate.
    wireCommand(b, cmd, async () => {
      // Replan waiting for the operator's choice: the button reopens
      // the dialog instead of sending another request.
      if (cmd === "replan" && _replan) { openReplanModal(); return false; }
      if (cmd === "start" && questionOpen()) { openAnswer(); return false; }
      // Device-fault gate for Start / Resume. Identical contract to
      // the project card: fetch fresh status, prompt with the list
      // of blocking device ids if any, abort if operator cancels. See
      // deviceFaultGate in api.js.
      if (cmd === "start" || cmd === "clear") {
        const action = cmd === "clear" ? "Clear" : (s === "PAUSED") ? "Resume" : "Start";
        if (!await deviceFaultGate(wsName, action)) return false;
      }
      const kwargs = (cmd === "start" && Object.keys(_wsKwargsValues).length) ? _wsKwargsValues : undefined;
      await sendCmd(cmd, kwargs);
      await refreshStatus();
      if (cmd === "launch") loadRunParams();
    });
    controls.appendChild(b);
    return b;
  };

  // Developer mode's Workflow panel: Parameters first, then Launch (which
  // saves the scene, then launches with those parameters)
  const devHost = document.documentElement.classList.contains("embedded") && (() => { try { return window.parent.__dvLaunch; } catch (_) { return null; } })();
  if (!launched && devHost) {
    const gear = document.createElement("button");
    gear.className = "btn btn-sm";
    gear.textContent = "Parameters";
    gear.addEventListener("click", () => openParamsModal(launched));
    controls.appendChild(gear);
    const lb = document.createElement("button");
    lb.className = "btn btn-sm btn-primary";
    lb.textContent = "Launch";
    wireCommand(lb, "launch", async () => { const ok = await devHost(); await refreshStatus(); if (ok) loadRunParams(); else return false; });
    controls.appendChild(lb);
    // greyed out until the run's parameters are set (every required one, in range)
    lb.disabled = true;
    _launchGate = async () => {
      let j = null;
      try { _invalidateLaunchConfig(); j = await _getLaunchConfig(); } catch (_) {}
      const miss = j ? paramsMissing(j.kwargs_schema || {}, j.kwargs_values || {}) : ["?"];
      if (!lb.isConnected) return;
      lb.disabled = !!miss.length;
      lb.title = miss.length ? (j ? `Set the parameters first: ${miss.slice(0, 3).join(", ")}${miss.length > 3 ? "…" : ""}` : "Reading the parameters…")
                             : "Launch the project with these parameters";
    };
    _launchGate();
    return;
  }
  if (!launched) {
    addBtn("Launch", "launch", { primary: true });
  } else if (isBooting(s)) {
    const lbl = document.createElement("span");
    lbl.className = "ctrl-starting";
    lbl.textContent = "Starting…";
    controls.appendChild(lbl);
  } else {
    // PARKING is a *flag* — the robot keeps working through its
    // current step and the park-cleanup subtree, so Pause / Resume
    // must still be reachable. Only the Park button itself is
    // disabled (already parking) and Start is disabled (no new run
    // while parking is in flight). Kill remains always-on below.
    const parking   = s === "PARKING";
    const active    = running || parking;
    // "Start" while the workspace hasn't begun a run yet; "Resume"
    // once it has — even when disabled (i.e. RUNNING / PARKING).
    // The slot's *meaning* is "begin or continue the run", and
    // post-start that meaning is Resume regardless of enabled state.
    // While the run waits for an answer it reads Answer: it brings
    // the question back.
    const startLabel = questionOpen() ? "Answer" : isStarted(s) ? "Resume" : "Start";
    addBtn(startLabel, "start", { primary: true, disabled: !questionOpen() && !canStart(s) })
      .classList.toggle("start-hint", _startHint);
    addBtn("Pause",    "pause", { disabled: !active });
    addBtn("Clear",    "clear", clearControl());
    // Park only makes sense when the workflow is actually in flight.
    // Before Start the runtime is IDLE — clicking Park there would
    // trigger the cleanup subtree against a non-running workflow and
    // crash. Require ``active`` (running || parking) and disable when
    // already parking.
    // A run that waits for an answer can be parked too: the step in
    // hand is recovered first, then it parks.
    addBtn("Park",     "park",  { warn: true, disabled: !(active || questionOpen()) || parking });
    const rb = replanControl();
    addBtn(rb.label, "replan", { disabled: rb.disabled, title: rb.title });
    // Sim speed: how fast a simulation run's time passes (motion, device
    // timing, waits). Only while everything is in sim; hardware is always 1x.
    if (_simSpeed.ok) {
      const sel = document.createElement("select");
      sel.className = "btn btn-sm sim-speed";
      sel.title = "Simulation speed: how fast the run's time passes (not the arm's speed)";
      sel.setAttribute("aria-label", "Simulation speed");
      sel.innerHTML = SIM_SPEEDS.map((v) => `<option value="${v}"${v === _simSpeed.v ? " selected" : ""}>${v}x</option>`).join("");
      sel.addEventListener("change", async () => {
        sel.disabled = true;
        try { await sendCmd("speed", undefined, { speed: Number(sel.value) }); }
        catch (e) { toast(`Speed: ${e.message || e}`, "bad"); }
        _lastControlsState = "";
        await refreshStatus();
      });
      controls.appendChild(sel);
    }
  }

  // Gear button for parameters — only before launch
  if (!launched) {
    const gear = document.createElement("button");
    gear.className = "btn btn-sm";
    gear.textContent = "Parameters";
    gear.addEventListener("click", () => openParamsModal(launched));
    controls.appendChild(gear);
  }

  // Kill — separated to the right with spacer
  if (launched) {
    const spacer = document.createElement("div");
    spacer.className = "spacer";
    controls.appendChild(spacer);
    addBtn("Kill", "kill", { danger: true });
  }

}

function updateIframe(state, launched) {
  if (!wsInfo) return;
  const ready = launched && !isBooting(state);
  if (!ready) {
    if (iframeReady) {
      iframeReady = false;
      iframeUrl   = "";
      // Don't blank the iframe — leave the last rendered 3D scene
      // visible after the process exits so operators can keep
      // looking at where the run ended. The iframe's already-loaded
      // content stays cached in the browser; a fresh Launch will
      // overwrite ``frame.src`` below when the new process is ready.
      // Mux WS (steps + status + devices + ops + schedule) disconnects
      // — its endpoint is gone with the workspace process; will
      // reconnect on next Launch. Logs WS stays connected — its
      // endpoint is on the orchestrator, not the workspace process,
      // and the file persists after kill.
      disconnectWs();
      // Drop the in-memory Gantt so the next run starts blank instead
      // of overlaying onto stale state from the previous workspace.
      resetSchedule();
    }
    return;
  }
  const theme     = document.documentElement.getAttribute("data-theme") || "dark";
  const targetUrl = wsViewerUrl(wsInfo);
  if (!iframeReady || iframeUrl !== targetUrl) {
    iframeReady = true;
    iframeUrl   = targetUrl;
    // Timer-based load-failure detection. The iframe's ``error`` event
    // fires unreliably for cross-origin / 404 cases — a missing 3D
    // server typically just hangs without notifying. Toast after
    // VIEWER_LOAD_TIMEOUT_MS if ``load`` hasn't fired, so the operator
    // knows the 3D server isn't reachable (vs. assuming it's "still
    // loading"). One-shot per src change.
    const VIEWER_LOAD_TIMEOUT_MS = 10_000;
    const loadTimer = setTimeout(() => {
      toast("3D viewer didn't respond — is the workspace process up?", "warn");
    }, VIEWER_LOAD_TIMEOUT_MS);
    frame.addEventListener("load", () => {
      clearTimeout(loadTimer);
      frame.contentWindow?.postMessage({ type: "theme", value: theme }, "*");
      // Replay the pendant render state on iframe (re)load. Without
      // this, if pendant was open *before* this iframe finished
      // loading — or if the workspace switches and reloads the
      // iframe while pendant is open — the new iframe instance
      // would default to ``_pendantPaused = false``. ``apply…``
      // routes the message correctly based on current pendant +
      // preview state.
      if (_pendantMode) applyPendantRenderState();
    }, { once: true });
    frame.src = targetUrl + "/?theme=" + theme;
    placeholder.style.display = "none";
    // Single multiplexed WS handles steps + status + devices +
    // operator_actions + schedule.
    connectWs(targetUrl);
    // Gantt renders inline into the viewport's Schedule pane.
    attachSchedule($("wsSchedPane"));
  }
}

// Theme changes: postMessage the iframe instead of reloading
new MutationObserver(() => {
  if (!iframeReady) return;
  const theme = document.documentElement.getAttribute("data-theme") || "dark";
  frame.contentWindow?.postMessage({ type: "theme", value: theme }, "*");
}).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

// ---- Adaptive poll (fallback when WS not connected) ----
//
// Two independent WS health signals drive this:
//   * ``_wsConnected``  — orchestrator-level /orchestrator/ws/status
//     (aggregated, all workspaces). Set by ``connectStatusWS``.
//   * ``_muxWsAlive``   — workspace-direct /ws (runtime status events).
//
// Both being alive means we don't need to poll status at all — logs
// alone. If EITHER is down, the HTTP refreshStatus picks up the gap
// so the operator never sits on a stale UI.
let _wsConnected = false;

function scheduleWsPoll() {
  const active = ["RUNNING","ACTIVE","LAUNCHED_NOT_READY"].includes(_lastState.toUpperCase());
  const cadenceMs = active ? 1500 : 4000;
  clearTimeout(_pollTimer);
  if (_wsConnected && _muxWsAlive) {
    // All status sources alive — only poll logs (orchestrator owns
    // the log file, no WS for slow-tail snapshots).
    _pollTimer = setTimeout(async () => {
      await refreshLogs();
      scheduleWsPoll();
    }, cadenceMs);
    return;
  }
  // At least one WS is down — keep status fresh via HTTP so the
  // operator doesn't see a frozen UI while the WS retries.
  _pollTimer = setTimeout(async () => {
    await Promise.all([refreshStatus(), refreshLogs()]);
    scheduleWsPoll();
  }, cadenceMs);
}

// ---- WebSocket live status ----
try {
  connectStatusWS((statuses) => {
    _wsConnected = true;
    const st = statuses[wsName];
    if (st) { setBoot(st); updateStatusUI(st); }
  });
} catch (_) { /* WS unavailable — polling handles it */ }

// ---- Live uptime ticker (1 s interval, no server call) ----
// Guard against unchanged values — the formatted uptime only flips
// once per second of wall clock, so most ticks would write the
// same string back to the DOM and trigger needless reflow. Cache
// last value and bail if it matches.
let _lastUptimeStr = null;
setInterval(() => {
  if (_uptimeBase != null && _uptimeAt != null) {
    const elapsed = (performance.now() - _uptimeAt) / 1000;
    const live = _uptimeBase + elapsed;
    const str = fmtUptime(live) || "";
    if (str === _lastUptimeStr) return;
    _lastUptimeStr = str;
    uptimeVal.textContent = str;
    if (_pendantMode) $("pendantTimerValue").textContent = str;
  }
}, 1000);

// ---- Init ----
// One-time a11y bootstrap: mirror title → aria-label on every icon
// button. Buttons all have helpful ``title`` already; ``aria-label``
// is what screen readers announce. Cheaper to do here than to edit
// every button's HTML, and any future button gets it for free.
function _hydrateAriaLabels(root = document) {
  root.querySelectorAll('.btn-icon[title]').forEach((b) => {
    if (!b.hasAttribute('aria-label')) {
      b.setAttribute('aria-label', b.title);
    }
  });
}

// Focus management for modals — single observer covers every
// ``.modal-overlay`` element. When .show is added: remember the
// previously focused element and move focus into the modal so the
// keyboard user lands somewhere relevant. When .show is removed:
// restore focus to wherever it was. Future modals get this for free.
const _modalFocusStack = new Map();   // overlayEl → previous focus
function _focusFirstIn(overlay) {
  const candidates = overlay.querySelectorAll(
    'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'
  );
  for (const el of candidates) {
    if (el.offsetParent !== null && !el.disabled) {
      el.focus();
      return;
    }
  }
  // Fallback: make the modal body itself focusable + focus it so ESC
  // and arrow keys land somewhere.
  const body = overlay.querySelector('.modal-body') || overlay;
  body.setAttribute('tabindex', '-1');
  body.focus();
}
function _setupModalFocusObserver() {
  const observer = new MutationObserver((mutations) => {
    for (const m of mutations) {
      if (m.type !== 'attributes' || m.attributeName !== 'class') continue;
      const el = m.target;
      if (!el.classList.contains('modal-overlay')) continue;
      const wasShown = m.oldValue && m.oldValue.includes('show');
      const isShown  = el.classList.contains('show');
      if (!wasShown && isShown) {
        // Opening — remember current focus, move into modal.
        _modalFocusStack.set(el, document.activeElement);
        // Tiny defer so the show transition can paint before we focus
        // (some elements measure 0 size until visible).
        requestAnimationFrame(() => _focusFirstIn(el));
      } else if (wasShown && !isShown) {
        // Closing — restore.
        const prev = _modalFocusStack.get(el);
        _modalFocusStack.delete(el);
        if (prev && typeof prev.focus === 'function') {
          try { prev.focus(); } catch {}
        }
      }
    }
  });
  document.querySelectorAll('.modal-overlay').forEach((el) => {
    observer.observe(el, { attributes: true, attributeOldValue: true, attributeFilter: ['class'] });
  });
}

async function init() {
  _hydrateAriaLabels();
  _setupModalFocusObserver();
  _wireDevicesPanelDelegation();
  loadSimDevices();
  try {
    const j   = await apiFetch("/workspaces");
    const arr = Array.isArray(j?.workspaces) ? j.workspaces : [];
    wsInfo    = arr.find(w => w.name === wsName);

    if (!wsInfo) {
      toast(`Workspace "${wsName}" not found`, "bad");
      return;
    }

    wsLabelEl.textContent = wsInfo.label || "";
    _wsKwargsValues = {};
    const fullUrl = wsViewerUrl(wsInfo);
    urlVal.textContent = fullUrl;
    urlVal.title       = fullUrl;
    pathVal.textContent = wsInfo.path_to_file;
    pathVal.title       = wsInfo.path_to_file;

    await Promise.all([refreshStatus(), refreshLogs(), loadRunParams()]);
    // Open the live-log WS once the page knows the workspace exists.
    // The endpoint is on the orchestrator (file owner), so it stays
    // valid across workspace process Kill+Launch cycles — no need to
    // tear it down in updateIframe.
    connectLogsWS();
    scheduleWsPoll();
  } catch (err) {
    toast(String(err), "bad");
  }
}

// Collapse / expand steps
$("btnToggleSteps")?.addEventListener("click", () => {
  _stepsExpanded = !_stepsExpanded;
  setFold($("stepFold"), _stepsExpanded, $("stepChevron"));
});

// Collapse / expand devices
// Devices start collapsed — auto-expands when the first device arrives.
let _devicesExpanded = false;
$("btnToggleDevices")?.addEventListener("click", () => {
  _devicesExpanded = !_devicesExpanded;
  setFold($("devicesFold"), _devicesExpanded, $("devicesChevron"));
});

// ---- Run Parameters section ----
let _paramsExpanded = false;
const paramsPre = $("paramsPre");

$("btnToggleParams")?.addEventListener("click", () => {
  _paramsExpanded = !_paramsExpanded;
  setFold($("paramsFold"), _paramsExpanded, $("paramsChevron"));
});

$("btnCopyParams")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const text = paramsPre.textContent || "";
  if (!text.trim() || text === "(no parameters)") { toast("No parameters to copy", "warn"); return; }
  _copyToClipboard(text, e.currentTarget);
});

function formatParamsYaml(values) {
  if (!values || !Object.keys(values).length) return "(no parameters)";
  return Object.entries(values).map(([k, v]) => {
    if (v === null || v === undefined) return `${k}: null`;
    if (typeof v === "object") return `${k}: ${JSON.stringify(v)}`;
    if (typeof v === "string" && v === "") return `${k}: ""`;
    return `${k}: ${v}`;
  }).join("\n");
}

async function loadRunParams() {
  // Only show params when workspace is launched
  if (!isLaunched(_lastState)) {
    paramsPre.textContent = "(not launched)";
    return;
  }
  try {
    const j = await _getLaunchConfig();
    const schema = j.kwargs_schema || {};
    const values = j.kwargs_values || {};
    // Restore the page-side cache from the server's saved values so a
    // refresh doesn't lose what the operator set. Without this the
    // Start click after a refresh would send no kwargs and rely on
    // server-side fallback — works, but the in-page state should
    // also reflect reality.
    if (Object.keys(values).length) {
      _wsKwargsValues = { ...values };
    }
    const filtered = {};
    // Underscore keys are presentation hints (_setup, _layout), not run
    // parameters — they never reach the run, so they must not appear
    // here either.
    const fields = Object.keys(schema).filter(k => !k.startsWith("_"));
    for (const k of fields) {
      filtered[k] = values[k] !== undefined ? values[k] : (schema[k].default ?? null);
    }
    paramsPre.textContent = fields.length ? formatParamsYaml(filtered) : "(no parameters defined)";
  } catch {
    paramsPre.textContent = "(could not load)";
  }
}

$("btnRefreshLogs").addEventListener("click", (e) => { e.stopPropagation(); refreshLogs(); });
$("btnFollowLogs")?.addEventListener("click", (e) => {
  e.stopPropagation();
  _logFollowing = true;
  logPre.scrollTop = logPre.scrollHeight;
  _updateFollowBtn();
});

// Collapse / expand — clicking anywhere on the header row toggles
let _logsExpanded = false;
$("btnToggleLogs").addEventListener("click", () => {
  _logsExpanded = !_logsExpanded;
  setFold($("logFold"), _logsExpanded, $("logChevron"));
  if (_logsExpanded) refreshLogs();
});

// Clear logs — stop propagation so it doesn't also toggle collapse.
// No confirm modal: clearing logs is cheap and reversible enough
// (buffered output stays in memory), so just do it on click.
// Clear both the server-side log buffer and the panel — the Clear-logs
// button only. A Start no longer clears: each run keeps its own console
// and steps in log/<run stamp>/ (the orchestrator's log pump).
// The panel empties when the log stream says so ("reset"), in every tab.
async function clearLogs() {
  await apiFetch(`/workspace/${encodeURIComponent(wsName)}/logs`, { method: "DELETE" });
}

$("btnClearLogs").addEventListener("click", async (e) => {
  e.stopPropagation();
  try {
    await clearLogs();
  } catch (e) {
    toast("Failed to clear logs", "bad");
  }
});

// Copy helper — matches scene builder pattern (checkmark on success, fallback for non-HTTPS)
function _copyToClipboard(text, btn) {
  const origHtml = btn.innerHTML;
  const showSuccess = () => {
    btn.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="var(--green)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`;
    setTimeout(() => { btn.innerHTML = origHtml; }, 1500);
  };
  const fallback = () => {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.cssText = "position:fixed;left:-9999px;top:-9999px";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      if (ok) showSuccess(); else toast("Copy failed", "bad");
    } catch(e) { toast("Copy failed", "bad"); }
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(showSuccess).catch(fallback);
  } else {
    fallback();
  }
}

// Copy logs
$("btnCopyLogs").addEventListener("click", (e) => {
  e.stopPropagation();
  const text = logPre.textContent || "";
  if (!text.trim()) { toast("Nothing to copy", "warn"); return; }
  _copyToClipboard(text, e.currentTarget);
});

// Copy steps
$("btnCopySteps").addEventListener("click", (e) => {
  e.stopPropagation();
  const timeline = $("stepTimeline");
  const cards = timeline.querySelectorAll(".step-card .step-text");
  if (!cards.length) { toast("No steps to copy", "warn"); return; }
  const lines = Array.from(cards).map(el => el.textContent.trim());
  _copyToClipboard(lines.join("\n"), e.currentTarget);
});

// ---- Pendant mode ----
let _pendantMode = false;
// The line the messages hang under. Framed in Developer mode the pendant's
// bar is hidden: dev.js reads its line and shows it on its own.
const _HOSTED = document.documentElement.classList.contains("hosted");
function _msgLine() {
  return $(_pendantMode ? "pendantMsg" : (_HOSTED ? "deskHeadMsg" : "deskMsg"));
}
notifyHost(_msgLine());
const pendantOverlay = $("pendantOverlay");

// Pendant main-section tab: "project" (the project's screen) or
// "3d" (the live viewer, repositioned over the pane — one iframe,
// one WebGL context, zero reloads). Persisted per browser.
let _pendantTab = localStorage.getItem("pendant_tab") || "project";
if (_pendantTab === "version") _pendantTab = "project";     // the old Version section: GitHub is its own dialog now

function _positionPendant3d() {
  const pane = $("pendant3dPane");
  const area = document.querySelector(".viewer-area");
  if (!pane || !area || !_pendantMode || _pendantTab !== "3d") return;
  const r = pane.getBoundingClientRect();
  area.style.top = r.top + "px";
  area.style.left = r.left + "px";
  area.style.width = r.width + "px";
  area.style.height = r.height + "px";
}

// THE ONE PLACE pane visibility is decided: the section rail and the four
// panes (run setup, the project's screen, the 3D view, Devices) always
// agree because nothing else writes their display. Whatever changes
// what a pane holds — a screen mounting, the fallback widgets, a launch
// — calls this afterwards instead of showing the pane itself.
function _applyPendantTab() {
  const launched = isLaunched(_lastState);
  // On the operator screen the run's parameters come first: before a launch
  // Parameters is the only section (the others wait for it), and once the
  // run is up it steps aside until the next one. Developer mode's HMI tab
  // (hosted) previews every section and is not gated.
  const gated = !document.documentElement.classList.contains("hosted");
  if (gated && _setup !== false) _pendantTab = "params";
  else if (gated && _pendantTab === "params") _pendantTab = "project";
  const is3d = _pendantTab === "3d";
  const isDevices = _pendantTab === "devices";
  const isWatch = _pendantTab === "watch";
  const isParams = _pendantTab === "params";
  document.querySelectorAll(".pendant-tab").forEach(t => {
    const on = t.dataset.ptab === _pendantTab;
    t.classList.toggle("active", on);
    t.setAttribute("aria-selected", on ? "true" : "false");
    const isP = t.dataset.ptab === "params";
    t.hidden = gated && _setup === false && isP;
    const wait = gated && _setup !== false && !isP;
    t.disabled = wait;
    t.setAttribute("aria-disabled", wait ? "true" : "false");
    t.title = wait ? "Set the parameters and launch first" : (t.getAttribute("aria-label") || "");
  });
  const hmi = $("pendantHmi");
  const pane = $("pendant3dPane");
  const dev = $("pendantDevicesPane");
  const pp  = $("pendantParamsPane");
  // Project screens mount into a SHADOW root — check both trees.
  const hasScreen = !!(hmi && (hmi.childElementCount || hmi.shadowRoot?.querySelector(":not(slot)")));
  // Main is the project's own screen — before launch mounted from its
  // files with no live values (mountMainPreview), then live. A project
  // without one shows a note before launch; once up, the frame's ACTIVE
  // ROUTINE panel below. Parameters is the run setup before launch and,
  // frozen, what the run was started with after.
  const isMain = !is3d && !isDevices && !isParams && !isWatch;
  if (pp) pp.style.display = isParams ? "" : "none";
  if (hmi) hmi.style.display = (isMain && hasScreen) ? "" : "none";
  const idle = $("pendantMainIdle");
  if (idle) idle.style.display = (isMain && !hasScreen && !launched) ? "" : "none";
  if (pane) pane.style.display = is3d ? "" : "none";
  if (dev) dev.style.display = isDevices ? "" : "none";
  $("pendantWatchPane").style.display = isWatch ? "" : "none";
  if (isWatch) renderWatch();
  else { _wtPut("wtClip", ""); _wtStopVideo(); }   // no video plays unseen
  // The Devices tab asks for facts only while it is on screen.
  const dvUp = _pendantMode && isDevices;
  if (dvUp !== _dvShown) { _dvShown = dvUp; dvVisible(dvUp); }
  const hero = $("pendantHero");
  if (hero) hero.style.display = (launched && isMain && heroWanted()) ? "" : "none";
  // The 3D tab IS the desktop viewer area, chips and all.
  _applyViewerTab();
  if (is3d) requestAnimationFrame(_positionPendant3d);
}

// Desktop viewer tab: "3d" or "sched" — same schedule renderer as
// the pendant's tab, drawn into the main viewport.
let _viewerTab = "3d";

function _applyViewerTab() {
  document.querySelectorAll(".viewer-tab").forEach(t =>
    t.classList.toggle("active", t.dataset.vtab === _viewerTab));
  const isSched = _viewerTab === "sched";
  const pane = $("wsSchedPane");
  if (pane) {
    pane.style.display = isSched ? "block" : "none";
    if (isSched) showSchedule();
  }
  if (frame) frame.style.visibility = isSched ? "hidden" : "";
  const ph = $("viewerPlaceholder");
  if (ph) {
    if (isSched) ph.style.display = "none";
    else if (!frame || !frame.src || frame.src === "about:blank") ph.style.display = "";
  }
  applyPendantRenderState();
}

function applyPendantRenderState() {
  // The viewer renders only where it's visible: pendant closed →
  // desktop viewport owns it; pendant open → only on the 3D tab.
  const areaUp = _pendantMode && _pendantTab === "3d";
  document.documentElement.classList.toggle("pendant-open", _pendantMode);
  document.documentElement.classList.toggle("pendant-3d-on", areaUp);
  if (!areaUp) {
    const area = document.querySelector(".viewer-area");
    if (area) area.style.top = area.style.left = area.style.width = area.style.height = "";
  }
  const shouldPause = (_pendantMode && _pendantTab !== "3d") || _viewerTab === "sched";
  if (frame && frame.contentWindow) {
    frame.contentWindow.postMessage({ type: "render", value: shouldPause ? "pause" : "resume" }, "*");
    // Full viewer UI everywhere — the pendant's 3D tab carries the
    // exact desktop canvas controls (toolbar, home, view cube).
    frame.contentWindow.postMessage({ type: "ui", value: "full" }, "*");
  }
}

function togglePendant(on) {
  // From here on the overlay is this function's: the head script's
  // first-paint class (?pendant=1) has done its job.
  document.documentElement.classList.remove("pendant-boot");
  _pendantMode = on !== undefined ? on : !_pendantMode;
  pendantOverlay.style.display = _pendantMode ? "" : "none";
  _positionRecover();
  notifyHost(_msgLine());   // the messages hang under the bar on screen
  _applyPendantTab();
  renderLaunchCard();

  // Deep-linkable: mirror the mode into ?pendant=1 (replaceState — no
  // history entries added, back button untouched) so kiosk tablets can
  // bookmark pendant mode directly and a refresh stays in it.
  try {
    const u = new URL(window.location);
    if (_pendantMode) u.searchParams.set("pendant", "1");
    else u.searchParams.delete("pendant");
    history.replaceState(null, "", u);
  } catch (_) {}

  if (_pendantMode) {
    updatePendantUI();
    renderPendantParams();
  }
}

// Fill the pendant's parameters pane. A kiosk tablet is often the only
// screen at the bench, so entering the pendant before launch must not
// be a dead end — Start refuses without parameters, and until now
// nothing on the pendant could set them.
// Launched, the pane is the run's record: what the last Start sent, and
// when — rebuilt when a new Start writes a new record, not per tick.
let _pendantParamsFor = null;          // the setup / record we last built
async function renderPendantParams(force) {
  const pane = $("pendantParamsPane");
  if (!pane) return;
  const launched = isLaunched(_lastState);
  const form = $("pendantParamsForm");
  const foot = $("pendantParamsFoot");
  let j;
  try {
    j = await _getLaunchConfig();
  } catch (_) {
    form.innerHTML = `<div class="kwargs-empty">Could not load parameters</div>`;
    foot.innerHTML = "";
    _pendantParamsFor = null;                            // try again next time
    return;
  }
  const key = launched ? `run:${j.run_started}` : "setup";
  if (!force && _pendantParamsFor === key) return;
  _pendantParamsFor = key;
  $("ppRecord").innerHTML = launched ? recordChip(j) : "";
  $("ppHead").style.display = launched ? "" : "none";
  mountParams(
    { form, foot, id: "pp", cancel: false },            // nowhere to close TO
    j.kwargs_schema || {}, launched ? frozenValues(j) : (j.kwargs_values || {}),
    launched, wsName);
}

function updatePendantUI() {
  if (!_pendantMode) return;
  const state = (_lastState || "").toUpperCase();
  const variant = stateVariant(state);
  const running = isRunning(state);
  const launched = isLaunched(state);
  renderWatch();                                   // a stop may be waiting for its answer

  // The status-coloured line under the whole bar.
  document.querySelector(".pendant-nav").setAttribute("data-state", variant);

  // The nav state block — solid fill by variant, state text + the
  // run clock inside. The dot pulses while waiting on the operator.
  const waiting = isWaiting(state);
  const blockEl = $("pendantStateBlock");
  if (blockEl) {
    blockEl.classList.remove("ok", "warn", "bad", "off");
    blockEl.classList.add(variant);
    $("pendantStateText").textContent = stateLabel(state);
    $("pendantStateDot")?.classList.toggle("pulse", waiting);
  }

  // Run elapsed time — same behaviour as the sidebar's "Up" field
  // (workspace.js line ~349): always visible, empty when there's
  // no uptime data, ticks live while running, freezes on the final
  // value when the run ends.
  const live = _uptimeBase == null ? null
    : _uptimeAt != null ? _uptimeBase + (performance.now() - _uptimeAt) / 1000 : _uptimeBase;
  $("pendantTimerValue").textContent = live == null ? "" : fmtUptime(live) || "";

  // Step timeline in pendant — mirror the sidebar's step list, but
  // surgically. Old version rebuilt the whole innerHTML on every
  // status tick (forced full reflow). New version diffs in place:
  // reuse existing card nodes, only update text / class / level when
  // they actually changed. Only resets innerHTML when the *count*
  // changes (rare — only on new steps appearing or list being
  // cleared).
  const pendantStepsEl = $("pendantSteps");
  if (pendantStepsEl) {
    const timeline = $("stepTimeline");
    if (timeline && launched) {
      const cards = timeline.querySelectorAll(".step-card");
      const existing = pendantStepsEl.children;
      const text = (card) => card.querySelector(".step-text")?.textContent || "";
      const own  = (card) => card.lastElementChild?.textContent || "";
      const cardHtml = (card) => {
        const level = card.dataset.level || "info";
        const cls   = card.classList.contains("active") ? "active" : "done";
        return `<div class="pendant-step-card ${cls}" data-level="${level}"><span class="pendant-step-dot"></span><span>${text(card)}</span></div>`;
      };
      // One step arrived (the dashboard appended a card, and may have
      // dropped its oldest past the tail): mirror it with one append
      // and at most one removal — never a rebuild of the rail.
      const appended = cards.length === existing.length + 1 && existing.length > 0
        && own(existing[0]) === text(cards[0]);
      const shifted  = cards.length === existing.length && existing.length > 1
        && own(existing[1]) === text(cards[0]) && own(existing[0]) !== text(cards[0]);
      if (appended || shifted) {
        if (shifted) existing[0].remove();
        const last = existing[existing.length - 1];
        if (last && last.classList.contains("active")) { last.classList.remove("active"); last.classList.add("done"); }
        pendantStepsEl.insertAdjacentHTML("beforeend", cardHtml(cards[cards.length - 1]));
        pendantStepsEl.scrollTop = pendantStepsEl.scrollHeight;
      } else if (cards.length !== existing.length) {
        // Count changed otherwise (a snapshot, a cleared list) — rebuild.
        let html = "";
        cards.forEach(card => {
          const text  = card.querySelector(".step-text")?.textContent || "";
          const level = card.dataset.level || "info";
          const cls   = card.classList.contains("active") ? "active" : "done";
          html += `<div class="pendant-step-card ${cls}" data-level="${level}"><span class="pendant-step-dot"></span><span>${text}</span></div>`;
        });
        pendantStepsEl.innerHTML = html;
        pendantStepsEl.scrollTop = pendantStepsEl.scrollHeight;
      } else if (cards.length) {
        // Same count — patch in place: text, active/done class,
        // data-level. Skip writes when the value matches.
        let needsScroll = false;
        cards.forEach((card, i) => {
          const dst   = existing[i];
          const text  = card.querySelector(".step-text")?.textContent || "";
          const level = card.dataset.level || "info";
          const cls   = card.classList.contains("active") ? "active" : "done";
          const span  = dst.lastElementChild;
          if (span && span.textContent !== text) span.textContent = text;
          if (dst.dataset.level !== level) dst.dataset.level = level;
          const isActive = cls === "active";
          if (dst.classList.contains("active") !== isActive) {
            dst.classList.toggle("active", isActive);
            dst.classList.toggle("done",  !isActive);
            needsScroll = isActive;  // newly-active card → bring into view
          }
        });
        if (needsScroll) pendantStepsEl.scrollTop = pendantStepsEl.scrollHeight;
      }
    } else if (pendantStepsEl.children.length) {
      pendantStepsEl.innerHTML = "";
    }
  }

  // ── ACTIVE ROUTINE hero ──
  const hero = $("pendantHero");
  if (hero) {
    hero.style.display = (launched && _pendantTab === "project" && heroWanted()) ? "" : "none";
    if (launched) {
      // Title: the last step line (already operator words).
      const cards = document.querySelectorAll("#stepTimeline .step-card");
      const lastCard = cards.length ? cards[cards.length - 1] : null;
      $("phTitle").textContent =
        (lastCard && lastCard.querySelector(".step-text")?.textContent) ||
        (running ? "Running…" : stateLabel(state));
      $("phPct").textContent = (_lastProgress >= 0 && running) ? `${_lastProgress}%` : "";

      const counts = getScheduleCounts();
      const stepEl = $("phStep");
      const chainEl = $("phChain");
      const bar = $("pendantProgressBar");
      const fill = $("pendantProgressFill");
      if (counts && running) {
        // STEP n / N chip
        stepEl.style.display = "";
        stepEl.textContent = `STEP ${Math.min(counts.done + 1, counts.total)} / ${counts.total}`;
        // Step chain — current action bold
        chainEl.style.display = "";
        chainEl.innerHTML = counts.labels.map((l, i) =>
          i === counts.curIdx ? `<b>${esc(l)}</b>` : esc(l)).join(" › ");
        // Segments — one per plan step; current carries the live frac
        const n = Math.min(counts.total, 60);
        bar.classList.add("segmented");
        if (bar.querySelectorAll(".ph-seg").length !== n) {
          bar.querySelectorAll(".ph-seg").forEach(el => el.remove());
          for (let i = 0; i < n; i++) {
            const seg = document.createElement("span");
            seg.className = "ph-seg";
            bar.appendChild(seg);
          }
        }
        bar.querySelectorAll(".ph-seg").forEach((seg, i) => {
          seg.classList.toggle("done", i < counts.done);
          if (i === counts.curIdx && counts.frac > 0) {
            let f = seg.querySelector(".ph-seg-fill");
            if (!f) {
              f = document.createElement("span");
              f.className = "ph-seg-fill";
              seg.appendChild(f);
            }
            f.style.width = (counts.frac * 100).toFixed(0) + "%";
          } else seg.querySelector(".ph-seg-fill")?.remove();
        });
        // NEXT row
        const nextEl = $("phNext");
        if (counts.nextLabel) {
          nextEl.style.display = "";
          $("phNextLabel").textContent = counts.nextLabel;
          $("phNextEta").textContent = counts.nextEta != null ? `~${Math.round(counts.nextEta)}s` : "";
        } else nextEl.style.display = "none";
      } else {
        // No plan (or idle): plain fill bar, no chip/chain/next.
        stepEl.style.display = "none";
        chainEl.style.display = "none";
        $("phNext").style.display = "none";
        bar.classList.remove("segmented");
        bar.querySelectorAll(".ph-seg").forEach(el => el.remove());
        if (_lastProgress >= 0) {
          fill.style.width = _lastProgress + "%";
          fill.classList.toggle("done", _lastProgress >= 100);
        } else fill.style.width = "0%";
      }
    }
  }

  // Event-rail foot: warnings/faults counted from the rendered rows.
  const peFoot = $("peFoot");
  if (peFoot) {
    const rail = $("pendantSteps");
    let warns = 0, faults = 0;
    if (rail) for (const c of rail.children) {
      if (c.dataset.level === "warning") warns++;
      else if (c.dataset.level === "error") faults++;
    }
    peFoot.textContent = (rail && rail.children.length)
      ? `${warns} warning${warns === 1 ? "" : "s"} · ${faults} fault${faults === 1 ? "" : "s"}` : "";
    _setStepsAttention(warns, faults);
  }
  const peDot = $("peDot");
  if (peDot) peDot.className = "dot " + variant + (running ? " pulse" : "");

  // PARKING is a *flag* — the robot keeps working through its current
  // step and the park-cleanup subtree, so Pause / Resume stay reachable.
  // Only the Park button itself is disabled (already parking) and Start
  // is disabled (no new run while parking is in flight).
  const parking = state.toUpperCase() === "PARKING";
  const active  = running || parking;
  // Not launched, every control below is disabled (Kill too): the bar
  // shows the setup's buttons instead.
  $("pendantBar").classList.toggle("setup", _setup === true);
  // Start keeps its slot from launch to kill — an operator learns where
  // the button IS. Booting (LAUNCHED_NOT_READY) is
  // disabled too — api.js canStart, the same rule as the sidebar and
  // the project card, so the pendant can never offer Start mid-boot.
  $("pendantStart").disabled   = !questionOpen() && !canStart(state);
  $("pendantStart").classList.toggle("start-hint", _startHint);
  $("pendantStart").title      = !launched
    ? "Not launched. Set the run parameters on Parameters, then Set & Launch."
    : isBooting(state) ? "Starting…" : "";
  $("pendantPause").disabled   = !active;
  const cb = clearControl();
  $("pendantClear").disabled   = cb.disabled;
  $("pendantClear").title      = cb.title;
  // Park needs an in-flight workflow — see the sidebar comment above.
  $("pendantPark").disabled    = !(active || questionOpen()) || parking;
  const rb = replanControl();
  $("pendantReplan").disabled  = rb.disabled;
  $("pendantReplan").title     = rb.title;
  $("pendantReplan").querySelector("span").textContent = rb.label;
  $("pendantKill").disabled    = !launched;

  // Relabel the Start tile to "Resume" once the workspace has begun
  // a run — same cmd, but the slot's meaning shifts from "begin" to
  // "continue". Same rule everywhere (sidebar, project card,
  // pendant) so an operator sees one consistent vocabulary.
  const startLabelEl = $("pendantStart")?.querySelector("span");
  if (startLabelEl) {
    startLabelEl.textContent = questionOpen() ? "Answer" : isStarted(state) ? "Resume" : "Start";
  }
}

// Wire pendant buttons — api.js wireCommand, as on the sidebar and the
// project cards: the tap answers at once (sound, vibration, pressed),
// Park and Kill are hold-to-activate (the tile fills and ticks for two
// seconds under the finger, releasing early cancels).
// One run command from the pendant — the bar's tiles and the pause
// question's Resume (renderNotice) press exactly this.
async function runPendantCmd(cmd, extra, label) {
  if (cmd === "replan" && _replan) { openReplanModal(); return false; }
  if (cmd === "start" && questionOpen()) { openAnswer(); return false; }
  // Device-fault gate also covers the pendant Start/Resume — same
  // contract as the sidebar button.
  if (cmd === "start" || cmd === "clear" || cmd === "answer") {
    const action = label ? label : cmd === "clear" ? "Clear" : ((_lastState || "").toUpperCase() === "PAUSED") ? "Resume" : "Start";
    if (!await deviceFaultGate(wsName, action)) { updatePendantUI(); return false; }
  }
  try {
    const kwargs = (cmd === "start" && Object.keys(_wsKwargsValues).length) ? _wsKwargsValues : undefined;
    await sendCmd(cmd, kwargs, extra);
    await refreshStatus();
  } finally {
    updatePendantUI();
  }
}
document.querySelectorAll(".pendant-btn[data-cmd]").forEach(btn => {
  const cmd = btn.dataset.cmd;
  wireCommand(btn, cmd, () => runPendantCmd(cmd));
});



$("btnPendant").addEventListener("click", () => togglePendant(true));
document.querySelectorAll(".viewer-tab").forEach(t => {
  t.addEventListener("click", () => {
    _viewerTab = t.dataset.vtab;
    _applyViewerTab();
  });
});
document.querySelectorAll(".pendant-tab").forEach(t => {
  t.addEventListener("click", () => {
    const changed = _pendantTab !== t.dataset.ptab;
    _pendantTab = t.dataset.ptab;
    try { localStorage.setItem("pendant_tab", _pendantTab); } catch (_) {}
    _applyPendantTab();
    // A tab opens at its top, not wherever the last visit scrolled to.
    if (changed) {
      document.querySelectorAll(".pendant-body, .pp-scroll, .dv-items, .dv-detail")
        .forEach(el => { el.scrollTop = 0; });
    }
  });
});
// The section rail: collapsed by default, the toggle expands it, and
// this screen remembers which (a kiosk tablet keeps its choice).
function _setRailExpanded(on) {
  const rail = $("pendantRail"), btn = $("pendantRailToggle");
  if (!rail || !btn) return;
  rail.classList.toggle("expanded", on);
  btn.setAttribute("aria-expanded", on ? "true" : "false");
  btn.title = on ? "Collapse" : "Expand";
}
try { _setRailExpanded(localStorage.getItem("pendant_rail_expanded") === "1"); } catch (_) {}
$("pendantRailToggle")?.addEventListener("click", () => {
  const on = !$("pendantRail").classList.contains("expanded");
  _setRailExpanded(on);
  try { localStorage.setItem("pendant_rail_expanded", on ? "1" : "0"); } catch (_) {}
});
// The Steps panel: opened beside any section from the rail's Steps
// toggle, closed from there or its own chevron. Closed by default; this
// screen remembers the operator's choice. The 3D view and the covers
// follow the pane's box through their ResizeObservers.
function _setStepsOpen(on) {
  const panel = $("pendantEvents"), btn = $("pendantStepsToggle");
  if (!panel || !btn) return;
  panel.classList.toggle("collapsed", !on);
  btn.setAttribute("aria-pressed", on ? "true" : "false");
  try { localStorage.setItem("pendant_steps_open", on ? "1" : "0"); } catch (_) {}
}
try { _setStepsOpen(localStorage.getItem("pendant_steps_open") === "1"); } catch (_) {}
$("pendantStepsToggle")?.addEventListener("click", () =>
  _setStepsOpen($("pendantEvents").classList.contains("collapsed")));
$("peCollapse")?.addEventListener("click", () => _setStepsOpen(false));
window.addEventListener("resize", () => { if (_pendantMode) _positionPendant3d(); });
// The iframe + chip strip are FIXED (they must outrank the overlay),
// but the pane they cover lives in a scrolling, reflowing column —
// track every scroll (capture: any scroller) and pane resize (hero
// appearing, log growth) so they never drift apart.
window.addEventListener("scroll", () => {
  if (_pendantMode && _pendantTab === "3d") _positionPendant3d();
}, true);
if (window.ResizeObserver) {
  const _paneRO = new ResizeObserver(() => {
    if (_pendantMode && _pendantTab === "3d") _positionPendant3d();
  });
  const _p3d = $("pendant3dPane");
  if (_p3d) _paneRO.observe(_p3d);
  // The launch card and the recovery screen follow the body's box as the
  // window resizes and either rail collapses or expands.
  const _body = document.querySelector(".pendant-body");
  if (_body) new ResizeObserver(() => { _positionLaunchCard(); _positionRecover(); }).observe(_body);
}

// Enter pendant directly from the URL (kiosk mode):
//   workspace.html?name=<ws>&pendant=1
// Sound starts with the first touch (api.js feedback: the browser keeps
// audio muted until a gesture, and any tap on the page unmutes it).
if (["1", "true"].includes((params.get("pendant") || "").toLowerCase())) {
  togglePendant(true);
}



init();
