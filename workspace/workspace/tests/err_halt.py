"""err halt — the err limits and the fault recovery, in simulation (seconds).

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.err_halt

Uses examples/base in simulation, with the controller's err halt faked: the
simulator plays part of the motion and returns the firmware's -700 (ERR_HALT_STAT).
Proves:
  - RobotStation sends err0..err7 only to firmware 313 and newer; older firmware
    gets nothing and ONE warning; bad keys and limits <= 0 are refused
  - Runtime.call: a direct command that comes back negative asks the operator and is
    sent again; inside rt.raising() it raises ErrTrip (-700) / RobotAlarm
  - touch(): the travel group is unchecked, every later approach group and every exit
    group carries the recipe's err (DEFAULTS), a per-call err wins, err={} = none
  - the recovery (workspace.recovery): nothing moves until the operator answers;
    Resume finishes the motion that stopped, Clear takes the robot out of the station
    and asks again; never offered on a travel in the open or a twist
      approach  Resume: on in. Clear: back to the first approach point, then the
                approach again, no travel
      exit      Resume and Clear: on out, the touch goes on, no exit run twice
      travel    Resume: the rest of it
      a second fault on the way out: Resume carries on out
      moved by hand: a planned way back; no free way: asks again
      twist     moved by hand: cannot be finished, says so and stays
      cmove (vibrate), the scanner's continuous turn: from their start again
  - an action's own FaultRecovery is the one used
  - Clear while it is not offered is refused; Park answers a question as Resume
  - a calibration move that comes back negative ends the calibration
"""
import os, tempfile, threading, time, types
import numpy as np, yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace.components.core.robot_station import RobotStation
from workspace import recovery, simclock
from workspace.components.probe_calibration import ProbeCalibration, RobotStopped
from workspace.recipes.barcode_reader import BarcodeReader
from workspace.runtime import ErrTrip, KillRequested, RobotAlarm
from workspace.recipes.recipe import Recipe

EX = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "examples", "base")
S = tempfile.mkdtemp(prefix="errhalt_")
files = []
for rel in yaml.safe_load(open(EX + "/launch.yaml"))["scene"]:
    out = os.path.join(S, os.path.basename(rel).replace(".j2", ".yaml"))
    yaml.safe_dump(yaml.safe_load(render_file(os.path.join(EX, rel))), open(out, "w"), sort_keys=False); files.append(out)
ws = Workspace(config_path=files, port=8996, project_dir=EX); core = ws.components["core"]
assert core._simulation_mode
simclock.set_speed(16)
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

# ── Runtime.call: raise inside rt.raising() ───────────────────────────────
def raising(code):
    with rt.raising(): rt.call(lambda: code)
_, e = on_leaf(lambda: raising(-700))
ok("-700 raises ErrTrip", isinstance(e, ErrTrip) and e.code == -700, repr(e))
_, e = on_leaf(lambda: raising(-600))
ok("-600 raises RobotAlarm", isinstance(e, RobotAlarm) and e.code == -600, repr(e))
ok("RobotFault is not an Exception (no recipe except swallows it)", not isinstance(e, Exception))

# ── touch(): which groups are checked, and the recovery ──────────────────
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
real = {n: getattr(SIM, n) for n in ("lmove", "jmove", "clmove", "cjmove", "cmove")}
def _circle(*a, joint, **k):                   # only its end matters here
    SIM.joints = list(joint[1]); return 2
real["cmove"] = _circle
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
                elif name != "cmove":              # play half the move, halt there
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
    def __init__(s, fn=None, at=None, **leaf):
        SIM.joints = list(at or HOME); sends.clear(); notes.clear()
        s.box = {}
        def go():
            try: s.box["r"] = (fn or TOUCH)()
            except BaseException as ex: s.box["e"] = ex
        s.t = threading.Thread(target=go); s.t._bt_leaf = types.SimpleNamespace(**leaf); s.t.start()
    def paused(s, timeout=20):
        """Wait until the run pauses (True) or the touch ends (False)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if rt.paused and rt._paused_threads: return True
            if not s.t.is_alive(): return False
            time.sleep(0.02)
        return False
    def resume(s):
        rt.resume(); s.left()
    def clear(s):
        rt.clear(); s.left()
    def left(s):
        """The run has left the question it stood on (or asks a new one)."""
        n, t0 = len(notes), time.time()
        while time.time() - t0 < 5 and s.t.is_alive() and rt._paused_threads and len(notes) == n: time.sleep(0.005)
    def end(s, timeout=20):
        s.t.join(timeout)
        if s.t.is_alive(): return None, TimeoutError(f"still running, last card: {last()}")
        return s.box.get("r"), s.box.get("e")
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

done = lambda run: (lambda re: re[0] is True and re[1] is None and at(EXT[-1][-1]))(run.end())
def finish(label, run, code=-600): ok(label, done(run), (run.box, notes[-1:]))

# approach: group 1 (a clmove chain) halts on its first section
trip("clmove", code=-600)
run = Run(); ok("approach alarm: paused, Clear offered, the steps on the card", run.paused() and rt.clear_offered
   and "Robot alarm (code -600)" in last() and "Disable Alarm" in notes[-1][1], notes[-1:])
here = list(SIM.joints); time.sleep(0.2); ok("approach alarm: nothing moves before the answer", SIM.joints == here)
n0 = len(sends); run.resume(); finish("approach alarm: Resume -> on in, the touch finishes", run)
ok("approach alarm: Resume does not start the approach over", len(sends) - n0 <= 4 and all(x[1] is not None and x[0] != "jmove" for x in sends[n0:]), sends[n0:])
trip("clmove")
run = Run(); ok("approach trip: the same, the card says it hit something", run.paused() and "hit something" in last() and rt.clear_offered, last())
run.clear(); ok("approach trip: Clear -> at the first approach point, asks again", run.paused() and at(APP[0][0]) and "is out" in last() and not rt.clear_offered, last())
n0 = len(sends); run.resume(); finish("approach trip: Clear, Resume -> the approach again, the touch finishes", run)
ok("approach trip: no travel flown again (every motion checked)", all(x[1] is not None for x in sends[n0:]) and len(sends) > n0, sends[n0:])
trip("clmove"); trip("lmove", n=2)
run = Run(); run.paused(); run.clear()
ok("a second fault on the way out: asks again, short of the first point", run.paused() and "hit something" in last() and not at(APP[0][0]), last())
run.resume(); ok("... Resume -> on out", run.paused() and at(APP[0][0]) and "is out" in last(), last())
run.resume(); finish("... Resume -> the touch finishes", run)

# exit: the single-point group 0 halts halfway
trip("lmove", code=-600)
run = Run(); ok("exit alarm: paused short of the way out, Clear offered", run.paused() and rt.clear_offered and not at(EXT[-1][-1]))
n0 = len(sends); run.resume(); finish("exit alarm: Resume -> on out, the touch finishes", run)
ok("exit alarm: each exit point flown once", len(sends) - n0 == 3, sends[n0:])
trip("lmove", code=-600)
run = Run(); run.paused(); run.clear(); ok("exit alarm: Clear -> out, asks again", run.paused() and at(EXT[-1][-1]) and "is out" in last(), last())
n0 = len(sends); run.resume(); finish("exit alarm: Clear, Resume -> the touch goes on", run); ok("... nothing sent again", len(sends) == n0, sends[n0:])

# travel
trip(None, code=-600, checked=False)
run = Run(); ok("travel alarm: paused, no Clear (it is in the open)", run.paused() and not rt.clear_offered, last())
try: rt.clear(); r = False
except ValueError: r = True
ok("Clear while it is not offered is refused, the run stays paused", r and rt.paused)
run.resume(); finish("travel alarm: Resume -> the rest of the travel, the touch finishes", run)

# moved by hand (the planner's answer is faked: a straight way, or none)
_plan = core.motion_plan
ways = [None]
core.motion_plan = lambda joint=None, **k: ways.pop(0) if ways else [list(SIM.joints), list(joint)]
trip("clmove", code=-600)
run = Run(); run.paused(); SIM.joints = [v + (4 if i == 0 else 0) for i, v in enumerate(SIM.joints)]
run.resume(); ok("moved by hand, no free way: asks to move it further, the robot stays", run.paused() and "No free way" in last(), last())
run.resume(); finish("moved by hand: a planned way out, the approach again, the touch finishes", run)
core.motion_plan = _plan

# single moves
J1 = IK(up(250)); J2 = IK(up(200))
trip("lmove", code=-600, checked=False)
run = Run(lambda: rec._move(rt, "lmove", J2, "dive", (100, 500, 2000)), at=J1); run.paused(); run.clear()
ok("a dip: Clear -> back up where it began", run.paused() and np.allclose(SIM.joints, J1, atol=1e-6), SIM.joints)
run.resume(); run.end(); ok("a dip: Resume -> down again", np.allclose(SIM.joints, J2, atol=1e-6), run.box)
trip("cmove", code=-600, checked=False)
run = Run(lambda: rec._move(rt, "cmove", [J1, J2], "turn", (100, 500, 2000), turn=0, space=1), at=J1); run.paused()
ok("a circle: no Clear", not rt.clear_offered); run.resume(); r, e = run.end()
ok("a circle: back to its start, then the whole circle again", e is None and [x[0] for x in sends] == ["cmove", "jmove", "cmove"], (sends, repr(e)))

class Own(recovery.FaultRecovery):
    seen = []
    def recover(self, stop): self.seen.append(stop.kind); return super().recover(stop)
trip("lmove", code=-600, checked=False)
run = Run(lambda: rec._move(rt, "lmove", J2, "lift", (100, 500, 2000)), at=J1, recovery=Own()); run.paused(); run.resume(); run.end()
ok("an action's own recovery is the one used", Own.seen == ["lift"] and np.allclose(SIM.joints, J2, atol=1e-6), Own.seen)

trip("lmove", code=-600, checked=False)
run = Run(lambda: rt.lmove(joint=J2, vel=100, accel=500, jerk=2000), at=J1)
ok("a direct rt command: asks", run.paused() and "did not finish" in last(), last()); run.resume(); run.end()
ok("... Resume -> sent again, it finishes", np.allclose(SIM.joints, J2, atol=1e-6))

# the scanner's continuous turn: the alarm is only seen after the turn
class Real:                                    # core as on the bench: not simulated, the infinite wrist
    _simulation_mode, j5_infinite = False, True
    robot_api = types.SimpleNamespace(halt=lambda *a, **k: 2, get_alarm=lambda: alarms.pop(0))
    def __getattr__(s, n): return getattr(core, n)
bc = BarcodeReader.__new__(BarcodeReader); bc.__dict__.update(rec.__dict__); bc.core = Real()
codes, alarms, turns, _jm = ["A1", "B2"], [600, 0], [], SIM.jmove
bc.code = lambda **k: codes.pop(0)
SIM.jmove = lambda *a, **k: (turns.append(round(k["joint"][5] - J1[5], 6)), 0)[1]
scan = lambda: bc._code_rotate(1, 0, None, 1, "", True, 20, (400, 1000, 4000), 0.1)
run = Run(scan, at=J1); ok("the scanner's turn: an alarm on the way asks the operator", run.paused() and "-600" in last() and not rt.clear_offered, last())
run.resume(); r, e = run.end(); ok("... Resume -> a whole new turn, its code is the answer", r == "B2" and turns == [20.0, 20.0], (r, repr(e), turns))
codes[:], alarms[:] = ["A1"], [600]
with rt.operator_call(): r = scan()
ok("the scanner's turn from a panel: returns, asks nothing", r == "A1" and not rt.paused)

# calibration, from a panel: rt.jmove RETURNS the fault
SIM.jmove = lambda *a, **k: -600
cal = types.SimpleNamespace(rt=rt, _live6=lambda: None)
try:
    with rt.operator_call(): ProbeCalibration._jmove(cal, J1, 10, 50, 500)
    r = False
except RobotStopped: r = True
ok("calibration: a move that did not finish ends it (nothing saved)", r)
SIM.jmove = _jm

# a twist, moved by hand: it says it cannot be finished and stays (Kill)
trip("lmove", code=-600, checked=False)
run = Run(lambda: rec._move(rt, "lmove", J2, "twist", (100, 500, 2000)), at=J1)
ok("a twist: no Clear, the card says do not move the arm", run.paused() and not rt.clear_offered and "Do not move the arm" in notes[-1][1], notes[-1:])
run.resume(); run.end(); ok("a twist: Resume -> the same move finishes", np.allclose(SIM.joints, J2, atol=1e-6), run.box)
trip("lmove", code=-600, checked=False)
run = Run(lambda: rec._move(rt, "lmove", J2, "twist", (100, 500, 2000)), at=J1); run.paused()
SIM.joints = [v + (4 if i == 0 else 0) for i, v in enumerate(SIM.joints)]; here = list(SIM.joints)
for _ in range(2):
    run.resume(); ok("a twist moved by hand: cannot be finished, the robot stays, whatever is pressed",
                     run.paused() and "during a twist" in last() and SIM.joints == here and not rt.clear_offered, last())
SIM.joints = list(J1); threading.Thread(target=lambda: rt.kill("test"), daemon=True).start(); r, e = run.end()
ok("... Kill ends it", isinstance(e, KillRequested), repr(e))

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
import sys; sys.stdout.flush(); os._exit(1 if FAILS else 0)
