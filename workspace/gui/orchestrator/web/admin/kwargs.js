// kwargs.js — Shared kwargs form renderer and reader.
import { openFileBrowser } from "./files.js";
import { drawSteps, stepsOf } from "./steps.js";

const _resetSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>`;
const _lockSvg  = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>`;

// ── a launched run's parameters: the record ──────────────────────────
// Once launched, Parameters shows what the run was STARTED with — the
// orchestrator's run_kwargs, taken at Start — and says so in the header
// of whatever surface shows it. Before the first Start the run has no
// record yet; the values set for this launch are what it will get.
export function frozenValues(launchConfig) {
  return launchConfig?.run_kwargs || launchConfig?.kwargs_values || {};
}

export function recordChip(launchConfig) {
  const t = launchConfig?.run_started;
  let when = "not started yet";
  if (t) {
    when = `as started <b>${DornaTime.clock(t)}</b>`;   // vendor/time.js
  }
  return `<span class="pill kw-record">${_lockSvg}<span>Read-only · ${when}</span></span>`;
}

// ── the scene, read-only, for every project screen ───────────────────
// ``api.scene`` on all three hosts (setup, Replan view, pendant screen):
// the project's DECLARED scene — launch.yaml's scene files rendered and
// merged by workspace/scene.py, the reader the run builds from — so a
// screen reads scene facts (a pump's stroke, a rack's size) instead of
// typing a copy that can drift. Frozen: a screen reads it, never edits
// it. ``null`` when the scene cannot be read (the run could not build
// either); the reason goes to the console, and a screen that needs a
// fact says it is unavailable rather than guessing.
function _deepFreeze(o) {
  if (o && typeof o === "object" && !Object.isFrozen(o)) {
    Object.freeze(o);
    for (const v of Object.values(o)) _deepFreeze(v);
  }
  return o;
}
// Screens that open together share one request.
const _sceneAsk = new Map();
export function loadScene(wsName) {
  if (!_sceneAsk.has(wsName)) _sceneAsk.set(wsName, _fetchScene(wsName).finally(() => _sceneAsk.delete(wsName)));
  return _sceneAsk.get(wsName);
}
async function _fetchScene(wsName) {
  try {
    const r = await fetch(`/orchestrator/api/workspace/${encodeURIComponent(wsName)}/scene`);
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || r.statusText);
    return _deepFreeze(j.scene || {});
  } catch (err) {
    console.error(`api.scene: ${wsName}'s scene could not be read —`, err);
    return null;
  }
}

// ── the project's own run-setup screen (``setup:``) ──────────────────
//
// Same hosting contract as the pendant screen (hmi-guide §4b) with one
// addition: this one produces VALUES, so it also answers value() and
// may answer validate().
//
//   HTML shape  — data-field="key" on an input/select/checkbox
//                 (a JS screen marks its inputs the same way: that is how
//                 the platform finds the one to point at, pointAt below)
//   JS shape    — export default {css, mount(root, api), value(), validate()}
//                 and, for a setup in steps, steps, show(key), ready(key)?
//   api         — {schema, values, frozen, scene, theme, onTheme, save, changed}
//
// Served by the ORCHESTRATOR (same-origin), because Parameters is used
// before launch, when the runtime server is not up yet.

function readBoundFields(root) {
  // HTML shape: collect [data-field] inputs. A project that needs more
  // than plain fields uses the JS shape and returns value() itself.
  const out = {};
  for (const el of root.querySelectorAll("[data-field]")) {
    const key = el.dataset.field;
    if (!key) continue;
    if (el.type === "checkbox") out[key] = el.checked;
    else if (el.type === "number") out[key] = el.value === "" ? null : Number(el.value);
    else out[key] = el.value === "" ? null : el.value;
  }
  return out;
}

// ── a project's own screen, mounted in a shadow root ─────────────────
// One hosting rule for every browser-only screen a project declares in
// launch.yaml (``setup:``, ``replan:``): ``spec`` from the orchestrator
// (workspace_info.screen_spec), files served same-origin under
// ``base``. The JS shape is ``export default {css, mount(root, api), …}``;
// the HTML shape is plain markup. Returns the module (JS shape) or null.
// Throws when the screen fails to load — the caller decides the fallback.
export async function mountScreen(holder, spec, base, api) {
  const shadow = holder.shadowRoot || holder.attachShadow({ mode: "open" });
  shadow.innerHTML = "";
  if (spec.css) {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = base + spec.css;
    shadow.appendChild(link);
  }
  if (spec.kind === "js") {
    const mod = await import(/* webpackIgnore: true */ base + spec.src);
    const def = mod.default || mod;
    if (def.css) {
      const st = document.createElement("style");
      st.textContent = def.css;
      shadow.appendChild(st);
    }
    if (typeof def.mount === "function") await def.mount(shadow, api);
    return def;
  }
  const res = await fetch(base + spec.src);
  const wrap = document.createElement("div");
  wrap.innerHTML = await res.text();
  shadow.appendChild(wrap);
  return null;
}

// A setup screen's api.save: one text file into the project's Uploads.
// Resolves {ok, name} on success, {ok: false, exists: true, name} when a
// file of that name is there and overwrite was not asked for, or
// {ok: false, error}. Never throws.
async function saveToUploads(wsName, name, text, { overwrite = false } = {}) {
  const file = String(name || "").split(/[\\/]/).pop().trim();
  if (!file || file.startsWith(".")) return { ok: false, error: "a file name is required" };
  const base = `/orchestrator/api/workspace/${encodeURIComponent(wsName)}/files/${encodeURIComponent("@uploads")}`;
  const tok = (localStorage.getItem("orch_token") || "").trim();
  const headers = tok ? { "X-Orch-Token": tok } : {};
  try {
    if (!overwrite) {
      const probe = await fetch(`${base}?${new URLSearchParams({ path: file, download: "1" })}`,
                                { cache: "no-store", headers });
      if (probe.ok) return { ok: false, exists: true, name: file };
    }
    const r = await fetch(`${base}/upload?${new URLSearchParams({ path: "", name: file })}`,
                          { method: "PUT", body: String(text ?? ""), headers });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) return { ok: false, error: j.error || `save failed (${r.status})` };
    return { ok: true, name: file };
  } catch (err) {
    return { ok: false, error: err.message || String(err) };
  }
}

// A setup in steps (the Replan view's rule): the screen lists them
// (``steps``: [{key, title}]), draws one (``show(key)``) and may say when
// one is complete (``ready(key)``); the platform draws the bar. Every step
// can be opened at any time. One gets its check once the operator has been
// on it and it is ready. ``api.changed()`` re-reads both.
function drawSetupSteps(container) {
  const host = container._setupHost, bar = container._stepBar, mod = host && host.module;
  const steps = stepsOf(mod);
  if (!steps.length) { drawSteps(bar, [], "", null); return; }
  const cur = steps.some(x => x.key === host.step) ? host.step : steps[0].key;
  if (host.step !== cur) {
    host.step = cur;
    host.seen.add(cur);
    try { mod.show(cur); } catch (err) { console.error("setup show() raised:", err); }
  }
  const ready = (key) => {
    if (typeof mod.ready !== "function") return true;
    try { return !!mod.ready(key); } catch (err) { console.error("setup ready() raised:", err); return false; }
  };
  drawSteps(bar, steps.map(x => ({ ...x, done: host.seen.has(x.key) && ready(x.key), open: true })), cur,
            (key) => goSetupStep(container, key));
}

function goSetupStep(container, key) {
  const host = container._setupHost;
  host.step = key;
  host.seen.add(key);
  try { host.module.show(key); } catch (err) { console.error("setup show() raised:", err); }
  container.parentElement.scrollTop = 0;
  drawSetupSteps(container);
}

async function mountProjectSetup(container, schema, values, frozen, wsName) {
  const spec = schema._setup || {};
  const base = `/orchestrator/api/workspace/${encodeURIComponent(wsName)}/setup/`;
  const holder = document.createElement("div");
  holder.className = "kw-project-setup";
  container.appendChild(holder);
  const shadow = holder.attachShadow({ mode: "open" });
  // Fields the screen does not draw keep their declared default (or the
  // value saved from the last run) — a project screen is free to cover
  // only the parameters it cares about.
  const baseValues = {};
  for (const [k, spec] of Object.entries(schema || {})) {
    if (k.startsWith("_") || !spec || typeof spec !== "object") continue;
    if (spec.default !== undefined) baseValues[k] = spec.default;
    if (values?.[k] !== undefined) baseValues[k] = values[k];
  }
  const host = { shadow, module: null, base: baseValues, step: null, seen: new Set() };
  container._setupHost = host;

  try {
    const scene = await loadScene(wsName);
    const api = {
      scene,
      get schema() {
        const s = {};
        for (const [k, v] of Object.entries(schema || {})) {
          if (!k.startsWith("_")) s[k] = v;
        }
        return s;
      },
      get values() { return { ...(values || {}) }; },
      frozen: !!frozen,
      get theme() { return document.documentElement.getAttribute("data-theme") || "dark"; },
      onTheme(cb) { (host.themeCbs ||= []).push(cb); },
      // Save a parameter file into the project's Uploads folder — the
      // counterpart of Parameters › Open, which reads from there. The
      // screen owns the file's content and name; the platform owns where
      // it lands. Refuses to overwrite unless asked: an existing name
      // resolves to {ok: false, exists: true} so the screen can ask the
      // operator. Same route and folder as Files › Uploads › Upload.
      save: (name, text, opts) => saveToUploads(wsName, name, text, opts),
      // A setup in steps: its steps, or what ready() answers, changed.
      changed() { if (host.module && container._setupHost === host) drawSetupSteps(container); },
    };
    host.module = await mountScreen(holder, spec, base, api);
    host.ready = true;
    if (container._setupHost === host) drawSetupSteps(container);
    if (spec.kind !== "js") {
      // Seed declared fields from current values / schema defaults.
      for (const el of shadow.querySelectorAll("[data-field]")) {
        const key = el.dataset.field;
        const v = values?.[key] !== undefined ? values[key] : schema?.[key]?.default;
        if (v === undefined || v === null) continue;
        if (el.type === "checkbox") el.checked = !!v; else el.value = v;
      }
      if (frozen) {
        for (const el of shadow.querySelectorAll("input,select,textarea,button")) {
          el.disabled = true;
        }
      }
    }
  } catch (err) {
    console.error("project setup screen failed to load:", err);
    container._setupHost = null;
    shadow.innerHTML = "";
    const note = document.createElement("div");
    note.style.cssText = "padding:16px;color:var(--muted);font:14px var(--font,system-ui)";
    note.textContent = "This project's parameters screen failed to load — see the "
                     + "console. Launch is blocked until it loads.";
    shadow.appendChild(note);
  }
}

// Theme toggle reaches a setup screen that draws.
new MutationObserver(() => {
  const t = document.documentElement.getAttribute("data-theme") || "dark";
  document.querySelectorAll(".kwargs-form").forEach(c => {
    for (const cb of (c._setupHost && c._setupHost.themeCbs) || []) {
      try { cb(t); } catch (_) {}
    }
  });
}).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

export function renderKwargsForm(container, schema, values, frozen = false, wsName = "") {
  // Render-signature cache. Reopening the modal with identical
  // params (most common case) is a no-op now instead of tearing
  // down and rebuilding the whole form + re-attaching listeners.
  // If any input changes (new value from server, frozen flip, etc.)
  // the signature differs and we fall through to the full rebuild.
  const sig = JSON.stringify({ schema, values, frozen, wsName });
  if (container._kwargsSig === sig) return;
  container._kwargsSig = sig;
  container.innerHTML = "";
  drawSteps(container._stepBar, [], "", null);
  // A project that ships its own run-setup screen (``setup:``) draws
  // the whole body; the platform keeps the modal chrome, the Start /
  // Launch buttons and schema validation. The generic form below is
  // for everyone else.
  container._setupHost = null;
  // Frozen reads as a filled-in record, not greyed-out controls
  // (style.css .kw-frozen); the surface's header says "Read-only"
  // (recordChip), so the form carries no banner of its own.
  container.classList.toggle("kw-frozen", !!frozen);
  if (schema && schema._setup) {
    mountProjectSetup(container, schema, values, frozen, wsName);
    return;
  }
  // ``_layout`` is a LAYOUT HINT, not a field: a list of rows, each a
  // list of field keys rendered side by side. Everything not named in
  // it falls through to a stacked row, in declaration order.
  //   _layout: [{row: [tubes, print_label]}]
  const layout = (schema && schema._layout) || null;
  // Underscore keys are reserved for hints, never fields.
  const keys = Object.keys(schema || {}).filter(k => !k.startsWith("_"));
  if (!keys.length) {
    container.innerHTML = `<div class="kwargs-empty">No parameters defined in launch.yaml</div>`;
    return;
  }

  // Build the row scaffold declared by _layout; every field lands in
  // its row's column, or in the stacked flow when unlisted.
  const slotFor = {};
  if (Array.isArray(layout)) {
    layout.forEach(entry => {
      // ── row: fields side by side ──────────────────────────────────
      const rowKeys = Array.isArray(entry) ? entry : (entry && entry.row) || [];
      if (!rowKeys.length) return;
      const row = document.createElement("div");
      row.className = "kw-row";
      rowKeys.forEach(k => {
        const col = document.createElement("div");
        col.className = "kw-col";
        row.appendChild(col);
        slotFor[k] = col;
      });
      container.appendChild(row);
    });
  }
  const hostFor = (key) => slotFor[key] || container;

  keys.forEach(key => {
    const spec = schema[key];
    // No declared type (a BARE schema entry — just a default): infer
    // the widget from the default's own type. bool → toggle, number →
    // number input, list/map → JSON textarea, else text.
    const type = (spec.type || (
      typeof spec.default === "boolean" ? "bool"
      : typeof spec.default === "number" ? (Number.isInteger(spec.default) ? "int" : "float")
      : (spec.default !== null && typeof spec.default === "object") ? "textarea"
      : "str")).toLowerCase();
    const label = spec.label || key;
    const optional = spec.optional || false;
    const hint = spec.hint || "";
    const defaultVal = spec.default;
    const val = values?.[key] !== undefined ? values[key] : defaultVal;

    const field = document.createElement("div");
    field.className = "kw-field";

    // Label row
    const labelRow = document.createElement("div");
    labelRow.className = "kw-label-row";
    const lbl = document.createElement("span");
    lbl.className = "kw-label";
    lbl.textContent = label;
    labelRow.appendChild(lbl);
    if (optional) {
      const sp = document.createElement("span");
      sp.className = "kw-optional";
      sp.textContent = "(optional)";
      labelRow.appendChild(sp);
    }
    field.appendChild(labelRow);

    // Input row (input + reset button)
    const inputRow = document.createElement("div");
    inputRow.className = "kw-input-row";

    if (type === "file") {
      const fileWrap = document.createElement("div");
      fileWrap.className = "kw-file-wrap";

      const fileLabel = document.createElement("span");
      fileLabel.className = "kw-file-label";
      const currentFile = (val && typeof val === "string") ? val.split("/").pop() : "";
      fileLabel.textContent = currentFile || "No file selected";
      fileLabel.title = val || "";
      fileWrap.appendChild(fileLabel);

      if (!frozen) {
        const fileInput = document.createElement("input");
        fileInput.type = "file";
        fileInput.style.display = "none";
        if (spec.accept) fileInput.accept = spec.accept;

        const chooseBtn = document.createElement("button");
        chooseBtn.title = "Upload a file from this computer";
        chooseBtn.className = "btn btn-sm";
        chooseBtn.textContent = currentFile ? "Replace" : "Upload";
        chooseBtn.addEventListener("click", () => fileInput.click());

        fileInput.addEventListener("change", async () => {
          if (!fileInput.files.length) return;
          chooseBtn.disabled = true;
          chooseBtn.textContent = "Uploading…";
          try {
            const fd = new FormData();
            fd.append("file", fileInput.files[0]);
            const resp = await fetch(`/orchestrator/api/workspace/${encodeURIComponent(wsName)}/upload/${encodeURIComponent(key)}`, {
              method: "POST",
              body: fd,
            });
            if (!resp.ok) throw new Error((await resp.json()).error || "Upload failed");
            const result = await resp.json();
            fileLabel.textContent = result.filename;
            fileLabel.title = result.path;
            fileWrap.dataset.kwValue = result.path;
            chooseBtn.textContent = "Replace";
          } catch (err) {
            fileLabel.textContent = "Upload failed";
            chooseBtn.textContent = currentFile ? "Replace" : "Upload";
          } finally {
            chooseBtn.disabled = false;
          }
        });

        // Browse the project's own uploads folder instead of the
        // operator's laptop: the file they uploaded last run is
        // already there, which is the whole point of the uploads folder
        // (launch.yaml uploads:).
        const browseBtn = document.createElement("button");
        browseBtn.className = "btn btn-sm kw-browse";
        browseBtn.textContent = "Open";
        browseBtn.title = "Browse files already on the bench";
        browseBtn.addEventListener("click", async () => {
          const label = spec.label || key;
          const picked = await openFileBrowser({
            wsName, root: "@uploads", mode: "pick",
            accept: spec.accept || "",
            title: `Choose a file for ${label}`,
            purpose: `The file this run uses for <b>${label}</b>.`,
            pickLabel: `Use for ${label}`,
            toast: (m, k) => (window.__toast ? window.__toast(m, k) : undefined),
          });
          if (!picked) return;
          fileLabel.textContent = picked.name;
          fileLabel.title = picked.abs || picked.path;
          fileWrap.dataset.kwValue = picked.abs || picked.path;
          chooseBtn.textContent = "Replace";
        });

        fileWrap.appendChild(fileInput);
        fileWrap.appendChild(chooseBtn);
        fileWrap.appendChild(browseBtn);
      }

      fileWrap.dataset.kwKey = key;
      fileWrap.dataset.kwType = "file";
      fileWrap.dataset.kwValue = val || "";
      inputRow.appendChild(fileWrap);
      field.appendChild(inputRow);
      if (hint) {
        const h = document.createElement("div");
        h.className = "kw-hint";
        h.textContent = hint;
        field.appendChild(h);
      }
      hostFor(key).appendChild(field);
      return;
    }

    let input;
    if (type === "bool") {
      // Touch toggle, not a bare checkbox — operator surfaces need a
      // 44px target and unambiguous on/off (design-system §8/§10).
      input = document.createElement("input");
      input.type = "checkbox";
      input.checked = val === true || val === "true";
      input.dataset.kwKey = key;
      input.dataset.kwType = "bool";
      input.className = "kw-checkbox kw-switch";
      if (frozen) input.disabled = true;
      const sw = document.createElement("label");
      sw.className = "kw-switch-wrap";
      sw.appendChild(input);
      const track = document.createElement("span");
      track.className = "kw-switch-track";
      sw.appendChild(track);
      inputRow.appendChild(sw);
      field.appendChild(inputRow);
      if (hint) {
        const h = document.createElement("div");
        h.className = "kw-hint";
        h.textContent = hint;
        field.appendChild(h);
      }
      hostFor(key).appendChild(field);
      return;
    } else if (type === "textarea") {
      input = document.createElement("textarea");
      input.className = "input";
      input.rows = spec.rows || 4;
      input.value = (val === null || val === undefined) ? "" : (typeof val === "string" ? val : JSON.stringify(val, null, 2));
      input.placeholder = spec.placeholder || (optional ? "empty = null" : "");
      input.dataset.kwKey = key;
      input.dataset.kwType = "textarea";
      input.className += " kw-textarea";
      if (frozen) input.readOnly = true;
    } else if (type === "choice" && Array.isArray(spec.options)) {
      input = document.createElement("select");
      input.className = "input";
      spec.options.forEach(opt => {
        const o = document.createElement("option");
        o.value = opt;
        o.textContent = opt;
        if (String(opt) === String(val)) o.selected = true;
        input.appendChild(o);
      });
      input.dataset.kwKey = key;
      input.dataset.kwType = "choice";
      if (frozen) input.disabled = true;
    } else {
      input = document.createElement("input");
      input.className = "input";
      input.type = (type === "int" || type === "float") ? "number" : "text";
      if (type === "int") input.step = "1";
      if (type === "float") input.step = "any";
      if (spec.min !== undefined && spec.min !== null) input.min = spec.min;
      if (spec.max !== undefined && spec.max !== null) input.max = spec.max;
      input.value = (val === null || val === undefined) ? "" : val;
      input.placeholder = spec.placeholder || (optional ? "empty = null" : "");
      input.dataset.kwKey = key;
      input.dataset.kwType = type;
      if (frozen) input.readOnly = true;
    }
    inputRow.appendChild(input);

    // Per-field reset button
    if (!frozen) {
      const rst = document.createElement("button");
      rst.className = "kw-reset";
      rst.title = `Reset to default (${defaultVal === null ? "null" : defaultVal})`;
      rst.innerHTML = _resetSvg;
      rst.addEventListener("click", () => {
        if (type === "bool") {
          input.checked = defaultVal === true || defaultVal === "true";
        } else if (type === "choice") {
          input.value = defaultVal !== null && defaultVal !== undefined ? String(defaultVal) : "";
        } else if (type === "textarea") {
          input.value = (defaultVal === null || defaultVal === undefined) ? "" : (typeof defaultVal === "string" ? defaultVal : JSON.stringify(defaultVal, null, 2));
        } else {
          input.value = (defaultVal === null || defaultVal === undefined) ? "" : defaultVal;
        }
      });
      inputRow.appendChild(rst);
    }

    field.appendChild(inputRow);

    // Hint text
    if (hint) {
      const h = document.createElement("div");
      h.className = "kw-hint";
      h.textContent = hint;
      field.appendChild(h);
    }

    hostFor(key).appendChild(field);
  });
}

// What is wrong with one value, by its schema: null, or {message} for the
// top bar (it names the parameter) and {hint} for the bubble on its box.
function valueError(key, spec, v) {
  const name = spec.label || key;
  const empty = v === undefined || v === null || v === "" ||
                (typeof v === "object" && !Object.keys(v).length);
  if (empty) return spec.optional ? null : { key, message: `${name} is required`, hint: "Please fill out this field." };
  const t = (spec.type || "").toLowerCase();
  if ((t !== "int" && t !== "float") || typeof v !== "number") return null;
  const bad = (what) => ({ key, message: `${name} must be ${what}`, hint: `Must be ${what}.` });
  if (spec.min !== undefined && spec.min !== null && v < spec.min) return bad(`${spec.min} or more`);
  if (spec.max !== undefined && spec.max !== null && v > spec.max) return bad(`${spec.max} or less`);
  return null;
}

// The errors that hold Set & Launch, first one first: [{message, hint?,
// key?, field?, step?}]. The schema is the contract, whoever draws the
// inputs. A project screen adds its own: validate() returns a sentence, or
// {message, field, step} to have the platform point at the box.
export function validateKwargsForm(container, schema) {
  const host = container._setupHost;
  if (schema && schema._setup && !(host && host.ready))
    return [{ level: "bad", message: "The parameters screen hasn't loaded: nothing can be launched from it" }];
  const values = readKwargsForm(container);
  const errors = [];
  for (const [key, spec] of Object.entries(schema || {})) {
    if (key.startsWith("_") || !spec || typeof spec !== "object") continue;
    let err = null;
    if (host) err = valueError(key, spec, values[key]);
    else {
      // The platform's own form: a file, a switch, a choice and a text
      // area are taken as they are.
      const type = container.querySelector(`[data-kw-key="${CSS.escape(key)}"]`)?.dataset.kwType;
      if (type === "int" && values[key] !== null && !Number.isInteger(values[key]))
        err = { key, message: `${spec.label || key} must be a whole number`, hint: "Must be a whole number." };
      else if (type === "int" || type === "float" || type === "str")
        err = valueError(key, { ...spec, type }, values[key]);
    }
    if (err) errors.push(err);
  }
  if (host && host.module && typeof host.module.validate === "function") {
    try {
      const own = host.module.validate();
      // The screen's own sentence LEADS: it names the cause in the
      // operator's terms ("No samples loaded"), where a schema line
      // names a derived field ("batch_size must be 1 or more").
      if (own) errors.unshift(typeof own === "string" ? { message: own } : own);
    } catch (err) { console.error("setup validate() threw:", err); }
  }
  return errors;
}

// Point at the box an error is about: its step opened, scrolled to,
// focused, and the browser's own hint bubble on it. False when the screen
// draws no box for it: the caller then says it in words.
export function pointAt(container, err) {
  const host = container._setupHost;
  const name = err.field || err.key;
  if (host && err.step && err.step !== host.step) goSetupStep(container, err.step);
  if (!name) return false;
  const el = (host ? host.shadow : container)
    .querySelector(`[${host ? "data-field" : "data-kw-key"}="${CSS.escape(name)}"]`);
  if (!el || !el.willValidate || !el.getClientRects().length) return false;
  el.setCustomValidity(err.hint || err.message);
  el.addEventListener("input", () => el.setCustomValidity(""), { once: true });
  el.scrollIntoView({ block: "center" });
  el.reportValidity();
  return true;
}

/**
 * Load values from a YAML/JSON file into the kwargs form.
 * Only fills fields that exist in the form — everything else is ignored.
 * Returns a Promise that resolves when done.
 */
/**
 * Hand one file's text to whatever is actually showing.
 *
 * A project that declares a setup screen REPLACES the generic field
 * list, so filling `[data-kw-key]` elements fills nothing — bna's
 * manifest lives inside its screen, not in a kwargs field. A screen
 * may therefore export ``load(text, filename)`` and take the file
 * itself; it returns a message, a count, or a boolean, and whatever it
 * returns is what the operator is told (project-guide §3).
 *
 * Without a screen this is the plain parameter-file path.
 */
async function deliverFile(container, text, filename) {
  const host = container._setupHost;
  const take = host && host.module && host.module.load;
  if (typeof take === "function") {
    const r = await take.call(host.module, text, filename);
    if (typeof r === "string") return { ok: true, msg: r };
    if (typeof r === "number") return { ok: r > 0, msg: null, filled: r };
    if (r === false) return { ok: false, msg: `${filename} was not accepted` };
    return { ok: true, msg: `Loaded ${filename}` };
  }
  const filled = applyKwargsText(container, text, filename);
  return {
    ok: filled > 0,
    filled,
    msg: filled
      ? `Loaded ${filled} parameter${filled > 1 ? "s" : ""} from ${filename}`
      : `${filename} set no parameters — it holds no keys this screen has. `
        + `A parameter file is yaml or json of name: value.`,
  };
}

// The file types Upload and Open offer. A screen that takes the file itself
// says which (`accept: ".csv"`); one that doesn't say gets every file.
function fileTypes(container) {
  const module = container._setupHost && container._setupHost.module;
  return module && typeof module.load === "function" ? module.accept || "" : ".yaml,.yml,.json";
}

/**
 * Apply one YAML/JSON parameter file's text to the form. Shared by both
 * ways in: a file off the operator's laptop, and a file already on the
 * bench in the project's uploads folder. Returns how many fields filled.
 */
export function applyKwargsText(container, text, filename) {
  let data;
  if (filename.endsWith(".json")) {
    data = JSON.parse(text);
  } else {
    data = {};
    for (const line of text.split("\n")) {
      const m = line.match(/^\s*([a-zA-Z_]\w*)\s*:\s*(.+?)\s*$/);
      if (m) {
        let val = m[2].replace(/^["']|["']$/g, "");
        if (val === "true") val = true;
        else if (val === "false") val = false;
        else if (val !== "" && !isNaN(Number(val))) val = Number(val);
        data[m[1]] = val;
      }
    }
  }
  let filled = 0;
  container.querySelectorAll("[data-kw-key]").forEach(el => {
    const key = el.dataset.kwKey;
    if (!(key in data)) return;
    const val = data[key];
    const type = el.dataset.kwType;
    if (type === "bool") {
      el.checked = val === true || val === "true";
    } else if (type === "file") {
      // skip file fields — a path in a preset is not a file
    } else {
      el.value = (val === null || val === undefined) ? "" : val;
    }
    filled++;
  });
  return filled;
}

/**
 * Load a parameter file that already lives on the bench, picked from
 * the project's uploads folder (launch.yaml uploads:) or any of its
 * tabs — the counterpart to loadKwargsFromFile, which reaches for the
 * operator's own machine.
 */
export async function loadKwargsFromBench(container, wsName, toastFn) {
  const picked = await openFileBrowser({
    wsName, root: "@uploads", mode: "pick", accept: fileTypes(container),
    title: "Open a parameter file",
    purpose: "Its values fill the parameters on this screen — it does "
           + "not start a run, and fields it does not mention are left alone.",
    pickLabel: "Load parameters",
    toast: toastFn,
  });
  if (!picked) return false;
  try {
    // Read it back through the folder it was picked in — the Uploads
    // alias, or the tab the operator switched to. This used to name a
    // ``data`` folder key no project has had since folders: tabs got
    // their own keys: "unknown folder" on every Load (bna, 2026-10-09).
    const root = picked.root || "@uploads";
    const url = `/orchestrator/api/workspace/${encodeURIComponent(wsName)}` +
                `/files/${encodeURIComponent(root)}?path=${encodeURIComponent(picked.path)}&download=1`;
    const resp = await fetch(url);
    if (!resp.ok) throw new Error("could not read the file");
    const r = await deliverFile(container, await resp.text(), picked.name);
    if (toastFn && r.msg) toastFn(r.msg, r.ok ? "ok" : "warn");
    return r.ok;
  } catch (err) {
    if (toastFn) toastFn(`Failed to read ${picked.name}: ${err.message}`, "bad");
    return false;
  }
}

export function loadKwargsFromFile(container, toastFn) {
  return new Promise((resolve) => {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = fileTypes(container);
    input.style.display = "none";
    document.body.appendChild(input);

    input.addEventListener("change", async () => {
      const file = input.files[0];
      input.remove();
      if (!file) { resolve(false); return; }
      try {
        const r = await deliverFile(container, await file.text(), file.name);
        if (toastFn && r.msg) toastFn(r.msg, r.ok ? "ok" : "warn");
        resolve(r.ok);
      } catch (err) {
        if (toastFn) toastFn(`Failed to read ${file.name}: ${err.message}`, "bad");
        resolve(false);
      }
    });

    input.click();
  });
}

export function readKwargsForm(container) {
  // A project screen owns its own state; ask it for the values.
  const host = container._setupHost;
  if (host) {
    try {
      const v = host.module && typeof host.module.value === "function"
        ? host.module.value()
        : readBoundFields(host.shadow);
      // Screen wins per key — a key it returns as {} or [] means the
      // operator emptied it, not "fall back to the default".
      return { ...(host.base || {}), ...((v && typeof v === "object") ? v : {}) };
    } catch (err) {
      console.error("setup value() threw:", err);
      return {};
    }
  }
  const kwargs = {};
  container.querySelectorAll("[data-kw-key]").forEach(el => {
    const key = el.dataset.kwKey;
    const type = el.dataset.kwType;
    if (type === "file") {
      kwargs[key] = el.dataset.kwValue || null;
      return;
    } else if (type === "bool") {
      kwargs[key] = el.checked;
    } else if (type === "int") {
      kwargs[key] = el.value === "" ? null : Number(el.value);
    } else if (type === "float") {
      kwargs[key] = el.value === "" ? null : Number(el.value);
    } else if (type === "textarea") {
      if (el.value === "") { kwargs[key] = null; }
      else { try { kwargs[key] = JSON.parse(el.value); } catch { kwargs[key] = el.value; } }
    } else {
      kwargs[key] = el.value === "" ? null : el.value;
    }
  });
  return kwargs;
}
