// The camera frame's lights — a top-bar button on every page (gui/lights).
// Include via: <script src="/vendor/lights.js"></script>
//
// The panel: All lights, the white light, the status lights (the RGB bar:
// what it shows now), what is on when the system starts, and the light
// controller's address. One power switch feeds both lights, so the white
// light off takes the status lights with it and the status lights on
// bring the white light on — the switches show what the lights do.

(function () {
  if (window.__lightsLoaded) return;
  window.__lightsLoaded = true;

  const css = document.createElement("link");
  css.rel = "stylesheet"; css.href = "/vendor/lights.css";
  document.head.appendChild(css);

  const BULB = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18h6"/><path d="M10 22h4"/><path d="M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.2 1 2V17h6v-.3c0-.8.4-1.5 1-2A7 7 0 0 0 12 2z"/></svg>';
  const rgb = (c) => Array.isArray(c) ? `rgb(${c.map((v) => Math.max(0, Math.min(255, v | 0))).join(",")})` : "";
  let S = null, panel = null, busy = false;
  const buttons = [];

  const say = (t) => import("/vendor/messages.js").then((m) => m.toast(t, "bad")).catch(() => {});
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  async function load() {
    try {
      const r = await fetch("/api/lights", { cache: "no-store" });
      if (r.ok) S = await r.json();
    } catch (_) {}
    paint();
  }

  async function send(body) {
    if (busy) return;
    busy = true; paint();
    try {
      const r = await fetch("/api/lights", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const j = await r.json().catch(() => ({}));
      if (r.ok) S = j; else say(j.error || "The lights did not change");
    } catch (_) {
      say("The lights did not change: the system did not answer");
    }
    busy = false; paint();
  }

  function mount() {
    for (const bar of document.querySelectorAll(".topbar-actions")) {
      if (bar.querySelector(".lights-toggle")) continue;
      const b = document.createElement("button");
      b.type = "button"; b.className = "btn btn-ghost btn-sm btn-icon lights-toggle";
      b.title = "Lights"; b.setAttribute("aria-label", "Lights"); b.setAttribute("aria-haspopup", "dialog");
      b.innerHTML = BULB + '<span class="lights-dot" aria-hidden="true"></span>';
      b.onclick = (e) => { e.stopPropagation(); toggle(b); };
      const theme = bar.querySelector(".js-theme-toggle");
      bar.insertBefore(b, theme || null);
      buttons.push(b);
    }
  }

  function toggle(btn) {
    if (panel && !panel.hidden) { close(); return; }
    if (!panel) {
      panel = document.createElement("div");
      panel.className = "lights-panel"; panel.setAttribute("role", "dialog"); panel.setAttribute("aria-label", "Lights");
      panel.addEventListener("click", (e) => e.stopPropagation());
      panel.addEventListener("change", onChange);
      panel.addEventListener("submit", onHost);
      panel.addEventListener("click", onStep);
      document.body.appendChild(panel);
    }
    const r = btn.getBoundingClientRect();
    panel.style.top = `${Math.round(r.bottom + 6)}px`;
    panel.style.right = `${Math.max(8, Math.round(window.innerWidth - r.right))}px`;
    panel.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    paint(); load();
  }

  function close() {
    if (panel) panel.hidden = true;
    buttons.forEach((b) => b.setAttribute("aria-expanded", "false"));
  }

  function onChange(e) {
    const k = e.target?.dataset?.k;
    if (k) send({ [k]: e.target.checked });
  }

  // − / +: a tenth of full brightness a press, never below a tenth
  function onStep(e) {
    const b = e.target.closest?.("[data-bri]");
    if (!b || !S) return;
    const step = 255 / 10, cur = S.brightness, idx = Math.round(cur / step);      // tenths: 1..10
    const next = Math.round(Math.max(1, Math.min(10, idx + (b.dataset.bri === "+" ? 1 : -1))) * step);
    if (next !== cur) send({ brightness: next });
  }

  function onHost(e) {
    e.preventDefault();
    const v = panel.querySelector("[name=host]").value.trim();
    send({ host: v });
  }

  const sw = (k, label, on, small, hint) =>
    `<label class="switch${small ? " switch-sm" : ""}"${hint ? ` title="${esc(hint)}"` : ""}><input type="checkbox" data-k="${k}"${on ? " checked" : ""}${busy ? " disabled" : ""}/><span>${label}</span></label>`;

  function paint() {
    for (const b of buttons) {
      const on = !!(S && S.configured && S.status);
      b.dataset.look = on ? (S.situation === "alert" ? "alert" : "on") : "off";
      b.style.setProperty("--lights-now", on ? rgb(S.showing?.color) : "transparent");
      b.classList.toggle("lights-on", !!(S && S.white));
    }
    if (!panel || panel.hidden) return;
    if (panel.contains(document.activeElement) && document.activeElement.matches("input.input")) return;   // typing the address
    const more = !!panel.querySelector(".lights-more[open]");
    if (!S) { panel.innerHTML = '<div class="lights-head">Lights</div><p class="lights-note">Loading…</p>'; return; }
    const host = (label) => `<form class="lights-host"><label for="lightsHost">${label}</label>
        <div class="lights-host-row"><input class="input" id="lightsHost" name="host" placeholder="e.g. 10.0.6.108" value="${esc(S.host)}" autocomplete="off" spellcheck="false"/>
        <button class="btn btn-sm" type="submit"${busy ? " disabled" : ""}>Save</button></div></form>`;
    if (!S.configured) {
      panel.innerHTML = `<div class="lights-head">Lights</div>
        <p class="lights-note">Enter the address of the camera frame's light controller to control the lights from here.</p>${host("Light controller address")}`;
      return;
    }
    const warn = S.reachable === false
      ? `<p class="lights-warn">! The light controller at ${esc(S.host)} does not answer. The switches apply once it does.</p>` : "";
    const now = S.status
      ? `<span class="lights-now"><span class="lights-swatch" style="background:${rgb(S.showing?.color)}"></span>${esc(S.situation_text)}${S.showing?.effect && S.showing.effect !== "solid" ? ` · ${esc(S.showing.effect)}` : ""}</span>`
      : '<span class="lights-now">Off</span>';
    panel.innerHTML = `<div class="lights-head">Lights</div>${warn}
      <div class="lights-rows">
        ${sw("all", "All lights", S.white && S.status)}
        ${sw("white", "White light", S.white, false, "The work light over the bench. Turning it off turns the status lights off too (they share its power).")}
        <div class="lights-status">${sw("status", "Status lights", S.status, false, "The coloured bar: what the system is doing. Turning it on turns the white light on too (they share its power).")}${now}</div>
        <div class="lights-bri" title="The status lights' brightness (the white light is not dimmable)">
          <span>Brightness</span>
          <button class="btn btn-sm btn-icon" type="button" data-bri="-" aria-label="Dimmer"${busy || S.brightness <= 26 ? " disabled" : ""}>−</button>
          <span class="lights-bri-val">${Math.round(S.brightness / 255 * 100)}%</span>
          <button class="btn btn-sm btn-icon" type="button" data-bri="+" aria-label="Brighter"${busy || S.brightness >= 255 ? " disabled" : ""}>+</button>
        </div>
      </div>
      <div class="lights-sub">When the system starts</div>
      <div class="lights-rows">
        ${sw("white_default", "White light on", S.white_default, true)}
        ${sw("status_default", "Status lights on", S.status_default, true)}
      </div>
      <details class="lights-more"${more ? " open" : ""}><summary>Light controller</summary>${host("Address")}</details>`;
  }

  document.addEventListener("click", close);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
  window.addEventListener("resize", close);

  function start() {
    mount(); load();
    setInterval(() => { mount(); load(); }, 4000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
