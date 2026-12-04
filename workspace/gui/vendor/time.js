// Time — how every page shows a time or a duration (one owner).
// Include via: <script src="/vendor/time.js"></script>  (before the page's
// own scripts; ES modules read it as window.DornaTime).
//
// Times come from the robot (epoch seconds from its server, ISO strings,
// or ms) and show in the viewer's time zone, 24-hour, the same on every
// page: the chat, run, files, devices, system.
//
//   DornaTime.clock(t)          "14:05" today · "Dec 3, 14:05" · "Dec 3 2025, 14:05"
//   DornaTime.clock(t, true)    with seconds: "14:05:09"
//   DornaTime.took(s)           a duration in words: "14 s" · "1 min 9 s" · "2 h 5 min"
//   DornaTime.timer(s)          a running clock: "1:05" · "1:02:03"
//   DornaTime.ago(t)            "just now" · "40 s ago" · "5 min ago" · "3 h ago" · "2 d ago", then clock(t)
(function () {
  // epoch seconds, epoch ms, an ISO string or a Date -> Date (or null)
  function toDate(t) {
    if (t == null || t === "") return null;
    if (t instanceof Date) return isNaN(t) ? null : t;
    if (typeof t === "number") return new Date(t < 1e12 ? t * 1000 : t);
    const d = new Date(String(t));
    return isNaN(d) ? null : d;
  }
  const p2 = (n) => String(n).padStart(2, "0");
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  function clock(t, seconds) {
    const d = toDate(t);
    if (!d) return "—";
    const hm = `${p2(d.getHours())}:${p2(d.getMinutes())}${seconds ? ":" + p2(d.getSeconds()) : ""}`;
    const now = new Date();
    if (d.toDateString() === now.toDateString()) return hm;
    const day = `${MON[d.getMonth()]} ${d.getDate()}`;
    return d.getFullYear() === now.getFullYear() ? `${day}, ${hm}` : `${day} ${d.getFullYear()}, ${hm}`;
  }

  function took(s) {
    s = Math.max(0, Math.round(Number(s) || 0));
    const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
    return h ? `${h} h ${m} min` : m ? (r && m < 10 ? `${m} min ${r} s` : `${m} min`) : `${r} s`;
  }

  function timer(s) {
    if (s == null) return null;
    s = Math.max(0, Math.floor(Number(s) || 0));
    const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
    return h ? `${h}:${p2(m)}:${p2(r)}` : `${m}:${p2(r)}`;
  }

  function ago(t) {
    const d = toDate(t);
    if (!d) return "—";
    const s = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (s < 10) return "just now";
    if (s < 60) return `${Math.floor(s)} s ago`;
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    if (s < 7 * 86400) return `${Math.floor(s / 86400)} d ago`;
    return clock(d);
  }

  window.DornaTime = { clock, took, timer, ago };
})();
