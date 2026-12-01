"""Precise-mode calibration replay — docs/calibration-guide.md §6.

Runs the REAL ProbeCalibration.calibrate_clb_anchor (precise mode) against
a virtual jig with a known pose error. Only the robot is faked: a move sets
the tcp position, and each probe step returns where a 1 mm ball first
touches the true jig (place1/place2 Ø20 at x=±12.5, place3 Ø4 at 0, floors
at z=6, rim at z=12). The stored corrected pose must equal the true jig
pose. No hardware, no scene, a few seconds:

    python3 scripts/calibration_replay.py

The fake robot can also carry a wrist (j5) angle error: the real probe tip
is the model tip turned by that angle about the wrist axis (probe_vertical_offset_22_5's
tip sits 15 mm off it). Touches happen on the real tip and are reported in
model coordinates, as the controller would. Multi-yaw calibration must then
store the true pose AND the j5 correction that cancels the error.
"""
import contextlib
import io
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
TIP = np.array([-15.0, 0.0, 0.0])                # probe_vertical_offset_22_5: tip 15 mm off the wrist axis
YAWS = [0, 45, 90, 135, 180, -45, -90, -135]     # the probe's tcp_<deg> family


class Body:
    anchors = {"clb_0": NOM}
    def pose(self, anchor=None, offset=None):
        return list(X(T(self.anchors[anchor]) @ T(offset or [0]*6)))


class Tool:                                      # only its anchor names and ball radius are read
    ball_radius = 1.0
    assembly = {"body": type("S", (), {"anchors": {f"tcp_{d}": None for d in YAWS}})()}


def Rz(deg):
    a = np.radians(deg)
    return np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])


def arm(anchor):
    """World vector wrist axis -> tip, horizontal, when IK puts tcp_<deg> on the clb frame."""
    R_tcp = np.array(P.abc_to_rmat([180, 0, 0])) @ Rz(int(anchor.split("_")[1]))
    v = np.array(P.abc_to_rmat(NOM[3:])) @ R_tcp.T @ TIP
    v[2] = 0.0
    return v


def penetration(pl):            # ball-centre local points (N,3) -> >0 means overlap
    x, y, z = pl.T
    g = 13.0 - z                # top face (z=12) + ball
    for cx, R in POCKETS:
        rho = np.hypot(x - cx, y)
        inside = rho < R
        g = np.where(inside, np.maximum(7.0 - z, rho - (R - BALL)), g)
    return g


def run(err, noise=0.0, seed=0, yaws=1, j5_err=0.0):
    """j5_err: the real wrist sits j5_err deg counter-clockwise (seen from above)
    from the model. Returns (xyz err, rotation err, stored j5)."""
    rng = np.random.default_rng(seed)
    Ttrue = T(NOM) @ T(err); Tinv = np.linalg.inv(Ttrue)
    st = {"cur": None}
    pc = object.__new__(ProbeCalibration)
    pc.mode, pc.TOOL_ANCHOR, pc._probe_orient_abc, pc._solid = "precise", "tcp_90", None, None
    pc.yaws, pc.retreat = yaws, None
    body = Body()
    pc.component = type("C", (), {"assembly": {"body": body}, "name": "rack"})()
    stored = {}
    pc.core = type("K", (), {"calibration": type("Cal", (), {
        "add_point": lambda s, r, c, **k: stored.update(raw=r, corr=c, j5=k.get("j5"))})()})()
    pc.calibration_name, pc.approach_clearance = "k", 50.0
    pc._gross_approach = lambda a: True
    pc._tool = lambda: Tool()

    def tip_err():              # real tip minus model tip, at the current yaw
        a = arm(pc.TOOL_ANCHOR)
        return Rz(j5_err) @ a - a

    def gradient(clb):          # +1 deg of j5 turns the tip clockwise seen from above (wrist points down)
        a = arm(pc.TOOL_ANCHOR)
        return (Rz(-1.0) @ a - a)[:2], a[:2] / np.linalg.norm(a[:2])

    def jmove(p, a, vel=None): st["cur"] = np.array(p, float); return True
    def rel(d, a, vel=None): st["cur"] = st["cur"] + np.asarray(d, float)[:3]; return True
    def step(d, dist, vel, a, expected_trigger=None, step_label="", timeout=None):
        d = np.asarray(d, float)[:3]; t = np.linspace(0, dist, int(dist / 0.0005) + 1)
        e = tip_err()
        pw = st["cur"][None] + t[:, None] * d[None]          # model path
        pr = pw + e[None]                                    # the real tip's path
        pl = (Tinv[:3, :3] @ pr.T).T + Tinv[:3, 3]
        hit = np.nonzero(penetration(pl) > 0)[0]
        if len(hit) == 0: st["cur"] = pw[-1]; return None
        c = pw[max(hit[0] - 1, 0)] + rng.normal(0, noise, 3)  # reported in model coordinates
        st["cur"] = c; return c
    pc._jmove_to, pc._relative_move, pc._probe_step = jmove, rel, step
    pc._tcp_world = lambda: list(st["cur"]) + [0, 0, 0]
    pc._j5_gradient = gradient
    with contextlib.redirect_stdout(io.StringIO()):
        pc.calibrate_clb_anchor("clb_0")
    true = X(Ttrue); c = np.array(stored["corr"])
    dR = np.array(P.abc_to_rmat(c[3:])).T @ np.array(P.abc_to_rmat(true[3:]))
    rv = np.array(P.rmat_to_abc(dR))
    return c[:3] - true[:3], rv, stored["j5"]


cases = {
  "exact nominal":              [0, 0, 0, 0, 0, 0],
  "shift (1.2,-0.8,0.6)":        [1.2, -0.8, 0.6, 0, 0, 0],
  "shift + tilt a=0.6 b=-0.4":  [1.2, -0.8, 0.6, 0.6, -0.4, 0],
  "shift + tilt + yaw 0.5":     [1.2, -0.8, 0.6, 0.6, -0.4, 0.5],
}
print("1 yaw (yaws=1):")
for name, e in cases.items():
    dx, rv, _ = run(e)
    print(f"  {name:28s} xyz err {np.round(dx,3)}  rot err (a,b,c deg) {np.round(rv,3)}")

print("\nwrist (j5) error of +2.93 deg on the robot:")
for name, e, y in [("shift, 1 yaw", cases["shift (1.2,-0.8,0.6)"], 1),
                   ("shift, 4 yaws", cases["shift (1.2,-0.8,0.6)"], 4),
                   ("shift + tilt, 4 yaws", cases["shift + tilt a=0.6 b=-0.4"], 4),
                   ("shift, 2 yaws", cases["shift (1.2,-0.8,0.6)"], 2)]:
    dx, rv, j5 = run(e, yaws=y, j5_err=2.93)
    print(f"  {name:22s} xyz err {np.round(dx,3)}  stored j5 {'—' if j5 is None else f'{j5:+.3f}'}")

print("\nwith 10 um touch noise, 200 runs, case 'shift + tilt':")
r = np.array([np.r_[run(cases['shift + tilt a=0.6 b=-0.4'], noise=0.010, seed=s)[:2]] for s in range(200)]).reshape(200, 6)
print("  1 yaw:  std xyz", np.round(r[:, :3].std(0), 4), "  std abc deg", np.round(r[:, 3:].std(0), 4))
r4 = [run(cases['shift + tilt a=0.6 b=-0.4'], noise=0.010, seed=s, yaws=4, j5_err=2.93) for s in range(50)]
print("  4 yaws: std xyz", np.round(np.std([x[0] for x in r4], axis=0), 4),
      "  std abc deg", np.round(np.std([x[1] for x in r4], axis=0), 4),
      f"  j5 {np.mean([x[2] for x in r4]):+.3f} ± {np.std([x[2] for x in r4]):.3f}  (50 runs, true +2.930)")
