// recover.js — the screen of RecoverPlace's questions (launch.yaml
// `recover:`; actions.py rt.ask(screen=…, info=…)).
//
// The platform opens it in a large window over the pendant, keeps its ×
// and the bar below (Park, Kill), and closes it when it is answered.
// This file draws the question: what happened, what to do by hand, and
// the answers, big. The answers and their labels are rt.ask's own
// (api.choices); HINT says what each one does.
//
// Contract: export default {css, mount(root, api)};
//   api.screen, api.info      rt.ask's screen= and info=
//   api.title, api.text       the question
//   api.choices               [[key, label], …]
//   api.answer(key)           press one of them
//   api.invoke(comp, method)  press a component's operator action

const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

const HINT = {
  out: "The robot leaves the decapper",
  retry: "The robot places the same tube again",
  seated: "The tube sits well: cap it",
  removed: "Hold it: it is let go. The other tubes go on",
};

const OPEN = ["Open gripper", "core", "tool_disable"];
const CLOSE = ["Close gripper", "core", "tool_enable"];
const ALARM = ["Disable alarm", "core", "alarm_disable"];
const OPEN_DECAPPER = ["Open decapper", "decapper_1", "disable"];
const CLOSE_DECAPPER = ["Close decapper", "decapper_1", "enable"];

// One entry per screen name: the header's colour, and the work by hand —
// [what, why, button?].
const SCREENS = {
  stopped: (i) => ({
    tone: "bad", step: 0, head: "The robot is waiting. Before it moves:",
    todo: [
      i.hit ? ["Clear what it hit", "Is anything broken or spilled?"]
            : ["Look at the robot and fix the cause", "Then disable the alarm", ALARM],
      ["Move away anything loose around it", "It goes up from here"],
      ["Keep your hands clear", "It moves as soon as you press Move out"],
    ],
  }),
  in_gripper: () => ({
    tone: "warn", step: 1, head: "Straighten the tube in the gripper",
    todo: [
      ["Hold the tube with one hand", "It drops when the gripper opens", OPEN],
      ["Push it straight and level", "The gripper holds it by its top"],
      ["Close the gripper and let go", "Check that the tube hangs straight", CLOSE],
    ],
  }),
  in_decapper: () => ({
    tone: "warn", step: 1, head: "Check the tube in the decapper",
    todo: [
      ["Does it stand straight, all the way down?", "If not, open the decapper and set it", OPEN_DECAPPER],
      ["Close the decapper", "The tube must not turn by hand", CLOSE_DECAPPER],
    ],
  }),
};

// The bench as it stands: the decapper, the tube, the gripper around it.
function picture(screen, info) {
  const out = screen !== "stopped";                  // the robot is above
  const inGripper = info.holding;
  const up = out ? -34 : 0;
  const tube = (y, tilt) => `<g transform="translate(0 ${y}) rotate(${tilt} 200 190)">
      <rect x="180" y="150" width="40" height="108" rx="11" class="glass"/>
      <rect x="183" y="205" width="34" height="50" rx="9" class="fill"/>
      <rect x="176" y="142" width="48" height="14" rx="4" class="rim"/></g>`;
  const crooked = screen === "stopped" && info.hit && inGripper ? 8 : 0;
  return `<svg viewBox="70 0 260 350" aria-hidden="true">
    <rect x="80" y="330" width="240" height="12" rx="5" class="table"/>
    ${inGripper ? tube(up, crooked) : tube(22, 0)}
    <rect x="128" y="262" width="46" height="68" rx="7" class="jaw"/><rect x="226" y="262" width="46" height="68" rx="7" class="jaw"/>
    <rect x="108" y="296" width="184" height="34" rx="7" class="dec"/>
    <text x="200" y="319" text-anchor="middle">Decapper</text>
    <g transform="translate(0 ${up})">
      <rect x="180" y="10" width="40" height="52" rx="6" class="arm"/><rect x="150" y="58" width="100" height="32" rx="7" class="grip"/>
      <rect x="${inGripper ? 154 : 146}" y="86" width="20" height="76" rx="5" class="grip"/><rect x="${inGripper ? 226 : 234}" y="86" width="20" height="76" rx="5" class="grip"/></g>
    ${!out && info.hit ? `<path class="hit" d="M150 236l-20-12M146 254h-24M250 236l20-12M254 254h24"/>` : ""}
    ${out ? `<path class="up" d="M304 170V84M286 104l18-20 18 20"/>` : ""}
  </svg>`;
}

function mount(root, api) {
  const s = SCREENS[api.screen](api.info);
  const act = (b) => b ? `<button class="act" data-comp="${esc(b[1])}" data-meth="${esc(b[2])}">${esc(b[0])}</button>` : "";
  const steps = ["Move out", "Fix the tube"];
  const page = document.createElement("div");
  page.className = "page";
  page.innerHTML = `
    <header class="${s.tone}"><div><h1>${esc(api.title)}</h1><p>${esc(api.text)}</p></div>
      <ol>${steps.map((t, i) => `<li${i === s.step ? ' aria-current="step"' : ""}>${i + 1}. ${t}</li>`).join("")}</ol></header>
    <main>
      <section class="pic">${picture(api.screen, api.info)}
        <dl><div><dt>Tube</dt><dd>${esc(api.info.tube)}</dd></div>
          <div><dt>Robot</dt><dd>${api.screen === "stopped" ? "In the decapper" : "Outside"}</dd></div></dl></section>
      <section class="todo"><h2>${esc(s.head)}</h2>
        ${s.todo.map(([what, why, b], i) => `<div class="do"><i>${i + 1}</i><div><b>${esc(what)}</b><span>${esc(why)}</span></div>${act(b)}</div>`).join("")}</section>
    </main>
    <footer>${api.choices.map(([key, label], i) =>
      `<button class="big${i === 0 ? " first" : ""}" data-answer="${esc(key)}"><b>${esc(label)}</b><span>${esc(HINT[key])}</span></button>`).join("")}</footer>`;
  page.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b?.dataset.answer) api.answer(b.dataset.answer);
    else if (b) api.invoke(b.dataset.comp, b.dataset.meth);
  });
  root.appendChild(page);
}

const css = `
*{box-sizing:border-box;margin:0;padding:0}
.page{height:100%;display:flex;flex-direction:column;color:var(--text);font-family:var(--font);container-type:inline-size}
button{font:inherit;color:inherit;cursor:pointer}
button:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
header{flex:none;display:flex;align-items:center;gap:20px;padding:18px 82px 18px 28px;color:#fff}   /* right: the window's × */
header.bad{background:#c40013}header.warn{background:#9a5b00}
h1{font-size:28px;line-height:1.15;font-weight:700}header p{font-size:17px;margin-top:3px}
ol{margin-left:auto;display:flex;gap:8px;list-style:none;font-size:15px;font-weight:600;white-space:nowrap}
li{padding:7px 14px;border-radius:99px;background:rgba(0,0,0,.22)}li[aria-current]{background:#fff;color:#1d1d1f}
main{flex:1;min-height:0;overflow:auto;display:grid;grid-template-columns:minmax(240px,.62fr) 1fr;gap:20px;padding:20px 28px}
section{background:var(--surface2);border-radius:16px;padding:20px 24px;min-height:0}
.pic{display:flex;flex-direction:column;gap:12px;padding:16px}
svg{flex:1;min-height:150px;width:100%}
dl{display:flex;gap:10px}dl div{flex:1;background:var(--surface);border-radius:12px;padding:8px 14px}
dt{font-size:13px;color:var(--muted)}dd{font-size:19px;font-weight:700}
h2{font-size:21px;margin-bottom:8px}
.do{display:flex;gap:16px;align-items:center;padding:14px 0;border-top:1px solid var(--border)}
.do i{flex:none;width:38px;height:38px;border-radius:50%;background:var(--accent);color:#fff;font-style:normal;font-size:18px;font-weight:700;display:grid;place-items:center}
.do div{flex:1}.do b{display:block;font-size:19px;line-height:1.3;font-weight:600}.do span{font-size:16px;color:var(--muted)}
.act{flex:none;min-height:54px;min-width:150px;padding:0 20px;border:1.5px solid var(--border);border-radius:12px;background:var(--surface);color:var(--accent);font-size:17px;font-weight:600}
footer{flex:none;display:flex;gap:16px;padding:0 28px 24px}
.big{flex:1;min-height:92px;padding:14px 20px;border:0;border-radius:18px;background:var(--surface3)}
.big b{display:block;font-size:24px;line-height:1.25}.big span{font-size:16px;opacity:.85}
.big.first{background:var(--accent-h);color:#fff}
.big:active,.act:active{transform:scale(.985)}
.table{fill:var(--border)}.jaw{fill:var(--muted2)}.dec{fill:var(--muted)}text{fill:#fff;font-size:15px;font-weight:600}
.glass{fill:var(--accent-dim);stroke:var(--accent);stroke-width:3}.fill{fill:var(--accent);opacity:.45}.rim{fill:var(--accent)}
.arm{fill:#7b7b80}.grip{fill:#5b5b60}
.hit{stroke:var(--red);stroke-width:5;stroke-linecap:round}.up{stroke:var(--accent);stroke-width:6;fill:none;stroke-linecap:round;stroke-linejoin:round}
@container (max-width:760px){main{grid-template-columns:1fr}.pic{display:none}ol{display:none}footer{flex-direction:column;gap:10px}}
`;

export default { css, mount };
