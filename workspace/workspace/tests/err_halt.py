"""err halt — the err limits and the fault recovery, in simulation (seconds).

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.err_halt

Uses examples/base in simulation, with the controller's err halt faked: the
simulator plays part of the motion and returns the firmware's -700 (ERR_HALT_STAT).
Proves:
  - RobotStation sends err0..err7 only to firmware 313 and newer; older firmware
    gets nothing and ONE warning; bad keys and limits <= 0 are refused
  - Runtime.call on a BT action's thread raises ErrTrip for -700, RobotAlarm for
    other negatives; nothing is sent again
  - touch(): the travel group is unchecked, every later approach group and every exit
    group carries the recipe's err (DEFAULTS), a per-call err wins, err={} = none
  - an approach trip backs out along the commanded waypoints to the first point of
    the first group; an exit trip goes on to the last exit point
  - the action handler (RecipeAction._robot_fault): drops the held tail without
    running it, runs the action's on_fault (default: the back-out), pauses
  - a RobotAlarm moves nothing; a trip in the back-out stops the back-out
"""
import os, tempfile, threading, types
import numpy as np, yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace.components.core.robot_station import RobotStation
from workspace.runtime import ErrTrip, RobotAlarm, RobotFault
from workspace.recipes.recipe import Recipe
from workspace.bt.behaviours import RecipeAction, back_out

EX = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "examples", "base")
S = tempfile.mkdtemp(prefix="errhalt_")
files = []
for rel in yaml.safe_load(open(EX + "/launch.yaml"))["scene"]:
    out = os.path.join(S, os.path.basename(rel).replace(".j2", ".yaml"))
    yaml.safe_dump(yaml.safe_load(render_file(os.path.join(EX, rel))), open(out, "w"), sort_keys=False); files.append(out)
ws = Workspace(config_path=files, port=8996, project_dir=EX); core = ws.components["core"]
assert core._simulation_mode
SIM = object.__getattribute__(core.robot_api, "_api")
rt = ws.rt
FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)

def on_leaf(fn):
    """Run fn on a thread marked as a BT action's worker; return (result, exception)."""
    box = {}
    def run():
        try: box["r"] = fn()
        except BaseException as ex: box["e"] = ex
    t = threading.Thread(target=run); t._bt_leaf = types.SimpleNamespace(); t.start(); t.join(60)
    return box.get("r"), box.get("e")

# ── RobotStation: the wire keys and the firmware gate ─────────────────────
class _C:
    def __init__(s, fw): s.fw, s.sent = fw, []
    def version(s): return s.fw
    def lmove(s, *a, **k): s.sent.append(k); return 2
st = RobotStation.__new__(RobotStation)
st._client, st._fw, st._err_warned, st.label = _C(313), None, False, "t"
st._expected_alarm_depth, st.state = 0, "ok"
st._set_state = lambda *a, **k: None
st.lmove(joint=[0] * 8, err={"err1": 1.0, "err5": None})
ok("313: err1 on the wire, a None joint is not sent", st._client.sent[-1].get("err1") == 1.0 and "err5" not in st._client.sent[-1], st._client.sent[-1])
st._client, st._fw, st._err_warned = _C(312), None, False
st.lmove(joint=[0] * 8, err={"err1": 1.0}); st.lmove(joint=[0] * 8, err={"err1": 1.0})
ok("312: no err keys sent, the warning once", all(not any(k.startswith("err") for k in s) for s in st._client.sent) and st._err_warned)
for bad in ({"j1": 1.0}, {"err1": 0}, {"err1": -1}):
    try: st._err_keys(bad); r = False
    except ValueError: r = True
    ok(f"refused: {bad}", r)

# ── Runtime.call: raise on an action's thread ─────────────────────────────
_, e = on_leaf(lambda: rt.call(lambda: -700))
ok("-700 on an action thread raises ErrTrip", isinstance(e, ErrTrip) and e.code == -700, repr(e))
_, e = on_leaf(lambda: rt.call(lambda: -600))
ok("-600 raises RobotAlarm", isinstance(e, RobotAlarm) and e.code == -600, repr(e))
ok("RobotFault is not an Exception (no recipe except swallows it)", not isinstance(e, Exception))

# ── touch(): which groups are checked, and the back-out ───────────────────
rec = Recipe(ws, core, speed_factor=1, fuse=False, blend=0, base_distance=0)
plate = ws.components["fixture_plate_2"].assembly["body"]
T = plate
TOOL = {"solid": None, "anchor": None, "offset": [0] * 6}
up = lambda z, x=0: [x, 0, z, 0, 180, 0]
APP = [[up(300, -60), up(250, -30), up(200)], [up(150), up(100)]]
EXT = [[up(150)], [up(200), up(250, 30)]]
ALL = [up(320, -90)] + [o for g in APP + EXT for o in g]
def _reach(anchor):
    try:
        for o in ALL: rec._solve_ik(T, anchor, o, TOOL, None)
        return True
    except Exception:
        return False
A = next(a for a in sorted(plate.anchors) if _reach(a))   # the first hole the arm reaches at every point
print("target hole", A)
HOME = [float(v) for v in rec._solve_ik(T, A, up(320, -90), TOOL, None)]
IK = lambda o: [float(v) for v in rec._solve_ik(T, A, o, TOOL, None)]

sends = []
real = {n: getattr(SIM, n) for n in ("lmove", "jmove", "clmove", "cjmove")}
trip = {"on": None}   # (verb, n-th checked send) -> fake -700 there
def spy(name):
    def f(*a, **k):
        sends.append((name, k.get("err")))
        if trip["on"] and k.get("err") and trip["on"][0] == name:
            trip["on"][1] -= 1
            if trip["on"][1] == 0:
                trip["on"] = None
                if name in ("clmove", "cjmove"):   # play the first section, halt there
                    real[name](a[0][:1] if a else k["joints"][:1], (a[1] if len(a) > 1 else k["vajs"])[:1],
                               [0.0], **{kk: v for kk, v in k.items() if kk not in ("joints", "vajs", "corners")})
                else:                              # play half the move, halt there
                    J = k.get("joint") or a[0]
                    mid = [(p + q) / 2 for p, q in zip(SIM.joints, J)]
                    real[name](**{**k, "joint": mid})
                return -700
        return real[name](*a, **k)
    return f
for n in real: setattr(SIM, n, spy(n))

def run_touch(**kw):
    SIM.joints = list(HOME)
    sends.clear()
    return on_leaf(lambda: rec.touch(T, A, approach=APP, exit=EXT, approach_tool=TOOL, exit_tool=TOOL,
                                     has_motion_plan=False, fuse=False, blend=0, **kw))

r, e = run_touch()
ok("clean touch: no fault", e is None and r is True, repr(e))
ok("travel group unchecked, the other approach group + both exit groups checked",
   [x[1] is not None for x in sends] == [False] * (len(sends) - 3) + [True] * 3 and sends[-3][1] == rec.err,
   sends)
r, e = run_touch(err={"err1": 2.0})
ok("per-call err wins", all(x[1] == {"err1": 2.0} for x in sends[-3:]), sends[-3:])
r, e = run_touch(err={})
ok("err={}: nothing checked", all(x[1] is None for x in sends), sends)

# approach trip: group 1 (a clmove chain) halts on its first section
trip["on"] = ["clmove", 1]
r, e = run_touch()
ok("approach trip -> ErrTrip, owner/phase/group set", isinstance(e, ErrTrip) and (e.owner, e.phase, e.group) == ("Recipe", "approach", 1), repr(e))
want = [IK(o) for o in reversed([APP[0][0], APP[0][1], APP[0][2]])]
pts = (e.back_out or {}).get("points", [])
ok("approach back-out = commanded waypoints back to approach[0][0]",
   len(pts) == 3 and np.allclose(pts, want, atol=1e-6), (len(pts), pts))

# the handler: tail dropped, back-out driven, paused
dropped = []
core.tail_consume = (lambda f: (lambda: (dropped.append(1), f())[1]))(core.tail_consume)
leaf = RecipeAction.__new__(RecipeAction)
leaf.name, leaf.ctx = "test-leaf", types.SimpleNamespace(workspace=ws, runtime=rt)
r2, e2 = on_leaf(lambda: leaf._robot_fault(e, back_out))
ok("handler: returns False, tail dropped, paused", r2 is False and dropped and rt.paused, (r2, e2, dropped, rt.paused))
ok("handler: the robot backed out to approach[0][0]", np.allclose(SIM.joints, IK(APP[0][0]), atol=1e-3), SIM.joints)
ok("back-out moves carried the err limits", all(x[1] == rec.err for x in sends[-3:]), sends[-3:])
rt.resume()

# exit trip: the single-point exit group 0 halts halfway
trip["on"] = ["lmove", 1]   # the first checked lmove: exit group 0 (approach group 1 is a clmove chain)
r, e = run_touch()
ok("exit trip -> ErrTrip in exit group 0", isinstance(e, ErrTrip) and (e.phase, e.group) == ("exit", 0), repr(e))
pts = (e.back_out or {}).get("points", [])
ok("exit back-out = on through every remaining exit waypoint to the last",
   len(pts) == 3 and np.allclose(pts, [IK(EXT[0][0]), IK(EXT[1][0]), IK(EXT[1][1])], atol=1e-6), (len(pts),))
r2, _ = on_leaf(lambda: leaf._robot_fault(e, back_out))
ok("exit handler: robot at the last exit point", np.allclose(SIM.joints, IK(EXT[-1][-1]), atol=1e-3), SIM.joints)
rt.resume()

# a trip in the back-out itself stops it there
trip["on"] = ["clmove", 1]
r, e = run_touch()
trip["on"] = ["lmove", 2]
before = list(SIM.joints)
r2, e2 = on_leaf(lambda: leaf._robot_fault(e, back_out))
ok("back-out trip: recovery stops, handler still pauses", r2 is False and rt.paused and not np.allclose(SIM.joints, IK(APP[0][0]), atol=1e-3))
rt.resume(); trip["on"] = None

# alarm: nothing moves
a = RobotAlarm(-600, "lmove"); here = list(SIM.joints)
r2, _ = on_leaf(lambda: leaf._robot_fault(a, back_out))
ok("RobotAlarm: the robot does not move", np.allclose(SIM.joints, here))
rt.resume()

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
import sys; sys.stdout.flush(); os._exit(1 if FAILS else 0)
