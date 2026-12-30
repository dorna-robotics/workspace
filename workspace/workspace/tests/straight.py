"""A straight tool move, solved point by point (core._xyzj_to_joints).

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.straight

Proves, in seconds and without a robot, over thousands of points and tools:
  - an answer puts the tool on the asked point, keeps j3, j4, j5, the rail and
    the aux axis as asked, and is the arm pose nearest to where the arm was
  - a point the arm can reach is answered; one out of reach is None
"""
import random, sys
import numpy as np
from dorna2 import Dorna
from dorna2.pose import xyzabc_to_T
from workspace.components.core.core import _xyzj_to_joints

rng, kin = random.Random(3), Dorna().kinematic
FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)

def links(q):
    """The flange from the robot's own link table, one numpy matrix a link."""
    T = np.eye(4)
    for i in range(7):
        T = T @ np.array(kin.T(i, np.radians(q[i - 1]) if i else 0, None))
    return T

fk, off, kept, far, lost, reach = [], [], [], [], [], []
for i in range(2000):
    q = [rng.uniform(l, h) for l, h in ((-170, 170), (-60, 170), (-140, 140), (-160, 160), (-130, 130), (-178, 178))]
    tool = [rng.uniform(-60, 60), rng.uniform(-60, 60), rng.uniform(0, 220)] + [rng.uniform(-90, 90) * (i % 3 > 0) for _ in range(3)]
    end = links(q) @ np.array(xyzabc_to_T(tool))
    kin.set_tcp_xyzabc(tool)
    fk.append(np.abs(np.array(kin.fw(q)[:3]) - end[:3, 3]).max())
    was = [v + rng.uniform(-2, 2) for v in q] + [0.0, 0.0]
    ask = end[:3, 3].tolist() + q[3:] + [12.5, 3.0]
    out = _xyzj_to_joints(ask, was, tool, kin)
    if out is None:
        lost.append(abs(q[2]))              # an arm stretched straight has no side to stay on
        continue
    off.append(np.abs((links(out[:6]) @ np.array(xyzabc_to_T(tool)))[:3, 3] - end[:3, 3]).max())
    kept.append(np.abs(out[3:] - np.array(ask[3:])).max())
    d = lambda j: np.linalg.norm([(a - b + 180) % 360 - 180 for a, b in zip(j, was[:6])])
    if min(q[2] * was[2], abs(q[2]) - 3) > 0:       # the elbow stays on its side: near straight that side may be the farther one
        far.append(d(out[:6]) - d(q))
    reach.append(_xyzj_to_joints([5000.0, 0.0, 300.0] + ask[3:], was, tool, kin) is None)
ok("the arm's position is the product of its links", max(fk) < 1e-9, max(fk))
ok("the tool is on the asked point", max(off) < 0.011, max(off))
ok("wrist, rail and aux as asked", max(kept) < 1e-9, max(kept))
ok("no nearer arm pose was passed over", max(far) < 1e-3, max(far))
ok("a reachable point is answered", all(x < 3 for x in lost), lost[:5])
ok("a point out of reach is None", all(reach))
print("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(bool(FAILS))
