"""Action.on_stop — a robot stop that ends the action, recovered by the
project's own action class. In simulation, under a minute per half.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.on_stop [1 | 2]     # a half; none = all

A small protocol on a copy of examples/capping (tube: rack -> decapper ->
rack), run by the real launcher, scheduler and engine. The controller's
stop is faked as in tests/err_halt.py: the simulator plays half of the
motion and returns the code.
Proves:
  - an on_stop without a branch, a recovery step, or with a tool swap is
    refused at load
  - a stop in the approach, the exit or a twist ends the action with its
    branch; nothing moves by itself; the recovery class is the next
    step, before any other tube's
  - go_out() leaves the station; retry places the same tube again;
    remove drops it and the others finish
  - moved by hand: a planned way out; a stop inside the recovery is the
    platform's question
  - the exit of the action before, still running as this one starts, is
    not this action's: Resume / Clear
  - rt.ask: only its own buttons answer; Resume is refused, Park asks again
  - Replan is refused while a stop waits for its recovery
"""
import os, shutil, sys, tempfile, threading, time, types
import yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace import recovery, simclock
from workspace.bt import Action, predicate, removed
from workspace.bt.launcher import load_recipes, run_protocol
from workspace.bt.protocol import Protocol, RouteDeclarationError
from workspace.bt.behaviours import WorkspaceContext

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
P = os.path.join(tempfile.mkdtemp(prefix="onstop_"), "p")
shutil.copytree(os.path.join(ROOT, "examples", "capping"), P,
                ignore=shutil.ignore_patterns("log", "records", "replays", "core", "__pycache__"))
files = []
for rel in yaml.safe_load(open(P + "/launch.yaml"))["scene"]:
    out = os.path.join(P, os.path.basename(rel).replace(".j2", ".yaml"))
    yaml.safe_dump(yaml.safe_load(render_file(os.path.join(P, rel))), open(out, "w"), sort_keys=False)
    files.append(out)
ws = Workspace(config_path=files, port=8995 - (2 if sys.argv[1:] == ["2"] else 0), project_dir=P)
core, rt = ws.components["core"], ws.rt
assert core._simulation_mode
simclock.set_speed(16)
SIM = object.__getattribute__(core.robot_api, "_api")
RCP = load_recipes(ws, core, P + "/recipes.j2")

FAILS = []
def ok(label, c, x=""):
    print(("PASS " if c else "FAIL ") + label, "" if c else x, flush=True)
    if not c: FAILS.append(label)

# ── the project ───────────────────────────────────────────────────────
started, parked = predicate("started"), predicate("parked")
held, seated, done = predicate("held"), predicate("seated"), predicate("done")
place_failed = predicate("place_failed")
hand_empty, free = predicate("hand_empty", capacity=True), predicate("decapper_free", capacity=True)
RACK = "rack_autosampler_2ml_1"
log, seen = [], []              # the steps run; the stops the recovery saw
base = {"n": 0}                 # the first rack slot of this run (a removed tube is gone for good)
fix = {"do": None}              # what the operator does in FixPlace

class Step(Action):
    params, duration, resource, tool = ["tube"], 10, "robot", "gripper"
    def slot(self, t): return ws.components[RACK].slot["body"][t + base["n"]]

class Start(Action):
    resource = "robot"
    def pre(self): return ~started()
    def eff(self): return {"started": +started()}
    def execute(self):
        RCP["robot"].park(joint=[0, 45, -90, 0, -45, 0, 100]); return "started"

class Take(Step):
    def pre(self, t): return started() & hand_empty() & free() & ~held(t) & ~done(t) & ~seated(t)
    def eff(self, t): return {"held": (+held(t), -hand_empty())}
    def execute(self, t):
        log.append(("take", t)); RCP["tube_rack"].pick(self.slot(t)); return "held"

class Place(Step):
    on_stop = "place_failed"
    def pre(self, t): return held(t) & free() & ~place_failed(t)
    def eff(self, t):
        return {"seated": (+seated(t), -held(t), +hand_empty(), -free()), "place_failed": +place_failed(t)}
    def execute(self, t):
        log.append(("place", t)); RCP["decapper"].place()
        if twist["on"]:
            RCP["robot"]._move(rt, "lmove", [float(v) for v in rt.joint()], "twist", (100, 500, 2000))
        return "seated"

class FixPlace(Action):         # its tool unset: no swap inside a station
    params, duration, resource = ["tube"], 30, "robot"
    def pre(self, t): return place_failed(t)
    def eff(self, t):
        return {"retry": -place_failed(t),
                "removed": (+removed(t), -place_failed(t), -held(t), +hand_empty())}
    def execute(self, t):
        log.append(("fix", t)); s = self.stop; seen.append(s)
        return fix["do"](s, t, self)

class Back(Step):
    def pre(self, t): return seated(t) & hand_empty()
    def eff(self, t): return {"done": (+done(t), -seated(t), +free())}
    def execute(self, t):
        log.append(("back", t)); RCP["decapper"].pick()
        RCP["tube_rack"].place(self.slot(t), gravity_offset=4); return "done"

class Park(Action):
    resource, tool = "robot", None
    def pre(self):
        e = ~parked()
        for t in self._ctx_items(): e = e & done(t)
        return e
    def eff(self): return {"parked": +parked()}
    def execute(self): log.append(("park", None)); RCP["robot"].park(joint=[0, 90, 0, 0, 0, 0, 100]); return "parked"

class OperatorPark(Park):
    trigger = "park"

def setup(**k):
    return {"initial_facts": frozenset({("hand_empty",), ("decapper_free",)}), "objects": {"tube": [0, 1]},
            "goal": lambda s: ("parked",) in s, "item_done": lambda s, t: ("done", t) in s,
            "item_components": lambda w, t: []}
A = types.SimpleNamespace(__name__="onstop", setup=setup, ROUTE=[Start, Take, Place, FixPlace, Back, Park])

# ── refused at load ───────────────────────────────────────────────────
ctx = WorkspaceContext(workspace=ws, core=core, runtime=rt, state={"facts": set()}, recipes=RCP,
                       meta={"objects": {"tube": [0, 1]}, "all_objects": {"tube": [0, 1]}})
def refused(route, word):
    try: Protocol(route, project="t").check_on_stop(ctx)
    except RouteDeclarationError as ex: return word in str(ex)
    return False
class Place2(Place): on_stop = "nope"
class Place3(Place): on_stop = "seated"
class Fix2(FixPlace): tool = None
ok("refused: on_stop is not a branch", refused([Start, Place2, FixPlace], "must be a branch"))
ok("refused: on_stop is the first branch", refused([Start, Place3, FixPlace], "must be a branch"))
ok("refused: no step recovers it", refused([Start, Take, Place, Back], "no step"))
ok("refused: the recovery needs a tool swap", refused([Start, Take, Place, Fix2], "no tool swap"))
Protocol(A.ROUTE, project="t").check_on_stop(ctx)

# ── the robot, with stops ─────────────────────────────────────────────
trips, sent = [], []            # queued: (step name, "in" | "out" | "carried" | "any", code)
twist = {"on": False}
leaf_name = lambda: getattr(getattr(threading.current_thread(), "_bt_leaf", None), "name", "")
def spy(name, real):
    def f(*a, **k):
        sent.append((name, leaf_name()))
        if trips and leaf_name().startswith(trips[0][0]):
            where, code = trips[0][1:]
            holding = core.tool_holds_load()
            fl = getattr(RCP["decapper"], "_flight", None)
            hit = {"any": True, "in": name == "lmove" and holding, "out": name == "lmove" and not holding,
                   "carried": name in ("smove", "cjmove", "clmove", "tmove") and bool(fl and fl["tail"])}[where]
            if hit:
                trips.pop(0)
                J = k.get("joint") or (a[0] if a else None)
                if name in ("lmove", "jmove"):
                    real(**{**k, "joint": [(p + q) / 2 for p, q in zip(SIM.joints, J)]})
                elif fl:                            # a travel: stop on its first leg
                    P0 = fl["full"]
                    SIM.joints = [(p + q) / 2 for p, q in zip(P0[0], P0[1])]
                return code
        return real(*a, **k)
    return f
for n in ("lmove", "jmove", "smove", "tmove", "clmove", "cjmove"):
    if hasattr(SIM, n): setattr(SIM, n, spy(n, getattr(SIM, n)))

notes = []
_notice = rt.notice
rt.notice = lambda title, text="", **k: (notes.append((title, text, k)) if title else None, _notice(title, text, **k))[1]

class Run:
    def __init__(s, *stops, do=None, twisted=False):
        rt.reset(); ws.reset_scene(); core.tail_consume()
        trips[:] = list(stops); log.clear(); seen.clear(); notes.clear(); sent.clear()
        fix["do"], twist["on"] = do, twisted
        s.status = None
        if fix.pop("gone", False): base["n"] += 2
        rt.start()
        def go():
            s.status = run_protocol(ws, core, A, recipes=RCP, project_name="onstop", tick_hz=50)
        s.t = threading.Thread(target=go, daemon=True); s.t.start()
    def asked(s, timeout=60):
        t0 = time.time()
        while time.time() - t0 < timeout and s.t.is_alive():
            if rt.paused and rt._paused_threads and notes: return True
            time.sleep(0.02)
        return False
    def left(s, fn):
        n = len(notes); fn(); t0 = time.time()
        while time.time() - t0 < 5 and s.t.is_alive() and rt.paused and len(notes) == n: time.sleep(0.005)
    def end(s, timeout=90):
        s.t.join(timeout)
        if s.t.is_alive(): print("   still running:", log, notes[-1:], flush=True); rt.kill("test"); s.t.join(10); return None
        return s.status.name

ASK = {"retry": "Try again", "remove": "Take the tube out"}
def recover(s, t, a):
    """The project's recovery: ask, out, ask."""
    here = list(SIM.joints); rt.ask(s.title, "\n".join(s.steps), {"out": "Go up"})
    fix["still"] = here == list(SIM.joints)
    s.go_out(released=s.kind == "twist"); fix["clear"] = core.arm_clear()
    ans = rt.ask("Straighten the tube in the gripper, or take it out", "", ASK)
    if ans == "retry": return "retry"
    ws.components["core"].current_tool().disable()
    name = next(n for n, c in ws.components.items() if n.startswith("tube_auto") and c.assembly["body"].parent
                and c.assembly["body"].parent.get("parent_solid") is a.ctx.workspace.components["gripper_4_finger_1"].assembly["body"])
    ws.remove_component(name); fix["gone"] = True
    return "removed"
ALL = lambda: [t for s, t in log if s == "back"]

t0 = time.time()
def half1():
    r = Run(do=recover); st = r.end()
    ok("a clean run: no recovery, both tubes back", st == "SUCCESS" and ALL() == [0, 1] and not seen, (st, log))
    print(f"   {time.time() - t0:.0f} s")

    r = Run(("place", "in", -700), do=recover)
    ok("a hit going in: the project's own question", r.asked() and "hit something" in notes[-1][0] and list(rt.choices) == ["out"], notes[-1:])
    s = seen[0] if seen else None
    ok("... the stop: which action, tube, still holding", s and (s.action, s.item, s.kind, s.hit, s.holding) == ("Place", 0, "approach", True, True), s and vars(s))
    try: rt.answer("nope"); bad = False
    except ValueError: bad = True
    r.left(rt.resume); ok("... Resume does not answer it: asked again; a wrong answer is refused", bad and r.asked() and list(rt.choices) == ["out"])
    try: rt.replan()
    except ValueError: pass
    t1 = time.time()
    while time.time() - t1 < 5 and (rt.replan_info or {}).get("phase") != "unavailable": time.sleep(0.05)
    ok("... Replan is not offered meanwhile", "answer its question" in str(rt.replan_info), rt.replan_info)
    rt.replan_cancel()
    r.left(lambda: rt.answer("out")); r.asked()
    ok("... nothing moved before the answer; then out of the station", fix["still"] and fix["clear"])
    r.left(lambda: rt.answer("retry")); st = r.end()
    ok("... retry: the same tube is placed again, before the other tube", st == "SUCCESS" and
       log[:5] == [("take", 0), ("place", 0), ("fix", 0), ("place", 0), ("back", 0)] and ALL() == [0, 1], (st, log))

    r = Run(("place", "in", -600), do=recover); r.asked()
    ok("an alarm: the steps say Disable Alarm", "alarm (code -600)" in notes[-1][0] and "Disable Alarm" in notes[-1][1], notes[-1:])
    r.left(lambda: rt.answer("out")); r.asked(); r.left(lambda: rt.answer("remove")); st = r.end()
    ok("... remove: the run goes on with the other tube", st == "SUCCESS" and ALL() == [1] and ("park", None) in log, (st, log))
    ok("... the recovery was the next step", log[:3] == [("take", 0), ("place", 0), ("fix", 0)], log)


def half2():
    r = Run(("place", "out", -700), do=recover); r.asked(); s = seen[0]
    ok("a hit going out: the tool let go of the tube", s.kind == "exit" and not s.holding, vars(s))
    r.left(lambda: rt.answer("out")); r.asked()
    ok("... out of the station", fix["clear"]); rt.kill("test"); r.end()

    def lone(s, t, a):
        try: s.go_out(); fix["no"] = False
        except RuntimeError as ex: fix["no"] = "both hold" in str(ex)
        core.current_tool().disable(); z = RCP["robot"]._tool_world_xyz([0] * 6)[2]
        s.go_out(released=True); fix["up"] = RCP["robot"]._tool_world_xyz([0] * 6)[2] - z
        rt.ask("up", "", {"k": "k"}); return "retry"

    # a twist: the trip is on the twist's own lmove, sent after the place
    r = Run(do=lone, twisted=True)
    _move = RCP["robot"]._move
    def armed(*a, **k):
        if a[3] == "twist" and not seen: trips[:] = [("place", "any", -600)]
        return _move(*a, **k)
    RCP["robot"]._move = armed; r.asked(); RCP["robot"]._move = _move
    ok("a twist: no way out until one lets go, then straight up", seen and seen[0].kind == "twist" and fix.get("no") and 75 < fix.get("up", 0) < 85, fix)
    rt.kill("test"); r.end()

    # moved by hand, and a stop inside the recovery
    _plan = core.motion_plan
    r = Run(("place", "in", -600), do=recover); r.asked()
    SIM.joints = [v + (4 if i == 0 else 0) for i, v in enumerate(SIM.joints)]
    ways = [None]
    core.motion_plan = lambda joint=None, **k: ways.pop(0) if ways else [list(SIM.joints), list(joint)]
    r.left(lambda: rt.answer("out"))
    ok("moved by hand, no free way: the platform asks to move it further", r.asked() and "No free way" in notes[-1][0] and not rt.choices, notes[-1:])
    r.left(rt.resume); r.asked(); core.motion_plan = _plan
    ok("... Resume: a planned way out, the recovery goes on", list(rt.choices) == list(ASK) and fix["clear"], notes[-1:])
    r.left(lambda: rt.answer("retry")); st = r.end()
    ok("... and the run finishes", st == "SUCCESS" and ALL() == [0, 1], (st, log))

    r = Run(("place", "in", -700), ("fix", "any", -600), do=recover); r.asked()
    r.left(lambda: rt.answer("out")); r.asked()
    ok("a stop inside the recovery: the platform's question, not a recovery of the recovery",
       "alarm" in notes[-1][0] and not rt.choices and log.count(("fix", 0)) == 1, notes[-1:])
    r.left(rt.resume); r.asked(); ok("... Resume: on out", list(rt.choices) == list(ASK) and fix["clear"], notes[-1:])
    rt.park(); r.left(lambda: None); time.sleep(0.3)
    ok("Park: the question comes back", r.asked() and list(rt.choices) == list(ASK) and rt.parking, notes[-1:])
    r.left(lambda: rt.answer("remove")); st = r.end()
    ok("... answered: the run parks", st == "SUCCESS" and log[-1] == ("park", None) and ALL() == [], (st, log))

    r = Run(do=recover); r.end()               # the seams are recorded; the next run fuses them
    r = Run(("place", "carried", -700), do=recover)
    assert r.asked(), "no exit was carried into Place"
    ok("the exit of Take, still running in Place: Resume / Clear, no place_failed",
       "travel" in notes[-1][0] and not rt.choices and not seen, notes[-1:])
    r.left(rt.resume); st = r.end()
    ok("... Resume: both tubes finish", st == "SUCCESS" and ALL() == [0, 1] and not seen, (st, log))


for h in {"1": [half1], "2": [half2]}.get("".join(sys.argv[1:2]), [half1, half2]):
    h()
print(f"\n{time.time() - t0:.0f} s", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
sys.stdout.flush(); os._exit(1 if FAILS else 0)
