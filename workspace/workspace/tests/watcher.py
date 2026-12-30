"""Watchers (workspace.bt.watcher) — something seen beside the run halts
the robot, and Resume goes on. In simulation, two halves that can run at
the same time, under a minute each.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.watcher 1
    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.watcher 2

A copy of examples/recovery (tube: rack -> decapper -> rack; Place has an
``on_stop``), run by the real launcher and engine. The camera is a fake
that "sees" a hand on command, while a motion plays: the simulator's halt
stops it where it is, as the controller does (-600).
"""
import importlib, os, shutil, sys, tempfile, threading, time
os.environ["OMP_NUM_THREADS"] = "1"      # two halves at once: before numpy loads
import yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace import simclock
from workspace.bt import Watcher
from workspace.bt.launcher import load_recipes, run_protocol

HALF = int(sys.argv[1])
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
P = os.path.join(tempfile.mkdtemp(prefix="watcher_"), "p")
shutil.copytree(os.path.join(ROOT, "examples", "recovery"), P,
                ignore=shutil.ignore_patterns("log", "records", "replays", "core", "__pycache__"))
files = []
for rel in yaml.safe_load(open(P + "/launch.yaml"))["scene"]:
    out = os.path.join(P, os.path.basename(rel).replace(".j2", ".yaml"))
    yaml.safe_dump(yaml.safe_load(render_file(os.path.join(P, rel))), open(out, "w"), sort_keys=False)
    files.append(out)
ws = Workspace(config_path=files, port=8978 + HALF, project_dir=P)
core, rt = ws.components["core"], ws.rt
assert core._simulation_mode
simclock.set_speed(16)
SIM = object.__getattribute__(core.robot_api, "_api")
RCP = load_recipes(ws, core, P + "/recipes.j2")
sys.path.insert(0, P)
A = importlib.import_module("actions")

FAILS, T0 = [], time.time()
def ok(label, c, x=""):
    print(f"{time.time() - T0:4.0f} s  " + ("PASS " if c else "FAIL ") + label, "" if c else x, flush=True)
    if not c: FAILS.append(label)

# ── the camera, the robot ─────────────────────────────────────────────
class Camera:
    simulation, confirm = False, 2
    hand = blink = broken = False
    n = 0
    class camera: name = "inspection_oak_w_1"
    own, outlines, size, preset = None, [], [4000, 3000], {"config": "/p/vision/hand.yaml"}
    def find_area(self):
        self.outlines = [self.own["corners"]] if self.own else [[[0, 0], [9, 0], [9, 9]], [[5, 5], [8, 5], [8, 8]]]
        return "own" if self.own else "plates"
    def view(self, after):
        if self.broken: raise ConnectionError("no camera")
        time.sleep(0.02); return b"live", time.time()
    def look(self, after):
        time.sleep(0.02); self.n += 1
        if self.broken: raise ConnectionError("no camera")
        seen = self.hand or (self.blink and self.n % 2 == 0)
        return ([{"cls": "hand", "conf": 0.9, "corners": [[1, 1], [2, 1], [2, 2]]}] if seen else []), (b"jpeg" if seen else None), time.time()
CAM = RCP["hand_watcher"] = Camera()

class HandWatcher(Watcher):
    recipe, name, title, text = "hand_watcher", "Hand watcher", "Hand on the bench", "Take the hand out."
A.WATCHERS = [HandWatcher]

halted = threading.Event()
halts = []
_halt = SIM.halt
def halt(*a, **k): _halt(*a, **k); halts.append(time.time()); halted.set(); return 2
SIM.halt = halt
trips = []                      # (action, the motion's place in it, the reply, keep the hand there)
leaf_name = lambda: getattr(getattr(threading.current_thread(), "_bt_leaf", None), "name", "")
count, replies = {}, []
def spy(name, real):
    def f(*a, **k):
        leaf = leaf_name(); count[leaf] = count.get(leaf, 0) + 1
        if trips and leaf.startswith(trips[0][0]) and count[leaf] == trips[0][1]:
            _, _, reply, keep = trips.pop(0)
            halted.clear(); CAM.hand = True
            if reply == -600:                           # the simulator's own: slow, so that it still plays
                simclock.set_speed(0.25); got = real(*a, **k); simclock.set_speed(16)
                replies.append(got)
            else:
                halted.wait(5); got = reply
            CAM.hand = keep
            return got
        return real(*a, **k)
    return f
for n in ("lmove", "jmove", "smove", "tmove", "clmove", "cjmove"):
    if hasattr(SIM, n): setattr(SIM, n, spy(n, getattr(SIM, n)))

notes, steps = [], []
_notice, _step = rt.notice, rt.step
rt.notice = lambda title, text="", **k: (notes.append((title, text, k)) if title else None, _notice(title, text, **k))[1]
rt.step = lambda label, *a, **k: (steps.append(label), _step(label, *a, **k))[1]

class Run:
    def __init__(s, *stops):
        rt.reset(); ws.reset_scene(); core.tail_consume()
        trips[:] = list(stops); count.clear(); replies.clear(); notes.clear(); steps.clear(); halts.clear()
        CAM.hand = CAM.blink = CAM.broken = False
        s.status = None; rt.start(); rt.mark_running()
        def go(): s.status = run_protocol(ws, core, A, recipes=RCP, project_name="watcher", tick_hz=50, tube_count=1)
        s.t = threading.Thread(target=go, daemon=True); s.t.start()
    def until(s, fn, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout and s.t.is_alive():
            if fn(): return True
            time.sleep(0.01)
        return bool(fn())
    def asked(s): return s.until(lambda: rt.paused and rt._paused_threads and notes)
    def go_on(s, fn):
        n = len(notes); fn(); s.until(lambda: not rt.paused or len(notes) != n, 5)
    def end(s):
        s.t.join(40)
        if s.t.is_alive(): print("   still running:", steps[-3:], notes[-1:], flush=True); rt.kill("test"); s.t.join(10); return None
        return s.status.name

r = Run(); st = r.end(); n = dict(count)
ok("nothing seen: the run is as ever, no halt", st == "SUCCESS" and not halts and not notes, (st, notes))
place = next(k for k in n if k.startswith("place"))

if HALF == 1:
    for which in range(1, n[place] + 1):
        r = Run(("place", which, -600, False)); a = r.asked()
        ok(f"Place, motion {which} of {n[place]}: halted, the watcher's question with the picture",
           a and halts and notes[-1][0] == "Hand on the bench" and "Take the hand out" in notes[-1][1]
           and "larm" not in notes[-1][1] and notes[-1][2].get("img") == b"jpeg", notes[-1:])
        ok("... the simulated robot really stopped in it, and asked ONCE", replies == [-600] and len(notes) == 1
           and sum(s.startswith("Hand on the bench") for s in steps) == 1, (replies, notes))
        here = list(SIM.joints); time.sleep(0.2)
        ok("... nothing moves before the answer", here == list(SIM.joints))
        r.go_on(rt.resume); st = r.end()
        ok("... Resume: the step finishes, it did not fail (no on_stop), no second question", st == "SUCCESS" and not any("ends as" in s for s in steps)
           and len(notes) == 1, (st, notes, steps[-3:]))

    r = Run(("place", n[place] - 1, -600, False)); r.asked()
    if rt.clear_offered:
        r.go_on(rt.clear); a = r.asked(); ok("inside a station, Clear: the robot is out", a and "is out" in notes[-1][0], notes[-1:])
    else: ok("inside a station Clear is offered", False, notes[-1:])
    r.go_on(rt.resume); ok("... Resume: finished", r.end() == "SUCCESS", steps[-3:])

if HALF == 2:
    # beside the run: nothing moves, a motion, and several calls that are one (the scanner's turn)
    def beside(work):
        rt.reset(); core.tail_consume(); notes.clear(); steps.clear(); rt.start(); rt.mark_running(); box = []
        t = threading.Thread(target=lambda: box.append(work()), daemon=True); t.start(); time.sleep(0.15)
        t0 = time.time(); rt.halt_robot("Hand", "Take it out.", img=b"jpeg"); took = time.time() - t0
        while not (rt._paused_threads and notes) and time.time() - t0 < 5: time.sleep(0.01)
        time.sleep(0.2); asked = list(notes); rt.resume(); t.join(20); return box, asked, took
    box, asked, _ = beside(lambda: [rt.sleep(0.05) for _ in range(120)] and "done")
    ok("nothing moves: one card, Press Resume, the run goes on", box == ["done"] and len(asked) == len(notes) == 1 and asked[0][1].endswith("Press Resume."), (box, notes))
    simclock.set_speed(1); home = list(SIM.joints); there = list(home); there[0] += 40
    box, asked, took = beside(lambda: rt.jmove(joint=there, vel=20, accel=200, jerk=2000))
    ok("a direct move: halted at once (%.0f ms), one card, Resume finishes it" % (took * 1000), box == [2] and took < 0.3 and len(asked) == len(notes) == 1
       and "finishes the move" in asked[0][1] and max(abs(p - q) for p, q in zip(SIM.joints, there)) < 1e-6, (box, notes))
    from workspace.runtime import WatcherHalt
    def turn():                             # its move returns at once; reads go on until it is halted
        try:
            with rt.raising(), rt.one_command():
                h = rt._halts
                while rt._halts == h: rt.checkpoint(); time.sleep(0.02)
                rt.sleep(0.05)
                raise rt._fault(-600, "jmove", True)
        except WatcherHalt as f: return rt.ask_operator(f.title, "its own question", img=f.img)
    box, asked, took = beside(turn)
    ok("the scanner's turn: ends before the pause holds it, asks once, itself", box == ["resume"] and [n[1] for n in asked] == ["its own question"] == [n[1] for n in notes], (box, notes))
    simclock.set_speed(16)

    r = Run(("place", 1, 2.0, False)); a = r.asked()
    ok("a reply of 2 to a halted motion is a stop too", a and notes[-1][0] == "Hand on the bench"); r.go_on(rt.resume); ok("... finished", r.end() == "SUCCESS")

    r = Run(("place", 1, -600, True)); r.asked(); k = len(halts); r.go_on(rt.resume)
    ok("still there after Resume: stopped again", r.until(lambda: len(halts) > k and rt.paused), halts)
    CAM.hand = False; r.asked(); r.go_on(rt.resume); ok("... gone: finished", r.end() == "SUCCESS", steps[-3:])

    r = Run(); CAM.blink = True; st = r.end()
    ok("every other photo only: no stop (two in a row)", st == "SUCCESS" and not halts, halts)

    r = Run(); r.until(lambda: rt.watchers); rt.watchers.switch("HandWatcher", False)
    time.sleep(0.1); CAM.hand = True; st = r.end()
    ok("switched off: no stop", st == "SUCCESS" and not halts, halts)
    r = Run(); r.until(lambda: rt.watchers); shown = rt.watchers.all[0].shown(); r.until(lambda: rt.watchers and rt.watchers.all[0].state == "off", 2)
    ok("... and off in the next run too", not shown["on"], shown)
    rt.watchers.switch("HandWatcher", True); CAM.hand = True
    ok("switched on again: stops", r.until(lambda: bool(halts) and rt.paused), halts); CAM.hand = False
    r.until(lambda: not rt._under_way and (not rt.paused or rt._paused_threads)); time.sleep(0.3); rt.resume(); ok("... finished", r.end() == "SUCCESS")

    r = Run(); CAM.broken = True; r.until(lambda: any("NOT watching" in s for s in steps)); CAM.broken = False
    ok("a camera that fails: said once, watching again, the run goes on",
       r.until(lambda: any("watching again" in s for s in steps), 10) and r.end() == "SUCCESS" and sum("NOT watching" in s for s in steps) == 1, steps)
    r = Run(); r.until(lambda: rt.watchers and rt.watchers.all[0].state == "watching"); w = rt.watchers.all[0]
    import asyncio, json, urllib.request, tornado.web
    from workspace.runtime_server import WatchViewHandler
    async def serve():                              # the test has no runtime server: this page of it
        tornado.web.Application([(r"/watch/(\w+)", WatchViewHandler, dict(rt=rt))]).listen(8978 + HALF, "127.0.0.1")
        await asyncio.Event().wait()
    threading.Thread(target=lambda: asyncio.run(serve()), daemon=True).start(); time.sleep(0.3)
    def live(key):
        try: r = urllib.request.urlopen(f"http://127.0.0.1:{8978 + HALF}/watch/{key}?after=0", timeout=5); return r.status, r.read(), r.headers
        except urllib.error.HTTPError as ex: return ex.code, None, None
    CAM.hand = True; r.until(lambda: w.found); s, jpeg, h = live("HandWatcher"); CAM.hand = False
    ok("the live picture, with when it was taken and what is found", s == 200 and jpeg == b"live" and time.time() - float(h["X-Taken"]) < 1
       and json.loads(h["X-Found"]) == [[[1, 1], [2, 1], [2, 2]]], (s, jpeg, h and h.items()))
    ok("... no such watcher: 404", live("Nobody")[0] == 404)
    CAM.broken = True; ok("... the camera does not answer: 503", live("HandWatcher")[0] == 503); CAM.broken = False
    r.asked() if halts or rt.paused else None; rt.resume() if rt.paused else None
    n = []; pub = rt.watchers.publish; rt.watchers.publish = lambda: (n.append(1), pub())
    r.until(lambda: w.state == "watching", 5); n.clear(); time.sleep(0.5)
    ok("nothing changes: nothing is published", len(n) <= 1, n)
    ok("the plates are shown", w.shown()["area"] == "plates" and len(w.shown()["corners"]) == 2, w.shown())
    f = rt.watchers.set_area("HandWatcher", {"corners": [[1, 1], [7, 1], [7, 7]], "inv": 0, "crop": 1})
    ok("an area drawn during the run is used at once, and its file is named", f == "/p/vision/hand.yaml" and
       r.until(lambda: w.area == "own", 3) and w.shown()["corners"] == [[[1, 1], [7, 1], [7, 7]]], w.shown())
    rt.watchers.set_area("HandWatcher", None); ok("... back to the plates", r.until(lambda: w.area == "plates", 3)); r.end()
    ok("the run is over: nothing watches", rt.watchers is None and not [t for t in threading.enumerate() if t.name.startswith("watcher-") and t.is_alive() and not t.join(1) and t.is_alive()])

print(f"\n{time.time() - T0:.0f} s", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
sys.stdout.flush(); os._exit(1 if FAILS else 0)
