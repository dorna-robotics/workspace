// A region (polygon) over a camera picture — the vision playground's ROI
// editor (dorna_vision playground.js), same look and same gestures, for
// the camera window (devmode/web/camwin.js) and the pendant's Watcher
// section.
//
// ``svg`` lies over the picture (.roi, base.css) with the picture's own
// pixels as its viewBox, so a point on the scaled picture maps straight to
// the camera's pixels. The caller owns the data; the layer asks for it on
// every draw():
//
//   size()      [w, h] of the picture, or null: nothing is drawn
//   regions()   [[[x, y], …], …]
//   inv()       true: everything but the regions is looked at
//   editable()  false: only shown, with what is left out dimmed
//   change(c)   while editing, the one region's points on every change
//   done()      double-click: the polygon is finished
//
// Editing: click adds a point, drag moves one, right-click (touch: hold)
// removes one, Shift keeps the edge at 45° steps.
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function snap(p, from) {
  const dx = p[0] - from[0], dy = p[1] - from[1], len = Math.hypot(dx, dy);
  if (!len) return p;
  const a = Math.round(Math.atan2(dy, dx) / (Math.PI / 4)) * (Math.PI / 4);
  return [Math.round(from[0] + len * Math.cos(a)), Math.round(from[1] + len * Math.sin(a))];
}

export function roiLayer(svg, { size, regions, inv = () => false, editable, change, done = () => {} }) {
  const points = () => regions()[0] || [];
  let drawn = null;

  function draw() {
    const wh = size();
    svg.toggleAttribute("hidden", !wh);
    if (!wh) return;
    const [W, H] = wh, edit = editable(), all = regions();
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.classList.toggle("edit", edit);
    svg.parentElement.classList.toggle("roi-editing", edit);
    const k = W / Math.max(1, svg.getBoundingClientRect().width || 1);     // picture px per screen px
    const d = all.filter(r => r.length >= 3).map(r => `M${r.map(p => p.join(",")).join(" L")}Z`).join(" ");
    let html = "";
    if (!edit && d) {
      const id = svg.id || (svg.id = `roi${Math.random().toString(36).slice(2)}`);
      html += inv() ? `<path d="${d}" class="roi-mask"/>`
        : `<mask id="${id}m"><rect width="${W}" height="${H}" fill="white"/><path d="${d}" fill="black"/></mask>
           <rect width="${W}" height="${H}" class="roi-mask" mask="url(#${id}m)"/>`;
    }
    for (const r of all) {
      const p = r.map(q => q.join(",")).join(" ");
      if (r.length >= 3) html += `<polygon points="${p}" class="roi-poly"/>`;
      else if (r.length === 2) html += `<polyline points="${p}" class="roi-poly open"/>`;
    }
    if (edit) html += points().map((p, i) => `<g class="roi-pt" data-pt="${i}"><circle cx="${p[0]}" cy="${p[1]}" r="${20 * k}" class="hit"/>
      <circle cx="${p[0]}" cy="${p[1]}" r="${8 * k}"/><text x="${p[0]}" y="${p[1]}" dy="${3.5 * k}" font-size="${10 * k}" text-anchor="middle">${i + 1}</text></g>`).join("");
    if (html !== drawn) svg.innerHTML = drawn = html;
  }

  const toPicture = (e) => {
    const r = svg.getBoundingClientRect(), [W, H] = size();
    return [Math.round(clamp((e.clientX - r.left) / r.width * W, 0, W)),
            Math.round(clamp((e.clientY - r.top) / r.height * H, 0, H))];
  };
  const on = (type, fn) => svg.addEventListener(type, (e) => { if (size() && editable()) fn(e); });
  const set = (pts) => { change(pts); draw(); };

  on("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const hit = e.target.closest("[data-pt]");
    const pts = points().map(p => p.slice());
    const i = hit ? +hit.dataset.pt : pts.length;
    const at = (ev, from) => ev.shiftKey && from ? snap(toPicture(ev), from) : toPicture(ev);
    if (!hit) set([...pts, at(e, pts[i - 1])]);
    try { svg.setPointerCapture(e.pointerId); } catch (_) {}
    const x0 = e.clientX, y0 = e.clientY;
    let moved = false;
    const mv = (ev) => {
      moved ||= Math.hypot(ev.clientX - x0, ev.clientY - y0) > 3;
      const now = points().map(p => p.slice());
      if (!moved || !now[i]) return;                    // a click, or the point was removed under the finger
      now[i] = at(ev, now.length > 1 ? now[(i - 1 + now.length) % now.length] : null);
      set(now);
    };
    const up = () => { svg.removeEventListener("pointermove", mv); svg.removeEventListener("pointerup", up); svg.removeEventListener("pointercancel", up); };
    svg.addEventListener("pointermove", mv); svg.addEventListener("pointerup", up); svg.addEventListener("pointercancel", up);
  });
  on("contextmenu", (e) => {
    e.preventDefault();
    const hit = e.target.closest("[data-pt]");
    if (hit) set(points().filter((_, i) => i !== +hit.dataset.pt));
  });
  on("dblclick", () => done());         // its second click is on the point the first one made
  new ResizeObserver(draw).observe(svg.parentElement);
  return { draw };
}
