// Scene playout — shows the scene a moment behind the robot, at an even pace.
//
// Messages leave the robot evenly and arrive unevenly: a wireless hop holds
// some back and lets the next ones through together. Drawn on arrival, that is
// a freeze and a jump. So every message carries when it is from, on the
// sender's clock: [from, to], two readings of the scene, in ms. What it moves
// moved between those two. The viewer plays them DELAY_MS late and glides
// from one reading to the next; a message no later than that is never noticed.
//   put(payload, span, now)   a message came; without a span it counts at once
//   step(now, glide)          → { name: spec } to apply now, whole. For what is
//                             on its way: glide(name, poseFrom, poseTo, 0..1)
//   reset()                   a new connection: another clock, a fresh scene

export const DELAY_MS = 100;
const WINDOW_MS = 5000;        // the quickest delivery of the last one or two windows tells the clocks apart
const PACE = 0.02;             // how much faster or slower playing may run to follow that
const MOST_WAITING = 600;      // a hidden page draws nothing: older ones are merged

export class Playout {
  constructor() { this.reset(); }

  reset() {
    this.waiting = [];         // [{payload, from, to}], oldest first
    this.whole = {};           // merged, not handed out yet
    this.poses = new Map();    // name → the last whole pose
    this.offset = null;        // viewer clock − sender clock
    this.best = this.bestBefore = Infinity;
    this.windowEnd = 0;
    this.last = 0;
  }

  put(payload, span, now) {
    if (!span) return this._take(payload);
    const [from, to] = span, seen = now - to;
    if (now > this.windowEnd) {
      this.bestBefore = this.best;
      this.best = Infinity;
      this.windowEnd = now + WINDOW_MS;
    }
    this.best = Math.min(this.best, seen);
    if (this.offset === null) { this.offset = seen; this.last = now; }
    this.waiting.push({ payload, from, to });
    while (this.waiting.length > MOST_WAITING) this._take(this.waiting.shift().payload);
  }

  step(now, glide) {
    if (this.offset !== null) {
      const off = Math.min(this.best, this.bestBefore) - this.offset, most = PACE * (now - this.last);
      this.offset += Math.max(-most, Math.min(most, off));
      this.last = now;
      const t = now - this.offset - DELAY_MS;
      while (this.waiting.length && this.waiting[0].to <= t) this._take(this.waiting.shift().payload);
      const next = this.waiting[0];
      if (next && next.from < t) {
        const k = (t - next.from) / (next.to - next.from);
        for (const [name, spec] of Object.entries(next.payload)) {
          const p = this.poses.get(name), q = spec.pose;
          if (p && q && p.some((v, i) => v !== q[i])) glide(name, p, q, k);
        }
      }
    }
    const whole = this.whole;
    this.whole = {};
    return whole;
  }

  _take(payload) {
    for (const [name, spec] of Object.entries(payload)) {
      const prev = this.whole[name];
      this.whole[name] = prev && !prev.delete && !spec.delete ? Object.assign(prev, spec) : { ...spec };
      if (spec.delete) this.poses.delete(name);
      else if (spec.pose) this.poses.set(name, spec.pose);
    }
  }
}
