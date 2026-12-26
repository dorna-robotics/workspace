"""tmove — a planned path as ONE pre-timed trajectory (components/core/tmove).

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.tmove

Uses examples/base in simulation. Proves, in seconds and without a robot:
  - the planner's kinematics (Core._tmove_fk) are the scene tree's, at five poses
  - Core.tmove_plan: the samples start and end on the path's ends, the motion the
    controller makes from them is inside BOTH limit sets (joints and tool), and
    the limits are used (the worst ratio is close to 1)
  - a sharp corner becomes one curve that stays within the blend radius
  - the same inputs give the same samples, and the second call is a cache hit
  - the checks run on a cache hit too: a tampered row is refused
  - the timing is cached apart from the scene: the same hop under a different
    collision envelope, and a fresh path vs its 0.001-rounded replay, solve nothing
  - every sample is inside the planner's joint and rail ranges: a motion that would
    leave them is refused
  - near match (smove's chain-cache rule and tolerance): a start a hair off is
    timed with the cached time law, starts exactly there, writes nothing; past
    the tolerance it is solved
  - a corner curve the collision gate refuses is tried at half, a quarter and
    an eighth of the radius before the corner is kept sharp
  - targets relative to "here" (rotate, the screw verbs' offsets off the tool
    pose) are built where the robot was sent (core._live_joints /
    tree_at_reference), not on the noisy joint reading
  - j7 is held: no planned motion moves it and no cache (tmove, path, fold,
    traj, motion book) keys or matches on it
  - the cache key does not move with floating-point noise: the same request at
    twelve robot poses, and with a tool pose that carries 1e-14 of noise, is solved once
  - a tmove that was interrupted (a halt, an alarm) is continued on the same curve
    from where the robot stopped; a robot that is off the curve is refused
  - a travel of a fraction of a degree can be timed
  - the simulator plays the samples as the controller does: same curve, same time,
    and refuses a first sample that is not where it stands
  - the recipe's tmove primitive runs end to end (Recipe._run_path_motion) and
    starts from the controller's COMMANDED position, not from the joint reading
  - RobotStation.tmove: refuses an older firmware, refuses a first sample that is
    not the commanded position, sends one message with dt / stop_t / samples otherwise
"""
import json, os, pathlib, tempfile, time
import numpy as np, yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace.components.core.robot_station import RobotStation
from workspace.runtime import RobotFault
from workspace.components.core.tmove import follower, validate, tmj_tool

EX = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "examples", "base")
S = tempfile.mkdtemp(prefix="tmove_")
files = []
for rel in yaml.safe_load(open(EX + "/launch.yaml"))["scene"]:
    out = os.path.join(S, os.path.basename(rel).replace(".j2", ".yaml"))
    yaml.safe_dump(yaml.safe_load(render_file(os.path.join(EX, rel))), open(out, "w"), sort_keys=False); files.append(out)
ws = Workspace(config_path=files, port=8995, project_dir=EX); core = ws.components["core"]
assert core._simulation_mode
SIM = object.__getattribute__(core.robot_api, "_api")
FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)
def stand(J):
    SIM.joints = [float(v) for v in J]
# the station's own caches are not this test's to write: a scratch folder
core._core_dir = lambda: pathlib.Path(S)

# ── kinematics ────────────────────────────────────────────────────────
fk = core._tmove_fk(); worst = 0.0
for J in ([0, 0, 0, 0, 0, 0, 0, 0], [30, 20, -40, 10, 50, 60, 100, 0], [-45, 35, -60, 25, -70, 15, 300, 0], [10, 60, -30, -40, 20, 90, -150, 0], [-90, 75, -120, 0, -43, 2, -14.5, 0]):
    stand(J); ws.compute_collision_boxes(0.0)
    worst = max(worst, float(np.abs(fk([J])[0] - np.array(core.robot_flange._world_T)).max()))
ok("kinematics: the planner's flange frame is the scene tree's at five poses (worst %.1e)" % worst, worst < 1e-6, worst)

# ── plan ──────────────────────────────────────────────────────────────
CAPS = [[225, 1000, 6000], [150, 1000, 6000], [320, 1600, 6000], [200, 600, 3000], [240, 800, 3000], [240, 800, 3000], [600, 1600, 6000], [200, 600, 3000]]
TCP = [1000, 2000, 8000]
PTS = [[0, 30, -60, 0, -30, 0, 0, 0], [25, 30, -60, 0, -30, 0, 60, 0], [25, 55, -85, 0, -30, 0, 60, 0]]
stand(PTS[0])
t0 = time.time(); S1, dt = core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=10); t_solve = time.time() - t0
q = np.array(S1)
ok("plan: %d samples every %.2f s, %.2f s of motion, solved in %.1f s" % (len(q), dt, follower.duration(len(q), dt), t_solve), len(q) > 10 and dt == core.TMOVE_DT)
ok("plan: first sample = the path's start, last sample = its end", np.abs(q[0] - PTS[0]).max() < 1e-9 and np.abs(q[-1] - PTS[-1]).max() < 1e-9, (q[0], q[-1]))
jr = validate.executed_ratios(q, dt, np.array(CAPS, float))
from workspace.components.core.tmove import tool as tmove_tool
from dorna2.pose import xyzabc_to_T
_, ct, _ = ws.compute_collision_boxes(0.0)
tool = tmove_tool.carried(fk, [("%s:%s" % (b.get("componentName"), b.get("solidName")), np.array(xyzabc_to_T(list(b["pose"]))), b["scale"]) for b in ct], [0, 0, 0], TCP)
tr, _pt, _qty = tmj_tool.tool_executed(q, dt, tool)
ok("limits: joints at most %.3f x, tool at most %.3f x (speed %.0f mm/s, accel %.0f, jerk %.0f) on %d carried points" % (jr.max(), tr.max(), tr[0] * TCP[0], tr[1] * TCP[1], tr[2] * TCP[2], len(tool["points"])),
   jr.max() <= 1.0 + 1e-9 and tr.max() <= 1.0 + 1e-9, (jr, tr))
ok("limits are used: the worst ratio is above 0.9", max(jr.max(), tr.max()) > 0.9, (jr.max(), tr.max()))

# ── the corner: one curve inside the blend radius ─────────────────────
X = follower.curve(S1, dt, 0.001)
def flange(J): return fk(J)[:, :3, 3]
F = flange(X); c = flange([PTS[1]])[0]
seg = lambda a, b: np.linspace(a, b, 400)
legs = np.vstack([flange(seg(np.array(PTS[0], float), np.array(PTS[1], float))), flange(seg(np.array(PTS[1], float), np.array(PTS[2], float)))])
off = np.array([np.linalg.norm(legs - p, axis=1).min() for p in F[::20]])
near = np.linalg.norm(F - c, axis=1).min()
ok("corner: the path is rounded (passes %.1f mm from the corner point) and never leaves the legs by more than the radius (worst %.1f mm)" % (near, off.max()), 1.0 < near < 100.0 and off.max() < 100.0, (near, off.max()))
from workspace.components.core.tmove import shape as _shape
seen = []
def gate(curve, sharp):                                  # refuses every curve that reaches further than 60 mm from the corner
    seen.append(1); return float(np.linalg.norm(flange(curve) - c, axis=1).max()) <= 60.0
Kh, reph = _shape.corner_rule(np.array(PTS, float), 100.0, fk, np.zeros(3), check=gate)
far = float(np.linalg.norm(flange(Kh[1:-1]) - c, axis=1).max())    # the curve: everything between the path's two ends
ok("corner: a curve the gate refuses at 100 mm is tried at 50 mm, which passes (%d checks, report %s, curve within %.1f mm of the corner)" % (len(seen), reph["smaller"], far),
   reph["curves"] == 1 and reph["smaller"] == [[[1], 50.0]] and not reph["kept"] and len(seen) == 2 and far <= 60.0, reph)
seen.clear()
Kx, repx = _shape.corner_rule(np.array(PTS, float), 100.0, fk, np.zeros(3), check=lambda cv, sh: (seen.append(1), False)[1])
ok("corner: refused at 100, 50, 25 and 12.5 mm, the corner stays sharp (%d checks)" % len(seen),
   repx["kept"] == [[1]] and repx["curves"] == 0 and len(seen) == 1 + len(_shape.SHRINK) and np.abs(Kx - np.array(PTS, float)).max() == 0.0, repx)

# ── same inputs, same samples; second call is a cache hit ─────────────
stand(PTS[0]); t0 = time.time(); S2, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=10); t_hit = time.time() - t0
ok("cache: the second call returns the same samples in %.0f ms" % (t_hit * 1000), S2 == S1 and t_hit < 1.0, t_hit)
lines = [json.loads(l.partition(" ")[2]) for l in open(core._tmove_cache_path) if l[:1] != "{"]
ok("cache: three rows on disk — the trajectory (with its path, carried points and time law), the request that points at it, the near list",
   len(lines) == 3 and lines[0]["s"] == S1 and sorted(lines[0]) == ["kn", "law", "pts", "s"] and list(lines[1]) == ["t"] and list(lines[2]) == ["n"], [list(r) for r in lines])
key = next(k for k, v in core._tmove_cache.items() if v.startswith('{"s"')); row = json.loads(core._tmove_cache[key]); row["s"][len(S1) // 2][0] += 0.5
core._tmove_cache[key] = json.dumps(row)
try:
    core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=10); refused = None
except RuntimeError as ex:
    refused = str(ex)
ok("cache: a tampered row is refused by the checks (%s)" % refused, refused is not None and "limit" in refused)
core._tmove_cache[key] = json.dumps({"s": S1})
core._tmove_cache = None; core._tmove_cache_init()
ok("cache: reloaded from disk after a restart", len(core._tmove_cache) == 3 and json.loads(core._tmove_cache[key])["s"] == S1, list(core._tmove_cache))
# the timing does not depend on the scene: another envelope re-checks the corner curve and finds the same timing
import workspace.components.core.tmove.tmj_lazy as _lazy
solves = []; _plan = _lazy.plan
_lazy.plan = lambda *a, **k: (solves.append(1), _plan(*a, **k))[1]
t0 = time.time(); S5, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=14); t5 = time.time() - t0
ok("cache: the same hop under another collision envelope solves nothing (%.0f ms), same samples" % (t5 * 1000), S5 == S1 and not solves, (len(solves), t5))
fresh = [[v + 0.00003 for v in PTS[0]]] + [[v + 0.0004 for v in p] for p in PTS[1:]]   # a fresh solve's digits, a start off in the 5th decimal
S6, _ = core.tmove_plan(fresh, CAPS, TCP, 100.0, padding=10)
ok("cache: a path, its 0.001-rounded replay and a start 0.00003 away are one path (no solve, same samples)", S6 == S1 and not solves, len(solves))
j5i = core.j5_infinite; core.j5_infinite = True
for k in (1, 3, 5):                                     # the wrist wound k turns (the barcode spin winds it every run)
    wound = [p[:5] + [p[5] + 360.0 * k + 0.0001] + p[6:] for p in PTS]
    Sw, _ = core.tmove_plan(wound, CAPS, TCP, 100.0, padding=10)
    ok("cache: the same path with the wrist %d turn(s) wound is the same request (no solve, same samples + %d turns)" % (k, k),
       not solves and np.abs(np.array(Sw) - np.array(S1) - np.array([0, 0, 0, 0, 0, 360.0 * k, 0, 0])).max() < 1e-9, len(solves))
core.j5_infinite = j5i
# smove's near match: a start a hair off (past the 0.001 grid, inside CHAIN_CACHE_PT_TOL) is timed with the cached law
rows0 = sum(1 for _ in open(core._tmove_cache_path)); tol = core.CHAIN_CACHE_PT_TOL
nearby = [[v + 0.5 * tol for v in PTS[0][:7]] + [0]] + PTS[1:]
t0 = time.time(); Sn, _ = core.tmove_plan(nearby, CAPS, TCP, 100.0, padding=10); t_near = time.time() - t0
dn, d1 = follower.duration(len(Sn), dt), follower.duration(len(S1), dt)
ok("cache: a start %.2f off (inside the %.1f near tolerance) is timed like the cached path — no solve, %.0f ms, starts exactly there, %.2f s vs %.2f s, inside the limits" % (0.5 * tol, tol, t_near * 1000, dn, d1),
   not solves and Sn[0] == [round(v, 3) + 0.0 for v in nearby[0]] and Sn[-1] == S1[-1] and abs(dn - d1) < 0.05 and t_near < 1.0, (len(solves), Sn[0], dn, d1))
ok("cache: a near hit writes nothing (smove's rule: no near-duplicate rows)", sum(1 for _ in open(core._tmove_cache_path)) == rows0)
far = [[v + 3 * tol for v in PTS[0][:7]] + [0]] + PTS[1:]
core.tmove_plan(far, CAPS, TCP, 100.0, padding=10)
ok("cache: a start %.1f off (past the tolerance) is solved" % (3 * tol), len(solves) == 1, len(solves))
solves.clear()
ok("a robot 0.00004 from the path's end has nothing to do (no solve)", core.tmove_plan([[v + 0.00004 for v in PTS[-1]], PTS[-1]], CAPS, TCP, 100.0, padding=10) == ([], dt) and not solves, len(solves))

# ── no envelope, no rounding; tighter limits, longer motion ───────────
S3, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=None)
near3 = np.linalg.norm(flange(follower.curve(S3, dt, 0.001)) - c, axis=1).min()
ok("no envelope given: the corner is not rounded (passes %.2f mm from the corner point)" % near3, near3 < 1.0, near3)
S3b, _ = core.tmove_plan(PTS, CAPS, TCP, 0.0, padding=10)
ok("radius 0: the same bare path, from the cache", S3b == S3 and len(solves) == 1, len(solves))
half = [[r[0] * .5, r[1] * .25, r[2] * .125] for r in CAPS]
S4, _ = core.tmove_plan(PTS, half, [TCP[0] * .5, TCP[1] * .25, TCP[2] * .125], 100.0, padding=10)
ok("speed factor 0.5 on both limit sets: %.2f s -> %.2f s (twice the time)" % (follower.duration(len(S1), dt), follower.duration(len(S4), dt)),
   abs(follower.duration(len(S4), dt) / follower.duration(len(S1), dt) - 2.0) < 0.05)
ok("already at the end: nothing to send", core.tmove_plan([PTS[0], PTS[0]], CAPS, TCP, 100.0, padding=10) == ([], dt))

# ── joint and rail ranges ─────────────────────────────────────────────
lo, hi = [float(v) for v in core.planner.limit_n], [float(v) for v in core.planner.limit_p]
ramp = [[hi[0] - 5.0 + 6.0 * (0.5 - 0.5 * np.cos(np.pi * i / 400)), 30, -60, 0, -30, 0, 0, 0] for i in range(401)]     # slow and smooth, 1 deg past j0's range
def refused_by(fn):
    try:
        fn(); return None
    except RuntimeError as ex:
        return str(ex)
r = refused_by(lambda: core.tmove_check(ramp, dt, ramp[0], np.array(CAPS, float), tool))
ok("range: samples that go 1 deg past joint 0's range (%g .. %g) are refused (%s)" % (lo[0], hi[0], r), r is not None and "joint 0" in r and "range" in r, r)
inside = [[p[0] - 1.5] + p[1:] for p in ramp]
ok("range: the same motion 1.5 deg lower, wholly inside, passes", refused_by(lambda: core.tmove_check(inside, dt, inside[0], np.array(CAPS, float), tool)) is None)
r = refused_by(lambda: core.tmove_plan([[0, 30, -60, 0, -30, 0, hi[6] - 40, 0], [0, 30, -60, 0, -30, 0, hi[6] + 4, 0]], CAPS, TCP, 100.0, padding=10))
ok("range: a path that ends 4 mm past the rail's range (%g .. %g) is refused, nothing to send (%s)" % (lo[6], hi[6], r), r is not None and "the rail" in r, r)

# ── the cache key does not move with floating-point noise ─────────────
TP = [119.0, 0.0, 82.5, 0.0, 180.0, 0.0]; rng = np.random.default_rng(5)
stand(PTS[0]); solves.clear(); Sa, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, tool_pose=TP, padding=10); same = True
for k in range(12):
    noisy = [v + float(rng.uniform(-1, 1)) * 1e-14 for v in TP]
    stand(PTS[0]); ws.compute_collision_boxes(0.0)
    Sk, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, tool_pose=noisy, padding=10); same = same and Sk == Sa
ok("cache: a tool pose that arrives off the scene tree with 1e-14 of noise is the same request, twelve times (one solve, same samples)", same and len(solves) == 1, len(solves))
from workspace.components.core.tmove import shape
keys = set()
for k in range(12):                                     # the scene tree at twelve robot poses: the planner's kinematics and the shaped path are the same
    stand([float(rng.uniform(-40, 40)), float(rng.uniform(10, 60)), float(rng.uniform(-90, -30)), 0.0, float(rng.uniform(-60, 0)), float(rng.uniform(-60, 60)), float(rng.uniform(0, 300)), 0.0])
    ws.compute_collision_boxes(0.0)
    keys.add(json.dumps(shape.corner_rule(np.array(PTS, float), 100.0, core._tmove_fk(), np.array(TP[:3]))[0].tolist()))
_, ct12, _ = ws.compute_collision_boxes(0.0)
ok("cache: the shaped path is bit for bit the same with the robot standing at twelve different poses", len(keys) == 1, len(keys))

# ── the simulator plays it as the controller does ─────────────────────
stand(PTS[0]); seen = []
import threading
stop = threading.Event()
def watch():
    while not stop.is_set():
        seen.append(list(SIM.joints)); time.sleep(0.004)
th = threading.Thread(target=watch); th.start()
t0 = time.time(); rc = SIM.tmove(S1, dt=dt, stop_t=0.3); took = time.time() - t0; stop.set(); th.join()
seen = np.array(seen); X120 = follower.curve(S1, dt, 1.0 / SIM.INTERP_FREQ)   # the sim shows the curve at its own tick
far = max(float(np.abs(X120 - p).max(axis=1).min()) for p in seen[::5])
ok("simulator: returns 2, ends on the last sample, takes %.2f s for a %.2f s trajectory" % (took, follower.duration(len(S1), dt)),
   rc == 2 and np.abs(np.array(SIM.joints) - q[-1]).max() < 1e-9 and abs(took - follower.duration(len(S1), dt)) < 0.15, took)
ok("simulator: every pose it showed is on the controller's curve (worst %.1e)" % far, far < 1e-6, far)

# ── the recipe's tmove primitive, end to end ──────────────────────────
from workspace.recipes.recipe import Recipe
rec = Recipe(ws, core, speed_factor=0.5); stand(PTS[0]); sent = []; _sim_tmove = SIM.tmove
SIM.tmove = lambda samples, **k: (sent.append(samples), _sim_tmove(samples, **k))[1]
reading = [PTS[0][0] + 0.3] + PTS[0][1:]            # what the encoders say while the arm settles: 0.3 deg off the command
with ws.rt.operator_call():
    t0 = time.time(); rec._run_path_motion(ws.rt, [reading] + PTS[1:], rec.jmove_vaj, "tmove", padding=10, blend=100.0); took = time.time() - t0
ok("recipe: the trajectory starts on the controller's commanded position, not on the joint reading 0.3 deg away",
   len(sent) == 1 and np.abs(np.array(sent[0][0]) - PTS[0]).max() < 1e-9, sent and sent[0][0])
stand(PTS[0])
try:
    with ws.rt.operator_call(): rec._run_path_motion(ws.rt, [[PTS[0][0] + 3.0] + PTS[0][1:]] + PTS[1:], rec.jmove_vaj, "tmove", padding=10, blend=100.0)
    far_start = None
except RuntimeError as ex:
    far_start = str(ex)
ok("recipe: a path that starts 3 deg from the commanded position is refused (%s)" % far_start, far_start is not None and len(sent) == 1)
SIM.joints = [float(v) for v in PTS[-1]]
caps_r, tcp_r = rec.scaled_tmove_limits()
ok("recipe: speed factor %s scales both sets (j0 %s, tool %s)" % (rec.speed_factor, caps_r[0], tcp_r), caps_r[0] == [225 * .5, 1000 * .25, 6000 * .125] and tcp_r == [500.0, 500.0, 1000.0], (caps_r[0], tcp_r))
ok("recipe: [True, \"tmove\"] planned and played the path; the robot is at its end (%.1f s, the plan from the cache)" % took, np.abs(np.array(SIM.joints) - np.array(PTS[-1], float)).max() < 1e-9, SIM.joints)

# ── the scene is read in one pass while the viewer re-poses the tree ──
# On a real robot the encoders differ between readings, and the viewer's
# thread poses the tree at every reading; the planner's joints and the
# flange they put there must come from the same pass.
stand(PTS[0]); jitter_stop = threading.Event(); base = list(SIM.joints)
def viewer():
    k = 0
    while not jitter_stop.is_set():
        k += 1; SIM.joints = [v + (0.003 if k % 2 else -0.003) for v in base]; ws.compute_frame(None)
th = threading.Thread(target=viewer); th.start(); raced = []
t0 = time.time()
while time.time() - t0 < 3.0:
    try: core._tmove_scene([0, 0, 0, 0, 0, 0], TCP)
    except RuntimeError as ex: raced.append(str(ex))
jitter_stop.set(); th.join(); SIM.joints = base; ws.compute_collision_boxes(0.0)
ok("scene: 3 s of planning reads while another thread re-poses the tree at jittering joints, none torn (%d)" % len(raced), not raced, raced[:1])

# ── the short hop (fuse_min_travel) is an smove rule ──────────────────
# smove runs ONE profile per chain, so a short hop's tight bend would set
# the speed for the whole chain; a tmove slows at the bend only. The
# decision is read at the travel's first approach, before any motion.
class _Decided(Exception): pass
def short_hop(primitive):
    flushed = []
    r = Recipe(ws, core); r._hop_mm = lambda *a, **k: 40.0
    _flush, _peek = core.tail_flush, core.tail_peek
    core.tail_flush = lambda reason=None, **k: flushed.append(reason)
    def peek(): raise _Decided("joined")
    core.tail_peek = peek
    r._solve_ik = lambda *a, **k: (_ for _ in ()).throw(_Decided("split"))
    try:
        with ws.rt.operator_call():
            r._move_along_path(ws.rt, [[0, 0, 0, 0, 0, 0], [0, 0, -10, 0, 0, 0]], None, None, None, None, {}, has_motion_plan=[True, primitive], first_approach=True, blend=100.0)
        out = "ran"
    except _Decided as ex:
        out = str(ex)
    finally:
        core.tail_flush, core.tail_peek = _flush, _peek
    return out, [f for f in flushed if f and "fuse_min_travel" in f]
o_s, f_s = short_hop("smove"); o_t, f_t = short_hop("tmove")
ok("short hop: a 40 mm hop under smove splits (%s), under tmove it joins (%s)" % (o_s, o_t), o_s == "split" and f_s and o_t == "joined" and not f_t, (o_s, f_s, o_t, f_t))

# ── interrupted: the rest of the same curve ───────────────────────────
XS = follower.curve(S1, dt, 0.002); cut = int(len(XS) * 0.4)
def near_curve(Sm):
    """Farthest any point of Sm's curve is from the first curve (to its polyline, joint units)."""
    Y = follower.curve(Sm, dt, 0.004); A, U = XS[:-1], XS[1:] - XS[:-1]; UU = np.maximum((U * U).sum(1), 1e-18)
    def one(y):
        f = np.clip(((y - A) * U).sum(1) / UU, 0.0, 1.0)
        return float(np.linalg.norm(A + f[:, None] * U - y, axis=1).min())
    return max(one(y) for y in Y[::3])
SIM.joints = [float(v) for v in XS[cut]]                       # a halt at 40 %: stopped ON the curve
t0 = time.time(); R1, _ = core.tmove_rest(S1, dt, CAPS, TCP); t_rest = time.time() - t0
ok("interrupted at 40 %%: the rest starts where the robot stands, ends on the same end, and stays on the same curve (worst %.4f deg/mm off it); %.2f s of motion, planned in %.1f s" % (
    near_curve(R1), follower.duration(len(R1), dt), t_rest),
   np.abs(np.array(R1[0]) - XS[cut]).max() <= 0.0005 + 1e-9 and np.abs(np.array(R1[-1]) - q[-1]).max() < 1e-9 and near_curve(R1) < 0.05, (R1[0], near_curve(R1)))
SIM.joints = [float(v) for v in XS[cut]]; SIM.joints[1] += 0.3   # an alarm let the arm sag 0.3 deg
R2, _ = core.tmove_rest(S1, dt, CAPS, TCP)
ok("interrupted, 0.3 deg off the curve: continued from there onto the same curve and end", np.abs(np.array(R2[-1]) - q[-1]).max() < 1e-9 and abs(R2[0][1] - SIM.joints[1]) <= 0.0005 + 1e-9)
SIM.joints[1] += 2.0
r = refused_by(lambda: core.tmove_rest(S1, dt, CAPS, TCP))
ok("interrupted, 2.3 deg off the curve: not continued (%s)" % r, r is not None and "cannot be continued" in r, r)
SIM.joints = [float(v) for v in q[-1]]
ok("interrupted on the last sample: nothing left to send", core.tmove_rest(S1, dt, CAPS, TCP) == ([], dt))
# a travel (Recipe._fly) that did not finish: the recovery's Resume (_fly_rest) sends the rest
stand(PTS[0]); wire = []
def halting(samples, **k):
    wire.append([list(SIM.joints), samples])
    if len(wire) == 1:
        _sim_tmove(samples[:len(samples) * 2 // 5], **k); return -600      # stops 40 % in, as a halt does
    return _sim_tmove(samples, **k)
SIM.tmove = halting
try:
    with ws.rt.raising(): rec._fly(ws.rt, PTS, rec.jmove_vaj, "tmove", padding=10, blend=100.0)
except RobotFault:
    rec._fly_rest()
finally:
    SIM.tmove = _sim_tmove
ok("recipe: a tmove halted 40 %% in is finished by _fly_rest as the rest of it — it starts where the robot stopped (%.4f from it) and the robot ends on the path's end" % (
    np.abs(np.array(wire[1][1][0]) - np.array(wire[1][0])).max() if len(wire) == 2 else -1),
   len(wire) == 2 and np.abs(np.array(wire[1][1][0]) - np.array(wire[1][0])).max() <= 0.0005 + 1e-9 and np.abs(np.array(SIM.joints) - np.array(PTS[-1], float)).max() < 1e-9, len(wire))
# ── a very short travel (the start floor near the ends of the path) ────
for d in (0.02, 0.1, 0.5, 1.0):
    Q = [list(PTS[0]), [PTS[0][0] + d] + list(PTS[0][1:])]
    stand(Q[0]); s, h = core.tmove_plan(Q, CAPS, TCP, 0.0, padding=10)
    ok(f"a {d} deg travel is timed ({len(s) * h:.2f} s) and ends on its end", np.abs(np.array(s[-1]) - np.array(Q[1])).max() < 1e-6, s[-1:])
stand(PTS[1])
r = refused_by(lambda: SIM.tmove(S1, dt=dt, stop_t=0.3))
ok("simulator: a first sample that is not where the robot stands is refused, as the real sender refuses it (%s)" % r, r is not None and "jump" in r, r)

# ── the real sender, against a stand-in controller ────────────────────
class Ctl:
    def __init__(s, fw, at): s.fw, s.at, s.sent = fw, at, []
    def version(s): return s.fw
    def play(s, **m):
        s.sent.append(m)
        return {"union": dict({"stat": 2}, **({"cj%d" % i: v for i, v in enumerate(s.at)} if m["cmd"] == "cjoint" else {}))}
def station(fw, at):
    st = object.__new__(RobotStation); st._client = Ctl(fw, at); st._fw = None; st._expected_alarm_depth = 0; st.state = "ok"
    return st
def refuses(st):
    try:
        st.tmove(S1, dt=dt, stop_t=0.3); return None
    except RuntimeError as ex:
        return str(ex)
st = station(311, PTS[0]); r = refuses(st)
ok("sender: firmware 311 is refused, nothing sent (%s)" % r, r is not None and "312" in r and not st._client.sent)
st = station(312, [0.002] + PTS[0][1:]); r = refuses(st)
ok("sender: a first sample 0.002 deg off the commanded position is refused, no trajectory sent (%s)" % r, r is not None and "jump" in r and [m["cmd"] for m in st._client.sent] == ["cjoint"])
st = station(312, [0.0004] + PTS[0][1:]); rc = st.tmove(S1, dt=dt, stop_t=0.3); m = st._client.sent
ok("sender: firmware 312, first sample within 0.001 of the commanded position (0.0004 here) -> ONE trajectory message {cmd tmove, dt, stop_t, samples}, returns the controller's stat",
   rc == 2 and [x["cmd"] for x in m] == ["cjoint", "tmove"] and m[1]["dt"] == dt and m[1]["stop_t"] == 0.3 and m[1]["samples"] == S1 and sorted(m[1]) == ["cmd", "dt", "samples", "stop_t"], m and [sorted(x) for x in m])
ok("sender: the message is %.0f kB of JSON" % (len(json.dumps(m[1])) / 1000), len(json.dumps(m[1])) < 2_000_000)

# ── targets relative to "here" are built where the robot was SENT ─────
CMD = [12.0, 40.0, -70.0, 3.0, -35.0, 15.0, 120.0, 0.0]; stand(CMD)
rng2 = np.random.default_rng(9); _joint = SIM.joint
SIM.joint = lambda: [v + float(rng2.uniform(-0.05, 0.05)) for v in SIM.joints]   # encoder noise on the reading only
core.update_pose()
ok("reference: the joint reading carries noise, core._live_joints() is the commanded position exactly",
   core._live_joints() == CMD and core.robot_api.joint() != CMD, (core._live_joints(), core.robot_api.joint()))
before = list(core._last_joints)
with core.tree_at_reference() as ref:
    ws.compute_collision_boxes(0.0)          # update_pose runs in here: the pinned tree must stay put
    inside = float(np.abs(np.array(core.robot_flange._world_T) - fk([CMD])[0]).max())
after = list(core._last_joints); pinned = core._tree_pinned
ws.compute_collision_boxes(0.0)                                  # and the next pass follows the live robot again
live = float(np.abs(np.array(core.robot_flange._world_T) - fk([core._last_joints])[0]).max())
ok("reference: inside tree_at_reference the tree stands at the commanded position, update_pose included (%.1e); on exit it is back at its pose and follows the live robot again (%.1e)" % (inside, live),
   ref == CMD and inside < 1e-6 and after == before and not pinned and core._last_joints != CMD and live < 1e-6, (inside, after == before, pinned, live))
jm = []; _jmove = SIM.jmove
SIM.jmove = lambda *a, **k: (jm.append(list(k.get("joint") or a[0])), _jmove(*a, **k))[1]
with ws.rt.operator_call():
    rec.rotate(30, joint="j5", limit=[-720, 720])
ok("reference: rotate(30) turns j5 from the commanded angle, the rest of the target is the commanded pose (no encoder noise in it)",
   len(jm) == 1 and abs(jm[0][5] - (CMD[5] + 30)) < 1e-9 and all(abs(x - y) < 1e-9 for i, (x, y) in enumerate(zip(jm[0], CMD)) if i != 5), jm)
SIM.jmove = _jmove
ok("reference: the motion builds' one base (Recipe._cur_joints, what IK copies the aux axes from and \"keep\" pins j5 to) is the commanded position",
   rec._cur_joints() == SIM.commanded_joint() and rec._cur_joints() != core.robot_api.joint(), (rec._cur_joints(), SIM.commanded_joint()))
SIM.joint = _joint

# ── j7 is held: no planned motion moves it, no cache keys on it ────────
def j7(pts, v): return [list(p[:7]) + [v] for p in pts]
stand(j7(PTS, 3.0)[0]); solves.clear()
S7, _ = core.tmove_plan(j7(PTS, 3.0), CAPS, TCP, 100.0, padding=10)
ok("held j7: the same hop with j7 at 3 is a cache hit (no solve); every sample carries j7 = 3, the rest is the same trajectory",
   not solves and all(q[7] == 3.0 for q in S7) and np.abs(np.array(S7)[:, :7] - np.array(S1)[:, :7]).max() == 0, len(solves))
S7b, _ = core.tmove_plan(j7(PTS[:1], 3.0) + j7(PTS[1:], 9.0), CAPS, TCP, 100.0, padding=10)
ok("held j7: knots asking j7 = 9 do not move it — every sample stays at the start's 3 (no solve)",
   not solves and all(q[7] == 3.0 for q in S7b), len(solves))
ok("held j7: the motion book's seam key ignores j7",
   core.book_key("o", [PTS[1], PTS[2]]) == core.book_key("o", j7([PTS[1], PTS[2]], 5.0)))
_mid = [list(PTS[1])]; _sig = []
if core._path_cache is None:
    core._path_cache_init()
core._path_cache_put(PTS[0], PTS[-1], _sig, [PTS[0]] + _mid + [PTS[-1]])
_hp = core._path_cache_get(j7([PTS[0]], 4.0)[0], j7([PTS[-1]], 4.0)[0], _sig)
ok("held j7: path.json serves a hop whose start and goal differ only in j7, every waypoint at the live start's j7",
   _hp is not None and all(q[7] == 4.0 for q in _hp), _hp)
_m = {"tool_pose": [0.0] * 6, "pin": None}
core.fold_cache_put("j7-test", [PTS[0], PTS[1], PTS[-1]], _m)
_hf = core.fold_cache_get("j7-test", j7([PTS[0]], 6.0)[0], _m)
ok("held j7: fold.json serves a start that differs only in j7, every point at the live start's j7",
   _hf is not None and all(q[7] == 6.0 for q in _hf), _hf)
stand(PTS[0]); _n = len(core._chain_cache or {})
_c1 = core.chain_prm([PTS[0], PTS[1], PTS[-1]], 100, 1000, 4000, 0.0)
_n1 = len(core._chain_cache)
_c2 = core.chain_prm(j7([PTS[0], PTS[1], PTS[-1]], 2.0), 100, 1000, 4000, 0.0)
ok("held j7: traj.json (smove chains) replays a chain that differs only in j7 (no new row), every point at the start's j7",
   len(core._chain_cache) == _n1 and all(q[7] == 2.0 for q in _c2[0]), (_n, _n1, len(core._chain_cache), _c2[0][:2]))
stand(PTS[0])

print("\n%d FAILED: %s" % (len(FAILS), FAILS) if FAILS else "\nALL PASS", flush=True)
os._exit(1 if FAILS else 0)
