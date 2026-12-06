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
  const title = { "This robot's copy": "Saved automatically from this robot",
                  "First version": "First version, saved automatically",
                  "Version history starts": "Started on the Dorna website" }[v.title] || v.title;
  return { title, by: web ? "Dorna website" : v.author };
}
const when = (t) => new Date(t * 1000).toLocaleString(undefined,
  { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });

// el: where to draw. opts: {url (the repository, for the commit link), busy (a restore
// in flight: its rev), blocked (why Restore can't run now, e.g. a run), changes (unsaved
// files here), onRestore(v) → Promise}. Remembers the pick across redraws per element.
export function versionHistory(el, versions, opts = {}) {
  if (!el) return;
  if (!(versions || []).length) { el.innerHTML = ""; return; }
  const pick = versions.find((v) => v.rev === el.dataset.pick) || versions[0];
  const opt = (v, i) => `<option value="${esc(v.rev)}"${v === pick ? " selected" : ""}>${esc(verText(v).title)} · ${esc(when(v.at))}${i === 0 ? " (latest)" : ""}</option>`;
  const t = verText(pick), latest = pick === versions[0];
  const hash = opts.url && /^https:\/\/github\.com\//.test(opts.url)
    ? `<a class="ver-hash" href="${esc(opts.url)}/commit/${esc(pick.rev)}" target="_blank" rel="noopener">${esc(pick.short)}</a>`
    : `<span class="ver-hash">${esc(pick.short)}</span>`;
  const btn = latest ? `<span class="pill">Latest</span>`
    : `<button type="button" class="btn${opts.blocked ? "" : " btn-primary"} vh-restore"${opts.busy || opts.blocked ? " disabled" : ""}${opts.blocked ? ` title="${esc(opts.blocked)}"` : ""}>${opts.busy === pick.rev ? "Restoring…" : "Restore"}</button>`;
  el.innerHTML = `<div class="ver-label">Version history</div>
    <select class="input vh-sel" aria-label="Version">${versions.map(opt).join("")}</select>
    <div class="vh-pick"><div class="vh-main"><b>${esc(t.title)}</b>
      <div class="ver-sub">${esc(t.by)} · ${esc(when(pick.at))} · ${hash}</div></div>${btn}</div>
    ${!latest && opts.blocked ? `<div class="ver-sub">${esc(opts.blocked)}</div>` : ""}`;
  el.querySelector(".vh-sel").addEventListener("change", (e) => {
    el.dataset.pick = e.target.value; versionHistory(el, versions, opts);
  });
  el.querySelector(".vh-restore")?.addEventListener("click", async () => {
    const n = opts.changes || 0;
    const ok = await confirmDialog({ title: `Restore “${t.title}”?`,
      message: `The project's files go back to how they were on ${when(pick.at)}, saved as a new version — every version stays in the history.`
        + (n ? ` The ${n} change${n === 1 ? "" : "s"} not saved yet ${n === 1 ? "is" : "are"} saved as a version first.` : ""),
      confirm: "Restore", variant: "primary", icon: "info" });
    if (ok) { delete el.dataset.pick; await opts.onRestore(pick); }
  });
}
