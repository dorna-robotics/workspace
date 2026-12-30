"""The limits check of a joint-spline motion (core.smove_certify).

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.certify

The check works on arrays; the robot simulator plays the same motion one tick
at a time. Proves, in seconds and without a robot:
  - SimulationAPI.distances is traverse, and SplinePath.positions is
    get_curve_data, to the last bit, at the ends and on the knots too
  - a certified motion, played tick by tick, keeps every joint within 5 % of
    its own limits, and the joint, place and size the check reports are the
    ones the played motion shows
"""
import contextlib, io, math, os, random, sys
import numpy as np, yaml
from workspace.components.core.core import SimulationAPI, SplinePath
from workspace.display import Display
from workspace.workspace import Workspace

EX = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "examples", "shaker")
Display.start = lambda self: None
ws = Workspace(config_path=[os.path.join(EX, f) for f in yaml.safe_load(open(EX + "/launch.yaml"))["scene"]], port=8993, project_dir=EX)
core, rng, sim = ws.components["core"], random.Random(5), SimulationAPI()
core._chain_cache_init(); core._chain_get = lambda key: None; core._chain_cache_put = lambda *a, **k: None   # always computed, nothing saved
FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)

CAPS = [[120, 500, 3000], [150, 500, 3000], [240, 800, 3000], [200, 600, 3000], [240, 800, 3000], [240, 800, 3000], [240, 800, 3000], [200, 600, 3000]]
NAMES = ("j0", "j1", "j2", "j3", "j4", "j5", "rail", "aux")
def chain(i):
    far = [[rng.uniform(-120, 120) for _ in range(6)] + [rng.uniform(-100, 300), 0.0] for _ in range(rng.choice([2, 3, 5, 12]))]
    return far if i % 3 else [[x + rng.uniform(-3, 3) * (j < 7) for j, x in enumerate(far[0])] for _ in far]   # every third: short and sharp

bad_q, bad_p, over, bind = 0, 0, [], []
for i in range(40):
    pts = chain(i)
    path = SplinePath(pts); d = path.total_len
    with contextlib.redirect_stdout(io.StringIO()):
        v, a, j = core.smove_certify(pts, 240.0, 800.0, 3000.0, joint_caps=CAPS)
    got = core._last_certify
    if got is None:
        over.append((i, "the check failed")); continue
    prof = sim.create_profile(jerk=j, accel=a, vel=v, d=d)
    jerks, ticks = prof["jerks"], prof["ticks"]
    dur = sum(ticks) / float(sim.FREQ); m = max(2, math.ceil(dur / 0.004)); st = dur / m
    edges = [sum(ticks[:k]) / sim.FREQ for k in range(len(ticks) + 1)]
    t = [min(k * dur / m, dur) for k in range(m + 1)]
    q = [sim.traverse(jerks, ticks, t=x)[0] for x in t]
    bad_q += [sim.traverse(jerks, ticks, t=x)[0] for x in t + edges + [-1.0, dur + 1.0]] != sim.distances(jerks, ticks, t + edges + [-1.0, dur + 1.0]).tolist()
    s = [min(x, d) for x in q]
    at = s + path.s + [-1.0, d + 1.0]
    bad_p += [path.get_curve_data(x)[0] for x in at] != path.positions(np.array(at)).tolist()
    # the played motion, joint by joint
    p = [path.get_curve_data(x)[0] for x in s]
    vel = [[(y - x) / st for x, y in zip(A, B)] for A, B in zip(p, p[1:])]
    worst = max([(abs(x) / CAPS[k][0], NAMES[k], "vel") for r in vel for k, x in enumerate(r)]
                + [(abs(y - x) / st / CAPS[k][1], NAMES[k], "accel") for A, B in zip(vel, vel[1:]) for k, (x, y) in enumerate(zip(A, B))])
    if worst[0] > 1.05: over.append((i, worst))
    b = got["bind"]
    if (b["joint"], b["kind"]) != worst[1:] or b["ratio"] != round(worst[0], 3): bind.append((i, b, worst))
ok("distances is traverse, to the last bit", not bad_q, bad_q)
ok("positions is get_curve_data, to the last bit", not bad_p, bad_p)
ok("every certified motion stays within its limits when played", not over, over[:3])
ok("the reported joint and size are those of the played motion", not bind, bind[:3])
print("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED")
sys.stdout.flush(); os._exit(bool(FAILS))
