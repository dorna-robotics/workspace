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
  - the simulator plays the samples as the controller does: same curve, same time
  - the recipe's tmove primitive runs end to end (Recipe._run_path_motion)
  - RobotStation.tmove: refuses an older firmware, refuses a robot that is not at
    the first sample, sends one message with dt / stop_t / samples otherwise
"""
import json, os, pathlib, tempfile, time
import numpy as np, yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace.components.core.robot_station import RobotStation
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

# ── same inputs, same samples; second call is a cache hit ─────────────
stand(PTS[0]); t0 = time.time(); S2, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=10); t_hit = time.time() - t0
ok("cache: the second call returns the same samples in %.0f ms" % (t_hit * 1000), S2 == S1 and t_hit < 1.0, t_hit)
lines = [l for l in open(core._tmove_cache_path) if l[:1] != "{"]
ok("cache: one row on disk, readable back", len(lines) == 1 and json.loads(lines[0].partition(" ")[2])["s"] == S1)
key = next(iter(core._tmove_cache)); row = json.loads(core._tmove_cache[key]); row["s"][len(S1) // 2][0] += 0.5
core._tmove_cache[key] = json.dumps(row)
try:
    core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=10); refused = None
except RuntimeError as ex:
    refused = str(ex)
ok("cache: a tampered row is refused by the checks (%s)" % refused, refused is not None and "limit" in refused)
core._tmove_cache[key] = json.dumps({"s": S1})
core._tmove_cache = None; core._tmove_cache_init()
ok("cache: reloaded from disk after a restart", list(core._tmove_cache) == [key] and json.loads(core._tmove_cache[key])["s"] == S1, list(core._tmove_cache))

# ── no envelope, no rounding; tighter limits, longer motion ───────────
S3, _ = core.tmove_plan(PTS, CAPS, TCP, 100.0, padding=None)
near3 = np.linalg.norm(flange(follower.curve(S3, dt, 0.001)) - c, axis=1).min()
ok("no envelope given: the corner is not rounded (passes %.2f mm from the corner point)" % near3, near3 < 1.0, near3)
half = [[r[0] * .5, r[1] * .25, r[2] * .125] for r in CAPS]
S4, _ = core.tmove_plan(PTS, half, [TCP[0] * .5, TCP[1] * .25, TCP[2] * .125], 100.0, padding=10)
ok("speed factor 0.5 on both limit sets: %.2f s -> %.2f s (twice the time)" % (follower.duration(len(S1), dt), follower.duration(len(S4), dt)),
   abs(follower.duration(len(S4), dt) / follower.duration(len(S1), dt) - 2.0) < 0.05)
ok("already at the end: nothing to send", core.tmove_plan([PTS[0], PTS[0]], CAPS, TCP, 100.0, padding=10) == ([], dt))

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
rec = Recipe(ws, core, speed_factor=0.5); stand(PTS[0])
with ws.rt.operator_call():
    t0 = time.time(); rec._run_path_motion(ws.rt, PTS, rec.jmove_vaj, "tmove", padding=10); took = time.time() - t0
caps_r, tcp_r = rec.scaled_tmove_limits()
ok("recipe: speed factor %s scales both sets (j0 %s, tool %s)" % (rec.speed_factor, caps_r[0], tcp_r), caps_r[0] == [225 * .5, 1000 * .25, 6000 * .125] and tcp_r == [500.0, 500.0, 1000.0], (caps_r[0], tcp_r))
ok("recipe: [True, \"tmove\"] planned and played the path; the robot is at its end (%.1f s, the plan from the cache)" % took, np.abs(np.array(SIM.joints) - np.array(PTS[-1], float)).max() < 1e-9, SIM.joints)

# ── the real sender, against a stand-in controller ────────────────────
class Ctl:
    def __init__(s, fw, at): s.fw, s.at, s.sent = fw, at, []
    def version(s): return s.fw
    def joint(s): return list(s.at)
    def play(s, **m): s.sent.append(m); return {"union": {"stat": 2}}
def station(fw, at):
    st = object.__new__(RobotStation); st._client = Ctl(fw, at); st._expected_alarm_depth = 0; st.state = "ok"
    return st
def refuses(st):
    try:
        st.tmove(S1, dt=dt, stop_t=0.3); return None
    except RuntimeError as ex:
        return str(ex)
st = station(309, PTS[0]); r = refuses(st)
ok("sender: firmware 309 is refused, nothing sent (%s)" % r, r is not None and "311" in r and not st._client.sent)
st = station(311, [0.5] + PTS[0][1:]); r = refuses(st)
ok("sender: a robot 0.5 deg off the first sample is refused, nothing sent (%s)" % r, r is not None and "jump" in r and not st._client.sent)
st = station(311, PTS[0]); rc = st.tmove(S1, dt=dt, stop_t=0.3); m = st._client.sent
ok("sender: firmware 311 at the start -> ONE message {cmd tmove, dt, stop_t, samples}, returns the controller's stat",
   rc == 2 and len(m) == 1 and m[0]["cmd"] == "tmove" and m[0]["dt"] == dt and m[0]["stop_t"] == 0.3 and m[0]["samples"] == S1 and sorted(m[0]) == ["cmd", "dt", "samples", "stop_t"], m and sorted(m[0]))
ok("sender: the message is %.0f kB of JSON" % (len(json.dumps(m[0])) / 1000), len(json.dumps(m[0])) < 2_000_000)

print("\n%d FAILED: %s" % (len(FAILS), FAILS) if FAILS else "\nALL PASS", flush=True)
os._exit(1 if FAILS else 0)
