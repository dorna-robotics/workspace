"""Precise-mode calibration replay — docs/calibration-guide.md §6.

Runs the REAL ProbeCalibration.calibrate_clb_anchor (precise mode) against
a virtual jig with a known pose error. Only the robot is faked: a move sets
the tcp position, and each probe step returns where a 1 mm ball first
touches the true jig (place1/place2 Ø20 at x=±12.5, place3 Ø4 at 0, floors
at z=6, rim at z=12). The stored corrected pose must equal the true jig
pose. No hardware, no scene, a few seconds:

    python3 scripts/calibration_replay.py
"""
import sys
from pathlib import Path
import numpy as np
import dorna2.pose as P
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workspace"))
import workspace.components.probe_calibration as pcm
from workspace.components.probe_calibration import ProbeCalibration
pcm.time.sleep = lambda s: None
T = lambda p: np.array(P.xyzabc_to_T(p)); X = lambda M: np.array(P.T_to_xyzabc(M))

NOM = [1172.5, 162.5, 161.0, 0, 0, 90]           # bna rack clb_0, nominal world
BALL = 1.0
POCKETS = [(12.5, 10.0), (-12.5, 10.0), (0.0, 2.0)]   # (x centre, radius), floor z=6, top z=12

class Body:
    anchors = {"clb_0": NOM}
    def pose(self, anchor=None, offset=None):
        return list(X(T(self.anchors[anchor]) @ T(offset or [0]*6)))

def penetration(pl):            # ball-centre local points (N,3) -> >0 means overlap
    x, y, z = pl.T
    g = 13.0 - z                # top face (z=12) + ball
    for cx, R in POCKETS:
        rho = np.hypot(x - cx, y)
        inside = rho < R
        g = np.where(inside, np.maximum(7.0 - z, rho - (R - BALL)), g)
    return g

def run(err, noise=0.0, seed=0):
    rng = np.random.default_rng(seed)
    Ttrue = T(NOM) @ T(err); Tinv = np.linalg.inv(Ttrue)
    st = {"cur": None}
    pc = object.__new__(ProbeCalibration)
    pc.mode, pc.TOOL_ANCHOR, pc._probe_orient_abc, pc._solid = "precise", "tcp_90", None, None
    body = Body()
    pc.component = type("C", (), {"assembly": {"body": body}, "name": "rack"})()
    stored = {}
    pc.core = type("K", (), {"calibration": type("Cal", (), {"add_point": lambda s, r, c, **k: stored.update(raw=r, corr=c)})()})()
    pc.calibration_name, pc.approach_clearance = "k", 50.0
    pc._gross_approach = lambda a: True
    def jmove(p, a, vel=None): st["cur"] = np.array(p, float); return True
    def rel(d, a, vel=None): st["cur"] = st["cur"] + np.asarray(d, float)[:3]; return True
    def step(d, dist, vel, a, expected_trigger=None, step_label="", timeout=None):
        d = np.asarray(d, float)[:3]; t = np.linspace(0, dist, int(dist / 0.0005) + 1)
        pw = st["cur"][None] + t[:, None] * d[None]
        pl = (Tinv[:3, :3] @ pw.T).T + Tinv[:3, 3]
        hit = np.nonzero(penetration(pl) > 0)[0]
        if len(hit) == 0: st["cur"] = pw[-1]; return None
        c = pw[max(hit[0] - 1, 0)] + rng.normal(0, noise, 3)
        st["cur"] = c; return c
    pc._jmove_to, pc._relative_move, pc._probe_step = jmove, rel, step
    pc._tcp_world = lambda: list(st["cur"]) + [0, 0, 0]
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()):
        pc.calibrate_clb_anchor("clb_0")
    true = X(Ttrue); c = np.array(stored["corr"])
    dR = np.array(P.abc_to_rmat(c[3:])).T @ np.array(P.abc_to_rmat(true[3:]))
    rv = np.array(P.rmat_to_abc(dR))
    return c[:3] - true[:3], rv

cases = {
  "exact nominal":              [0, 0, 0, 0, 0, 0],
  "shift (1.2,-0.8,0.6)":        [1.2, -0.8, 0.6, 0, 0, 0],
  "shift + tilt a=0.6 b=-0.4":  [1.2, -0.8, 0.6, 0.6, -0.4, 0],
  "shift + tilt + yaw 0.5":     [1.2, -0.8, 0.6, 0.6, -0.4, 0.5],
}
for name, e in cases.items():
    dx, rv = run(e)
    print(f"{name:28s} xyz err {np.round(dx,3)}  rot err (a,b,c deg) {np.round(rv,3)}")
print("\nwith 10 um touch noise, 200 runs, case 'shift + tilt':")
r = np.array([np.r_[run(cases['shift + tilt a=0.6 b=-0.4'], noise=0.010, seed=s)] for s in range(200)]).reshape(200, 6)
print("  std xyz", np.round(r[:, :3].std(0), 4), "  std abc deg", np.round(r[:, 3:].std(0), 4))
