// A project's saved versions (its Dorna GitHub repository): one row each, the newest
// first; Restore puts its files back, as a new version on top (github.py restore;
// nothing in the history is lost). Drawn by the one GitHub dialog (github.js).
import { esc, confirmDialog } from "./api.js";

// the versions saved by themselves read as what happened, not as their commit messages
// (github.py AUTO_TITLES; the old builder website's commits are by "AI Builder").
// "Dorna Robotics" is the system itself: named only when it was someone else
const TITLES = { "This robot's copy": "Saved automatically from this system",
                 "First version": "First version, saved automatically",
                 "Version history starts": "Started on the Dorna website" };
const titleOf = (v) => TITLES[v.title] || v.title;
const byOf = (v) => v.author === "Dorna Robotics" || v.author === "AI Builder" ? "" : v.author;
const when = (t) => {
  const d = new Date(t * 1000), year = d.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
  return d.toLocaleString(undefined, { month: "short", day: "numeric", year, hour: "numeric", minute: "2-digit" });
};

// opts: {busy (a restore in flight: its rev; anything else truthy: some other step),
// blocked (why Restore can't run now, e.g. a run), changes (unsaved files here),
// onRestore(v) → Promise}
export function versionHistory(el, versions, opts = {}) {
  if (!versions.length) { el.innerHTML = ""; return; }
  const off = opts.busy || opts.blocked ? " disabled" : "";
  el.innerHTML = `<div class="set-sec-l">Versions<span class="r">${versions.length}</span></div>
    ${opts.blocked ? `<div class="ver-sub">${esc(opts.blocked)}</div>` : ""}
    <div class="set-group">${versions.map((v, i) => `<div class="set-row">
      <div class="set-row-main"><div class="set-row-t ver-t" title="${esc(titleOf(v))} (${esc(v.short)})">${esc(titleOf(v))}</div>
        <div class="set-row-d">${esc([when(v.at), byOf(v)].filter(Boolean).join(" · "))}</div></div>
      ${i ? `<button type="button" class="btn btn-ghost" data-rev="${esc(v.rev)}"${off}>${opts.busy === v.rev ? "Restoring…" : "Restore"}</button>`
        : `<span class="pill info">Latest</span>`}</div>`).join("")}</div>`;
  el.querySelectorAll("[data-rev]").forEach((b) => b.addEventListener("click", async () => {
    const v = versions.find((x) => x.rev === b.dataset.rev), n = opts.changes || 0;
    const ok = await confirmDialog({ title: `Restore “${titleOf(v)}”?`,
      message: `The project's files go back to how they were on ${when(v.at)}, saved as a new version. Every version stays in the history.`
        + (n ? ` The ${n} change${n === 1 ? "" : "s"} not saved yet ${n === 1 ? "is" : "are"} saved as a version first.` : ""),
      confirm: "Restore", variant: "primary" });
    if (ok) await opts.onRestore(v);
  }));
}
