// The viewer's playout (gui/vendor/scene_playout.js), without a browser.
//
//     cd ~/Downloads/workspace/workspace && node workspace/tests/scene_playout.mjs
//
// A made-up robot, sent like the Display sends it, over a network that holds
// messages back by up to 95 ms. Proves, in a second:
//   - what is drawn is where the robot was, a constant moment ago, never a step
//     back; also with clocks that drift apart, and once a slower path settled
//   - a stop is a stop: nothing slides towards a move that has not begun
//   - a delete and a new object of the same name both count; a message without
//     a span counts at once; a page hidden for minutes keeps a bounded queue
//     and is right when it comes back
import { readFileSync } from "node:fs";
const src = readFileSync(new URL("../../gui/vendor/scene_playout.js", import.meta.url));
const { Playout, DELAY_MS } = await import("data:text/javascript;base64," + src.toString("base64"));

let fails = 0, seed = 7;
const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
const ok = (l, c, x = "") => { console.log((c ? "PASS " : "FAIL ") + l, c ? "" : x); fails += !c; };

// mm at t ms: 2 s moving, 1 s standing, over and over
const robot = (t) => { const n = Math.floor(t / 3000), r = Math.min((t % 3000) / 2000, 1); return 300 * (n + r - Math.sin(2 * Math.PI * r) / (2 * Math.PI)); };
const pose = (x) => [x, 0, 0, 0, 0, 0];

function run({ secs, late, drift = 0, hidden = null }) {
  const p = new Playout(), sent = [], out = [];
  let from = 0, x = robot(0), shown = null, arrived = 0;
  for (let t = 5; t < secs * 1000; t += 14 + 6 * rnd()) {
    if (robot(t) !== x) {
      x = robot(t);
      arrived = Math.max(arrived, t + late(t));                 // the network keeps the order
      sent.push({ at: arrived, span: [(from + 9e6) * (1 + drift), (t + 9e6) * (1 + drift)], x });
    }
    from = t;
  }
  p.put({ arm: { pose: pose(robot(0)) } }, null, 0);
  let i = 0, most = 0;
  for (let now = 0; now < secs * 1000; now += 1000 / 60) {
    while (i < sent.length && sent[i].at <= now) { p.put({ arm: { pose: pose(sent[i].x) } }, sent[i].span, sent[i].at); i++; }
    most = Math.max(most, p.waiting.length);
    if (hidden && now > hidden[0] && now < hidden[1]) continue;
    const whole = p.step(now, (_n, a, b, k) => { shown = a[0] + (b[0] - a[0]) * k; });
    if (whole.arm) { const w = whole.arm.pose[0]; if (!p.waiting.length || p.waiting[0].from >= now - p.offset - DELAY_MS) shown = w; }
    if (shown !== null) out.push([now, shown]);
  }
  return { out, most };
}
// how far the picture is from the robot `lag` ms ago
const off = (out, lag, after = 0) => Math.max(...out.filter(([t]) => t > after).map(([t, x]) => Math.abs(x - robot(Math.max(t - lag, 0)))));
const back = (out) => Math.max(...out.slice(1).map(([, x], i) => out[i][1] - x));

const jitter = (t) => 5 + (rnd() < 0.1 ? 90 * rnd() : 4 * rnd());
let r = run({ secs: 60, late: jitter });
ok("drawn where the robot was, 105 ms ago", off(r.out, DELAY_MS + 5, 300) < 1.5, off(r.out, DELAY_MS + 5, 300));
ok("never a step back", back(r.out) < 1e-6, back(r.out));
r = run({ secs: 60, late: jitter, drift: 2e-4 });
ok("the same with clocks 0.2 ms a second apart", off(r.out, DELAY_MS + 5, 300) < 2.5 && back(r.out) < 1e-6, [off(r.out, DELAY_MS + 5, 300), back(r.out)]);
r = run({ secs: 60, late: (t) => jitter(t) + (t > 20000 ? 150 : 0) });
ok("a path 150 ms slower from now on: smooth again, that much later", off(r.out, DELAY_MS + 155, 42000) < 1.5 && back(r.out) < 1e-6, [off(r.out, DELAY_MS + 155, 42000), back(r.out)]);
r = run({ secs: 200, late: jitter, hidden: [5000, 180000] });
ok("a hidden page: a bounded queue, and right when it is back", r.most <= 601 && off(r.out, DELAY_MS + 5, 180100) < 1.5, [r.most, off(r.out, DELAY_MS + 5, 180100)]);

let p = new Playout(), glides = 0;
p.put({ arm: { pose: pose(0) } }, [900, 1000], 10); p.put({ arm: { pose: pose(50) } }, [3000, 3017], 2027);
p.step(200, () => glides++); p.step(2100, () => glides++);
ok("nothing slides towards a move that has not begun", glides === 0, glides);

p = new Playout();
p.put({ a: { pose: pose(1), meshUrl: "x" } }, null, 0);
ok("a message without a span counts at once", p.step(0, () => {}).a?.meshUrl === "x");
p.put({ a: { delete: true } }, [0, 10], 10); p.put({ a: { pose: pose(2), meshUrl: "y" } }, [10, 20], 20); p.put({ b: { delete: true } }, [20, 30], 30);
const w = p.step(500, () => {});
ok("deleted, and one of the same name back: the new one", w.a.meshUrl === "y" && !w.a.delete && w.b.delete, JSON.stringify(w));
console.log(fails ? `${fails} FAILED` : "ALL PASS");
process.exit(fails ? 1 : 0);
