// hmi/setup.js — <PROJECT> run setup.
//
// The shape every project's Parameters page starts from (hmi-kit-guide
// §3.1): what stands on the bench, then the settings, then what only a
// person can check. Copy into the project's hmi/ folder, declare it in
// launch.yaml (`setup: hmi/setup.js`), and replace the three steps'
// content: the racks, the settings and the checks are examples.
//
// The platform draws the step bar, the buttons and the hint on a field
// that is wrong; this file draws the steps and answers for the values.
// The kwargs it returns are declared in hmi/default.j2:
//
//   batch_size: {type: int, default: 28, min: 1, max: 28}
//   positions: []          # the loaded ones, in run order (empty: the first batch_size)
//   volume_ml: 1.0
//   mixing: "normal"

import { kitCss, wellCss, esc, rackOrder, slotIndex, bindToggles,
         fieldHtml, choiceHtml, checkHtml } from "/orchestrator/hmi-kit/kit.js";

// The rack, as actions.py indexes it: row-major, letter * 7 + number.
const LETTERS = "ABCD", N = 7, CELL = 46;
const nameOf = (i) => LETTERS[Math.floor(i / N)] + ((i % N) + 1);

const MIXING = [
  { value: "off",    label: "Off",    hint: "The tubes are not mixed" },
  { value: "normal", label: "Normal", hint: "30 seconds on the shaker" },
  { value: "long",   label: "Long",   hint: "2 minutes on the shaker" },
];

// What nothing on the bench can verify. Ticked for every run, never saved.
const CHECKS = [
  { key: "rack_ok",  text: "The rack matches the drawing", note: "every blue position holds a full, uncapped tube" },
  { key: "waste_ok", text: "The waste container has room", note: "a full run adds about 30 mL" },
];

// Identity colours are the project's own printed chart's, or none.
const CSS = kitCss + wellCss({}) + `
.hmi .rack { grid-template-columns:16px repeat(${LETTERS.length}, ${CELL}px); gap:6px; }
.hmi .well { width:${CELL}px; height:${CELL}px; font-size:var(--text-sm); }
.hmi .well.on { background:var(--accent); border-color:var(--accent); color:#fff; opacity:1; }
.hmi .well.toggle:not(.on) { border-style:dashed; color:var(--muted); }
.hmi .legend i.on { background:var(--accent); border-color:var(--accent); }
.hmi .legend i.free { border-style:dashed; border-color:var(--muted); }
`;

let api = null, box = null, st = null;

// ── 1 · Bench: the rack as the operator sees it; a click loads a position
function benchHtml() {
  const { cols, rows } = rackOrder(LETTERS, N);
  const wells = `<div class="ax"></div>` + cols.map(L => `<div class="ax">${L}</div>`).join("")
    + rows.map(R => `<div class="ax">${R}</div>` + cols.map(L => {
      const i = slotIndex(LETTERS, N, L, R), on = st.loaded.has(i);
      return `<div class="well toggle${on ? " on" : ""}" data-i="${i}" title="${nameOf(i)} — ${on ? "loaded" : "empty"}">${nameOf(i)}</div>`;
    }).join("")).join("");
  return `<div class="card"><h4>Click the positions that are loaded</h4>
    <div class="bench">
      <div class="frame"><h5>Tube rack <span>${st.loaded.size} / ${LETTERS.length * N}</span></h5>
        <div class="rack">${wells}</div></div>
    </div>
    <div class="row" style="justify-content:center; margin-top:var(--space-4)">
      <button type="button" data-all style="flex:none">All loaded</button>
      <button type="button" data-none style="flex:none">All empty</button></div>
    <div class="legend across"><div><i class="on"></i>Loaded, runs</div><div><i class="free"></i>Empty</div></div>
  </div>`;
}

// ── 2 · Settings: one card per question, each with a good default
const settingsHtml = () => `<div class="stack">
  <div class="card"><h4>Dispense</h4>
    ${fieldHtml({ key: "volume_ml", label: "Volume", value: st.volume, unit: "mL", note: "into every tube · default 1 mL" })}</div>
  <div class="card"><h4>Mixing</h4><div class="inner">${choiceHtml("mixing", MIXING, st.mixing)}</div></div>
</div>`;

// ── 3 · Final checks
const checksHtml = () => `<div class="card"><h4>Before you launch</h4>
  <div class="checks">${CHECKS.map(c => checkHtml(c.key, c.text, c.note, st.ticks[c.key])).join("")}</div></div>`;

const DRAW = { bench: benchHtml, settings: settingsHtml, check: checksHtml };

function draw() {
  box.innerHTML = DRAW[st.step]();
  bindToggles(box.querySelector(".rack"), st.loaded, loadedChanged, () => api.frozen);
}
// The bench is not the one that was checked any more: its tick goes.
function loadedChanged() { st.ticks.rack_ok = false; draw(); api.changed(); }

const volumeOk = () => st.volume >= 0.1 && st.volume <= 5;

export default {
  css: CSS,
  steps: [
    { key: "bench",    title: "Bench" },
    { key: "settings", title: "Settings" },
    { key: "check",    title: "Final checks" },
  ],

  mount(root, a) {
    api = a;
    const v = (k) => api.values[k] !== undefined ? api.values[k] : api.schema[k] && api.schema[k].default;
    st = {
      step: "bench",
      loaded: new Set(v("positions") || []),
      volume: v("volume_ml") ?? 1,
      mixing: v("mixing") || "normal",
      // a launched run could not have been set without them
      ticks: Object.fromEntries(CHECKS.map(c => [c.key, !!api.frozen])),
    };
    box = document.createElement("div");
    box.className = "hmi";
    box.dataset.frozen = api.frozen ? "1" : "0";
    root.appendChild(box);                       // append: the platform's styles are in root already
    // Typing keeps its box: only a click that changes the drawing redraws.
    box.addEventListener("input", (e) => {
      const f = e.target.dataset.field;
      if (f === "volume_ml") st.volume = e.target.value === "" ? null : Number(e.target.value);
      else if (f in st.ticks) st.ticks[f] = e.target.checked;
      api.changed();
    });
    box.addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b || api.frozen) return;
      if (b.dataset.choice) { st[b.dataset.choice] = b.dataset.value; draw(); }
      else if ("all" in b.dataset) { st.loaded = new Set(Array(LETTERS.length * N).keys()); loadedChanged(); }
      else if ("none" in b.dataset) { st.loaded = new Set(); loadedChanged(); }
    });
  },

  show(key) { st.step = key; draw(); },

  ready(key) {
    if (key === "bench") return st.loaded.size > 0;
    if (key === "settings") return volumeOk();
    return CHECKS.every(c => st.ticks[c.key]);
  },

  value() {
    const positions = [...st.loaded].sort((x, y) => x - y);
    return { positions, batch_size: positions.length || 1, volume_ml: st.volume, mixing: st.mixing };
  },

  // The first thing that holds the launch: what to say, the step it is on,
  // and the input to point at when there is one.
  validate() {
    if (!st.loaded.size) return { step: "bench", message: "No tubes loaded: click the positions that are loaded" };
    if (!volumeOk()) return { step: "settings", field: "volume_ml", message: "From 0.1 to 5 mL." };
    const c = CHECKS.find(x => !st.ticks[x.key]);
    return c ? { step: "check", field: c.key, message: "Check this on the bench, then tick it." } : "";
  },
};
