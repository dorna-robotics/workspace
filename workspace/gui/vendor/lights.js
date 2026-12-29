// Settings → LED: the camera frame's lights (gui/lights), mounted in the tab
// by account.js. The switches, the brightness, what is on when the system
// starts, and the light controller's address.
//
// One power switch feeds both lights: the white light off takes the status
// light with it and the status light on brings the white light on — the
// switches show what the lights do.
import { toast } from "/vendor/messages.js";

const BULB = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18h6"/><path d="M10 22h4"/><path d="M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.2 1 2V17h6v-.3c0-.8.4-1.5 1-2A7 7 0 0 0 12 2z"/></svg>`;
const STEP = 255 / 10;             // a press of − / +: a tenth of full brightness
let root = null, S = null, busy = false, timer = null, turn = 0;

const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const rgb = (c) => `rgb(${(c || [255, 255, 255]).join(",")})`;

async function call(body) {
  const headers = { "Content-Type": "application/json" };
  const t = (localStorage.getItem("orch_token") || "").trim();
  if (t) headers["X-Orch-Token"] = t;
  const r = await fetch("/api/lights", body
    ? { method: "POST", headers, body: JSON.stringify(body) } : { headers, cache: "no-store" });
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

// while open: every 4 s, every second while the controller is being tried
async function poll() {
  clearTimeout(timer);
  const mine = ++turn;                     // a change or a closed tab since: this answer is old
  try {
    const j = await call();
    if (mine !== turn) return;
    S = j;
  } catch (_) { if (mine !== turn) return; }
  paint();
  timer = setTimeout(poll, S && S.reachable === null ? 1000 : 4000);
}

async function send(body) {
  if (busy) return;
  busy = true;
  clearTimeout(timer); turn++;
  try { S = await call(body); } catch (e) { toast("The lights did not change: " + e.message, "bad"); }
  busy = false;
  if (!root) return;
  paint(true);
  poll();
}

const section = (label, inner) => `<section class="set-sec"><div class="set-sec-l">${label}</div><div class="set-group">${inner}</div></section>`;
const row = (t, d, end) => `<div class="set-row"><div class="set-row-main"><div class="set-row-t">${t}</div>${d ? `<div class="set-row-d">${d}</div>` : ""}</div>${end}</div>`;
const sw = (k, label, on) => `<label class="switch"><input type="checkbox" role="switch" data-k="${k}" aria-label="${label}"${on ? " checked" : ""}/></label>`;
const head = (cls, t, d, end) => `<div class="set-row set-cl"><span class="set-cl-mark led-mark ${cls}">${BULB}</span>
  <div class="set-row-main"><div class="set-row-t">${t}</div><div class="set-row-d">${d}</div></div>${end || ""}</div>`;

function controls() {
  const pct = Math.round(S.brightness / 255 * 100), fx = S.showing.effect;
  const now = S.status
    ? `<span class="led-swatch" style="background:${rgb(S.showing.color)}"></span>${esc(S.situation_text)}${fx && fx !== "solid" ? ` · ${esc(fx)}` : ""}` : "Off";
  const all = sw("all", "All lights", S.white && S.status);
  const top = S.reachable === false
    ? head("warn", "The lights don't answer", `Nothing answers at ${esc(S.host)}. Changes apply once it does.`, all)
    : head(S.white ? "on" : "", "All lights", `Connected at ${esc(S.host || S.default_host)}`, all);
  return section("Lights", top
      + row("White light", "The work light over the bench. Turning it off turns the status light off too.", sw("white", "White light", S.white))
      + row("Status light", now, sw("status", "Status light", S.status))
      + row("Brightness", "The status light only", `<div class="led-bri">
          <button class="btn" type="button" data-bri="-1" aria-label="Dimmer"${pct <= 10 ? " disabled" : ""}>−</button>
          <span>${pct}%</span>
          <button class="btn" type="button" data-bri="1" aria-label="Brighter"${pct >= 100 ? " disabled" : ""}>+</button></div>`))
    + section("When the system starts",
      row("White light", "", sw("white_default", "White light when the system starts", S.white_default))
      + row("Status light", "", sw("status_default", "Status light when the system starts", S.status_default)));
}

function view() {
  if (!S) return section("Lights", head("", "Loading…", ""));
  const own = !!S.host, at = esc(S.host || S.default_host);
  const main = S.reachable === null ? section("Lights", head("", "Looking for the lights…", at))
    : S.reachable || own ? controls()
    : section("Lights", head("", "No lights found", `Nothing answers at ${at}. Not every system has lights; if this one does, check the light controller's power and network cable, or enter its address.`));
  return main + section("Light controller", `<div class="set-row set-cl"><div class="set-row-main"><div class="set-row-t">Address</div>
      <div class="set-row-d">${own ? "Leave it empty for the default" + (S.default_host ? `, ${esc(S.default_host)}` : "") : "Using the default"}</div></div>
    <form class="set-cl-form"><div class="set-cl-end"><input name="host" aria-label="Light controller address" placeholder="${esc(S.default_host)}" value="${esc(S.host)}" autocomplete="off" spellcheck="false"/>
      <button class="btn" type="submit">Save</button></div></form></div>`);
}

let drawn = "";
function paint(force) {
  const f = document.activeElement, inside = root.contains(f), field = root.querySelector("[name=host]");
  if (!force && field && (f === field || field.value !== field.defaultValue)) return;   // an address being typed
  const html = view();
  if (html === drawn && !force) return;
  const key = inside && (f.dataset.k ? `[data-k="${f.dataset.k}"]` : f.dataset.bri ? `[data-bri="${f.dataset.bri}"]` : "");
  root.innerHTML = drawn = html;
  if (key) root.querySelector(key)?.focus({ preventScroll: true });
}

function onChange(e) { if (e.target.dataset.k) send({ [e.target.dataset.k]: e.target.checked }); }
function onClick(e) {
  const b = e.target.closest("[data-bri]");
  if (b) send({ brightness: Math.round(Math.max(1, Math.min(10, Math.round(S.brightness / STEP) + Number(b.dataset.bri))) * STEP) });
}
function onSubmit(e) { e.preventDefault(); send({ host: e.target.elements.host.value.trim() }); }

export function mount(el) {
  root = el; S = null; drawn = "";
  el.addEventListener("change", onChange);
  el.addEventListener("click", onClick);
  el.addEventListener("submit", onSubmit);
  paint(); poll();
}
export function unmount() { clearTimeout(timer); turn++; root = null; }
