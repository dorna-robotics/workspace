// The Dorna Robotics assistant — a side panel docked at the right (the page
// narrows beside it), opened and collapsed from the top bar, on every page.
// It runs on Claude Code on this system (gui/ai/claude_cli.py), signed in
// with the customer's own Claude account or API key under Settings, AI;
// until then the panel says so and opens that tab.
// Talks to /ai/api (gui/ai/handlers.py): POST /chat streams NDJSON events
// (text / think / tool / tool_done / image / excerpt / approve / approval /
// ui / error / done). A picture a tool showed is drawn inline (click to
// enlarge); an excerpt is a log / file excerpt with its lines highlighted;
// an approve card holds a hardware action until the user presses Approve
// or Decline (POST /approve). The look and the
// message rendering are the AI builder's chat (dorna_ai_builder
// builder/web/builder/ai_chat.js); files go up through POST /upload
// (attach button, drag and drop, paste) and ride the next message.
//
// A page tells the assistant what the user is looking at by setting
//   window.__aiContext = {page, project, tab, ...}   (or a function returning it)
// and can follow what the assistant changed with
//   window.addEventListener("ai-ui", (e) => e.detail)   // {type: reload|status, what?: scene|hmi|parameters|files, project}
//   window.addEventListener("ai-turn", ...)             // a turn finished
// Any page brings a message to the assistant with
//   window.dispatchEvent(new CustomEvent("ask-ai", {detail: {level, label, title, text}}))
// (vendor/messages.js's "Ask Dorna AI" on an error / warning card); <html>
// has the class "ai-ready" while the assistant can take it.
(() => {
  if (window.__aiChatLoaded) return;
  // a page embedded in another (the Scene builder inside Developer mode):
  // the outer page has the assistant — never a second one inside the frame
  try { if (window.self !== window.top) return; } catch (_) { return; }
  window.__aiChatLoaded = true;
  const API = "/ai/api";
  // the orchestrator token (when ORCH_TOKEN is on) — the assistant's routes need it too
  const hdrs = (json) => {
    const h = json ? { "Content-Type": "application/json" } : {};
    try { const t = (localStorage.getItem("orch_token") || "").trim(); if (t) h["X-Orch-Token"] = t; } catch (_) {}
    return h;
  };
  const OPEN_KEY = "ws_ai_open", SID_KEY = "ws_ai_session", W_KEY = "ws_ai_width";

  function css(href) {
    if (document.querySelector(`link[href="${href}"]`)) return;
    const l = document.createElement("link");
    l.rel = "stylesheet"; l.href = href;
    document.head.appendChild(l);
  }
  css("/vendor/ai_chat.css");
  // the account area comes with it (one owner: account.js)
  if (!window.dornaAccount && !document.querySelector('script[src="/vendor/account.js"]')) {
    const s = document.createElement("script"); s.src = "/vendor/account.js"; document.head.appendChild(s);
  }

  const ls = { get(k) { try { return localStorage.getItem(k); } catch (_) { return null; } },
               set(k, v) { try { localStorage.setItem(k, v); } catch (_) {} },
               del(k) { try { localStorage.removeItem(k); } catch (_) {} } };
  let sid = ls.get(SID_KEY);
  let busy = false, loaded = false, enabled = false;
  let atts = [], attKey = 0;      // the files for the next message: {key, file, state: up|ok|bad, pct, rec, error, preview, xhr}

  const MAX_UPLOAD = 100 * 1024 * 1024;          // gui/ai/uploads.py MAX_BYTES
  const CLIP_ICON = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21.4 11.1l-8.5 8.5a5.5 5.5 0 01-7.8-7.8l8.5-8.5a3.7 3.7 0 015.2 5.2l-8.5 8.5a1.8 1.8 0 01-2.6-2.6l7.8-7.8"/></svg>`;
  const FILE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`;
  const CUBE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 16V8a2 2 0 00-1-1.7l-7-4a2 2 0 00-2 0l-7 4A2 2 0 003 8v8a2 2 0 001 1.7l7 4a2 2 0 002 0l7-4a2 2 0 001-1.7z"/><polyline points="3.3 7 12 12 20.7 7"/><line x1="12" y1="22" x2="12" y2="12"/></svg>`;
  const EYE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>`;
  const KIND_ICON = { cad: CUBE_ICON, vision_model: EYE_ICON };
  const KIND_WORD = { image: "Image", pdf: "PDF", cad: "3D model", vision_model: "Vision model", archive: "Archive", text: "Text", other: "File" };
  const SUGGESTIONS = [
    "Why did the last run stop?",
    "Which devices are in simulation in this project?",
    "Add a field for the batch size to the Parameters page.",
  ];


  const HISTORY_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 103-6.7L3 8"/><polyline points="3 3 3 8 8 8"/><polyline points="12 7 12 12 15 14"/></svg>`;

  const NEW_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4z"/></svg>`;
  // the top-bar button's icon: a chat bubble on a colour tile
  const TILE_ICON = `<span class="ai-tile" aria-hidden="true"><svg viewBox="0 0 24 24" width="24" height="24"><path fill="#fff" d="M5 5h14a2 2 0 012 2v8a2 2 0 01-2 2h-7l-4 3.5V17H5a2 2 0 01-2-2V7a2 2 0 012-2z"/><circle cx="8.5" cy="11" r="1.3" fill="#5856d6"/><circle cx="12" cy="11" r="1.3" fill="#007aff"/><circle cx="15.5" cy="11" r="1.3" fill="#34c759"/></svg></span>`;
  const MIC_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0014 0"/><line x1="12" y1="17" x2="12" y2="22"/></svg>`;
  const SPEAKER_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 5L6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 010 7M19 5a10 10 0 010 14"/></svg>`;
  const PEN_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4z"/></svg>`;
  const TRASH_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 01-2 2H8a2 2 0 01-2-2L5 6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/></svg>`;
  const CHEVRON_ICON = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>`;
  const COPY_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/></svg>`;
  const CHECK_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;
  const CLOSE_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg>`;

  // ── DOM ──────────────────────────────────────────────────────────
  // the open / collapse button: one in each top bar's actions (the page
  // header's, and the pendant's while it shows)
  const toggles = [];
  function addToggles() {
    for (const bar of document.querySelectorAll(".topbar-actions")) {
      if (bar.querySelector(".ai-toggle")) continue;
      const b = document.createElement("button");
      b.type = "button"; b.className = "btn btn-ghost btn-sm btn-icon ai-toggle"; b.hidden = true;
      b.innerHTML = TILE_ICON;
      b.title = "Dorna Robotics AI"; b.setAttribute("aria-label", "Dorna Robotics AI");
      b.onclick = () => setOpen(root.hidden);
      bar.append(b);
      toggles.push(b);
    }
    syncToggles();
  }
  function syncToggles() {
    const open = enabled && !root.hidden;
    // one tile on screen: the top bar's opens the panel and steps aside while
    // it is open — the same tile at the panel's top left closes it
    for (const b of toggles) {
      b.hidden = !enabled || open;
      b.setAttribute("aria-pressed", String(open));
      b.title = open ? "Collapse Dorna Robotics AI (Esc)" : "Open Dorna Robotics AI";
    }
  }

  const root = document.createElement("aside");
  root.className = "ai-panel"; root.hidden = true;
  root.setAttribute("aria-label", "Dorna Robotics AI");
  root.innerHTML = `
    <div class="ai-head">
      <button class="ai-tab" type="button" title="Collapse (Esc)" aria-label="Collapse Dorna Robotics AI">${TILE_ICON}</button>
      <button class="ai-title" type="button" title="Recent chats" aria-label="Recent chats"><span class="ai-title-t">New chat</span>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg></button>
      <button class="ai-iconbtn ai-hist-btn" type="button" title="Recent chats" aria-label="Recent chats" aria-expanded="false">${HISTORY_ICON}</button>
      <button class="ai-iconbtn ai-new" type="button" title="New chat" aria-label="New chat">${NEW_ICON}</button>

    </div>
    <div class="ai-hist" role="menu" aria-label="Recent chats" hidden></div>
    <div class="ai-log" aria-live="polite"></div>
    <button class="ai-latest" type="button" title="Jump to the latest message" aria-label="Jump to the latest message" hidden>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 5v14M5 12l7 7 7-7"/></svg><span class="ai-latest-dot" aria-hidden="true"></span></button>
    <div class="ai-compose">
      <div class="ai-out" role="status" hidden><b class="ai-out-t">Sign in to Claude</b><span class="ai-out-d">The assistant runs on your own Claude account or API key. Your projects keep running as usual.</span><button type="button" class="btn btn-primary btn-sm ai-out-go">Open Settings, AI</button></div>
      <div class="ai-atts" hidden></div>
      <div class="ai-queue" hidden></div>
      <div class="ai-compose-row">
        <button class="ai-iconbtn ai-attach" type="button" title="Attach files — images, PDFs, 3D models, vision models (up to 100 MB each)" aria-label="Attach files">${CLIP_ICON}</button>
        <textarea rows="1" placeholder="Ask Dorna Robotics…" aria-label="Message Dorna Robotics AI"></textarea>
        <button class="ai-iconbtn ai-mic" type="button" aria-label="Talk" aria-pressed="false">${MIC_ICON}</button>
        <button class="btn btn-primary btn-sm ai-send" type="button" title="Send (Enter)" aria-label="Send">Send</button>
      </div>
      <div class="ai-bar"><button class="ai-iconbtn ai-speak" type="button" aria-pressed="false">${SPEAKER_ICON}<span>Read aloud</span></button>
        <select class="ai-sel ai-model" title="Model" aria-label="Model"></select>
        <select class="ai-sel ai-effort" title="Effort: how hard it thinks before answering" aria-label="Effort"></select>
        <button class="ai-iconbtn ai-ultra" type="button" aria-pressed="false" title="Ultracode: runs many agents at once for big jobs. Slower and uses more of your Claude plan.">Ultracode</button>
        <span class="spacer"></span><span class="ai-hint">Enter to send</span>
        <button class="btn btn-sm ai-stop" type="button" hidden>Stop</button></div>
      <input class="ai-file" type="file" multiple hidden/>
    </div>
    <div class="ai-drop" hidden><div>Drop files to attach</div></div>`;
  const $ = (s) => root.querySelector(s);
  const log = $(".ai-log"), input = $("textarea"), sendBtn = $(".ai-send"), stopBtn = $(".ai-stop");
  const attsEl = $(".ai-atts"), fileIn = $(".ai-file"), dropEl = $(".ai-drop");
  const queueEl = $(".ai-queue"), hintEl = $(".ai-hint");
  const modelSel = $(".ai-model"), effortSel = $(".ai-effort"), ultraBtn = $(".ai-ultra");
  // ── model, effort, ultracode: kept on this browser ───────────────
  const OPT_KEY = "dorna_ai_options";
  let opts = {}; try { opts = JSON.parse(ls.get(OPT_KEY) || "{}") || {}; } catch (_) {}
  const EFFORT_LABEL = { low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max" };
  function fillOptions(st) {
    const models = (st && st.models) || [{ id: "claude-opus-5-6", label: "Opus 5.6" }, { id: "claude-opus-5-5", label: "Opus 5.5" }];
    const efforts = (st && st.efforts) || ["low", "medium", "high", "xhigh", "max"];
    const dm = (st && st.default_model) || models[0].id, de = (st && st.default_effort) || "medium";
    const m = models.some((x) => x.id === opts.model) ? opts.model : dm;
    const e = efforts.includes(opts.effort) ? opts.effort : de;
    modelSel.innerHTML = models.map((x) => `<option value="${x.id}">${x.label}</option>`).join("");
    effortSel.innerHTML = efforts.map((x) => `<option value="${x}">${EFFORT_LABEL[x] || x}</option>`).join("");
    modelSel.value = m; effortSel.value = e;
    ultraBtn.setAttribute("aria-pressed", opts.ultracode ? "true" : "false");
  }
  function saveOptions() {
    opts = { model: modelSel.value, effort: effortSel.value, ultracode: ultraBtn.getAttribute("aria-pressed") === "true" };
    ls.set(OPT_KEY, JSON.stringify(opts));
  }
  modelSel.onchange = effortSel.onchange = saveOptions;
  ultraBtn.onclick = () => { ultraBtn.setAttribute("aria-pressed", ultraBtn.getAttribute("aria-pressed") === "true" ? "false" : "true"); saveOptions(); };
  fillOptions(null);
  // ── messages typed while it works: sent as soon as the step ends ─
  let queue = [];
  function renderQueue() {
    queueEl.hidden = !queue.length;
    queueEl.innerHTML = "";
    queue.forEach((t, i) => {
      const row = document.createElement("div"); row.className = "ai-queued";
      const b = document.createElement("span"); b.className = "ai-queued-t"; b.textContent = t;
      const x = document.createElement("button"); x.type = "button"; x.className = "ai-iconbtn ai-queued-x";
      x.title = "Don't send"; x.setAttribute("aria-label", "Don't send this message"); x.textContent = "\u00d7";
      x.onclick = () => { queue.splice(i, 1); renderQueue(); };
      row.append(b, x); queueEl.append(row);
    });
    hintEl.textContent = queue.length ? "Sends when this step ends. Stop sends it now." : (busy ? "Enter to queue a message" : "Enter to send");
  }
  function submit(t) {
    t = (t || "").trim();
    if (!t) return;
    if (busy) { queue.push(t); renderQueue(); return; }
    send(t);
  }
  const w = parseInt(ls.get(W_KEY) || "", 10);
  if (isFinite(w)) document.documentElement.style.setProperty("--aiw", Math.max(320, Math.min(900, w)) + "px");

  // ── helpers ──────────────────────────────────────────────────────
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  function inline(s) {
    return esc(s)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
      .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>");
  }
  function md(text) {
    const out = []; let list = null, para = [], code = null;
    const close = () => { if (list) { out.push(`</${list}>`); list = null; } };
    const flush = () => { if (para.length) { out.push(`<p>${para.map(inline).join("<br>")}</p>`); para = []; } };
    for (const raw of String(text).split("\n")) {
      const line = raw.trimEnd();
      let m;
      if (/^\s*```/.test(line)) {
        if (code) { out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`); code = null; }
        else { flush(); close(); code = []; }
        continue;
      }
      if (code) { code.push(raw); continue; }
      if (!line.trim()) { flush(); close(); continue; }
      if ((m = line.match(/^\s*[-*•]\s+(.*)/))) { flush(); if (list !== "ul") { close(); out.push("<ul>"); list = "ul"; } out.push(`<li>${inline(m[1])}</li>`); continue; }
      if ((m = line.match(/^\s*\d+[.)]\s+(.*)/))) { flush(); if (list !== "ol") { close(); out.push("<ol>"); list = "ol"; } out.push(`<li>${inline(m[1])}</li>`); continue; }
      if ((m = line.match(/^#{1,4}\s+(.*)/))) { flush(); close(); out.push(`<h4>${inline(m[1])}</h4>`); continue; }
      close(); para.push(line);
    }
    if (code) out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`);
    flush(); close();
    return out.join("");
  }
  // Follow the conversation only while the reader is at the bottom: scrolled
  // up to read something, an answer streaming in doesn't pull them away — a
  // "jump to latest" button shows instead (with a dot once there's more below).
  const latestBtn = $(".ai-latest");
  let atBottom = true;
  const nearBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  function syncLatest(more) {
    latestBtn.hidden = atBottom;
    if (atBottom) latestBtn.classList.remove("more");
    else if (more) latestBtn.classList.add("more");
    latestBtn.style.bottom = ($(".ai-compose").offsetHeight + 14) + "px";
  }
  const scrollDown = (force) => {
    if (force === true || atBottom) { log.scrollTop = log.scrollHeight; atBottom = true; syncLatest(); }
    else syncLatest(true);
  };
  log.addEventListener("scroll", () => { atBottom = nearBottom(); syncLatest(); }, { passive: true });
  // at the latest message, stay there while the view settles: the panel
  // opening or resizing, the composer growing, a picture loading late
  const pinLatest = () => { if (atBottom && !root.hidden) log.scrollTop = log.scrollHeight; };
  new ResizeObserver(pinLatest).observe(log);
  log.addEventListener("load", pinLatest, true);   // images in answers (load doesn't bubble: capture)
  latestBtn.onclick = () => { log.scrollTo({ top: log.scrollHeight, behavior: "smooth" }); atBottom = true; syncLatest(); };
  // copy to the clipboard — the robot's pages are plain http on the network,
  // where navigator.clipboard isn't there: a hidden textarea then
  async function copyText(t) {
    try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(t); return true; } } catch (_) {}
    const ta = document.createElement("textarea");
    ta.value = t; ta.setAttribute("readonly", ""); ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
    document.body.appendChild(ta); ta.select();
    let ok = false; try { ok = document.execCommand("copy"); } catch (_) {}
    ta.remove();
    return ok;
  }
  function copyBtn(get, label) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "ai-copy"; b.title = label || "Copy"; b.setAttribute("aria-label", label || "Copy");
    b.innerHTML = `${COPY_ICON}<span>Copy</span>`;
    b.onclick = async (e) => {
      e.stopPropagation();
      const ok = await copyText(typeof get === "function" ? get() : String(get || ""));
      b.innerHTML = ok ? `${CHECK_ICON}<span>Copied</span>` : `${COPY_ICON}<span>Couldn't copy</span>`;
      b.classList.toggle("done", ok);
      clearTimeout(b._t); b._t = setTimeout(() => { b.innerHTML = `${COPY_ICON}<span>Copy</span>`; b.classList.remove("done"); }, 1600);
    };
    return b;
  }
  // the chat's name in the header (the name in Recent chats)
  let title = null;
  function setTitle(t) {
    title = t ? String(t).replace(/\s+/g, " ").trim().slice(0, 80) : null;
    const el = $(".ai-title-t");
    el.textContent = title || "New chat";
    $(".ai-title").title = (title ? title + " — " : "") + "Recent chats";
  }
  // an image from /ai/api: a plain src, or — when the orchestrator token is
  // on (an <img> can't send its header) — fetched with it into a blob URL
  function authImg(img, url) {
    const h = hdrs(false);
    if (!h["X-Orch-Token"]) { img.src = url; return; }
    fetch(url, { headers: h }).then((r) => r.ok ? r.blob() : null).then((b) => { if (b) img.src = URL.createObjectURL(b); }).catch(() => {});
  }
  const shotUrl = (shot) => `${API}/shot?session=${encodeURIComponent(sid || "")}&id=${encodeURIComponent(shot)}`;
  let lightbox = null;
  function enlarge(src, caption) {
    if (!lightbox) {
      lightbox = document.createElement("div");
      lightbox.className = "ai-lightbox"; lightbox.hidden = true;
      lightbox.setAttribute("role", "dialog"); lightbox.setAttribute("aria-label", "Picture");
      lightbox.innerHTML = `<figure><img alt=""/><figcaption></figcaption></figure><button type="button" class="ai-lb-x" aria-label="Close">${CLOSE_ICON}</button>`;
      lightbox.addEventListener("click", () => { lightbox.hidden = true; });
      document.body.appendChild(lightbox);
    }
    lightbox.querySelector("img").src = src;
    lightbox.querySelector("figcaption").textContent = caption || "";
    lightbox.hidden = false;
  }
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && lightbox && !lightbox.hidden) { e.stopImmediatePropagation(); lightbox.hidden = true; }
  }, true);
  const fmtSize = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`;
  function kindOf(name) {
    const e = (String(name).match(/\.[^.]+$/) || [""])[0].toLowerCase();
    if ([".png", ".jpg", ".jpeg", ".webp", ".gif"].includes(e)) return "image";
    if (e === ".pdf") return "pdf";
    if ([".glb", ".gltf", ".step", ".stp", ".stl", ".obj", ".3mf", ".iges", ".igs"].includes(e)) return "cad";
    if ([".pkl", ".onnx", ".pt", ".pth", ".engine", ".blob", ".tflite"].includes(e)) return "vision_model";
    if ([".zip", ".tar", ".gz", ".tgz", ".7z"].includes(e)) return "archive";
    if ([".csv", ".json", ".yaml", ".yml", ".py", ".txt", ".md", ".j2"].includes(e)) return "text";
    return "other";
  }

  // a tool's label in plain words (the AI builder's toolText): the server
  // names most; a bare id ("add_component_from_file x") reads as a verb
  function toolText(label) {
    const t = String(label || "").trim();
    const m = t.match(/^([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?:\s+(.*))?$/);
    if (!m) return t;
    const words = (x) => x.replace(/_+/g, " ").trim();
    const verb = words(m[1]).charAt(0).toUpperCase() + words(m[1]).slice(1);
    return m[2] ? `${verb} ${words(m[2])}` : verb;
  }

  function pageContext() {
    let c = window.__aiContext;
    if (typeof c === "function") { try { c = c(); } catch (_) { c = null; } }
    const q = new URLSearchParams(location.search);
    const base = { page: location.pathname.replace(/\/index\.html$/, "/") };
    const proj = q.get("project") || q.get("name");
    if (proj) base.project = proj;
    if (q.get("pendant")) base.view = "pendant";
    return Object.assign(base, c && typeof c === "object" ? c : {});
  }

  function setBusy(b) {
    busy = b; sendBtn.disabled = atts.some((a) => a.state === "up"); stopBtn.hidden = !b;
    if (Rec && window.isSecureContext) micBtn.disabled = b;
    if (!b && queue.length && !outOfCredits) setTimeout(() => { if (!busy && queue.length) { const t = queue.shift(); renderQueue(); send(t); } }, 0);
    else renderQueue();
  }

  // ── rendering (the AI builder's chat look) ───────────────────────
  function emptyState() {
    log.innerHTML = "";
    const d = document.createElement("div");
    d.className = "ai-empty";
    d.innerHTML = `<h3>How can I help?</h3>
      <div>I know this Workspace from running a project to developing one. I can check a run, recover a device,
      change the scene, the workflow or the HMI, and answer questions.</div>
      <div>For example:</div>
      <ul class="ai-examples">${SUGGESTIONS.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>`;
    log.appendChild(d);
  }
  // one file, as a chip: a thumbnail for an image, else the kind's icon
  function fileChip(f, opts = {}) {
    const c = document.createElement("div");
    c.className = "ai-file-chip" + (opts.cls ? " " + opts.cls : "");
    const kind = f.kind || kindOf(f.name);
    const thumb = kind === "image" && (opts.preview || (f.id && sid))
      ? `<img alt="" src="${esc(opts.preview || `${API}/upload_file?session=${encodeURIComponent(sid)}&id=${encodeURIComponent(f.id)}`)}"/>`
      : `<span class="ic">${KIND_ICON[kind] || FILE_ICON}</span>`;
    c.innerHTML = `<span class="thumb">${thumb}</span><span class="meta"><span class="nm"></span><span class="sub"></span></span>`;
    c.querySelector(".nm").textContent = f.name;
    c.querySelector(".sub").textContent = [KIND_WORD[kind] || "File", f.size != null ? fmtSize(f.size) : ""].filter(Boolean).join(" · ");
    c.title = f.project_path ? `${f.name} — also saved in the project as ${f.project_path}` : f.name;
    const timg = c.querySelector(".thumb img");
    if (timg) {
      c.classList.add("zoom"); c.title += " — click to enlarge";
      c.addEventListener("click", (e) => { if (!e.target.closest(".rm")) enlarge(timg.src, f.name); });
    }
    return c;
  }
  // a time in the chat: the robot's clock, the platform's format (vendor/time.js)
  function stampWhen(el, at, text, title) {
    el.textContent = text || DornaTime.clock(at);
    el.title = title || DornaTime.clock(at, true);
  }
  // a long text shows its first lines, fading out, with "Show more" under
  // it; the button (or a click on `hit`) opens / closes the rest. Long = it
  // overflows now, measured again whenever its size changes. One rule for
  // every long thing in the chat: your message, an approval's command.
  function clamp(box, text, hit) {
    box.classList.add("ai-clamp"); text.classList.add("ai-clamp-text");
    const more = document.createElement("button");
    more.type = "button"; more.className = "ai-more";
    const sync = () => {
      const open = box.classList.contains("open");
      more.innerHTML = `<span>${open ? "Show less" : "Show more"}</span>${CHEVRON_ICON}`;
      more.setAttribute("aria-expanded", String(open));
    };
    const toggle = () => { box.classList.toggle("open"); sync(); };
    more.onclick = (e) => { e.stopPropagation(); toggle(); };
    text.after(more); sync();
    new ResizeObserver(() => box.classList.toggle("long", box.classList.contains("open") || text.scrollHeight > text.clientHeight + 1)).observe(text);
    hit.addEventListener("click", (e) => {
      if (e.target.closest(".ai-file-chip, button, a, details") || String(getSelection())) return;   // a control, or selecting text
      if (box.classList.contains("long")) toggle();
    });
  }
  function userBubble(text, files, at) {
    log.querySelector(".ai-empty")?.remove();
    const d = document.createElement("div");
    d.className = "ai-msg user";
    if (files && files.length) {
      const row = document.createElement("div");
      row.className = "ai-msg-files";
      files.forEach((f) => row.appendChild(fileChip(f, { cls: "in-bubble", preview: f.preview })));
      d.appendChild(row);
    }
    const t = document.createElement("div");
    t.className = "ai-msg-text"; t.textContent = text;
    d.appendChild(t);
    clamp(d, t, d);
    // one turn = your message + everything that answers it; the message row
    // is sticky inside its turn, so it stays on top while its answer scrolls
    const turn = document.createElement("section");
    turn.className = "ai-turn";
    const meta = document.createElement("div");      // the row above it: when you asked; Copy on hover
    meta.className = "ai-meta";
    const when = document.createElement("span");
    when.className = "ai-when";
    if (at) stampWhen(when, at, null, "Asked " + DornaTime.clock(at, true));
    meta.append(copyBtn(text, "Copy your message"), when);
    const wrap = document.createElement("div");
    wrap.className = "ai-turn-user";
    wrap.append(meta, d);
    turn.appendChild(wrap);
    log.appendChild(turn); scrollDown(true);
  }
  // where the next answer / note goes: the open turn, or the log before any message
  function host() {
    const last = log.lastElementChild;
    return last && last.classList.contains("ai-turn") ? last : log;
  }
  // a local line in the log (not sent, not saved)
  function note(msg, bad) {
    log.querySelector(".ai-empty")?.remove();
    const d = document.createElement("div");
    d.className = "ai-note" + (bad ? " bad" : "");
    d.textContent = msg;
    host().appendChild(d); scrollDown();
    return d;
  }
  function sealTools(el) {
    if (!el || el.querySelector(".ai-tools-sum")) return;
    const rows = el.querySelectorAll(".ai-tool");
    if (rows.length < 2 || el.querySelector(".ai-tool.running")) return;
    const b = document.createElement("button");
    b.type = "button"; b.className = "ai-tools-sum"; b.setAttribute("aria-expanded", "false");
    b.innerHTML = `<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg><span>${rows.length} actions</span>`;
    b.onclick = () => { const on = el.classList.toggle("open"); b.setAttribute("aria-expanded", String(on)); };
    el.classList.add("sealed");
    el.prepend(b);
  }
  // the last group of actions in the log when nothing said has come after it
  function lastBareTools() {
    const all = log.querySelectorAll(".ai-tools");
    const last = all[all.length - 1];
    if (!last) return null;
    for (const el of log.querySelectorAll(".ai-text, .ai-msg.user, .ai-error")) {
      if (last.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING && el.textContent.trim()) return null;
    }
    return last;
  }
  function assistantBubble() {
    const d = document.createElement("div");
    d.className = "ai-msg assistant";
    const meta = document.createElement("div");      // the row above it: when it answered
    meta.className = "ai-meta";
    const ansWhen = document.createElement("span");
    ansWhen.className = "ai-when";
    meta.appendChild(ansWhen);
    d.appendChild(meta);
    host().appendChild(d);
    const api = {
      el: d, textEl: null, textBuf: "", toolsEl: null, tools: {}, thinkEl: null, parts: [],
      seal() { sealTools(api.toolsEl); },
      at: null,
      stamp(at) { api.at = at || null; },
      // the answer's own row under it: Copy (its words, as written)
      finish() {
        d.querySelector(":scope > .ai-acts")?.remove();
        const words = api.parts.map((p) => p.text.trim()).filter(Boolean).join("\n\n");
        if (api.at) stampWhen(ansWhen, api.at, null, "Answered " + DornaTime.clock(api.at, true));
        else meta.remove();                             // a chat from before times were kept
        if (!words) return;
        const acts = document.createElement("div");
        acts.className = "ai-acts";
        acts.appendChild(copyBtn(() => words, "Copy this answer"));
        d.appendChild(acts);
      },
      text(delta) {
        api.thinkDone();
        if (!api.textEl) { api.seal(); api.toolsEl = null; api.textEl = document.createElement("div"); api.textEl.className = "ai-text"; d.appendChild(api.textEl); api.textBuf = ""; api.parts.push({ text: "" }); }
        api.textBuf += delta;
        api.parts[api.parts.length - 1].text = api.textBuf;
        api.textEl.innerHTML = md(api.textBuf);
        scrollDown();
      },
      think(delta) {
        if (!api.thinkEl) {
          api.thinkEl = document.createElement("details");
          api.thinkEl.className = "ai-think";
          api.thinkEl.innerHTML = "<summary>Thinking…</summary><div></div>";
          d.appendChild(api.thinkEl);
          api.seal(); api.textEl = null; api.toolsEl = null;
        }
        api.thinkEl.querySelector("div").textContent += delta;
        scrollDown();
      },
      thinkDone() { if (api.thinkEl) { api.thinkEl.querySelector("summary").textContent = "Thought process"; api.thinkEl = null; } },
      // The working sign (three dots, last in the answer): on while the turn
      // runs and nothing else in the answer moves. Words or thinking arriving
      // take it away (readEvents); quiet() puts it back once the assistant goes
      // silent again — unless an action runs (its own dot pulses) or an
      // approval waits for the user.
      quiet() { if (!d.querySelector('.ai-tool.running, .ai-approve[data-state="pending"]')) api.pending(); },
      pending() {
        if (d.querySelector(".ai-pending")) return;
        const p = document.createElement("div");
        p.className = "ai-pending"; p.setAttribute("aria-label", "Working");
        p.innerHTML = "<span></span><span></span><span></span>";
        d.appendChild(p); scrollDown();
      },
      unpend() { d.querySelector(".ai-pending")?.remove(); },
      tool(id, label, state, error) {
        api.thinkDone();
        let row = api.tools[id];
        if (!row) {
          if (!api.toolsEl) {
            api.textEl = null;
            // actions straight after actions (only thinking between): one group, one count
            const prev = lastBareTools();
            if (prev) { prev.querySelector(".ai-tools-sum")?.remove(); prev.classList.remove("sealed", "open"); api.toolsEl = prev; }
            else { api.toolsEl = document.createElement("div"); api.toolsEl.className = "ai-tools"; d.appendChild(api.toolsEl); }
          }
          row = document.createElement("div");
          row.innerHTML = `<span class="dot"></span><span class="lbl"></span>`;
          api.toolsEl.appendChild(row);
          api.tools[id] = row;
        }
        row.className = "ai-tool " + state;
        if (label) row.querySelector(".lbl").textContent = toolText(label);
        row.title = error || "";
        scrollDown();
      },
      error(msg) { api.seal(); const e = document.createElement("div"); e.className = "ai-error"; e.textContent = msg; d.appendChild(e); api.textEl = null; api.toolsEl = null; scrollDown(); },
      // something shown between the actions: the group closes, the next starts anew
      block(el) { api.thinkDone(); api.seal(); api.textEl = null; api.toolsEl = null; d.appendChild(el); scrollDown(); return el; },
      image(shot, caption) {
        const f = document.createElement("figure");
        f.className = "ai-shot";
        f.innerHTML = `<button type="button" class="ai-shot-img" title="Click to enlarge"><img alt=""/></button>${caption ? "<figcaption></figcaption>" : ""}`;
        const img = f.querySelector("img");
        img.alt = caption || "A picture from the assistant";
        img.addEventListener("load", scrollDown, { once: true });
        authImg(img, shotUrl(shot));
        if (caption) f.querySelector("figcaption").textContent = caption;
        f.querySelector("button").onclick = () => enlarge(img.src, caption);
        return api.block(f);
      },
      excerpt(x) {
        const el = document.createElement("div");
        el.className = "ai-excerpt";
        el.innerHTML = `<div class="ai-ex-head"><span class="t"></span><span class="s"></span></div><div class="ai-ex-body" role="log"></div>`;
        el.querySelector(".t").textContent = x.title || "Excerpt";
        el.querySelector(".s").textContent = x.source && x.source !== x.title ? x.source : "";
        const body = el.querySelector(".ai-ex-body");
        for (const l of x.lines || []) {
          const r = document.createElement("div");
          r.className = "ln" + (l.hit ? " hit" : "") + (l.gap ? " gap" : "");
          r.innerHTML = `<span class="no"></span><span class="tx"></span>`;
          r.querySelector(".no").textContent = l.n != null ? l.n : "";
          r.querySelector(".tx").textContent = l.text;
          body.appendChild(r);
        }
        return api.block(el);
      },
      // a hardware action waiting for the user: Approve / Decline
      // the card says what happens if approved, in plain words; the exact
      // command / path / values sit under "Details" (with Copy)
      approve(id, label, text, state, live, info) {
        let el = d.querySelector(`.ai-approve[data-id="${CSS.escape(id)}"]`);
        if (!el) {
          info = info || {};
          el = document.createElement("div");
          el.className = "ai-approve"; el.dataset.id = id;
          if (info.what) el.dataset.what = info.what;
          el.setAttribute("role", "group"); el.setAttribute("aria-label", "Approve this action");
          el.innerHTML = `<div class="ai-ap-head"><span class="ai-ap-mark" aria-hidden="true"></span>
              <div class="ai-ap-hd"><div class="ai-ap-k"></div><div class="ai-ap-title"></div><div class="ai-ap-proj"></div></div></div>
            <details class="ai-ap-more"><summary>Details</summary><div class="ai-ap-body"><div class="ai-ap-text"></div></div></details>
            <div class="ai-ap-foot"></div>`;
          const detail = text || toolText(label);
          const title = el.querySelector(".ai-ap-title");
          title.textContent = info.title || detail;
          clamp(el, title, title);
          el.querySelector(".ai-ap-text").textContent = detail;
          el.querySelector(".ai-ap-body").appendChild(copyBtn(detail, "Copy the details"));
          if (!info.title) el.querySelector(".ai-ap-more").remove();   // an older card: its text is the title
          const proj = info.project ? String(info.project).replace(/_+/g, " ") : "";
          const pe = el.querySelector(".ai-ap-proj");
          if (proj) pe.textContent = proj; else pe.remove();
          api.block(el);
        }
        api.approvalState(id, state, live);
        return el;
      },
      approvalState(id, state, live, why) {
        const el = d.querySelector(`.ai-approve[data-id="${CSS.escape(id)}"]`);
        if (!el) return;
        el.dataset.state = state;
        el.querySelector(".ai-ap-mark").textContent = state === "approved" ? "✓" : state === "pending" && live ? "!" : "×";
        el.querySelector(".ai-ap-k").textContent = state === "pending" && live ? "Approve?" : state === "approved" ? "Approved" : "Not run";
        const foot = el.querySelector(".ai-ap-foot");
        if (state === "pending" && live) {
          foot.innerHTML = `<button type="button" class="btn btn-sm ai-ap-no">Decline</button><button type="button" class="btn btn-primary btn-sm ai-ap-ok">Approve</button>`;
          const answer = async (ok) => {
            foot.querySelectorAll("button").forEach((b) => { b.disabled = true; });
            try {
              const r = await fetch(API + "/approve", { method: "POST", headers: hdrs(true), body: JSON.stringify({ session: sid, id, ok }) });
              if (!r.ok) { foot.innerHTML = `<span class="ai-ap-st">No longer waiting — not run</span>`; el.dataset.state = "declined"; }
            } catch (e) { foot.querySelectorAll("button").forEach((b) => { b.disabled = false; }); }
          };
          foot.querySelector(".ai-ap-ok").onclick = () => answer(true);
          foot.querySelector(".ai-ap-no").onclick = () => answer(false);
          setTimeout(() => foot.querySelector(".ai-ap-ok")?.focus({ preventScroll: true }), 30);
        } else {
          const word = state === "approved" ? "Approved" : state === "pending" ? "Not answered — not run"
            : why === "timeout" ? "No answer — not run" : "Declined — not run";
          foot.innerHTML = `<span class="ai-ap-st"></span>`;
          foot.querySelector(".ai-ap-st").textContent = word;
          if (state === "pending") el.dataset.state = "declined";
        }
        scrollDown();
      },
    };
    return api;
  }
  function renderTranscript(items, running) {
    if (!items || !items.length) { emptyState(); return null; }
    log.innerHTML = "";
    let b = null;
    items.forEach((it, n) => {
      if (it.role === "user") { userBubble(it.text, it.files, it.at); return; }
      b = assistantBubble();
      b.stamp(it.at);
      const live = running && n === items.length - 1;
      for (const p of it.blocks || []) {
        if (p.kind === "text") b.text(p.text);
        else if (p.kind === "tool") b.tool(p.id, p.label, p.ok === false ? "bad" : (p.ok == null && live ? "running" : "ok"), p.error);
        else if (p.kind === "error") b.error(p.text);
        else if (p.kind === "image") b.image(p.shot, p.caption);
        else if (p.kind === "excerpt") b.excerpt(p);
        else if (p.kind === "approve") b.approve(p.id, p.label, p.text, p.state, live, p);
      }
      if (!live) { b.seal(); b.finish(); }
    });
    scrollDown(true);
    return b;
  }

  // ── chat ─────────────────────────────────────────────────────────
  async function send(text, extra) {
    text = (text || "").trim();
    if (busy || outOfCredits) return;
    if (atts.some((a) => a.state === "up")) { note("Wait for the files to finish uploading."); input.value = text; return; }
    const ready = atts.filter((a) => a.state === "ok");
    if (!text && !ready.length) return;
    setBusy(true);
    atts = atts.filter((a) => a.state === "bad");   // a failed one stays in view, with why
    renderAtts();
    userBubble(text || "(attached files)", ready.map((a) => ({ ...a.rec, preview: a.preview })));
    const bubble = assistantBubble();
    bubble.pending();
    let following = false;
    try {
      const res = await fetch(API + "/chat", {
        method: "POST", headers: hdrs(true),
        body: JSON.stringify({ session: sid, text, context: Object.assign(pageContext(), extra || {}), attachments: ready.map((a) => a.rec.id), options: opts }),
      });
      if (res.status === 409) {
        bubble.el.previousElementSibling?.remove(); bubble.el.remove();
        input.value = text;
        ready.forEach((a) => { atts.push(a); });
        renderAtts();
        following = true;
        await loadSession();
        return;
      }
      if (!res.ok || !res.body) {
        let msg = `Request failed (${res.status})`;
        try { msg = (await res.json()).error || msg; } catch (_) {}
        bubble.error(msg);
        return;
      }
      await readEvents(res, bubble);
    } catch (e) {
      bubble.error("Connection lost: " + e.message);
    } finally {
      if (!following) {
        bubble.unpend(); bubble.thinkDone(); bubble.seal(); bubble.finish();
        if (!title) setTitle(text);
        setBusy(false);
        speakAnswer(bubble.el);
        window.dispatchEvent(new CustomEvent("ai-turn"));
        checkClaude();                                // a sign-in that ran out shows in the panel
      }
    }
  }

  // after these the turn goes on with nothing arriving for a while: the
  // assistant is writing its next action, or waiting for its next words
  const QUIET = new Set(["tool_pending", "tool_done", "approval", "image", "excerpt", "ui"]);
  async function readEvents(res, bubble) {
    const reader = res.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1);
        if (!line) continue;
        let ev; try { ev = JSON.parse(line); } catch (_) { continue; }
        if (ev.t !== "session" && ev.t !== "tool_pending" && ev.t !== "asked") bubble.unpend();
        handle(ev, bubble);
        if (QUIET.has(ev.t)) bubble.quiet();
      }
    }
  }

  function handle(ev, bubble) {
    switch (ev.t) {
      case "session": if (ev.id && ev.id !== sid) { sid = ev.id; ls.set(SID_KEY, sid); } break;
      case "asked": {                                   // the robot received the question
        const w = bubble.el.closest(".ai-turn")?.querySelector(".ai-turn-user .ai-when");
        if (w) stampWhen(w, ev.at, null, "Asked " + DornaTime.clock(ev.at, true));
        break;
      }
      case "done": bubble.stamp(ev.at); break;
      case "text": bubble.text(ev.d); break;
      case "think": bubble.think(ev.d); break;
      case "tool": bubble.tool(ev.id, ev.label, "running"); break;
      case "tool_done": bubble.tool(ev.id, null, ev.ok ? "ok" : "bad", ev.error); break;
      case "error": bubble.error(ev.message); break;
      case "image": bubble.image(ev.shot, ev.caption); break;
      case "excerpt": bubble.excerpt(ev); break;
      case "approve": bubble.approve(ev.id, ev.label, ev.text, "pending", true, ev); break;
      case "approval": bubble.approvalState(ev.id, ev.ok ? "approved" : "declined", false, ev.why); break;
      case "ui": onUi(ev); break;
    }
  }

  // what the assistant changed, for the page to follow
  // navigate: the assistant opens a page (open_page) — once its reply has
  // finished, so the answer isn't cut off; the panel stays open on the new page.
  let pendingNav = null;
  window.addEventListener("ai-turn", () => {
    const n = pendingNav; pendingNav = null;
    if (!n) return;
    // the tab the page opens on (it remembers its tab in localStorage), and a
    // page's saved state to drop (the Scene Builder's, when another project loads)
    try {
      if (n.clear) for (const k of Object.keys(localStorage)) if (k.startsWith(n.clear)) localStorage.removeItem(k);
      for (const [k, v] of Object.entries(n.store || {})) localStorage.setItem(k, v);
    } catch (_) {}
    const here = location.pathname + location.search + location.hash;
    if (n.url === here && !n.reload && !Object.keys(n.store || {}).length) return;
    ls.set(OPEN_KEY, "1");
    if (n.url === here) { location.reload(); return; }
    const before = location.pathname + location.search;
    location.href = n.url;
    if (n.url.split("#")[0] === before) location.reload();   // only the #tab changed
  });

  function onUi(ev) {
    window.dispatchEvent(new CustomEvent("ai-ui", { detail: ev }));
    if (ev.type === "navigate" && typeof ev.url === "string" && ev.url.startsWith("/") && !ev.url.startsWith("//")) {
      pendingNav = ev;
      return;
    }
    if (ev.type === "reload" && ev.what === "scene" && typeof window.__sbReloadProject === "function") {
      try { window.__sbReloadProject(); } catch (_) {}
    }
  }

  async function follow(from, bubble) {
    setBusy(true);
    bubble.quiet();
    try {
      const res = await fetch(API + "/attach?id=" + encodeURIComponent(sid) + "&from=" + from, { headers: hdrs(false) });
      if (res.ok && res.body) await readEvents(res, bubble);
    } catch (e) {
      bubble.error("Connection lost: " + e.message);
    } finally {
      bubble.unpend(); bubble.thinkDone(); bubble.seal(); bubble.finish();
      setBusy(false);
      window.dispatchEvent(new CustomEvent("ai-turn"));
    }
  }

  async function loadSession() {
    const r = await fetch(API + "/session" + (sid ? "?id=" + encodeURIComponent(sid) : ""), { headers: hdrs(false) });
    if (r.status === 401) { window.dornaAccount?.refresh(true); return; }
    if (r.status === 403) { loaded = true; log.innerHTML = ""; assistantBubble().error(((await r.json().catch(() => ({}))).error || "Not allowed") + " — set the orchestrator token in the admin page."); return; }
    const j = await r.json();
    sid = j.id; ls.set(SID_KEY, sid);
    loaded = true;
    setTitle(j.title);
    const last = renderTranscript(j.transcript, j.busy);
    if (j.robot) note(`This chat is from ${j.robot}. Your next message carries it on here, as this system's own copy.`);
    if (j.busy) follow(j.live_seq || 0, last || assistantBubble());
  }

  // ── open / close ─────────────────────────────────────────────────
  // the page narrowed or widened beside the panel: its 3D views and
  // JS-placed panes measure again on a resize
  const relayout = () => requestAnimationFrame(() => window.dispatchEvent(new Event("resize")));
  function setOpen(open) {
    root.hidden = !open || !enabled;
    syncToggles();
    document.documentElement.classList.toggle("ai-open", open && enabled);
    relayout();
    ls.set(OPEN_KEY, open ? "1" : "0");
    if (!open) { talking = false; rec?.abort(); tts?.cancel(); }
    if (open && enabled) {
      // opening the chat starts at the latest message (a hidden panel
      // loses its scroll position; this is the one place it is set back)
      atBottom = true;
      requestAnimationFrame(() => scrollDown(true));
      if (!loaded) loadSession().catch((e) => { log.innerHTML = ""; assistantBubble().error("Couldn't reach Dorna Robotics AI: " + e.message); });
      setTimeout(() => input.focus(), 50);
    }
  }
  // Claude Code isn't installed or signed in yet: say so and turn the
  // composer off rather than let a message fail (the button opens Settings, AI)
  let outOfCredits = false, claudeSt = null;
  function setOut() {
    const st = claudeSt;
    outOfCredits = !!(st && !st.signed_in);
    root.classList.toggle("out", outOfCredits);
    $(".ai-out").hidden = !outOfCredits;
    if (outOfCredits) {
      $(".ai-out-t").textContent = st.installed ? "Sign in to Claude" : "Set up Claude";
      $(".ai-out-d").textContent = st.installed
        ? "The assistant runs on your own Claude account or API key. Your projects keep running as usual."
        : "The assistant runs on Claude Code, installed on this system from Settings, AI. Your projects keep running as usual.";
    }
    input.disabled = outOfCredits;
  }
  async function checkClaude() {
    try {
      const r = await fetch(API + "/claude", { headers: hdrs(false), cache: "no-store" });
      if (r.ok) { claudeSt = await r.json(); fillOptions(claudeSt); }
    } catch (_) {}
    setOut();
  }
  window.addEventListener("dorna-claude", (e) => { claudeSt = e.detail || claudeSt; setOut(); });
  function setEnabled() {
    syncToggles();
    if (enabled) return;
    enabled = true;
    document.documentElement.classList.toggle("ai-ready", true);
    setOpen(ls.get(OPEN_KEY) === "1");
    checkClaude();
  }

  // ── wiring ───────────────────────────────────────────────────────
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      const t = input.value; input.value = ""; submit(t);
    }
  });
  sendBtn.onclick = () => { const t = input.value; input.value = ""; submit(t); };
  stopBtn.onclick = () => fetch(API + "/cancel", { method: "POST", headers: hdrs(true), body: JSON.stringify({ session: sid }) });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !root.hidden && !document.querySelector(".confirm-overlay.show, .set-overlay, .acct-overlay")) setOpen(false); });
  // ── voice: talk to it, and hear it answer ────────────────────────
  // The mic dictates into the box (the words show as they are heard) and
  // sends when you stop talking; an answer to a spoken question is read
  // aloud, then the mic listens again — a conversation, until you press the
  // mic or Stop, or type. "Read aloud" reads every answer.
  const micBtn = $(".ai-mic"), speakBtn = $(".ai-speak"), SPEAK_KEY = "ws_ai_speak";
  const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
  const tts = window.speechSynthesis;
  let rec = null, listening = false, talking = false;   // talking: in a spoken back-and-forth
  if (!Rec || !window.isSecureContext) {
    micBtn.disabled = true;
    micBtn.title = !Rec ? "Talking needs a browser with speech recognition (Chrome, Edge or Safari)"
      : "The microphone only works over https or on this system itself (localhost)";
  } else micBtn.title = "Talk — sends when you stop";
  speakBtn.hidden = !tts;
  const setSpeak = (on) => { speakBtn.setAttribute("aria-pressed", String(on)); speakBtn.title = on ? "Stop reading answers aloud" : "Read answers aloud"; ls.set(SPEAK_KEY, on ? "1" : "0"); };
  setSpeak(ls.get(SPEAK_KEY) === "1");
  speakBtn.onclick = () => { const on = speakBtn.getAttribute("aria-pressed") !== "true"; setSpeak(on); if (!on) tts?.cancel(); };
  function setListening(on) {
    listening = on;
    micBtn.setAttribute("aria-pressed", String(on));
    micBtn.classList.toggle("on", on);
    micBtn.setAttribute("aria-label", on ? "Stop listening" : "Talk");
    if (Rec && window.isSecureContext) micBtn.title = on ? "Listening — press to send now" : "Talk — sends when you stop";
    input.placeholder = on ? "Listening…" : "Ask Dorna Robotics…";
  }
  function listen() {
    if (!Rec || !window.isSecureContext || listening || busy || outOfCredits || !enabled) return;
    tts?.cancel();
    const base = input.value.trim();
    let heard = "";
    rec = new Rec();
    rec.lang = navigator.language || "en-US";
    rec.interimResults = true; rec.continuous = false;
    rec.onresult = (e) => {
      heard = Array.from(e.results).map((r) => r[0].transcript).join("");
      input.value = (base ? base + " " : "") + heard;
    };
    rec.onerror = (e) => {
      talking = false;
      if (e.error === "no-speech" || e.error === "aborted") return;
      note(e.error === "not-allowed" || e.error === "service-not-allowed"
        ? "The microphone is blocked — allow it for this page in the browser's site settings."
        : e.error === "network" ? "Couldn't reach the speech service — check the internet connection." : "The microphone stopped: " + e.error, true);
    };
    rec.onend = () => {
      rec = null; setListening(false);
      const t = input.value.trim();
      if (heard.trim() && t) { input.value = ""; talking = true; send(t); }
      else talking = false;
    };
    try { rec.start(); setListening(true); } catch (_) { rec = null; }
  }
  micBtn.onclick = () => { if (listening) rec?.stop(); else listen(); };
  input.addEventListener("input", () => { if (!listening) talking = false; });
  // what an answer says, as plain words (no code, tool rows or pictures)
  function spoken(el) {
    const c = el.cloneNode(true);
    c.querySelectorAll("pre, .ai-tools, .ai-think, .ai-approve, .ai-excerpt, figure, .ai-error").forEach((n) => n.remove());
    return Array.from(c.querySelectorAll(".ai-text")).map((n) => n.textContent).join(" ").replace(/\s+/g, " ").trim();
  }
  function speakAnswer(el) {
    const again = talking;
    if (!tts || !el || !(again || speakBtn.getAttribute("aria-pressed") === "true")) { talking = false; return; }
    const text = spoken(el);
    if (!text) { if (again) listen(); return; }
    tts.cancel();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = navigator.language || "en-US";
    u.onend = () => { if (again && talking && !busy && !root.hidden) listen(); };
    tts.speak(u);
  }
  stopBtn.addEventListener("click", () => { talking = false; tts?.cancel(); rec?.abort(); });

  // ── recent chats: the account's last 10 on this system ────────────
  const histBtn = $(".ai-hist-btn"), hist = $(".ai-hist");
  const ago = (t) => DornaTime.ago(t);   // vendor/time.js
  function closeHist() { hist.hidden = true; histBtn.setAttribute("aria-expanded", "false"); }
  async function openHist() {
    hist.hidden = false; histBtn.setAttribute("aria-expanded", "true");
    hist.innerHTML = `<div class="ai-hist-head">Recent chats</div><div class="ai-hist-msg">Loading…</div>`;
    let rows = [];
    try {
      const r = await fetch(API + "/sessions", { headers: hdrs(false) });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
      rows = (await r.json()).sessions || [];
    } catch (e) {
      hist.innerHTML = `<div class="ai-hist-head">Recent chats</div><div class="ai-hist-msg bad">Couldn't load them: ${esc(e.message)}</div>`;
      return;
    }
    hist.innerHTML = `<div class="ai-hist-head">Recent chats</div>` + (rows.length ? "" : `<div class="ai-hist-msg">No chats yet.</div>`);
    rows.forEach((x) => hist.appendChild(histRow(x)));
  }
  // one past chat: open it, or rename / delete it from its own buttons
  function histRow(x) {
    const row = document.createElement("div");
    row.className = "ai-hist-row" + (x.id === sid ? " on" : "");
    row.innerHTML = `<button type="button" class="ai-hist-item" role="menuitem"><span class="t"></span><span class="m"></span></button>
      <button type="button" class="ai-iconbtn ai-hist-act ren" title="Rename" aria-label="Rename this chat">${PEN_ICON}</button>
      <button type="button" class="ai-iconbtn ai-hist-act del" title="Delete" aria-label="Delete this chat">${TRASH_ICON}</button>`;
    row.querySelector(".t").textContent = x.title;
    row.querySelector(".m").textContent = [x.project ? x.project.replace(/_+/g, " ") : "", x.robot ? `from ${x.robot}` : "", ago(x.saved)].filter(Boolean).join(" · ");
    if (x.robot) row.querySelector(".ren").remove();          // another system's chat: renamed there
    row.querySelector(".ai-hist-item").onclick = async () => {
      closeHist();
      if (busy || x.id === sid) return;
      sid = x.id; ls.set(SID_KEY, sid);
      clearAtts(true);
      await loadSession().catch((e) => { log.innerHTML = ""; assistantBubble().error("Couldn't open that chat: " + e.message); });
    };
    row.querySelector(".ren").onclick = () => {
      const item = row.querySelector(".ai-hist-item"), t = item.querySelector(".t");
      const box = document.createElement("input");
      box.className = "input ai-hist-name"; box.value = x.title; box.maxLength = 80;
      box.setAttribute("aria-label", "Chat name");
      row.classList.add("editing");
      item.replaceWith(box); box.focus(); box.select();
      let done = false;
      const finish = async (save) => {
        if (done) return; done = true;
        const name = box.value.trim();
        if (save && name && name !== x.title) {
          const ok = await editChat({ id: x.id, title: name });
          if (ok) { x.title = name; if (x.id === sid) setTitle(name); }
        }
        t.textContent = x.title; box.replaceWith(item); row.classList.remove("editing");
      };
      box.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); finish(true); }
        else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); }
      });
      box.addEventListener("click", (e) => e.stopPropagation());
      box.addEventListener("blur", () => finish(true));
    };
    row.querySelector(".del").onclick = async () => {
      const ask = window.confirmDialog
        ? confirmDialog({ title: "Delete this chat?", message: `“${x.title}” and the files attached to it are deleted from your account, on every system. Files already saved into a project stay there.`, confirm: "Delete", icon: "remove", variant: "danger" })
        : Promise.resolve(window.confirm(`Delete “${x.title}”?`));
      if (!(await ask)) return;
      const del = row.querySelector(".del"); del.disabled = true;
      if (!(await editChat({ id: x.id, delete: true }))) { del.disabled = false; return; }
      if (x.id === sid) await newChat();
      row.remove();
      if (!hist.querySelector(".ai-hist-row")) hist.insertAdjacentHTML("beforeend", `<div class="ai-hist-msg">No chats yet.</div>`);
    };
    return row;
  }
  async function editChat(body) {
    try {
      const r = await fetch(API + "/session/edit", { method: "POST", headers: hdrs(true), body: JSON.stringify(body) });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
      return true;
    } catch (e) {
      hist.querySelector(".ai-hist-msg.bad")?.remove();
      hist.insertAdjacentHTML("beforeend", `<div class="ai-hist-msg bad">${esc(e.message)}</div>`);
      return false;
    }
  }
  histBtn.onclick = () => (hist.hidden ? openHist() : closeHist());
  // (the delete confirmation sits outside the menu: clicks in it keep the menu open)
  document.addEventListener("pointerdown", (e) => { if (!hist.hidden && !hist.contains(e.target) && !histBtn.contains(e.target) && !e.target.closest(".confirm-overlay")) closeHist(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !hist.hidden && !e.target.closest?.(".ai-hist-name") && !document.querySelector(".confirm-overlay.show")) { e.stopImmediatePropagation(); closeHist(); }
  }, true);

  $(".ai-new").onclick = () => { closeHist(); return newChat(); };
  async function newChat() {
    if (busy) return;
    const r = await fetch(API + "/session", { method: "POST", headers: hdrs(true),
      body: JSON.stringify({ project: pageContext().project || null }) });
    if (!r.ok) return;
    const j = await r.json();
    sid = j.id; ls.set(SID_KEY, sid);
    clearAtts(true);
    setTitle(null);
    emptyState(); input.focus();
  }
  $(".ai-tab").onclick = () => setOpen(false);
  $(".ai-title").onclick = () => (hist.hidden ? openHist() : closeHist());
  // the width grip: a pill on the panel's left edge (always shown on touch,
  // on hover with a mouse), a 44 px touch strip. It lives beside the panel,
  // not in it, so the strip can reach over the page. It owns the gesture
  // (touch-action: none + pointer capture), a cancelled gesture just ends,
  // and a double tap puts the default width back.
  const grip = document.createElement("div");
  grip.className = "ai-grip"; grip.title = "Drag to resize · double-tap for the default width";
  grip.setAttribute("aria-hidden", "true");
  let lastTap = 0;
  grip.addEventListener("pointerdown", (e) => {
    if (e.button > 0) return;
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    grip.classList.add("drag");
    const startX = e.clientX, startW = root.getBoundingClientRect().width;
    let moved = false;
    const move = (ev) => {
      if (Math.abs(ev.clientX - startX) > 4) moved = true;
      if (!moved) return;
      const nw = Math.max(300, Math.min(window.innerWidth - 560, startW - (ev.clientX - startX)));
      document.documentElement.style.setProperty("--aiw", nw + "px");
      ls.set(W_KEY, String(Math.round(nw)));
      relayout();
    };
    const end = (ev) => {
      grip.removeEventListener("pointermove", move);
      grip.removeEventListener("pointerup", end);
      grip.removeEventListener("pointercancel", end);
      grip.classList.remove("drag");
      if (ev.type !== "pointerup" || moved) return;
      const now = performance.now();
      if (now - lastTap < 350) {                    // double tap: the default width
        document.documentElement.style.removeProperty("--aiw");
        ls.del(W_KEY); relayout(); lastTap = 0;
      } else lastTap = now;
    };
    grip.addEventListener("pointermove", move);
    grip.addEventListener("pointerup", end);
    grip.addEventListener("pointercancel", end);
  });

  // ── attachments ──────────────────────────────────────────────────
  // Each file goes up the moment it is picked, dropped or pasted (so a big
  // model is on the robot by the time the message is written); the chips
  // above the box show its progress, and the ready ones ride the next message.
  function renderAtts() {
    attsEl.hidden = !atts.length;
    attsEl.innerHTML = "";
    for (const a of atts) {
      const c = fileChip(a.rec || { name: a.file.name, size: a.file.size, kind: kindOf(a.file.name) }, { cls: "pending " + a.state, preview: a.preview });
      if (a.state === "up") c.querySelector(".sub").textContent = `Uploading… ${a.pct || 0}%`;
      if (a.state === "bad") c.querySelector(".sub").textContent = a.error || "Upload failed";
      if (a.state === "up") { const bar = document.createElement("span"); bar.className = "bar"; bar.style.setProperty("--pct", (a.pct || 0) + "%"); c.appendChild(bar); }
      const x = document.createElement("button");
      x.type = "button"; x.className = "rm"; x.setAttribute("aria-label", `Remove ${a.file.name}`); x.title = "Remove";
      x.textContent = "✕";
      x.onclick = () => { a.xhr?.abort(); atts = atts.filter((b) => b !== a); renderAtts(); };
      c.appendChild(x);
      attsEl.appendChild(c);
    }
    sendBtn.disabled = atts.some((a) => a.state === "up");
  }
  function clearAtts(abort) {
    if (abort) atts.forEach((a) => a.xhr?.abort());
    atts = []; renderAtts();
  }
  function addFiles(list) {
    if (!enabled) return;
    for (const file of Array.from(list || [])) {
      const a = { key: ++attKey, file, state: "up", pct: 0 };
      if (file.size > MAX_UPLOAD) { a.state = "bad"; a.error = `Larger than ${MAX_UPLOAD / 1048576} MB`; }
      else if (!file.size) { a.state = "bad"; a.error = "The file is empty"; }
      if (kindOf(file.name) === "image" || /^image\//.test(file.type)) { try { a.preview = URL.createObjectURL(file); } catch (_) {} }
      atts.push(a);
      if (a.state === "up") upload(a);
    }
    renderAtts();
  }
  function upload(a) {
    const name = a.file.name || (a.file.type === "image/png" ? "pasted.png" : "file");
    const q = new URLSearchParams({ name });
    if (sid) q.set("session", sid);
    const proj = pageContext().project;
    if (proj) q.set("project", proj);
    const x = new XMLHttpRequest();
    a.xhr = x;
    x.open("POST", `${API}/upload?${q}`);
    const h = hdrs(false);
    for (const k in h) x.setRequestHeader(k, h[k]);
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      a.pct = Math.round(100 * e.loaded / e.total);
      const chip = attsEl.children[atts.indexOf(a)];
      chip?.querySelector(".bar")?.style.setProperty("--pct", a.pct + "%");
      const sub = chip?.querySelector(".sub");
      if (sub) sub.textContent = `Uploading… ${a.pct}%`;
    };
    x.onload = () => {
      let j = {}; try { j = JSON.parse(x.responseText || "{}"); } catch (_) {}
      if (x.status === 200 && j.ok) {
        a.state = "ok"; a.rec = j.upload;
        if (j.session && j.session !== sid) { sid = j.session; ls.set(SID_KEY, sid); }
      } else {
        a.state = "bad"; a.error = j.error || `Upload failed (${x.status})`;
        if (x.status === 401) window.dornaAccount?.refresh(true);
      }
      a.xhr = null; renderAtts();
    };
    x.onerror = () => { a.state = "bad"; a.error = "Upload failed — connection lost"; a.xhr = null; renderAtts(); };
    x.send(a.file);
  }
  $(".ai-attach").onclick = () => fileIn.click();
  fileIn.onchange = () => { addFiles(fileIn.files); fileIn.value = ""; input.focus(); };
  input.addEventListener("paste", (e) => {
    const files = Array.from(e.clipboardData?.files || []);
    if (!files.length) return;
    e.preventDefault();
    addFiles(files.map((f, i) => f.name ? f : new File([f], `pasted_${Date.now()}_${i}.${(f.type.split("/")[1] || "bin")}`, { type: f.type })));
  });
  let dragDepth = 0;
  const hasFiles = (e) => Array.from(e.dataTransfer?.types || []).includes("Files");
  root.addEventListener("dragenter", (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth++; dropEl.hidden = false; });
  root.addEventListener("dragover", (e) => { if (!hasFiles(e)) return; e.preventDefault(); e.dataTransfer.dropEffect = "copy"; });
  root.addEventListener("dragleave", (e) => { if (!hasFiles(e)) return; if (--dragDepth <= 0) { dragDepth = 0; dropEl.hidden = true; } });
  root.addEventListener("drop", (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth = 0; dropEl.hidden = true; addFiles(e.dataTransfer.files); });

  function mount() {
    addToggles();
    document.body.appendChild(root);
    document.body.appendChild(grip);
    $(".ai-out-go").onclick = () => window.dornaAccount?.settings("ai");
    setEnabled();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount); else mount();

  // "Ask Dorna AI" on a message card (messages.js): the chat opens with the
  // message and the page in context, and the assistant looks into it
  const LEVEL_WORD = { bad: "Error", warn: "Warning", info: "Notice", ok: "Done" };
  async function ask(m) {
    if (!enabled || !m) return;
    setOpen(true);
    const word = (LEVEL_WORD[m.level] || "message").toLowerCase();
    const what = [m.label && m.label.toLowerCase() !== word ? `(${m.label})` : "",
                  [m.title, m.text].filter(Boolean).join(" — ")].filter(Boolean).join(" ");
    const text = `Help me with this ${word}${what ? ": " + what : ""}`;
    const message = { level: m.level, label: m.label || "", title: m.title || "", text: m.text || "" };
    if (busy || outOfCredits) { input.value = text; input.focus(); return; }
    if (!loaded) { try { await loadSession(); } catch (_) {} }
    if (busy) { input.value = text; input.focus(); return; }
    send(text, { message });
  }
  window.addEventListener("ask-ai", (e) => ask(e.detail));

  window.aiChat = { open: () => setOpen(true), close: () => setOpen(false), send, ask, attach: addFiles, get sid() { return sid; }, get busy() { return busy; } };
})();
