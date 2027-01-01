// The system's area, the same on every page. The system is the account:
// no sign-in. Its ID (a name Dorna gives it in the admin panel, else a
// random sys-… string) sits in the top bar, left of the assistant, and opens
// Settings, a large modal with tabs down the side: System (its ID, online or
// not), Updates (the System page's upgrade, drawn by /orchestrator/system.js),
// Account (its GitHub accounts), AI (Claude Code on this system: a Claude
// account or an API key; the Dorna AI usage), Appearance (the theme, the white
// light over the bench).
// Other scripts read
// window.dornaAccount and listen for the "account-status" event.
(() => {
  if (window.dornaAccount) return;
  const API = "/account/api";

  function css(href) {
    if (document.querySelector(`link[href="${href}"]`)) return;
    const l = document.createElement("link");
    l.rel = "stylesheet"; l.href = href;
    document.head.appendChild(l);
  }

  let status = null;
  const listeners = [];
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const hdrs = () => {
    const h = { "Content-Type": "application/json" };
    try { const t = (localStorage.getItem("orch_token") || "").trim(); if (t) h["X-Orch-Token"] = t; } catch (_) {}
    return h;
  };
  const post = (path, body) => fetch(API + path, { method: "POST", headers: hdrs(),
    body: JSON.stringify(body || {}) }).then((r) => r.json());
  // copy text: the clipboard API needs https or localhost; over plain http
  // (a system's own address on the network) fall back to a hidden textarea
  async function copyText(text) {
    try { if (window.isSecureContext && navigator.clipboard) { await navigator.clipboard.writeText(text); return true; } } catch (_) {}
    const ta = document.createElement("textarea");
    ta.value = text; ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none";
    (document.querySelector(".set-overlay") || document.body).appendChild(ta);
    ta.select(); ta.setSelectionRange(0, text.length);
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) {}
    ta.remove();
    return ok;
  }
  const toast = (msg, kind) => { try { window.showToast ? window.showToast(msg, kind || "") : console.log(msg); } catch (_) {} };

  const CLOSE_ICON = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg>`;

  // ── status ───────────────────────────────────────────────────────
  async function refresh(force) {
    try {
      const r = await fetch(API + "/status" + (force ? "?refresh=1" : ""), { cache: "no-store" });
      status = await r.json();
    } catch (_) {
      status = status || { logged_in: false };
    }
    render();
    for (const cb of listeners) { try { cb(status); } catch (_) {} }
    window.dispatchEvent(new CustomEvent("account-status", { detail: status }));
    return status;
  }

  // ── the Settings button ──────────────────────────────────────────
  // In every top bar, left of the assistant: the system's name, online or
  // not, the updates waiting. A page without a top bar gets it in a corner.
  function hosts() {
    const bars = Array.from(document.querySelectorAll(".topbar-actions"));
    if (bars.length) return bars;
    let fixed = document.getElementById("acctFixed");
    if (!fixed) {
      fixed = document.createElement("div");
      fixed.id = "acctFixed"; fixed.className = "acct-fixed";
      document.body.appendChild(fixed);
    }
    return [fixed];
  }
  const SYS_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>`;
  const sysLabel = () => { const y = (status && status.system) || {}; return y.name || y.id || ""; };
  const online = () => !!(status && status.logged_in && status.reachable !== false);
  function avatar(cls) {
    return `<div class="acct-avatar ${cls || ""}${online() ? "" : " off"}" aria-hidden="true">${SYS_ICON}</div>`;
  }

  function render() {
    if (!document.body) return;
    const who = sysLabel() || "This system";
    const net = online() ? "online" : status && status.logged_in ? "offline" : "not connected to Dorna yet";
    const upd = updates ? `${updates} update${updates === 1 ? "" : "s"}` : "";
    const say = `Settings: ${who}, ${net}${upd ? ", " + upd + " available" : ""}`;
    for (const bar of hosts()) {
      let b = bar.querySelector(":scope > .acct");
      if (!b) {
        b = document.createElement("button");
        b.type = "button"; b.className = "acct";
        b.onclick = () => openSettings();
        bar.appendChild(b);
      }
      b.title = say; b.setAttribute("aria-label", say);
      b.innerHTML = `<i class="acct-dot${online() ? "" : " off"}"></i><span class="acct-who">${esc(who)}</span>${
        updates ? `<span class="acct-upd">${updates}<span> update${updates === 1 ? "" : "s"}</span></span>` : ""}`;
    }
    if (settingsEl) paintSettings();
  }

  // the Dorna AI usage (the runtime AI's, on Dorna's account server): a percent, never money
  function usageHtml(u) {
    if (!u) return `<p class="set-row-d">Usage isn't available while the Dorna server can't be reached.</p>`;
    if (u.unlimited) return `<div class="set-usage-big">Unlimited</div><p class="set-row-d">This system has no Dorna AI usage limit.</p>`;
    const p = Math.max(0, Math.min(100, Math.round(u.percent || 0)));
    const lvl = p >= 90 ? "bad" : p >= 70 ? "warn" : "ok";
    let extra = "";
    if (status.is_admin && u.credits_left != null) extra = `<p class="set-row-d">${esc(u.credits_left)} of ${esc(u.credits_granted)} credits left (visible to Dorna admins only).</p>`;
    return `<div class="set-usage-row"><span class="set-usage-big">${p}%</span><span class="set-row-d">used</span></div>
      <div class="acct-bar ${lvl}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}"><span style="width:${p}%"></span></div>
      <p class="set-row-d">${p >= 100 ? "Usage limit reached. Contact Dorna (sales@dorna.ai) to add more. Projects are not affected." : "Dorna AI pauses at 100% until more usage is added. Projects are not affected."}</p>${extra}`;
  }

  // ── Settings: a large modal, tabs down the side ──────────────────
  // One grammar for every tab (account.css): a title, then sections — a
  // label and one grouped card of rows. No line under the title: it would
  // list the tab's contents and go stale as features are added; each row
  // explains itself.
  const title = (t) => `<header class="set-title"><h3>${t}</h3></header>`;
  const sec = (label, inner, right) => `<section class="set-sec"><div class="set-sec-l"><span>${label}</span>${right ? `<span class="r">${right}</span>` : ""}</div><div class="set-group">${inner}</div></section>`;
  const row = (t, d, end) => `<div class="set-row"><div class="set-row-main"><div class="set-row-t">${t}</div>${d ? `<div class="set-row-d">${d}</div>` : ""}</div>${end || ""}</div>`;
  // The Claude and GitHub cards are rows of one shape in every state: a 40 px mark (or a
  // step's number), a title and one line, and what you do on the right, in one column
  // (.set-cl-end) shared by all rows.
  const markRow = (mark, t, d, end) => `<div class="set-row set-cl">${mark}<div class="set-row-main"><div class="set-row-t">${t}</div>${d ? `<div class="set-row-d">${d}</div>` : ""}</div>${end || ""}</div>`;
  const stepNum = (n) => `<span class="set-cl-num" aria-hidden="true">${n}</span>`;
  // the steps of what the row above started: a panel inside its card, one level down
  const steps = (...rows) => `<div class="set-cl-steps">${rows.map(([t, d, end], i) => markRow(stepNum(i + 1), t, d, end)).join("")}</div>`;
  const errLine = (e) => (e ? `<div class="set-cl-err" role="alert">${esc(e)}</div>` : "");
  // System: the name its user gave it (the ID until then), edited in place. It is only
  // what these pages show: the account and GitHub go by the ID (gui/account/client.py rename).
  let naming = false;
  function systemRow(reach) {
    const y = status.system;
    if (naming) {
      return `<div class="set-row set-who">${avatar("lg")}<form class="set-name"><input name="name" maxlength="40" autocomplete="off" spellcheck="false" aria-label="System name" placeholder="${esc(y.id)}" value="${esc(y.name || "")}">
          <button type="button" class="btn set-name-x">Cancel</button><button type="submit" class="btn btn-primary">Save</button></form></div>`;
    }
    const about = [y.name ? "ID " + esc(y.id) : "", status.is_admin ? "Dorna system" : ""].filter(Boolean).join(" · ");
    return `<div class="set-row set-who">${avatar("lg")}<div class="set-row-main">
              <div class="set-row-t">${esc(sysLabel())}</div>
              ${about ? `<div class="set-row-d">${about}</div>` : ""}</div>
              <span class="pill ${reach ? "ok" : "warn"}">${reach ? "Online" : "Offline"}</span>
              <button type="button" class="btn set-name-go">Rename</button></div>`;
  }
  function editName(on) {
    naming = on; painted = null; paintSettings();
    if (on) settingsEl.querySelector(".set-name input").select();
    else settingsEl.querySelector(".set-name-go").focus();
  }
  function wireName(main) {
    main.querySelector(".set-name-go")?.addEventListener("click", () => editName(true));
    const f = main.querySelector(".set-name");
    if (!f) return;
    f.querySelector(".set-name-x").onclick = () => editName(false);
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      const all = f.querySelectorAll("input, button");
      all.forEach((x) => { x.disabled = true; });
      const r = await post("/system", { name: f.elements.name.value.trim() }).catch(() => ({ ok: false }));
      if (!r.ok) {
        all.forEach((x) => { x.disabled = false; });
        toast(r.error || "Couldn't rename the system", "bad"); f.elements.name.focus();
        return;
      }
      status.system = r.system; naming = false; painted = null; render();
      toast(r.system.name ? `The system is now ${r.system.name}` : "The system shows its ID", "ok");
    });
  }
  // where this system is and how it is doing (gui/orchestrator/system.py machine)
  function machineRows() {
    const m = (status && status.machine) || {}, gb = (b) => Math.round(b / 2 ** 30);
    const s = m.uptime_s || 0, d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), min = Math.floor(s % 3600 / 60);
    const val = (t, v) => (v ? row(t, "", `<div class="set-row-v">${esc(v)}</div>`) : "");
    return val("Address", m.address)
      + val("Storage", m.disk_total && `${gb(m.disk_free)} GB free of ${gb(m.disk_total)} GB`)
      + val("Uptime", m.uptime_s && (d ? `${d} day${d === 1 ? "" : "s"} ${h} h` : h ? `${h} h ${min} min` : `${min} min`));
  }
  // the assistant's approvals (gui/ai/settings.py): which of its actions wait for an OK
  const APPROVALS = [
    ["all", "Ask every time", "Arm moves, device changes, deletions, commands and file edits all wait for your approval."],
    ["careful", "Ask unless it's a file edit", "File edits go ahead. Arm moves, device changes and anything that can't be undone wait for your approval."],
    ["motion", "Ask only when the arm moves", "Only launching, starting, resuming, parking or stopping a project waits for your approval."],
    ["none", "Never ask", "Everything runs without approval, arm moves included. Stay at the system."],
  ];
  // the white light over the bench (gui/orchestrator/light.py): null until asked
  let light = null;
  async function loadLight() {
    try { light = await (await fetch("/api/light", { headers: hdrs(), cache: "no-store" })).json(); } catch (_) {}
    if (settingsEl && tab === "look") paintSettings();
  }
  async function switchLight(on) {
    try {
      const r = await fetch("/api/light", { method: "POST", headers: hdrs(), body: JSON.stringify({ on }) });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || r.statusText);
      light = j;
    } catch (e) { toast("The light did not change: " + e.message, "bad"); }
    if (settingsEl && tab === "look") paintSettings();
  }
  let approvals = null;
  async function loadApprovals() {
    try {
      const r = await fetch("/ai/api/settings", { headers: hdrs(), cache: "no-store" });
      if (r.ok) approvals = (await r.json()).approvals;
    } catch (_) {}
    if (settingsEl && tab === "ai") paintSettings();
  }
  async function saveApprovals(v) {
    const was = approvals;
    approvals = v;
    try {
      const r = await fetch("/ai/api/settings", { method: "POST", headers: hdrs(), body: JSON.stringify({ approvals: v }) });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || r.statusText);
      approvals = j.approvals;
      toast(`AI approvals: ${APPROVALS.find((x) => x[0] === approvals)[1]}`, "ok");
    } catch (e) { approvals = was; toast("Couldn't save: " + e.message, "bad"); }
    if (settingsEl && tab === "ai") paintSettings();
  }
  const TAB_ICONS = {
    system: SYS_ICON,
    account: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0116 0"/></svg>`,
    updates: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 11-3-6.7L21 8"/><polyline points="21 3 21 8 16 8"/></svg>`,
    ai: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>`,
    look: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 000 18z" fill="currentColor"/></svg>`,
  };
  // the system itself, then its accounts and AI, then the look
  const TABS = [["system", "System"], ["updates", "Updates"], ["account", "Account"], ["ai", "AI"], ["look", "Appearance"]];
  let settingsEl = null, tab = "system", painted = null, sysMod = null;

  // Updates: the System page's views (/orchestrator/system.js), mounted in the tab
  function unmountUpdates() { if (sysMod) { try { sysMod.unmount(); } catch (_) {} } }
  async function mountUpdates(el) {
    css("/orchestrator/system.css");
    try {
      if (!window.DornaTime) await new Promise((res, rej) => {   // system.js formats times with it
        const sc = document.createElement("script");
        sc.src = "/vendor/time.js"; sc.onload = res; sc.onerror = () => rej(new Error("time.js didn't load"));
        document.head.appendChild(sc);
      });
      sysMod = sysMod || await import("/orchestrator/system.js");
      if (settingsEl && tab === "updates" && document.body.contains(el)) sysMod.mount(el);
    } catch (e) {
      el.innerHTML = sec("Status", row("Couldn't load updates", esc(e.message || e)));
    }
  }

  function closeSettings() {
    stopClaudePoll();
    if (painted === "updates") unmountUpdates(); painted = null; naming = false; settingsEl?.remove(); settingsEl = null; }
  function openSettings(which) {
    closeSettings();
    if (which) tab = which;
    cl = null;                                       // the Claude row asks again
    clKeyOpen = clPick = false; clErr = clTyped = "";
    loadApprovals(); loadLight();
    const ov = document.createElement("div");
    ov.className = "set-overlay";
    ov.innerHTML = `<div class="set-modal" role="dialog" aria-modal="true" aria-labelledby="setTitle">
        <nav class="set-side" aria-label="Settings">
          <h2 id="setTitle" class="set-h">Settings</h2>
          <div class="set-tabs" role="tablist">${TABS.map(([k, t]) => `<button type="button" role="tab" class="set-tab" data-tab="${k}">${TAB_ICONS[k]}<span>${t}</span>${k === "updates" ? `<span class="set-tab-n"${updates ? "" : " hidden"}>${updates || ""}</span>` : ""}</button>`).join("")}</div>
        </nav>
        <section class="set-main" role="tabpanel"></section>
        <button type="button" class="set-x" aria-label="Close settings" title="Close (Esc)">${CLOSE_ICON}</button>
      </div>`;
    document.body.appendChild(ov);
    settingsEl = ov;
    ov.addEventListener("pointerdown", (e) => { if (e.target === ov) closeSettings(); });
    ov.querySelector(".set-x").onclick = closeSettings;
    ov.querySelectorAll(".set-tab").forEach((b) => { b.onclick = () => { tab = b.dataset.tab; paintSettings(); if (tab === "look") loadLight(); }; });
    paintSettings();
    ov.querySelector(`.set-tab[data-tab="${tab}"]`)?.focus({ preventScroll: true });
    refresh(true);                                   // the latest usage
  }

  function paintSettings() {
    const ov = settingsEl;
    if (!ov) return;
    const on = status && status.logged_in;
    ov.querySelectorAll(".set-tab").forEach((b) => {
      const sel = b.dataset.tab === tab;
      b.classList.toggle("on", sel); b.setAttribute("aria-selected", String(sel)); b.tabIndex = sel ? 0 : -1;
    });
    const n = ov.querySelector(".set-tab-n");
    if (n) { n.hidden = !updates; n.textContent = updates || ""; }
    const main = ov.querySelector(".set-main");
    // Updates draws itself (and polls during an upgrade): leave it be on a status
    // refresh; the same for AI while a sign-in code or an API key is being typed
    if (tab === "updates" && painted === "updates") return;
    if (tab === "ai" && painted === "ai" && main.contains(document.activeElement) && document.activeElement.matches(".set-cl-form input")) return;
    if (tab === "system" && painted === "system" && naming) return;      // the name being typed
    if (painted === "updates") unmountUpdates();
    if (tab !== "system") naming = false;
    painted = tab;
    main.scrollTop = 0;
    if (tab === "system") {
      const reach = online();
      main.innerHTML = title("System") + sec("System", (on && status.system && status.system.id
          ? systemRow(reach)
            + (reach ? "" : row("Dorna server unreachable", "GitHub, new components and Dorna AI wait until the connection returns. Projects and the assistant are not affected."))
          : `<div class="set-row">${avatar("lg")}<div class="set-row-main">
              <div class="set-row-t">Not connected to Dorna yet</div>
              <div class="set-row-d">This system gets its ID the first time it's online, by itself. Projects run without it.</div></div>
              <span class="pill warn">Offline</span></div>`) + machineRows());
      wireName(main);
    } else if (tab === "account") {
      main.innerHTML = title("Account") + ghSections(online());
      main.querySelector(".set-gh-link")?.addEventListener("click", linkGitHub);
      main.querySelector(".set-gh-copy")?.addEventListener("click", () => {
        copyText(ghFlow.code).then((ok) => toast(ok ? "Code copied" : "Couldn't copy. Select the code and copy it", ok ? "ok" : "bad"));
      });
      main.querySelector(".set-gh-open")?.addEventListener("click", () => { if (ghFlow) ghFlow.win = openPopup(ghFlow.url, "Opening GitHub…") || ghFlow.win; });
      main.querySelector(".set-gh-cancel")?.addEventListener("click", () => { stopGitHub(); paintSettings(); });
      main.querySelectorAll(".set-gh-unlink").forEach((b) => b.addEventListener("click", async () => {
        const login = b.dataset.login;
        if (window.confirmDialog && !await window.confirmDialog({ title: `Remove ${login}?`,
          message: `${login} loses access to this system's projects on GitHub.`, confirm: "Remove", variant: "danger" })) return;
        b.disabled = true;
        const r = await post("/github", { cmd: "unlink", login }).catch(() => ({ ok: false }));
        if (!r.ok) { toast(r.error || "Couldn't remove it", "bad"); b.disabled = false; return; }
        if (status) { status.github_links = r.github_links; status.github = r.github || null; }
        toast(`${login} removed. It no longer has this system's projects on GitHub`, "ok");
        paintSettings();
      }));
    } else if (tab === "updates") {
      main.innerHTML = title("Updates") + `<div class="set-sys"></div>`;
      mountUpdates(main.querySelector(".set-sys"));
    } else if (tab === "ai") {
      main.innerHTML = title("AI") + sec("Claude", claudeSection(), cl && cl.version ? "Claude Code " + esc(cl.version) : "")
        + sec("Approvals", APPROVALS.map(([v, t, d]) => `
            <label class="set-row set-choice${v === "none" ? " risky" : ""}"><input type="radio" name="setApprovals" value="${v}"${(approvals || "all") === v ? " checked" : ""}/>
              <span class="set-row-main"><span class="set-row-t">${esc(t)}${v === "all" ? " <em>Default</em>" : ""}</span><span class="set-row-d">${esc(d)}</span></span></label>`).join(""),
            "Saved on this system")
        + (status && status.usage ? sec("Dorna AI", `<div class="set-row"><div class="set-usage">${usageHtml(status.usage)}</div></div>`) : "");
      wireClaude(main);
      main.querySelectorAll('input[name="setApprovals"]').forEach((r) => { r.onchange = () => saveApprovals(r.value); });
    } else if (tab === "look") {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      main.innerHTML = title("Appearance") + sec("Theme", `<div class="set-themes" role="radiogroup" aria-label="Theme">
        ${[["light", "Light"], ["dark", "Dark"]].map(([v, t]) => `<button type="button" role="radio" aria-checked="${cur === v}" class="set-theme${cur === v ? " on" : ""}" data-theme-pick="${v}">
          <span class="set-theme-prev ${v}"><i></i><i></i><i></i></span><span>${t}</span></button>`).join("")}</div>`)
        + (light && light.found ? sec("Lights", row("White light", "The work light over the bench",
          `<label class="switch"><input type="checkbox" role="switch" class="set-light" aria-label="White light"${light.on ? " checked" : ""}/></label>`)) : "");
      main.querySelector(".set-light")?.addEventListener("change", (e) => { e.target.disabled = true; switchLight(e.target.checked); });
      main.querySelectorAll(".set-theme").forEach((b) => {
        b.onclick = () => {
          if (typeof window.setTheme === "function") window.setTheme(b.dataset.themePick);
          else { document.documentElement.setAttribute("data-theme", b.dataset.themePick); try { localStorage.setItem("orch_theme", b.dataset.themePick); } catch (_) {} }
          paintSettings();
        };
      });
    }
  }
  // Link GitHub: GitHub's own sign-in in a small window; the Dorna server keeps the (verified)
  // username and shares the account's project repositories with it. Done when status has it.
  const GH_ICON = `<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>`;
  // Settings → Account → GitHub: the account's linked GitHub accounts (each gets every one of
  // the account's project repositories), and linking another one.

  // ── Claude: the assistant runs on Claude Code, Anthropic's program, on this
  // system (gui/ai/claude_cli.py), signed in with the customer's own Claude
  // account or an Anthropic API key. One at a time; sign out or switch any time.
  const CLAUDE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="#d97757" aria-hidden="true"><path d="M12 2l1.6 6.2L19 4.6l-3.6 5.4 6.6.2-6.2 2.2 4.6 4.8-6-2.6.6 6.4-3-5.8-3 5.8.6-6.4-6 2.6 4.6-4.8L2 10.2l6.6-.2L5 4.6l5.4 3.6z"/></svg>`;
  const KEYS_URL = "https://console.anthropic.com/settings/keys";
  let cl = null, clBusy = false, clFlow = null, clTimer = null, clKeyOpen = false, clPick = false, clErr = "", clTyped = "";
  const claudePost = (body) => fetch("/ai/api/claude", { method: "POST", headers: hdrs(), body: JSON.stringify(body) })
    .then((r) => r.json()).catch(() => ({ ok: false, error: "Couldn't reach this system's server." }));
  async function loadClaude(force) {
    if (clBusy) return;
    clBusy = true;
    try {
      const r = await fetch("/ai/api/claude" + (force ? "?refresh=1" : ""), { headers: hdrs(), cache: "no-store" });
      cl = r.ok ? await r.json() : { error: `HTTP ${r.status}` };
    } catch (_) { cl = { error: "Couldn't reach this system's server." }; }
    clBusy = false;
    window.dispatchEvent(new CustomEvent("dorna-claude", { detail: cl }));
    if (settingsEl && tab === "ai") paintSettings();
    if (cl && cl.installing) { clearTimeout(clTimer); clTimer = setTimeout(() => loadClaude(true), 3000); }
  }
  function stopClaudePoll() { clearTimeout(clTimer); clTimer = null; }
  // while a sign-in waits, ask every few seconds: a browser on this system's own
  // screen finishes it without a code
  function pollLogin() {
    stopClaudePoll();
    if (!clFlow || !settingsEl) return;
    clTimer = setTimeout(async () => {
      if (!clFlow) return;
      const r = await claudePost({ cmd: "poll" });
      if (!clFlow) return;
      if (r.ok && r.pending) return pollLogin();
      claudeDone(r);
    }, 3000);
  }
  function claudeDone(r) {
    clFlow = null; stopClaudePoll();
    if (r.ok && r.status) {
      cl = r.status; clErr = clTyped = ""; clKeyOpen = clPick = false;
      window.dispatchEvent(new CustomEvent("dorna-claude", { detail: cl }));
      toast(cl.method === "key" ? "Claude is set up with your API key" : `Signed in to Claude${cl.email ? " as " + cl.email : ""}`, "ok");
    } else {
      clErr = r.error || "That didn't work. Try again.";
    }
    paintSettings();
  }
  const clMark = `<span class="set-cl-mark">${CLAUDE_ICON}</span>`;
  // the signed-in account's initial (Claude Code gives no picture)
  const clWho = (email) => `<span class="set-cl-mark who" aria-hidden="true">${esc(email[0].toUpperCase())}</span>`;
  const clCancel = (c) => `<button type="button" class="btn ${c}">Cancel</button>`;
  // what was typed stays after an error, which is said under the field
  const clForm = (name, ph, label, go, type) => `<form class="set-cl-form"><div class="set-cl-end">
      <input type="${type || "text"}" name="${name}" autocomplete="off" spellcheck="false" placeholder="${ph}" aria-label="${label}"${clErr ? ` value="${esc(clTyped)}" aria-invalid="true"` : ""}>
      <button type="submit" class="btn btn-primary">${go}</button></div>${errLine(clErr)}</form>`;
  const clWays = () => `<div class="set-cl-ways">
      <button type="button" class="set-cl-way set-cl-login"><span class="set-row-t">${cl.method === "account" ? "Another Claude account" : "Claude account"}</span><span class="set-row-d">Pro, Max, Team or Enterprise</span></button>
      <button type="button" class="set-cl-way set-cl-keyopen"><span class="set-row-t">${cl.method === "key" ? "Another API key" : "API key"}</span><span class="set-row-d">Billed to the key's Anthropic account</span></button>
    </div>${errLine(clErr)}`;
  function claudeSection() {
    if (!cl) { loadClaude(); return markRow(clMark, "Claude", "Checking…"); }
    if (cl.error && !cl.installed) return markRow(clMark, "Claude", esc(cl.error), `<button type="button" class="btn set-cl-retry">Try again</button>`);
    if (!cl.installed) {
      return markRow(clMark, cl.installing ? "Installing Claude Code" : "Claude Code isn't installed",
        cl.installing ? "This takes a minute or two." : (cl.install_error ? esc(cl.install_error) + " " : "") + "The assistant runs on it. Installed once, over the internet.",
        cl.installing ? `<span class="pill">Installing…</span>` : `<button type="button" class="btn btn-primary set-cl-install">Install</button>`);
    }
    if (clFlow) {
      return markRow(clMark, "Sign in to Claude", "On this system's own screen it finishes by itself, without a code.", clCancel("set-cl-cancel"))
        + steps(["Sign in and click Authorize", "Claude's page opened in a new window.",
            `<div class="set-cl-end two"><button type="button" class="btn set-cl-copy">Copy address</button><button type="button" class="btn set-cl-reopen">Open again</button></div>`],
          ["Paste the code", "Claude shows it after you authorize.", clForm("code", "Code from claude.ai", "Code from claude.ai", "Continue")]);
    }
    if (clKeyOpen) {
      return markRow(clMark, "Use an API key", "Usage is billed to the key's Anthropic account. The key stays on this system.", clCancel("set-cl-keyx"))
        + steps(["Create a key", "On console.anthropic.com, under API keys.",
            `<div class="set-cl-end one"><a class="btn" href="${KEYS_URL}" target="_blank" rel="noopener">Open the console</a></div>`],
          ["Paste the key", "It starts with sk-ant-.", clForm("key", "sk-ant-…", "Anthropic API key", "Save", "password")]);
    }
    if (cl.signed_in) {
      const acct = cl.method === "account";
      const t = acct ? esc(cl.email || "Claude account") : "API key" + (cl.key_hint ? " " + esc(cl.key_hint) : "");
      const d = acct ? [cl.plan ? cl.plan[0].toUpperCase() + cl.plan.slice(1) + " plan" : "", cl.org && cl.org !== cl.email ? cl.org : ""].filter(Boolean).map(esc).join(" · ") || "Claude account"
        : "Billed to the key's Anthropic account";
      return markRow(acct && cl.email ? clWho(cl.email) : clMark, `${t} <span class="pill ok">Ready</span>`, d, clPick ? clCancel("set-cl-pickx")
          : `<div class="set-cl-acts"><button type="button" class="btn set-cl-pick">Change</button><button type="button" class="btn set-cl-out">Sign out</button></div>`)
        + (clPick ? clWays() : "");
    }
    return markRow(clMark, "Sign in to use the assistant", "Choose one. You can change it any time.") + clWays();
  }
  async function claudeLogin() {
    clErr = "";
    const w = openPopup(null, "Opening Claude sign-in…");      // now, while the click still counts
    const btn = settingsEl && settingsEl.querySelector(".set-cl-login");
    if (btn) { btn.disabled = true; btn.querySelector(".set-row-d").textContent = "Opening…"; }
    const r = await claudePost({ cmd: "login" });
    if (!r.ok || !r.url) {
      try { w && w.close(); } catch (_) {}
      clErr = r.error || "Couldn't start the sign-in."; paintSettings(); return;
    }
    clFlow = { url: r.url, win: w };
    if (w && !w.closed) { try { w.location.href = r.url; } catch (_) { clFlow.win = null; } }
    paintSettings();
    pollLogin();
  }
  function wireClaude(main) {
    main.querySelector(".set-cl-retry")?.addEventListener("click", () => { cl = null; paintSettings(); });
    main.querySelector(".set-cl-install")?.addEventListener("click", async (e) => {
      e.target.disabled = true;
      await claudePost({ cmd: "install" });
      loadClaude(true);
    });
    main.querySelectorAll(".set-cl-login").forEach((b) => b.addEventListener("click", claudeLogin));
    main.querySelector(".set-cl-reopen")?.addEventListener("click", () => { if (clFlow) clFlow.win = openPopup(clFlow.url, "Opening Claude sign-in…") || clFlow.win; });
    main.querySelector(".set-cl-copy")?.addEventListener("click", () => {
      copyText(clFlow.url).then((ok) => toast(ok ? "Address copied" : "Couldn't copy. Select the address and copy it", ok ? "ok" : "bad"));
    });
    main.querySelector(".set-cl-cancel")?.addEventListener("click", async () => {
      try { clFlow && clFlow.win && clFlow.win.close(); } catch (_) {}
      clFlow = null; clPick = false; clErr = ""; stopClaudePoll(); paintSettings();
      await claudePost({ cmd: "cancel" });
    });
    main.querySelector(".set-cl-keyopen")?.addEventListener("click", () => {
      clKeyOpen = true; clErr = ""; paintSettings();
      settingsEl?.querySelector('.set-cl-form input[name="key"]')?.focus();
    });
    main.querySelector(".set-cl-keyx")?.addEventListener("click", () => { clKeyOpen = clPick = false; clErr = clTyped = ""; paintSettings(); });
    main.querySelector(".set-cl-pick")?.addEventListener("click", () => { clPick = true; clErr = ""; paintSettings(); });
    main.querySelector(".set-cl-pickx")?.addEventListener("click", () => { clPick = false; clErr = ""; paintSettings(); });
    main.querySelectorAll(".set-cl-form").forEach((f) => f.addEventListener("submit", async (e) => {
      e.preventDefault();
      const inp = f.querySelector("input"), go = f.querySelector('[type="submit"]'), v = inp.value.trim();
      if (!v) { inp.focus(); return; }
      go.disabled = true; inp.disabled = true;
      const r = await claudePost(inp.name === "key" ? { cmd: "key", key: v } : { cmd: "code", code: v });
      // a wrong code or key: try again in place (a sign-in that ended starts over)
      if (!r.ok && !(inp.name === "code" && /ended|expired/.test(r.error || ""))) {
        clErr = r.error || "That didn't work. Try again."; clTyped = v;
        inp.blur(); paintSettings();
        settingsEl?.querySelector(".set-cl-form input")?.focus();
        return;
      }
      claudeDone(r);
    }));
    main.querySelector(".set-cl-out")?.addEventListener("click", async (e) => {
      if (window.confirmDialog && !await window.confirmDialog({ title: "Sign out of Claude?",
        message: "The assistant stops on this system until Claude is signed in again.", confirm: "Sign out", variant: "danger" })) return;
      e.target.disabled = true;
      const r = await claudePost({ cmd: "logout" });
      cl = r.status || null; clKeyOpen = clPick = false; clErr = clTyped = "";
      window.dispatchEvent(new CustomEvent("dorna-claude", { detail: cl }));
      toast("Signed out of Claude", "ok");
      paintSettings();
    });
  }

  const ghMark = `<span class="set-cl-mark gh">${GH_ICON}</span>`;
  // a linked account's picture, over the mark: without internet the mark stays
  const ghFace = (login) => `<span class="set-cl-mark gh">${GH_ICON}<img src="https://github.com/${encodeURIComponent(login)}.png?size=80" alt="" referrerpolicy="no-referrer" onerror="this.remove()"></span>`;
  // the linked accounts in one card; adding one is its own card below
  function ghSections(reach) {
    const links = (status && status.github_links) || [];
    const off = reach ? "" : " disabled";
    const rows = links.map((g) => markRow(ghFace(g.login),
      `<a href="https://github.com/${encodeURIComponent(g.login)}" target="_blank" rel="noopener">${esc(g.login)}</a>`,
      g.can_edit ? "Opens and edits this system's projects" : "Opens this system's projects",
      `<button type="button" class="btn set-gh-unlink" data-login="${esc(g.login)}"${off}>Remove</button>`)).join("");
    const add = (inner) => (rows ? sec("GitHub", rows) + sec("Add an account", inner) : sec("GitHub", inner));
    if (ghFlow) {
      return add(markRow(ghMark, "Link a GitHub account", "It finishes here by itself once you authorize.",
          `<button type="button" class="btn set-gh-cancel">Cancel</button>`)
        + steps(["Copy this code", "GitHub asks for it.",
            `<div class="set-cl-end"><span class="set-gh-code">${esc(ghFlow.code)}</span><button type="button" class="btn btn-primary set-gh-copy">Copy</button></div>`],
          ["Enter it on GitHub and click Authorize", "Sign in there as the account to link.",
            `<div class="set-cl-end one"><button type="button" class="btn set-gh-open">Open again</button></div>`]));
    }
    // the last link attempt's failure stays here, not only in a passing toast: the
    // person is usually still in GitHub's window when it comes back
    return add(markRow(ghMark, links.length ? "Link another GitHub account" : "Not linked",
      !reach ? "Waiting for the Dorna server. Linking works again once this system is online."
        : links.length ? "Each linked account gets all of this system's projects on github.com."
        : "Link GitHub accounts to open and edit this system's projects on github.com.",
      `<button type="button" class="btn set-gh-link"${off}>${ghBusy ? "Opening GitHub…" : links.length ? "Link another" : "Link GitHub"}</button>`)
      + errLine(ghErr));
  }

  let ghBusy = false, ghFlow = null, ghErr = "";          // ghFlow: {code, url, link, win, timer} while GitHub waits for the code
  function stopGitHub() {
    if (ghFlow) { clearTimeout(ghFlow.timer); try { ghFlow.win && ghFlow.win.close(); } catch (_) {} }
    ghFlow = null; ghBusy = false;
  }
  async function linkGitHub() {
    if (ghBusy || ghFlow) return;
    ghErr = "";
    const w = openPopup(null, "Opening GitHub…");     // now, while the click still counts
    ghBusy = true; paintSettings();
    const r = await post("/github", { cmd: "start" }).catch(() => ({ ok: false, error: "Couldn't reach this system's server." }));
    ghBusy = false;
    if (!r.ok || !r.user_code) {
      try { w && w.close(); } catch (_) {}
      paintSettings();
      toast(r.error || "Couldn't start linking GitHub", "bad");
      return;
    }
    const url = r.verify_url;
    let win = w;
    if (win && !win.closed) { try { win.location.href = url; } catch (_) { win = null; } }
    ghFlow = { code: r.user_code, url, link: r.link, win };
    paintSettings();
    const every = Math.max(5, Number(r.interval) || 5) * 1000;
    const poll = async () => {
      if (!ghFlow) return;
      const p = await post("/github", { cmd: "poll", link: ghFlow.link }).catch(() => ({ ok: true, status: "pending" }));
      if (!ghFlow) return;
      if (p.status === "pending" || p.ok === false && !p.status) { ghFlow.timer = setTimeout(poll, every); return; }
      const done = p.status === "ok";
      stopGitHub();
      if (!done) ghErr = p.error ? p.error : p.status === "denied" ? "GitHub linking was cancelled." : "The code expired. Try again.";
      if (done && status && p.github_links) { status.github_links = p.github_links; status.github = p.github || status.github; }
      toast(done ? `${p.login} linked. Accept GitHub's invitations to see your projects there`
        : p.error || (p.status === "denied" ? "GitHub linking was cancelled" : "The code expired. Try again"), done ? "ok" : "bad");
      paintSettings();
    };
    ghFlow.timer = setTimeout(poll, every);
  }

  // arrow keys move between the tabs
  document.addEventListener("keydown", (e) => {
    if (!settingsEl || !e.target.closest?.(".set-tab") || !["ArrowDown", "ArrowUp"].includes(e.key)) return;
    e.preventDefault();
    const ks = TABS.map((t) => t[0]), i = ks.indexOf(tab);
    tab = ks[(i + (e.key === "ArrowDown" ? 1 : ks.length - 1)) % ks.length];
    paintSettings();
    settingsEl.querySelector(`.set-tab[data-tab="${tab}"]`)?.focus();
  });

  // A sign-in window (GitHub's, Claude's) in a popup over this page. It must open inside
  // the click (a popup opened after an await is blocked), so it opens blank and is
  // pointed at the page once the system has the address.
  const POPUP_NAME = "dornaSignIn";
  const theme = () => (document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light");
  function popupFeatures() {
    const w = 480, h = 720;
    const x = Math.max(0, Math.round((window.screenX || 0) + ((window.outerWidth || w) - w) / 2));
    const y = Math.max(0, Math.round((window.screenY || 0) + ((window.outerHeight || h) - h) / 2));
    return `popup=yes,width=${w},height=${h},left=${x},top=${y}`;
  }
  function openPopup(url, waitText) {
    let w = null;
    try { w = window.open(url || "about:blank", POPUP_NAME, popupFeatures()); } catch (_) { w = null; }
    if (!w) return null;
    if (!url) {
      try {
        w.document.title = "Dorna sign-in";
        const dark = theme() === "dark";                // the platform's --bg / --muted, until the sign-in page loads
        w.document.body.style.cssText = `margin:0;display:grid;place-items:center;min-height:100vh;font:15px -apple-system,BlinkMacSystemFont,system-ui,sans-serif;color:${dark ? "#8e8e93" : "#86868b"};background:${dark ? "#000" : "#f2f2f7"}`;
        w.document.body.textContent = waitText || "Opening Dorna sign-in…";
      } catch (_) {}
    }
    try { w.focus(); } catch (_) {}
    return w;
  }
  // Escape closes Settings, and nothing else (the chat panel stays open);
  // while the name is being typed it only stops that
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !settingsEl) return;
    e.stopImmediatePropagation();
    if (naming) editName(false); else closeSettings();
  }, true);

  // ── updates waiting (the count on the Settings button) ──────────
  // How many parts of the robot's upgrade are behind (gui/orchestrator/
  // system.py needs_update; cached server-side, checked again in the
  // background when older than 10 min). While that check runs the answer is
  // the last one: asked again in 20 s. The Updates tab calls
  // __navSystemRefresh after its own check.
  let updates = 0;
  function checkUpdates(again) {
    fetch("/orchestrator/api/system/summary", { headers: hdrs(), cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => {
        if (!j) return;
        if (j.checking && again) setTimeout(() => checkUpdates(false), 20000);
        if (j.to_update == null) return;
        const n = j.to_update.length;
        if (n !== updates) { updates = n; render(); }
      })
      .catch(() => {});
  }
  window.__navSystemRefresh = () => checkUpdates(true);

  window.dornaAccount = { claude: () => cl, loadClaude,
    get status() { return status; },
    get loggedIn() { return !!(status && status.logged_in); },
    get system() { return (status && status.system) || {}; },
    refresh, settings: openSettings,
    onChange(cb) { listeners.push(cb); if (status) cb(status); },
  };

  const start = async () => {
    setInterval(() => refresh(), 60000);
    checkUpdates(true);
    setInterval(() => checkUpdates(true), 10 * 60 * 1000);
    await refresh();
    // /orchestrator/?settings=updates (the old System page's address), or an
    // upgrade this browser started (system.js keeps it through the reboot):
    // open Settings on that tab
    const u = new URL(location.href), want = u.searchParams.get("settings");
    let follow = false;
    try { follow = !!localStorage.getItem("system_upgrade"); } catch (_) {}
    if (want != null) {
      u.searchParams.delete("settings");
      history.replaceState(history.state, "", u.pathname + u.search + u.hash);
    }
    const t = follow ? "updates" : TABS.some((x) => x[0] === want) ? want : null;
    if (t) openSettings(t);
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
