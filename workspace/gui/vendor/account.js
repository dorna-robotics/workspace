// The account area, the same on every page.
//   offline   → a "Log in" button → Dorna's sign-in in a popup window (sign in,
//               tap Connect); the modal behind it polls until approved, and offers
//               the QR code + short code for a phone ("Use your phone instead",
//               or straight away when the browser blocks the popup)
//   logged in → your initial at the bottom of the left nav → Settings, a
//               large modal with tabs down the side: Account (Log out),
//               AI (usage — a percent, never money — and what it asks
//               first), Updates (the System page's upgrade, drawn by
//               /orchestrator/system.js), Appearance
// Pages without the left nav get it in their top bar (.topbar-actions), or
// a fixed corner when a page has neither. Other scripts read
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
  css("/vendor/account.css");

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
  const toast = (msg, kind) => { try { window.showToast ? window.showToast(msg, kind || "") : console.log(msg); } catch (_) {} };

  const USER_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/></svg>`;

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

  // ── the account button ───────────────────────────────────────────
  // At the bottom of the left nav (the pages that have one), as on
  // claude.ai: your initial in a circle, your email beside it when the nav
  // is open. Pages without the nav (the pendant's header) get an icon in
  // their top bar instead. Either opens Settings.
  function hosts() {
    const nav = document.querySelector(".app-nav");
    if (nav) return [{ nav }];
    let list = Array.from(document.querySelectorAll(".topbar-actions"));
    if (!list.length) {
      let fixed = document.getElementById("acctFixed");
      if (!fixed) {
        fixed = document.createElement("div");
        fixed.id = "acctFixed"; fixed.className = "acct-fixed";
        document.body.appendChild(fixed);
      }
      list = [fixed];
    }
    return list.map((bar) => ({ bar }));
  }
  const initial = (s) => (String(s || "?").trim()[0] || "?").toUpperCase();
  function avatar(cls) {
    const on = status && status.logged_in;
    return `<div class="acct-avatar ${cls || ""}${on ? "" : " off"}" aria-hidden="true">${on ? esc(initial(status.email || status.account)) : USER_ICON}${on && status.reachable === false ? '<i class="acct-offdot"></i>' : ""}</div>`;
  }

  function render() {
    if (!document.body) return;
    const on = status && status.logged_in;
    for (const h of hosts()) {
      if (h.nav) {
        let el = h.nav.querySelector(":scope > .acct-nav");
        if (!el) {
          el = document.createElement("div");
          el.className = "acct-nav";
          h.nav.appendChild(el);
        }
        const who = on ? (status.email || status.account || "Account") : "Log in";
        const sub = on ? (status.is_admin ? "Dorna admin" : status.account || "") : "Offline mode";
        // Settings either way: Updates is there, and an offline robot updates too
        const upd = updates ? `${updates} update${updates === 1 ? "" : "s"}` : "";
        el.innerHTML = `<button type="button" class="app-nav-link acct-nav-btn" title="${esc((on ? who : "Offline mode") + " — Settings" + (upd ? " · " + upd : ""))}" aria-label="Settings${upd ? ", " + upd : ""}">
            ${avatar()}${updates ? `<span class="acct-badge" aria-hidden="true">${updates}</span>` : ""}<span class="acct-nav-txt"><span class="acct-nav-who">${esc(who)}</span><span class="acct-nav-sub">${esc(upd ? upd + " available" : sub)}</span></span></button>`;
        el.querySelector("button").onclick = () => openSettings(on ? null : "account");
        continue;
      }
      let el = h.bar.querySelector(":scope > .acct");
      if (!el) {
        el = document.createElement("div");
        el.className = "acct";
        h.bar.appendChild(el);
      }
      if (!on) {
        el.innerHTML = `<button type="button" class="btn btn-primary btn-sm acct-login">Log in</button>`;
        el.querySelector("button").onclick = openLogin;
      } else {
        el.innerHTML = `<button type="button" class="btn btn-ghost btn-sm btn-icon acct-icon" title="Settings" aria-label="Settings">${avatar("sm")}</button>`;
        el.querySelector("button").onclick = () => openSettings();
      }
    }
    if (settingsEl) paintSettings();
  }

  function usageHtml(u) {
    if (!u) return `<p class="set-p">Not known while this robot is offline.</p>`;
    if (u.unlimited) return `<div class="set-usage-big">Unlimited</div><p class="set-p">This account has no AI usage limit.</p>`;
    const p = Math.max(0, Math.min(100, Math.round(u.percent || 0)));
    const lvl = p >= 90 ? "bad" : p >= 70 ? "warn" : "ok";
    let extra = "";
    if (status.is_admin && u.credits_left != null) extra = `<p class="set-p set-admin">${esc(u.credits_left)} of ${esc(u.credits_granted)} credits left (only Dorna admins see this)</p>`;
    return `<div class="set-usage-row"><span class="set-usage-big">${p}%</span><span class="set-p">used</span></div>
      <div class="acct-bar ${lvl}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}"><span style="width:${p}%"></span></div>
      <p class="set-p">${p >= 100 ? "Out of AI usage — contact the Dorna team to add more. Projects keep running as usual." : "The assistant stops when this reaches 100%. Projects keep running either way."}</p>${extra}`;
  }

  // ── Settings: a large modal, tabs down the side ──────────────────
  // the assistant's approvals (gui/ai/settings.py): which of its actions wait for an OK
  const APPROVALS = [
    ["all", "Ask every time", "Robot moves, device changes, deleting, running commands and file edits all wait for your OK."],
    ["careful", "Ask unless it's a file edit", "File edits go ahead. Robot moves, device changes and anything that can't be undone wait for your OK."],
    ["motion", "Ask only when the robot moves", "Only launching, starting, resuming, parking or stopping a project waits for your OK."],
    ["none", "Never ask", "Everything runs without asking — robot moves too. Stay by the robot."],
  ];
  const TAB_ICONS = {
    account: USER_ICON,
    updates: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 11-3-6.7L21 8"/><polyline points="21 3 21 8 16 8"/></svg>`,
    ai: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>`,
    look: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 000 18z" fill="currentColor"/></svg>`,
  };
  const TABS = [["account", "Account"], ["ai", "AI"], ["updates", "Updates"], ["look", "Appearance"]];
  let settingsEl = null, tab = "account", approvals = null, painted = null, sysMod = null;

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
      el.innerHTML = `<div class="set-card"><p class="set-p">Couldn't load updates: ${esc(e.message || e)}</p></div>`;
    }
  }

  function closeSettings() { if (painted === "updates") unmountUpdates(); painted = null; settingsEl?.remove(); settingsEl = null; }
  function openSettings(which) {
    closeSettings();
    if (which) tab = which;
    const ov = document.createElement("div");
    ov.className = "set-overlay";
    ov.innerHTML = `<div class="set-modal" role="dialog" aria-modal="true" aria-labelledby="setTitle">
        <nav class="set-side" aria-label="Settings">
          <h2 id="setTitle" class="set-h">Settings</h2>
          <div class="set-tabs" role="tablist">${TABS.map(([k, t]) => `<button type="button" role="tab" class="set-tab" data-tab="${k}">${TAB_ICONS[k]}<span>${t}</span>${k === "updates" ? `<span class="set-tab-n"${updates ? "" : " hidden"}>${updates || ""}</span>` : ""}</button>`).join("")}</div>
        </nav>
        <section class="set-main" role="tabpanel"></section>
        <button type="button" class="set-x" aria-label="Close settings" title="Close (Esc)"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg></button>
      </div>`;
    document.body.appendChild(ov);
    settingsEl = ov;
    ov.addEventListener("pointerdown", (e) => { if (e.target === ov) closeSettings(); });
    ov.querySelector(".set-x").onclick = closeSettings;
    ov.querySelectorAll(".set-tab").forEach((b) => { b.onclick = () => { tab = b.dataset.tab; paintSettings(); }; });
    paintSettings();
    ov.querySelector(`.set-tab[data-tab="${tab}"]`)?.focus({ preventScroll: true });
    refresh(true);                                   // the latest usage
    loadApprovals();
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
    // Updates draws itself (and polls during an upgrade): leave it be on a status refresh
    if (tab === "updates" && painted === "updates") return;
    if (painted === "updates") unmountUpdates();
    painted = tab;
    main.scrollTop = 0;
    const head = (t, sub) => `<header class="set-sec-head"><h3>${t}</h3>${sub ? `<p>${sub}</p>` : ""}</header>`;
    if (tab === "account") {
      main.innerHTML = head("Account") + (on ? `
        <div class="set-card set-who">${avatar("lg")}<div class="set-who-txt">
          <div class="set-who-name">${esc(status.email || status.account || "")}</div>
          <div class="set-p">${esc(status.account || "")}${status.is_admin ? " · Dorna admin" : ""}</div></div></div>
        <div class="set-row"><div><div class="set-row-t">This robot</div>
          <div class="set-p">${status.reachable === false ? "Can't reach the Dorna server — the assistant is unavailable until it's back online." : "Connected to your Dorna account."}</div></div>
          <span class="set-pill ${status.reachable === false ? "warn" : "ok"}">${status.reachable === false ? "Offline" : "Online"}</span></div>
        <div class="set-row"><div><div class="set-row-t">Log out</div>
          <div class="set-p">This robot goes back to offline mode. Projects keep running; the assistant turns off.</div></div>
          <button type="button" class="btn btn-sm set-danger set-logout">Log out</button></div>` : `
        <div class="set-card"><div class="set-row-t">Not logged in</div>
          <p class="set-p">This robot runs its projects in offline mode. Log in to add the assistant.</p>
          <div><button type="button" class="btn btn-primary btn-sm set-login">Log in</button></div></div>`);
      main.querySelector(".set-logout")?.addEventListener("click", async () => {
        closeSettings();
        await post("/logout").catch(() => null);
        await refresh();
        toast("Logged out — this robot runs in offline mode", "");
      });
      main.querySelector(".set-login")?.addEventListener("click", () => { closeSettings(); openLogin(); });
    } else if (tab === "updates") {
      main.innerHTML = head("Updates", "What this robot has installed, and installing the latest. The robot restarts at the end.") + `<div class="set-sys"></div>`;
      mountUpdates(main.querySelector(".set-sys"));
    } else if (tab === "ai") {
      main.innerHTML = head("AI", "The assistant: how much of your account's AI usage is used, and what it asks you first.") +
        `<h4 class="set-sub">Usage</h4><div class="set-card set-usage">${on ? usageHtml(status.usage) : `<p class="set-p">Log in to see it.</p>`}</div>` +
        `<h4 class="set-sub">Approvals</h4><p class="set-p set-sub-p">Which of the assistant's actions wait for your OK. Saved for you on this robot.</p>` +
        `<div class="set-choices" role="radiogroup" aria-label="AI approvals">${APPROVALS.map(([v, t, d]) => `
          <label class="set-choice${v === "none" ? " risky" : ""}"><input type="radio" name="setApprovals" value="${v}"${approvals === v ? " checked" : ""}${approvals == null || !on ? " disabled" : ""}/>
            <span class="set-choice-txt"><span class="set-choice-t">${esc(t)}${v === "all" ? ' <em>Default</em>' : ""}</span><span class="set-p">${esc(d)}</span></span></label>`).join("")}</div>
        ${!on ? `<p class="set-p">Log in to change it.</p>` : approvals == null ? `<p class="set-p set-loading">Loading…</p>` : ""}`;
      main.querySelectorAll('input[name="setApprovals"]').forEach((r) => { r.onchange = () => saveApprovals(r.value); });
    } else if (tab === "look") {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      main.innerHTML = head("Appearance", "Applies to every page on this browser.") + `<div class="set-themes" role="radiogroup" aria-label="Theme">
        ${[["light", "Light"], ["dark", "Dark"]].map(([v, t]) => `<button type="button" role="radio" aria-checked="${cur === v}" class="set-theme${cur === v ? " on" : ""}" data-theme-pick="${v}">
          <span class="set-theme-prev ${v}"><i></i><i></i><i></i></span><span>${t}</span></button>`).join("")}</div>`;
      main.querySelectorAll(".set-theme").forEach((b) => {
        b.onclick = () => {
          if (typeof window.setTheme === "function") window.setTheme(b.dataset.themePick);
          else { document.documentElement.setAttribute("data-theme", b.dataset.themePick); try { localStorage.setItem("orch_theme", b.dataset.themePick); } catch (_) {} }
          paintSettings();
        };
      });
    }
  }
  async function loadApprovals() {
    if (!(status && status.logged_in)) return;
    try {
      const r = await fetch("/ai/api/settings", { headers: hdrs(), cache: "no-store" });
      if (r.ok) approvals = (await r.json()).approvals;
    } catch (_) {}
    if (tab === "ai") paintSettings();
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
    if (tab === "ai") paintSettings();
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

  // ── the login modal ──────────────────────────────────────────────
  let pollTimer = null;
  function loadQr() {
    if (window.QRCode) return Promise.resolve();
    return new Promise((res, rej) => {
      const s = document.createElement("script");
      s.src = "/vendor/qrcode.js"; s.onload = res; s.onerror = rej;
      document.head.appendChild(s);
    });
  }
  function qrSvg(text) {
    const q = new window.QRCode(-1, window.QRCode.ErrorCorrectLevel.M);
    q.addData(text); q.make();
    const n = q.getModuleCount(), pad = 4, size = n + pad * 2;
    let d = "";
    for (let r = 0; r < n; r++) for (let c = 0; c < n; c++) if (q.isDark(r, c)) d += `M${c + pad} ${r + pad}h1v1h-1z`;
    return `<svg viewBox="0 0 ${size} ${size}" shape-rendering="crispEdges" role="img" aria-label="QR code for the login link"><rect width="${size}" height="${size}" class="qr-bg"/><path d="${d}" class="qr-fg"/></svg>`;
  }

  // The sign-in window: Dorna's own sign-in, then one Connect tap, in a popup over this page.
  // It must open inside the click (a popup opened after an await is blocked), so it opens
  // blank and is pointed at the sign-in once the robot has its code. Blocked (a kiosk
  // browser) → the phone way: the QR code and the short code.
  let popup = null, popupWatch = null;
  const POPUP_NAME = "dornaSignIn";
  function popupFeatures() {
    const w = 480, h = 720;
    const x = Math.max(0, Math.round((window.screenX || 0) + ((window.outerWidth || w) - w) / 2));
    const y = Math.max(0, Math.round((window.screenY || 0) + ((window.outerHeight || h) - h) / 2));
    return `popup=yes,width=${w},height=${h},left=${x},top=${y}`;
  }
  function openPopup(url) {
    let w = null;
    try { w = window.open(url || "about:blank", POPUP_NAME, popupFeatures()); } catch (_) { w = null; }
    if (!w) return null;
    if (!url) {
      try {
        w.document.title = "Dorna sign-in";
        w.document.body.style.cssText = "margin:0;display:grid;place-items:center;min-height:100vh;font:15px system-ui,sans-serif;color:GrayText;background:Canvas";
        w.document.body.textContent = "Opening Dorna sign-in…";
      } catch (_) {}
    }
    try { w.focus(); } catch (_) {}
    return w;
  }
  function closePopup() {
    clearInterval(popupWatch); popupWatch = null;
    try { if (popup && !popup.closed) popup.close(); } catch (_) {}
    popup = null;
  }

  function closeLogin() {
    clearTimeout(pollTimer); pollTimer = null;
    closePopup();
    document.getElementById("acctModal")?.remove();
  }

  function phoneHtml(j) {
    return `<div class="acct-grid">
        <div class="acct-qr" aria-hidden="false"></div>
        <div class="acct-steps">
          <div class="acct-code-label">Your code</div>
          <div class="acct-code">${esc(j.user_code)}</div>
          <a class="acct-link" href="${esc(j.verify_url)}" target="_blank" rel="noopener">${esc(j.verify_url)}</a>
        </div>
      </div>`;
  }

  async function openLogin() {
    closeLogin();
    popup = openPopup(null);                       // now, while the click still counts
    const ov = document.createElement("div");
    ov.id = "acctModal"; ov.className = "acct-overlay";
    ov.innerHTML = `<div class="acct-modal" role="dialog" aria-modal="true" aria-labelledby="acctTitle">
      <div class="acct-modal-head"><h2 id="acctTitle">Log in to your Dorna account</h2>
        <button type="button" class="btn btn-ghost btn-sm btn-icon acct-x" aria-label="Close">✕</button></div>
      <div class="acct-modal-body"><div class="acct-state"><span class="acct-spin"></span>Opening Dorna sign-in…</div></div></div>`;
    document.body.appendChild(ov);
    ov.addEventListener("click", (e) => { if (e.target === ov) closeLogin(); });
    ov.querySelector(".acct-x").onclick = closeLogin;
    const body = ov.querySelector(".acct-modal-body");
    let j;
    try {
      const r = await fetch(API + "/login/start", { method: "POST", headers: hdrs(), body: "{}" });
      j = await r.json();
      if (!r.ok) throw new Error(j.error || `login failed (${r.status})`);
    } catch (e) {
      closePopup();
      body.innerHTML = `<div class="acct-err">${esc(e.message)}</div>
        <button type="button" class="btn btn-primary acct-retry">Try again</button>`;
      body.querySelector(".acct-retry").onclick = openLogin;
      return;
    }
    if (!document.body.contains(ov)) { closePopup(); return; }
    const signInUrl = j.verify_url + (j.verify_url.includes("?") ? "&" : "?") + "from=robot";
    if (popup && !popup.closed) {
      try { popup.location.href = signInUrl; } catch (_) { closePopup(); }
    }
    const popped = !!(popup && !popup.closed);
    body.innerHTML = popped ? `
      <div class="acct-popup">
        <div class="acct-state acct-state-big"><span class="acct-spin"></span><span class="acct-popup-msg">Finish signing in in the window that opened.</span></div>
        <button type="button" class="acct-textbtn acct-reopen">Reopen sign-in window</button>
      </div>
      <details class="acct-phone">
        <summary>Use your phone instead</summary>
        <p class="acct-lead">On your phone or computer, open the link or scan the code, sign in, and approve this robot.</p>
        ${phoneHtml(j)}
      </details>
      <p class="acct-foot">Without logging in, this robot still runs its projects (offline mode). Logging in adds the assistant.</p>`
    : `
      <p class="acct-lead">On your phone or computer, open the link or scan the code, sign in, and approve this robot.</p>
      ${phoneHtml(j)}
      <div class="acct-state"><span class="acct-spin"></span>Waiting for approval…</div>
      <p class="acct-foot">Without logging in, this robot still runs its projects (offline mode). Logging in adds the assistant.</p>`;
    let qrDone = false;
    const drawQr = () => {
      if (qrDone) return; qrDone = true;
      loadQr().then(() => { const q = body.querySelector(".acct-qr"); if (q) q.innerHTML = qrSvg(j.verify_url); })
        .catch(() => { const q = body.querySelector(".acct-qr"); if (q) q.remove(); });
    };
    const phone = body.querySelector(".acct-phone");
    if (phone) phone.addEventListener("toggle", () => { if (phone.open) drawQr(); }); else drawQr();
    const msgEl = body.querySelector(".acct-popup-msg");
    const reopen = body.querySelector(".acct-reopen");
    if (reopen) reopen.onclick = () => {
      const w = openPopup(signInUrl);
      if (w) { popup = w; if (msgEl) msgEl.textContent = "Finish signing in in the window that opened."; }
      else if (phone) { phone.open = true; }
    };
    if (popped) {
      popupWatch = setInterval(() => {             // closed by hand: say so; the phone way still works
        if (popup && popup.closed && msgEl) msgEl.textContent = "The sign-in window was closed. Reopen it, or use your phone.";
      }, 700);
    }
    const interval = Math.max(1, Number(j.interval) || 3) * 1000;
    const stateEl = body.querySelector(".acct-state");
    const poll = async () => {
      if (!document.body.contains(ov)) return;
      let p;
      try { p = await post("/login/poll"); } catch (_) { p = { status: "pending" }; }
      if (p.status === "ok") {
        closeLogin();
        await refresh(true);
        toast(`Logged in${status && status.email ? " as " + status.email : ""}`, "ok");
        return;
      }
      if (p.status === "expired" || p.status === "denied" || p.status === "none") {
        closePopup();
        if (reopen) reopen.remove();
        if (phone) phone.remove();                 // that code is spent
        stateEl.innerHTML = `<span class="acct-err">${p.status === "denied" ? "The login was cancelled." : "The login expired."}</span>
          <button type="button" class="btn btn-primary btn-sm acct-retry">Try again</button>`;
        stateEl.querySelector(".acct-retry").onclick = openLogin;
        return;
      }
      pollTimer = setTimeout(poll, interval);
    };
    pollTimer = setTimeout(poll, interval);
  }
  // Escape closes Settings / the login — and only that (the chat panel stays open)
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !(settingsEl || document.getElementById("acctModal"))) return;
    e.stopImmediatePropagation();
    closeLogin(); closeSettings();
  }, true);

  // ── updates waiting (the old System nav badge) ──────────────────
  // How many parts of the robot's upgrade are behind (gui/orchestrator/
  // system.py needs_update; cached server-side, a fresh check at most
  // hourly). Unknown on the first ask (the check runs in the background):
  // asked again in 20 s. The Updates tab calls __navSystemRefresh after its
  // own check.
  let updates = 0;
  function checkUpdates(again) {
    fetch("/orchestrator/api/system/summary", { headers: hdrs(), cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => {
        if (!j) return;
        if (j.to_update == null) { if (again) setTimeout(() => checkUpdates(false), 20000); return; }
        const n = j.to_update.length;
        if (n !== updates) { updates = n; render(); }
      })
      .catch(() => {});
  }
  window.__navSystemRefresh = () => checkUpdates(false);

  window.dornaAccount = {
    get status() { return status; },
    get loggedIn() { return !!(status && status.logged_in); },
    refresh, login: openLogin, settings: openSettings,
    onChange(cb) { listeners.push(cb); if (status) cb(status); },
  };

  const start = async () => {
    setInterval(() => refresh(), 60000);
    checkUpdates(true);
    setInterval(() => checkUpdates(false), 10 * 60 * 1000);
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
