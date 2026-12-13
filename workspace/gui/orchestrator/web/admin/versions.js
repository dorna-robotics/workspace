// A project's version history (its Dorna GitHub repository): a dropdown of the saved
// versions; the one picked shows who saved it and when, and Restore — its files back,
// as a new version on top (github.py restore; nothing in the history is lost).
// Drawn by the project card's GitHub window (github.js) and the project page's
// Version panel (workspace.js), so the two read the same.
import { esc, confirmDialog } from "./api.js";

// the versions saved by themselves read as what happened, not as their commit messages
// (github.py AUTO_TITLES; the old builder website's commits are by "AI Builder")
export function verText(v) {
  const web = v.author === "AI Builder";
  const title = { "This robot's copy": "Saved automatically from this system",
                  "First version": "First version, saved automatically",
                  "Version history starts": "Started on the Dorna website" }[v.title] || v.title;
  return { title, by: web ? "Dorna website" : v.author };
}
const when = (t) => new Date(t * 1000).toLocaleString(undefined,
  { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });

const CHEV = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`;
const TICK = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;

// el: where to draw. opts: {url (the repository, for the commit link), busy (a restore
// in flight: its rev; anything else truthy: some other step), blocked (why Restore can't
// run now, e.g. a run), changes (unsaved files here), onRestore(v) → Promise}. The pick
// survives redraws (el.dataset.pick).
export function versionHistory(el, versions, opts = {}) {
  if (!el) return;
  if (!(versions || []).length) { el.innerHTML = ""; return; }
  const pick = versions.find((v) => v.rev === el.dataset.pick) || versions[0];
  const latest = pick === versions[0], t = verText(pick);
  const meta = (v) => `${esc(verText(v).by)} · ${esc(when(v.at))} · <span class="ver-hash">${esc(v.short)}</span>`;
  const item = (v, i) => `<li role="option" class="vh-item${v === pick ? " on" : ""}" data-rev="${esc(v.rev)}" aria-selected="${v === pick}" tabindex="-1">
      <span class="vh-tick">${v === pick ? TICK : ""}</span>
      <span class="vh-txt"><span class="vh-t">${esc(verText(v).title)}</span><span class="vh-m">${meta(v)}</span></span>
      ${i === 0 ? `<span class="pill">Latest</span>` : ""}</li>`;
  const link = opts.url && /^https:\/\/github\.com\//.test(opts.url)
    ? `<a class="vh-gh ext-link" href="${esc(opts.url)}/commit/${esc(pick.rev)}" target="_blank" rel="noopener"><span>View on GitHub</span><svg class="ext-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg></a>` : "";
  const act = latest ? `<span class="pill">Latest</span>`
    : `<button type="button" class="btn${opts.blocked ? "" : " btn-primary"} vh-restore"${opts.busy || opts.blocked ? " disabled" : ""}${opts.blocked ? ` title="${esc(opts.blocked)}"` : ""}>${opts.busy === pick.rev ? "Restoring…" : "Restore"}</button>`;
  el.innerHTML = `<div class="vh-head"><span class="ver-label">Version history</span><span class="vh-count">${versions.length} version${versions.length === 1 ? "" : "s"}</span>${link}</div>
    <div class="vh-row">
      <div class="vh-dd">
        <button type="button" class="vh-btn" aria-haspopup="listbox" aria-expanded="false">
          <span class="vh-txt"><span class="vh-t">${esc(t.title)}</span><span class="vh-m">${meta(pick)}</span></span>
          <span class="vh-chev">${CHEV}</span></button>
        <ul class="vh-menu" role="listbox" hidden>${versions.map(item).join("")}</ul>
      </div>${act}</div>
    ${!latest && opts.blocked ? `<div class="ver-sub">${esc(opts.blocked)}</div>` : ""}`;
  const dd = el.querySelector(".vh-dd"), btn = el.querySelector(".vh-btn"), menu = el.querySelector(".vh-menu");
  const items = [...menu.querySelectorAll(".vh-item")];
  const outside = (e) => { if (!dd.contains(e.target)) shut(); };
  function shut(focus) {
    menu.hidden = true; btn.setAttribute("aria-expanded", "false"); dd.classList.remove("open");
    document.removeEventListener("pointerdown", outside, true);
    if (focus) btn.focus();
  }
  function open() {
    menu.hidden = false; btn.setAttribute("aria-expanded", "true"); dd.classList.add("open");
    document.addEventListener("pointerdown", outside, true);
    const on = menu.querySelector(".on") || items[0];
    on.scrollIntoView({ block: "nearest" }); on.focus();
  }
  const choose = (rev) => { shut(); el.dataset.pick = rev; versionHistory(el, versions, opts); el.querySelector(".vh-btn")?.focus(); };
  btn.addEventListener("click", () => (menu.hidden ? open() : shut()));
  btn.addEventListener("keydown", (e) => { if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(); } });
  menu.addEventListener("click", (e) => { const li = e.target.closest(".vh-item"); if (li) choose(li.dataset.rev); });
  menu.addEventListener("keydown", (e) => {
    const i = items.indexOf(document.activeElement);
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); shut(true); }
    else if (e.key === "ArrowDown") { e.preventDefault(); items[Math.min(items.length - 1, i + 1)].focus(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); items[Math.max(0, i - 1)].focus(); }
    else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); if (i >= 0) choose(items[i].dataset.rev); }
    else if (e.key === "Tab") shut();
  });
  el.querySelector(".vh-restore")?.addEventListener("click", async () => {
    const n = opts.changes || 0;
    const ok = await confirmDialog({ title: `Restore “${t.title}”?`,
      message: `The project's files go back to how they were on ${when(pick.at)}, saved as a new version — every version stays in the history.`
        + (n ? ` The ${n} change${n === 1 ? "" : "s"} not saved yet ${n === 1 ? "is" : "are"} saved as a version first.` : ""),
      confirm: "Restore", variant: "primary" });
    if (ok) { delete el.dataset.pick; await opts.onRestore(pick); }
  });
}
