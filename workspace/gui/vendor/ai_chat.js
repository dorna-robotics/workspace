// The Dorna Robotics assistant is the person's own Claude. They chat in the
// Claude app or claude.ai, and Claude works this system through Dorna's MCP
// server (gui/ai/mcp.py here, builder/mcp_relay.py on the account server).
// The link is made under Settings → Account → Claude.
//
// This file puts the assistant's button in every top bar while this system
// is logged in. Pressed before Claude is linked, it opens Settings → Account
// with the steps; once linked, it opens a new Claude chat that says which page
// and project the person is on.
// Any page brings a message to the assistant with
//   window.dispatchEvent(new CustomEvent("ask-ai", {detail: {level, label, title, text}}))
// (vendor/messages.js's "Ask Dorna AI" on an error / warning card): Claude
// opens with the message written in. <html> has the class "ai-ready" while
// the button is on the page. A page can add to what Claude is told with
//   window.__aiContext = {page, project, tab, ...}   (or a function returning it)
(() => {
  if (window.__aiChatLoaded) return;
  // a page embedded in another (the Scene builder inside Developer mode):
  // the outer page has the button
  try { if (window.self !== window.top) return; } catch (_) { return; }
  window.__aiChatLoaded = true;
  const CLAUDE_NEW = "https://claude.ai/new";

  if (!document.querySelector('link[href="/vendor/ai_chat.css"]')) {
    const l = document.createElement("link");
    l.rel = "stylesheet"; l.href = "/vendor/ai_chat.css";
    document.head.appendChild(l);
  }
  const TILE_ICON = `<span class="ai-tile" aria-hidden="true"><svg viewBox="0 0 24 24" width="24" height="24"><path fill="#fff" d="M5 5h14a2 2 0 012 2v8a2 2 0 01-2 2h-7l-4 3.5V17H5a2 2 0 01-2-2V7a2 2 0 012-2z"/><circle cx="8.5" cy="11" r="1.3" fill="#5856d6"/><circle cx="12" cy="11" r="1.3" fill="#007aff"/><circle cx="15.5" cy="11" r="1.3" fill="#34c759"/></svg></span>`;
  const toast = (msg, kind) => { try { window.showToast ? window.showToast(msg, kind || "") : console.log(msg); } catch (_) {} };

  let enabled = false;
  const linked = () => { const m = window.dornaAccount && window.dornaAccount.claude(); return !!(m && m.linked); };

  function pageContext() {
    let c = window.__aiContext;
    if (typeof c === "function") { try { c = c(); } catch (_) { c = null; } }
    const q = new URLSearchParams(location.search);
    const base = { page: location.pathname.replace(/\/index\.html$/, "/") };
    const proj = q.get("project") || q.get("name");
    if (proj) base.project = proj;
    return Object.assign(base, c && typeof c === "object" ? c : {});
  }
  // what the new Claude chat starts with: where the person is, so Claude
  // passes the right project to the Dorna tools
  function where() {
    const c = pageContext();
    const bits = [`I'm on the ${c.page} page of my Dorna system`];
    if (c.project) bits.push(`project ${c.project}`);
    if (c.tab) bits.push(`${c.tab} tab`);
    return bits.join(", ") + ". Use the Dorna tools.";
  }
  function openClaude(text) {
    const url = CLAUDE_NEW + "?q=" + encodeURIComponent(text);
    if (!window.open(url, "_blank", "noopener")) location.href = url;
  }
  function linkFirst() {
    toast("Link your Claude first. The steps are under Claude", "");
    window.dornaAccount && window.dornaAccount.settings("account");
  }
  function press() {
    if (!linked()) return linkFirst();
    openClaude(where() + "\n\n");
  }

  const toggles = [];
  function addToggles() {
    for (const bar of document.querySelectorAll(".topbar-actions")) {
      if (bar.querySelector(".ai-toggle")) continue;
      const b = document.createElement("button");
      b.type = "button"; b.className = "btn btn-ghost btn-sm btn-icon ai-toggle"; b.hidden = true;
      b.innerHTML = TILE_ICON;
      b.onclick = press;
      bar.append(b);
      toggles.push(b);
    }
    sync();
  }
  function sync() {
    const on = linked();
    for (const b of toggles) {
      b.hidden = !enabled;
      b.title = on ? "Ask Claude about this page (opens Claude)" : "Link your Claude to use the assistant";
      b.setAttribute("aria-label", b.title);
    }
  }
  function setEnabled(st) {
    const on = !!(st && st.logged_in);
    if (on && !enabled && window.dornaAccount && window.dornaAccount.claude() == null) window.dornaAccount.loadClaude();
    enabled = on;
    document.documentElement.classList.toggle("ai-ready", on);
    sync();
  }
  window.addEventListener("dorna-claude", sync);

  // "Ask Dorna AI" on a message card: a new Claude chat with the message in it
  const LEVEL_WORD = { bad: "Error", warn: "Warning", info: "Notice", ok: "Done" };
  function ask(m) {
    if (!enabled || !m) return;
    if (!linked()) return linkFirst();
    const word = (LEVEL_WORD[m.level] || "message").toLowerCase();
    const what = [m.label && m.label.toLowerCase() !== word ? `(${m.label})` : "",
                  [m.title, m.text].filter(Boolean).join(": ")].filter(Boolean).join(" ");
    openClaude(`${where()}\n\nHelp me with this ${word}${what ? ": " + what : ""}`);
  }
  window.addEventListener("ask-ai", (e) => ask(e.detail));

  function mount() {
    addToggles();
    const hook = () => {
      if (window.dornaAccount) { window.dornaAccount.onChange(setEnabled); return; }
      setTimeout(hook, 100);
    };
    hook();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount); else mount();

  window.aiChat = { open: press, close: () => {}, ask, send: (t) => linked() ? openClaude(where() + "\n\n" + (t || "")) : linkFirst() };
})();
