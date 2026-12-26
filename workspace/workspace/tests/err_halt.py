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
  - touch recovers its own faults, one Resume each, the steps on the pendant card:
    approach err trip -> backs out to the first point of the first group at once,
    pauses; Resume -> the approach again (no travel), the touch finishes
    approach alarm -> pauses first (the robot cannot move); Resume -> back-out, approach again
    exit err trip / alarm -> on out to the last exit point; the touch finishes, the
    exit is not run again
    the way out blocked -> pauses; Resume -> the back-out goes on from where it stopped
    Park during a recovery -> the back-out, then the action ends without another pause
  - an alarm on the travel (nothing to back out of) leaves touch: the leaf handler
    drops the held tail, pauses with the steps (Disable Alarm, move it clear by hand),
    the robot does not move; a resolved fault does not pause
"""
import os, tempfile, threading, time, types
import numpy as np, yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace.components.core.robot_station import RobotStation
from workspace.runtime import ErrTrip, RobotAlarm
from workspace.recipes.recipe import Recipe
from workspace.bt.behaviours import RecipeAction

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
trips = []   # queued fakes: {"verb": name or None, "checked": bool, "n": nth match, "code": stat}
def spy(name):
    def f(*a, **k):
        sends.append((name, k.get("err")))
        t = trips[0] if trips else None
        if t and t["verb"] in (None, name) and bool(k.get("err")) == t["checked"]:
            t["n"] -= 1
            if t["n"] == 0:
                trips.pop(0)
                if name in ("clmove", "cjmove"):   # play the first section, halt there
                    real[name](a[0][:1] if a else k["joints"][:1], (a[1] if len(a) > 1 else k["vajs"])[:1],
                               [0.0], **{kk: v for kk, v in k.items() if kk not in ("joints", "vajs", "corners")})
                else:                              # play half the move, halt there
                    J = k.get("joint") or a[0]
                    mid = [(p + q) / 2 for p, q in zip(SIM.joints, J)]
                    real[name](**{**k, "joint": mid})
                return t["code"]
        return real[name](*a, **k)
    return f
for n in real: setattr(SIM, n, spy(n))
def trip(verb, n=1, code=-700, checked=True):
    trips.append(dict(verb=verb, n=n, code=code, checked=checked))

notes = []
_notice = rt.notice
rt.notice = lambda title, text="", **k: (notes.append((title, text)), _notice(title, text, **k))[1]

TOUCH = lambda **kw: rec.touch(T, A, approach=APP, exit=EXT, approach_tool=TOOL, exit_tool=TOOL,
                               has_motion_plan=False, fuse=False, blend=0, **kw)
def run_touch(**kw):
    SIM.joints = list(HOME); sends.clear()
    return on_leaf(lambda: TOUCH(**kw))

class Run:
    """touch() on an action thread that pauses for the operator: wait, look, Resume."""
    def __init__(s, **kw):
        SIM.joints = list(HOME); sends.clear(); notes.clear()
        s.box = {}
        def go():
            try: s.box["r"] = TOUCH(**kw)
            except BaseException as ex: s.box["e"] = ex
        s.t = threading.Thread(target=go); s.t._bt_leaf = types.SimpleNamespace(); s.t.start()
    def paused(s, timeout=60):
        """Wait until the run pauses (True) or the touch ends (False)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if rt.paused and rt._paused_threads: return True
            if not s.t.is_alive(): return False
            time.sleep(0.02)
        return False
    def resume(s):
        rt.resume()
    def end(s, timeout=60):
        s.t.join(timeout); return s.box.get("r"), s.box.get("e")
KIN = core.dorna.kinematic
def tcp(J):
    """Where the tool is: flange xyz + the rail (a point can be reached on two
    elbow branches — a chain keeps the robot's own, a fresh IK may pick the other)."""
    KIN.set_tcp_xyzabc([0] * 6)
    return [float(v) for v in KIN.fw([float(x) for x in J[:6]])[:3]] + [float(J[6])]
at = lambda o: np.allclose(tcp(SIM.joints), tcp(IK(o)), atol=0.05)
last = lambda: notes[-1][0] if notes else ""

r, e = run_touch()
ok("clean touch: no fault", e is None and r is True, repr(e))
ok("travel group unchecked, the other approach group + both exit groups checked",
   [x[1] is not None for x in sends] == [False] * (len(sends) - 3) + [True] * 3 and sends[-3][1] == rec.err,
   sends)
r, e = run_touch(err={"err1": 2.0})
ok("per-call err wins", all(x[1] == {"err1": 2.0} for x in sends[-3:]), sends[-3:])
r, e = run_touch(err={})
ok("err={}: nothing checked", all(x[1] is None for x in sends), sends)

# approach err trip: group 1 (a clmove chain) halts on its first section
trip("clmove")
run = Run()
ok("approach trip: backed out to approach[0][0] at once, paused with the card",
   run.paused() and at(APP[0][0]) and "hit something" in last(), (last(), SIM.joints))
n0 = len(sends); run.resume(); r, e = run.end()
ok("approach trip: Resume -> the approach again, the touch finishes", r is True and e is None and at(EXT[-1][-1]), repr(e))
ok("approach retry: no travel flown again — every motion after the trip checked",
   all(x[1] is not None for x in sends[n0:]) and len(sends) > n0, sends[n0:])

# approach alarm: the robot waits for the operator before it moves
trip("clmove", code=-600)
run = Run()
ok("approach alarm: paused first, the robot has not moved out", run.paused() and not at(APP[0][0])
   and "Robot alarm (code -600)" in last() and "Disable Alarm" in notes[-1][1], notes[-1:])
run.resume(); r, e = run.end()
ok("approach alarm: one Resume -> back-out, the approach again, the touch finishes", r is True and e is None and at(EXT[-1][-1]), repr(e))

# exit err trip: the single-point exit group 0 halts halfway
trip("lmove")
run = Run()
ok("exit trip: on out to the last exit point, paused with the card", run.paused() and at(EXT[-1][-1]) and "hit something" in last(), last())
n0 = len(sends); run.resume(); r, e = run.end()
ok("exit trip: Resume -> the touch finishes, the exit is not run again", r is True and e is None and len(sends) == n0, sends[n0:])

# exit alarm
trip("lmove", code=-600)
run = Run()
ok("exit alarm: paused first, the robot not yet out", run.paused() and not at(EXT[-1][-1]) and "Robot alarm" in last())
run.resume(); r, e = run.end()
ok("exit alarm: Resume -> on out to the last point, the touch finishes", r is True and at(EXT[-1][-1]), repr(e))

# the way out blocked: the 2nd back-out move trips too
trip("clmove"); trip("lmove", n=2)
run = Run()
ok("blocked: paused with the robot short of approach[0][0]", run.paused() and "blocked" in last() and not at(APP[0][0]), last())
run.resume()
ok("blocked: Resume -> the back-out goes on, then the 'hit something' card", run.paused() and at(APP[0][0]) and "hit something" in last(), last())
run.resume(); r, e = run.end()
ok("blocked: Resume -> the touch finishes", r is True and at(EXT[-1][-1]), repr(e))

# an alarm on the travel: nothing to back out of — it leaves touch
trip(None, code=-600, checked=False)
r, e = run_touch()
ok("travel alarm leaves touch as a RobotAlarm with no back-out points", isinstance(e, RobotAlarm) and not e.back_out["points"], repr(e))
dropped = []
core.tail_consume = (lambda f: (lambda: (dropped.append(1), f())[1]))(core.tail_consume)
leaf = RecipeAction.__new__(RecipeAction)
leaf.name, leaf.ctx = "PickItem(1)", types.SimpleNamespace(workspace=ws, runtime=rt)
here = list(SIM.joints); notes.clear()
r2, _ = on_leaf(lambda: leaf._robot_fault(e))
ok("leaf handler: tail dropped, paused, the robot not moved", r2 is False and dropped and rt.paused and np.allclose(SIM.joints, here))
ok("leaf handler: the card names the step and the steps (Disable Alarm, by hand, Resume)",
   notes and "PickItem(1)" in notes[-1][0] and all(w in notes[-1][1] for w in ("Disable Alarm", "Disable Motors", "Resume")), notes[-1:])
rt.resume()
f = RobotAlarm(-600, "lmove"); f.resolved = True
r2, _ = on_leaf(lambda: leaf._robot_fault(f))
ok("a resolved fault: no pause", r2 is False and not rt.paused)

# Park during a recovery: the back-out runs, the action ends, no second pause (last: leaves PARKING)
trip("clmove", code=-600)
run = Run()
run.paused(); rt.park(); r, e = run.end()
ok("Park during a recovery: backed out, the fault leaves resolved", isinstance(e, RobotAlarm) and e.resolved and at(APP[0][0]), repr(e))

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
import sys; sys.stdout.flush(); os._exit(1 if FAILS else 0)
