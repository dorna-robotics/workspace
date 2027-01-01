// hmi-kit/kit.js — the shared look of every project HMI.
//
// bna and calibration each carry a setup screen with the same design
// language: token-driven colors, terse uppercase card titles, compact
// tables with monospace numerics, the three-tone message boxes, chart
// identity colors on circular wells. This module IS that language, so a
// new project imports it instead of copying it:
//
//   import { kitCss, wellCss, esc, mL, fmtC, toPpb,
//            rackOrder, slotIndex, bindToggles, runList,
//            fieldHtml, choiceHtml, checkHtml } from "/orchestrator/hmi-kit/kit.js";
//
// The absolute path works because the orchestrator serves a project's
// setup module same-origin (ProjectScreenFileHandler) and this folder
// under /orchestrator/hmi-kit/ (the admin static route). NOTE: pendant
// modules are served by the RUNTIME server (a different origin), so a
// pendant cannot import this — see HMI_GUIDE.md §7 for what a pendant
// copies instead.
//
// The kit styles only the shadow root it is injected into, under a
// single `.hmi` host class — nothing here can leak into the admin page,
// and the admin page cannot break it.
//
// Read HMI_GUIDE.md (next to this file) before building a screen.

export const KIT_VERSION = 3;

// ── the palette contract ────────────────────────────────────────────────
// Never hard-code a color. The admin theme's custom properties inherit
// through the shadow boundary, so these are always live and always match
// the operator's light/dark choice:
//
//   --surface --surface2   backgrounds (page / inputs+buttons)
//   --border               hairlines
//   --accent               the one interactive highlight
//   --red --green --amber  bad / good / advisory
//
// The ONLY colors a project adds are its identity colors — the exact
// hues of its printed workflow chart's legend, declared as --c-<kind>
// on the .hmi host (see wellCss below). Identity colors do NOT invert
// with the theme; only the empty well does.

// ── shared component styles ─────────────────────────────────────────────
// Inject once into the screen's shadow root (the platform does this for
// you when it is part of the default export's `css`):
//
//   css: kitCss + wellCss({...}) + `/* project extras */`
export const kitCss = `
/* THE SAME VOCABULARY AS THE GENERIC FORM (admin/style.css .kwargs-form,
   vendor/base.css .btn / .input): a project's screen sits in the same
   modal as every other project's parameters and must read as one thing.
   Every size, radius and colour is the platform's token — no hex, no
   private scale. Wells and racks are the only shapes the form has not. */
.hmi { font-size:var(--text-md); line-height:1.5; }
.hmi * { box-sizing:border-box; }

/* cards — every section of the screen is one, the generic form's
   .kw-field: a white rounded panel with a hairline and a bold title,
   full width */
.hmi .card { background:var(--surface); border:1px solid var(--border2); border-radius:var(--radius-lg);
  padding:var(--space-5); }
.hmi .card > h4 { margin:0 0 var(--space-3); font-size:var(--text-lg);
  font-weight:700; letter-spacing:-0.1px; }
.hmi .stack { display:flex; flex-direction:column; gap:var(--space-5); }
.hmi .inner { display:flex; flex-direction:column; gap:var(--space-4); }
.hmi .cols { display:grid; grid-template-columns:minmax(0,1fr) 224px; gap:var(--space-5); align-items:start; }
/* nothing for the side column: the first takes the whole width */
.hmi .cols:has(> .stack:last-child:empty) { grid-template-columns:minmax(0,1fr); }
.hmi .cols > .stack:empty { display:none; }
@media (max-width:760px){ .hmi .cols { grid-template-columns:1fr; } }

/* field labels — tracked caps, muted: the form's hint voice */
.hmi label.lab { display:block; font-size:var(--text-xs); letter-spacing:.08em;
  text-transform:uppercase; color:var(--muted); margin-bottom:var(--space-2); font-weight:600; }
/* a hint under a value — the form's .kw-hint */
.hmi .hint { font-size:var(--text-md); color:var(--muted); line-height:1.5; }

/* inputs — the platform's .input */
.hmi input, .hmi select, .hmi textarea {
  background:var(--bg); color:var(--text);
  border:1px solid var(--border2); border-radius:var(--radius-sm); padding:7px 12px;
  font:inherit; font-size:var(--text-md); width:100%; min-width:0; outline:none;
  transition:border-color var(--motion-med) var(--ease), box-shadow var(--motion-med) var(--ease); }
.hmi input:focus, .hmi select:focus, .hmi textarea:focus { border-color:var(--accent); box-shadow:var(--glow); }
.hmi input[type=number] { font-variant-numeric:tabular-nums;
  font-family:ui-monospace,Menlo,Consolas,monospace; }
/* spinners are dead weight on a typed value and cost ~18px each */
.hmi input[type=number]::-webkit-outer-spin-button,
.hmi input[type=number]::-webkit-inner-spin-button { -webkit-appearance:none; margin:0; }
.hmi input[type=number] { -moz-appearance:textfield; appearance:textfield; }
/* a unit dropdown ("ppm"/"ppb") must always show in full */
.hmi select.unit { flex:0 0 auto; width:80px; padding-left:8px; padding-right:4px; }
.hmi .row { display:flex; flex-wrap:wrap; gap:var(--space-3); align-items:center; }
/* a row of buttons in a narrow column: each keeps its words on one line, the row wraps */
.hmi .row > button { flex:1 1 auto; }
.hmi .row > input[type=number] { flex:1 1 auto; min-width:0; width:auto; }

/* buttons — the platform's .btn */
.hmi button { cursor:pointer; font:inherit; font-size:var(--text-md); font-weight:500; white-space:nowrap;
  padding:7px 14px; border:none; border-radius:var(--radius-sm);
  background:var(--surface2); color:var(--text);
  transition:background var(--motion-fast) var(--ease), color var(--motion-fast) var(--ease); }
.hmi button:hover { background:var(--surface3); }
.hmi button:focus-visible { outline:none; box-shadow:var(--glow); }
.hmi button:disabled { opacity:var(--off); cursor:not-allowed; }
.hmi button.del { padding:4px 8px; }
.hmi button.del:hover { color:var(--red); }
.hmi button.pos { font-family:ui-monospace,Menlo,Consolas,monospace; }
.hmi button.pos.armed { background:var(--accent); color:#fff; }
.hmi button.pos.armed:hover { background:var(--accent-h); }

/* tables — compact, hairline rows, right-aligned monospace numerics (.n) */
.hmi table.t { width:100%; border-collapse:collapse; font-size:var(--text-sm); }
.hmi table.t th { text-align:left; font-size:var(--text-xs); letter-spacing:.08em;
  text-transform:uppercase; color:var(--muted); padding:var(--space-2) var(--space-2) var(--space-2) 0;
  border-bottom:1px solid var(--border); font-weight:600; }
.hmi table.t td { padding:var(--space-2) var(--space-2) var(--space-2) 0; border-bottom:1px solid var(--border); }
.hmi table.t td.n { text-align:right; padding-right:var(--space-4);
  font-family:ui-monospace,Menlo,Consolas,monospace; font-variant-numeric:tabular-nums; }
/* a select is as wide as its longest OPTION unless capped — cap it */
.hmi table.t select:not(.unit) { max-width:132px; text-overflow:ellipsis; }
.hmi .scroll { overflow-x:auto; }
.hmi tr.rowbad td { background:rgba(200,40,35,.10); }
.hmi .warnv { color:var(--amber); }

/* messages — the three tones plus neutral. <b> is the tag, <div> the body */
.hmi .msg { padding:var(--space-3) var(--space-4); border-radius:var(--radius-sm);
  font-size:var(--text-md); display:flex; gap:var(--space-3); }
.hmi .msg b { font-size:var(--text-xs); letter-spacing:.08em; text-transform:uppercase;
  flex-shrink:0; padding-top:2px; }
.hmi .msg ul { margin:3px 0 0; padding-left:15px; }
.hmi .msg li { margin-bottom:2px; }
.hmi .m-bad  { background:rgba(200,40,35,.12); color:var(--red); }
.hmi .m-good { background:rgba(30,140,90,.12); color:var(--green); }
.hmi .m-warn { background:rgba(200,150,20,.14); color:var(--amber); }
.hmi .m-info { background:rgba(127,127,127,.10); }
.hmi .flag { display:inline-block; font-size:var(--text-xs); letter-spacing:.06em;
  text-transform:uppercase; font-weight:600; padding:1px 6px; border-radius:var(--radius-xs);
  background:rgba(200,150,20,.2); color:var(--amber); }

/* wells — circular, hover title carries the detail. Identity colors are
   added per project via wellCss(); the empty well is the only themed one */
.hmi .well { aspect-ratio:1; border:1.5px solid var(--border); border-radius:50%;
  background:var(--surface); font-size:7.5px; font-weight:700; display:flex;
  align-items:center; justify-content:center; padding:0; line-height:1; opacity:.9;
  font-family:ui-monospace,Menlo,Consolas,monospace; color:inherit; }
.hmi .well.pick { cursor:pointer; border-style:dashed; border-color:var(--accent); color:var(--accent); }
.hmi .well.pick:hover { transform:scale(1.12); }

/* selection — a loaded well is a TOGGLE for "runs in this batch".
   .toggle  clickable; hover lifts it so it reads as one
   .skip    ticked OFF: dimmed and slashed, never hidden — the operator
            must still see the vial is physically there
   .dupe    flagged (e.g. a duplicate id): red outline, still selectable
   The frozen screen takes the toggle affordance back. */
.hmi .well { position:relative; }
.hmi .well.toggle { cursor:pointer; transition:transform .12s ease; }
.hmi .well.toggle:hover { transform:scale(1.06); }
.hmi .well.skip { opacity:.45; }
.hmi .well.skip::after { content:""; position:absolute; inset:0; border-radius:50%;
  background:linear-gradient(to top right, transparent 47%, var(--muted,#888) 47%,
    var(--muted,#888) 53%, transparent 53%); }
.hmi .well.dupe { outline:2px solid var(--red); outline-offset:1px; }
.hmi[data-frozen="1"] .well.toggle { cursor:default; }
.hmi[data-frozen="1"] .well.toggle:hover { transform:none; }

/* rack grid — wells in a grid with quiet monospace axis labels (.ax).
   Emit it TURNED: see rackOrder() and HMI_GUIDE.md §4. */
.hmi .rack { display:grid; gap:3px; align-items:center; justify-items:center; }
.hmi .rack .ax { font-size:9px; color:var(--muted); text-align:center;
  font-family:ui-monospace,Menlo,Consolas,monospace; }
.hmi .legend { margin-top:var(--space-3); display:flex; flex-direction:column; gap:var(--space-1);
  font-size:var(--text-sm); color:var(--muted); }
.hmi .legend div { display:flex; align-items:center; gap:var(--space-2); }
.hmi .legend i { width:10px; height:10px; border-radius:50%; flex-shrink:0;
  border:1.5px solid var(--c-stroke, #2b3338); }

/* the bench — what stands on it, side by side, one frame per rack or
   station: a caps title, its count at the right (HMI_GUIDE.md §3.1) */
.hmi .bench { display:flex; gap:var(--space-4); align-items:stretch; overflow-x:auto; justify-content:safe center; }
.hmi .frame { flex:none; border:1px solid var(--border); border-radius:var(--radius-md); padding:var(--space-3); }
.hmi .frame > h5 { margin:0 0 var(--space-3); display:flex; justify-content:space-between; gap:var(--space-4);
  font-size:var(--text-xs); letter-spacing:.08em; text-transform:uppercase; font-weight:700; color:var(--muted); }
.hmi .legend.across { flex-direction:row; flex-wrap:wrap; gap:var(--space-2) var(--space-5); justify-content:center; }

/* a setting — name, box, unit, one quiet note, on one line (fieldHtml) */
.hmi .field { display:grid; grid-template-columns:180px 120px 1fr; gap:var(--space-4); align-items:center; }
.hmi .field > label { font-weight:600; }
.hmi .field > input { text-align:right; }
.hmi .field > input[type=text] { text-align:left; }
.hmi .field > span { color:var(--muted); }
.hmi .field > span b { color:var(--text); font-weight:500; margin-right:var(--space-3); }
@media (max-width:600px){ .hmi .field { grid-template-columns:1fr 120px; gap:var(--space-2) var(--space-4); }
  .hmi .field > span { grid-column:1 / -1; } }

/* a choice — its options in a row, the chosen one solid, and under them
   what that one means (choiceHtml) */
.hmi .choice { display:flex; flex-wrap:wrap; gap:var(--space-2); }
.hmi .choice button { min-width:88px; min-height:40px; }
.hmi .choice button[aria-pressed="true"] { background:var(--accent); color:#fff; }

/* a check — the box and one sentence, the whole row a target (checkHtml) */
.hmi .checks { display:flex; flex-direction:column; gap:var(--space-3); }
.hmi .check { display:flex; align-items:center; gap:var(--space-3); padding:var(--space-4); cursor:pointer;
  border:1px solid var(--border); border-radius:var(--radius-md);
  transition:border-color var(--motion-fast) var(--ease), background var(--motion-fast) var(--ease); }
.hmi .check:hover { border-color:var(--accent); }
.hmi .check input { width:20px; height:20px; margin:0; flex:none; cursor:pointer; accent-color:var(--accent); }
.hmi .check:has(input:checked) { border-color:color-mix(in srgb, var(--accent) 45%, var(--border));
  background:color-mix(in srgb, var(--accent) 5%, var(--surface)); }
.hmi .check .muted { color:var(--muted); }
.hmi[data-frozen="1"] .check { pointer-events:none; }

/* capacity bars — 3px, accent fill, red past the limit */
.hmi .bars { margin-top:var(--space-3); padding-top:var(--space-3); border-top:1px solid var(--border);
  display:flex; flex-direction:column; gap:var(--space-2); }
.hmi .bars .lab { display:flex; justify-content:space-between; font-size:var(--text-xs);
  font-family:ui-monospace,Menlo,Consolas,monospace; font-variant-numeric:tabular-nums;
  color:var(--muted); margin-bottom:2px; }
.hmi .bar { height:3px; background:rgba(127,127,127,.2); border-radius:2px; overflow:hidden; }
.hmi .bar span { display:block; height:100%; background:var(--accent); }
.hmi .bar span.over { background:var(--red); }

/* small monospace figure line (totals, "x / y allocated") */
.hmi .fig { font-size:var(--text-sm); color:var(--muted);
  font-family:ui-monospace,Menlo,Consolas,monospace; }
.hmi .fig.over { color:var(--red); font-weight:700; }

/* frozen while a run is active — a filled-in record, not greyed-out
   controls: the field's box goes, its value stays at full contrast, a
   tick shows as ticked. Buttons stop answering but are not dimmed;
   .nofreeze (step navigation) keeps working. */
.hmi[data-frozen="1"] input, .hmi[data-frozen="1"] select,
.hmi[data-frozen="1"] textarea {
  pointer-events:none; opacity:1;
  background:transparent; border-color:transparent; box-shadow:none;
  color:var(--text); font-weight:600; padding-left:0;
  field-sizing:content; min-width:0; width:auto;
  appearance:none; -moz-appearance:textfield; }
.hmi[data-frozen="1"] input::-webkit-inner-spin-button,
.hmi[data-frozen="1"] input::-webkit-outer-spin-button { -webkit-appearance:none; margin:0; }
.hmi[data-frozen="1"] input[type="checkbox"], .hmi[data-frozen="1"] input[type="radio"] {
  appearance:auto; -webkit-appearance:auto; accent-color:var(--accent); }
.hmi[data-frozen="1"] button:not(.nofreeze) { pointer-events:none; }
`;

// ── identity colors ─────────────────────────────────────────────────────
// The colors of the project's printed workflow chart, verbatim, so the
// screen reads like the chart. They are IDENTITY: they do not invert
// with the theme. `on` is the text color that sits on all of them and
// `stroke` their shared outline.
//
//   wellCss({ source:"#a4d89c", sub:"#efe05f" }, { on:"#12191d", stroke:"#2b3338" })
//     -> declares --c-source/--c-sub/--c-on/--c-stroke on .hmi
//        and emits .well.k-source / .well.k-sub to match.
//
// Use them beyond wells too (legend swatches, phase chips): they are
// plain custom properties on the host.
export function wellCss(kinds, { on = "#12191d", stroke = "#2b3338" } = {}) {
  const vars = Object.entries(kinds).map(([k, c]) => `--c-${k}:${c};`).join(" ");
  const rules = Object.keys(kinds).map(k =>
    `.hmi .well.k-${k}{background:var(--c-${k});border-color:var(--c-stroke);color:var(--c-on)}`
  ).join("\n");
  return `.hmi { ${vars} --c-on:${on}; --c-stroke:${stroke}; }\n${rules}\n`;
}

// ── helpers every screen re-implements otherwise ────────────────────────

// HTML-escape anything operator-typed before it goes into innerHTML.
export const esc = (s) => String(s == null ? "" : s)
  .replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// A setting: its name, its box, its unit and one quiet note.
//   fieldHtml({ key: "volume_ml", label: "Volume", value: 1, unit: "mL",
//               note: "into every tube · default 1 mL", min: 0.1, max: 5 })
export const fieldHtml = ({ key, label, value, unit = "", note = "", type = "number", min, max }) =>
  `<div class="field"><label for="f-${esc(key)}">${esc(label)}</label>
    <input id="f-${esc(key)}" data-field="${esc(key)}" type="${type}" value="${esc(value)}"${
      type === "number" ? ' step="any"' : ""}${min == null ? "" : ` min="${min}"`}${max == null ? "" : ` max="${max}"`}>
    <span>${unit ? `<b>${esc(unit)}</b>` : ""}${esc(note)}</span></div>`;

// A choice of two to five: [{value, label, hint}]; the hint of the chosen
// one says what it does. The buttons carry data-choice and data-value.
export const choiceHtml = (key, options, value) =>
  `<div class="choice">${options.map(o => `<button type="button" data-choice="${esc(key)}" data-value="${
    esc(o.value)}" aria-pressed="${o.value === value}">${esc(o.label)}</button>`).join("")}</div>
  <div class="hint">${esc((options.find(o => o.value === value) || {}).hint || "")}</div>`;

// A bench check: one sentence, and after it, quietly, what to look at.
export const checkHtml = (key, text, note, on) =>
  `<label class="check"><input type="checkbox" data-field="${esc(key)}"${on ? " checked" : ""}>
    <span>${esc(text)}${note ? ` <span class="muted">— ${esc(note)}</span>` : ""}</span></label>`;

// Volumes print as mL with trailing zeros trimmed: 1.234 / 0.0056 mL.
export const mL = (v) => (v == null || !isFinite(v)) ? "-"
  : ((v >= 1 ? v.toFixed(3) : v.toFixed(4)).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "") + " mL");

// Concentration with its unit, a dash when absent.
export const fmtC = (v, u) => (v == null || v === "") ? "-" : `${v} ${u}`;

// The two units every concentration field offers.
export const toPpb = (v, u) => u === "ppm" ? v * 1000 : v;

// ── racks drawn as the operator sees them ───────────────────────────────
// A rack's LOGICAL shape (letters x numbers) is not how it faces the
// operator on this bench: the letter runs ACROSS as a column with A on
// the RIGHT, the number runs DOWN with 1 at the BOTTOM — so sample 1 is
// the bottom-right well and the count climbs away from the operator.
// Nothing about the rack changes, only which way the picture faces, and
// the setup screen and the pendant MUST agree on it.
//
//   const { cols, rows } = rackOrder("ABCD", 7);
//   // cols = ["D","C","B","A"], rows = [7,6,...,1]
//   // slot index for (letter L, number R): letters.indexOf(L) * 7 + (R - 1)
export const rackOrder = (letters, n) => ({
  cols: [...letters].reverse(),
  rows: Array.from({ length: n }, (_, i) => n - i),
});

// Row-major slot index of a rack address — the same number actions.py
// uses, so a ticked well and the tube the robot picks never disagree.
export const slotIndex = (letters, n, L, R) => letters.indexOf(L) * n + (R - 1);

// ── selection: which loaded wells run ───────────────────────────────────
// One delegated listener on the rack, not one per well: wells are
// re-made on every render and delegation survives that. `sel` is a Set
// of slot indices; the well carries data-i. Ignored while frozen.
//
//   bindToggles(rackEl, st.selected, () => redraw(), () => st.frozen);
export function bindToggles(rackEl, sel, onChange, isFrozen = () => false) {
  if (!rackEl) return;
  rackEl.onclick = (e) => {
    if (isFrozen()) return;
    const w = e.target && e.target.closest ? e.target.closest(".well.toggle") : null;
    if (!w) return;
    const i = parseInt(w.dataset.i, 10);
    if (Number.isNaN(i)) return;
    if (sel.has(i)) sel.delete(i); else sel.add(i);
    onChange(sel);
  };
}

// The run, as actions.py wants it: the ticked indices that are actually
// loaded, in slot order. Trims a selection that outlived its manifest.
export const runList = (sel, loaded) =>
  [...sel].filter(i => i >= 0 && i < loaded).sort((a, b) => a - b);
