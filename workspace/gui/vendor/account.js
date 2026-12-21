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

  const CLOSE_ICON = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg>`;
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
    const pic = on && status.avatar ? ` has-pic" style="background-image:url('/account/api/avatar?v=${encodeURIComponent(status.avatar)}')` : "";
    return `<div class="acct-avatar ${cls || ""}${on ? "" : " off"}${pic}" aria-hidden="true">${pic ? "" : on ? esc(initial(status.name || status.email || status.account)) : USER_ICON}${on && status.reachable === false ? '<i class="acct-offdot"></i>' : ""}</div>`;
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
        const who = on ? (status.name || status.email || status.account || "Account") : "Log in";
        const sub = on ? (status.org || (status.is_admin ? "Dorna admin" : status.account || "")) : "Offline mode";
        // Settings either way: Updates is there, and an offline robot updates too
        const upd = updates ? `${updates} update${updates === 1 ? "" : "s"}` : "";
        el.innerHTML = `<button type="button" class="app-nav-link acct-nav-btn" title="${esc((on ? who : "Offline mode") + ", Settings" + (upd ? ", " + upd : ""))}" aria-label="Settings${upd ? ", " + upd : ""}">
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
    if (!u) return `<p class="set-row-d">Usage isn't available while the Dorna server can't be reached.</p>`;
    if (u.unlimited) return `<div class="set-usage-big">Unlimited</div><p class="set-row-d">This account has no AI usage limit.</p>`;
    const p = Math.max(0, Math.min(100, Math.round(u.percent || 0)));
    const lvl = p >= 90 ? "bad" : p >= 70 ? "warn" : "ok";
    let extra = "";
    if (status.is_admin && u.credits_left != null) extra = `<p class="set-row-d">${esc(u.credits_left)} of ${esc(u.credits_granted)} credits left (visible to Dorna admins only).</p>`;
    return `<div class="set-usage-row"><span class="set-usage-big">${p}%</span><span class="set-row-d">used</span></div>
      <div class="acct-bar ${lvl}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}"><span style="width:${p}%"></span></div>
      <p class="set-row-d">${p >= 100 ? "Usage limit reached. Contact Dorna (sales@dorna.ai) to add more. Projects are not affected." : "The assistant pauses at 100% until more usage is added. Projects are not affected."}</p>${extra}`;
  }

  // ── Settings: a large modal, tabs down the side ──────────────────
  // One grammar for every tab (account.css): a title, then sections — a
  // label and one grouped card of rows. No line under the title: it would
  // list the tab's contents and go stale as features are added; each row
  // explains itself.
  const title = (t) => `<header class="set-title"><h3>${t}</h3></header>`;
  const sec = (label, inner, right) => `<section class="set-sec"><div class="set-sec-l"><span>${label}</span>${right ? `<span class="r">${right}</span>` : ""}</div><div class="set-group">${inner}</div></section>`;
  const row = (t, d, end) => `<div class="set-row"><div class="set-row-main"><div class="set-row-t">${t}</div>${d ? `<div class="set-row-d">${d}</div>` : ""}</div>${end || ""}</div>`;
  // the assistant's approvals (gui/ai/settings.py): which of its actions wait for an OK
  const APPROVALS = [
    ["all", "Ask every time", "Arm moves, device changes, deletions, commands and file edits all wait for your approval."],
    ["careful", "Ask unless it's a file edit", "File edits go ahead. Arm moves, device changes and anything that can't be undone wait for your approval."],
    ["motion", "Ask only when the arm moves", "Only launching, starting, resuming, parking or stopping a project waits for your approval."],
    ["none", "Never ask", "Everything runs without approval, arm moves included. Stay at the system."],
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
      el.innerHTML = sec("Status", row("Couldn't load updates", esc(e.message || e)));
    }
  }

  function closeSettings() {
    editing = false; clearTimeout(mcpTimer); mcpSteps = false;
    if (painted === "updates") unmountUpdates(); painted = null; settingsEl?.remove(); settingsEl = null; }
  function openSettings(which) {
    closeSettings();
    if (which) tab = which;
    mcp = null;                                      // the Claude row asks the server again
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
    ov.querySelectorAll(".set-tab").forEach((b) => { b.onclick = () => { tab = b.dataset.tab; editing = false; paintSettings(); }; });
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
    // Updates draws itself (and polls during an upgrade): leave it be on a status refresh;
    // the same for Account while its name / organization form is open
    if (tab === "updates" && painted === "updates") return;
    if (tab === "account" && painted === "account" && editing) return;
    if (painted === "updates") unmountUpdates();
    painted = tab;
    main.scrollTop = 0;
    const loginBtn = `<button type="button" class="btn btn-primary set-login">Log in or sign up</button>`;
    if (tab === "account") {
      const reach = status && status.reachable !== false;
      const known = !!(status && status.name && status.org);
      main.innerHTML = title("Account") + (on
        ? sec("Profile", `<div class="set-row set-prof-row">${picBtn()}<div class="set-row-main">
              <div class="set-row-t">${esc(status.name || status.email || status.account || "")}</div>
              <div class="set-row-d">${known ? esc(status.org) + " · " : ""}${esc(status.email || "")}${status.is_admin ? " · Dorna admin" : ""}</div></div>
              <span class="pill ${reach ? "ok" : "warn"}">${reach ? "Online" : "Offline"}</span>
              <button type="button" class="btn${known ? "" : " btn-primary"} set-prof-edit"${reach ? "" : " disabled title=\"Needs the Dorna server\""}>Edit</button></div>`
            + (reach ? "" : row("Dorna server unreachable", "The assistant is unavailable until the connection returns. Projects are not affected.")))
          + sec("GitHub", ghSection(reach))
          + sec("Claude", claudeSection(reach))
          + sec("Session", row("Log out", "Disconnects this system from your account. Projects keep running; the assistant is off until you log in again.",
              `<button type="button" class="btn btn-danger set-logout">Log out</button>`))
        : sec("Profile", `<div class="set-row">${avatar("lg")}<div class="set-row-main">
              <div class="set-row-t">Not logged in</div>
              <div class="set-row-d">This system runs in offline mode. Log in to use the assistant. New to Dorna? Sign up in the same window.</div></div>${loginBtn}</div>`));
      main.querySelector(".set-prof-edit")?.addEventListener("click", () => editProfile(main.querySelector(".set-prof-row")));
      wirePic(main.querySelector(".set-prof-row"));
      main.querySelector(".set-gh-link")?.addEventListener("click", linkGitHub);
      wireClaude(main);
      main.querySelector(".set-gh-copy")?.addEventListener("click", () => {
        navigator.clipboard?.writeText(ghFlow.code).then(() => toast("Code copied", "ok"), () => {});
      });
      main.querySelector(".set-gh-open")?.addEventListener("click", () => { if (ghFlow) ghFlow.win = openPopup(ghFlow.url, "Opening GitHub…") || ghFlow.win; });
      main.querySelector(".set-gh-cancel")?.addEventListener("click", () => { stopGitHub(); paintSettings(); });
      main.querySelectorAll(".set-gh-perm").forEach((sel) => sel.addEventListener("change", async () => {
        const login = sel.dataset.login, can_edit = sel.value === "edit";
        sel.disabled = true;
        const r = await post("/github", { cmd: "set", login, can_edit }).catch(() => ({ ok: false }));
        if (!r.ok) { toast(r.error || "Couldn't change it", "bad"); paintSettings(); return; }
        if (status) status.github_links = r.github_links;
        toast(`${login} can ${can_edit ? "edit" : "view"} your projects on GitHub`, "ok");
        paintSettings();
      }));
      main.querySelectorAll(".set-gh-unlink").forEach((b) => b.addEventListener("click", async () => {
        const login = b.dataset.login;
        if (window.confirmDialog && !await window.confirmDialog({ title: `Remove ${login}?`,
          message: `${login} loses access to this account's projects on GitHub.`, confirm: "Remove", variant: "danger" })) return;
        b.disabled = true;
        const r = await post("/github", { cmd: "unlink", login }).catch(() => ({ ok: false }));
        if (!r.ok) { toast(r.error || "Couldn't remove it", "bad"); b.disabled = false; return; }
        if (status) { status.github_links = r.github_links; status.github = r.github || null; }
        toast(`${login} removed. It no longer has your projects on GitHub`, "ok");
        paintSettings();
      }));
      main.querySelector(".set-logout")?.addEventListener("click", async () => {
        await post("/logout").catch(() => null);         // Settings stays open: Account redraws as logged out
        await refresh();
        toast("Logged out. This system runs in offline mode", "");
      });
    } else if (tab === "updates") {
      main.innerHTML = title("Updates") + `<div class="set-sys"></div>`;
      mountUpdates(main.querySelector(".set-sys"));
    } else if (tab === "ai") {
      main.innerHTML = title("AI") + (on
        ? sec("Usage", `<div class="set-row"><div class="set-usage">${usageHtml(status.usage)}</div></div>`)
          + sec("Approvals", APPROVALS.map(([v, t, d]) => `
              <label class="set-row set-choice${v === "none" ? " risky" : ""}"><input type="radio" name="setApprovals" value="${v}"${approvals === v ? " checked" : ""}/>
                <span class="set-row-main"><span class="set-row-t">${esc(t)}${v === "all" ? " <em>Default</em>" : ""}</span><span class="set-row-d">${esc(d)}</span></span></label>`).join(""),
              "Saved for you on this system")
        : sec("Assistant", row("Log in to use the assistant", "Usage and approvals belong to your Dorna account. Projects run without logging in.", loginBtn)));
      main.querySelectorAll('input[name="setApprovals"]').forEach((r) => { r.onchange = () => saveApprovals(r.value); });
    } else if (tab === "look") {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      main.innerHTML = title("Appearance") + sec("Theme", `<div class="set-themes" role="radiogroup" aria-label="Theme">
        ${[["light", "Light"], ["dark", "Dark"]].map(([v, t]) => `<button type="button" role="radio" aria-checked="${cur === v}" class="set-theme${cur === v ? " on" : ""}" data-theme-pick="${v}">
          <span class="set-theme-prev ${v}"><i></i><i></i><i></i></span><span>${t}</span></button>`).join("")}</div>`);
      main.querySelectorAll(".set-theme").forEach((b) => {
        b.onclick = () => {
          if (typeof window.setTheme === "function") window.setTheme(b.dataset.themePick);
          else { document.documentElement.setAttribute("data-theme", b.dataset.themePick); try { localStorage.setItem("orch_theme", b.dataset.themePick); } catch (_) {} }
          paintSettings();
        };
      });
    }
    // the login opens over Settings; closing it (done or cancelled) shows this tab again, redrawn
    main.querySelector(".set-login")?.addEventListener("click", () => openLogin());
  }
  function shrinkPic(fileObj) {
    return new Promise((res, rej) => {
      const img = new Image(), url = URL.createObjectURL(fileObj);
      img.onload = () => {
        const k = Math.min(1, 512 / Math.max(img.width, img.height));
        const c = document.createElement("canvas");
        c.width = Math.max(1, Math.round(img.width * k)); c.height = Math.max(1, Math.round(img.height * k));
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        res(c.toDataURL("image/jpeg", 0.9));
      };
      img.onerror = () => { URL.revokeObjectURL(url); rej(new Error("That file isn't a picture")); };
      img.src = url;
    });
  }
  // The profile picture: tap the avatar, pick a file — saved at once (≤512 px JPEG → the
  // server's 256 px square). Removing it is in Edit.
  const CAM_ICON = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 8h3l2-2.5h6L17 8h3a1 1 0 011 1v9a1 1 0 01-1 1H4a1 1 0 01-1-1V9a1 1 0 011-1z"/><circle cx="12" cy="13" r="3.5"/></svg>`;
  const picBtn = () => `<button type="button" class="set-pic-btn" title="${status && status.avatar ? "Change picture" : "Add a picture"}" aria-label="${status && status.avatar ? "Change picture" : "Add a picture"}">${avatar("lg")}<span class="set-pic-cam">${CAM_ICON}</span></button><input type="file" accept="image/*" class="set-pic-file" hidden>`;
  async function setPic(body) {
    const r = await post("/avatar", body).catch((ex) => ({ ok: false, error: ex.message }));
    if (!r || !r.ok) { toast((r && r.error) || "Couldn't save the picture", "bad"); return false; }
    status.avatar = r.avatar;
    const b = settingsEl && settingsEl.querySelector(".set-pic-btn");
    if (b) b.outerHTML = picBtn().replace(/<input[^>]*>$/, "");   // this row, even while Edit is open
    wirePic(settingsEl && settingsEl.querySelector(".set-prof-row"));
    render();                                             // every other avatar on the page
    toast(body.remove ? "Picture removed" : "Picture saved", "ok");
    return true;
  }
  function wirePic(profRow) {
    const b = profRow && profRow.querySelector(".set-pic-btn"), file = profRow && profRow.querySelector(".set-pic-file");
    if (!b || !file) return;
    b.onclick = () => file.click();
    file.onchange = async () => {
      const f0 = file.files[0]; file.value = "";
      if (!f0) return;
      try { await setPic({ data: await shrinkPic(f0) }); } catch (ex) { toast(ex.message, "bad"); }
    };
  }
  // Account → name and organization: an inline form in its row; saved on the Dorna server
  let editing = false;
  // the profile row's Edit: a form row under it — name, organization (and Remove picture)
  // Link GitHub: GitHub's own sign-in in a small window; the Dorna server keeps the (verified)
  // username and shares the account's project repositories with it. Done when status has it.
  const GH_ICON = `<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>`;
  // Settings → Account → GitHub: the account's linked GitHub accounts (each gets every one of
  // the account's project repositories, can edit or can view), and linking another one.

  // ── Claude: people chat in their own Claude (claude.ai, Desktop, Code) and it
  // works this system through Dorna's MCP server. The link is made on Claude's
  // side: paste the address in Connectors, sign in with Dorna, pick this system.
  // This row shows the address and the steps, then who is connected.
  const CLAUDE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="#d97757" aria-hidden="true"><path d="M12 2l1.6 6.2L19 4.6l-3.6 5.4 6.6.2-6.2 2.2 4.6 4.8-6-2.6.6 6.4-3-5.8-3 5.8.6-6.4-6 2.6 4.6-4.8L2 10.2l6.6-.2L5 4.6l5.4 3.6z"/></svg>`;
  const CLAUDE_CONNECTORS = "https://claude.ai/customize/connectors";
  let mcp = null, mcpBusy = false, mcpSteps = false, mcpTimer = null;
  async function loadClaude() {
    if (mcpBusy) return;
    mcpBusy = true;
    try {
      const r = await fetch("/ai/api/mcp", { headers: hdrs() });
      mcp = r.ok ? await r.json() : { error: `HTTP ${r.status}` };
    } catch (_) { mcp = { error: "Couldn't reach this system's server." }; }
    mcpBusy = false;
    window.dispatchEvent(new CustomEvent("dorna-claude", { detail: mcp }));
    if (settingsEl && tab === "account" && !editing) paintSettings();
  }
  // while the steps are open, look every few seconds: the row turns to Linked
  // as soon as Claude finishes signing in
  function pollClaude() {
    clearTimeout(mcpTimer);
    if (!settingsEl || !mcpSteps || (mcp && mcp.linked)) return;
    mcpTimer = setTimeout(async () => { await loadClaude(); pollClaude(); }, 5000);
  }
  const since = (t) => { try { return window.DornaTime ? DornaTime.ago(t) : new Date(t * 1000).toLocaleDateString(); } catch (_) { return ""; } };
  function claudeSection(reach) {
    if (!mcp) { if (reach) loadClaude(); return row(`${CLAUDE_ICON}<span>Claude</span>`, "Checking…"); }
    if (mcp.error) return row(`${CLAUDE_ICON}<span>Claude</span>`, esc(mcp.error),
      `<button type="button" class="btn set-cl-retry">Try again</button>`);
    const off = reach ? "" : " disabled";
    const addr = esc(mcp.address || "");
    const clients = mcp.clients || [];
    const rows = clients.map((c) => row(`${CLAUDE_ICON}<span>${esc(c.name || "Claude")}</span>`,
      [c.email ? "Linked by " + esc(c.email) : "", c.created ? esc(since(c.created)) : ""].filter(Boolean).join(" · ")
        + (mcp.online ? "" : " · this system isn't connected to the Dorna server right now"),
      `<span class="pill ${mcp.online ? "ok" : "warn"}">${mcp.online ? "Ready" : "Offline"}</span>`)).join("");
    const steps = mcpSteps || !clients.length ? `<div class="set-row set-cl-steps"><div class="set-row-main">
        <div class="set-row-t">${clients.length ? "Link another Claude" : "Link your Claude"}</div>
        <div class="set-row-d">You chat with Claude in your own Claude app or claude.ai, and it works this system for you. Any Claude plan works.</div>
        <ol class="set-cl-ol">
          <li>Open Claude's <b>Connectors</b> settings and click <b>+</b>, then <b>Add custom connector</b>.</li>
          <li>Name it <b>Dorna</b> and paste this address:
            <div class="set-cl-addr"><code>${addr}</code><button type="button" class="btn btn-sm set-cl-copy">Copy</button></div></li>
          <li>Click <b>Add</b>, then <b>Connect</b>. Sign in with your Dorna account, choose this system and click <b>Allow</b>.</li>
        </ol>
        <div class="set-row-d">This page shows it here once it's linked. On a Team or Enterprise plan, an owner adds the connector once for everyone.</div></div>
        <div class="set-gh-btns"><button type="button" class="btn btn-primary set-cl-open"${off}>Open Claude Connectors</button>
        ${clients.length ? `<button type="button" class="btn set-cl-hide">Done</button>` : ""}</div></div>` : "";
    const end = clients.length ? row("Disconnect Claude", "Every Claude linked to this system loses access. You can link again any time.",
      `<div class="set-gh-btns">${mcpSteps ? "" : `<button type="button" class="btn set-cl-more"${off}>Link another</button>`}
       <button type="button" class="btn btn-danger set-cl-off"${off}>Disconnect</button></div>`) : "";
    return rows + steps + end;
  }
  function wireClaude(main) {
    if (!main.querySelector(".set-cl-retry, .set-cl-open, .set-cl-off")) return;
    main.querySelector(".set-cl-retry")?.addEventListener("click", () => { mcp = null; paintSettings(); });
    main.querySelector(".set-cl-copy")?.addEventListener("click", () => {
      navigator.clipboard?.writeText(mcp.address).then(() => toast("Address copied", "ok"), () => toast("Couldn't copy. Select the address and copy it", "bad"));
    });
    main.querySelector(".set-cl-open")?.addEventListener("click", () => { mcpSteps = true; window.open(CLAUDE_CONNECTORS, "_blank", "noopener"); pollClaude(); });
    main.querySelector(".set-cl-more")?.addEventListener("click", () => { mcpSteps = true; paintSettings(); pollClaude(); });
    main.querySelector(".set-cl-hide")?.addEventListener("click", () => { mcpSteps = false; paintSettings(); });
    main.querySelector(".set-cl-off")?.addEventListener("click", async (e) => {
      if (window.confirmDialog && !await window.confirmDialog({ title: "Disconnect Claude?",
        message: "Every Claude linked to this system loses access to it.", confirm: "Disconnect", variant: "danger" })) return;
      e.target.disabled = true;
      const r = await fetch("/ai/api/mcp", { method: "POST", headers: hdrs(), body: "{}" }).then((x) => x.json()).catch(() => null);
      if (!r || r.error) { toast((r && r.error) || "Couldn't disconnect", "bad"); e.target.disabled = false; return; }
      mcp = null; mcpSteps = false;
      toast("Claude disconnected", "ok");
      paintSettings();
    });
    if (!(mcp && mcp.linked)) pollClaude();
  }

  function ghSection(reach) {
    const links = (status && status.github_links) || [];
    const off = reach ? "" : " disabled";
    const rows = links.map((g) => row(
      `${GH_ICON}<a href="https://github.com/${encodeURIComponent(g.login)}" target="_blank" rel="noopener">${esc(g.login)}</a>`,
      g.mine ? "Linked by you" : "Linked by someone on your account",
      `<div class="set-gh-btns"><select class="set-gh-perm" data-login="${esc(g.login)}" aria-label="${esc(g.login)}'s access"${off}>
          <option value="edit"${g.can_edit ? " selected" : ""}>Can edit</option>
          <option value="view"${g.can_edit ? "" : " selected"}>Can view</option></select>
        <button type="button" class="btn btn-danger set-gh-unlink" data-login="${esc(g.login)}"${off}>Remove</button></div>`)).join("");
    const wait = ghFlow ? `<div class="set-row set-gh-wait"><div class="set-row-main"><div class="set-row-t">Enter this code on GitHub</div>
        <div class="set-gh-code">${esc(ghFlow.code)}</div>
        <div class="set-row-d">GitHub's page opened in a new window. Sign in there as the account to link, type the code and click <b>Authorize</b>.</div></div>
        <div class="set-gh-btns"><button type="button" class="btn set-gh-copy">Copy code</button>
        <button type="button" class="btn set-gh-open">Open GitHub</button>
        <button type="button" class="btn set-gh-cancel">Cancel</button></div></div>` : "";
    const add = ghFlow ? "" : row(links.length ? "Link another GitHub account" : "Not linked",
      links.length ? "Each linked account gets all your projects on github.com."
        : "Link GitHub accounts to open and edit your projects on github.com.",
      `<button type="button" class="btn set-gh-link"${reach ? "" : " disabled title=\"Needs the Dorna server\""}>${GH_ICON}<span>${ghBusy ? "Opening GitHub…" : links.length ? "Link another" : "Link GitHub"}</span></button>`);
    // the last link attempt's failure stays here, not only in a passing toast: the
    // person is usually still in GitHub's window when it comes back
    const err = ghErr && !ghFlow ? `<div class="set-row set-gh-err" role="alert"><div class="set-row-main">
        <div class="set-row-t">Not linked</div><div class="set-row-d">${esc(ghErr)}</div></div></div>` : "";
    return rows + wait + err + add;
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
      if (!done) ghErr = p.error ? (/linked to another Dorna account/.test(p.error)
          ? p.error + " Sign in to that Dorna account and remove it under Settings → Account → GitHub, then link it here."
          : p.error) : p.status === "denied" ? "GitHub linking was cancelled." : "The code expired. Try again.";
      if (done && status && p.github_links) { status.github_links = p.github_links; status.github = p.github || status.github; }
      toast(done ? `${p.login} linked. Accept GitHub's invitations to see your projects there`
        : p.error || (p.status === "denied" ? "GitHub linking was cancelled" : "The code expired. Try again"), done ? "ok" : "bad");
      paintSettings();
    };
    ghFlow.timer = setTimeout(poll, every);
  }

  function editProfile(profRow) {
    if (!profRow || editing) return;
    editing = true;
    profRow.querySelector(".set-prof-edit").hidden = true;
    const rowEl = document.createElement("div");
    rowEl.className = "set-row set-prof editing";
    profRow.after(rowEl);
    rowEl.innerHTML = `<form class="set-prof-form">
        <label>Your name<input name="name" autocomplete="name" maxlength="100" value="${esc(status.name || "")}" required></label>
        <label>Organization<input name="org" autocomplete="organization" maxlength="100" value="${esc(status.org || "")}" required></label>
        <div class="set-prof-foot">${status.avatar ? `<button type="button" class="btn btn-danger set-pic-x">Remove picture</button>` : ""}
          <span class="set-row-d set-prof-msg" role="alert"></span><span class="spacer"></span>
          <button type="button" class="btn set-prof-cancel">Cancel</button><button type="submit" class="btn btn-primary">Save</button></div></form>`;
    const f = rowEl.querySelector("form"), msg = rowEl.querySelector(".set-prof-msg");
    (f.name.value ? f.org : f.name).focus();
    const x = rowEl.querySelector(".set-pic-x");
    if (x) x.onclick = async () => { if (await setPic({ remove: true })) x.remove(); };
    const done = () => { editing = false; paintSettings(); };
    rowEl.querySelector(".set-prof-cancel").onclick = done;
    f.onsubmit = async (e) => {
      e.preventDefault();
      if (!f.name.value.trim()) { msg.textContent = "Enter your name."; f.name.focus(); return; }
      if (!f.org.value.trim()) { msg.textContent = "Enter your organization."; f.org.focus(); return; }
      const go = f.querySelector('[type="submit"]');
      go.disabled = true; msg.textContent = "Saving…";
      const r = await post("/profile", { name: f.name.value, org: f.org.value }).catch((ex) => ({ ok: false, error: ex.message }));
      if (!r || !r.ok) { msg.textContent = (r && r.error) || "Couldn't save it"; go.disabled = false; return; }
      status.name = r.name; status.org = r.org;
      toast("Saved", "ok");
      editing = false;
      render();
    };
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
          <p class="acct-foot">Scan the code with your phone's camera, log in, and check that this code matches.</p>
        </div>
      </div>`;
  }

  // ── Log in / Create account, right here ─────────────────────────
  // Email and password, a code by email for a new account or a forgotten password; the
  // robot's account server talks to the login service. No web page, no address.
  const GOOGLE_G = `<svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true"><path fill="#FFC107" d="M43.6 20.1H42V20H24v8h11.3C33.7 32.7 29.2 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.6-.4-3.9z"/><path fill="#FF3D00" d="M6.3 14.7l6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/><path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-7.9l-6.5 5C9.5 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.1H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.6-.4-3.9z"/></svg>`;
  const MS_LOGO = `<svg width="18" height="18" viewBox="0 0 21 21" aria-hidden="true"><path fill="#f25022" d="M1 1h9v9H1z"/><path fill="#7fba00" d="M11 1h9v9h-9z"/><path fill="#00a4ef" d="M1 11h9v9H1z"/><path fill="#ffb900" d="M11 11h9v9h-9z"/></svg>`;
  const PW_HINT = "At least 8 characters, with upper- and lower-case letters, a number and a symbol.";
  let lastEmail = "";                              // kept while the page is open (phone and back)
  function openLogin(view) {
    closeLogin();
    const st = { email: lastEmail, password: "", name: "", org: "", session: "", to: "" };
    const ov = document.createElement("div");
    ov.id = "acctModal"; ov.className = "acct-overlay";
    ov.innerHTML = `<div class="acct-modal acct-signin" role="dialog" aria-modal="true" aria-labelledby="acctTitle">
      <div class="acct-modal-head"><h2 id="acctTitle"></h2>
        <button type="button" class="set-x acct-x" aria-label="Close" title="Close (Esc)">${CLOSE_ICON}</button></div>
      <div class="acct-modal-body"></div></div>`;
    document.body.appendChild(ov);
    ov.addEventListener("click", (e) => { if (e.target === ov) closeLogin(); });
    ov.querySelector(".acct-x").onclick = closeLogin;
    const titleEl = ov.querySelector("#acctTitle"), body = ov.querySelector(".acct-modal-body");
    const field = (name, label, type, ac, extra = "") => `<label class="acct-field"><span>${label}</span>
      <input name="${name}" type="${type}" autocomplete="${ac}" ${extra} value="${esc(st[name] || "")}"></label>`;
    const pwField = (label, ac) => `<label class="acct-field"><span>${label}</span><span class="acct-pw">
      <input name="password" type="password" autocomplete="${ac}" maxlength="256">
      <button type="button" class="btn btn-sm acct-eye" aria-label="Show password" aria-pressed="false">Show</button></span></label>`;
    const VIEWS = {
      login: () => ["Log in", `
        <button type="button" class="acct-google" data-act="google">${GOOGLE_G}<span>Continue with Google</span></button>
        <button type="button" class="acct-google" data-act="microsoft">${MS_LOGO}<span>Continue with Microsoft</span></button>
        <div class="acct-or"><span>or</span></div>
        ${field("email", "Email", "email", "username", 'inputmode="email" autocapitalize="off" spellcheck="false" maxlength="254"')}
        ${pwField("Password", "current-password")}
        <div class="acct-row"><button type="button" class="btn acct-textbtn" data-go="forgot">Forgot password?</button></div>
        <button type="submit" class="btn btn-primary acct-go">Log in</button>
        <p class="acct-alt">New to Dorna? <button type="button" class="btn acct-textbtn" data-go="signup">Create an account</button></p>
        <button type="button" class="btn acct-textbtn acct-phone-btn" data-go="phone">Log in with your phone instead</button>`],
      signup: () => ["Create your Dorna account", `
        <button type="button" class="acct-google" data-act="google">${GOOGLE_G}<span>Continue with Google</span></button>
        <button type="button" class="acct-google" data-act="microsoft">${MS_LOGO}<span>Continue with Microsoft</span></button>
        <div class="acct-or"><span>or</span></div>
        ${field("name", "Your name", "text", "name", 'maxlength="100"')}
        ${field("org", "Organization", "text", "organization", 'maxlength="100"')}
        ${field("email", "Email", "email", "username", 'inputmode="email" autocapitalize="off" spellcheck="false" maxlength="254"')}
        ${pwField("Password", "new-password")}
        <p class="acct-foot">${PW_HINT}</p>
        <button type="submit" class="btn btn-primary acct-go">Create account</button>
        <p class="acct-alt">Already have an account? <button type="button" class="btn acct-textbtn" data-go="login">Log in</button></p>`],
      confirm: () => ["Check your email", `
        <p class="acct-lead">We sent a code to <b>${esc(st.to || st.email)}</b>. Enter it to finish.</p>
        ${field("code", "Code", "text", "one-time-code", 'inputmode="numeric" maxlength="12" class="acct-codein"')}
        <button type="submit" class="btn btn-primary acct-go">Continue</button>
        <p class="acct-alt">No email? Check spam, or <button type="button" class="btn acct-textbtn" data-act="resend">send a new code</button></p>`],
      forgot: () => ["Reset your password", `
        <p class="acct-lead">We'll email you a code to choose a new password.</p>
        ${field("email", "Email", "email", "username", 'inputmode="email" autocapitalize="off" spellcheck="false" maxlength="254"')}
        <button type="submit" class="btn btn-primary acct-go">Send code</button>
        <p class="acct-alt"><button type="button" class="btn acct-textbtn" data-go="login">Back to log in</button></p>`],
      reset: () => ["Choose a new password", `
        <p class="acct-lead">We sent a code to <b>${esc(st.to || st.email)}</b>.</p>
        ${field("code", "Code", "text", "one-time-code", 'inputmode="numeric" maxlength="12" class="acct-codein"')}
        ${pwField("New password", "new-password")}
        <p class="acct-foot">${PW_HINT}</p>
        <button type="submit" class="btn btn-primary acct-go">Set password and log in</button>`],
      new_password: () => ["Choose a new password", `
        <p class="acct-lead">Your account needs a new password before you continue.</p>
        ${pwField("New password", "new-password")}
        <p class="acct-foot">${PW_HINT}</p>
        <button type="submit" class="btn btn-primary acct-go">Set password and log in</button>`],
    };
    let cur = "login";
    const call = (action, extra) => post("/signin", { action, email: st.email, ...extra })
      .catch(() => ({ ok: false, error: "Couldn't reach this system's server." }));
    async function signedIn(r) {
      if (st.name && st.org) await post("/profile", { name: st.name, org: st.org }).catch(() => {});
      await refresh(true);
      // a profile with gaps (Google gives no organization) is filled in Settings →
      // Account → Edit, the one place for it; the login ends here
      closeLogin();
      toast(`Logged in${r.email ? " as " + r.email : ""}`, "ok");
    }
    // Google / Microsoft: its own small window (their page); this one waits for it
    async function google(prov = "google") {
      const who = prov === "microsoft" ? "Microsoft" : "Google";
      clearTimeout(pollTimer); pollTimer = null;
      closePopup();
      popup = openPopup(null, `Opening ${who}…`);   // now, while the click still counts
      titleEl.textContent = `Continue with ${who}`;
      body.innerHTML = `<div class="acct-popup">
          <div class="acct-state acct-state-big"><span class="acct-spin"></span><span class="acct-g-msg">Finish in the ${who} window.</span></div>
          <button type="button" class="btn acct-textbtn acct-g-again" hidden>Open the ${who} window again</button></div>
        <p class="acct-alt"><button type="button" class="btn acct-textbtn acct-g-back">Use email and password instead</button></p>`;
      const msgEl = body.querySelector(".acct-g-msg"), again = body.querySelector(".acct-g-again");
      body.querySelector(".acct-g-back").onclick = () => { clearTimeout(pollTimer); pollTimer = null; closePopup(); show("login"); };
      let j;
      try {
        j = await post("/login/start", { google: true, provider: prov });
        if (!j || !j.auth_url) throw new Error((j && j.error) || `Couldn't start ${who} sign-in.`);
      } catch (e) {
        closePopup();
        return show(cur === "signup" ? "signup" : "login", /isn't set up/.test(e.message) ? `${who} sign-in isn't available yet. Use email and password.` : e.message);
      }
      if (!document.body.contains(ov)) { closePopup(); return; }
      const reopen = () => { const w = openPopup(j.auth_url, `Opening ${who}…`); if (w) popup = w; return !!w; };
      if (popup && !popup.closed) { try { popup.location.href = j.auth_url; } catch (_) { closePopup(); } }
      const spin = body.querySelector(".acct-spin");
      const stuck = (t) => { msgEl.textContent = t; again.hidden = false; spin.hidden = true; };
      if (!popup || popup.closed) stuck(`Your browser blocked the ${who} window.`);
      again.onclick = () => { if (reopen()) { msgEl.textContent = `Finish in the ${who} window.`; again.hidden = true; spin.hidden = false; } };
      const watch = setInterval(() => {
        if (!document.body.contains(ov)) return clearInterval(watch);
        if (popup && popup.closed && again.hidden) stuck(`The ${who} window was closed.`);
      }, 700);
      const every = Math.max(1, Number(j.interval) || 2) * 1000;
      const poll = async () => {
        if (!document.body.contains(ov)) return;
        let p;
        try { p = await post("/login/poll"); } catch (_) { p = { status: "pending" }; }
        if (p.status === "ok") { clearInterval(watch); closePopup(); return signedIn(p); }
        if (p.status === "expired" || p.status === "denied" || p.status === "none") {
          clearInterval(watch); closePopup();
          return show("login", "That sign-in expired. Try again.");
        }
        pollTimer = setTimeout(poll, every);
      };
      pollTimer = setTimeout(poll, every);
    }
    async function login() {
      const r = await call("login", { password: st.password });
      if (r.signed_in) return signedIn(r);
      if (r.ok && r.step === "confirm") { st.to = r.to || st.email; return show("confirm"); }
      if (r.ok && r.step === "new_password") { st.session = r.session || ""; return show("new_password"); }
      if (!r.ok && /isn't set up/.test(r.error || "")) return openPhoneLogin({ popup: true });
      return r;
    }
    const SUBMIT = {
      login: () => login(),
      signup: async () => {
        if (!st.name) return { ok: false, error: "Enter your name.", field: "name" };
        if (!st.org) return { ok: false, error: "Enter your organization.", field: "org" };
        const r = await call("signup", { password: st.password });
        if (r.ok && r.step === "confirm") { st.to = r.to || st.email; return show("confirm"); }
        if (!r.ok && /isn't set up/.test(r.error || "")) return openPhoneLogin({ popup: true });
        return r;
      },
      confirm: async (f) => {
        const r = await call("confirm", { code: f.code.value });
        if (!r.ok) return r;
        if (st.password) return login();
        toast("Email confirmed. Log in", "ok");
        return show("login");
      },
      forgot: async () => {
        const r = await call("forgot");
        if (r.ok) { st.to = r.to || st.email; return show("reset"); }
        return r;
      },
      reset: async (f) => {
        const r = await call("reset", { code: f.code.value, password: st.password });
        return r.ok ? login() : r;
      },
      new_password: async () => {
        const r = await call("new_password", { password: st.password, session: st.session });
        if (r.signed_in) return signedIn(r);
        return r;
      },
    };
    function show(v, msg) {
      if (v === "phone") return openPhoneLogin();
      cur = VIEWS[v] ? v : "login";
      const [t, html] = VIEWS[cur]();
      titleEl.textContent = t;
      body.innerHTML = `<form class="acct-form" novalidate>${html.replace('<button type="submit"', '<p class="acct-err acct-msg" role="alert"></p><button type="submit"')}</form>
        <p class="acct-foot acct-offline">Without logging in, this system still runs its projects.</p>`;
      const f = body.querySelector("form"), msgEl = body.querySelector(".acct-msg");
      if (msg) msgEl.textContent = msg;
      body.querySelectorAll("[data-go]").forEach((b) => { b.onclick = () => { keep(f); show(b.dataset.go); }; });
      body.querySelectorAll(".acct-eye").forEach((b) => {
        b.onclick = () => {
          const i = b.previousElementSibling, on = i.type === "password";
          i.type = on ? "text" : "password"; b.textContent = on ? "Hide" : "Show";
          b.setAttribute("aria-pressed", String(on)); b.setAttribute("aria-label", on ? "Hide password" : "Show password");
        };
      });
      const gb = body.querySelector('[data-act="google"]');
      if (gb) gb.onclick = () => { keep(f); google("google"); };
      const mb = body.querySelector('[data-act="microsoft"]');
      if (mb) mb.onclick = () => { keep(f); google("microsoft"); };
      const rs = body.querySelector('[data-act="resend"]');
      if (rs) rs.onclick = async () => {
        rs.disabled = true;
        const r = await call("resend");
        msgEl.textContent = r.ok ? "" : r.error || "";
        if (r.ok) toast("New code sent", "ok");
        setTimeout(() => { rs.disabled = false; }, 15000);
      };
      const first = [...f.querySelectorAll("input")].find((i) => !i.value) || f.querySelector("input");
      if (first) setTimeout(() => first.focus(), 30);
      f.onsubmit = async (e) => {
        e.preventDefault();
        keep(f);
        const need = [...f.querySelectorAll("input")].find((i) => !i.value.trim());
        if (need) { msgEl.textContent = `Enter your ${need.closest("label").firstElementChild.textContent.toLowerCase().replace(/^your /, "")}.`; need.focus(); return; }
        const go = f.querySelector(".acct-go"), label = go.textContent;
        go.disabled = true; go.innerHTML = `<span class="acct-spin"></span>`; go.setAttribute("aria-label", label);
        msgEl.textContent = "";
        let r;
        try { r = await SUBMIT[cur](f); } catch (ex) { r = { ok: false, error: ex.message }; }
        if (!document.body.contains(ov) || !body.contains(go)) return;      // moved on
        go.disabled = false; go.textContent = label;
        if (r && r.ok === false) {
          msgEl.textContent = r.error || "Something went wrong. Try again.";
          const bad = r.field && f.elements[r.field];
          (bad || (/password/i.test(r.error || "") ? f.elements.password : null) || first)?.focus();
        }
      };
    }
    function keep(f) {
      for (const k of ["email", "name", "org"]) if (f.elements[k]) st[k] = f.elements[k].value.trim();
      if (st.email) lastEmail = st.email = st.email.toLowerCase();
      if (f.elements.password) st.password = f.elements.password.value;
    }
    show(typeof view === "string" ? view : "login");
  }

  // The phone way (and, while the Dorna server can't sign in here yet, the window way):
  // a code the person approves on another device.
  async function openPhoneLogin(opts) {
    const withPopup = !!(opts && opts.popup);
    closeLogin();
    popup = withPopup ? openPopup(null) : null;    // now, while the click still counts
    const ov = document.createElement("div");
    ov.id = "acctModal"; ov.className = "acct-overlay";
    ov.innerHTML = `<div class="acct-modal" role="dialog" aria-modal="true" aria-labelledby="acctTitle">
      <div class="acct-modal-head"><h2 id="acctTitle">${withPopup ? "Log in or sign up" : "Log in with your phone"}</h2>
        <button type="button" class="set-x acct-x" aria-label="Close" title="Close (Esc)">${CLOSE_ICON}</button></div>
      <div class="acct-modal-body"><div class="acct-state"><span class="acct-spin"></span>${withPopup ? "Opening Dorna sign-in…" : "Getting a code…"}</div></div></div>`;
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
      body.querySelector(".acct-retry").onclick = () => openPhoneLogin(opts);
      return;
    }
    if (!document.body.contains(ov)) { closePopup(); return; }
    // theme: the sign-in page draws in this page's light/dark (Dorna server, SIGNIN_STYLE spec)
    const signInUrl = j.verify_url + (j.verify_url.includes("?") ? "&" : "?") + "from=robot&theme=" + theme();
    if (popup && !popup.closed) {
      try { popup.location.href = signInUrl; } catch (_) { closePopup(); }
    }
    const popped = !!(popup && !popup.closed);
    body.innerHTML = popped ? `
      <div class="acct-popup">
        <div class="acct-state acct-state-big"><span class="acct-spin"></span><span class="acct-popup-msg">Finish in the window that opened: log in, or choose <b>Sign up</b> if you're new.</span></div>
        <button type="button" class="btn acct-textbtn acct-reopen">Reopen sign-in window</button>
      </div>
      <details class="acct-phone">
        <summary class="btn">Use your phone instead</summary>
        ${phoneHtml(j)}
      </details>
      <p class="acct-foot">New to Dorna? Choose <b>Sign up</b> on the sign-in page. A new account's assistant starts once Dorna adds AI credits to it. Without logging in, this system still runs its projects.</p>`
    : `
      ${phoneHtml(j)}
      <div class="acct-state"><span class="acct-spin"></span>Waiting for you to approve on your phone…</div>
      ${withPopup ? "" : `<button type="button" class="btn acct-textbtn acct-back">Use email and password instead</button>`}`;
    let qrDone = false;
    const drawQr = () => {
      if (qrDone) return; qrDone = true;
      loadQr().then(() => { const q = body.querySelector(".acct-qr"); if (q) q.innerHTML = qrSvg(j.verify_url); })
        .catch(() => { const q = body.querySelector(".acct-qr"); if (q) q.remove(); });
    };
    const phone = body.querySelector(".acct-phone");
    if (phone) phone.addEventListener("toggle", () => { if (phone.open) drawQr(); }); else drawQr();
    const back = body.querySelector(".acct-back");
    if (back) back.onclick = () => openLogin();
    const msgEl = body.querySelector(".acct-popup-msg");
    const reopen = body.querySelector(".acct-reopen");
    if (reopen) reopen.onclick = () => {
      const w = openPopup(signInUrl);
      if (w) { popup = w; if (msgEl) msgEl.innerHTML = "Finish in the window that opened: log in, or choose <b>Sign up</b> if you're new."; }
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
        stateEl.querySelector(".acct-retry").onclick = () => openPhoneLogin(opts);
        return;
      }
      pollTimer = setTimeout(poll, interval);
    };
    pollTimer = setTimeout(poll, interval);
  }
  // Escape closes the top window only: the login (it sits over Settings), then
  // Settings — and nothing else (the chat panel stays open)
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !(settingsEl || document.getElementById("acctModal"))) return;
    e.stopImmediatePropagation();
    if (document.getElementById("acctModal")) closeLogin(); else closeSettings();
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

  window.dornaAccount = { claude: () => mcp, loadClaude,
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
