"""Where every solid stands — one owner for the viewer and the planner.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.scene_poses

Uses examples/shaker with 600 more tubes. Proves, in seconds and without a robot:
  - whatever attaches, moves, adds or removes a solid, from any code and with
    nobody told, the next pass has every solid where dorna2's own walk up the
    tree puts it, and solid._world_T is set on all of them
  - a pass reports the solids that moved and no others
  - abc_of / rmat_of are dorna2's rmat_to_abc / abc_to_rmat for many at once,
    at 0 and 180 degrees too, and poses_in is a pose in a frame
  - a solid whose rack was removed stays where it was
  - with threads attaching, adding, removing and moving the arm at once, and
    the connection lost on the way, the viewer ends with exactly the scene
"""
import copy, os, queue, random, sys, threading, time
import numpy as np, yaml
from dorna2.pose import T_to_xyzabc, xyzabc_to_T, rmat_to_abc, abc_to_rmat
from workspace.display import Display
from workspace.scene_poses import abc_of, poses_in, rmat_of
from workspace.workspace import Workspace

EX = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "examples", "shaker")
Display.start = lambda self: None      # the test runs the frame loop itself
ws = Workspace(config_path=[os.path.join(EX, f) for f in yaml.safe_load(open(EX + "/launch.yaml"))["scene"]], port=8992, project_dir=EX)
core, d, rng = ws.components["core"], ws.display, random.Random(7)
FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)

joints = [0.0] * 8
core.robot_api.joint = lambda: list(joints)
def solids(): return {f"{n}_{s}": o for n, c in list(ws.components.items()) for s, o in c.assembly.items()}
def gap(a, b): return float(np.abs(np.array(xyzabc_to_T(a)) - np.array(xyzabc_to_T(b))).max())
def wrong(poses):
    """The solids that do not stand where dorna2 puts them."""
    here = solids()
    return [k for k in here.keys() | poses.keys() if k not in poses or k not in here or gap(poses[k], here[k].pose()) > 1e-6]

# ── the bench: every anchor something hangs on takes more of the same ──
item, cfg = next((n, c) for n, c in ws.scene_cfg.items() if isinstance(c, dict) and str(c.get("type")).startswith("tube") and c.get("attach"))
rack = ws.components[cfg["attach"]["parent_name"]].assembly[cfg["attach"]["parent_solid"]]
places = [(s, a) for c in ws.components.values() for s in c.assembly.values() if getattr(s, "type", "").startswith(("rack", "fixture_plate", "shaker")) for a in s.children] + [(core.robot_flange, "output")]
notify, ws._notify_scene_changed = ws._notify_scene_changed, lambda: None      # 600 snapshots prove nothing
for i in range(600):
    ws.add_component(f"extra_{i}", {**copy.deepcopy(cfg), "attach": {**cfg["attach"], "offset": [0, 0, i, 0, 0, 0]}})
ws._notify_scene_changed = notify
def put(name):
    s, (p, a) = next(iter(ws.components[name].assembly.values())), rng.choice(places)
    s.attach_to(parent=p, parent_anchor=a, child_anchor=next(iter(s.anchors)), offset=[rng.uniform(-9, 9), 0, 0, 0, 0, rng.choice([0, 90, 180, 33.3])])

rev, poses, *_ = ws.compute_frame()
ok(f"the first pass has all {len(solids())} solids in place", not wrong(poses), wrong(poses)[:5])
rev, still, *_ = ws.compute_frame(None, rev)
ok("nothing moves: nothing is reported", not still, list(still)[:5])

bad, extra, unset = [], [], 0
for i in range(120):
    before = {k: s.pose() for k, s in solids().items()} if i % 10 == 0 else None
    if i % 3 == 0: joints[:] = [rng.uniform(-90, 90) for _ in range(6)] + [rng.uniform(0, 300), 0]
    if i % 3 == 1: put(f"extra_{rng.randrange(600)}")
    if i % 7 == 2:
        for c in ws.components.values():
            if hasattr(c, "toggle_range"): c.joint = rng.uniform(*sorted(c.toggle_range))
    if i % 2: ws.compute_collision_boxes(0.0)                    # the planner's pass in between hides nothing
    rev, moved, *_ = ws.compute_frame(None, rev)
    poses.update(moved)
    unset += sum(s._world_T is None or np.abs(s._world_T - ws.poses._W[j]).max() > 0 for j, s in enumerate(ws.poses._solids))
    if before is not None:
        bad += wrong(poses)
        extra += [k for k in moved if gap(before[k], moved[k]) == 0]
ok("120 changes nobody announced: every solid where dorna2's walk puts it", not bad, bad[:5])
ok("only what moved is reported", not extra, extra[:5])
ok("solid._world_T is set, and is the pass's own, on every solid", unset == 0, unset)

R = np.array([abc_to_rmat(v) for v in ([0, 0, 0], [180, 0, 0], [0, 180, 0], [0, 0, 180], [0, 127.27922061, 127.27922061], [0, 0, 179.9999], [1e-7, 0, 0],
              *[[rng.uniform(-170, 170) / 1.8 for _ in range(3)] for _ in range(300)])])
ok("abc_of is dorna2's rmat_to_abc", max(np.abs(a - np.array(rmat_to_abc(r))).max() for a, r in zip(abc_of(R), R)) < 1e-9)
local = np.concatenate([np.array([[rng.uniform(-500, 500) for _ in range(3)] for _ in R]), abc_of(R)], axis=1)
frames = [np.array(xyzabc_to_T([rng.uniform(-900, 900) for _ in range(3)] + [rng.uniform(-100, 100) for _ in range(3)])) for _ in R]
frames[0], local[0] = np.eye(4), 0.0
ok("rmat_of is dorna2's abc_to_rmat", max(np.abs(a - abc_to_rmat(p[3:])).max() for a, p in zip(rmat_of(local[:, 3:]), local)) < 1e-12)
ok("poses_in is a pose in a frame", max(np.abs(np.array(xyzabc_to_T(a)) - T @ np.array(xyzabc_to_T(list(p)))).max() for a, T, p in zip(poses_in(frames, local), frames, local)) < 1e-9)

# ── a rack goes, its item stays standing ──
base = cfg["attach"]["parent_name"]
s = next(iter(ws.components["extra_1"].assembly.values()))
s.attach_to(parent=rack, parent_anchor=cfg["attach"]["parent_anchor"], child_anchor=cfg["attach"]["child_anchor"])
_, p0, *_ = ws.compute_frame(); k = next(k for k in p0 if k.startswith("extra_1_"))
kept = ws.components.pop(base); _, p1, *_ = ws.compute_frame()
ok("a solid whose rack is gone stays where it was", gap(p0[k], p1[k]) == 0 and s._world_T is not None)
ws.components[base] = kept

# ── a viewer, while everything happens at once ──
class Wire:
    """The viewer server: applies what it gets in order, answers a little later."""
    def __init__(self): self.connected, self.q, self.state, self.n, self.spans = True, queue.Queue(), {}, 0, []; threading.Thread(target=self.run, daemon=True).start()
    def emit(self, _ev, data, callback=None):
        if self.connected: self.q.put((copy.deepcopy(data), callback))
    def run(self):
        while True:
            (payload, span), ack = self.q.get(); self.n += 1; self.spans.append(span)
            for k, v in payload.items():
                if v.get("delete"): self.state.pop(k, None)
                else: self.state.setdefault(k, {}).update(v)
            time.sleep(0.004)
            if self.connected: ack()
on_connect = d.sio.handlers["/"]["connect"]
d.sio = wire = Wire(); stop = threading.Event(); errors = []
def again(fn):
    def run():
        while not stop.is_set():
            try: fn()
            except Exception as e: errors.append(repr(e)); return
    return threading.Thread(target=run, daemon=True)
def arm(): joints[:] = [v + rng.uniform(-1, 1) for v in joints[:7]] + [0]; time.sleep(0.002)
def attach(): put(f"extra_{rng.randrange(300)}"); time.sleep(0.001)
def come_and_go():
    n = f"extra_{rng.randrange(300, 600)}"
    if n in ws.components: ws.remove_component(n)
    else: ws.add_component(n, copy.deepcopy(cfg))
    time.sleep(0.02)
def plan(): ws.compute_collision_boxes(0.0); time.sleep(0.005)
d.send_snapshot()
work = [again(f) for f in (arm, attach, come_and_go, plan)]; loop = threading.Thread(target=d._loop, daemon=True)
for t in work + [loop]: t.start()
time.sleep(5)
wire.connected = False; time.sleep(0.5); wire.state.clear(); wire.connected = True; on_connect()   # a frame was on its way: its ack never comes
time.sleep(5); stop.set()
for t in work: t.join()
time.sleep(2); d._stop_event.set(); loop.join()
state = {k: v for k, v in wire.state.items() if k != "__joints__"}
ok("no thread failed", not errors, errors)
bad = wrong({k: v["pose"] for k, v in state.items()})
ok(f"after {wire.n} messages and a lost connection the viewer has exactly the scene ({len(state)} solids)", wire.n > 100 and not bad, (len(bad), bad[:5]))
ok("and a model for every one of them", all("meshUrl" in v for v in state.values()))
ok("every message says when it is from, and none goes back in time", all(a < b for a, b in wire.spans) and all(p[1] <= q[0] for p, q in zip(wire.spans, wire.spans[1:])))
ok("the joints chip shows the last joints", wire.state["__joints__"]["joints"] == [round(v, 2) for v in joints], wire.state["__joints__"])

print("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}", flush=True)
os._exit(1 if FAILS else 0)
