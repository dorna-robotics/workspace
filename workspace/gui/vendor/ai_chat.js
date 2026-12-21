// The Dorna Robotics assistant is the person's own Claude. They chat in the
// Claude app or claude.ai, and Claude works this system through Dorna's MCP
// server (gui/ai/mcp.py here, builder/mcp_relay.py on the account server).
// The link is made under Settings → Account → Claude.
//
// There is no assistant button in the top bar: people open Claude themselves.
// window.aiChat.open() starts a new Claude chat that says which page and
// project the person is on (Settings → Account first if Claude isn't linked).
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

  function setEnabled(st) {
    const on = !!(st && st.logged_in);
    if (on && !enabled && window.dornaAccount && window.dornaAccount.claude() == null) window.dornaAccount.loadClaude();
    enabled = on;
    document.documentElement.classList.toggle("ai-ready", on);
  }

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
    const hook = () => {
      if (window.dornaAccount) { window.dornaAccount.onChange(setEnabled); return; }
      setTimeout(hook, 100);
    };
    hook();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount); else mount();

  window.aiChat = { open: press, close: () => {}, ask, send: (t) => linked() ? openClaude(where() + "\n\n" + (t || "")) : linkFirst() };
})();
