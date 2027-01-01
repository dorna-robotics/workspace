// steps.js — the platform's one step bar: a pill of arrow segments at the
// left, Back / Next at the right. Two surfaces draw it, Parameters before
// launch (a setup screen's own ``steps``) and the Replan dialog; each keeps
// its own current step and says what is done and what may be opened.
import { esc } from "./api.js";

const _icon = d => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
const TICK = _icon('<polyline points="20 6 9 17 4 12"/>');
const BACK = _icon('<polyline points="15 18 9 12 15 6"/>');
const NEXT = _icon('<polyline points="9 18 15 12 9 6"/>');

// What a screen module declares: ``steps`` ([{key, title}], or a function
// returning it) → the list, [] when it has none.
export function stepsOf(mod) {
  let s = null;
  try { s = mod && (typeof mod.steps === "function" ? mod.steps() : mod.steps); }
  catch (err) { console.error("steps() raised:", err); }
  return Array.isArray(s) ? s.map(x => ({ key: String(x.key), title: String(x.title || x.key) })) : [];
}

// As much of the names as the bar has room for: all of them; the current
// one's; the current one's, with Back / Next as arrows only.
function _fit(bar) {
  const nav = bar.querySelector(".st-steps");
  if (!nav || !bar.clientWidth) return;
  for (const size of ["", "compact", "tight"]) {
    bar.dataset.size = size;
    if (nav.scrollWidth <= nav.clientWidth) return;
  }
}
const _watch = new ResizeObserver(list => list.forEach(e => _fit(e.target)));

// ``steps``: [{key, title, done, open}]; ``cur``: the current one's key;
// ``go(key)``: one was chosen. No steps: the bar is hidden.
export function drawSteps(bar, steps, cur, go) {
  bar.hidden = !steps.length;
  const i = steps.findIndex(x => x.key === cur);
  const sig = JSON.stringify([steps, cur]);
  bar._go = go;
  if (bar._sig === sig) return;
  bar._sig = sig;
  const had = bar.contains(document.activeElement);
  const step = (x, label, icon) =>
    `<button class="btn" data-step="${x ? esc(x.key) : ""}" aria-label="${label}"${x && x.open ? "" : " disabled"}>${icon}</button>`;
  bar.innerHTML = `<nav class="st-steps" aria-label="Steps">${steps.map((x, n) => {
    const now = x.key === cur, tick = x.done && !now;
    return `<button class="st-seg${now ? " cur" : tick ? " done" : ""}" data-step="${esc(x.key)}" title="${esc(x.title)}"`
      + ` aria-label="${esc(`${n + 1}. ${x.title}${x.done ? ", done" : ""}`)}"${now ? ' aria-current="step"' : ""}${x.open ? "" : " disabled"}>`
      + `${tick ? TICK : `<i>${n + 1}</i>`}<b>${esc(x.title)}</b></button>`;
  }).join("")}</nav><div class="st-nav">`
    + step(steps[i - 1], "Back", `${BACK}<span>Back</span>`)
    + step(steps[i + 1], "Next", `<span>Next</span>${NEXT}`) + `</div>`;
  bar.onclick = e => {
    const b = e.target.closest("[data-step]");
    if (b && !b.disabled && b.dataset.step !== cur) bar._go(b.dataset.step);
  };
  if (had) bar.querySelector(".st-seg.cur")?.focus({ preventScroll: true });
  _watch.observe(bar);
  _fit(bar);
}
